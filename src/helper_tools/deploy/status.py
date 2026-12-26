from enum import StrEnum

from pydantic import BaseModel

from .manifest import Manifest


class Result(StrEnum):
    # worked out by readers; hosts never report it
    PENDING = "pending"
    APPLYING = "applying"
    WAITING = "waiting"
    PAUSED = "paused"
    STAGED = "staged"
    REBOOTING = "rebooting"
    CURRENT = "current"
    ROLLED_BACK = "rolled-back"
    GAVE_UP = "gave-up"
    FAILED = "failed"

    @property
    def settled(self) -> bool:
        return self not in (Result.PENDING, Result.APPLYING, Result.WAITING)

    @property
    def failed(self) -> bool:
        return self in (Result.ROLLED_BACK, Result.GAVE_UP, Result.FAILED)


class Status(BaseModel):
    """What a host last reported."""

    result: Result
    message: str = ""
    # missing if the host failed before it verified one
    manifest: Manifest | None
    time: int
    # when the agent switched to the running system, if it did
    switched: int | None = None
    # dix's diff from the running system to the manifest's
    changes: str = ""

    def for_manifest(self, issued: int, since: int = 0) -> Status:
        """This status if it's about the manifest issued then, otherwise a pending
        one. A failure that names no manifest counts if it's from `since` on."""
        if self.manifest is None:
            reached = self.time >= since
        else:
            reached = self.manifest.issued == issued
        if reached:
            return self
        return Status(result=Result.PENDING, manifest=self.manifest, time=self.time)
