import logging
import socket
import time

from nats.aio.client import Client
from nats.js.errors import BucketNotFoundError, NotFoundError
from nats.js.kv import KeyValue
from rich.console import Console
from rich.table import Table

from .apply import Status
from .config import ALL, PAUSES, STATUS, Connection
from .pause import Pause

logger = logging.getLogger(__name__)
console = Console(highlight=False)


class ControlError(Exception):
    pass


def ago(timestamp: int) -> str:
    seconds = int(time.time()) - timestamp
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def describe(host: str, status: Status) -> list[str]:
    rev = status.manifest.rev[:7] if status.manifest else "-"
    return [host, status.result, rev, ago(status.time), status.message]


async def snapshot(kv: KeyValue) -> dict[str, bytes]:
    """The current value of every key, read through a watch since hosts' keys
    aren't known up front."""
    watcher = await kv.watchall()
    values = {}
    async for entry in watcher:
        if entry is None:
            break
        if entry.operation is None:
            values[entry.key] = entry.value
    await watcher.stop()
    return values


async def pauses(nc: Client) -> dict[str, Pause]:
    try:
        kv = await nc.jetstream().key_value(PAUSES)
    except BucketNotFoundError:
        return {}
    return {
        key: Pause.model_validate_json(value)
        for key, value in (await snapshot(kv)).items()
    }


async def show_status(connection: Connection, follow: bool) -> None:
    nc = await connection.connect()
    try:
        for key, pause in (await pauses(nc)).items():
            console.print(f"[yellow]{pause.describe(key)} ({ago(pause.time)})[/]")
        watcher = await (await nc.jetstream().key_value(STATUS)).watchall()
        statuses: dict[str, Status] = {}
        listed = False
        async for entry in watcher:
            if entry is None:
                table = Table("host", "result", "rev", "reported", "message")
                for host in sorted(statuses):
                    table.add_row(*describe(host, statuses[host]))
                console.print(table)
                listed = True
                if not follow:
                    break
            elif entry.operation is None:
                status = Status.model_validate_json(entry.value)
                statuses[entry.key] = status
                if listed:
                    console.print("  ".join(describe(entry.key, status)))
    finally:
        await nc.close()


async def check_target(nc: Client, target: str) -> None:
    if target == ALL:
        return
    try:
        await (await nc.jetstream().key_value(STATUS)).get(target)
    except NotFoundError:
        raise ControlError(f"{target} has never reported a status")


async def pause(connection: Connection, target: str, reason: str) -> None:
    nc = await connection.connect()
    try:
        await check_target(nc, target)
        entry = Pause(by=socket.gethostname(), reason=reason, time=int(time.time()))
        kv = await nc.jetstream().key_value(PAUSES)
        await kv.put(target, entry.model_dump_json().encode())
        logger.info("Paused %s", target)
    finally:
        await nc.close()


async def resume(connection: Connection, target: str) -> None:
    nc = await connection.connect()
    try:
        current = await pauses(nc)
        if target not in current:
            raise ControlError(f"{target} isn't paused")
        await (await nc.jetstream().key_value(PAUSES)).delete(target)
        logger.info("Resumed %s", target)
        if target != ALL and ALL in current:
            logger.warning("All hosts are still paused")
    finally:
        await nc.close()
