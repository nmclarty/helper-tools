import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from nats.js import JetStreamContext
from nats.js.errors import KeyWrongLastSequenceError, NotFoundError
from nats.js.kv import KeyValue
from pydantic import BaseModel

from .config import LOCKS, MANIFESTS, STATUS, ApplyConfig, Connection, LockConfig, run
from .manifest import Manifest
from .pause import find_pause

logger = logging.getLogger(__name__)

PROFILE = Path("/nix/var/nix/profiles/system")
KERNEL = ("initrd", "kernel", "kernel-modules")
LOCK_RETRY = 30
READY_TIMEOUT = 600
READY_RETRY = 10
# seconds between health checks after a switch, so restarting units can settle
HEALTH_DELAYS = (15, 30, 60, 120)
# hours before retrying a manifest that was rolled back; after these, give up on it
RETRY_HOURS = (1, 2, 4)


# records progress in the host's status, as a result and optional message
Report = Callable[..., Awaitable[None]]


class Status(BaseModel):
    result: str
    message: str = ""
    manifest: Manifest | None
    time: int
    # when the agent switched to the running system, if it did
    switched: int | None = None


class Switch(BaseModel):
    system: str
    time: int


def write_state(state_dir: Path, name: str, text: str) -> None:
    # renamed into place, so a crash can't leave the file empty
    tmp = state_dir / f"{name}.tmp"
    tmp.write_text(text)
    tmp.replace(state_dir / name)


def read_issued(state_dir: Path) -> int:
    path = state_dir / "issued"
    # a corrupt file raises, so the rollback check fails closed
    return int(path.read_text()) if path.exists() else 0


def switched_at(state_dir: Path) -> int | None:
    try:
        switch = Switch.model_validate_json((state_dir / "switch").read_text())
    except OSError, ValueError:
        # only shown in status, so a missing or corrupt file is ignored
        return None
    running = os.path.realpath("/run/current-system")
    return switch.time if switch.system == running else None


class Attempts(BaseModel):
    """Failed attempts at one manifest, so a broken system is retried with
    backoff and then left alone until the next manifest."""

    issued: int
    count: int = 0
    last: int = 0
    problems: list[str] = []

    @classmethod
    def read(cls, state_dir: Path, issued: int) -> Attempts:
        try:
            attempts = cls.model_validate_json((state_dir / "attempts").read_text())
        except OSError, ValueError:
            return cls(issued=issued)
        # a new manifest starts over
        return attempts if attempts.issued == issued else cls(issued=issued)

    @property
    def gave_up(self) -> bool:
        return self.count > len(RETRY_HOURS)

    def retry_at(self) -> int:
        return self.last + RETRY_HOURS[self.count - 1] * 3600

    def waiting(self) -> bool:
        return self.count > 0 and time.time() < self.retry_at()

    def failed(self, problems: list[str]) -> Attempts:
        return Attempts(
            issued=self.issued,
            count=self.count + 1,
            last=int(time.time()),
            problems=problems,
        )

    def describe(self) -> tuple[str, str]:
        problems = ", ".join(self.problems)
        if self.gave_up:
            return "gave-up", f"{problems}; tried {self.count} times"
        retry = datetime.fromtimestamp(self.retry_at()).strftime("%H:%M")
        return "rolled-back", f"{problems}; retrying after {retry}"


def kernel_changed() -> bool:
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
    without a group. The bucket's TTL frees a lock its holder never released."""

    def __init__(
        self,
        kv: KeyValue | None,
        config: LockConfig | None,
        host: str,
        report: Report,
    ):
        self.kv = kv
        self.config = config
        self.host = host.encode()
        self.report = report

    @classmethod
    async def open(cls, js: JetStreamContext, config: ApplyConfig, report: Report):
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
                return
            except KeyWrongLastSequenceError:
                pass
            entry = await self.entry()
            # an earlier run of this host took it, then rebooted or failed
            if entry and entry.value == self.host:
                return
            if entry and entry.value != holder:
                holder = entry.value
                logger.info("Waiting for %s to finish upgrading", holder.decode())
                await self.report("waiting", f"waiting for {holder.decode()}")
            await asyncio.sleep(LOCK_RETRY)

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
    # 4 means some units failed to start, which the health checks give time to recover
    if code in (0, 4):
        problems = await check_health(before, config.health_command)
    else:
        problems = [f"switch-to-configuration exited {code}"]
    if not problems:
        (config.state_dir / "attempts").unlink(missing_ok=True)
        record = Switch(system=new, time=int(time.time()))
        write_state(config.state_dir, "switch", record.model_dump_json())
        logger.info("Switched to %s", new)
        return "current", ""

    logger.error("Rolling back to %s: %s", old, ", ".join(problems))
    # recorded first, so a failed rollback still backs off
    attempts = attempts.failed(problems)
    write_state(config.state_dir, "attempts", attempts.model_dump_json())
    await set_profile(old)
    await run(f"{old}/bin/switch-to-configuration", "switch", check=True)
    return attempts.describe()


async def upgrade(
    config: ApplyConfig,
    manifest: Manifest,
    lock: Lock,
    pause: str | None,
    report: Report,
) -> tuple[str, str]:
    new = manifest.system
    old = os.path.realpath("/run/current-system")
    if new == old:
        # a host that rebooted into this system still holds the lock
        await lock.release()
        return "current", ""
    if pause:
        return "paused", pause
    attempts = Attempts.read(config.state_dir, manifest.issued)
    if attempts.gave_up or attempts.waiting():
        return attempts.describe()
    await report("applying")

    staged = new == os.path.realpath(PROFILE)
    await set_profile(new)

    if not kernel_changed():
        await lock.acquire()
        # holding the lock, so other hosts in the group wait for the health checks
        result = await switch_to(config, new, old, attempts)
        await lock.release()
        return result
    switch = f"{new}/bin/switch-to-configuration"
    if datetime.now().time() not in config.reboot_window:
        if not staged:
            await run(switch, "boot", check=True)
        return "staged", ""
    # released by the run after the reboot, once the host is healthy
    await lock.acquire()
    await run(switch, "boot", check=True)
    await run("shutdown", "-r", "+1", check=True)
    return "rebooting", ""


async def apply(connection: Connection, config: ApplyConfig) -> None:
    nc = await connection.connect()
    js = nc.jetstream()
    status = await js.key_value(STATUS)
    manifest, result, message = None, "failed", ""

    async def report(result: str, message: str = "") -> None:
        record = Status(
            result=result,
            message=message,
            manifest=manifest,
            time=int(time.time()),
            switched=switched_at(config.state_dir),
        )
        await status.put(config.host, record.model_dump_json().encode())

    try:
        entry = await (await js.key_value(MANIFESTS)).get(config.host)
        manifest = await Manifest.verify(entry.value or b"", config.signers_file)
        manifest.check(config.host, read_issued(config.state_dir))
        pause = await find_pause(js, config.host)
        lock = await Lock.open(js, config, report)
        result, message = await upgrade(config, manifest, lock, pause, report)
        write_state(config.state_dir, "issued", f"{manifest.issued}\n")
        logger.info("%s: %s", result, message or manifest.system)
    except Exception as e:
        message = str(e)
        raise
    finally:
        await report(result, message)
        await nc.close()
