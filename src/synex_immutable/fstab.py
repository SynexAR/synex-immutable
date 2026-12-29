"""Strict, small fstab parser used for generation transitions."""

from __future__ import annotations

import re

from .errors import UsageError
from .generations import validate_generation_name


def _active_fields(line: str):
    content = line.split("#", 1)[0].strip()
    return content.split() if content else []


def _root_entries(text: str):
    entries = []
    for index, line in enumerate(text.splitlines(keepends=True)):
        fields = _active_fields(line)
        if len(fields) < 4:
            continue
        if fields[1] == "/" and fields[2] == "btrfs":
            options = fields[3].split(",")
            subvolumes = [option[len("subvol=") :] for option in options if option.startswith("subvol=")]
            entries.append((index, line, fields, options, subvolumes))
    return entries


def root_entry(text: str, expected_generation: str):
    """Return the sole root btrfs entry if it targets expected_generation."""

    validate_generation_name(expected_generation)
    entries = _root_entries(text)
    if len(entries) != 1:
        raise UsageError(f"fstab must contain exactly one btrfs root entry (found {len(entries)})")
    entry = entries[0]
    _, _, _, options, subvolumes = entry
    expected_subvolume = f"/@immutable-generations/{expected_generation}"
    if subvolumes != [expected_subvolume]:
        raise UsageError("fstab root entry does not point to the expected generation")
    if "ro" not in options:
        raise UsageError("fstab root entry must contain ro")
    if "rw" in options:
        raise UsageError("fstab root entry cannot contain rw")
    return entry


def modify_root_subvolume(text: str, source_generation: str, target_generation: str) -> str:
    """Change exactly one validated root subvolume while preserving its ro flag."""

    validate_generation_name(source_generation)
    validate_generation_name(target_generation)
    index, line, _, _, _ = root_entry(text, source_generation)
    old = f"subvol=/@immutable-generations/{source_generation}"
    new = f"subvol=/@immutable-generations/{target_generation}"
    if line.count(old) != 1:
        raise UsageError("fstab root entry does not contain exactly one source subvolume")
    replacement = line.replace(old, new, 1)
    lines = text.splitlines(keepends=True)
    lines[index] = replacement
    result = "".join(lines)
    root_entry(result, target_generation)
    return result

