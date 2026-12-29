"""Shared console and JSON output for read-only diagnostics."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Literal

from repo_offline_sync.result_reporting import one_line


class Report:
    """Collect independent checks and derive the command's exit status."""

    def __init__(self, scope: Literal["host", "target"]) -> None:
        self.scope = scope
        self.checks: list[dict[str, Any]] = []

    def add(
        self, check: str, status: Literal["OK", "WARN", "FAIL"], message: str,
        suggestion: str | None = None, **details: Any,
    ) -> None:
        self.checks.append({
            "id": check, "status": status, "message": message,
            "suggestion": suggestion, "details": details,
        })

    def python_runtime(self) -> None:
        version = ".".join(str(part) for part in sys.version_info[:3])
        if sys.version_info < (3, 10):
            self.add("python", "FAIL", f"Python {version}", "请使用 Python 3.10 或更高版本。")
        else:
            self.add("python", "OK", f"Python {version}")

    def print(self, *, json_output: bool, md_out: Path | None = None) -> int:
        counts = {status: sum(check["status"] == status for check in self.checks) for status in ("OK", "WARN", "FAIL")}
        status = "FAIL" if counts["FAIL"] else "WARN" if counts["WARN"] else "OK"
        summary = " · ".join(f"{key} {value}" for key, value in counts.items())
        if json_output:
            print(json.dumps({
                "scope": self.scope, "status": status, "counts": counts, "checks": self.checks,
            }, ensure_ascii=True, indent=2))
        else:
            for check in self.checks:
                print(f"[{check['status']}] {one_line(check['message'], 500)}")
                for error in check["details"].get("errors", ()):
                    print(f"  - {one_line(error, 500)}")
                if check["suggestion"]:
                    print(f"  建议：{check['suggestion']}")
            print("汇总：" + summary)
        if md_out is not None:
            lines = [f"# Doctor ({self.scope})", "", f"**{status}** · {summary}", ""]
            for check in self.checks:
                lines.append(f"- **{check['status']}** {one_line(check['message'], 500)}")
                lines.extend(f"  - {one_line(error, 500)}" for error in check["details"].get("errors", ()))
                if check["suggestion"]:
                    lines.append(f"  - 建议：{one_line(check['suggestion'], 500)}")
            try:
                md_out.parent.mkdir(parents=True, exist_ok=True)
                md_out.write_text("\n".join(lines) + "\n", encoding="utf-8")
            except (OSError, ValueError) as exc:
                print(f"无法写入 Markdown 报告：{exc}", file=sys.stderr)
        return 2 if counts["FAIL"] else 0
