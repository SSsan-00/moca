from __future__ import annotations

from pathlib import Path
from typing import Any

from ..files import safe_target
from ..log_text import LogTail, read_log_tail_parts
from .checker_output import decode_checker_output


def review_log_tail(run_path: Path, name: str) -> LogTail:
    log = safe_target(run_path, Path(name))
    if not log.is_file():
        return LogTail("", "", False)

    def decode(data: bytes) -> str:
        if name == "checker.log":
            try:
                return decode_checker_output(data)
            except UnicodeDecodeError:
                pass
        return data.decode("utf-8-sig", errors="replace")

    return read_log_tail_parts(log, decode)


def review_log(run_path: Path, name: str) -> tuple[str, bool]:
    tail = review_log_tail(run_path, name)
    return tail.review_text, tail.truncated


def remember_diagnostic(run_path: Path, record: dict[str, Any], kind: str) -> None:
    code = record.get(f"{kind}_exit_code")
    if code is None:
        return
    output, truncated = review_log(run_path, f"{kind}.log")
    record.setdefault("last_diagnostics", {})[kind] = {
        "code": code,
        "error": record.get("error") if (record["status"] == "build_failed") == (kind == "build") else None,
        "log": {"kind": kind, "text": output[-8_000:], "truncated": truncated or len(output) > 8_000} if output else None,
    }
