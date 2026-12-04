from __future__ import annotations

import os
import platform
import sys
from dataclasses import asdict
from pathlib import Path

from .config import Config, check_local_path, is_placeholder, validate_data_dir
from .contract import diagnostic
from .lock import LockBusyError, file_lock, lock_name
from .state import read_state

_LOCAL_ONLY = {"." + "venv", "wx" + ".lic", "db" + ".db"}


def _scan_data_dir(data_dir: Path, warnings: list) -> None:
    if not data_dir.is_dir():
        return

    def scan_error(exc):
        warnings.append(diagnostic("DATA_SCAN_FAILED", str(exc)))

    for root, directories, files in os.walk(data_dir, onerror=scan_error):
        remaining = []
        for name in sorted(directories + files):
            if name.casefold() in _LOCAL_ONLY:
                relative = (Path(root) / name).relative_to(data_dir).as_posix()
                warnings.append(diagnostic("LOCAL_ONLY_ARTIFACT", "交付目录发现应保留在本机的文件或目录", path=relative))
            elif name in directories and not is_placeholder(Path(root) / name):
                remaining.append(name)
        directories[:] = remaining


def doctor(config: Config) -> tuple[dict, list, list]:
    warnings = []
    errors = []
    metrics = {
        "python": platform.python_version(),
        "os": platform.system(),
        "arch": platform.machine(),
        "sources_total": len(config.feeds),
        "sources_enabled": sum(feed.enabled for feed in config.feeds.values()),
        "download_images": config.download_images,
        "assets": asdict(config.assets),
        "lock_idle": None,
    }
    if sys.version_info < (3, 9):
        errors.append(diagnostic("PYTHON_UNSUPPORTED", "需要 Python 3.9 或更高版本"))
    profile_ready = data_ready = False
    for key, path in (("PROFILE", config.profile_dir), ("DATA_DIR", config.data_dir)):
        try:
            validate_data_dir(path)
            metrics[key.lower() + "_writable"] = True
            if key == "PROFILE":
                profile_ready = True
            else:
                data_ready = True
        except (OSError, ValueError) as exc:
            metrics[key.lower() + "_writable"] = False
            errors.append(diagnostic(key + "_UNAVAILABLE", str(exc)))
    if not metrics["sources_enabled"]:
        warnings.append(diagnostic("NO_ENABLED_SOURCES", "当前没有已启用的订阅源"))
    if profile_ready and data_ready:
        try:
            name = lock_name(config.data_dir)
            for path in (config.home / "locks" / name, config.lock_dir / name, config.lock_dir / "state.lock"):
                check_local_path(path)
                if path.parent.resolve() != path.parent or path.is_symlink():
                    raise ValueError("锁路径不得通过符号链接重定向")
                if path.exists():
                    with file_lock(path):
                        pass
            metrics["lock_idle"] = True
        except LockBusyError as exc:
            metrics["lock_idle"] = False
            errors.append(diagnostic("LOCK_BUSY", str(exc)))
        except (OSError, ValueError) as exc:
            errors.append(diagnostic("LOCK_ERROR", str(exc)))
        try:
            read_state(config.state_path, config.data_dir)
        except (OSError, ValueError) as exc:
            errors.append(diagnostic("STATE_INVALID", str(exc)))
        _scan_data_dir(config.data_dir, warnings)
    return metrics, warnings, errors
