"""Backwards-compatible module entry point for host packaging."""

from __future__ import annotations

import sys
from repo_offline_sync.cli import main as cli_main


def main(argv: list[str] | None = None) -> int:
    return cli_main(["package", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":
    raise SystemExit(main())
