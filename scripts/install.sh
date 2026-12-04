#!/usr/bin/env bash
set -euo pipefail
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy

project="$(cd "$(dirname "$0")/.." && pwd)"
runtime="$HOME/.local/share/wechat-collector/venv"
bin_dir="$HOME/.local/bin"
profile="default"
data_dir=""
wheel_dir=""
register=0

while (( $# )); do
    case "$1" in
        --register-launchd) register=1; shift ;;
        --profile|--data-dir|--offline-wheel-dir)
            if (( $# < 2 )); then
                printf '%s\n' "Missing value for $1" >&2
                exit 50
            fi
            case "$1" in
                --profile) profile="$2" ;;
                --data-dir) data_dir="$2" ;;
                --offline-wheel-dir) wheel_dir="$2" ;;
            esac
            shift 2 ;;
        *) printf '%s\n' "Unknown option: $1" >&2; exit 50 ;;
    esac
done

if [[ ! "$profile" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]]; then
    printf '%s\n' "Invalid profile name: $profile" >&2
    exit 50
fi

if (( register )) && [[ "$(uname -s)" != Darwin ]]; then
    printf '%s\n' 'launchd registration requires macOS.' >&2
    exit 50
fi

use_uv=0
if command -v uv >/dev/null 2>&1; then
    use_uv=1
elif ! command -v python3 >/dev/null 2>&1 ||
     ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    printf '%s\n' 'Install uv or Python 3.9 or newer.' >&2
    exit 50
fi

if [[ -n "$wheel_dir" && ! -d "$wheel_dir" ]]; then
    printf '%s\n' 'Offline wheel directory does not exist.' >&2
    exit 50
fi
mkdir -p "$(dirname "$runtime")" "$bin_dir"
if [[ ! -x "$runtime/bin/python" ]] ||
   ! "$runtime/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    if (( use_uv )); then
        uv venv --python '>=3.9' "$runtime"
    else
        python3 -m venv "$runtime"
    fi
fi

install_args=(--no-deps)
if [[ -n "$wheel_dir" ]]; then
    install_args+=(--no-index --find-links "$wheel_dir" --only-binary=:all: wechat-collector==0.2.3)
else
    install_args+=("$project")
fi
if (( use_uv )); then
    uv pip install --python "$runtime/bin/python" "${install_args[@]}"
else
    "$runtime/bin/python" -m pip install --disable-pip-version-check --timeout 15 --retries 1 "${install_args[@]}"
fi

entry="$runtime/bin/wechat-collector"
ln -sfn "$entry" "$bin_dir/wechat-collector"
collector_args=(--profile "$profile")
if [[ -n "$data_dir" ]]; then
    data_dir="$("$runtime/bin/python" -c 'import sys; from pathlib import Path; print(Path(sys.argv[1]).expanduser().resolve())' "$data_dir")"
    collector_args+=(--data-dir "$data_dir")
fi
"$entry" "${collector_args[@]}" doctor --json

if (( register )); then
    label="local.wechat-collector.$profile"
    plist="$HOME/Library/LaunchAgents/$label.plist"
    "$runtime/bin/python" - "$plist" "$label" "$entry" "${collector_args[@]}" <<'PY'
from __future__ import annotations

import os
import plistlib
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
label = sys.argv[2]
path.parent.mkdir(parents=True, exist_ok=True)
definition = {
    "Label": label,
    "ProgramArguments": [*sys.argv[3:], "sync", "--json"],
    "StartCalendarInterval": {"Hour": 9, "Minute": 0},
}
temporary = None
try:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        plistlib.dump(definition, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
finally:
    if temporary is not None:
        temporary.unlink(missing_ok=True)
PY
    domain="gui/$(id -u)"
    if launchctl print "$domain/$label" >/dev/null 2>&1; then
        launchctl bootout "$domain/$label"
    fi
    launchctl bootstrap "$domain" "$plist"
fi
