import logging
import sys

from pydantic_settings import CliSubCommand, get_subcommand

from .apply import apply
from .config import ApplyConfig, Connection, PublishConfig, WatchConfig
from .manifest import ManifestError
from .publish import publish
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
    """Start the upgrade unit whenever a new manifest is published"""

    async def run(self, connection: Connection) -> None:
        await watch(connection, self)
        # systemd restarts it, and the start catches up on anything missed meanwhile
        logger.error("Lost the connection to NATS")
        sys.exit(1)


class Publish(PublishConfig):
    """Sign a manifest for each host and publish it"""

    async def run(self, connection: Connection) -> None:
        await publish(connection, self)


class Deploy(Connection):
    """Upgrade hosts to signed deploy manifests published in NATS"""

    apply: CliSubCommand[Apply]
    watch: CliSubCommand[Watch]
    publish: CliSubCommand[Publish]

    async def cli_cmd(self) -> None:
        await get_subcommand(self).run(self)
