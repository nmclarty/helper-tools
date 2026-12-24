import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from .process import run

NAMESPACE = "nixos-deploy"
PRINCIPAL = "deploy"


class ManifestError(Exception):
    """The manifest isn't one this host should apply."""


class Manifest(BaseModel):
    """A host's system to switch to, signed as one JSON line followed by an
    ssh signature."""

    model_config = ConfigDict(strict=True, frozen=True)
    host: str
    system: str
    rev: str
    issued: int

    async def sign(self, key: Path) -> bytes:
        line = f"{self.model_dump_json()}\n".encode()
        result = await run(
            *("ssh-keygen", "-Y", "sign", "-q", "-f", str(key), "-n", NAMESPACE),
            input=line,
            capture_output=True,
            check=True,
        )
        return line + result.stdout

    @classmethod
    async def verify(cls, signed: bytes, signers_file: Path) -> Manifest:
        line, _, signature = signed.partition(b"\n")
        line += b"\n"
        with tempfile.NamedTemporaryFile() as sig:
            sig.write(signature)
            sig.flush()
            result = await run(
                *("ssh-keygen", "-Y", "verify", "-f", str(signers_file)),
                *("-I", PRINCIPAL, "-n", NAMESPACE, "-s", sig.name),
                input=line,
                capture_output=True,
            )
        if result.returncode != 0:
            raise ManifestError(f"bad signature: {result.stderr.decode().strip()}")
        return cls.model_validate_json(line)

    def check(self, host: str, last_issued: int) -> None:
        if self.host != host:
            raise ManifestError(f"manifest is for {self.host}, not {host}")
        # refuse older manifests, so a replayed one can't roll the host back
        if self.issued < last_issued:
            raise ManifestError(
                f"issued at {self.issued}, before the last applied one ({last_issued})"
            )
