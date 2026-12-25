import logging
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from subprocess import CalledProcessError

from nats.errors import Error as NatsError
from nats.js import JetStreamContext
from nats.js.errors import BucketNotFoundError
from nats.js.kv import KeyValue

from .config import (
    LOCKS,
    MANIFESTS,
    PAUSES,
    STATUS,
    Connection,
    PublishConfig,
)
from .manifest import Manifest
from .process import run
from .report import render, settled, wait_for_hosts

logger = logging.getLogger(__name__)


class PublishError(Exception):
    """The systems can't be published."""


async def bucket(js: JetStreamContext, name: str) -> KeyValue:
    try:
        return await js.key_value(name)
    except BucketNotFoundError:
        # hosts may only read keys with direct gets
        return await js.create_key_value(bucket=name, direct=True)


async def drop_lock_ttl(js: JetStreamContext) -> None:
    """Stop locks expiring, in a bucket made when they had a TTL, so an unhealthy
    holder keeps its group locked."""
    info = await js.stream_info(f"KV_{LOCKS}")
    if info.config.max_age:
        await js.update_stream(info.config, max_age=0)
        logger.info("Removed the lock bucket's TTL")


async def check_substituter(substituter: str, systems: list[str]) -> None:
    result = await run(
        *("nix", "path-info", "--store", substituter, *systems), capture_output=True
    )
    if result.returncode != 0:
        raise PublishError(
            f"couldn't confirm the systems are in {substituter}: "
            f"{result.stderr.decode().strip()}"
        )


@contextmanager
def signing_key(config: PublishConfig) -> Iterator[Path]:
    if config.signing_key_file is not None:
        yield config.signing_key_file
        return
    # ssh-keygen only signs with a key file, and refuses one without a final newline
    with tempfile.NamedTemporaryFile("w") as key:
        key.write(config.signing_key.get_secret_value().rstrip("\n") + "\n")
        key.flush()
        yield Path(key.name)


async def publish(connection: Connection, config: PublishConfig) -> None:
    # path-info with no paths checks the flake in the current directory instead
    if config.substituter is not None and config.systems:
        await check_substituter(config.substituter, list(config.systems.values()))
    try:
        with signing_key(config) as key:
            signed = {
                host: await Manifest(
                    host=host, system=system, rev=config.rev, issued=config.issued
                ).sign(key)
                for host, system in config.systems.items()
            }
    except CalledProcessError as e:
        raise PublishError(f"signing failed: {e.stderr.decode().strip()}") from e
    nc = await connection.connect()
    try:
        js = nc.jetstream()
        manifests = await bucket(js, MANIFESTS)
        published = int(time.time())
        for host, manifest in signed.items():
            await manifests.put(host, manifest)
            logger.info("Published %s for %s", config.systems[host], host)
        # after the manifests, so a server not yet allowing these still gets them out
        await bucket(js, STATUS)
        await bucket(js, LOCKS)
        await bucket(js, PAUSES)
        try:
            await drop_lock_ttl(js)
        except NatsError as e:
            # a server that doesn't allow this yet gets it on a later publish
            logger.warning("Couldn't remove the lock bucket's TTL: %s", e)
        if config.wait:
            logger.info("Waiting up to %ss for hosts to apply", config.wait)
            try:
                statuses = await wait_for_hosts(js, config, published)
                pending = {
                    host
                    for host in config.background
                    if not settled(statuses.get(host), config.issued, published)
                }
                print(render(statuses, pending))
            except NatsError as e:
                # the manifests are out, so this only loses the report
                logger.warning("Couldn't read host statuses: %s", e)
    finally:
        await nc.close()
