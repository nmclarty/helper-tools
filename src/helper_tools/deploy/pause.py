from nats.js import JetStreamContext
from nats.js.errors import BucketNotFoundError, NotFoundError
from pydantic import BaseModel

from .config import ALL, PAUSES


class Pause(BaseModel):
    by: str
    reason: str = ""
    time: int

    def describe(self, key: str) -> str:
        reason = f": {self.reason}" if self.reason else ""
        return f"{key} paused by {self.by}{reason}"


async def find_pause(js: JetStreamContext, host: str) -> str | None:
    """Describes the pause covering this host, if there is one."""
    try:
        kv = await js.key_value(PAUSES)
    except BucketNotFoundError:
        # created by the first publish that knows about pauses
        return None
    for key in (host, ALL):
        try:
            entry = await kv.get(key)
        except NotFoundError:
            continue
        return Pause.model_validate_json(entry.value or b"").describe(key)
    return None
