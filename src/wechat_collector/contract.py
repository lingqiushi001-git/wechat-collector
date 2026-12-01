from __future__ import annotations

import json
import sys
import time
import uuid
from enum import IntEnum

from .config import redact_data


class ExitCode(IntEnum):
    OK = 0
    AUTH_REQUIRED = 10
    RATE_LIMITED = 20
    BLOCKED = 30
    PARTIAL = 40
    INVALID = 50


EXIT_STATUSES = {
    ExitCode.OK: ("ok", "no_change"),
    ExitCode.AUTH_REQUIRED: ("auth_required",),
    ExitCode.RATE_LIMITED: ("rate_limited",),
    ExitCode.BLOCKED: ("blocked",),
    ExitCode.PARTIAL: ("partial",),
    ExitCode.INVALID: ("invalid",),
}
STATUSES = {status: code for code, values in EXIT_STATUSES.items() for status in values}
REQUIRED_FIELDS = frozenset(
    "schema_version run_id platform status ok code message profile metrics "
    "artifacts warnings errors next duration_ms".split()
)


def make_run_id() -> str:
    return uuid.uuid4().hex


def diagnostic(code: str, message: str, **context) -> dict:
    return {"code": code, "message": message, **context}


def validate_envelope(envelope: dict) -> None:
    """Raise ValueError when an envelope violates the v1 field contract."""
    def require(condition: bool, field: str) -> None:
        if not condition:
            raise ValueError("Invalid envelope field: " + field)

    require(isinstance(envelope, dict) and envelope.keys() == REQUIRED_FIELDS, "keys")
    require(envelope["schema_version"] == "collector/v1", "schema_version")
    require(envelope["platform"] == "wechat", "platform")
    for key in ("run_id", "status", "code", "message", "profile"):
        value = envelope[key]
        require(isinstance(value, str) and (key == "message" or bool(value)), key)
    status = envelope["status"]
    require(status in STATUSES, "status")
    require(envelope["ok"] is (STATUSES[status] == ExitCode.OK), "ok")
    require(isinstance(envelope["metrics"], dict), "metrics")
    elapsed = envelope["duration_ms"]
    require(type(elapsed) is int and elapsed >= 0, "duration_ms")
    for key, fields in (
        ("artifacts", ("type", "path")),
        ("warnings", ("code", "message")),
        ("errors", ("code", "message")),
    ):
        require(isinstance(envelope[key], list), key)
        for value in envelope[key]:
            require(isinstance(value, dict), key)
            for field in fields:
                item = value.get(field)
                require(isinstance(item, str) and (field == "message" or bool(item)), field)
            if key == "artifacts" and "planned" in value:
                require(type(value["planned"]) is bool, "planned")
    next_step = envelope["next"]
    require(next_step is None or isinstance(next_step, dict), "next")
    if isinstance(next_step, dict):
        if "action" in next_step:
            require(isinstance(next_step["action"], str), "action")
        if "retry_after_seconds" in next_step:
            wait = next_step["retry_after_seconds"]
            require(type(wait) is int and wait >= 0, "retry_after_seconds")


def build_envelope(
    status: str, code: str, message: str, *, profile: str = "default",
    run_id: str = "", started: float | None = None, metrics: dict | None = None,
    artifacts: list | None = None, warnings: list | None = None,
    errors: list | None = None, next_step: dict | None = None,
) -> dict:
    envelope = redact_data({
        "schema_version": "collector/v1",
        "run_id": run_id or make_run_id(),
        "platform": "wechat",
        "status": status,
        "ok": STATUSES[status] == ExitCode.OK,
        "code": code,
        "message": message,
        "profile": profile,
        "metrics": metrics or {},
        "artifacts": artifacts or [],
        "warnings": warnings or [],
        "errors": errors or [],
        "next": next_step,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)) if started is not None else 0,
    })
    validate_envelope(envelope)
    return envelope


def emit_json(envelope: dict) -> None:
    validate_envelope(envelope)
    line = json.dumps(envelope, ensure_ascii=False, allow_nan=False) + "\n"
    stream = getattr(sys.stdout, "buffer", None)
    if stream is None:
        sys.stdout.write(line)
    else:
        stream.write(line.encode("utf-8"))
        stream.flush()
