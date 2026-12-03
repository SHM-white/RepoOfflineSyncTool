#!/usr/bin/env bash
set -euo pipefail

if (($# != 0)); then
    printf 'Usage: %s\n' "${0##*/}" >&2
    exit 2
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec env PYTHONPATH="$script_dir/src" python3 -B -m repo_offline_sync.install_target
