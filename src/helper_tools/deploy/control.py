import logging
import socket
import time

from nats.aio.client import Client
from nats.js.errors import BucketNotFoundError, NotFoundError
from nats.js.kv import KeyValue
from rich.console import Console
from rich.table import Table
from rich.text import Text

from .apply import Status
from .config import ALL, PAUSES, STATUS, Connection
from .pause import Pause

logger = logging.getLogger(__name__)
console = Console(highlight=False)

COLOURS = {
    "current": "green",
    "applying": "bright_cyan",
    "waiting": "bright_magenta",
    "staged": "yellow",
    "rebooting": "magenta",
    "paused": "blue",
    "rolled-back": "dark_orange",
    "gave-up": "red",
    "failed": "red",
}
# hosts apply hourly, so a report older than this means the agent isn't running
STALE = 2 * 60 * 60


class ControlError(Exception):
    pass


def ago(timestamp: int) -> str:
    seconds = int(time.time()) - timestamp
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def paused(host: str, pauses: dict[str, Pause]) -> Text | None:
    for key in (host, ALL):
        if pause := pauses.get(key):
            scope = "all hosts paused" if key == ALL else "paused"
            reason = f": {pause.reason}" if pause.reason else ""
            text = f"{scope} by {pause.by} {ago(pause.time)}{reason}"
            return Text(text, style=COLOURS["paused"])
    return None


def describe(
    host: str, status: Status, pauses: dict[str, Pause], newest: int
) -> list[Text]:
    manifest = status.manifest
    rev = Text(manifest.rev[:7] if manifest else "-")
    if manifest and manifest.issued < newest:
        rev.stylize("yellow")
    stale = time.time() - status.time > STALE
    result = Text(status.result, style=COLOURS.get(status.result, ""))
    if status.result == "current" and status.switched:
        result.append(f" (switched {ago(status.switched)})", style="dim")
    pause = paused(host, pauses)
    if pause and status.result != "paused":
        result.append(", paused", style=COLOURS["paused"])
    # a paused result's message only repeats the pause
    lines = [Text(status.message)] if status.message else []
    if pause:
        lines = [pause] if status.result == "paused" else [*lines, pause]
    return [
        Text(host),
        result,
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
        # read once, so --follow shows pauses as they were at the start
        current = await pauses(nc)
        watcher = await (await nc.jetstream().key_value(STATUS)).watchall()
        statuses: dict[str, Status] = {}
        # the latest manifest any host has seen, to spot hosts behind it
        newest = 0
        listed = False
        async for entry in watcher:
            if entry is None:
                table = Table("host", "status", "rev", "reported", "message")
                for host in sorted(statuses):
                    table.add_row(*describe(host, statuses[host], current, newest))
                console.print(table)
                listed = True
                if not follow:
                    break
            elif entry.operation is None:
                status = Status.model_validate_json(entry.value)
                statuses[entry.key] = status
                if status.manifest:
                    newest = max(newest, status.manifest.issued)
                if listed:
                    row = describe(entry.key, status, current, newest)
                    console.print(Text("  ").join(row))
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
