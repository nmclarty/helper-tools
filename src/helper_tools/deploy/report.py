import asyncio
import time

from nats.js import JetStreamContext
from nats.js.errors import NotFoundError

from .apply import Status
from .config import STATUS, PublishConfig

# results a host reports while it's still working on a manifest
BUSY = ("applying", "waiting")
POLL_INTERVAL = 10


def settled(status: Status | None, issued: int, since: int) -> bool:
    if status is None:
        return False
    # failed before it could read or verify a manifest, so it never names one
    if status.manifest is None:
        return status.result == "failed" and status.time >= since
    # a run that began before the publish reports the older manifest
    return status.manifest.issued == issued and status.result not in BUSY


async def read_statuses(
    js: JetStreamContext, hosts: list[str]
) -> dict[str, Status | None]:
    kv = await js.key_value(STATUS)
    statuses: dict[str, Status | None] = {}
    for host in hosts:
        try:
            entry = await kv.get(host)
        except NotFoundError:
            statuses[host] = None
            continue
        statuses[host] = Status.model_validate_json(entry.value or b"")
    return statuses


async def wait_for_hosts(
    js: JetStreamContext, config: PublishConfig, since: int
) -> dict[str, Status | None]:
    """Each host's status once all have settled since the publish, or when the
    wait runs out."""
    deadline = time.monotonic() + config.wait
    while True:
        statuses = await read_statuses(js, sorted(config.systems))
        done = all(settled(s, config.issued, since) for s in statuses.values())
        if done or time.monotonic() > deadline:
            return statuses
        await asyncio.sleep(POLL_INTERVAL)


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render(statuses: dict[str, Status | None]) -> str:
    rows = [
        "## Deploy",
        "",
        "| host | status | rev | message |",
        "| --- | --- | --- | --- |",
    ]
    details = []
    for host, status in statuses.items():
        if status is None:
            rows.append(f"| {host} | no report | | |")
            continue
        rev = status.manifest.rev[:7] if status.manifest else ""
        rows.append(f"| {host} | {status.result} | {rev} | {cell(status.message)} |")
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
