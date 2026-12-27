import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path

from nats.js import JetStreamContext
from nats.js.errors import KeyWrongLastSequenceError, NotFoundError
from nats.js.kv import KeyValue

from .config import LOCKS, MANIFESTS, STATUS, ApplyConfig, Connection, LockConfig
from .manifest import Manifest
from .pause import find_pause
from .process import run
from .status import Result, Status
from .system import (
    Action,
    fetch,
    has_kernel,
    next_action,
    reboot_needed,
    running_system,
    set_boot_default,
    set_profile,
    switch_inhibited,
)

logger = logging.getLogger(__name__)

# exists while a shutdown is scheduled
SCHEDULED = Path("/run/systemd/shutdown/scheduled")
LOCK_RETRY = 5
READY_TIMEOUT = 600
READY_RETRY = 10
# seconds between health checks after a switch, so restarting units can settle
HEALTH_DELAYS = (15, 30, 60, 120)
# switch-to-configuration's 4 means the switch happened but some units failed
SWITCHED = (0, 4)


class Reporter:
    """Writes this host's status; the manifest is set once it's verified, and
    the changes once its closure is fetched."""

    def __init__(self, kv: KeyValue, config: ApplyConfig) -> None:
        self.kv = kv
        self.config = config
        self.manifest: Manifest | None = None
        self.changes = ""

    async def __call__(self, result: Result, message: str = "") -> None:
        status = Status(
            result=result,
            message=message,
            manifest=self.manifest,
            time=int(time.time()),
            switched=self.config.state.switched_at(),
            changes=self.changes,
        )
        await self.kv.put(self.config.host, status.model_dump_json().encode())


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
                await self.report(Result.WAITING, f"waiting for {holder.decode()}")
            await asyncio.sleep(LOCK_RETRY)
        # otherwise the status still names the host that held the lock
        if holder:
            await self.report(Result.APPLYING)

    async def release(self, wait: bool = True) -> None:
        """Release the lock if this host holds it and is ready, waiting until it is
        unless told not to."""
        if self.kv is None:
            return
        entry = await self.entry()
        if not entry or entry.value != self.host:
            return
        if wait:
            await self.wait_ready()
        elif not await self.ready():
            return
        # only this revision, so a lock another host took after an unlock stays theirs
        await self.kv.delete(self.config.group, last=entry.revision)

    async def ready(self) -> bool:
        if self.config is None or self.config.ready_command is None:
            return True
        return (await run(*self.config.ready_command)).returncode == 0

    async def wait_ready(self) -> None:
        deadline = time.monotonic() + READY_TIMEOUT
        while not await self.ready():
            if time.monotonic() > deadline:
                raise TimeoutError(f"not ready after {READY_TIMEOUT}s")
            await asyncio.sleep(READY_RETRY)


class Upgrade:
    """One attempt to get this host running a manifest's system."""

    def __init__(
        self,
        js: JetStreamContext,
        config: ApplyConfig,
        manifest: Manifest,
        lock: Lock,
        report: Reporter,
    ) -> None:
        self.js = js
        self.config = config
        self.state = config.state
        self.new = manifest.system
        self.attempts = self.state.attempts(manifest.issued)
        self.lock = lock
        self.report = report

    async def run(self) -> tuple[Result, str]:
        # switching now could be cut off by the reboot
        if SCHEDULED.exists():
            return Result.REBOOTING, ""
        running = running_system()
        # an earlier run may have kept it, to reboot or because the host wasn't ready
        await self.lock.release(wait=running == self.new)
        if pause := await find_pause(self.js, self.config.host):
            return self.paused(pause)
        if running != self.new:
            if self.attempts.gave_up or self.attempts.waiting():
                return self.attempts.describe()
            await self.report(Result.APPLYING)
            # needs no lock, and could take a while
            await fetch(self.new)
            self.report.changes = await closure_changes(running, self.new)

        action = self.next_action()
        if action in (Action.SWITCH, Action.REBOOT):
            await self.lock.acquire()
            # either could have changed while waiting for the lock
            if pause := await find_pause(self.js, self.config.host):
                await self.lock.release(wait=False)
                return self.paused(pause)
            action = self.next_action()
        # holding the lock, so other hosts in the group wait for the health checks
        # (a failed rollback raises, leaving the group locked)
        if action is Action.SWITCH:
            if not await self.switch():
                await self.lock.release()
                return self.attempts.describe()
            action = self.next_action()
        if action is Action.REBOOT:
            await self.reboot()
            return Result.REBOOTING, ""

        await set_boot_default(self.new)
        await self.lock.release()
        if action is Action.STAGE:
            return Result.STAGED, ""
        return self.current()

    def next_action(self) -> Action:
        new = Path(self.new)
        in_window = datetime.now().time() in self.config.reboot_window
        return next_action(
            running=running_system() == self.new,
            inhibited=switch_inhibited(new),
            reboot_needed=reboot_needed(new),
            may_reboot=in_window and has_kernel(new),
        )

    def current(self) -> tuple[Result, str]:
        needed = reboot_needed(Path(self.new))
        return Result.CURRENT, "reboot needed" if needed else ""

    def paused(self, pause: str) -> tuple[Result, str]:
        # a pause only holds back the reboot, if there is one
        if running_system() == self.new:
            return self.current()
        return Result.PAUSED, pause

    async def switch(self) -> bool:
        """Switch, or switch back if the host is unhealthy afterwards."""
        old = running_system()
        before = await failed_units()
        await set_profile(self.new)
        switch = await run(f"{self.new}/bin/switch-to-configuration", "switch")
        # the health checks give failed units time to recover
        if switch.returncode in SWITCHED:
            problems = await check_health(before, self.config.health_command)
        else:
            problems = [f"switch-to-configuration exited {switch.returncode}"]
        if not problems:
            self.state.record_switch(self.new)
            logger.info("Switched to %s", self.new)
            return True

        logger.error("Rolling back to %s: %s", old, ", ".join(problems))
        # recorded first, so a failed rollback still backs off
        self.attempts = self.attempts.failed(problems)
        self.state.record_attempts(self.attempts)
        await set_profile(old)
        rollback = await run(f"{old}/bin/switch-to-configuration", "switch")
        if rollback.returncode not in SWITCHED:
            rollback.check_returncode()
        return False

    async def reboot(self) -> None:
        """Reboot into the new system. The lock is kept until a run after the
        reboot finds the host ready."""
        await set_profile(self.new)
        # even if it's already the default, in case installing it failed before
        await run(f"{self.new}/bin/switch-to-configuration", "boot", check=True)
        await run("shutdown", "-r", "+1", check=True)


async def apply(connection: Connection, config: ApplyConfig) -> None:
    nc = await connection.connect()
    js = nc.jetstream()
    report = Reporter(await js.key_value(STATUS), config)
    result, message = Result.FAILED, ""
    try:
        entry = await (await js.key_value(MANIFESTS)).get(config.host)
        manifest = await Manifest.verify(entry.value or b"", config.signers_file)
        report.manifest = manifest
        manifest.check(config.host, config.state.last_issued())
        lock = await Lock.open(js, config, report)
        result, message = await Upgrade(js, config, manifest, lock, report).run()
        config.state.record_issued(manifest.issued)
        logger.info("%s: %s", result, message or manifest.system)
    except Exception as e:
        message = str(e)
        raise
    finally:
        await report(result, message)
        await nc.close()
