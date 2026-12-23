import asyncio
import logging
import subprocess

from nats.aio.msg import Msg

from .config import ALL, MANIFESTS, PAUSES, Connection, WatchConfig

logger = logging.getLogger(__name__)


async def watch(connection: Connection, config: WatchConfig) -> None:
    """Start the upgrade unit whenever this host's manifest or pause changes,
    until the connection drops."""
    lost = asyncio.Event()

    async def on_lost() -> None:
        lost.set()

    def trigger() -> None:
        subprocess.run(["systemctl", "start", "--no-block", config.unit], check=True)

    async def on_change(msg: Msg) -> None:
        logger.info("%s changed", msg.subject)
        trigger()

    nc = await connection.connect(
        allow_reconnect=False, disconnected_cb=on_lost, closed_cb=on_lost
    )
    # plain subscriptions to the keys' subjects, which need no consumer on the buckets
    for subject in (
        f"$KV.{MANIFESTS}.{config.host}",
        f"$KV.{PAUSES}.{config.host}",
        f"$KV.{PAUSES}.{ALL}",
    ):
        await nc.subscribe(subject, cb=on_change)
    trigger()
    await lost.wait()
