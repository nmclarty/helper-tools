import os
import time
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

from .status import Result

# hours before retrying a manifest that was rolled back; after these, give up on it
RETRY_HOURS = (1, 2, 4)


class Switch(BaseModel):
    system: str
    time: int


class Attempts(BaseModel):
    """Failed attempts at one manifest, so a broken system is retried with
    backoff and then left alone until the next manifest."""

    issued: int
    count: int = 0
    last: int = 0
    problems: list[str] = []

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

    def describe(self) -> tuple[Result, str]:
        problems = ", ".join(self.problems)
        if self.gave_up:
            return Result.GAVE_UP, f"{problems}; tried {self.count} times"
        retry = datetime.fromtimestamp(self.retry_at()).strftime("%H:%M")
        return Result.ROLLED_BACK, f"{problems}; retrying after {retry}"


class State:
    """Files the agent keeps between runs."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, name: str, text: str) -> None:
        # renamed into place, so a crash can't leave the file empty
        tmp = self.path / f"{name}.tmp"
        tmp.write_text(text)
        tmp.replace(self.path / name)

    def last_issued(self) -> int:
        path = self.path / "issued"
        # a corrupt file raises, so the rollback check fails closed
        return int(path.read_text()) if path.exists() else 0

    def record_issued(self, issued: int) -> None:
        self.write("issued", f"{issued}\n")

    def switched_at(self) -> int | None:
        try:
            switch = Switch.model_validate_json((self.path / "switch").read_text())
        except OSError, ValueError:
            # only shown in status, so a missing or corrupt file is ignored
            return None
        running = os.path.realpath("/run/current-system")
        return switch.time if switch.system == running else None

    def record_switch(self, system: str) -> None:
        switch = Switch(system=system, time=int(time.time()))
        self.write("switch", switch.model_dump_json())
        (self.path / "attempts").unlink(missing_ok=True)

    def attempts(self, issued: int) -> Attempts:
        try:
            attempts = Attempts.model_validate_json(
                (self.path / "attempts").read_text()
            )
        except OSError, ValueError:
            return Attempts(issued=issued)
        # a new manifest starts over
        return attempts if attempts.issued == issued else Attempts(issued=issued)

    def record_attempts(self, attempts: Attempts) -> None:
        self.write("attempts", attempts.model_dump_json())
