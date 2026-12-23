import logging

from nats.js import JetStreamContext
from nats.js.errors import BucketNotFoundError
from nats.js.kv import KeyValue

from .config import (
    LOCK_TTL,
    LOCKS,
    MANIFESTS,
    PAUSES,
    STATUS,
    Connection,
    PublishConfig,
)
from .manifest import Manifest

logger = logging.getLogger(__name__)


async def bucket(js: JetStreamContext, name: str, ttl: float | None = None) -> KeyValue:
    try:
        return await js.key_value(name)
    except BucketNotFoundError:
        # hosts may only read keys with direct gets
        return await js.create_key_value(bucket=name, ttl=ttl, direct=True)


async def publish(connection: Connection, config: PublishConfig) -> None:
    nc = await connection.connect()
    try:
        js = nc.jetstream()
        manifests = await bucket(js, MANIFESTS)
        for host, system in config.systems.items():
            manifest = Manifest(
                host=host, system=system, rev=config.rev, issued=config.issued
            )
            await manifests.put(host, await manifest.sign(config.signing_key))
            logger.info("Published %s for %s", system, host)
        # after the manifests, so a server not yet allowing these still gets them out
        await bucket(js, STATUS)
        await bucket(js, LOCKS, ttl=LOCK_TTL)
        await bucket(js, PAUSES)
    finally:
        await nc.close()
