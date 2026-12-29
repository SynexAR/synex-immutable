# Synex Immutable

`synex-immutable` is the transactional and generation-management engine for **Synex 13 Immutable**.

The edition uses Btrfs to keep the operating system in coherent, bootable generations. The active generation runs with a read-only root, while `/etc` and the administrative dpkg/APT state remain paired with that same generation through STATE v2.

## Status

Package version: `0.4.0-1`

0.4.0-1 preserves the existing transactional architecture and adds per-boot Verification, durable generation confirmation, and optional protected boot attempts with fallback to the confirmed source.

## Mental model

Synex Immutable distinguishes four concepts:

```text
ACTIVE   generation running now
DEFAULT  generation GRUB will select for the next normal boot
SEALED   valid, read-only, bootable generation
PENDING  single read-write generation prepared for modifications
```

ACTIVE and DEFAULT may differ.

Btrfs is the storage mechanism; the generation is the administrative unit of the system.

> Synex Immutable does not manage snapshots: it manages complete, controlled system states.

## Commands

### Status and inspection

```text
synex-immutable status
synex-immutable list
```

### Transaction lifecycle

```text
synex-immutable create
synex-immutable config-edit
synex-immutable apt update
synex-immutable apt install <package|/absolute/path/package.deb>
synex-immutable apt remove <package>
synex-immutable apt purge <package>
synex-immutable apt upgrade
synex-immutable apt full-upgrade
synex-immutable seal [gen-NNNN]
synex-immutable discard [gen-NNNN]
```

`seal` and `discard` may omit the identifier: Synex automatically resolves the single existing pending generation. The explicit form remains available.

## Health Check

On each real boot, `synex-immutable-health-check.service` verifies the architecture, readiness of the expected target, the local graphical session when applicable, and units listed in `REQUIRED_SERVICES`. Verification is bounded by `HEALTH_CHECK_TIMEOUT`. `SYNEX_HEALTH_CHECKS=DISABLED` disables only target and desktop checks; required units are still checked.

A generation is confirmed only after successful Verification durably records a marker tied to the root's actual Btrfs UUID. Catalogs, last-boot results, and episodes live under `/boot/grub/synex-health`; `status` distinguishes the current boot result from the previous recorded result.

```ini
KEEP_GENERATIONS=5
SYNEX_HEALTH_CHECKS=ENABLED
HEALTH_CHECK_TIMEOUT=120
BOOT_ATTEMPTS=3
REQUIRED_SERVICES=""
```

Early attempt counting and automatic fallback are enabled only when Synex recognizes GRUB 2.14 on direct Btrfs storage and its reserved environment block. With LUKS2 or uncertain capability, Synex retains Verification and diagnostics but does not retry or reboot automatically. `gen-default` remains available for manual selection.

Fallback selects the source generation and UUIDs recorded when the transaction was created; it does not assume the source has the immediately preceding number. The candidate remains protected during its episode, and the source remains protected until confirmation or consolidation completes.

The protected episode starts only for the effective unconfirmed DEFAULT and a confirmed, bootable source. Linux commits the episode identity and initial budget; GRUB writes the decrement to the reserved environment before loading the kernel. The internal counter is a sequence of `1` characters (one per remaining attempt), with `0` explicitly representing exhaustion. The configured budget must fit the measured environment capacity; otherwise only Verification is available. A confirmed generation does not consume any residual attempts, even if the previous boot was interrupted during cleanup.

A later failure of an already confirmed generation is diagnostic only: no automatic fallback, no rearm, and no automatic reboot. Manual conventional entries also remain outside the protected boot path. When fallback is committed, the recovery boot reconciles the reserved DEFAULT with the conventional GRUB environment and regenerates GRUB from the recovered generation before releasing the temporary protections.

This release expects its UUID-bound identity records to exist from initial installation; it is not a migration mechanism for pre-release generations.

### Generation administration

```text
synex-immutable gen-upgrade
synex-immutable gen-default 0005
synex-immutable gen-default auto
synex-immutable gen-delete 0001
synex-immutable gen-delete 0001-0003
synex-immutable gen-delete all
synex-immutable gen-clean
```

## Manual workflow

```text
ACTIVE generation
        │
        ▼
synex-immutable create
        │
        ▼
RW PENDING
        │
        ▼
synex-immutable apt ...
        │
        ▼
synex-immutable seal
        │
        ▼
RO SEALED + GRUB publication
        │
        ▼
retention
        │
        ▼
reboot when the administrator decides
```

`create` always clones the ACTIVE generation. The new generation number is allocated as `max(existing generations) + 1`.

Numbering is not a permanent historical counter: an internal gap is not reused while a higher generation exists, but if the highest-numbered generations are deleted, an identifier that belonged to a deleted generation may be used again.

## `gen-upgrade`

`gen-upgrade` automates:

```text
create
→ apt update
→ apt full-upgrade
→ compare pending dpkg state with the initial state
  ├─ changed: seal → retention
  └─ unchanged: discard pending (no new bootable generation)
```

It does not modify the active root or reboot automatically. Package changes are determined from the pending dpkg status database before and after the successful APT operations, not from localized APT output. If the package database is unchanged, the pending root/state, syncpoint and generation metadata are discarded through the normal discard operation; DEFAULT, GRUB, retention and any existing health episode are not changed by publishing a generation. No reboot is offered. Refreshing APT indexes alone does not justify a new generation.

If APT, dpkg auditing or package-state inspection fails, the new pending generation is preserved for inspection or manual recovery. A failed discard is reported as an error. This comparison is deliberately conservative: a changed database is sufficient reason to seal, but it does not compare arbitrary filesystem changes or custom APT hooks. Manual create/apt/seal remains available for configuration-only generations.

## Transactional APT

`synex-immutable apt` runs APT inside an isolated environment and modifies only the pending generation.

The ACTIVE generation remains unchanged. Inside the transaction, the following advance together:

```text
pending root
pending /etc
pending dpkg state
pending APT state
pending administrative metadata
```

Direct APT changes to the active system are not part of the supported workflow.

Manual `apt upgrade` keeps the existing apt-get upgrade semantics: it does not install new packages or remove installed packages. Use `apt full-upgrade` when dependency changes are required, including a kernel metapackage upgrade requiring a new kernel image. `gen-upgrade` always uses full-upgrade. Ordinary upgrade is not a guarantee that every kernel-related package stays unchanged; use APT holds/pinning if a specific kernel must be retained.

## Editing pending configuration

For example, to make nginx a required boot service in the next generation:

```bash
synex-immutable create
synex-immutable apt update
synex-immutable apt install nginx
synex-immutable config-edit
# Set REQUIRED_SERVICES="nginx.service" in the editor.
synex-immutable seal
```

`config-edit` requires root and exactly one ready pending generation. It opens
a private copy of that generation's configuration, using VISUAL, EDITOR or
/usr/bin/editor (in that order). Only a successful editor exit and a valid
configuration replace the original file. Required unit existence is checked
by seal, so units can be installed before or after editing the policy.
Canceling or saving an invalid configuration does not change the original.

The active `/etc/synex-immutable/config` is inherited at create. From then on,
this exact file is excluded from /etc syncpoint synchronization: SOURCE changes
or deletion of the file do not override TARGET, even when TARGET was not
edited. Other /etc files retain their ordinary synchronization rules.
Deleting or replacing the containing directory in a way that would destroy
the pending configuration is rejected. To change the running generation's
policy, edit its own /etc/synex-immutable/config explicitly; that change will
not propagate to an already-created pending generation.

## `seal`

`seal` validates, among other things:

- STATE v2;
- generation `fstab`;
- dpkg state;
- configuration syntax and existence of every required service unit in TARGET;
- kernel and initramfs;
- the Synex Immutable hook inside initramfs;
- absence of active transactional mounts.

It then:

1. makes the root read-only;
2. runs `update-grub`;
3. validates `grub.cfg` with `grub-script-check`;
4. verifies the stable generation entry and `rootflags`;
5. applies the retention policy.

If the GRUB commit fails, Synex attempts to return the generation to RW pending state. If only the later retention cleanup fails, the seal remains valid and a warning is reported.

## DEFAULT and boot selection

GRUB publishes every generation with a stable ID:

```text
synex-gen-NNNN
```

In automatic mode, `grubenv` contains no `synex_default`, and the newest publishable generation becomes the effective DEFAULT.

To pin another generation:

```bash
synex-immutable gen-default 0005
```

To return to automatic mode:

```bash
synex-immutable gen-default auto
```

There is no dedicated `rollback` command because the current model does not need one: any retained sealed generation can be selected directly from GRUB or made DEFAULT for the next normal boot.

## Deleting sealed generations

`gen-delete` manages sealed generations only:

```text
gen-delete 0005
gen-delete 0005-0008
gen-delete all
```

ACTIVE, DEFAULT and PENDING are protected.

An explicit selection is fully validated before any mutation. `all` removes all eligible sealed generations while automatically preserving protected ones.

## Retention

The policy is configured in:

```text
/etc/synex-immutable/config
```

Default value:

```ini
KEEP_GENERATIONS=5
```

The minimum valid value is `2`.

KEEP is a target, not an instruction that may violate protections. ACTIVE and DEFAULT are always preserved; during post-`seal` cleanup, the newly sealed generation is protected as well. PENDING does not count toward KEEP.

Retention runs automatically after a successful `seal`. To reapply it manually:

```bash
synex-immutable gen-clean
```

Eligible targets are removed oldest-first.

## Storage model

Each generation is a pair:

```text
@immutable-generations/gen-NNNN
@immutable-state/gen-NNNN
```

The generational root contains the operating system, kernel and initramfs.

STATE v2 contains `/etc` and the administrative state that must move forward or backward together with the system, including dpkg and APT.

Persistent state remains outside the generations:

```text
/var
/home
/root
/boot/grub
```

By design, switching generations reverts the system and its administrative metadata, but does not automatically roll back persistent data.

## CLI and Bash completion

All main commands and subcommands provide `--help` without requiring root.

The package installs Bash completion at:

```text
/usr/share/bash-completion/completions/synex-immutable
```

Completion is static and does not execute `sudo`, `synex-immutable`, APT, mounts, or Btrfs state introspection. It completes commands, APT subcommands, and keywords such as `auto` and `all`.

## Scope of this release

Automatic boot counting and fallback require a recognized direct-Btrfs GRUB
backend. On LUKS2 or unsupported storage, Verification remains diagnostic.
Already confirmed generations are always diagnostic-only on later failures.
Verification runs on boot; it is not a continuous application monitoring
framework, and required service checks establish systemd readiness rather than
application-level HTTP/database health. Persistent user and application data
are not rolled back by generation switching.

## Project

Synex Linux  
https://synex.ar  
https://forum.synex.ar
