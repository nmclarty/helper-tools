import asyncio
import subprocess


async def run(*args: str, **kwargs) -> subprocess.CompletedProcess:
    # in a thread, so the NATS client keeps answering pings during long downloads
    return await asyncio.to_thread(subprocess.run, args, **kwargs)
