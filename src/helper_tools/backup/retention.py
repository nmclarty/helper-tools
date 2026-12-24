import logging
from collections import defaultdict
from datetime import date
from subprocess import run

from pydantic import BaseModel, Field

from .utils import run_cmd

logger = logging.getLogger(__name__)


class RetainConfig(BaseModel):
    datasets: list[str] = Field(
        description="datasets (with pool) to keep daily and weekly snapshots of",
        default=[],
    )
    daily: int = Field(description="daily snapshots to keep", default=7, ge=1)
    weekly: int = Field(description="weekly snapshots to keep", default=4, ge=1)


def tags(today: date) -> dict[str, str]:
    year, week, _ = today.isocalendar()
    return {
        "daily": f"daily-{today.isoformat()}",
        "weekly": f"weekly-{year}-W{week:02}",
    }


def list_snapshots(datasets: list[str]) -> list[str]:
    """Snapshot names of the datasets, oldest first."""
    # zfs list with no datasets lists every snapshot on the system
    if not datasets:
        return []
    result = run(
        ["zfs", "list", "-H", "-o", "name", "-t", "snapshot", "-d", "1"]
        + ["-s", "creation", *datasets],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.split()


def snapshot(config: RetainConfig, today: date) -> None:
    """Take today's daily and this week's weekly snapshot, unless they exist."""
    existing = set(list_snapshots(config.datasets))
    # zfs only snapshots atomically within one pool, and one snapshot per dataset at a time
    batches = defaultdict(list)
    for dataset in config.datasets:
        for tag in tags(today).values():
            name = f"{dataset}@{tag}"
            if name not in existing:
                batches[dataset.split("/")[0], tag].append(name)
    for names in batches.values():
        run_cmd(["zfs", "snapshot", *names])


def prune(config: RetainConfig) -> None:
    """Destroy all but the newest snapshots of each kind."""
    snapshots = list_snapshots(config.datasets)
    for dataset in config.datasets:
        for kind, keep in (("daily", config.daily), ("weekly", config.weekly)):
            matching = [s for s in snapshots if s.startswith(f"{dataset}@{kind}-")]
            for name in matching[:-keep]:
                run_cmd(["zfs", "destroy", name])
