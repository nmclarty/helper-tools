import asyncio
import logging
import socket
import time

from nats.aio.client import Client
from nats.js.errors import BucketNotFoundError, NotFoundError
from nats.js.kv import KeyValue
from rich.console import Console, Group
from rich.live import Live
from rich.table import Table
from rich.text import Text

from .config import ALL, LOCKS, PAUSES, STATUS, Connection
from .pause import Pause
from .status import Result, Status

logger = logging.getLogger(__name__)
console = Console(highlight=False)

COLOURS = {
    Result.PENDING: "yellow",
    Result.APPLYING: "bright_cyan",
    Result.WAITING: "bright_magenta",
    Result.PAUSED: "blue",
    Result.STAGED: "yellow",
    Result.REBOOTING: "magenta",
    Result.CURRENT: "green",
    Result.ROLLED_BACK: "dark_orange",
    Result.GAVE_UP: "red",
    Result.FAILED: "red",
}
# hosts apply hourly, so a report older than this means the agent isn't running
STALE = 2 * 60 * 60
FOLLOW_INTERVAL = 2


class ControlError(Exception):
    pass


def ago(timestamp: int) -> str:
    seconds = int(time.time()) - timestamp
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def pause_text(host: str, pauses: dict[str, Pause]) -> Text | None:
    for key in (host, ALL):
        if pause := pauses.get(key):
            text = pause.describe(key, since=ago(pause.time))
            return Text(text, style=COLOURS[Result.PAUSED])
    return None


def status_row(
    host: str, status: Status, pauses: dict[str, Pause], newest: int
) -> list[Text]:
    manifest = status.manifest
    rev = Text(manifest.rev[:7] if manifest else "-")
    if manifest and manifest.issued < newest:
        rev.stylize("yellow")
    stale = time.time() - status.time > STALE
    result = status.for_manifest(newest).result
    label = Text(result, style=COLOURS[result])
    if result is Result.PENDING:
        label.append(f" (was {status.result})", style="dim")
    if result is Result.CURRENT and status.switched:
        label.append(f" (switched {ago(status.switched)})", style="dim")
    pause = pause_text(host, pauses)
    if pause and result is not Result.PAUSED:
        label.append(", paused", style=COLOURS[Result.PAUSED])
    # a paused result's message only repeats the pause
    lines = [Text(status.message)] if status.message else []
    if pause:
        lines = [pause] if status.result is Result.PAUSED else [*lines, pause]
    return [
        Text(host),
        label,
        rev,
        Text(ago(status.time), style="red" if stale else ""),
        Text("\n").join(lines),
    ]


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


async def pause_bucket(nc: Client) -> KeyValue | None:
    try:
        return await nc.jetstream().key_value(PAUSES)
    except BucketNotFoundError:
        # created by the first publish that knows about pauses
        return None


async def read_pauses(nc: Client) -> dict[str, Pause]:
    kv = await pause_bucket(nc)
    if kv is None:
        return {}
    return {
        key: Pause.model_validate_json(value)
        for key, value in (await snapshot(kv)).items()
    }


async def read_statuses(nc: Client) -> dict[str, Status]:
    kv = await nc.jetstream().key_value(STATUS)
    return {
        key: Status.model_validate_json(value)
        for key, value in (await snapshot(kv)).items()
    }


async def read_locks(nc: Client) -> dict[str, str]:
    """The host holding each locked group."""
    try:
        kv = await nc.jetstream().key_value(LOCKS)
    except BucketNotFoundError:
        return {}
    return {group: holder.decode() for group, holder in (await snapshot(kv)).items()}


async def status_view(nc: Client) -> Group:
    table = status_table(await read_statuses(nc), await read_pauses(nc))
    locks = [
        Text(f"{group} locked by {holder}", style=COLOURS[Result.WAITING])
        for group, holder in sorted((await read_locks(nc)).items())
    ]
    return Group(table, *locks)


def status_table(statuses: dict[str, Status], pauses: dict[str, Pause]) -> Table:
    # the latest manifest any host has seen, to spot hosts behind it
    newest = max(
        (status.manifest.issued for status in statuses.values() if status.manifest),
        default=0,
    )
    table = Table("host", "status", "rev", "reported", "message")
    for host in sorted(statuses):
        table.add_row(*status_row(host, statuses[host], pauses, newest))
    return table


async def follow_status(nc: Client) -> None:
    with Live(console=console, auto_refresh=False) as live:
        while True:
            live.update(await status_view(nc), refresh=True)
            await asyncio.sleep(FOLLOW_INTERVAL)


async def show_status(connection: Connection, follow: bool) -> None:
    nc = await connection.connect()
    try:
        if follow:
            await follow_status(nc)
        else:
            console.print(await status_view(nc))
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
        current = await read_pauses(nc)
        if target not in current:
            raise ControlError(f"{target} isn't paused")
        await (await nc.jetstream().key_value(PAUSES)).delete(target)
        logger.info("Resumed %s", target)
        if target != ALL and ALL in current:
            logger.warning("All hosts are still paused")
    finally:
        await nc.close()


async def unlock(connection: Connection, group: str) -> None:
    nc = await connection.connect()
    try:
        try:
            kv = await nc.jetstream().key_value(LOCKS)
            entry = await kv.get(group)
        except BucketNotFoundError, NotFoundError:
            raise ControlError(f"{group} isn't locked")
        await kv.delete(group)
        logger.info("Unlocked %s, held by %s", group, (entry.value or b"").decode())
    finally:
        await nc.close()
