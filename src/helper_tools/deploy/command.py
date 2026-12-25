import logging
import sys

from pydantic import BaseModel, Field
from pydantic_settings import CliPositionalArg, CliSubCommand, get_subcommand

from .apply import apply
from .config import ApplyConfig, Connection, PublishConfig, WatchConfig
from .control import ControlError, pause, resume, show_status, unlock
from .manifest import ManifestError
from .publish import PublishError, publish
from .watch import watch

logger = logging.getLogger(__name__)


class Apply(ApplyConfig):
    """Upgrade to the latest signed manifest"""

    async def run(self, connection: Connection) -> None:
        try:
            await apply(connection, self)
        except ManifestError as e:
            logger.error(f"Refusing manifest: {e}")
            sys.exit(1)


class Watch(WatchConfig):
    """Start the upgrade unit whenever the host's manifest or pause changes"""

    async def run(self, connection: Connection) -> None:
        await watch(connection, self)
        # systemd restarts it, and the start catches up on anything missed meanwhile
        logger.error("Lost the connection to NATS")
        sys.exit(1)


class Publish(PublishConfig):
    """Sign a manifest for each host and publish it"""

    async def run(self, connection: Connection) -> None:
        try:
            await publish(connection, self)
        except PublishError as e:
            logger.error(e)
            sys.exit(1)


class Status(BaseModel):
    """Show what each host last did"""

    follow: bool = Field(description="keep the table open and updating", default=False)

    async def run(self, connection: Connection) -> None:
        await show_status(connection, self.follow)


class Pause(BaseModel):
    """Stop a host, or all of them, from upgrading"""

    target: CliPositionalArg[str] = Field(description="host to pause, or all")
    reason: str = Field(description="shown in status", default="")

    async def run(self, connection: Connection) -> None:
        await pause(connection, self.target, self.reason)


class Resume(BaseModel):
    """Let a paused host, or all of them, upgrade again"""

    target: CliPositionalArg[str] = Field(description="host to resume, or all")

    async def run(self, connection: Connection) -> None:
        await resume(connection, self.target)


class Unlock(BaseModel):
    """Free a lock group whose holder stays unhealthy, letting the rest upgrade"""

    group: CliPositionalArg[str] = Field(description="lock group to free, such as k3s")

    async def run(self, connection: Connection) -> None:
        await unlock(connection, self.group)


class Deploy(Connection):
    """Upgrade hosts to signed deploy manifests published in NATS"""

    apply: CliSubCommand[Apply]
    watch: CliSubCommand[Watch]
    publish: CliSubCommand[Publish]
    status: CliSubCommand[Status]
    pause: CliSubCommand[Pause]
    resume: CliSubCommand[Resume]
    unlock: CliSubCommand[Unlock]

    async def cli_cmd(self) -> None:
        try:
            await get_subcommand(self).run(self)
        except ControlError as e:
            logger.error(e)
            sys.exit(1)
