"""Pure generation-name logic and generation enumeration helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .errors import ArchitectureError, UsageError


GENERATION_RE = re.compile(r"^gen-([0-9]{4})$")
DELETE_SELECTOR_RE = re.compile(r"^(?:[0-9]{4}|[0-9]{4}-[0-9]{4})$")


def validate_generation_name(name: str) -> str:
    """Return *name* if it is the only accepted generation representation."""

    if not isinstance(name, str) or GENERATION_RE.fullmatch(name) is None:
        raise UsageError("generation must match gen-[0-9]{4}")
    return name


def generation_number(name: str) -> int:
    validate_generation_name(name)
    return int(name[4:])


def format_generation(number: int) -> str:
    if not isinstance(number, int) or isinstance(number, bool):
        raise UsageError("generation number must be an integer")
    if number < 0 or number > 9999:
        raise UsageError("generation number is outside the supported range gen-0000..gen-9999")
    return f"gen-{number:04d}"


def validate_generation_delete_selector(selector: str) -> str:
    """Validate the public selector accepted by ``gen-delete``."""

    if not isinstance(selector, str):
        raise UsageError("selector must be NNNN, NNNN-NNNN, or all")
    if selector == "all":
        return selector
    if DELETE_SELECTOR_RE.fullmatch(selector) is None:
        raise UsageError("selector must be NNNN, NNNN-NNNN, or all")
    if "-" in selector:
        start, end = (int(value) for value in selector.split("-", 1))
        if start > end:
            raise UsageError("generation selector range must be ascending")
    return selector


def sort_generation_names(names):
    validated = [validate_generation_name(name) for name in names]
    return sorted(validated, key=generation_number)


def next_generation_name(names) -> str:
    numbers = [generation_number(name) for name in names]
    next_number = (max(numbers) + 1) if numbers else 0
    if next_number > 9999:
        raise UsageError("no generation identifiers remain after gen-9999")
    return format_generation(next_number)


def generation_directories(path: Path):
    """List generation directories and reject malformed generation entries."""

    if not path.is_dir():
        raise ArchitectureError(f"missing generation directory: {path}")
    names = []
    for entry in path.iterdir():
        if entry.is_symlink():
            raise ArchitectureError(f"symbolic link in generation store: {entry.name}")
        if not entry.is_dir():
            raise ArchitectureError(f"unexpected non-directory in generation store: {entry.name}")
        try:
            validate_generation_name(entry.name)
        except UsageError as exc:
            raise ArchitectureError(f"invalid generation entry: {entry.name}") from exc
        names.append(entry.name)
    return sort_generation_names(names)


@dataclass(frozen=True)
class GenerationRecord:
    name: str
    root_exists: bool
    state_exists: bool
    root_readonly: bool | None
    state_readonly: bool | None
    current: bool

    @property
    def pending(self):
        return (
            self.root_exists
            and self.state_exists
            and not self.current
            and self.root_readonly is False
        )
