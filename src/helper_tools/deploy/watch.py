import asyncio
import logging
import subprocess

from nats.aio.msg import Msg

from .config import MANIFESTS, Connection, WatchConfig

logger = logging.getLogger(__name__)


async def watch(connection: Connection, config: WatchConfig) -> None:
    """Start the upgrade unit whenever this host's manifest is published, until
    the connection drops."""
    lost = asyncio.Event()

    async def on_lost() -> None:
        lost.set()

    def trigger() -> None:
        subprocess.run(["systemctl", "start", "--no-block", config.unit], check=True)

    # a plain subscription to the key's subject, which needs no consumer on the bucket
    async def on_manifest(msg: Msg) -> None:
        # deletes and purges carry an operation header
        if msg.headers and "KV-Operation" in msg.headers:
            return
        logger.info("New manifest published")
        trigger()

    nc = await connection.connect(
        allow_reconnect=False, disconnected_cb=on_lost, closed_cb=on_lost
    )
    await nc.subscribe(f"$KV.{MANIFESTS}.{config.host}", cb=on_manifest)
    trigger()
    await lost.wait()
