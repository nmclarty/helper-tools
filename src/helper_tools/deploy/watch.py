"""Writes to a trigger file whenever this host's manifest or pause changes.

Its own entry point, since the watcher runs all the time and the full CLI's
imports (pydantic, rich) would double its memory. Stdlib and nats only."""

import asyncio
import json
import logging
import os
import time

import nats
from nats.aio.msg import Msg

logger = logging.getLogger(__name__)

# match config.py, which this doesn't import
MANIFESTS = "deploy"
PAUSES = "deploy-pause"
ALL = "all"


async def watch(nats_url: str, seed_file: str, host: str, trigger_file: str) -> None:
    def trigger(reason: str) -> None:
        logger.info("Triggering deploy: %s", reason)
        # a write, since the path unit ignores attribute-only changes like touch's
        with open(trigger_file, "w") as f:
            f.write(f"{time.time()}\n")

    async def on_change(msg: Msg) -> None:
        trigger(f"{msg.subject} changed")

    async def on_reconnect() -> None:
        trigger("reconnected")

    async def on_disconnect() -> None:
        logger.warning("Disconnected from NATS")

    nc = await nats.connect(
        nats_url,
        nkeys_seed=seed_file,
        name="helper-tools deploy watch",
        connect_timeout=10,
        # keep trying, from the first connect on; subscriptions come back on their own
        max_reconnect_attempts=-1,
        reconnected_cb=on_reconnect,
        disconnected_cb=on_disconnect,
    )
    # plain subscriptions to the keys' subjects, which need no consumer on the buckets
    for subject in (
        f"$KV.{MANIFESTS}.{host}",
        f"$KV.{PAUSES}.{host}",
        f"$KV.{PAUSES}.{ALL}",
    ):
        await nc.subscribe(subject, cb=on_change)
    # catches anything published while this wasn't running
    trigger("connected")
    await asyncio.Event().wait()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = json.loads(os.environ["HELPER_TOOLS_DEPLOY"])
    asyncio.run(
        watch(
            settings["nats_url"],
            settings["seed_file"],
            settings["watch"]["host"],
            settings["watch"]["trigger_file"],
        )
    )


if __name__ == "__main__":
    main()
