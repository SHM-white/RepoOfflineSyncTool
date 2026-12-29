"""Standard-library terminal widgets shared by the host and target tools."""

from __future__ import annotations

import codecs
import io
import os
import re
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, TypeVar

T = TypeVar("T")
Validator = Callable[[str], str | None]
_MIN_COLUMNS, _MIN_LINES = 48, 12
_ENABLE_PROCESSED_OUTPUT = 0x0001
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
_CANCEL = {"ESC", "EOF", "q", "Q"}
_EXPORT_MARKDOWN = "导出 Markdown 报告"
_WINDOWS_KEYS = {
    "H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT",
    "G": "HOME", "O": "END", "I": "PGUP", "Q": "PGDN", "S": "DELETE",
}
_ANSI_KEYS = {
    b"A": "UP", b"B": "DOWN", b"C": "RIGHT", b"D": "LEFT",
    b"H": "HOME", b"F": "END", b"1~": "HOME", b"4~": "END",
    b"7~": "HOME", b"8~": "END", b"3~": "DELETE", b"5~": "PGUP", b"6~": "PGDN",
    b"[A": "UP", b"[B": "DOWN", b"[C": "RIGHT", b"[D": "LEFT",
}
_CONTROL_KEYS = {
    "\r": "ENTER", "\n": "ENTER", "\x1b": "ESC", "\x04": "EOF",
    "\x08": "BACKSPACE", "\x7f": "BACKSPACE",
}
_BADGE = re.compile(r"\b(OK|WARN|FAIL)\b")
_COLORS = {"OK": "32", "WARN": "33", "FAIL": "31"}
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _plain(text: str) -> str:
    text = _CSI.sub("", text).expandtabs(4)
    return "".join(
        " " if unicodedata.category(char) in {"Cc", "Cs"} else char
        for char in text
    )


def _cell_width(char: str) -> int:
    if unicodedata.category(char) in {"Mn", "Me", "Cf"}:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1


def display_width(text: str) -> int:
    """Return the terminal cell width of a single line."""
    return sum(map(_cell_width, _plain(text)))


def _clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if sum(map(_cell_width, text)) <= width:
        return text
    used = 0
    for index, char in enumerate(text):
        used += _cell_width(char)
        if used >= width:
            return text[:index] + "…"
    return text


def _pad(text: str, width: int) -> str:
    clipped = _clip(_plain(text), width)
    return clipped + " " * (width - sum(map(_cell_width, clipped)))


def format_table(
    headers: Sequence[str], rows: Sequence[Sequence[str]], widths: Sequence[int],
) -> list[str]:
    """Format a table with caller-supplied column widths in terminal cells."""
    if not widths or len(widths) != len(headers) or any(width < 1 for width in widths):
        raise ValueError("Provide a positive width for each table column.")

    def row(values: Sequence[str]) -> str:
        if len(values) != len(widths):
            raise ValueError("Table rows must have one value per column.")
        return "| " + " | ".join(_pad(value, width) for value, width in zip(values, widths)) + " |"

    rule = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    return [rule, row(headers), rule, *(row(values) for values in rows), rule]


def _wrap(line: str, width: int) -> Iterator[str]:
    line = _plain(line)
    start = used = 0
    for index, char in enumerate(line):
        cells = _cell_width(char)
        if used + cells > width:
            yield line[start:index]
            start, used = index, 0
        used += cells
    yield line[start:]


def _windows_key(getwch: Callable[[], str]) -> str:
    char = getwch()
    if char in ("\x00", "\xe0"):
        return _WINDOWS_KEYS.get(getwch(), "UNKNOWN")
    if "\ud800" <= char <= "\udbff":
        following = getwch()
        if "\udc00" <= following <= "\udfff":
            return chr(0x10000 + ((ord(char) - 0xD800) << 10) + ord(following) - 0xDC00)
        char = following
    return _CONTROL_KEYS.get(char, char)


def _posix_keys(fd: int, encoding: str) -> Callable[[], str]:
    import select

    select.select([fd], [], [], 0)
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")

    def read_key() -> str:
        byte = os.read(fd, 1)
        if not byte:
            return "EOF"
        if byte == b"\x1b":
            if not select.select([fd], [], [], 0.08)[0]:
                return "ESC"
            prefix = os.read(fd, 1)
            if prefix not in (b"[", b"O"):
                return "ESC"
            sequence = b""
            while len(sequence) < 16 and select.select([fd], [], [], 0.08)[0]:
                part = os.read(fd, 1)
                if not part:
                    return "EOF"
                sequence += part
                if b"@" <= part <= b"~" and sequence != b"[":
                    return _ANSI_KEYS.get(sequence, "UNKNOWN")
            return "ESC" if not sequence else "UNKNOWN"
        while not (char := decoder.decode(byte)):
            byte = os.read(fd, 1)
            if not byte:
                return "EOF"
        return _CONTROL_KEYS.get(char, char)

    return read_key


@contextmanager
def _windows_console() -> Iterator[tuple[bool, bool]]:
    import ctypes
    from ctypes import wintypes

    has_console = enabled = False
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetStdHandle.argtypes = (wintypes.DWORD,)
        kernel.GetStdHandle.restype = wintypes.HANDLE
        kernel.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetConsoleMode.restype = wintypes.BOOL
        kernel.SetConsoleMode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.SetConsoleMode.restype = wintypes.BOOL
        previous = wintypes.DWORD()
        has_console = bool(kernel.GetConsoleMode(kernel.GetStdHandle(-10), ctypes.byref(previous)))
        if has_console:
            handle = kernel.GetStdHandle(-11)
            enabled = bool(
                kernel.GetConsoleMode(handle, ctypes.byref(previous))
                and kernel.SetConsoleMode(
                    handle, previous.value | _ENABLE_PROCESSED_OUTPUT | _ENABLE_VIRTUAL_TERMINAL_PROCESSING,
                )
            )
    except (AttributeError, OSError):
        enabled = False
    try:
        yield has_console, enabled
    finally:
        if enabled:
            kernel.SetConsoleMode(handle, previous.value)


@dataclass
class _Terminal:
    read_key: Callable[[], str]
    ansi: bool
    key_ready: Callable[[float], bool]
    drawn: bool = False

    @staticmethod
    def size() -> os.terminal_size | None:
        try:
            size = os.get_terminal_size(sys.stdout.fileno())
        except (OSError, ValueError):
            return None
        return size if size.columns >= _MIN_COLUMNS and size.lines >= _MIN_LINES else None

    def paint(self, lines: Sequence[str]) -> None:
        if self.ansi:
            start = "" if self.drawn else "\x1b[?1049h"
            print(start + "\x1b[H\x1b[2J" + "\n".join(lines), end="", flush=True)
        else:
            print("\n".join(lines), flush=True)
        self.drawn = True

    def close(self) -> None:
        if self.ansi and self.drawn:
            print("\x1b[0m\x1b[?1049l", end="", flush=True)


@contextmanager
def _open_terminal() -> Iterator[_Terminal | None]:
    with ExitStack() as cleanup:
        terminal = None
        try:
            if sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") != "dumb":
                if _Terminal.size() is not None:
                    if os.name == "nt":
                        import msvcrt

                        has_console, ansi = cleanup.enter_context(_windows_console())
                        if has_console:
                            def windows_key_ready(timeout: float) -> bool:
                                deadline = time.monotonic() + timeout
                                while not msvcrt.kbhit():
                                    if time.monotonic() >= deadline:
                                        return False
                                    time.sleep(0.05)
                                return True

                            terminal = _Terminal(lambda: _windows_key(msvcrt.getwch), ansi, windows_key_ready)
                    else:
                        import select
                        import termios
                        import tty

                        fd = sys.stdin.fileno()
                        read_key = _posix_keys(fd, sys.stdin.encoding or "utf-8")
                        try:
                            previous = termios.tcgetattr(fd)
                            tty.setcbreak(fd, termios.TCSANOW)
                        except termios.error:
                            pass
                        else:
                            cleanup.callback(termios.tcsetattr, fd, termios.TCSADRAIN, previous)
                            terminal = _Terminal(read_key, True, lambda timeout: bool(select.select([fd], [], [], timeout)[0]))
        except (ImportError, OSError, ValueError, LookupError):
            cleanup.close()
        if terminal is not None:
            cleanup.callback(terminal.close)
        yield terminal


@dataclass
class TuiApp:
    """Provide a shared title, breadcrumb, status area and widget frame."""

    title: str
    breadcrumbs: Sequence[str] = ()
    status: Sequence[str] = ()

    def _frame(self, size: os.terminal_size) -> tuple[int, int, Sequence[str]]:
        status = self.status[: max(0, size.lines - 9)]
        return size.columns - 5, size.lines - 8 - len(status), status

    def _draw(
        self, terminal: _Terminal, size: os.terminal_size, title: str,
        rows: Sequence[str], footer: str,
    ) -> None:
        width, height, status = self._frame(size)
        rule = "+" + "-" * (width + 2) + "+"

        def frame_row(value: str) -> str:
            padded = _pad(value, width)
            if terminal.ansi:
                padded = _BADGE.sub(lambda match: f"\x1b[{_COLORS[match[0]]}m{match[0]}\x1b[0m", padded)
            return f"| {padded} |"

        heading = " / ".join((self.title, *self.breadcrumbs))
        body = [*rows[:height], *([""] * max(0, height - len(rows)))]
        terminal.paint([
            rule, frame_row(heading), rule, *(frame_row(line) for line in status),
            frame_row(title), *(frame_row(line) for line in body),
            rule, frame_row(footer), rule,
        ])

    def _print_heading(self, title: str) -> None:
        heading = " / ".join((self.title, *self.breadcrumbs, title))
        print(f"\n{_plain(heading)}")
        for line in self.status:
            print(_plain(line))


@dataclass(frozen=True)
class MenuItem(Generic[T]):
    """An option with an optional badge. A missing value makes it a separator."""

    label: str
    value: T | None = None
    badge: str = ""
    disabled: bool = False

    def _text(self) -> str:
        if self.value is None:
            return f"-- {self.label} --" if self.label else "---------------"
        badge = f"[{self.badge}] " if self.badge else ""
        suffix = "（不可用）" if self.disabled else ""
        return f"{badge}{self.label}{suffix}"


def _read_line(prompt: str) -> str | None:
    try:
        return input(prompt)
    except EOFError:
        return None


def _scroll(position: int, key: str, last: int, page: int) -> int:
    if key == "HOME":
        return 0
    if key == "END":
        return last
    delta = {"UP": -1, "DOWN": 1, "PGUP": -page, "PGDN": page}.get(key, 0)
    return min(last, max(0, position + delta))


def select_menu(
    app: TuiApp, title: str, items: Sequence[MenuItem[T]], *, default: int = 0,
    refresh: Callable[[], None] | None = None,
) -> T | None:
    """Select an enabled item, optionally refreshing the status while idle."""
    enabled = [index for index, item in enumerate(items) if item.value is not None and not item.disabled]
    if not enabled:
        return None
    position = enabled.index(default) if default in enabled else 0
    offset = 0
    last_frame = None
    with _open_terminal() as terminal:
        while terminal is not None and (size := terminal.size()) is not None:
            _, height, _ = app._frame(size)
            selected = enabled[position]
            offset = max(0, min(offset, selected, len(items) - height), selected - height + 1)
            rows = [
                ("> " if index == selected else "  ") + items[index]._text()
                for index in range(offset, min(offset + height, len(items)))
            ]
            frame = (size, tuple(rows), tuple(app.status))
            if frame != last_frame:
                app._draw(terminal, size, title, rows, "方向键 PgUp/PgDn  Enter 选择  Esc/q 返回")
                last_frame = frame
            if refresh is not None and not terminal.key_ready(3):
                refresh()
                continue
            key = terminal.read_key()
            if key == "ENTER":
                return items[selected].value
            if key in _CANCEL:
                return None
            position = _scroll(position, key, len(enabled) - 1, height)

    app._print_heading(title)
    numbers = {index: number for number, index in enumerate(enabled, 1)}
    for index, item in enumerate(items):
        prefix = f"{numbers[index]}." if index in numbers else "  "
        print(f"  {prefix} {_plain(item._text())}")
    while True:
        raw = _read_line(f"请选择 [{position + 1}]，0 / q 返回：")
        if raw is None or raw.strip().lower() in {"0", "q", "esc", "\x1b"}:
            return None
        try:
            number = int(raw.strip() or position + 1)
        except ValueError:
            number = 0
        if 1 <= number <= len(enabled):
            return items[enabled[number - 1]].value
        print(f"请输入 1～{len(enabled)} 之间的数字。")


def confirm_dialog(app: TuiApp, title: str, *, default: bool = False) -> bool:
    """Confirm an action. Cancelling always returns False."""
    return select_menu(app, title, [MenuItem("是", True), MenuItem("否", False)], default=int(not default)) is True


def _prompt_value(raw: str, default: str | None, strip_path_quotes: bool) -> str:
    value = raw.strip() if strip_path_quotes else raw
    if not value and default is not None:
        return default
    if strip_path_quotes and len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _input_row(value: str, cursor: int, width: int) -> str:
    start = cursor
    used = 0
    while start and used + _cell_width(value[start - 1]) <= width - 4:
        start -= 1
        used += _cell_width(value[start])
    return f"> {'…' if start else ''}{value[start:cursor]}|{value[cursor:]}"


def prompt_input(
    app: TuiApp, title: str, *, default: str | None = None,
    validate: Validator | None = None, strip_path_quotes: bool = True, initial: str = "",
    secret: bool = False,
) -> str | None:
    """Read one line. A validator returns an error string or None for acceptance."""
    value, cursor, error = initial, len(initial), None
    label = f"{title} [{default}]" if default is not None and not secret else title
    with _open_terminal() as terminal:
        while terminal is not None and (size := terminal.size()) is not None:
            width, height, _ = app._frame(size)
            rows = [_input_row("*" * len(value) if secret else value, cursor, width)]
            if error and height > 1:
                rows.append(f"[FAIL] {error}")
            footer = f"[FAIL] {error}" if error and height == 1 else "Enter 确定   Esc 返回"
            app._draw(terminal, size, label, rows, footer)
            key = terminal.read_key()
            if key in {"ESC", "EOF"}:
                return None
            if key == "ENTER":
                candidate = _prompt_value(value, default, strip_path_quotes)
                error = validate(candidate) if validate else None
                if not error:
                    return candidate
                continue
            if key == "HOME":
                cursor = 0
            elif key == "END":
                cursor = len(value)
            elif key == "LEFT":
                cursor = max(0, cursor - 1)
            elif key == "RIGHT":
                cursor = min(len(value), cursor + 1)
            elif key == "BACKSPACE" and cursor:
                value = value[:cursor - 1] + value[cursor:]
                cursor -= 1
            elif key == "DELETE":
                value = value[:cursor] + value[cursor + 1:]
            elif len(key) == 1 and key.isprintable():
                value = value[:cursor] + key + value[cursor:]
                cursor += 1
            error = None

    app._print_heading(title)
    if value and not secret:
        label = f"{title} [{value}]"
    while True:
        controls = ":q 返回 / :clear 清空" if value and not secret else ":q 返回"
        prompt = f"{_plain(label)}（{controls}）："
        if secret and sys.stdin.isatty():
            from getpass import getpass

            try:
                raw = getpass(prompt)
            except EOFError:
                return None
        else:
            raw = _read_line(prompt)
        if raw is None or raw in {":q", "\x1b"}:
            return None
        candidate = "" if value and raw == ":clear" else _prompt_value(raw, value or default, strip_path_quotes)
        error = validate(candidate) if validate else None
        if not error:
            return candidate
        print(f"[FAIL] {_plain(error)}")


@dataclass(frozen=True)
class FormField:
    """Describe a text, boolean, or choice field and its current value."""

    name: str
    label: str
    value: str | bool
    choices: tuple[str, ...] = ()
    validate: Validator | None = None
    path: bool = False


def edit_form(
    app: TuiApp, title: str, fields: Sequence[FormField], *, submit_label: str = "保存",
) -> dict[str, str | bool] | None:
    """Edit a copy of the values. Enter toggles booleans or cycles choices."""
    values = {field.name: field.value for field in fields}
    position = 0
    while True:
        items = []
        for index, field in enumerate(fields):
            value = values[field.name]
            label = ("是" if value else "否") if isinstance(value, bool) else value or "（空）"
            items.append(MenuItem(f"{field.label}  {label}", index))
        items.append(MenuItem(submit_label, len(fields)))
        position = select_menu(app, title, items, default=position)
        if position is None:
            return None
        if position == len(fields):
            return values
        field = fields[position]
        value = values[field.name]
        if isinstance(value, bool):
            values[field.name] = not value
        elif field.choices:
            index = field.choices.index(value) + 1 if value in field.choices else 0
            values[field.name] = field.choices[index % len(field.choices)]
        else:
            edited = prompt_input(
                app, field.label, validate=field.validate, strip_path_quotes=field.path, initial=value,
            )
            if edited is not None:
                values[field.name] = edited


def _export_markdown(app: TuiApp, text: str, write: Callable[[Path, str], None]) -> None:
    try:
        entered = prompt_input(app, "Markdown 保存路径（留空取消）")
    except KeyboardInterrupt:
        return
    if entered is None or not entered.strip():
        return
    try:
        destination = Path(entered).expanduser()
        write(destination, text)
    except (OSError, RuntimeError, ValueError) as exc:
        show_message(app, _EXPORT_MARKDOWN, f"无法保存报告。\n{exc}", status="FAIL")
    else:
        show_message(app, _EXPORT_MARKDOWN, f"报告已保存至\n{destination}")


def text_viewer(
    app: TuiApp, title: str, text: str, *, any_key: bool = False,
    markdown_writer: Callable[[Path, str], None] | None = None,
) -> None:
    """Display a scrollable report and offer export when a Markdown writer is supplied."""
    lines = text.splitlines() or [""]
    wrapped: list[str] = []
    offset = previous_width = 0
    while True:
        with _open_terminal() as terminal:
            while terminal is not None and (size := terminal.size()) is not None:
                width, height, _ = app._frame(size)
                if width != previous_width:
                    wrapped = [part for line in lines for part in _wrap(line, width)]
                    previous_width = width
                last = max(0, len(wrapped) - height)
                offset = min(offset, last)
                footer = f"{offset + 1}-{min(offset + height, len(wrapped))} / {len(wrapped)}"
                if markdown_writer is not None:
                    footer = f"E {_EXPORT_MARKDOWN}  Esc/q 返回  {footer}  PgUp/PgDn"
                else:
                    footer += "   PgUp / PgDn 翻页   " + ("任意键继续" if any_key else "Esc / q 返回")
                app._draw(terminal, size, title, wrapped[offset:offset + height], footer)
                key = terminal.read_key()
                if markdown_writer is not None and key in {"e", "E"}:
                    break
                if key in {"UP", "DOWN", "PGUP", "PGDN", "HOME", "END"} and last:
                    offset = _scroll(offset, key, last, height)
                elif key in _CANCEL or key == "ENTER" or any_key:
                    return
            else:
                break
        if markdown_writer is not None:
            _export_markdown(app, text, markdown_writer)

    app._print_heading(title)
    for line in lines:
        print(_plain(line))
    if markdown_writer is None:
        _read_line("按 Enter 继续：")
        return
    while (_read_line(f"1. {_EXPORT_MARKDOWN} / Enter 返回：") or "").strip() == "1":
        _export_markdown(app, text, markdown_writer)


def show_message(app: TuiApp, title: str, message: str, *, status: str = "OK") -> None:
    """Show an operation result and wait for acknowledgement."""
    text_viewer(app, title, f"[{status}] {message}", any_key=True)


def run_with_pause(
    app: TuiApp, title: str, action: Callable[[], int | None], *, interactive: bool = False,
) -> int:
    """Run a command and show its output, preserving live prompts when requested."""
    output = io.StringIO()

    def invoke() -> int:
        try:
            return action() or 0
        except (EOFError, KeyboardInterrupt):
            print("操作已取消。", file=sys.stderr)
            return 2
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return getattr(exc, "exit_code", 8)

    if interactive:
        app._print_heading(title)
        code = invoke()
    else:
        with redirect_stdout(output), redirect_stderr(output):
            code = invoke()
    status = "FAIL" if code else "OK"
    result = f"退出码 {code}" if code else "操作已完成"
    if interactive:
        print(f"[{status}] {result}")
        with _open_terminal() as terminal:
            if terminal is None:
                _read_line("按 Enter 继续：")
            else:
                print("按任意键继续。", flush=True)
                terminal.read_key()
    else:
        detail = output.getvalue().rstrip()
        show_message(app, title, f"{result}\n\n{detail}" if detail else result, status=status)
    return code
