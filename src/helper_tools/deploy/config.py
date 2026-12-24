import asyncio
import subprocess
from datetime import time
from pathlib import Path

import nats
from nats.aio.client import Client
from pydantic import BaseModel, Field

# buckets publish creates, and the server module grants access to
MANIFESTS = "deploy"
STATUS = "deploy-status"
LOCKS = "deploy-lock"
PAUSES = "deploy-pause"
# a host that dies holding a lock only blocks its group this long
LOCK_TTL = 30 * 60
# the pause key that covers every host
ALL = "all"


async def run(*args: str, **kwargs) -> subprocess.CompletedProcess:
    # in a thread, so the NATS client keeps answering pings during long downloads
    return await asyncio.to_thread(subprocess.run, args, **kwargs)


class Connection(BaseModel):
    nats_url: str = Field(description="server holding the deploy buckets")
    seed_file: Path = Field(description="file with the nkey seed to connect with")

    async def connect(self, **kwargs) -> Client:
        return await nats.connect(
            self.nats_url, nkeys_seed=str(self.seed_file), connect_timeout=10, **kwargs
        )


class RebootWindow(BaseModel):
    start: time = Field(
        description="earliest time to reboot for a kernel change", default=time(4)
    )
    end: time = Field(
        description="latest time to reboot for a kernel change", default=time(8)
    )

    def __contains__(self, moment: time) -> bool:
        return self.start <= moment < self.end


class LockConfig(BaseModel):
    group: str = Field(
        description="hosts sharing a group switch and reboot one at a time"
    )
    ready_command: list[str] | None = Field(
        description="succeeds once the host is healthy; retried before releasing",
        default=None,
    )


class ApplyConfig(BaseModel):
    host: str = Field(description="host whose manifest to apply")
    signers_file: Path = Field(description="ssh-keygen allowed_signers file")
    state_dir: Path = Field(
        description="where the last applied manifest is recorded",
        default=Path("/var/lib/deploy"),
    )
    reboot_window: RebootWindow = RebootWindow()
    lock: LockConfig | None = None
    health_command: list[str] | None = Field(
        description="succeeds while the host is healthy; checked after each switch",
        default=None,
    )


class WatchConfig(BaseModel):
    host: str = Field(description="host whose manifest to watch")
    unit: str = Field(description="unit to start", default="deploy.service")


class PublishConfig(BaseModel):
    signing_key: Path = Field(description="ssh private key to sign manifests with")
    rev: str = Field(description="commit the systems were built from")
    issued: int = Field(
        description="commit time; hosts refuse manifests older than their last"
    )
    systems: dict[str, str] = Field(description="system store path of each host")
