from datetime import time
from pathlib import Path
from typing import Self

import nats
from nats.aio.client import Client
from pydantic import BaseModel, Field, SecretStr, model_validator

from .state import State

# buckets publish creates, and the server module grants access to
MANIFESTS = "deploy"
STATUS = "deploy-status"
LOCKS = "deploy-lock"
PAUSES = "deploy-pause"
# the pause key that covers every host
ALL = "all"


class Connection(BaseModel):
    nats_url: str = Field(description="server holding the deploy buckets")
    seed_file: Path | None = Field(
        description="file with the nkey seed to connect with", default=None
    )
    seed: SecretStr | None = Field(
        description="nkey seed to connect with, instead of seed_file", default=None
    )

    @model_validator(mode="after")
    def one_seed(self) -> Self:
        if (self.seed is None) == (self.seed_file is None):
            raise ValueError("set one of seed and seed_file")
        return self

    async def connect(self, **kwargs) -> Client:
        if self.seed is not None:
            kwargs["nkeys_seed_str"] = self.seed.get_secret_value().strip()
        else:
            kwargs["nkeys_seed"] = str(self.seed_file)
        return await nats.connect(self.nats_url, connect_timeout=10, **kwargs)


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

    @property
    def state(self) -> State:
        return State(self.state_dir)


class WatchConfig(BaseModel):
    host: str = Field(description="host whose manifest to watch")
    unit: str = Field(description="unit to start", default="deploy.service")


class PublishConfig(BaseModel):
    signing_key_file: Path | None = Field(
        description="ssh private key to sign manifests with", default=None
    )
    signing_key: SecretStr | None = Field(
        description="ssh private key, instead of signing_key_file", default=None
    )
    substituter: str | None = Field(
        description="store that must hold every system before any is published",
        default=None,
    )
    rev: str = Field(description="commit the systems were built from")
    issued: int = Field(
        description="commit time; hosts refuse manifests older than their last"
    )
    systems: dict[str, str] = Field(description="system store path of each host")
    wait: int = Field(
        description="seconds to wait for hosts to apply, then print a markdown report; 0 skips it",
        default=0,
    )
    background: list[str] = Field(
        description="hosts published to but not waited for, such as workstations that may be offline",
        default=[],
    )

    @model_validator(mode="after")
    def one_signing_key(self) -> Self:
        if (self.signing_key is None) == (self.signing_key_file is None):
            raise ValueError("set one of signing_key and signing_key_file")
        return self
