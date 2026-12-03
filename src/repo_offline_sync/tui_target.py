"""Reserved entry point for the target TUI."""

from __future__ import annotations

import argparse


def main(argv: list[str] | None = None) -> int:
    """Expose the target command while its interactive panels are being built."""
    parser = argparse.ArgumentParser(description="目标机 TUI 将在 Round 8 提供")
    parser.parse_args(argv)
    print(parser.description)
    return 0
