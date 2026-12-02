# Repo Offline Sync

- [10 分钟中文上手](docs/QUICKSTART.zh-CN.md)
- [本地演示沙盒](examples/sandbox-demo/) · 在 Linux/WSL 体验全量、增量、持久数据和自动回滚
- [详细中文使用指南](docs/USAGE_AND_TESTING.zh-CN.md) · [架构与入口](docs/ARCHITECTURE.md)

A lightweight offline Git deployment framework for Ubuntu 22.04 targets and
Linux or Windows packaging hosts. It moves exact Git revisions through a
removable drive without using the network,
materializes versioned releases on the target, runs finite argv-based build and
health actions, atomically activates the new release, and records a receipt for
the next incremental package.

The runtime uses Python 3.10 or newer and the standard library. Targets also use
Ubuntu system tools (`git`, `systemd`, `udev`, `lsblk`, `findmnt`, `mount`, `umount`).
It does not install packages or fetch dependencies from the network.

## Host workflow

Run from a clean, non-shallow Git worktree:

```bash
./package_update.sh [repository] [--media PATH] [--full | --no-full] [--dry-run] [--no-prompt]
```

```powershell
.\package_update.ps1 'D:\src\my-app' --media 'E:\' --full --dry-run
```

With no repository argument the caller's current directory is used. The first
interactive publication creates an XDG host profile under
`~/.config/repo-offline-sync/repos/` and asks for the
target ID, pairing token, destination, service user/unit, persistent paths and
failure policy. Later runs reuse that profile. `--dry-run` previews the exact
HEAD, recursive submodules, LFS pointers, receipt bases, bundle choices and
actions without prompting or writing the profile, cache or medium. Use `--full`
for the first deployment. `--no-prompt` defaults to incremental-only and uses
profile defaults on first use. Set the target ID and pairing token before
deploying to an installed target.

The packager:

1. rejects a dirty source tree;
2. resolves the exact `HEAD` and recursively verifies committed submodule
   gitlinks against locally initialized submodules;
3. scans only exact-target Git LFS pointer blobs and verifies the corresponding
   local SHA-256 objects;
4. reads target receipts from the selected media and uses installed commits as
   incremental bundle prerequisites;
5. builds one indivisible bundle per repository and optionally a self-contained
   full fallback (prompted every run, default **No**);
6. writes and flushes files in `offline-update/staging/`, renames the package into
   `inbox/`, fully rereads SHA-256/CRC32 inventory, and only then publishes
   `READY.json`.

If no initialized medium is discovered, the command asks for a mounted path and
can initialize only its `offline-update/` directory. ext4, exFAT and NTFS are
accepted. `VTOYEFI`, EFI and ISO9660 partitions are ignored by automatic
scanning. `--media PATH` takes precedence over `REPO_OFFLINE_SYNC_MEDIA`. Either
explicit path skips automatic discovery and initializes an unmarked medium on a
real package run. On Windows or without `findmnt`, the marker records the
filesystem as `unknown`. Ubuntu target discovery uses the mounted filesystem.

### Host profile maintenance

From the tool directory, put `src` on `PYTHONPATH` for the unified CLI:

```bash
export PYTHONPATH="$PWD/src"
python3 -m repo_offline_sync.cli profile init /path/to/app --template cmake-systemd
python3 -m repo_offline_sync.cli profile show /path/to/app
python3 -m repo_offline_sync.cli profile set /path/to/app --service-unit my-app.service --persistent-path data
python3 -m repo_offline_sync.cli profile validate /path/to/app
python3 -m repo_offline_sync.cli profile add-action /path/to/app --phase health --name check-service \
  --timeout 30 --env LC_ALL=C -- systemctl is-active --quiet my-app.service
python3 -m repo_offline_sync.cli profile list-actions /path/to/app
python3 -m repo_offline_sync.cli profile remove-action /path/to/app --phase health --name check-service
python3 -m repo_offline_sync.cli media inspect /path/to/media
```

On Windows, set `$env:PYTHONPATH = "$PWD\src"` in PowerShell and use
`py -3 -m repo_offline_sync.cli` or `python -m repo_offline_sync.cli` for the
same subcommands. The packaging wrapper tries `py -3` first and falls back to
`python.exe` if the launcher cannot start Python 3.10 or newer. `profile init`
offers `generic`, `cmake-systemd` and `python-service`. Add `--non-interactive`
to use template defaults. Configure a systemd unit in the wizard to include a
service health check with either service template. Existing profiles are reused.

`profile remove-action` also accepts `--index N`, using the 1-based position
within the selected phase shown by `list-actions`. Use the position when two
actions share a name. Removal is saved after profile validation succeeds.

The original maintenance commands also remain available:

```bash
PYTHONPATH=src python3 -m repo_offline_sync.profile_tool show [repo]
PYTHONPATH=src python3 -m repo_offline_sync.profile_tool edit [repo]
PYTHONPATH=src python3 -m repo_offline_sync.profile_tool rotate-token [repo]
PYTHONPATH=src python3 -m repo_offline_sync.profile_tool reset-settings [repo]
```

The profile groups actions under `preflight`, `build`, `pre_activate`,
`post_activate` and `health`, with an optional `post_rollback` phase. After a
live rollback restores the previous destination and service, `post_rollback`
attempts all configured actions from the failed release. Boot-time recovery restores the previous version
without running rollback actions. An action entry looks like this:

```json
{
  "name": "build",
  "argv": ["cmake", "--build", "build", "-j2"],
  "cwd": ".",
  "env": {"MY_MODE": "production"},
  "user": "robot",
  "timeout": 1200
}
```

Actions are executed as argv arrays, not `shell=True`; shell `-c`/`-lc` command
strings are rejected by the packager. The action environment is reduced to a
small base environment, `ROS_SYNC_*` deployment context and the explicitly
declared values. Explicit values take precedence. The result receipt records
each action attempt with its status, duration and bounded output tails.

The destination is an Ubuntu POSIX path on either host. Destinations outside
`/home/<service-user>/...` require interactive confirmation for each package,
including when `danger_enabled` is saved. `--no-prompt` exits with an error for
those paths. Static validation checks the profile, path syntax and action
arguments. The target checks local users and filesystem state at deployment.

### Host diagnostics

```bash
python3 -B -m repo_offline_sync.cli doctor /path/to/app --media /path/to/media
python3 -B -m repo_offline_sync.cli doctor /path/to/app --json
```

`doctor` checks Python and Git, the worktree and its committed submodules, local
LFS objects, and the existing Profile. It checks the medium and counts ready
packages and receipts when `--media` or `REPO_OFFLINE_SYNC_MEDIA` is set. An
explicit path takes precedence. The checks are read-only. Using `-B` also
suppresses Python's import bytecode cache. A `FAIL` returns exit code 2.
`OK` and `WARN` return 0.

## Target installation

On Ubuntu 22.04:

```bash
sudo ./install_target.sh
```

The no-argument installer installs/repairs the runtime under
`/usr/lib/repo-offline-sync`, creates `/etc/repo-offline-sync/target.json`,
installs systemd/udev integration and prints the generated `target_id`, 128-bit
pairing token, and a command to apply them. With `src` on `PYTHONPATH` and the
host profile initialized, run the printed command from the application worktree
or replace `.` with the application path.

To import the fields from a file, copy the target's `target.json` or export a
pairing JSON file with `status --pairing --json`. Then run this on the host.

```bash
python3 -m repo_offline_sync.cli profile set /path/to/app --from-target-json /path/to/target.json
```

The JSON can contain just `target_id` and `pairing_token`. Use `--target-id` and
`--pairing-token` for manual pairing. The pairing token helps catch target mismatches.

Running `install_target.sh` again offers repair/reinstall, token rotation and
uninstall. Target state is stored below `/var/lib/repo-offline-sync/`.

Status after installation:

```bash
sudo /usr/libexec/repo-offline-sync/status
sudo /usr/libexec/repo-offline-sync/status -v --history 5
sudo /usr/libexec/repo-offline-sync/status --json
sudo /usr/libexec/repo-offline-sync/status --pairing
```

Use the installed diagnostic command to check target configuration and
permissions, required tools, integration files, and outstanding transactions
or failed receipts. On an existing installation, use the installer's repair
option to add the new command.

```bash
sudo /usr/libexec/repo-offline-sync/doctor
sudo /usr/libexec/repo-offline-sync/doctor --json
```

## Target update flow

The boot unit and udev-triggered scan service serialize updates with a global
lock. The scanner may privately mount supported unmounted partitions without
force/lazy options, ignores unmarked media, replays old pending receipts, fully
copies READY packages into local staging and normally unmounts the removable
medium before executing an update.

For each selected package the target:

1. validates target ID/pairing, destination structure and package bytes;
2. selects the smallest usable incremental bundle whose base commit already
   exists in its managed bare repository, falling back to a full bundle when
   present; otherwise returns `needs-full-bundle` with no activation;
3. imports bundles into managed bare repositories and caches exact LFS objects;
4. snapshots an unmanaged existing destination without changing its Git index,
   preserving its committed HEAD in an `offline-backup/...` ref plus tracked and
   nonignored-untracked data;
5. creates a detached versioned root worktree and exact recursive submodule
   worktrees, replaces LFS pointers with packaged object bytes, and links
   configured persistent paths to `/var/lib/repo-offline-sync/persistent/`;
6. runs `preflight`, `build` and `pre_activate`, stops the configured service,
   records the `activating` checkpoint, atomically swaps the destination
   symlink, runs `post_activate`, starts the service and runs `health` actions;
7. commits success, rolls back to the old destination for `rollback`, or leaves
   the failed release stopped for `keep-failed-stopped`;
8. saves a machine-readable result locally and queues it for the next writable
   insertion of the same medium. The host ingests that receipt on the next
   package operation and can create a smaller increment.

Interrupted transactions are reconciled at scanner startup. An interruption
before activation is aborted without touching the active destination; an
interruption across the activation boundary is rolled back when the package
policy requests rollback.

## Media layout

```text
offline-update/
├── media.json
├── inbox/
│   └── pkg-<id>/
│       ├── manifest.json
│       ├── bundles/
│       ├── lfs/
│       └── READY.json
├── staging/
└── results/
```

Bundle and LFS files are never physically chunked. A bundle records its logical
generation-tier target (approximately 25/50/95 MiB) and may be marked oversize
when one indivisible bundle exceeds that target.

### Media cleanup

```bash
python3 -m repo_offline_sync.cli media prune /path/to/media --dry-run
python3 -m repo_offline_sync.cli media prune /path/to/media --keep-packages 2 --keep-receipts 10 --clean-staging
```

Pruning requires a valid `media.json`. The defaults retain the two most recent
ready generations per root repository and the ten newest receipts, ordered by
`finished_at` with file modification time as a fallback. Unready packages and
packages with unreadable manifests are kept. If a repository has an unready
package, at least one ready generation is retained when available. Use
`--clean-staging` to include leftover `pkg-*.partial` directories. Preview first
to see the selected paths and estimated bytes.

## RM2026-AutoAim example

See the [RM2026-AutoAim profile guide](examples/rm2026-autoaim/) for a CMake build
and systemd service example, including how to add activation and health actions.

## Security boundary

SHA-256/CRC32 protect transfer integrity and the pairing token helps catch a
wrong target/drive combination. This version does **not** provide publisher
signatures or defend against an attacker who can replace the whole package on
the removable medium.
