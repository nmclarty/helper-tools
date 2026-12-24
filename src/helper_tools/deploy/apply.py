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


def kernel_changed() -> bool:
    return any(
        os.readlink(f"/run/booted-system/{part}") != os.readlink(PROFILE / part)
        for part in KERNEL
    )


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


async def upgrade(
    config: ApplyConfig, manifest: Manifest, lock: Lock, paused: bool, report: Report
) -> str:
    new = manifest.system
    if new == os.path.realpath("/run/current-system"):
        # a host that rebooted into this system still holds the lock
        await lock.release()
        return "current"
    if paused:
        return "paused"
    await report("applying")

    # setting the profile again would add a generation each run
    staged = new == os.path.realpath(PROFILE)
    if not staged:
        # fetches the closure, which needs no lock
        await run("nix-env", "--profile", str(PROFILE), "--set", new, check=True)
    switch = f"{new}/bin/switch-to-configuration"

    if not kernel_changed():
        await lock.acquire()
        await run(switch, "switch", check=True)
        record = Switch(system=new, time=int(time.time()))
        write_state(config.state_dir, "switch", record.model_dump_json())
        logger.info("Switched to %s", new)
        await lock.release()
        return "current"
    if datetime.now().time() not in config.reboot_window:
        if not staged:
            await run(switch, "boot", check=True)
        return "staged"
    # released by the run after the reboot, once the host is healthy
    await lock.acquire()
    await run(switch, "boot", check=True)
    await run("shutdown", "-r", "+1", check=True)
    return "rebooting"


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
        result = await upgrade(config, manifest, lock, pause is not None, report)
        if result == "paused":
            message = pause
        write_state(config.state_dir, "issued", f"{manifest.issued}\n")
        logger.info("%s: %s", result, message or manifest.system)
    except Exception as e:
        message = str(e)
        raise
    finally:
        await report(result, message)
        await nc.close()
