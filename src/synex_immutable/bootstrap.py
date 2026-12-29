"""Installer bootstrap for the first immutable generation."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .btrfs import Btrfs
from .errors import ArchitectureError
from .health import GenerationIdentity, HealthStore
from .state import inspect_state_layout


def bootstrap_gen1(root_device: str, *, btrfs=None, health_store_factory=HealthStore):
    if not root_device or root_device.startswith("-"):
        raise ArchitectureError("a root block device is required for GEN1 bootstrap")
    btrfs = btrfs or Btrfs()
    with btrfs.mounted_top_level(root_device, readonly=False) as top:
        root = top / "@immutable-generations/gen-0001"
        state = top / "@immutable-state/gen-0001"
        grub = top / "@grub"
        if root.is_symlink() or not root.is_dir() or state.is_symlink() or not state.is_dir():
            raise ArchitectureError("GEN1 ROOT and STATE subvolumes must exist before bootstrap")
        if grub.is_symlink() or not grub.is_dir():
            raise ArchitectureError("persistent @grub subvolume must exist before GEN1 bootstrap")
        if btrfs.property_readonly(root) or btrfs.property_readonly(state):
            raise ArchitectureError("GEN1 bootstrap must run while ROOT and STATE are writable")
        layout = inspect_state_layout(state)
        if not layout.is_v2:
            raise ArchitectureError("GEN1 bootstrap requires complete STATE v2")
        identity = GenerationIdentity(
            "gen-0001",
            btrfs.subvolume_uuid(root),
            btrfs.subvolume_uuid(state),
        ).validate()
        store = health_store_factory(grub / "synex-health")
        metadata = store.generation_path("gen-0001")
        if store.is_confirmed(identity.root_uuid):
            raise ArchitectureError("GEN1 bootstrap found an unexpected prior confirmation marker")
        if store.read_episode() is not None:
            raise ArchitectureError("GEN1 bootstrap refuses to overwrite an existing health episode")
        if metadata.exists() or metadata.is_symlink():
            previous = store.read_generation("gen-0001")
            if previous != identity:
                raise ArchitectureError("GEN1 health metadata belongs to another subvolume identity")
        store.write_generation(identity)
        store.write_root_identity(root, identity.root_uuid, identity.state_uuid)
        return identity


def main(argv=None):
    parser = argparse.ArgumentParser(prog="synex-immutable-bootstrap-gen1")
    parser.add_argument("root_device", help="Btrfs device containing the generation stores")
    args = parser.parse_args(argv)
    try:
        identity = bootstrap_gen1(args.root_device)
        print(f"GEN1 identity registered: {identity.root_uuid} / {identity.state_uuid}")
        print("GEN1 remains unconfirmed until successful first-boot Verification.")
        return 0
    except Exception as exc:
        print(f"synex-immutable-bootstrap-gen1: ERROR: {exc}", file=sys.stderr)
        return 1
