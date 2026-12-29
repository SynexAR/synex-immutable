"""GRUB menu and Synex DEFAULT state handling."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .errors import ArchitectureError
from .generations import validate_generation_name
from .system import read_text_file


MENUENTRY_RE = re.compile(
    r"menuentry\s+'Synex Immutable - (gen-[0-9]{4})'(?P<body>.*?)(?=\nmenuentry\s+|\Z)",
    re.DOTALL,
)
ROOTFLAGS_RE = re.compile(r"rootflags=subvol=/?@immutable-generations/(gen-[0-9]{4})")
ID_RE = re.compile(r"--id\s+synex-(gen-[0-9]{4})(?:\s|\{|$)")
DEFAULT_RE = re.compile(r"^synex-(gen-[0-9]{4})$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENV_BLOCK_RE = re.compile(r"^[0-9]+\+[1-9][0-9]*$")


@dataclass(frozen=True)
class GrubEntry:
    generation: str
    entry_id: str | None


@dataclass(frozen=True)
class DefaultState:
    mode: str
    generation: str


@dataclass(frozen=True)
class GrubEnvValue:
    value: str | None
    source: str


def _parse_env_assignments(text: str, *, label: str) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        if ENV_NAME_RE.fullmatch(name) is None:
            continue
        values.setdefault(name, []).append(value)
    return values


def read_grubenv_value(command_runner, grub_env: Path, name: str) -> GrubEnvValue:
    """Resolve one variable from conventional and reserved GRUB stores.

    GRUB 2.14 lists a legitimate overlapping pair in conventional-then-
    reserved order.  We accept that pair only when the conventional file and
    its single, valid ``env_block`` descriptor prove the provenance.  A
    duplicate in the conventional file, reversed ordering, extra value, or
    disagreement between the file and combined listing is an error.
    """

    if ENV_NAME_RE.fullmatch(name) is None:
        raise ArchitectureError(f"invalid GRUB environment variable name: {name}")
    _regular_file(grub_env, "GRUB environment")
    try:
        raw = grub_env.read_bytes()
        conventional_text = raw.decode("ascii")
    except (OSError, UnicodeError) as exc:
        raise ArchitectureError(f"cannot read conventional GRUB environment: {exc}") from exc
    conventional = _parse_env_assignments(conventional_text, label="conventional")
    conventional_values = conventional.get(name, [])
    if len(conventional_values) > 1:
        raise ArchitectureError(f"duplicate {name} variables in conventional GRUB environment")
    block_values = conventional.get("env_block", [])
    if len(block_values) > 1 or (block_values and ENV_BLOCK_RE.fullmatch(block_values[0]) is None):
        raise ArchitectureError("invalid or ambiguous env_block descriptor")
    reserved_backend = bool(block_values)

    result = command_runner(["grub-editenv", str(grub_env), "list"])
    if getattr(result, "returncode", 0) != 0:
        raise ArchitectureError("grub-editenv could not list the combined environment")
    combined_text = getattr(result, "stdout", "") or ""
    combined = _parse_env_assignments(combined_text, label="combined")
    combined_values = combined.get(name, [])

    if not combined_values:
        if conventional_values:
            raise ArchitectureError(f"GRUB listing omitted conventional {name}")
        return GrubEnvValue(None, "absent")
    if len(combined_values) == 1:
        value = combined_values[0]
        if conventional_values == [value]:
            return GrubEnvValue(value, "conventional")
        if not conventional_values and reserved_backend:
            return GrubEnvValue(value, "reserved")
        raise ArchitectureError(f"GRUB {name} provenance is ambiguous")
    if len(combined_values) == 2:
        if not reserved_backend:
            raise ArchitectureError(f"duplicate {name} without a recognized reserved backend")
        if len(conventional_values) != 1 or combined_values[0] != conventional_values[0]:
            raise ArchitectureError(f"GRUB {name} precedence or provenance is ambiguous")
        return GrubEnvValue(combined_values[1], "reserved")
    raise ArchitectureError(f"duplicate {name} variables in GRUB environment stores")


def _regular_file(path: Path, label: str):
    if path.is_symlink() or not path.is_file():
        raise ArchitectureError(f"{label} is not a regular file: {path}")


def grub_entries(grub_cfg: Path) -> list[GrubEntry]:
    _regular_file(grub_cfg, "GRUB configuration")
    text = read_text_file(grub_cfg)
    entries = []
    for match in MENUENTRY_RE.finditer(text):
        generation = match.group(1)
        body = match.group(0)
        rootflags = ROOTFLAGS_RE.findall(body)
        if rootflags != [generation]:
            continue
        ids = ID_RE.findall(body)
        entry_id = f"synex-{ids[0]}" if len(ids) == 1 else None
        entries.append(GrubEntry(generation, entry_id))
    return entries


def read_grubenv_default(command_runner, grub_env: Path) -> str | None:
    resolved = read_grubenv_value(command_runner, grub_env, "synex_default")
    if resolved.value is None:
        return None
    match = DEFAULT_RE.fullmatch(resolved.value)
    if match is None:
        raise ArchitectureError(f"invalid synex_default value in GRUB environment: {resolved.value}")
    return match.group(1)


def read_default_state(command_runner, grub_cfg: Path, grub_env: Path) -> DefaultState:
    entries = grub_entries(grub_cfg)
    if not entries:
        raise ArchitectureError("GRUB contains no bootable Synex Immutable generation")
    pinned = read_grubenv_default(command_runner, grub_env)
    if pinned is None:
        return DefaultState("auto", entries[0].generation)
    expected_id = f"synex-{pinned}"
    for entry in entries:
        if entry.generation == pinned:
            if entry.entry_id != expected_id:
                raise ArchitectureError(
                    f"pinned default {pinned} is not published with stable GRUB id"
                )
            return DefaultState("pinned", pinned)
    raise ArchitectureError(f"pinned default generation is not published: {pinned}")


def validate_default_generation(state: DefaultState, available: set[str]):
    validate_generation_name(state.generation)
    if state.generation not in available:
        raise ArchitectureError(f"default generation does not exist: {state.generation}")


def set_grub_default(command_runner, grub_env: Path, generation: str):
    _regular_file(grub_env, "GRUB environment")
    command_runner(["grub-editenv", str(grub_env), "set", f"synex_default=synex-{generation}"])


def unset_grub_default(command_runner, grub_env: Path):
    _regular_file(grub_env, "GRUB environment")
    command_runner(["grub-editenv", str(grub_env), "unset", "synex_default"])


def restore_grub_default(command_runner, grub_env: Path, generation: str | None):
    if generation is None:
        unset_grub_default(command_runner, grub_env)
    else:
        set_grub_default(command_runner, grub_env, generation)


def grub_entry_matches(grub_cfg: Path, generation: str, *, stable_id: bool) -> bool:
    expected_id = f"synex-{generation}"
    for entry in grub_entries(grub_cfg):
        if entry.generation == generation and (not stable_id or entry.entry_id == expected_id):
            return True
    return False


# Only these variables belong to the active Health Check episode.
HEALTH_ENV_NAMES = ("synex_health_recovery", "synex_health_budget", "synex_health_episode")


def read_health_environment(command_runner, grub_env):
    return {name: read_grubenv_value(command_runner, grub_env, name).value
            for name in HEALTH_ENV_NAMES}


def write_health_environment(command_runner, grub_env, values):
    """Normalize only Health Check variables through grub-editenv.

    Write/clear the episode ID last. An interrupted transition cannot create
    a matching ID with a newly restored budget before the budget is durable.
    """
    for name in HEALTH_ENV_NAMES:
        wanted = values.get(name)
        actual = read_grubenv_value(command_runner, grub_env, name).value
        if actual == wanted:
            continue
        if wanted is None:
            command_runner(["grub-editenv", str(grub_env), "unset", name])
        else:
            command_runner(["grub-editenv", str(grub_env), "set", f"{name}={wanted}"])
        if read_grubenv_value(command_runner, grub_env, name).value != wanted:
            raise ArchitectureError(f"could not persist Health Check variable: {name}")


def health_attempts_remaining(command_runner, grub_env, episode):
    values = read_health_environment(command_runner, grub_env)
    if values["synex_health_episode"] != episode.episode_id:
        raise ArchitectureError("GRUB counter does not belong to the active episode")
    value = values["synex_health_budget"]
    if value == "0":
        return 0
    if not value or len(value) > episode.attempts or any(ch != "1" for ch in value):
        raise ArchitectureError("GRUB health attempt counter is missing or malformed")
    return len(value)
