import asyncio
import logging
import time

from nats.errors import Error as NatsError
from nats.js import JetStreamContext
from nats.js.errors import NotFoundError

from .config import STATUS, PublishConfig
from .pause import find_pause
from .status import Result, Status

logger = logging.getLogger(__name__)

POLL_INTERVAL = 10


async def read_statuses(
    js: JetStreamContext, config: PublishConfig, since: int
) -> dict[str, Status]:
    """Each host's status for this publish."""
    kv = await js.key_value(STATUS)
    statuses = {}
    for host in sorted(config.systems):
        try:
            entry = await kv.get(host)
        except NotFoundError:
            status = Status(result=Result.PENDING, manifest=None, time=0)
        else:
            reported = Status.model_validate_json(entry.value or b"")
            status = reported.for_manifest(config.issued, since)
        # a paused host that's offline can't report the pause itself
        if status.result is Result.PENDING and (pause := await find_pause(js, host)):
            status.result = Result.PAUSED
            status.message = pause
        statuses[host] = status
    return statuses


async def wait_for_hosts(
    js: JetStreamContext, config: PublishConfig, since: int
) -> dict[str, Status]:
    """The statuses once all but the background hosts have settled, or when the
    wait runs out."""
    deadline = time.monotonic() + config.wait
    while True:
        expired = time.monotonic() > deadline
        try:
            statuses = await read_statuses(js, config, since)
        except NatsError as e:
            # the NATS server is a host too, so a deploy can restart it
            if expired:
                raise
            logger.warning("Couldn't read host statuses, retrying: %s", e)
        else:
            settled = all(
                status.result.settled
                for host, status in statuses.items()
                if host not in config.background
            )
            if settled or expired:
                return statuses
        await asyncio.sleep(POLL_INTERVAL)


def unapplied(statuses: dict[str, Status], background: list[str]) -> list[str]:
    """Hosts that failed or never got to the manifest. Ones still applying it may
    finish, and background ones may be offline."""
    return [
        host
        for host, status in statuses.items()
        if status.result.failed
        or (status.result is Result.PENDING and host not in background)
    ]


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render(statuses: dict[str, Status], config: PublishConfig) -> str:
    rows = [
        "## Deploy",
        "",
        "| host | status | rev | message |",
        "| --- | --- | --- | --- |",
    ]
    details = []
    for host, status in statuses.items():
        rev = status.manifest.rev[:7] if status.manifest else ""
        message = status.message
        if status.result is Result.PENDING:
            message = (
                "applies when it's next online"
                if host in config.background
                else f"didn't get to it within {config.wait}s"
            )
        rows.append(f"| {host} | {status.result} | {rev} | {cell(message)} |")
        if status.changes:
            details += [
                f"<details><summary>{host}</summary>",
                "",
                "```text",
                status.changes,
                "```",
                "",
                "</details>",
            ]
    return "\n".join([*rows, "", *details])
