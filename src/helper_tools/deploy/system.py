import json
import os
from enum import Enum, auto
from pathlib import Path

from .process import run

PROFILE = Path("/nix/var/nix/profiles/system")
RUNNING = Path("/run/current-system")
BOOTED = Path("/run/booted-system")
BOOT_LINKS = ("initrd", "kernel", "kernel-modules")


class Action(Enum):
    SWITCH = auto()
    REBOOT = auto()
    # boot into it whenever the host next reboots
    STAGE = auto()
    NOTHING = auto()


def next_action(
    *, running: bool, inhibited: bool, reboot_needed: bool, may_reboot: bool
) -> Action:
    """What gets a host closer to fully running a system: `running` is whether it
    already switched, and `inhibited` whether only a reboot can switch it."""
    if not running and not inhibited:
        return Action.SWITCH
    if (inhibited or reboot_needed) and may_reboot:
        return Action.REBOOT
    return Action.NOTHING if running else Action.STAGE


def running_system() -> str:
    return os.path.realpath(RUNNING)


def has_kernel(system: Path) -> bool:
    # WSL provides the kernel itself, and can't be rebooted from inside
    return (system / "kernel").exists()


def reboot_needed(new: Path, booted: Path = BOOTED) -> bool:
    """Whether the booted kernel, or what it was started with, is out of date."""
    if not has_kernel(new):
        return False
    return (
        any(
            os.readlink(booted / part) != os.readlink(new / part) for part in BOOT_LINKS
        )
        or (booted / "kernel-params").read_text() != (new / "kernel-params").read_text()
    )


def inhibitors(system: Path) -> dict[str, str]:
    path = system / "switch-inhibitors"
    return json.loads(path.read_text()) if path.exists() else {}


def switch_inhibited(new: Path, running: Path = RUNNING) -> bool:
    """Whether switch-to-configuration would refuse to switch, which it does when
    an inhibitor that both systems have changed."""
    old, wanted = inhibitors(running), inhibitors(new)
    return any(old[name] != wanted[name] for name in old.keys() & wanted.keys())


async def fetch(system: str) -> None:
    await run("nix-store", "--realise", system, check=True)


async def set_profile(system: str) -> bool:
    """Make a system the profile's newest generation, and return whether it
    wasn't already. Lanzaboote boots the newest one, not the profile's current."""
    generations = {
        int(link.name.split("-")[1]): os.path.realpath(link)
        for link in PROFILE.parent.glob(f"{PROFILE.name}-*-link")
    }
    same = [number for number, path in generations.items() if path == system]
    if same and max(generations) in same and os.path.realpath(PROFILE) == system:
        return False
    profile = ("nix-env", "--profile", str(PROFILE))
    if same and system == os.path.realpath(BOOTED):
        # a boot image includes its generation's number, and the TPM policy needs
        # the booted one, so it keeps its number and the newer ones go instead
        booted = max(same)
        await run(*profile, "--switch-generation", str(booted), check=True)
        unwanted = [number for number in generations if number > booted]
    else:
        await run(*profile, "--set", system, check=True)
        current = int(os.readlink(PROFILE).split("-")[1])
        # every generation is another boot entry, so don't keep a system twice
        unwanted = [number for number in same if number != current]
    if unwanted:
        await run(*profile, "--delete-generations", *map(str, unwanted), check=True)
    return True


async def set_boot_default(system: str) -> None:
    """Boot into a system next time, without switching to it."""
    if await set_profile(system):
        await run(f"{system}/bin/switch-to-configuration", "boot", check=True)
