"""Three-way, fail-closed synchronization of generation-local /etc."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from .config import CONFIG_RELATIVE
from .errors import ArchitectureError, SynexError
from .fstab import modify_root_subvolume, root_entry


ACCOUNT_FILES = frozenset(("passwd", "shadow", "group", "gshadow", "subuid", "subgid"))
BOOT_CONFIG = ("initramfs-tools", "crypttab", "cryptsetup-initramfs")


def _conflict(message):
    raise ArchitectureError(
        "Account database synchronization conflict. " + message
        + ". The generation remains pending; discard it and create a new one "
        "using the current active configuration."
    )


def _records(data: bytes | None, name: str):
    if data is None:
        return {}, []
    try:
        lines = data.decode("utf-8", "surrogateescape").splitlines(keepends=True)
    except UnicodeError:
        _conflict(f"unreadable {name} database")
    records = {}
    order = []
    for line in lines:
        if not line.strip() or line.startswith("#"):
            _conflict(f"unsupported blank or comment record in {name}")
        identity = line.split(":", 1)[0]
        key = ":".join(line.split(":", 2)[:2]) if name in ("subuid", "subgid") else identity
        if not key or key in records:
            _conflict(f"duplicate or invalid identity {key!r} in {name}")
        records[key] = line
        order.append(key)
    return records, order


def _validate_accounts(files: dict[str, bytes | None], base: dict[str, bytes | None]):
    parsed = {name: _records(files.get(name), name)[0] for name in ACCOUNT_FILES}
    baseline = {name: _records(base.get(name), name)[0] for name in ACCOUNT_FILES}
    for name, index, label in (("passwd", 2, "UID"), ("group", 2, "GID")):
        used = {}
        for identity, line in parsed[name].items():
            fields = line.rstrip("\n").split(":")
            try:
                value = int(fields[index])
            except (IndexError, ValueError):
                _conflict(f"invalid {label} for {identity} in {name}")
            if value in used and used[value] != identity:
                prior = used[value]
                try:
                    old_prior = int(baseline[name][prior].rstrip("\n").split(":")[index])
                    old_identity = int(baseline[name][identity].rstrip("\n").split(":")[index])
                except (KeyError, IndexError, ValueError):
                    old_prior = old_identity = None
                if old_prior != value or old_identity != value:
                    _conflict(f"{label} {value} shared by {prior} and {identity}")
            used[value] = identity
    for name, owner, id_index in (("subuid", "passwd", 2), ("subgid", "passwd", 2)):
        def owner_maps(records):
            by_id = {}
            for record in records.values():
                fields = record.rstrip("\n").split(":")
                try:
                    by_id[int(fields[id_index])] = fields[0]
                except (IndexError, ValueError):
                    _conflict(f"invalid numeric identity in {owner}")
            return by_id

        owner_by_id = owner_maps(parsed[owner])
        baseline_owner_by_id = owner_maps(baseline[owner])
        for record_key, line in parsed[name].items():
            identity = record_key.split(":", 1)[0]
            fields = line.rstrip("\n").split(":")
            if len(fields) != 3:
                _conflict(f"invalid subordinate range record in {name}")
            valid_owner = identity in parsed[owner]
            baseline_valid_owner = identity in baseline[owner]
            if identity.isdigit():
                valid_owner = int(identity) in owner_by_id
                baseline_valid_owner = int(identity) in baseline_owner_by_id
            if not valid_owner:
                baseline_records = baseline[name]
                if record_key not in baseline_records or baseline_valid_owner:
                    _conflict(f"{name} identity {identity} has no {owner} record")
    for name, owner in (("shadow", "passwd"), ("gshadow", "group")):
        for identity, line in parsed[name].items():
            if identity not in parsed[owner] and (
                identity not in baseline[name] or identity in baseline[owner]
            ):
                _conflict(f"{name} identity {identity} has no {owner} record")
    for owner, secret in (("passwd", "shadow"), ("group", "gshadow")):
        if files.get(secret) is not None:
            for identity in parsed[owner]:
                if (identity not in parsed[secret] and
                        (identity not in baseline[owner] or identity in baseline[secret])):
                    _conflict(f"{owner} identity {identity} has no {secret} record")
    for group_name, line in parsed["group"].items():
        fields = line.rstrip("\n").split(":")
        if len(fields) != 4:
            _conflict(f"invalid group record for {group_name}")
        old_line = baseline["group"].get(group_name)
        old_fields = old_line.rstrip("\n").split(":") if old_line else []
        for member in filter(None, fields[3].split(",")):
            if member not in parsed["passwd"]:
                existed_as_bad_reference = (
                    len(old_fields) == 4
                    and member in old_fields[3].split(",")
                    and member not in baseline["passwd"]
                )
                if not existed_as_bad_reference:
                    _conflict(f"group {group_name} references missing user {member}")
    for group_name, line in parsed["gshadow"].items():
        fields = line.rstrip("\n").split(":")
        if len(fields) != 4:
            _conflict(f"invalid gshadow record for {group_name}")
        old_line = baseline["gshadow"].get(group_name)
        old_fields = old_line.rstrip("\n").split(":") if old_line else []
        for member in filter(None, ",".join((fields[2], fields[3])).split(",")):
            if member not in parsed["passwd"]:
                existed_as_bad_reference = (
                    len(old_fields) == 4
                    and member in ",".join((old_fields[2], old_fields[3])).split(",")
                    and member not in baseline["passwd"]
                )
                if not existed_as_bad_reference:
                    _conflict(f"gshadow {group_name} references missing user {member}")
    def group_ids(records):
        values = set()
        for identity, line in records.items():
            try:
                values.add(int(line.rstrip("\n").split(":")[2]))
            except (IndexError, ValueError):
                _conflict(f"invalid GID for {identity} in group")
        return values

    gids = group_ids(parsed["group"])
    baseline_gids = group_ids(baseline["group"])
    for identity, line in parsed["passwd"].items():
        try:
            gid = int(line.split(":")[3])
        except (IndexError, ValueError):
            _conflict(f"invalid primary GID for {identity}")
        if gid not in gids:
            old_line = baseline["passwd"].get(identity)
            try:
                old_gid = int(old_line.rstrip("\n").split(":")[3]) if old_line else None
            except (IndexError, ValueError):
                old_gid = None
            if old_gid != gid or gid in baseline_gids:
                _conflict(f"primary GID {gid} of {identity} has no group")
    for name in ("subuid", "subgid"):
        spans = []
        for record, line in parsed[name].items():
            identity = record.split(":", 1)[0]
            fields = line.rstrip("\n").split(":")
            try:
                start, length = int(fields[1]), int(fields[2])
            except (IndexError, ValueError):
                _conflict(f"invalid subordinate range for {identity} in {name}")
            if start < 0 or length <= 0:
                _conflict(f"invalid subordinate range for {identity} in {name}")
            for old_start, old_end, old_identity in spans:
                if start < old_end and old_start < start + length:
                    old_key = f"{old_identity}:{old_start}"
                    new_key = record
                    if (baseline[name].get(old_key) != parsed[name].get(old_key)
                            or baseline[name].get(new_key) != line):
                        _conflict(f"overlapping {name} ranges for {identity} and {old_identity}")
            spans.append((start, start + length, identity))


def merge_accounts(base: dict[str, bytes | None], source: dict[str, bytes | None],
                   target: dict[str, bytes | None]) -> dict[str, bytes | None]:
    """Merge account records by identity; validate the complete resulting set."""
    result = {}
    for name in ACCOUNT_FILES:
        if name in ("passwd", "shadow", "group", "gshadow") and base.get(name) is not None:
            if source.get(name) is None or target.get(name) is None:
                _conflict(f"missing {name} database")
        before, _ = _records(base.get(name), name)
        active, active_order = _records(source.get(name), name)
        pending, pending_order = _records(target.get(name), name)
        merged = {}
        for identity in set(before) | set(active) | set(pending):
            old, left, right = before.get(identity), active.get(identity), pending.get(identity)
            if left == old:
                value = right
            elif right == old or left == right:
                value = left
            else:
                _conflict(f"incompatible {name} identity {identity}")
            if value is not None:
                merged[identity] = value
        ordered = list(dict.fromkeys(pending_order + active_order))
        result[name] = "".join(merged[key] for key in ordered if key in merged).encode(
            "utf-8", "surrogateescape"
        ) if (source.get(name) is not None or target.get(name) is not None) else None
    _validate_accounts(result, base)
    return result


@dataclass(frozen=True)
class Entry:
    kind: str
    signature: tuple

    @property
    def content_signature(self):
        return self.kind, self.signature[0]

    @property
    def metadata_signature(self):
        value, mode, uid, gid, _mtime, nlink, xattrs = self.signature
        return mode, uid, gid, nlink, xattrs


def _same_content(left: Entry | None, right: Entry | None) -> bool:
    if left is None or right is None:
        return left is right
    return left.content_signature == right.content_signature


def _metadata_changed(source: Entry | None, base: Entry | None) -> bool:
    if source is None or base is None:
        return source is not base
    return source.metadata_signature != base.metadata_signature


def _entry(path: Path) -> Entry:
    metadata = path.lstat()
    mode = metadata.st_mode
    if stat.S_ISDIR(mode):
        kind, value = "dir", None
    elif stat.S_ISREG(mode):
        kind, value = "file", hashlib.sha256(path.read_bytes()).hexdigest()
    elif stat.S_ISLNK(mode):
        kind, value = "link", os.readlink(path)
    else:
        raise ArchitectureError(f"unsupported filesystem object in /etc: {path}")
    try:
        xattrs = tuple(sorted((key, os.getxattr(path, key, follow_symlinks=False))
                              for key in os.listxattr(path, follow_symlinks=False)))
    except OSError as exc:
        raise ArchitectureError(f"cannot inspect /etc metadata: {path}: {exc}") from exc
    return Entry(kind, (value, stat.S_IMODE(mode), metadata.st_uid, metadata.st_gid,
                        metadata.st_mtime_ns, metadata.st_nlink, xattrs))


def inventory(root: Path) -> dict[str, Entry]:
    if root.is_symlink() or not root.is_dir():
        raise ArchitectureError(f"/etc snapshot is not a directory: {root}")
    result = {}
    def visit(directory: Path, relative: str):
        for child in directory.iterdir():
            name = f"{relative}/{child.name}" if relative else child.name
            entry = _entry(child)
            result[name] = entry
            if entry.kind == "dir":
                visit(child, name)
    visit(root, "")
    return result


def _safe(root: Path, relative: str) -> Path:
    current = root
    for component in Path(relative).parts[:-1]:
        current = current / component
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise ArchitectureError(f"unsafe /etc path: {relative}")
    return root / relative


def _apply_entry(source: Path, target: Path, kind: str):
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind == "dir":
        target.mkdir(exist_ok=True)
    elif kind == "link":
        target.symlink_to(os.readlink(source))
    else:
        shutil.copy2(source, target, follow_symlinks=False)
    if os.geteuid() == 0:
        metadata = source.lstat()
        os.chown(target, metadata.st_uid, metadata.st_gid, follow_symlinks=False)
    shutil.copystat(source, target, follow_symlinks=False)


def _apply_metadata(source: Path, target: Path):
    metadata = source.lstat()
    if os.geteuid() == 0:
        os.chown(target, metadata.st_uid, metadata.st_gid, follow_symlinks=False)
    shutil.copystat(source, target, follow_symlinks=False)


class MergePlan:
    def __init__(self, base: Path, source: Path, target: Path,
                 origin: str, destination: str):
        self.base, self.source, self.target = base, source, target
        self.before = inventory(base)
        self.active = inventory(source)
        self.pending = inventory(target)
        self.actions = {}
        # Synex policy is generation-local from create onward. Do not import
        # SOURCE changes, including metadata or an accidental deletion.
        config_parent = str(Path(CONFIG_RELATIVE).parent)
        pending_parent = self.pending.get(config_parent)
        if pending_parent is not None and pending_parent.kind != "dir":
            raise ArchitectureError("unsafe pending Synex configuration directory")
        pending_config = self.pending.get(CONFIG_RELATIVE)
        if pending_config is not None:
            if pending_config.kind != "file" or pending_config.signature[5] != 1:
                raise ArchitectureError("pending Synex configuration must be a regular, unlinked file")
        active_parent = self.active.get(config_parent)
        before_parent = self.before.get(config_parent)
        if (not _same_content(active_parent, before_parent)
                and (active_parent is None or active_parent.kind != "dir")
                and (pending_config is not None or active_parent is not None)):
            raise ArchitectureError("SOURCE directory change would invalidate pending Synex configuration")
        account_base, account_source, account_target = {}, {}, {}
        for name in ACCOUNT_FILES:
            for tree, entries, values in ((base, self.before, account_base),
                                           (source, self.active, account_source),
                                           (target, self.pending, account_target)):
                path = tree / name
                if name in entries and entries[name].kind != "file":
                    _conflict(f"unsupported {name} filesystem object")
                values[name] = path.read_bytes() if name in entries else None
        self.accounts = merge_accounts(account_base, account_source, account_target)
        for name in sorted(set(self.before) | set(self.active) | set(self.pending)):
            if name == CONFIG_RELATIVE:
                continue
            if name in ACCOUNT_FILES:
                left, right = self.accounts[name], account_target[name]
                before_entry, source_entry = self.before.get(name), self.active.get(name)
                source_metadata_changed = _metadata_changed(source_entry, before_entry)
                if left != right or source_metadata_changed:
                    self.actions[name] = ("account", (left, source_metadata_changed))
                continue
            old, left, right = self.before.get(name), self.active.get(name), self.pending.get(name)
            if name == "fstab":
                if left is None or left.kind != "file" or right is None or right.kind != "file":
                    raise ArchitectureError("fstab must remain a regular file in SOURCE and TARGET")
                source_text = (source / name).read_text(encoding="utf-8")
                root_entry(source_text, origin)
                root_entry((target / name).read_text(encoding="utf-8"), destination)
                if not _same_content(left, old):
                    updated = modify_root_subvolume(source_text, origin, destination)
                    source_metadata_changed = _metadata_changed(left, old)
                    if updated != (target / name).read_text(encoding="utf-8") or source_metadata_changed:
                        self.actions[name] = (
                            "fstab", (updated.encode("utf-8"), source_metadata_changed)
                        )
                continue
            source_content_changed = not _same_content(left, old)
            if not source_content_changed:
                if (_metadata_changed(left, old) and left is not None and right is not None
                        and left.kind == right.kind):
                    self.actions[name] = ("metadata", None)
                continue
            if _same_content(left, right):
                if (_metadata_changed(left, old) and left is not None and right is not None
                        and left.kind == right.kind):
                    self.actions[name] = ("metadata", None)
                continue
            if old is not None and old.kind == "dir" and (left is None or left.kind != "dir"):
                descendants = [item for item in self.pending if item.startswith(name + "/")]
                if any(self.pending[item] != self.before.get(item) for item in descendants):
                    raise ArchitectureError(f"ambiguous /etc directory deletion: {name}")
            if left is not None and left.kind == "dir" and right is not None and right.kind != "dir":
                raise ArchitectureError(f"ambiguous /etc type change: {name}")
            if right is not None and right.kind == "dir" and (left is None or left.kind != "dir"):
                descendants = [item for item in self.pending if item.startswith(name + "/")]
                if any(self.pending[item] != self.before.get(item) for item in descendants):
                    raise ArchitectureError(f"ambiguous /etc directory replacement: {name}")
            self.actions[name] = ("source", left)
        hardlink_groups = {}
        for name, entry in self.active.items():
            if name == CONFIG_RELATIVE or entry.kind != "file":
                continue
            source_path = self.source / name
            metadata = source_path.stat()
            if metadata.st_nlink > 1:
                hardlink_groups.setdefault((metadata.st_dev, metadata.st_ino), []).append(name)
        for members in hardlink_groups.values():
            if not any(self.actions.get(name, (None,))[0] in ("source", "metadata")
                       for name in members):
                continue
            for name in members:
                source_entry = self.active[name]
                target_entry = self.pending.get(name)
                if target_entry is not None and _same_content(source_entry, target_entry):
                    self.actions[name] = ("source", source_entry)
        self.regenerate_initramfs = any(
            name == prefix or name.startswith(prefix + "/")
            for name in self.actions for prefix in BOOT_CONFIG
        )
        for name in self.actions:
            parents = Path(name).parts[:-1]
            for index in range(1, len(parents) + 1):
                parent = "/".join(parents[:index])
                if self.pending.get(parent) is not None and self.pending[parent].kind == "link":
                    raise ArchitectureError(f"unsafe /etc path: {name}")
        self.report = tuple(
            (name, "account merge" if operation == "account" else
             "SOURCE fstab adapted to TARGET" if operation == "fstab" else
             "SOURCE metadata applied" if operation == "metadata" else
             "SOURCE precedence" if self.pending.get(name) != self.before.get(name)
             else "SOURCE change")
            for name, (operation, _value) in sorted(self.actions.items())
        )
        if (not _same_content(self.active.get(CONFIG_RELATIVE), self.before.get(CONFIG_RELATIVE))
                or _metadata_changed(self.active.get(CONFIG_RELATIVE), self.before.get(CONFIG_RELATIVE))):
            self.report = tuple(sorted((*self.report, (CONFIG_RELATIVE, "TARGET configuration preserved"))))

    def apply(self):
        hardlinks = {}
        for name in sorted(self.actions, key=lambda item: (-item.count("/"), item)):
            action, value = self.actions[name]
            if action in ("account", "fstab", "metadata"):
                continue
            destination = _safe(self.target, name)
            if destination.is_dir() and not destination.is_symlink() and value is not None and value.kind == "dir":
                continue
            if destination.is_dir() and not destination.is_symlink():
                destination.rmdir()  # Reject TARGET-only contents instead of deleting them.
            elif destination.exists() or destination.is_symlink():
                destination.unlink()
        for name in sorted(self.actions, key=lambda item: (item.count("/"), item)):
            action, value = self.actions[name]
            destination = _safe(self.target, name)
            if action == "metadata":
                _apply_metadata(self.source / name, destination)
                continue
            if action in ("account", "fstab"):
                value, copy_metadata = value
                if value is None:
                    if destination.exists():
                        destination.unlink()
                    continue
                origin = self.source / name
                existing = destination.exists()
                if not existing or destination.read_bytes() != value:
                    destination.write_bytes(value)
                if copy_metadata or not existing:
                    shutil.copystat(origin, destination, follow_symlinks=False)
                    if os.geteuid() == 0:
                        metadata = origin.lstat()
                        os.chown(destination, metadata.st_uid, metadata.st_gid)
                continue
            if value is not None:
                origin = self.source / name
                if value.kind == "file" and origin.stat().st_nlink > 1:
                    key = (origin.stat().st_dev, origin.stat().st_ino)
                    if key in hardlinks:
                        os.link(hardlinks[key], destination)
                        continue
                    hardlinks[key] = destination
                _apply_entry(origin, destination, value.kind)


class Syncpoint:
    """Persistent, generation-scoped BASE and rollback snapshots outside the stores."""

    def __init__(self, top: Path, generation: str, btrfs):
        self.top = top
        self.generation = generation
        self.btrfs = btrfs
        self.store = top / "@immutable-syncpoints"
        self.path = self.store / generation

    def _metadata(self):
        if not re.fullmatch(r"gen-[0-9]{4}", self.generation):
            raise ArchitectureError(f"invalid syncpoint generation name: {self.generation}")
        metadata = self.path / "metadata.json"
        if self.path.is_symlink() or metadata.is_symlink() or not metadata.is_file():
            raise ArchitectureError(
                f"missing or invalid syncpoint for {self.generation}; discard and create again"
            )
        try:
            value = json.loads(metadata.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise ArchitectureError(f"invalid syncpoint for {self.generation}; discard and create again") from exc
        if (not isinstance(value, dict) or value.get("version") != 1
                or value.get("generation") != self.generation
                or value.get("phase") not in
                ("ready", "applying", "restoring", "publishing", "committed", "deleting")):
            raise ArchitectureError(f"invalid syncpoint for {self.generation}; discard and create again")
        return value

    def _save(self, value):
        temporary = self.path / "metadata.tmp"
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(value, sort_keys=True))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, self.path / "metadata.json")
        descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def create(self, origin_root: Path, origin_state: Path, target_root: Path,
               target_state: Path, source_generation: str):
        if self.path.exists() or self.path.is_symlink():
            raise ArchitectureError(f"syncpoint already exists for {self.generation}")
        if self.store.is_symlink():
            raise ArchitectureError("syncpoint store must not be a symlink")
        self.store.mkdir(mode=0o700, exist_ok=True)
        if self.store.is_symlink():
            raise ArchitectureError("syncpoint store must not be a symlink")
        self.store.chmod(0o700)
        self.path.mkdir(mode=0o700)
        try:
            self.btrfs.snapshot(target_state, self.path / "base")
            self.btrfs.set_readonly(self.path / "base", True)
            self._save({
                "version": 1,
                "generation": self.generation,
                "source_generation": source_generation,
                "origin_root_uuid": self.btrfs.subvolume_uuid(origin_root),
                "origin_state_uuid": self.btrfs.subvolume_uuid(origin_state),
                "target_root_uuid": self.btrfs.subvolume_uuid(target_root),
                "target_state_uuid": self.btrfs.subvolume_uuid(target_state),
                "phase": "ready",
            })
            os.sync()
        except Exception:
            self.remove()
            raise

    def validate(self, source_generation: str, origin_root: Path, origin_state: Path,
                 target_root: Path, target_state: Path):
        data = self.validate_origin(source_generation, origin_root, origin_state)
        if ((self.path / "base").is_symlink() or not (self.path / "base/etc").is_dir()
                or (self.path / "base/etc").is_symlink()):
            raise ArchitectureError(f"invalid syncpoint BASE for {self.generation}; discard and create again")
        expected = {
            "target_root_uuid": self.btrfs.subvolume_uuid(target_root),
            "target_state_uuid": self.btrfs.subvolume_uuid(target_state),
        }
        for key, value in expected.items():
            if data.get(key) != value:
                raise ArchitectureError(
                    f"syncpoint {key} mismatch for {self.generation}; discard and create again"
                )
        return data

    def validate_origin(self, source_generation: str, origin_root: Path,
                        origin_state: Path):
        data = self._metadata()
        expected = {
            "source_generation": source_generation,
            "origin_root_uuid": self.btrfs.subvolume_uuid(origin_root),
            "origin_state_uuid": self.btrfs.subvolume_uuid(origin_state),
        }
        for key, value in expected.items():
            if data.get(key) != value:
                raise ArchitectureError(
                    f"syncpoint {key} mismatch for {self.generation}; discard and create again"
                )
        return data

    def phase(self) -> str:
        return self._metadata()["phase"]

    def validate_for_removal(self, target_root: Path, target_state: Path,
                              allowed_phases: set[str]):
        data = self.validate_pair(target_root, target_state,
                                  allow_restoring="restoring" in allowed_phases)
        if data["phase"] not in allowed_phases:
            if data["phase"] == "publishing":
                raise ArchitectureError(
                    f"generation {self.generation} may still be published in GRUB; "
                    "inspect or recover GRUB before deleting it"
                )
            raise ArchitectureError(
                f"syncpoint for {self.generation} is in phase {data['phase']} and "
                "cannot be removed safely"
            )
        return data

    def mark_deleting(self):
        data = self._metadata()
        if data["phase"] != "committed":
            raise ArchitectureError(
                f"syncpoint for {self.generation} is not committed for deletion"
            )
        data["phase"] = "deleting"
        self._save(data)
        os.sync()

    def validate_remaining_subvolumes(self, target_root: Path, target_state: Path):
        data = self._metadata()
        if data["phase"] != "deleting":
            raise ArchitectureError(f"syncpoint for {self.generation} is not being deleted")
        for key, path in (("target_root_uuid", target_root),
                          ("target_state_uuid", target_state)):
            if path.exists() and data.get(key) != self.btrfs.subvolume_uuid(path):
                raise ArchitectureError(
                    f"syncpoint {key} mismatch while recovering deletion of {self.generation}"
                )
        return data

    @classmethod
    def cleanup_deleted_orphan(cls, top: Path, generation: str, btrfs,
                               root_store: Path, state_store: Path):
        """Remove only a committed syncpoint whose generation pair is gone."""
        if not re.fullmatch(r"gen-[0-9]{4}", generation):
            raise ArchitectureError(f"invalid syncpoint generation name: {generation}")
        syncpoint = cls(top, generation, btrfs)
        if not (syncpoint.path.exists() or syncpoint.path.is_symlink()):
            return False
        if (root_store / generation).exists() or (state_store / generation).exists():
            raise ArchitectureError(
                f"cannot clean syncpoint for {generation} while a generation subvolume remains"
            )
        metadata = syncpoint._metadata()
        required = ("source_generation", "origin_root_uuid", "origin_state_uuid",
                    "target_root_uuid", "target_state_uuid")
        if (metadata["phase"] != "committed"
                or not re.fullmatch(r"gen-[0-9]{4}", metadata.get("source_generation", ""))
                or any(not metadata.get(key) for key in required)):
            raise ArchitectureError(
                f"orphan syncpoint for {generation} is not a verified committed reference"
            )
        syncpoint.remove()
        return True

    def validate_pair(self, target_root: Path, target_state: Path,
                      *, allow_restoring=False):
        data = self._metadata()
        if data["phase"] == "restoring" and allow_restoring:
            return data
        for key, path in (("target_root_uuid", target_root),
                          ("target_state_uuid", target_state)):
            if data.get(key) != self.btrfs.subvolume_uuid(path):
                raise ArchitectureError(
                    f"syncpoint {key} mismatch for {self.generation}; "
                    "recovery references require administrative review"
                )
        return data

    def capture_source(self, source_state: Path):
        data = self._metadata()
        if data["phase"] != "ready":
            raise ArchitectureError(f"syncpoint for {self.generation} is not ready for planning")
        self._clear_transient()
        try:
            self.btrfs.snapshot(source_state, self.path / "source")
            self.btrfs.set_readonly(self.path / "source", True)
            os.sync()
        except Exception:
            self.clear_source()
            raise

    def begin_apply(self, target_root: Path, target_state: Path):
        data = self._metadata()
        if data["phase"] != "ready" or not (self.path / "source").is_dir():
            raise ArchitectureError(f"syncpoint for {self.generation} is not ready to apply")
        try:
            self.btrfs.snapshot(target_root, self.path / "rollback-root")
            self.btrfs.snapshot(target_state, self.path / "rollback-state")
            data["phase"] = "applying"
            self._save(data)
            os.sync()
        except Exception as exc:
            try:
                current = self._metadata()
                if current["phase"] == "applying":
                    current["phase"] = "ready"
                    self._save(current)
                    os.sync()
                self._clear_transient()
            except Exception as cleanup:
                raise SynexError(
                    f"could not prepare /etc rollback snapshots: {exc}; "
                    f"syncpoint cleanup failed: {cleanup}"
                ) from exc
            raise

    def capture(self, source_state: Path, target_root: Path, target_state: Path):
        """Compatibility helper for tests and internal callers needing both phases."""
        self.capture_source(source_state)
        self.begin_apply(target_root, target_state)

    def mark_publishing(self):
        data = self._metadata()
        if data["phase"] != "applying":
            raise ArchitectureError("syncpoint is not ready for GRUB publication")
        data["phase"] = "publishing"
        self._save(data)
        os.sync()

    def mark_committed(self):
        data = self._metadata()
        if data["phase"] != "publishing":
            raise ArchitectureError("syncpoint is not publishing")
        data["phase"] = "committed"
        self._save(data)
        os.sync()

    def mark_unpublished(self):
        data = self._metadata()
        if data["phase"] not in ("publishing", "committed"):
            raise ArchitectureError("syncpoint is not in GRUB publication")
        data["phase"] = "applying"
        self._save(data)
        os.sync()

    def clear_source(self):
        path = self.path / "source"
        if path.exists():
            self.btrfs.set_readonly(path, False)
            self.btrfs.delete_subvolume(path)

    def restore(self, target_root: Path, target_state: Path):
        data = self._metadata()
        if data["phase"] == "committed":
            raise ArchitectureError("committed syncpoint cannot restore a sealed generation")
        if data["phase"] == "publishing":
            raise ArchitectureError(
                "seal was interrupted during GRUB publication; inspect GRUB and the pending "
                "generation before retrying"
            )
        if data["phase"] == "ready":
            return
        if data["phase"] not in ("applying", "restoring"):
            raise ArchitectureError(f"unsupported syncpoint phase: {data['phase']}")
        if data["phase"] == "applying":
            data["phase"] = "restoring"
            self._save(data)
            os.sync()
        for destination, backup in (
            (target_root, self.path / "rollback-root"),
            (target_state, self.path / "rollback-state"),
        ):
            if not backup.is_dir():
                raise ArchitectureError(f"missing syncpoint rollback snapshot: {backup}")
            if destination.exists():
                self.btrfs.set_readonly(destination, False)
                self.btrfs.delete_subvolume(destination)
            self.btrfs.snapshot(backup, destination)
        data["target_root_uuid"] = self.btrfs.subvolume_uuid(target_root)
        data["target_state_uuid"] = self.btrfs.subvolume_uuid(target_state)
        data["phase"] = "ready"
        self._save(data)
        os.sync()
        self._clear_transient()

    def _clear_transient(self):
        for name in ("source", "rollback-root", "rollback-state"):
            path = self.path / name
            if path.exists():
                self.btrfs.set_readonly(path, False)
                self.btrfs.delete_subvolume(path)

    def remove(self):
        if not self.path.exists():
            return
        self._clear_transient()
        base = self.path / "base"
        if base.exists():
            self.btrfs.set_readonly(base, False)
            self.btrfs.delete_subvolume(base)
        for name in ("metadata.json", "metadata.tmp"):
            path = self.path / name
            if path.exists():
                path.unlink()
        self.path.rmdir()
