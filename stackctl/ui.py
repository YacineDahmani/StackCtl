from __future__ import annotations

import os
import sys
from typing import Iterable, Sequence

_ANSI = {
    "reset": "\033[0m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "red": "\033[31m",
    "dim": "\033[2m",
    "bold": "\033[1m",
}


def color_enabled() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def paint(text: str, tone: str) -> str:
    if not color_enabled() or tone not in _ANSI:
        return text
    return f"{_ANSI[tone]}{text}{_ANSI['reset']}"


def badge(label: str) -> str:
    tag = f"[{label}]"
    if label in {"UP", "OK"}:
        return paint(tag, "green")
    if label in {"WARN", "ENV!", "DB!", "STALE"}:
        return paint(tag, "yellow")
    if label in {"ERR", "CONFLICT"}:
        return paint(tag, "red")
    return paint(tag, "dim")


def render_table(
    headers: Sequence[str],
    rows: Iterable[Sequence[str]],
    *,
    right_align: set[int] | None = None,
) -> str:
    right = right_align or set()
    materialized = [list(r) for r in rows]
    widths = [len(h) for h in headers]
    for row in materialized:
        for idx, cell in enumerate(row):
            if idx < len(widths):
                widths[idx] = max(widths[idx], len(cell))

    def _fmt_row(cells: Sequence[str]) -> str:
        parts: list[str] = []
        for idx, cell in enumerate(cells):
            w = widths[idx]
            parts.append(cell.rjust(w) if idx in right else cell.ljust(w))
        return "  ".join(parts).rstrip()

    lines = [_fmt_row(headers), "  ".join("-" * w for w in widths)]
    for row in materialized:
        lines.append(_fmt_row(row))
    return "\n".join(lines)


def print_error(what: str, why: str = "", fix: str = "") -> None:
    print(f"{badge('ERR')} {what}", file=sys.stderr)
    if why:
        print(f"      Cause: {why}", file=sys.stderr)
    if fix:
        print(f"      Fix:   {fix}", file=sys.stderr)


def print_warn(message: str, fix: str = "") -> None:
    print(f"{badge('WARN')} {message}")
    if fix:
        print(f"       Fix: {fix}")


def confirm(prompt: str, *, default_yes: bool = False) -> bool:
    if not sys.stdin.isatty():
        return False
    suffix = " [Y/n]: " if default_yes else " [y/N]: "
    try:
        answer = input(prompt + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not answer:
        return default_yes
    return answer in {"y", "yes"}
