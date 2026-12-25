import asyncio
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from nats.js import JetStreamContext
from nats.js.errors import KeyWrongLastSequenceError, NotFoundError
from nats.js.kv import KeyValue
from pydantic import BaseModel

from .config import LOCKS, MANIFESTS, STATUS, ApplyConfig, Connection, LockConfig
from .manifest import Manifest
from .pause import find_pause
from .process import run
from .state import Attempts

logger = logging.getLogger(__name__)

PROFILE = Path("/nix/var/nix/profiles/system")
KERNEL = ("initrd", "kernel", "kernel-modules")
LOCK_RETRY = 30
READY_TIMEOUT = 600
READY_RETRY = 10
# seconds between health checks after a switch, so restarting units can settle
HEALTH_DELAYS = (15, 30, 60, 120)
# switch-to-configuration's 4 means the switch happened but some units failed
SWITCHED = (0, 4)


class Status(BaseModel):
    result: str
    message: str = ""
    manifest: Manifest | None
    time: int
    # when the agent switched to the running system, if it did
    switched: int | None = None
    # dix's diff from the running system to the manifest's
    changes: str = ""


class Reporter:
    """Writes this host's status; the manifest is set once it's verified, and
    the changes once its closure is fetched."""

    def __init__(self, kv: KeyValue, config: ApplyConfig) -> None:
        self.kv = kv
        self.config = config
        self.manifest: Manifest | None = None
        self.changes = ""

    async def __call__(self, result: str, message: str = "") -> None:
        status = Status(
            result=result,
            message=message,
            manifest=self.manifest,
            time=int(time.time()),
            switched=self.config.state.switched_at(),
            changes=self.changes,
        )
        await self.kv.put(self.config.host, status.model_dump_json().encode())


def kernel_changed() -> bool:
    # a system without its own kernel, like WSL's, never reboots for one
    if not (PROFILE / "kernel").exists():
        return False
    return any(
        os.readlink(f"/run/booted-system/{part}") != os.readlink(PROFILE / part)
        for part in KERNEL
    )


async def set_profile(system: str) -> None:
    """Point the system profile at a system, reusing its generation if it still
    has one, since every generation is another boot entry."""
    if os.path.realpath(PROFILE) == system:
        return
    for link in PROFILE.parent.glob(f"{PROFILE.name}-*-link"):
        if os.path.realpath(link) == system:
            number = link.name.split("-")[1]
            await run(
                "nix-env",
                "--profile",
                str(PROFILE),
                "--switch-generation",
                number,
                check=True,
            )
            return
    # fetches the closure, which needs no lock
    await run("nix-env", "--profile", str(PROFILE), "--set", system, check=True)


async def closure_changes(old: str, new: str) -> str:
    result = await run(
        *("dix", "--color", "never", "diff", old, new), capture_output=True, text=True
    )
    if result.returncode != 0:
        logger.warning("Couldn't compare closures: %s", result.stderr.strip())
        return ""
    changes = result.stdout.strip()
    logger.info("%s", changes)
    return changes


async def failed_units() -> set[str]:
    listing = await run(
        "systemctl",
        "list-units",
        "--state=failed",
        "--plain",
        "--no-legend",
        capture_output=True,
        text=True,
        check=True,
    )
    return {line.split()[0] for line in listing.stdout.splitlines() if line.strip()}


async def check_health(before: set[str], command: list[str] | None) -> list[str]:
    """Problems the switch caused that outlast restarts: none once two checks in a
    row are clean, or what the last check found."""
    clean = 0
    found: list[str] = []
    for delay in HEALTH_DELAYS:
        await asyncio.sleep(delay)
        found = [f"{unit} failed" for unit in sorted(await failed_units() - before)]
        if command and (await run(*command)).returncode != 0:
            found.append("health check failed")
        clean = 0 if found else clean + 1
        if clean == 2:
            return []
    return found


class Lock:
    """Lets one host of a group switch at a time, or does nothing for a host
    without a group. Locks never expire: a holder that stays unhealthy keeps its
    group locked until it recovers or `deploy unlock` clears it."""

    def __init__(
        self,
        kv: KeyValue | None,
        config: LockConfig | None,
        host: str,
        report: Reporter,
    ):
        self.kv = kv
        self.config = config
        self.host = host.encode()
        self.report = report

    @classmethod
    async def open(cls, js: JetStreamContext, config: ApplyConfig, report: Reporter):
        kv = await js.key_value(LOCKS) if config.lock else None
        return cls(kv, config.lock, config.host, report)

    async def entry(self) -> KeyValue.Entry | None:
        try:
            return await self.kv.get(self.config.group)
        except NotFoundError:
            return None

    async def acquire(self) -> None:
        if self.kv is None:
            return
        holder = None
        while True:
            try:
                await self.kv.create(self.config.group, self.host)
                break
            except KeyWrongLastSequenceError:
                pass
            entry = await self.entry()
            # an earlier run of this host took it, then rebooted or failed
            if entry and entry.value == self.host:
                break
            if entry and entry.value != holder:
                holder = entry.value
                logger.info("Waiting for %s to finish upgrading", holder.decode())
                await self.report("waiting", f"waiting for {holder.decode()}")
            await asyncio.sleep(LOCK_RETRY)
        # otherwise the status still names the host that held the lock
        if holder:
            await self.report("applying")

    async def release(self) -> None:
        """Release the lock once this host is healthy, if it holds it."""
        if self.kv is None:
            return
        entry = await self.entry()
        if not entry or entry.value != self.host:
            return
        await self.wait_ready()
        # only this revision, so an expired lock another host took stays theirs
        await self.kv.delete(self.config.group, last=entry.revision)

    async def wait_ready(self) -> None:
        command = self.config.ready_command
        if command is None:
            return
        deadline = time.monotonic() + READY_TIMEOUT
        while (await run(*command)).returncode != 0:
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"not ready after {READY_TIMEOUT}s: {' '.join(command)}"
                )
            await asyncio.sleep(READY_RETRY)


async def switch_to(config: ApplyConfig, new: str, old: str, attempts: Attempts):
    """Switch, and switch back if the host is unhealthy afterwards."""
    before = await failed_units()
    code = (await run(f"{new}/bin/switch-to-configuration", "switch")).returncode
    # the health checks give failed units time to recover
    if code in SWITCHED:
        problems = await check_health(before, config.health_command)
    else:
        problems = [f"switch-to-configuration exited {code}"]
    if not problems:
        config.state.record_switch(new)
        logger.info("Switched to %s", new)
        return "current", ""

    logger.error("Rolling back to %s: %s", old, ", ".join(problems))
    # recorded first, so a failed rollback still backs off
    attempts = attempts.failed(problems)
    config.state.record_attempts(attempts)
    await set_profile(old)
    rollback = await run(f"{old}/bin/switch-to-configuration", "switch")
    if rollback.returncode not in SWITCHED:
        rollback.check_returncode()
    return attempts.describe()


async def reboot_into(
    config: ApplyConfig, new: str, lock: Lock, already_staged: bool
) -> tuple[str, str]:
    """Reboot inside the reboot window, otherwise stage the next boot."""
    switch = f"{new}/bin/switch-to-configuration"
    if datetime.now().time() not in config.reboot_window:
        if not already_staged:
            await run(switch, "boot", check=True)
        return "staged", ""
    # released by the run after the reboot, once the host is healthy
    await lock.acquire()
    await run(switch, "boot", check=True)
    await run("shutdown", "-r", "+1", check=True)
    return "rebooting", ""


async def upgrade(
    config: ApplyConfig,
    manifest: Manifest,
    lock: Lock,
    pause: str | None,
    report: Reporter,
) -> tuple[str, str]:
    new = manifest.system
    old = os.path.realpath("/run/current-system")
    if new == old:
        # a host that rebooted into this system still holds the lock
        await lock.release()
        return "current", ""
    if pause:
        return "paused", pause
    attempts = config.state.attempts(manifest.issued)
    if attempts.gave_up or attempts.waiting():
        return attempts.describe()
    await report("applying")

    already_staged = new == os.path.realpath(PROFILE)
    await set_profile(new)
    report.changes = await closure_changes(old, new)
    if kernel_changed():
        return await reboot_into(config, new, lock, already_staged)

    await lock.acquire()
    # holding the lock, so other hosts in the group wait for the health checks
    # (a failed rollback raises, leaving the group locked)
    result = await switch_to(config, new, old, attempts)
    await lock.release()
    return result


async def apply(connection: Connection, config: ApplyConfig) -> None:
    nc = await connection.connect()
    js = nc.jetstream()
    report = Reporter(await js.key_value(STATUS), config)
    result, message = "failed", ""
    try:
        entry = await (await js.key_value(MANIFESTS)).get(config.host)
        manifest = await Manifest.verify(entry.value or b"", config.signers_file)
        report.manifest = manifest
        manifest.check(config.host, config.state.last_issued())
        pause = await find_pause(js, config.host)
        lock = await Lock.open(js, config, report)
        result, message = await upgrade(config, manifest, lock, pause, report)
        config.state.record_issued(manifest.issued)
        logger.info("%s: %s", result, message or manifest.system)
    except Exception as e:
        message = str(e)
        raise
    finally:
        await report(result, message)
        await nc.close()
