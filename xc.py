#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "boto3",
#   "google-cloud-storage",
#   "oci",
#   "google-api-python-client",
#   "google-auth",
#   "dropbox",
#   "paramiko",
# ]
# ///
"""xc - two-panel console file manager."""

from __future__ import annotations

import base64
import bisect
import bz2
import codecs
import contextlib
import curses
import errno
import fnmatch
import grp
import gzip
import inspect
import io
import json
import logging
import lzma
import os
import pwd
import re
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import termios
import threading
import textwrap
import time
import tty
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "0.2.67"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

MAX_LOG_SIZE = 10 * 1024 * 1024  # 10 MB


def xc_dir() -> Path:
    d = Path.home() / ".xc"
    d.mkdir(parents=True, exist_ok=True)
    return d


def truncate_log(path: Path) -> None:
    try:
        sz = path.stat().st_size
    except OSError:
        return
    if sz <= MAX_LOG_SIZE:
        return
    with open(path, "rb") as f:
        f.seek(sz - MAX_LOG_SIZE)
        tail = f.read()
    idx = tail.find(b"\n")
    if idx >= 0:
        tail = tail[idx + 1 :]
    path.write_bytes(tail)


class LogFormatter(logging.Formatter):
    """``2026-12-19T17:36:13.123 INFO  xc: message``, the thread for
    records from other threads, and the traceback when there is one."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        thread = (
            ""
            if record.threadName == "MainThread"
            else f" [{record.threadName}]"
        )
        text = (
            f"{ts}.{int(record.msecs):03d} {record.levelname:<5} "
            f"{record.name}{thread}: {record.getMessage()}"
        )
        if record.exc_info:
            text += "\n" + self.formatException(record.exc_info)
        if record.stack_info:
            text += "\n" + self.formatStack(record.stack_info)
        return text


def init_logging() -> None:
    """xc's own records are logged from DEBUG; libraries (boto3,
    paramiko, google, oci, ...) only from WARNING, unless ``XC_LOG=debug``
    is set, which logs everything (protocol details, HTTP requests)."""
    log_path = xc_dir() / "xc.log"
    truncate_log(log_path)
    handler = logging.FileHandler(str(log_path), mode="a")
    handler.setFormatter(LogFormatter())
    root = logging.getLogger()
    verbose = os.environ.get("XC_LOG", "").lower() == "debug"
    root.setLevel(logging.DEBUG if verbose else logging.WARNING)
    root.addHandler(handler)
    log.setLevel(logging.DEBUG)
    logging.captureWarnings(True)

    def uncaught(exc_type, exc, tb) -> None:
        if not issubclass(exc_type, KeyboardInterrupt):
            log.critical("uncaught exception", exc_info=(exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)

    def uncaught_thread(args) -> None:
        name = args.thread.name if args.thread else "?"
        log.error(
            "uncaught exception in thread %s",
            name,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = uncaught
    threading.excepthook = uncaught_thread


def log_startup(dirs: list[str]) -> None:
    """Session header: everything needed to reproduce a report."""
    log.info(
        "==== xc %s start pid=%d args=%s cwd=%s",
        VERSION,
        os.getpid(),
        dirs,
        os.getcwd(),
    )
    uname = os.uname()
    log.info(
        "python %s (%s) on %s %s %s; ncurses %s",
        sys.version.split()[0],
        sys.executable,
        uname.sysname,
        uname.release,
        uname.machine,
        ".".join(str(x) for x in curses.ncurses_version),
    )
    env = {
        k: os.environ.get(k, "")
        for k in (
            "TERM",
            "TERM_PROGRAM",
            "COLORTERM",
            "LANG",
            "LC_ALL",
            "SHELL",
            "TMUX",
            "SSH_TTY",
            "XC_THEME",
            "XC_LOG",
        )
    }
    log.info(
        "env %s",
        " ".join(f"{k}={v}" for k, v in env.items() if v),
    )


def fs_name(fs: "VFS | None") -> str:
    """Short VFS name for the log: its label (SSH, S3, ...) or class."""
    if fs is None:
        return "-"
    return fs.label or type(fs).__name__


def key_name(key: int) -> str:
    """Readable key for the log (the names xc.conf uses where possible)."""
    if is_text(key):
        return "Space" if key == 32 else chr(key)
    for name, codes in NAMED_KEYS.items():
        if key in codes:
            return name
    if 1 <= key <= 26:
        return f"Ctrl-{chr(key + 64)}"
    if key == 27:
        return "Esc"
    if curses.KEY_F0 < key <= curses.KEY_F0 + 24:
        return f"F{key - curses.KEY_F0}"
    try:
        return curses.keyname(key).decode()
    except (ValueError, curses.error):
        return str(key)


log = logging.getLogger("xc")

# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------


@dataclass
class AppState:
    panels: list[str] = field(default_factory=lambda: ["", ""])
    active: int = 0
    # Per-field input history, keyed by purpose (e.g. "copy.dst", "prompt.mkdir").
    input_history: dict[str, list[str]] = field(default_factory=dict)
    cmd_history: list[str] = field(default_factory=list)
    # Per panel: name of the file under the cursor and the scroll offset.
    cursors: list[str] = field(default_factory=lambda: ["", ""])
    offsets: list[int] = field(default_factory=lambda: [0, 0])
    theme: str = ""
    # Per panel sort order: [mode, reverse] (mode in SORT_MODES).
    sort: list[list] = field(default_factory=lambda: [["name", False]] * 2)
    # Per panel: dot files shown.
    show_hidden: list[bool] = field(default_factory=lambda: [True, True])
    # Per panel: Modified column hidden.
    hide_modified: list[bool] = field(default_factory=lambda: [False, False])
    # Recently visited local directories, newest first.
    dir_history: list[str] = field(default_factory=list)


def load_state() -> AppState | None:
    p = xc_dir() / "xc.json"
    try:
        data = json.loads(p.read_text())
        st = AppState()
        st.panels = data.get("panels", ["", ""])
        st.active = data.get("active", 0)
        st.input_history = data.get("input_history", {})
        # Migrate legacy two-slot copy history.
        legacy = data.get("copy_history")
        if not st.input_history and legacy:
            if len(legacy) > 0 and legacy[0]:
                st.input_history["copy.src"] = legacy[0]
            if len(legacy) > 1 and legacy[1]:
                st.input_history["copy.dst"] = legacy[1]
        st.cmd_history = data.get("cmd_history", [])
        theme = data.get("theme", "")
        st.theme = theme if theme in THEMES else ""
        sort = data.get("sort", [])
        for side in (0, 1):
            if (
                side < len(sort)
                and isinstance(sort[side], list)
                and len(sort[side]) == 2
                and sort[side][0] in SORT_MODES
            ):
                st.sort[side] = [sort[side][0], bool(sort[side][1])]
        hidden = data.get("show_hidden", True)
        if isinstance(hidden, bool):  # older versions: one for both panels
            hidden = [hidden, hidden]
        if isinstance(hidden, list) and len(hidden) == 2:
            st.show_hidden = [bool(v) for v in hidden]
        no_time = data.get("hide_modified")
        if isinstance(no_time, list) and len(no_time) == 2:
            st.hide_modified = [bool(v) for v in no_time]
        hist = data.get("dir_history", [])
        if isinstance(hist, list):
            st.dir_history = [d for d in hist if isinstance(d, str)][:50]
        cursors = data.get("cursors", [])
        offsets = data.get("offsets", [])
        for side in (0, 1):
            if side < len(cursors) and isinstance(cursors[side], str):
                st.cursors[side] = cursors[side]
            if side < len(offsets) and isinstance(offsets[side], int):
                st.offsets[side] = max(0, offsets[side])
        return st
    except Exception:
        return None


def save_state(st: AppState) -> None:
    p = xc_dir() / "xc.json"
    try:
        p.write_text(
            json.dumps(
                {
                    "panels": st.panels,
                    "active": st.active,
                    "input_history": st.input_history,
                    "cmd_history": st.cmd_history,
                    "cursors": st.cursors,
                    "offsets": st.offsets,
                    "theme": st.theme,
                    "sort": st.sort,
                    "show_hidden": st.show_hidden,
                    "hide_modified": st.hide_modified,
                    "dir_history": st.dir_history,
                },
                indent=2,
            )
        )
    except Exception as e:
        log.error("saveState: %s", e)


# ---------------------------------------------------------------------------
# VFS abstraction
# ---------------------------------------------------------------------------

FILE_TYPE_FILE = 0
FILE_TYPE_DIR = 1
FILE_TYPE_SYMLINK = 2
FILE_TYPE_HARDLINK = 3


@dataclass
class VFile:
    name: str
    size: int = 0
    file_type: int = FILE_TYPE_FILE
    mod_time: float = 0.0  # unix timestamp
    executable: bool = False
    link_target: str = ""
    mode: int | None = None

    def is_dir(self) -> bool:
        return self.file_type == FILE_TYPE_DIR

    def is_symlink(self) -> bool:
        return self.file_type == FILE_TYPE_SYMLINK

    def is_hardlink(self) -> bool:
        return self.file_type == FILE_TYPE_HARDLINK

    def is_executable(self) -> bool:
        return self.executable

    def ext(self) -> str:
        if self.file_type == FILE_TYPE_DIR:
            return ""
        name = self.name
        if name.startswith("."):
            name = name[1:]
        _, e = os.path.splitext(name)
        return e

    def base_name(self) -> str:
        e = self.ext()
        if not e:
            return self.name
        return self.name[: len(self.name) - len(e)]


def format_size(size: int) -> str:
    if size < 1024:
        return str(size)
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}k"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f}M"
    return f"{size / (1024 * 1024 * 1024):.1f}G"


def char_width(ch: str) -> int:
    """Terminal cells taken by one code point: 0 for combining marks
    (macOS file names are NFD: \u0439 is \u0438 + U+0306), 2 for wide."""
    if unicodedata.combining(ch) or unicodedata.category(ch) in (
        "Mn",
        "Me",
        "Cf",
    ):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def text_width(s: str) -> int:
    if s.isascii():
        return len(s)
    return sum(char_width(ch) for ch in s)


def take_width(s: str, width: int) -> str:
    """Longest prefix of s that fits in width cells (keeps trailing marks)."""
    if s.isascii():
        return s[: max(width, 0)]
    used = 0
    for i, ch in enumerate(s):
        w = char_width(ch)
        if used + w > width:
            return s[:i]
        used += w
    return s


def take_width_end(s: str, width: int) -> str:
    """Longest suffix of s that fits in width cells."""
    if s.isascii():
        return s[len(s) - max(width, 0) :]
    used = 0
    i = len(s)
    while i > 0:
        w = char_width(s[i - 1])
        if used + w > width:
            break
        used += w
        i -= 1
    # do not start with a combining mark separated from its base
    while i < len(s) and char_width(s[i]) == 0:
        i += 1
    return s[i:]


def shorten_name(s: str, width: int) -> str:
    """Shorten to width cells: beginning~.ext or beginning~last3 if no ext."""
    if text_width(s) <= width:
        return s
    if width <= 4:
        return take_width(s, width)
    _, ext = os.path.splitext(s.rstrip("/"))
    trail = "/" if s.endswith("/") else ""
    suffix = (ext + trail) if ext else take_width_end(s, 3)
    if 1 + 1 + text_width(suffix) > width:
        return take_width(s, width - 1) + "~"
    avail = width - 1 - text_width(suffix)
    return take_width(s, avail) + "~" + suffix


def pad_or_truncate(s: str, width: int) -> str:
    s = shorten_name(s, width)
    return s + " " * (width - text_width(s))


def quote_name(name: str, width: int = 60) -> str:
    """A file name for a dialog message: in double quotes, shortened."""
    return '"' + shorten_name(name, width) + '"'


def render_file(
    f: VFile, width: int, dir_size: int = -1, hide_modified: bool = False
) -> str:
    if hide_modified:
        date_str = ""
    elif f.mod_time:
        dt = datetime.fromtimestamp(f.mod_time)
        date_str = dt.strftime("%y-%m-%d %H:%M")
    else:
        date_str = "             "
    size_width = 6
    name_ext_width = width - (8 if hide_modified else 23)
    if name_ext_width < 1:
        name_ext_width = 1

    prefix = " "
    if f.is_dir():
        prefix = "/"  # mc style: /name, /..
        if dir_size >= 0:
            size_str = format_size(dir_size).rjust(size_width)
        else:
            size_str = "<DIR>".rjust(size_width)
        name_ext = pad_or_truncate(f.name, name_ext_width)
    elif f.is_symlink():
        prefix = "@"
        size_str = "<LNK>".rjust(size_width)
        display = f.name
        if f.link_target:
            display = f.name + " -> " + f.link_target
        name_ext = pad_or_truncate(display, name_ext_width)
    else:
        size_str = format_size(f.size).rjust(size_width)
        name_ext = pad_or_truncate(f.name, name_ext_width)
        if f.is_hardlink():
            prefix = "&"
        elif f.executable:
            prefix = "*"

    row = prefix + name_ext + " " + size_str
    return row if hide_modified else row + " " + date_str


def render_grep_result(f: VFile, width: int) -> str:
    name = f.name
    if f.is_dir():
        name += "/"
    if text_width(name) > width:
        if width > 3:
            name = "..." + take_width_end(name, width - 3)
        else:
            name = take_width_end(name, width)
    return name + " " * max(0, width - text_width(name))


def sort_files(files: list[VFile]) -> list[VFile]:
    return sorted(files, key=lambda f: (not f.is_dir(), f.name))


SORT_MODES = ("name", "ext", "size", "time")


def sort_panel_files(
    files: list[VFile], mode: str = "name", reverse: bool = False
) -> list[VFile]:
    """Directories first, then files, each group ordered by *mode*
    (``name``, ``ext``, ``size`` or ``time``); *reverse* flips the order
    inside the groups. Ties fall back to the name."""
    by_name = sorted(files, key=lambda f: f.name, reverse=reverse)
    if mode == "ext":
        key = lambda f: os.path.splitext(f.name)[1].lower()  # noqa: E731
    elif mode == "size":
        key = lambda f: f.size  # noqa: E731
    elif mode == "time":
        key = lambda f: f.mod_time or 0  # noqa: E731
    else:
        key = None
    if key is not None:
        by_name = sorted(by_name, key=key, reverse=reverse)
    return [f for f in by_name if f.is_dir()] + [
        f for f in by_name if not f.is_dir()
    ]


def _expand_home(path: str) -> str:
    """Expand ~, $HOME, and $(HOME) prefixes in *path*."""
    home = os.path.expanduser("~")
    for prefix in ("$(HOME)", "$HOME"):
        if path == prefix:
            return home
        if path.startswith(prefix + "/") or path.startswith(prefix + os.sep):
            return home + path[len(prefix) :]
    return os.path.expanduser(path)


# ---------------------------------------------------------------------------
# File associations (platform-specific)
# ---------------------------------------------------------------------------


@dataclass
class Assoc:
    cmd: str
    fire_and_forget: bool = False


ASSOCIATIONS: dict[str, Assoc] = {}

if sys.platform == "darwin":
    for _ext in (".jpeg", ".jpg", ".png", ".mov", ".mp4", ".pdf"):
        ASSOCIATIONS[_ext] = Assoc(cmd="open %f", fire_and_forget=True)

if sys.platform == "darwin" or sys.platform.startswith("linux"):
    ASSOCIATIONS[".json"] = Assoc(cmd="cat %f | jq")


# User associations from ~/.xc/xc.conf, re-read when the file changes:
# (mtime_ns, size) -> list of (extensions, Assoc).
_user_assoc_cache: (
    tuple[tuple[int, int], list[tuple[set[str], Assoc]]] | None
) = None

# (mtime_ns, size) -> parsed ~/.xc/xc.conf
_conf_cache: tuple[tuple[int, int], dict] | None = None


def conf_path() -> Path:
    return Path.home() / ".xc" / "xc.conf"


def conf_stamp() -> tuple[int, int] | None:
    try:
        st = conf_path().stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def read_conf() -> dict:
    """The parsed ``~/.xc/xc.conf`` (``{}`` when there is none), cached until
    the file changes. Raises OSError("xc.conf: ...") when it is invalid."""
    global _conf_cache
    stamp = conf_stamp()
    if stamp is None:
        _conf_cache = None
        return {}
    if _conf_cache is not None and _conf_cache[0] == stamp:
        return _conf_cache[1]
    try:
        conf = json.loads(conf_path().read_text())
    except (OSError, ValueError) as e:
        raise OSError(f"xc.conf: {e}") from e
    if not isinstance(conf, dict):
        raise OSError("xc.conf: must be a JSON object")
    _conf_cache = (stamp, conf)
    return conf


def conf_value(key: str, default: object = None) -> object:
    """A top-level xc.conf value; *default* when missing or invalid."""
    try:
        return read_conf().get(key, default)
    except OSError:
        return default


def _norm_ext(ext: str) -> str:
    ext = ext.strip().lower()
    if ext and not ext.startswith("."):
        ext = "." + ext
    return ext


def user_associations() -> list[tuple[set[str], Assoc]]:
    """Associations from the ``associations`` list in ``~/.xc/xc.conf``.

    Each entry is ``{"ext": str | [str], "cmd": str, "pager": bool}``.
    Raises OSError with a short message when the file is invalid.
    """
    global _user_assoc_cache
    stamp = conf_stamp()
    if stamp is None:
        _user_assoc_cache = None
        return []
    if _user_assoc_cache is not None and _user_assoc_cache[0] == stamp:
        return _user_assoc_cache[1]
    conf = read_conf()
    items = conf.get("associations", [])
    if not isinstance(items, list):
        raise OSError("xc.conf: 'associations' must be a list")
    result: list[tuple[set[str], Assoc]] = []
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise OSError(f"xc.conf: association #{n} must be an object")
        exts = item.get("ext")
        if isinstance(exts, str):
            exts = [exts]
        cmd = item.get("cmd")
        if (
            not isinstance(exts, list)
            or not exts
            or not all(isinstance(e, str) and e.strip() for e in exts)
        ):
            raise OSError(
                f"xc.conf: association #{n}: 'ext' must be a string or list"
            )
        if not isinstance(cmd, str) or not cmd.strip():
            raise OSError(f"xc.conf: association #{n}: 'cmd' must be a string")
        pager = item.get("pager", False)
        if not isinstance(pager, bool):
            raise OSError(
                f"xc.conf: association #{n}: 'pager' must be true/false"
            )
        assoc = Assoc(cmd=cmd.strip(), fire_and_forget=not pager)
        result.append(({_norm_ext(e) for e in exts}, assoc))
    _user_assoc_cache = (stamp, result)
    return result


def find_association(ext: str) -> Assoc | None:
    """xc.conf associations first, then the built-in ASSOCIATIONS table.

    Raises OSError when xc.conf is invalid (built-ins are not consulted).
    """
    ext = _norm_ext(ext)
    if not ext:
        return None
    for exts, assoc in user_associations():
        if ext in exts:
            return assoc
    return ASSOCIATIONS.get(ext)


@dataclass
class FileMetadata:
    mode: int | None = None
    atime_ns: int | None = None
    mtime_ns: int | None = None
    link_target: str | None = None


def local_metadata(path: str) -> FileMetadata:
    st = os.lstat(path)
    if not (
        stat.S_ISREG(st.st_mode)
        or stat.S_ISDIR(st.st_mode)
        or stat.S_ISLNK(st.st_mode)
    ):
        raise OSError(f"copying special files is not supported: {path}")
    return FileMetadata(
        stat.S_IMODE(st.st_mode),
        st.st_atime_ns,
        st.st_mtime_ns,
        os.readlink(path) if stat.S_ISLNK(st.st_mode) else None,
    )


def same_local_entry(src: str, dst: str) -> bool:
    """Compare directory entries without dereferencing symlinks."""
    try:
        return os.path.samestat(os.lstat(src), os.lstat(dst))
    except FileNotFoundError:
        return False


def apply_local_metadata(path: str, metadata: FileMetadata) -> None:
    is_link = os.path.islink(path)
    if metadata.mode is not None:
        if not is_link:
            os.chmod(path, metadata.mode)
        elif os.chmod in os.supports_follow_symlinks:
            os.chmod(path, metadata.mode, follow_symlinks=False)
    if metadata.mtime_ns is not None:
        atime = metadata.atime_ns
        if atime is None:
            atime = metadata.mtime_ns
        if not is_link or os.utime in os.supports_follow_symlinks:
            os.utime(path, ns=(atime, metadata.mtime_ns), follow_symlinks=False)


def copy_macos_metadata(src: str, dst: str, flags: int) -> None:
    """Use copyfile.h flags without following source or destination links."""
    import ctypes

    native = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    copyfile = native.copyfile
    copyfile.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    copyfile.restype = ctypes.c_int
    flags |= (1 << 18) | (1 << 19)
    if copyfile(os.fsencode(src), os.fsencode(dst), None, flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), dst)


def copy_local_metadata(
    src: str, dst: str, metadata: FileMetadata, *, copy_flags: bool = True
) -> None:
    """Copy native metadata, then restore the timestamps captured before reading."""
    source = os.lstat(src)
    target = os.lstat(dst)
    if (source.st_uid, source.st_gid) != (target.st_uid, target.st_gid):
        os.chown(dst, source.st_uid, source.st_gid, follow_symlinks=False)
    if sys.platform == "darwin":
        copy_macos_metadata(src, dst, 1 << 2)  # COPYFILE_XATTR
    else:
        # Unlike copystat's best-effort xattr copying, propagate failures:
        # a move must not delete its source if metadata could not be saved.
        if hasattr(os, "listxattr"):
            names = os.listxattr(src, follow_symlinks=False)
            for name in os.listxattr(dst, follow_symlinks=False):
                if name not in names:
                    os.removexattr(dst, name, follow_symlinks=False)
            for name in names:
                value = os.getxattr(src, name, follow_symlinks=False)
                os.setxattr(dst, name, value, follow_symlinks=False)
    apply_local_metadata(dst, metadata)
    if copy_flags and sys.platform == "darwin":
        copy_macos_metadata(src, dst, 1 << 0)  # COPYFILE_ACL
    if copy_flags and hasattr(source, "st_flags") and hasattr(os, "chflags"):
        os.chflags(dst, source.st_flags, follow_symlinks=False)


ZIP_MAGIC = b"PK\x03\x04"
# Temp copies of downloaded or decompressed archives; removed on exit.
TEMP_COPIES: set[str] = set()


def remove_temp_copies() -> None:
    for path in list(TEMP_COPIES):
        try:
            os.unlink(path)
        except OSError:
            pass
    TEMP_COPIES.clear()


# ---------------------------------------------------------------------------
# Transfers: progress and cancellation
# ---------------------------------------------------------------------------


class OpCancelled(BaseException):
    """The user cancelled a running transfer (ESC or Ctrl-C).

    A BaseException so that SDK code catching ``Exception`` (and retrying)
    lets it through; every operation that installs a transfer hook catches
    it explicitly.
    """

    def __init__(self) -> None:
        super().__init__("cancelled")


# Installed by App while a copy/download/upload runs. Called with the
# current position in the stream being transferred (or None to only check
# for cancellation); raises OpCancelled when the user cancels.
_transfer_hooks: list[Callable[[int | None], None]] = []

TRANSFER_CHUNK = 256 * 1024


def transfer_tick(pos: int | None = None) -> None:
    if _transfer_hooks:
        _transfer_hooks[-1](pos)


class ProgressReader(io.RawIOBase):
    """Read-only stream wrapper reporting its position to the transfer hook,
    so that long reads/uploads show progress and can be cancelled."""

    def __init__(self, raw: io.IOBase) -> None:
        self.raw = raw
        self.pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        try:
            return bool(self.raw.seekable())
        except Exception:
            return False

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self.pos = self.raw.seek(offset, whence)
        return self.pos

    def tell(self) -> int:
        try:
            return self.raw.tell()
        except Exception:
            return self.pos

    def read(self, n: int | None = -1) -> bytes:
        parts: list[bytes] = []
        want = -1 if n is None or n < 0 else n
        while want != 0:
            size = TRANSFER_CHUNK if want < 0 else min(want, TRANSFER_CHUNK)
            chunk = self.raw.read(size)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode()
            parts.append(chunk)
            self.pos += len(chunk)
            transfer_tick(self.pos)
            if want > 0:
                want -= len(chunk)
        return b"".join(parts)

    def readall(self) -> bytes:
        return self.read(-1)

    def readinto(self, b) -> int:  # type: ignore[override]
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)

    def close(self) -> None:
        # The source is closed by whoever opened it.
        super().close()


class ProgressWriter(io.BytesIO):
    """In-memory download buffer reporting the downloaded size."""

    def write(self, b) -> int:  # type: ignore[override]
        n = super().write(b)
        transfer_tick(self.tell())
        return n


def stream_size(data: io.IOBase) -> int:
    pos = data.tell()
    end = data.seek(0, io.SEEK_END)
    data.seek(pos)
    return end - pos


def upload_source(data: io.IOBase) -> ProgressReader:
    """A seekable stream with progress for an upload. A non-seekable source
    (e.g. a download from another remote) is read into memory first."""
    try:
        seekable = bool(data.seekable())
    except Exception:
        seekable = False
    if not seekable:
        data = io.BytesIO(ProgressReader(data).read())
    if isinstance(data, ProgressReader):
        return data
    return ProgressReader(data)


class VFS(ABC):
    label: str = ""
    session: OAuthSession | None = None  # set by OAuth-backed remotes
    owned_temp: str = ""  # temp copy this VFS was opened from

    @abstractmethod
    def probe(self, header: bytes, filename: str) -> bool: ...
    @abstractmethod
    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS: ...
    @abstractmethod
    def read_dir(self, path: str) -> list[VFile]: ...
    @abstractmethod
    def read_file(self, path: str) -> io.IOBase: ...
    @abstractmethod
    def write_file(self, path: str, data: io.IOBase) -> None: ...
    @abstractmethod
    def mkdir_all(self, path: str) -> None: ...
    @abstractmethod
    def leave(self) -> None: ...

    def get_metadata(self, path: str) -> FileMetadata:
        parent, _, name = path.rstrip("/").rpartition("/")
        for item in self.read_dir(parent):
            if item.name == name:
                return FileMetadata(
                    mode=item.mode,
                    mtime_ns=(
                        int(item.mod_time * 1_000_000_000)
                        if item.mod_time
                        else None
                    ),
                    link_target=item.link_target if item.is_symlink() else None,
                )
        return FileMetadata()

    def set_metadata(self, path: str, metadata: FileMetadata) -> None:
        if metadata != FileMetadata():
            raise OSError(
                f"{self.label or type(self).__name__} cannot preserve file "
                "attributes; contents copied without attributes. "
                "Use a TAR archive to transfer attributes."
            )

    def write_symlink(self, path: str, target: str) -> None:
        raise OSError(
            f"{self.label or type(self).__name__} cannot store symlinks"
        )

    def local_path(self, path: str) -> str | None:
        return None

    def release(self) -> None:
        """Leave the VFS and delete the temp copy it was opened from."""
        try:
            self.leave()
        finally:
            if self.owned_temp:
                TEMP_COPIES.discard(self.owned_temp)
                try:
                    os.unlink(self.owned_temp)
                except OSError:
                    pass
                self.owned_temp = ""


class LocalFS(VFS):
    def local_path(self, path: str) -> str:
        return path

    def get_metadata(self, path: str) -> FileMetadata:
        return local_metadata(path)

    def set_metadata(self, path: str, metadata: FileMetadata) -> None:
        apply_local_metadata(path, metadata)

    def write_symlink(self, path: str, target: str) -> None:
        os.symlink(target, path)

    def probe(self, header: bytes, filename: str) -> bool:
        return os.path.isdir(filename)

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        return self

    def read_dir(self, path: str) -> list[VFile]:
        files: list[VFile] = []
        try:
            entries = os.scandir(path)
        except OSError as e:
            raise e
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            ft = FILE_TYPE_FILE
            is_symlink = entry.is_symlink()
            if is_symlink:
                ft = FILE_TYPE_SYMLINK
            elif entry.is_dir(follow_symlinks=False):
                ft = FILE_TYPE_DIR
            executable = ft == FILE_TYPE_FILE and (info.st_mode & 0o111) != 0
            vf = VFile(
                name=entry.name,
                size=info.st_size,
                file_type=ft,
                mod_time=info.st_mtime,
                executable=executable,
                mode=stat.S_IMODE(info.st_mode),
            )
            if is_symlink:
                try:
                    vf.link_target = os.readlink(os.path.join(path, entry.name))
                except OSError:
                    pass
            files.append(vf)
        return sort_files(files)

    def read_file(self, path: str) -> io.IOBase:
        return open(path, "rb")

    def write_file(self, path: str, data: io.IOBase) -> None:
        with open(path, "wb") as f:
            shutil.copyfileobj(data, f)

    def mkdir_all(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    def leave(self) -> None:
        pass


class TarFS(VFS):
    label = "TAR"
    COMPRESS_EXTS = (".tar.z", ".taz")

    def __init__(self) -> None:
        self.dirs: dict[str, list[VFile]] | None = None
        self.archive_path: str = ""
        self.tar_mode: str = "r:"
        self.tf: tarfile.TarFile | None = None
        self._decompressed_tar: str = ""
        self._members: dict[str, tarfile.TarInfo] = {}
        self._batch_data: dict[str, io.BytesIO] = {}

    def probe(self, header: bytes, filename: str) -> bool:
        lower = filename.lower()
        return any(
            lower.endswith(ext)
            for ext in (
                ".tar",
                ".tar.gz",
                ".tgz",
                ".tar.bz2",
                ".tbz2",
                ".tar.xz",
                ".txz",
                *self.COMPRESS_EXTS,
            )
        )

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        lower = filename.lower()
        mode = "r:*"
        if lower.endswith(".gz") or lower.endswith(".tgz"):
            mode = "r:gz"
        elif lower.endswith(".bz2") or lower.endswith(".tbz2"):
            mode = "r:bz2"
        elif lower.endswith(".xz") or lower.endswith(".txz"):
            mode = "r:xz"
        new_fs = TarFS()
        new_fs.archive_path = filename
        new_fs.tar_mode = mode
        try:
            if lower.endswith(self.COMPRESS_EXTS):
                new_fs.archive_path = new_fs._decompress(filename)
                new_fs.tar_mode = "r:"
            new_fs.tf = tarfile.open(new_fs.archive_path, new_fs.tar_mode)
            new_fs._index(new_fs.tf)
        except BaseException:
            new_fs.leave()
            raise
        return new_fs

    def _decompress(self, filename: str) -> str:
        program = shutil.which("gzip")
        if program is None:
            raise OSError("opening UNIX-compressed TAR archives requires gzip")
        with (
            open(filename, "rb") as src,
            tempfile.NamedTemporaryFile(
                prefix="xc-", suffix=".tar", delete=False
            ) as dst,
        ):
            self._decompressed_tar = dst.name
            TEMP_COPIES.add(dst.name)
            result = subprocess.run(
                [program, "-dc"], stdin=src, stdout=dst, stderr=subprocess.PIPE
            )
            if result.returncode:
                detail = result.stderr.decode(errors="replace").strip()
                raise OSError(
                    detail or "failed to decompress UNIX-compressed TAR"
                )
        return self._decompressed_tar

    def _index(self, tf: tarfile.TarFile) -> None:
        dirs: dict[str, list[VFile]] = {"": []}
        seen: set[str] = set()
        members: dict[str, tarfile.TarInfo] = {}
        sizes: dict[str, int] = {}

        def ensure_dir_chain(dir_path: str) -> None:
            if not dir_path:
                return
            parent = os.path.dirname(dir_path)
            if parent == ".":
                parent = ""
            base = os.path.basename(dir_path)
            key = parent + "\x00" + base
            if key in seen:
                return
            seen.add(key)
            ensure_dir_chain(parent)
            dirs.setdefault(parent, []).append(
                VFile(name=base, file_type=FILE_TYPE_DIR)
            )

        for member in tf:
            name = os.path.normpath(member.name)
            if name in (".", ""):
                continue
            if os.path.isabs(name) or name == ".." or name.startswith("../"):
                raise OSError(f"unsafe archive path: {member.name}")
            d = os.path.dirname(name)
            if d == ".":
                d = ""
            base = os.path.basename(name)

            ft = FILE_TYPE_FILE
            size = member.size
            if member.isdir():
                ft = FILE_TYPE_DIR
            elif member.issym():
                ft = FILE_TYPE_SYMLINK
            elif member.islnk():
                ft = FILE_TYPE_HARDLINK
                # TAR hard links refer to an earlier member by archive path.
                size = sizes.get(os.path.normpath(member.linkname), 0)

            sizes[name] = size
            members[name] = member
            if member.isdir():
                dirs.setdefault(name, [])
            key = d + "\x00" + base
            if key in seen:
                continue
            seen.add(key)
            ensure_dir_chain(d)
            dirs.setdefault(d, []).append(
                VFile(
                    name=base,
                    size=size,
                    file_type=ft,
                    mod_time=member.mtime,
                    mode=member.mode,
                    executable=bool(member.mode & 0o111),
                    link_target=member.linkname if member.issym() else "",
                )
            )

        for d in dirs:
            dirs[d] = sort_files(dirs[d])
        self.dirs = dirs
        self._members = members

    def read_dir(self, path: str) -> list[VFile]:
        if self.dirs is None:
            raise OSError("tar not opened")
        if path not in self.dirs:
            raise OSError(f"directory not found in archive: {path}")
        return self.dirs[path]

    def read_file(self, path: str) -> io.IOBase:
        if path in self._batch_data:
            return io.BytesIO(self._batch_data[path].getvalue())
        if self.tf is not None and path in self._members:
            f = self.tf.extractfile(self._members[path])
            if f is None:
                raise OSError(f"cannot read {path} from tar archive")
            data = f.read()
            f.close()
            return io.BytesIO(data)
        tf = tarfile.open(self.archive_path, self.tar_mode)
        member = tf.getmember(path)
        f = tf.extractfile(member)
        if f is None:
            tf.close()
            raise OSError(f"cannot read {path} from tar archive")
        data = f.read()
        f.close()
        tf.close()
        return io.BytesIO(data)

    def get_metadata(self, path: str) -> FileMetadata:
        member = self._members.get(path)
        if member is None:
            return FileMetadata()  # An implicit archive directory.
        if not (
            member.isfile()
            or member.isdir()
            or member.issym()
            or member.islnk()
        ):
            raise OSError(f"unsupported archive entry: {path}")
        return FileMetadata(
            mode=member.mode,
            mtime_ns=int(member.mtime * 1_000_000_000),
            link_target=member.linkname if member.issym() else None,
        )

    def file_paths(self) -> list[str]:
        """Regular file paths in the archive."""
        return [path for path, m in self._members.items() if m.isfile()]

    def read_files(self, paths: set[str]) -> dict[str, io.BytesIO]:
        """Extract multiple files in one sequential pass (no repeated decompression)."""
        result: dict[str, io.BytesIO] = {}
        remaining = set(paths)
        stream_mode = self.tar_mode.replace("r:", "r|")
        with tarfile.open(self.archive_path, stream_mode) as tf:
            for member in tf:
                if not remaining:
                    break
                name = os.path.normpath(member.name)
                if name in remaining and member.isfile():
                    f = tf.extractfile(member)
                    if f is not None:
                        result[name] = io.BytesIO(f.read())
                        f.close()
                    remaining.discard(name)
        return result

    def write_file(self, path: str, data: io.IOBase) -> None:
        raise OSError("writing to tar archives not supported")

    def mkdir_all(self, path: str) -> None:
        raise OSError("creating directories in tar archives not supported")

    def leave(self) -> None:
        if self.tf is not None:
            self.tf.close()
            self.tf = None
        if self._decompressed_tar:
            try:
                os.unlink(self._decompressed_tar)
            except FileNotFoundError:
                pass
            TEMP_COPIES.discard(self._decompressed_tar)
            self._decompressed_tar = ""
        self._members = {}
        self._batch_data = {}
        self.dirs = None
        self.archive_path = ""


class ZipFS(VFS):
    label = "ZIP"

    def __init__(self) -> None:
        self.dirs: dict[str, list[VFile]] | None = None
        self.archive_path: str = ""
        self._infos: dict[str, zipfile.ZipInfo] = {}

    # Office documents that are ZIP containers (OOXML and OpenDocument).
    OFFICE_EXTS = (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp")

    def probe(self, header: bytes, filename: str) -> bool:
        lower = filename.lower()
        if lower.endswith(".zip"):
            return True
        # Only when the content really is a ZIP (encrypted Office files
        # are OLE containers and fall through to the associations).
        return lower.endswith(self.OFFICE_EXTS) and header.startswith(ZIP_MAGIC)

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        zf = zipfile.ZipFile(filename, "r")
        dirs: dict[str, list[VFile]] = {}
        seen: set[str] = set()

        def ensure_dir_chain(dir_path: str) -> None:
            if not dir_path:
                return
            parent = os.path.dirname(dir_path)
            if parent == ".":
                parent = ""
            base = os.path.basename(dir_path)
            key = parent + "\x00" + base
            if key in seen:
                return
            seen.add(key)
            ensure_dir_chain(parent)
            dirs.setdefault(parent, []).append(
                VFile(name=base, file_type=FILE_TYPE_DIR)
            )

        for info in zf.infolist():
            name = os.path.normpath(info.filename)
            if name in (".", ""):
                continue
            if os.path.isabs(name) or name == ".." or name.startswith("../"):
                zf.close()
                raise OSError(f"unsafe archive path: {info.filename}")
            d = os.path.dirname(name)
            if d == ".":
                d = ""
            base = os.path.basename(name)
            if not base:
                continue

            is_dir = info.filename.endswith("/")
            ft = FILE_TYPE_DIR if is_dir else FILE_TYPE_FILE
            unix_mode = (
                info.external_attr >> 16 if info.create_system == 3 else 0
            )
            if stat.S_ISLNK(unix_mode):
                ft = FILE_TYPE_SYMLINK
            if is_dir:
                dirs.setdefault(name, [])

            key = d + "\x00" + base
            if key in seen:
                continue
            seen.add(key)
            ensure_dir_chain(d)

            mod_time = 0.0
            try:
                from datetime import datetime as _dt

                mod_time = _dt(*info.date_time).timestamp()
            except (ValueError, OSError):
                pass

            dirs.setdefault(d, []).append(
                VFile(
                    name=base,
                    size=info.file_size,
                    file_type=ft,
                    mod_time=mod_time,
                    mode=stat.S_IMODE(unix_mode) if unix_mode else None,
                    executable=bool(unix_mode & 0o111),
                    link_target=(
                        os.fsdecode(zf.read(info))
                        if ft == FILE_TYPE_SYMLINK
                        else ""
                    ),
                )
            )

        infos = {
            os.path.normpath(info.filename): info for info in zf.infolist()
        }
        zf.close()
        for d in dirs:
            dirs[d] = sort_files(dirs[d])
        new_fs = ZipFS()
        new_fs.dirs = dirs
        new_fs.archive_path = filename
        new_fs._infos = infos
        return new_fs

    def read_dir(self, path: str) -> list[VFile]:
        if self.dirs is None:
            raise OSError("zip not opened")
        if path not in self.dirs:
            raise OSError(f"directory not found in archive: {path}")
        return self.dirs[path]

    def read_file(self, path: str) -> io.IOBase:
        zf = zipfile.ZipFile(self.archive_path, "r")
        data = zf.read(self._infos.get(path, path))
        zf.close()
        return io.BytesIO(data)

    def get_metadata(self, path: str) -> FileMetadata:
        info = self._infos.get(path)
        if info is None:
            return FileMetadata()
        unix_mode = info.external_attr >> 16 if info.create_system == 3 else 0
        try:
            mtime = int(datetime(*info.date_time).timestamp() * 1_000_000_000)
        except (ValueError, OSError):
            mtime = None
        return FileMetadata(
            mode=stat.S_IMODE(unix_mode) if unix_mode else None,
            mtime_ns=mtime,
            link_target=(
                os.fsdecode(self.read_file(path).read())
                if stat.S_ISLNK(unix_mode)
                else None
            ),
        )

    def write_file(self, path: str, data: io.IOBase) -> None:
        raise OSError("writing to zip archives not supported")

    def mkdir_all(self, path: str) -> None:
        raise OSError("creating directories in zip archives not supported")

    def leave(self) -> None:
        self.dirs = None
        self.archive_path = ""
        self._infos = {}


SEVENZIP_MAGIC = b"7z\xbc\xaf\x27\x1c"
SEVENZIP_PROGRAMS = ("7zz", "7z", "7za")
RAR_MAGIC = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")


def sevenzip_program() -> str | None:
    """Path of the first 7-Zip command line program found on PATH."""
    for name in SEVENZIP_PROGRAMS:
        path = shutil.which(name)
        if path:
            return path
    return None


def parse_unix_mode(text: str) -> int | None:
    """Turn an `ls -l` style mode (`-rwxr-xr-x`) into a st_mode value."""
    if len(text) != 10:
        return None
    kinds = {
        "-": stat.S_IFREG,
        "d": stat.S_IFDIR,
        "l": stat.S_IFLNK,
        "b": stat.S_IFBLK,
        "c": stat.S_IFCHR,
        "p": stat.S_IFIFO,
        "s": stat.S_IFSOCK,
    }
    if text[0] not in kinds:
        return None
    mode = kinds[text[0]]
    bits = (
        (stat.S_IRUSR, stat.S_IWUSR, stat.S_IXUSR, stat.S_ISUID),
        (stat.S_IRGRP, stat.S_IWGRP, stat.S_IXGRP, stat.S_ISGID),
        (stat.S_IROTH, stat.S_IWOTH, stat.S_IXOTH, stat.S_ISVTX),
    )
    for i, (r, w, x, special) in enumerate(bits):
        part = text[1 + i * 3 : 4 + i * 3]
        if part[0] == "r":
            mode |= r
        elif part[0] != "-":
            return None
        if part[1] == "w":
            mode |= w
        elif part[1] != "-":
            return None
        if part[2] == "x":
            mode |= x
        elif part[2] in "sStT":
            mode |= special | (x if part[2] in "st" else 0)
        elif part[2] != "-":
            return None
    return mode


@dataclass
class SevenZipEntry:
    path: str
    size: int = 0
    mtime: float = 0.0
    unix_mode: int = 0  # full st_mode, 0 when the archive has none
    is_dir: bool = False
    encrypted: bool = False
    link_target: str | None = None
    data_path: str | None = None

    @property
    def is_symlink(self) -> bool:
        return self.link_target is not None or stat.S_ISLNK(self.unix_mode)


def parse_7z_listing(text: str) -> list[SevenZipEntry]:
    """Parse `7z l -slt -ba` output (blank-line separated `Key = value`)."""
    entries: list[SevenZipEntry] = []
    for block in text.split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition(" = ")
            if not sep:
                key, sep, value = line.partition(" =")
            if sep:
                fields[key.strip()] = value
        if "Path" not in fields:
            continue
        entry = SevenZipEntry(path=fields["Path"])
        try:
            entry.size = int(fields.get("Size") or 0)
        except ValueError:
            pass
        modified = (fields.get("Modified") or "").strip()
        if modified:
            date, _, frac = modified.partition(".")
            try:
                entry.mtime = datetime.strptime(
                    date, "%Y-%m-%d %H:%M:%S"
                ).timestamp() + (float("0." + frac) if frac.isdigit() else 0)
            except (ValueError, OSError):
                pass
        attrs = (fields.get("Attributes") or "").split()
        for token in attrs[1:] or attrs:
            mode = parse_unix_mode(token)
            if mode is not None:
                entry.unix_mode = mode
                break
        entry.is_dir = (
            (bool(attrs) and "D" in attrs[0])
            or fields.get("Folder") == "+"
            or stat.S_ISDIR(entry.unix_mode)
        )
        entry.encrypted = fields.get("Encrypted") == "+"
        entry.link_target = fields.get("Symbolic Link") or None
        entry.data_path = (
            fields.get("Hard Link") or fields.get("Copy Link") or None
        )
        if entry.is_symlink:
            entry.is_dir = False
        entries.append(entry)
    return entries


class SevenZipFS(VFS):
    """Read-only archive access through the 7-Zip command line program.

    Listing uses `l -slt -ba`; files are streamed with `e -so`. `-spd`
    turns off wildcard matching so names are taken literally, and an
    empty `-p` keeps 7-Zip from prompting for a password on the terminal.
    """

    label = "7Z"
    archive_format = "7z"

    def __init__(self) -> None:
        self.dirs: dict[str, list[VFile]] | None = None
        self.archive_path: str = ""
        self.program: str = ""
        self._entries: dict[str, SevenZipEntry] = {}
        self._order: list[SevenZipEntry] = []  # archive order, all entries
        self._batch_data: dict[str, io.BytesIO] = {}

    def probe(self, header: bytes, filename: str) -> bool:
        if not (
            filename.lower().endswith(".7z")
            or header.startswith(SEVENZIP_MAGIC)
        ):
            return False
        return sevenzip_program() is not None

    def _run(self, args: list[str], what: str) -> bytes:
        try:
            proc = subprocess.run(
                [self.program, *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
        except OSError as e:
            raise OSError(f"7-Zip: {e}") from e
        if proc.returncode != 0:
            lines = [
                line.strip()
                for line in proc.stderr.decode(errors="replace").splitlines()
                if line.strip()
            ]
            detail = next(
                (line for line in lines if line.startswith("ERROR")),
                lines[0] if lines else f"exit code {proc.returncode}",
            )
            if "password" in detail.lower():
                detail = "encrypted archives are not supported"
            raise OSError(f"7-Zip cannot {what}: {detail}")
        return proc.stdout

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        program = sevenzip_program()
        if not program:
            raise OSError("7-Zip program (7zz, 7z or 7za) not found")
        return self._open(filename, program)

    def _open(self, filename: str, program: str) -> SevenZipFS:
        new_fs = type(self)()
        new_fs.program = program
        new_fs.archive_path = filename
        out = new_fs._run(
            ["l", "-slt", "-ba", "-p", "--", filename], "list archive"
        )
        listing = parse_7z_listing(
            out.decode("utf-8", errors="surrogateescape")
        )
        dirs: dict[str, list[VFile]] = {"": []}
        seen: set[str] = set()
        entries: dict[str, SevenZipEntry] = {}
        order: list[SevenZipEntry] = []

        def ensure_dir_chain(dir_path: str) -> None:
            if not dir_path:
                return
            parent = os.path.dirname(dir_path)
            base = os.path.basename(dir_path)
            key = parent + "\x00" + base
            if key in seen:
                return
            seen.add(key)
            ensure_dir_chain(parent)
            dirs.setdefault(parent, []).append(
                VFile(name=base, file_type=FILE_TYPE_DIR)
            )

        for entry in listing:
            name = os.path.normpath(entry.path.replace("\\", "/"))
            if name in (".", ""):
                continue
            if os.path.isabs(name) or name == ".." or name.startswith("../"):
                raise OSError(f"unsafe archive path: {entry.path}")
            order.append(entry)
            d = os.path.dirname(name)
            base = os.path.basename(name)
            if entry.is_dir:
                dirs.setdefault(name, [])
            key = d + "\x00" + base
            if key in seen:
                continue
            seen.add(key)
            entries[name] = entry
            perm = stat.S_IMODE(entry.unix_mode) if entry.unix_mode else None
            dirs.setdefault(d, []).append(
                VFile(
                    name=base,
                    size=0 if entry.is_dir else entry.size,
                    file_type=(
                        FILE_TYPE_DIR
                        if entry.is_dir
                        else (
                            FILE_TYPE_SYMLINK
                            if entry.is_symlink
                            else FILE_TYPE_FILE
                        )
                    ),
                    mod_time=entry.mtime,
                    mode=perm,
                    executable=bool(perm and perm & 0o111),
                    link_target=entry.link_target or "",
                )
            )
        for name in entries:
            ensure_dir_chain(os.path.dirname(name))
        new_fs._entries = entries
        new_fs._order = order

        links = {
            path
            for path, entry in entries.items()
            if entry.is_symlink
            and entry.link_target is None
            and not entry.encrypted
        }
        targets: dict[str, io.BytesIO] = {}
        if links:
            try:
                targets = new_fs.read_files(links)
            except OSError as e:
                log.warning(
                    "%s: cannot read symlink targets: %s",
                    self.archive_format,
                    e,
                )
        for d, files in dirs.items():
            for vf in files:
                path = f"{d}/{vf.name}" if d else vf.name
                if path in targets:
                    vf.link_target = os.fsdecode(targets[path].getvalue())
            dirs[d] = sort_files(files)
        new_fs.dirs = dirs
        return new_fs

    def read_dir(self, path: str) -> list[VFile]:
        if self.dirs is None:
            raise OSError(f"{self.archive_format} not opened")
        if path not in self.dirs:
            raise OSError(f"directory not found in archive: {path}")
        return self.dirs[path]

    def _check_readable(self, path: str) -> SevenZipEntry:
        entry = self._entries.get(path)
        if entry is None or entry.is_dir:
            raise OSError(f"file not found in archive: {path}")
        if entry.encrypted:
            raise OSError(f"encrypted archive entry not supported: {path}")
        return entry

    def read_file(self, path: str) -> io.BytesIO:
        if path in self._batch_data:
            return io.BytesIO(self._batch_data[path].getvalue())
        entry = self._check_readable(path)
        if entry.link_target is not None:
            return io.BytesIO(os.fsencode(entry.link_target))
        followed = {path}
        while entry.data_path is not None:
            target = os.path.normpath(entry.data_path.replace("\\", "/"))
            if target in followed:
                raise OSError(f"cyclic archive link: {path}")
            followed.add(target)
            entry = self._check_readable(target)
            if entry.is_symlink:
                raise OSError(f"invalid archive file link: {path}")
        data = self._run(
            ["e", "-so", "-spd", "-p", "--", self.archive_path, entry.path],
            f"read {path}",
        )
        if len(data) != entry.size:
            raise OSError(f"7-Zip returned a short read for {path}")
        return io.BytesIO(data)

    def file_paths(self) -> list[str]:
        """Regular file paths that 7-Zip can extract directly in a batch."""
        return [
            path
            for path, entry in self._entries.items()
            if not entry.is_dir
            and not entry.is_symlink
            and entry.data_path is None
        ]

    def read_files(self, paths: set[str]) -> dict[str, io.BytesIO]:
        """Extract several files with one 7-Zip run.

        Each solid block is decompressed once. `e -so` writes the selected
        files back to back in archive order, so the stream is split by the
        sizes from the listing.
        """
        wanted: dict[str, str] = {}
        result: dict[str, io.BytesIO] = {}
        for path in paths:
            entry = self._check_readable(path)
            if entry.link_target is not None or entry.data_path is not None:
                result[path] = self.read_file(path)
            else:
                wanted[entry.path] = path
        if not wanted:
            return result
        selected = [e for e in self._order if e.path in wanted and not e.is_dir]
        fd, list_file = tempfile.mkstemp(prefix="xc-7z-", suffix=".txt")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for name in wanted:
                    f.write(name + "\n")
            data = self._run(
                [
                    "e",
                    "-so",
                    "-spd",
                    "-p",
                    "-scsUTF-8",
                    "-i@" + list_file,
                    "--",
                    self.archive_path,
                ],
                "extract files",
            )
        finally:
            try:
                os.unlink(list_file)
            except OSError:
                pass
        if len(data) != sum(e.size for e in selected):
            raise OSError("7-Zip returned unexpected data for tagged files")
        pos = 0
        for entry in selected:
            chunk = data[pos : pos + entry.size]
            pos += entry.size
            result[wanted[entry.path]] = io.BytesIO(chunk)
        return result

    def get_metadata(self, path: str) -> FileMetadata:
        entry = self._entries.get(path)
        if entry is None:
            return FileMetadata()  # An implicit archive directory.
        link_target = entry.link_target
        if entry.is_symlink and link_target is None:
            link_target = os.fsdecode(self.read_file(path).read())
        return FileMetadata(
            mode=stat.S_IMODE(entry.unix_mode) if entry.unix_mode else None,
            mtime_ns=int(entry.mtime * 1_000_000_000) if entry.mtime else None,
            link_target=link_target,
        )

    def write_file(self, path: str, data: io.IOBase) -> None:
        raise OSError(
            f"writing to {self.archive_format} archives not supported"
        )

    def mkdir_all(self, path: str) -> None:
        raise OSError(
            f"creating directories in {self.archive_format} archives not supported"
        )

    def leave(self) -> None:
        self.dirs = None
        self.archive_path = ""
        self._entries = {}
        self._order = []
        self._batch_data = {}


class RarFS(SevenZipFS):
    label = "RAR"
    archive_format = "RAR"

    def probe(self, header: bytes, filename: str) -> bool:
        return filename.lower().endswith(".rar") or header.startswith(RAR_MAGIC)

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        for directory in dict.fromkeys(os.get_exec_path()):
            for name in ("7zz", "7z"):
                program = shutil.which(name, path=directory or os.curdir)
                if program is None:
                    continue
                try:
                    info = subprocess.run(
                        [program, "i"],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                    )
                except OSError:
                    continue
                # The Rar handler can list archives without the Rar3 codec.
                if info.returncode == 0 and b"Rar3" in info.stdout.split():
                    return self._open(filename, program)
        raise OSError("RAR archives require 7-Zip with RAR codecs (7zz or 7z)")


class CompressedFS(VFS):
    label = "GZ"

    EXTS: dict[str, tuple[str, type]] = {
        ".gz": ("GZ", gzip.GzipFile),
        ".bz2": ("BZ2", bz2.BZ2File),
        ".xz": ("XZ", lzma.LZMAFile),
        ".lzma": ("LZMA", lzma.LZMAFile),
    }

    # Extensions that other VFS types handle (TarFS)
    SKIP = (".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")

    def __init__(self) -> None:
        self.inner_name: str = ""
        self.inner_size: int = 0
        self.inner_mtime: float = 0.0
        self.archive_path: str = ""
        self.ext: str = ""
        self.inner_mode: int | None = None

    def probe(self, header: bytes, filename: str) -> bool:
        lower = filename.lower()
        if any(lower.endswith(s) for s in self.SKIP):
            return False
        return any(lower.endswith(ext) for ext in self.EXTS)

    def _ext(self, filename: str) -> str:
        lower = filename.lower()
        for ext in self.EXTS:
            if lower.endswith(ext):
                return ext
        return ""

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        ext = self._ext(filename)
        label, opener = self.EXTS[ext]
        base = os.path.basename(filename)
        inner_name = base[: -len(ext)]
        if not inner_name:
            inner_name = base + ".out"

        # Read to get the decompressed size and mtime
        with opener(filename, "rb") as f:
            data = f.read()
            stored_mtime = getattr(f, "mtime", None)

        try:
            file_mtime = os.path.getmtime(filename)
        except OSError:
            file_mtime = 0.0

        new_fs = CompressedFS()
        new_fs.label = label
        new_fs.inner_name = inner_name
        new_fs.inner_size = len(data)
        new_fs.inner_mtime = file_mtime
        if stored_mtime is not None:
            new_fs.inner_mtime = stored_mtime
        new_fs.inner_mode = stat.S_IMODE(os.stat(filename).st_mode)
        new_fs.archive_path = filename
        new_fs.ext = ext
        return new_fs

    def read_dir(self, path: str) -> list[VFile]:
        if path != "":
            raise OSError(f"directory not found: {path}")
        return [
            VFile(
                name=self.inner_name,
                size=self.inner_size,
                file_type=FILE_TYPE_FILE,
                mod_time=self.inner_mtime,
                mode=self.inner_mode,
            )
        ]

    def read_file(self, path: str) -> io.IOBase:
        _, opener = self.EXTS[self.ext]
        with opener(self.archive_path, "rb") as f:
            data = f.read()
        return io.BytesIO(data)

    def write_file(self, path: str, data: io.IOBase) -> None:
        raise OSError("writing to compressed archives not supported")

    def mkdir_all(self, path: str) -> None:
        raise OSError(
            "creating directories in compressed archives not supported"
        )

    def leave(self) -> None:
        pass


# ---------------------------------------------------------------------------
# jBASE hashed files (J4, JR)
# ---------------------------------------------------------------------------

JBASE_J4_MAGIC = b"JBC__HS4"
JBASE_JR_MAGIC = b"JBC__HSR"
JBASE_J3_MAGIC = b"JBC__HS3"
JBASE_JP_MAGIC = b"JBC__HSP"
# Attribute, value and subvalue marks, outermost first
JBASE_MARKS = (b"\xfe", b"\xfd", b"\xfc")


def jbase_int(buf: bytes, at: int, size: int) -> int:
    if at < 0 or at + size > len(buf):
        raise OSError("damaged jBASE file")
    return int.from_bytes(buf[at : at + size], "big")


def jbase_name(key: bytes) -> str:
    """A record key as a file name: `/`, `%` and control bytes escaped."""
    try:
        text = key.decode("utf-8")
    except UnicodeDecodeError:
        text = key.decode("latin-1")
    if text in ("", ".", ".."):
        return "%" + text.replace(".", "%2E")
    return "".join(
        f"%{ord(c):02X}" if c in "/%" or ord(c) < 0x20 or ord(c) == 0x7F else c
        for c in text
    )


@dataclass
class JBaseRecord:
    key: bytes
    size: int
    mod_time: float
    group: int  # file offset of the group the record is in
    at: int  # offset of the record in the group's data


class JBaseReader(ABC):
    """Read-only access to one hashed file, group by group."""

    label = ""

    def __init__(self, f: io.BufferedReader) -> None:
        self.f = f

    def read(self, at: int, size: int) -> bytes:
        self.f.seek(at)
        data = self.f.read(size)
        if len(data) < size:
            raise OSError("damaged jBASE file: short read")
        return data

    @abstractmethod
    def groups(self) -> Iterator[tuple[int, bytes]]:
        """Every group in scan order: its file offset and its data."""

    @abstractmethod
    def group(self, at: int) -> bytes: ...

    @abstractmethod
    def parse(self, data: bytes) -> Iterator[tuple[int, bytes, int, int]]:
        """Yield (offset, key, body length, time) for each record."""

    @abstractmethod
    def body(self, data: bytes, at: int) -> bytes: ...


class J4Reader(JBaseReader):
    label = "J4"
    FRAME_HEADER = 0x34
    RECORD_HEADER = 0x10

    def __init__(self, f: io.BufferedReader) -> None:
        super().__init__(f)
        head = self.read(0, 0x98)
        self.frame_size = jbase_int(head, 0x08, 4)
        # Bodies of this size or more are kept out of the group
        self.secondary_size = jbase_int(head, 0x0C, 4)
        self.count = jbase_int(head, 0x10, 4)
        self.offset = jbase_int(head, 0x28, 8)
        if self.frame_size <= self.FRAME_HEADER or not self.count:
            raise OSError("damaged jBASE file: bad header")

    def groups(self) -> Iterator[tuple[int, bytes]]:
        for n in range(self.count):
            at = self.offset + n * self.frame_size
            yield at, self.group(at)

    def group(self, at: int) -> bytes:
        """A base frame and its overflow frames as one byte string."""
        frame = self.read(at, self.frame_size)
        used = jbase_int(frame, 0x30, 4)
        data = bytearray(frame[self.FRAME_HEADER :])
        following = jbase_int(frame, 0x08, 4)
        if following > os.fstat(self.f.fileno()).st_size // self.frame_size:
            raise OSError("damaged jBASE file: bad chain")
        for _ in range(following):
            frame = self.read(jbase_int(frame, 0, 8), self.frame_size)
            size = jbase_int(frame, 0x30, 4)
            used += size
            data += frame[self.FRAME_HEADER : self.FRAME_HEADER + size]
        return bytes(data[:used])

    def parse(self, data: bytes) -> Iterator[tuple[int, bytes, int, int]]:
        at = 0
        while len(data) - at > self.RECORD_HEADER:
            key_length = jbase_int(data, at, 4) & 0x0FFFFFFF
            length = jbase_int(data, at + 4, 4)
            key_start = at + self.RECORD_HEADER
            key = data[key_start : key_start + key_length]
            if data[key_start + key_length : key_start + key_length + 1] != (
                b"\xff"
            ):
                raise OSError("damaged jBASE file: bad record")
            yield at, key, length, jbase_int(data, at + 8, 8)
            if length < self.secondary_size:
                at += key_length + length + 0x12
            else:
                at += key_length + 0x19

    def body(self, data: bytes, at: int) -> bytes:
        key_length = jbase_int(data, at, 4) & 0x0FFFFFFF
        length = jbase_int(data, at + 4, 4)
        start = at + self.RECORD_HEADER + key_length + 1
        if length >= self.secondary_size:
            data, start = self.group(jbase_int(data, start, 8)), 0
        if start + length > len(data):
            raise OSError("damaged jBASE file: short record")
        return data[start : start + length]


class JRReader(JBaseReader):
    label = "JR"
    TABLE = 0xD8  # offset of the pointer table in the header
    FRAME_HEADER = 0x18
    RECORD_HEADER = 0x0C
    OUTSIDE = 0x10000  # in the key length field: the body is out of the group
    DATA, POINTERS, BODY = 0xDADA, 0xCAFE, 0xBEEF

    def __init__(self, f: io.BufferedReader) -> None:
        super().__init__(f)
        head = self.read(0, 0x1000)
        self.frame_size = jbase_int(head, 0x08, 4)
        if self.frame_size <= self.FRAME_HEADER:
            raise OSError("damaged jBASE file: bad header")
        internal = [
            jbase_int(head, at, 4) & 0xFFFF for at in (0x10, 0x40, 0xC4)
        ]
        self.internal = internal[: internal.index(0) if 0 in internal else 3]
        external = [jbase_int(head, 0x84 + 2 * n, 2) for n in range(32)]
        self.external = external[: external.index(0) if 0 in external else 32]
        if not self.internal or not self.external:
            raise OSError("damaged jBASE file: no modulo")
        self.table = [
            jbase_int(head, at, 8) for at in range(self.TABLE, 0x1000, 8)
        ]

    def groups(self) -> Iterator[tuple[int, bytes]]:
        levels = len(self.internal)
        seen: set[int] = set()

        def frames(pointer: int, level: int) -> Iterator[tuple[int, bytes]]:
            if not pointer:
                return
            if pointer in seen:
                raise OSError("damaged jBASE file: frame loop")
            seen.add(pointer)
            frame = self.read(pointer, self.frame_size)
            kind = jbase_int(frame, 0, 2)
            if kind == self.DATA:
                yield pointer, self.data(frame)
            elif kind == self.POINTERS:
                modulo = self.external[min(level, len(self.external) - 1)]
                for n in range(modulo):
                    child = jbase_int(frame, self.FRAME_HEADER + 8 * n, 8)
                    yield from frames(child, level + 1)
            else:
                raise OSError(f"damaged jBASE file: frame type {kind:#06x}")

        def slots(start: int, level: int) -> Iterator[tuple[int, bytes]]:
            for index in range(self.internal[level]):
                if start + index >= len(self.table):
                    raise OSError("damaged jBASE file: bad table")
                pointer = self.table[start + index]
                if 0 < pointer <= 0xFFF:
                    if level + 1 >= levels or pointer < self.TABLE:
                        raise OSError("damaged jBASE file: bad table")
                    yield from slots((pointer - self.TABLE) // 8, level + 1)
                else:
                    yield from frames(
                        pointer, 0 if level >= levels - 1 else level
                    )

        yield from slots(0, 0)

    def data(self, frame: bytes) -> bytes:
        used = jbase_int(frame, 2, 2)
        return frame[self.FRAME_HEADER : self.FRAME_HEADER + used]

    def group(self, at: int) -> bytes:
        return self.data(self.read(at, self.frame_size))

    def parse(self, data: bytes) -> Iterator[tuple[int, bytes, int, int]]:
        at = 0
        while len(data) - at > self.RECORD_HEADER:
            field = jbase_int(data, at, 4)
            key_length = field & 0xFFFF
            length = jbase_int(data, at + 4, 4)
            key_start = at + self.RECORD_HEADER
            key = data[key_start : key_start + key_length]
            if data[key_start + key_length : key_start + key_length + 1] != (
                b"\xff"
            ):
                raise OSError("damaged jBASE file: bad record")
            yield at, key, length, jbase_int(data, at + 8, 4)
            if field & self.OUTSIDE:
                at += key_length + 0x15
            else:
                at += key_length + length + 0x0E

    def body(self, data: bytes, at: int) -> bytes:
        field = jbase_int(data, at, 4)
        length = jbase_int(data, at + 4, 4)
        start = at + self.RECORD_HEADER + (field & 0xFFFF) + 1
        if not field & self.OUTSIDE:
            if start + length > len(data):
                raise OSError("damaged jBASE file: short record")
            return data[start : start + length]
        out = bytearray()
        pointer = jbase_int(data, start, 8)
        while pointer and len(out) < length:
            frame = self.read(pointer, self.frame_size)
            if jbase_int(frame, 0, 2) != self.BODY:
                raise OSError("damaged jBASE file: bad body frame")
            out += frame[self.FRAME_HEADER :]
            pointer = jbase_int(frame, 0x10, 8)
        if len(out) < length:
            raise OSError("damaged jBASE file: short record")
        return bytes(out[:length])


class J3Reader(JBaseReader):
    """J3, and JP with 8-byte file offsets (`POINTER`)."""

    label = "J3"
    POINTER = 4  # size of a file offset
    RECORD_HEADER = 0x0C
    OUTSIDE = 0x10000  # in the key length field: the body is out of the group
    BASE, OVERFLOW, DATA = 1, 2, 3  # frame types

    def __init__(self, f: io.BufferedReader) -> None:
        super().__init__(f)
        size = self.POINTER
        head = self.read(0, 0x28 + 3 * size)
        self.frame_size = jbase_int(head, 0x08, 4)
        self.count = jbase_int(head, 0x10, 4)
        self.offset = jbase_int(head, 0x24, size)
        # Frame header: next (P), previous (P), type (4), then by type
        self.kind = 2 * size
        self.used = 2 * size + 4
        self.base_header = 2 * size + 20
        self.overflow_header = 2 * size + 12
        self.data_header = 2 * size + 4
        if self.frame_size <= self.base_header or not self.count:
            raise OSError("damaged jBASE file: bad header")

    def groups(self) -> Iterator[tuple[int, bytes]]:
        for n in range(self.count):
            at = self.offset + n * self.frame_size
            yield at, self.group(at)

    def group(self, at: int) -> bytes:
        """The used bytes of a group's first frame and overflow frames."""
        frame = self.read(at, self.frame_size)
        if jbase_int(frame, self.kind, 4) != self.BASE:
            raise OSError("damaged jBASE file: bad group frame")
        # JP keeps a size hint in the high half of the used field
        used = jbase_int(frame, self.used, 4) & 0xFFFF
        data = bytearray(frame[self.base_header : used])
        limit = os.fstat(self.f.fileno()).st_size // self.frame_size
        following = jbase_int(frame, 0, self.POINTER)
        while following:
            limit -= 1
            frame = self.read(following, self.frame_size)
            if limit < 0 or jbase_int(frame, self.kind, 4) != self.OVERFLOW:
                raise OSError("damaged jBASE file: bad chain")
            used = jbase_int(frame, self.used, 4)
            data += frame[self.overflow_header : used]
            following = jbase_int(frame, 0, self.POINTER)
        return bytes(data)

    def parse(self, data: bytes) -> Iterator[tuple[int, bytes, int, int]]:
        at = 0
        while len(data) - at > self.RECORD_HEADER:
            field = jbase_int(data, at, 4)
            key_length = field & 0xFFFF
            length = jbase_int(data, at + 4, 4)
            key_start = at + self.RECORD_HEADER
            key = data[key_start : key_start + key_length]
            if data[key_start + key_length : key_start + key_length + 1] != (
                b"\xff"
            ):
                raise OSError("damaged jBASE file: bad record")
            yield at, key, length, jbase_int(data, at + 8, 4)
            if field & self.OUTSIDE:
                at += self.RECORD_HEADER + key_length + 1 + self.POINTER
            else:
                at += self.RECORD_HEADER + key_length + length + 2

    def body(self, data: bytes, at: int) -> bytes:
        field = jbase_int(data, at, 4)
        length = jbase_int(data, at + 4, 4)
        start = at + self.RECORD_HEADER + (field & 0xFFFF) + 1
        if not field & self.OUTSIDE:
            if start + length > len(data):
                raise OSError("damaged jBASE file: short record")
            return data[start : start + length]
        out = bytearray()
        pointer = jbase_int(data, start, self.POINTER)
        while pointer and len(out) < length:
            frame = self.read(pointer, self.frame_size)
            if jbase_int(frame, self.kind, 4) != self.DATA:
                raise OSError("damaged jBASE file: bad body frame")
            out += frame[self.data_header :]
            pointer = jbase_int(frame, 0, self.POINTER)
        if len(out) < length:
            raise OSError("damaged jBASE file: short record")
        return bytes(out[:length])


class JPReader(J3Reader):
    label = "JP"
    POINTER = 8


class JBaseFS(VFS):
    """Read-only view of a jBASE J3, J4, JP or JR hashed file.

    Records are directories named by their keys. A record holds its
    attributes, an attribute with several values holds its values, and a
    value with several subvalues holds its subvalues, each named by its
    position.
    """

    label = "J4"
    READERS: dict[bytes, type[JBaseReader]] = {
        JBASE_J4_MAGIC: J4Reader,
        JBASE_JR_MAGIC: JRReader,
        JBASE_J3_MAGIC: J3Reader,
        JBASE_JP_MAGIC: JPReader,
    }

    def __init__(self) -> None:
        self.reader: JBaseReader | None = None
        self.records: dict[str, JBaseRecord] = {}
        self.cached: tuple[str, bytes] = ("", b"")

    def probe(self, header: bytes, filename: str) -> bool:
        return header[:8] in self.READERS

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        f = open(filename, "rb")
        try:
            new_fs = JBaseFS()
            reader = self.READERS[header[:8]](f)
            new_fs.reader = reader
            new_fs.label = reader.label
            for group, data in reader.groups():
                for at, key, size, mod_time in reader.parse(data):
                    name = jbase_name(key)
                    n = 1
                    while name in new_fs.records:
                        n += 1
                        name = f"{jbase_name(key)}%~{n}"
                    new_fs.records[name] = JBaseRecord(
                        key, size, float(mod_time), group, at
                    )
        except BaseException:
            f.close()
            raise
        return new_fs

    def _node(self, path: str) -> tuple[JBaseRecord, bytes, int]:
        """The record, the bytes and the depth (0 = record) a path names."""
        assert self.reader is not None
        parts = path.split("/")
        record = self.records.get(parts[0])
        if record is None or len(parts) > 4:
            raise OSError(f"not found: {path}")
        if self.cached[0] != parts[0]:
            data = self.reader.group(record.group)
            self.cached = (parts[0], self.reader.body(data, record.at))
        node = self.cached[1]
        for depth, part in enumerate(parts[1:]):
            pieces = node.split(JBASE_MARKS[depth])
            if not part.isdigit() or not 0 < int(part) <= len(pieces):
                raise OSError(f"not found: {path}")
            node = pieces[int(part) - 1]
        return record, node, len(parts) - 1

    @staticmethod
    def _is_dir(node: bytes, depth: int) -> bool:
        return any(mark in node for mark in JBASE_MARKS[depth:])

    def read_dir(self, path: str) -> list[VFile]:
        if path == "":
            return [
                VFile(
                    name=name,
                    size=record.size,
                    file_type=FILE_TYPE_DIR,
                    mod_time=record.mod_time,
                )
                for name, record in self.records.items()
            ]
        record, node, depth = self._node(path)
        if depth and not self._is_dir(node, depth):
            raise OSError(f'not a directory:\n"{path}"')
        pieces = node.split(JBASE_MARKS[depth])
        # Zero padding keeps the positions in order when sorted by name
        width = len(str(len(pieces)))
        return [
            VFile(
                name=str(n).zfill(width),
                size=len(piece),
                file_type=(
                    FILE_TYPE_DIR
                    if self._is_dir(piece, depth + 1)
                    else FILE_TYPE_FILE
                ),
                mod_time=record.mod_time,
            )
            for n, piece in enumerate(pieces, 1)
        ]

    def read_file(self, path: str) -> io.IOBase:
        _, node, depth = self._node(path)
        if not depth or self._is_dir(node, depth):
            raise OSError(f"not a file: {path}")
        return io.BytesIO(node)

    def write_file(self, path: str, data: io.IOBase) -> None:
        raise OSError("writing to jBASE files not supported")

    def mkdir_all(self, path: str) -> None:
        raise OSError("creating directories in jBASE files not supported")

    def leave(self) -> None:
        if self.reader is not None:
            self.reader.f.close()


class S3FS(VFS):
    label = "S3"

    def __init__(self) -> None:
        self.client = None
        self.bucket = ""

    def probe(self, header: bytes, filename: str) -> bool:
        if not filename.lower().endswith(".s3"):
            return False
        return header.startswith(b"type=s3")

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        bucket = access_key = secret_key = region = profile = ""
        with open(filename) as f:
            for line in f:
                line = line.strip()
                if line.startswith("bucket="):
                    bucket = line[len("bucket=") :]
                    if bucket.startswith("s3://"):
                        bucket = bucket[5:]
                elif line.startswith("AWS_ACCESS_KEY_ID="):
                    access_key = line[len("AWS_ACCESS_KEY_ID=") :]
                elif line.startswith("AWS_SECRET_ACCESS_KEY="):
                    secret_key = line[len("AWS_SECRET_ACCESS_KEY=") :]
                elif line.startswith("AWS_REGION="):
                    region = line[len("AWS_REGION=") :]
                elif line.startswith("AWS_PROFILE="):
                    profile = line[len("AWS_PROFILE=") :]
        if not bucket:
            raise OSError(f"no bucket specified in {filename}")
        if not region:
            region = "us-east-1"
        import boto3

        session_kwargs: dict = {}
        if profile:
            session_kwargs["profile_name"] = profile
        session = boto3.Session(**session_kwargs)
        kwargs: dict = {"region_name": region}
        if access_key and secret_key:
            kwargs["aws_access_key_id"] = access_key
            kwargs["aws_secret_access_key"] = secret_key
        client = session.client("s3", **kwargs)
        fs = S3FS()
        fs.client = client
        fs.bucket = bucket
        return fs

    def read_dir(self, path: str) -> list[VFile]:
        if not self.client:
            raise OSError("S3 not connected")
        prefix = path
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        paginator = self.client.get_paginator("list_objects_v2")
        files: list[VFile] = []
        for page in paginator.paginate(
            Bucket=self.bucket,
            Prefix=prefix,
            Delimiter="/",
        ):
            for cp in page.get("CommonPrefixes", []):
                name = cp["Prefix"][len(prefix) :]
                name = name.rstrip("/")
                if name:
                    files.append(VFile(name=name, file_type=FILE_TYPE_DIR))
            for obj in page.get("Contents", []):
                name = obj["Key"][len(prefix) :]
                if not name:
                    continue
                mt = obj.get("LastModified")
                ts = mt.timestamp() if mt else 0.0
                files.append(
                    VFile(name=name, size=obj.get("Size", 0), mod_time=ts)
                )
        return sort_files(files)

    def read_file(self, path: str) -> io.IOBase:
        if not self.client:
            raise OSError("S3 not connected")
        resp = self.client.get_object(Bucket=self.bucket, Key=path)
        return resp["Body"]

    def write_file(self, path: str, data: io.IOBase) -> None:
        if not self.client:
            raise OSError("S3 not connected")
        # A seekable body is streamed by botocore in this thread, so the
        # progress hook sees the upload and can cancel it.
        self.client.put_object(
            Bucket=self.bucket, Key=path, Body=upload_source(data)
        )

    def mkdir_all(self, path: str) -> None:
        pass  # implicit in S3

    def leave(self) -> None:
        self.client = None


class GCSFS(VFS):
    label = "GCS"

    def __init__(self) -> None:
        self.client = None
        self.bucket_name = ""

    def probe(self, header: bytes, filename: str) -> bool:
        if not filename.lower().endswith(".gcs"):
            return False
        return header.startswith(b"type=gcs")

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        bucket_name = key = ""
        with open(filename) as f:
            for line in f:
                line = line.strip()
                if line.startswith("bucket="):
                    bucket_name = line[len("bucket=") :]
                    if bucket_name.startswith("gs://"):
                        bucket_name = bucket_name[5:]
                elif line.startswith("key="):
                    key = line[len("key=") :]
        if not bucket_name:
            raise OSError(f"no bucket specified in {filename}")
        if key:
            key = _expand_home(key)
            if not os.path.isabs(key):
                base = cwd if cwd else os.path.dirname(filename)
                key = os.path.join(base, key)
        from google.cloud import storage as gcs_storage

        kwargs: dict = {}
        if key:
            from google.oauth2 import service_account

            creds = service_account.Credentials.from_service_account_file(key)
            kwargs["credentials"] = creds
        client = gcs_storage.Client(**kwargs)
        fs = GCSFS()
        fs.client = client
        fs.bucket_name = bucket_name
        return fs

    def read_dir(self, path: str) -> list[VFile]:
        if not self.client:
            raise OSError("GCS not connected")
        prefix = path
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        bucket = self.client.bucket(self.bucket_name)
        blobs = bucket.list_blobs(prefix=prefix, delimiter="/")
        files: list[VFile] = []
        for blob in blobs:
            name = blob.name[len(prefix) :]
            if not name:
                continue
            ts = blob.updated.timestamp() if blob.updated else 0.0
            files.append(VFile(name=name, size=blob.size or 0, mod_time=ts))
        for pfx in blobs.prefixes:
            name = pfx[len(prefix) :].rstrip("/")
            if name:
                files.append(VFile(name=name, file_type=FILE_TYPE_DIR))
        return sort_files(files)

    def read_file(self, path: str) -> io.IOBase:
        if not self.client:
            raise OSError("GCS not connected")
        bucket = self.client.bucket(self.bucket_name)
        blob = bucket.blob(path)
        buf = ProgressWriter()
        blob.download_to_file(buf)
        buf.seek(0)
        return buf

    def write_file(self, path: str, data: io.IOBase) -> None:
        if not self.client:
            raise OSError("GCS not connected")
        bucket = self.client.bucket(self.bucket_name)
        blob = bucket.blob(path)
        # Resumable upload in 8 MB chunks (a multiple of 256 KB), read
        # from the stream between requests: shows progress, cancellable.
        blob.chunk_size = 8 * 1024 * 1024
        blob.upload_from_file(upload_source(data))

    def mkdir_all(self, path: str) -> None:
        pass  # implicit in GCS

    def leave(self) -> None:
        if self.client:
            self.client.close()
            self.client = None


class OCIFS(VFS):
    label = "OCI"

    def __init__(self) -> None:
        self.client = None
        self.bucket = ""
        self.namespace = ""

    def probe(self, header: bytes, filename: str) -> bool:
        if not filename.lower().endswith(".oci"):
            return False
        return header.startswith(b"type=oci")

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        bucket = namespace = user = fingerprint = tenancy = region = ""
        key_base64 = key_file = ""
        with open(filename) as f:
            for line in f:
                line = line.strip()
                if line.startswith("bucket="):
                    bucket = line[len("bucket=") :]
                elif line.startswith("OCI_BUCKET_NAMESPACE="):
                    namespace = line[len("OCI_BUCKET_NAMESPACE=") :]
                elif line.startswith("OCI_USER="):
                    user = line[len("OCI_USER=") :]
                elif line.startswith("OCI_FINGERPRINT="):
                    fingerprint = line[len("OCI_FINGERPRINT=") :]
                elif line.startswith("OCI_TENANCY="):
                    tenancy = line[len("OCI_TENANCY=") :]
                elif line.startswith("OCI_REGION="):
                    region = line[len("OCI_REGION=") :]
                elif line.startswith("OCI_KEY_BASE64="):
                    key_base64 = line[len("OCI_KEY_BASE64=") :]
                elif line.startswith("OCI_KEY_FILE="):
                    key_file = line[len("OCI_KEY_FILE=") :]
        if not bucket:
            raise OSError(f"no bucket specified in {filename}")
        if not namespace:
            raise OSError(f"no namespace specified in {filename}")
        import oci

        if key_base64:
            import base64

            key_content = base64.b64decode(key_base64).decode()
            config = {
                "user": user,
                "fingerprint": fingerprint,
                "tenancy": tenancy,
                "region": region,
                "key_content": key_content,
            }
        elif key_file:
            key_file = _expand_home(key_file)
            if not os.path.isabs(key_file):
                base = cwd if cwd else os.path.dirname(filename)
                key_file = os.path.join(base, key_file)
            config = {
                "user": user,
                "fingerprint": fingerprint,
                "tenancy": tenancy,
                "region": region,
                "key_file": key_file,
            }
        else:
            config = oci.config.from_file()
        client = oci.object_storage.ObjectStorageClient(config)
        fs = OCIFS()
        fs.client = client
        fs.bucket = bucket
        fs.namespace = namespace
        return fs

    def read_dir(self, path: str) -> list[VFile]:
        if not self.client:
            raise OSError("OCI not connected")
        prefix = path
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        files: list[VFile] = []
        next_start = None
        while True:
            kwargs: dict = {
                "namespace_name": self.namespace,
                "bucket_name": self.bucket,
                "prefix": prefix,
                "delimiter": "/",
                "fields": "name,size,timeModified",
            }
            if next_start:
                kwargs["start"] = next_start
            resp = self.client.list_objects(**kwargs)
            data = resp.data
            for pfx in data.prefixes or []:
                name = pfx[len(prefix) :].rstrip("/")
                if name:
                    files.append(VFile(name=name, file_type=FILE_TYPE_DIR))
            for obj in data.objects or []:
                name = obj.name[len(prefix) :]
                if not name:
                    continue
                ts = obj.time_modified.timestamp() if obj.time_modified else 0.0
                files.append(VFile(name=name, size=obj.size or 0, mod_time=ts))
            if data.next_start_with:
                next_start = data.next_start_with
            else:
                break
        return sort_files(files)

    def read_file(self, path: str) -> io.IOBase:
        if not self.client:
            raise OSError("OCI not connected")
        resp = self.client.get_object(self.namespace, self.bucket, path)
        buf = ProgressWriter()
        for chunk in resp.data.raw.stream(TRANSFER_CHUNK, decode_content=False):
            buf.write(chunk)
        buf.seek(0)
        return buf

    def write_file(self, path: str, data: io.IOBase) -> None:
        if not self.client:
            raise OSError("OCI not connected")
        body = upload_source(data)
        self.client.put_object(
            self.namespace,
            self.bucket,
            path,
            body,
            content_length=stream_size(body),
        )

    def mkdir_all(self, path: str) -> None:
        pass  # implicit in OCI Object Storage

    def leave(self) -> None:
        self.client = None


def _read_kv_config(filename: str) -> tuple[dict[str, str], str]:
    """Parse a key=value remote config; returns (keys, account name).

    The account defaults to the config file name without its extension.
    """
    cfg: dict[str, str] = {}
    with open(filename) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            cfg[k.strip()] = v.strip()
    account = (
        cfg.get("account") or os.path.splitext(os.path.basename(filename))[0]
    )
    return cfg, account


def error_text(err: BaseException) -> str:
    """Short, readable message for an exception shown in the status line.

    Google API errors are reduced to Google's own message, Dropbox API
    errors to their error tag path (e.g. ``path/not_found``).
    """
    if type(err).__name__ == "HttpError" and hasattr(err, "resp"):
        try:
            reason = err._get_reason().strip()  # googleapiclient
        except Exception:
            reason = ""
        status = getattr(err.resp, "status", "")
        return f"{status}: {reason}" if reason else f"HTTP {status}"
    if type(err).__name__ == "ApiError" and hasattr(err, "error"):
        msg = getattr(err, "user_message_text", None)
        if msg:
            return msg
        tags = []
        e = err.error
        while getattr(e, "_tag", None):
            tags.append(e._tag)
            e = getattr(e, "_value", None)
        if tags:
            return "dropbox: " + "/".join(tags)
    return str(err)


@dataclass
class OAuthSession:
    """A short-lived OAuth2 login, kept in memory only."""

    kind: str  # "dropbox" or "gdrive"
    account: str
    client_id: str
    access_token: str
    expires_at: datetime | None  # naive UTC
    revoke: Callable[[], None]

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.account}"

    def expired(self) -> bool:
        if self.expires_at is None:
            return False
        # Treat the last minute as expired so calls don't fail mid-way.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        return now >= self.expires_at - timedelta(minutes=1)

    def live(self) -> bool:
        return not self.expired() and OAUTH_SESSIONS.get(self.key) is self

    def time_left(self) -> str:
        """Remaining login time as e.g. ``3h42m``, or ``expired``."""
        if self.expires_at is None:
            return ""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        mins = int((self.expires_at - now).total_seconds() // 60)
        if mins < 1:
            return "expired"
        return f"{mins // 60}h{mins % 60:02d}m" if mins >= 60 else f"{mins}m"


# Short-lived OAuth logins ("kind:account" -> session). Never written to
# disk: they are gone when they expire or xc exits.
OAUTH_SESSIONS: dict[str, OAuthSession] = {}

# Dropbox account_id each "dropbox:account" label first logged in as, for the
# life of the process. Survives token expiry so a re-login in the browser as a
# different Dropbox account (several can share one email) is caught; cleared
# by an explicit logout.
OAUTH_ACCOUNT_IDS: dict[str, str] = {}


def oauth_pin_account(key: str, account_id: str) -> None:
    """Bind *key* (``kind:account``) to a provider account id.

    Raises OSError if the label is already bound to a different account.
    """
    pinned = OAUTH_ACCOUNT_IDS.setdefault(key, account_id)
    if pinned != account_id:
        raise OSError(
            f"{key}: logged in as a different account ({account_id}) "
            f"than before ({pinned}); log out from the remotes menu or "
            f"use another account= name"
        )


def oauth_session(kind: str, account: str, client_id: str):
    """Return the live session for kind:account, dropping a stale one."""
    session = OAUTH_SESSIONS.get(f"{kind}:{account}")
    if session and (session.client_id != client_id or session.expired()):
        oauth_logout(session.key)  # revokes it if still valid
        session = None
    return session


def oauth_logout(key: str) -> str:
    """Revoke the in-memory token for *key* (``kind:account``), forget it."""
    session = OAUTH_SESSIONS.pop(key, None)
    if session is None:
        return f"{key}: not logged in"
    msg = f"{key}: logged out"
    if not session.expired():
        try:
            session.revoke()
        except Exception as e:
            log.info("oauth revoke failed key=%s err=%s", key, e)
            msg = f"{key}: forgotten, revoke failed: {e}"
    log.info("oauth logout key=%s", key)
    return msg


def oauth_logout_all() -> None:
    """Revoke every live OAuth login; called when xc exits."""
    for key in list(OAUTH_SESSIONS):
        oauth_logout(key)


class _MainScreen:
    """Leave curses for the plain terminal, restore it afterwards."""

    def __enter__(self) -> None:
        curses.endwin()

    def __exit__(self, *exc) -> None:
        curses.reset_prog_mode()
        curses.raw()
        curses.doupdate()


def _open_browser(url: str) -> None:
    import webbrowser

    try:
        webbrowser.open(url)
    except Exception:
        pass


GDRIVE_SCOPE = "https://www.googleapis.com/auth/drive"


def resolve_secret(value: str) -> str:
    """Resolve an ``op://`` 1Password reference via ``op read``.

    Any other value is returned as is.
    """
    if not value.startswith("op://"):
        return value
    try:
        res = subprocess.run(
            ["op", "read", "--no-newline", value],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except FileNotFoundError:
        raise OSError("op (1Password CLI) not found, needed for op://")
    except subprocess.TimeoutExpired:
        raise OSError(f"op read timed out: {value}")
    if res.returncode != 0:
        err = res.stderr.strip().splitlines()
        raise OSError(f"op read failed: {err[-1] if err else value}")
    return res.stdout


def _gdrive_revoke(token: str) -> None:
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/revoke",
        data=urllib.parse.urlencode({"token": token}).encode(),
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=5).close()
    except urllib.error.HTTPError as e:
        if e.code != 400:  # 400 = already invalid/expired
            raise


def _gdrive_login(
    client_id: str, client_secret: str, account: str
) -> OAuthSession:
    """Google OAuth2 loopback-redirect flow with PKCE, on the main screen.

    Requests an online access token only (about 1 hour, no refresh
    token). Raises OSError on cancel, timeout or error.
    """
    import base64
    import hashlib
    import secrets
    from http.server import BaseHTTPRequestHandler, HTTPServer

    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    state = secrets.token_urlsafe(16)
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] != state:
                self.send_response(404)
                self.end_headers()
                return
            result["code"] = q.get("code", [""])[0]
            result["error"] = q.get("error", [""])[0]
            text = (
                "xc: Google Drive login complete. You can close this tab."
                if result["code"]
                else f"xc: Google Drive login failed: {result['error']}"
            )
            body = f"<html><body><p>{text}</p></body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + (
        urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": GDRIVE_SCOPE,
                "access_type": "online",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
            }
        )
    )
    with _MainScreen():
        try:
            print(f"\nGoogle Drive login for account '{account}'.\n")
            print("Open this URL in a browser and allow access:\n")
            print(f"  {url}\n")
            print("Waiting for the browser (Ctrl-C to cancel)...")
            _open_browser(url)
            deadline = time.monotonic() + 300
            try:
                while not result and time.monotonic() < deadline:
                    server.handle_request()
            except KeyboardInterrupt:
                raise OSError("Google Drive login cancelled")
        finally:
            server.server_close()
    if not result.get("code"):
        raise OSError(
            "Google Drive login failed: " + (result.get("error") or "timeout")
        )
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "code": result["code"],
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            }
        ).encode(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            tok = json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise OSError(f"Google token exchange failed: {detail}") from None
    access_token = tok["access_token"]
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
        seconds=int(tok.get("expires_in", 3600))
    )
    session = OAuthSession(
        kind="gdrive",
        account=account,
        client_id=client_id,
        access_token=access_token,
        expires_at=expires_at,
        revoke=lambda: _gdrive_revoke(access_token),
    )
    OAUTH_SESSIONS[session.key] = session
    log.info("gdrive login account=%s expires=%s", account, expires_at)
    return session


GDRIVE_FOLDER = "application/vnd.google-apps.folder"
GDRIVE_SHORTCUT = "application/vnd.google-apps.shortcut"
# Google-native files cannot be downloaded as is; they are exported and
# shown with the extension of the chosen format (config ``export=``).
GDRIVE_EXPORT_MIME: dict[str, str] = {
    "docx": "application/vnd.openxmlformats-officedocument"
    ".wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument"
    ".presentationml.presentation",
    "odt": "application/vnd.oasis.opendocument.text",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "pdf": "application/pdf",
    "rtf": "application/rtf",
    "txt": "text/plain",
    "md": "text/markdown",
    "html": "text/html",
    "epub": "application/epub+zip",
    "csv": "text/csv",
    "tsv": "text/tab-separated-values",
    "png": "image/png",
    "jpg": "image/jpeg",
    "svg": "image/svg+xml",
}
# Configurable kinds: config key -> (Google MIME type, allowed formats).
GDRIVE_EXPORT_KINDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "docs": (
        "application/vnd.google-apps.document",
        ("docx", "odt", "pdf", "rtf", "txt", "md", "html", "epub"),
    ),
    "sheets": (
        "application/vnd.google-apps.spreadsheet",
        ("xlsx", "ods", "pdf", "csv", "tsv"),
    ),
    "slides": (
        "application/vnd.google-apps.presentation",
        ("pptx", "odp", "pdf", "txt", "png", "jpg", "svg"),
    ),
    "drawings": (
        "application/vnd.google-apps.drawing",
        ("png", "jpg", "svg", "pdf"),
    ),
}
GDRIVE_EXPORT_PRESETS: dict[str, dict[str, str]] = {
    "office": {
        "docs": "docx",
        "sheets": "xlsx",
        "slides": "pptx",
        "drawings": "png",
    },
    "pdf": {"docs": "pdf", "sheets": "pdf", "slides": "pdf", "drawings": "pdf"},
    "open": {
        "docs": "odt",
        "sheets": "ods",
        "slides": "odp",
        "drawings": "svg",
    },
    "text": {"docs": "md", "sheets": "csv", "slides": "txt", "drawings": "svg"},
}
# Types with a single sensible export, not configurable.
GDRIVE_EXPORT_FIXED: dict[str, tuple[str, str]] = {
    "application/vnd.google-apps.script": (
        ".json",
        "application/vnd.google-apps.script+json",
    ),
    "application/vnd.google-apps.jam": (".pdf", "application/pdf"),
}


def gdrive_exports(cfg: dict[str, str]) -> dict[str, tuple[str, str]]:
    """Google MIME type -> (extension, export MIME) from ``export=`` keys.

    ``export=<preset>`` picks office (default), pdf, open or text;
    ``export.<kind>=<ext>`` overrides docs, sheets, slides or drawings.
    Raises OSError for unknown presets, kinds or unsupported formats.
    """
    preset = (cfg.get("export") or "office").strip().lower()
    if preset not in GDRIVE_EXPORT_PRESETS:
        raise OSError(
            f"export={preset}: use one of " + ", ".join(GDRIVE_EXPORT_PRESETS)
        )
    chosen = dict(GDRIVE_EXPORT_PRESETS[preset])
    for key, val in cfg.items():
        if not key.startswith("export."):
            continue
        kind = key[len("export.") :].strip().lower()
        if kind not in GDRIVE_EXPORT_KINDS:
            raise OSError(
                f"{key}: use one of "
                + ", ".join(f"export.{k}" for k in GDRIVE_EXPORT_KINDS)
            )
        ext = val.strip().lower().lstrip(".")
        allowed = GDRIVE_EXPORT_KINDS[kind][1]
        if ext not in allowed:
            raise OSError(f"{key}={val}: use one of " + ", ".join(allowed))
        chosen[kind] = ext
    out = dict(GDRIVE_EXPORT_FIXED)
    for kind, ext in chosen.items():
        out[GDRIVE_EXPORT_KINDS[kind][0]] = ("." + ext, GDRIVE_EXPORT_MIME[ext])
    return out


GDRIVE_MY_DRIVE = "My Drive"
GDRIVE_SHARED_WITH_ME = "Shared with me"
GDRIVE_SHARED_DRIVES = "Shared drives"


@dataclass
class GItem:
    """A resolved Google Drive entry (or one of the virtual folders)."""

    id: str
    is_dir: bool
    size: int = 0
    mod_time: float = 0.0
    virtual: str = ""  # "", "root", "shared" or "drives"
    export: str = ""  # export MIME type for Google-native files
    native: bool = False  # Google-native (Docs, Sheets, Forms, ...)


def _gdrive_unique_name(name: str, is_dir: bool, taken: set[str]) -> str:
    """``report.pdf`` -> ``report (2).pdf`` (first free number)."""
    base, ext = (name, "") if is_dir else os.path.splitext(name)
    n = 2
    while True:
        cand = f"{base} ({n}){ext}"
        if cand not in taken:
            return cand
        n += 1


class GDriveFS(VFS):
    label = "GDrive"
    LIST_FIELDS = (
        "nextPageToken, files(id, name, mimeType, size, modifiedTime,"
        " createdTime, shortcutDetails)"
    )

    def __init__(self) -> None:
        self.service = None
        # Folder ID shown as the top level; "" = virtual root with
        # My Drive / Shared with me / Shared drives.
        self.root_folder_id = ""
        # Directory path -> {display name -> item}, filled by listings.
        self._listing: dict[str, dict[str, GItem]] = {}
        self.session: OAuthSession | None = None
        # Google MIME type -> (extension, export MIME) for native files.
        self.exports = gdrive_exports({})

    def probe(self, header: bytes, filename: str) -> bool:
        if not filename.lower().endswith(".gdrive"):
            return False
        return header.startswith(b"type=gdrive")

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        cfg, account = _read_kv_config(filename)
        exports = gdrive_exports(cfg)
        folder_id = cfg.get("folder", "")
        key = cfg.get("key", "")
        from googleapiclient.discovery import build

        session = None
        if key:
            key = _expand_home(key)
            if not os.path.isabs(key):
                base = cwd if cwd else os.path.dirname(filename)
                key = os.path.join(base, key)
            from google.oauth2 import service_account

            creds = service_account.Credentials.from_service_account_file(
                key, scopes=[GDRIVE_SCOPE]
            )
        elif cfg.get("client_id"):
            client_id = cfg["client_id"]
            if not cfg.get("client_secret"):
                raise OSError(f"no client_secret specified in {filename}")
            from google.oauth2.credentials import Credentials

            session = oauth_session("gdrive", account, client_id)
            if session is None:
                client_secret = resolve_secret(cfg["client_secret"])
                session = _gdrive_login(client_id, client_secret, account)
            creds = Credentials(token=session.access_token)
        else:
            import google.auth

            creds, _ = google.auth.default(scopes=[GDRIVE_SCOPE])
        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        fs = GDriveFS()
        fs.service = service
        fs.session = session
        fs.root_folder_id = folder_id
        fs.exports = exports
        return fs

    def _client(self) -> None:
        if not self.service:
            raise OSError("GDrive not connected")
        if self.session is not None and not self.session.live():
            raise OSError("Google Drive login expired; re-open the remote")

    # -- listing --

    def _query(self, q: str) -> list[dict]:
        items: list[dict] = []
        page_token = None
        while True:
            resp = (
                self.service.files()
                .list(
                    q=q,
                    fields=self.LIST_FIELDS,
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            items.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                return items

    def _shared_drives(self) -> list[dict]:
        drives: list[dict] = []
        page_token = None
        while True:
            resp = (
                self.service.drives()
                .list(
                    pageSize=100,
                    pageToken=page_token,
                    fields="nextPageToken, drives(id, name)",
                )
                .execute()
            )
            drives.extend(resp.get("drives", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                return drives

    def _to_item(self, raw: dict) -> GItem:
        mime = raw.get("mimeType", "")
        item_id = raw["id"]
        if mime == GDRIVE_SHORTCUT:
            # Follow the shortcut to its target so folders can be entered.
            details = raw.get("shortcutDetails") or {}
            item_id = details.get("targetId", item_id)
            mime = details.get("targetMimeType", "")
        ts = 0.0
        mt = raw.get("modifiedTime")
        if mt:
            ts = datetime.fromisoformat(mt.replace("Z", "+00:00")).timestamp()
        native = mime.startswith("application/vnd.google-apps.") and (
            mime != GDRIVE_FOLDER
        )
        return GItem(
            id=item_id,
            is_dir=mime == GDRIVE_FOLDER,
            size=int(raw.get("size", 0) or 0),
            mod_time=ts,
            export=self.exports.get(mime, ("", ""))[1],
            native=native,
        )

    def _display_name(self, raw: dict) -> str:
        name = raw["name"].replace("/", "_")
        mime = raw.get("mimeType", "")
        if mime == GDRIVE_SHORTCUT:
            mime = (raw.get("shortcutDetails") or {}).get("targetMimeType", "")
        ext = self.exports.get(mime, ("", ""))[0]
        if ext and not name.lower().endswith(ext):
            name += ext
        return name

    def _fetch_children(self, item: GItem) -> dict[str, GItem]:
        if item.virtual == "root":
            return {
                GDRIVE_MY_DRIVE: GItem(id="root", is_dir=True),
                GDRIVE_SHARED_WITH_ME: GItem(
                    id="", is_dir=True, virtual="shared"
                ),
                GDRIVE_SHARED_DRIVES: GItem(
                    id="", is_dir=True, virtual="drives"
                ),
            }
        if item.virtual == "drives":
            raw = [
                {"id": d["id"], "name": d["name"], "mimeType": GDRIVE_FOLDER}
                for d in self._shared_drives()
            ]
        elif item.virtual == "shared":
            raw = self._query("sharedWithMe = true and trashed = false")
        else:
            raw = self._query(f"'{item.id}' in parents and trashed = false")
        # Stable order so duplicate names get the same suffix every time.
        raw.sort(key=lambda r: (r["name"], r.get("createdTime", ""), r["id"]))
        out: dict[str, GItem] = {}
        names = [self._display_name(r) for r in raw]
        taken = set(names)
        for r, name in zip(raw, names):
            it = self._to_item(r)
            if name in out:
                name = _gdrive_unique_name(name, it.is_dir, taken)
                taken.add(name)
            out[name] = it
        return out

    def _children(
        self, path: str, item: GItem, refresh: bool = False
    ) -> dict[str, GItem]:
        if refresh or path not in self._listing:
            self._listing[path] = self._fetch_children(item)
        return self._listing[path]

    def _root(self) -> GItem:
        if not self.root_folder_id:
            return GItem(id="", is_dir=True, virtual="root")
        return GItem(id=self.root_folder_id, is_dir=True)

    def _item(self, path: str) -> GItem:
        path = path.strip("/")
        if not path:
            return self._root()
        parent_path, _, name = path.rpartition("/")
        parent = self._item(parent_path)
        if not parent.is_dir:
            raise OSError(f"not a folder: {parent_path}")
        children = self._children(parent_path, parent)
        if name not in children:
            children = self._children(parent_path, parent, refresh=True)
        if name not in children:
            raise OSError(f"not found: {path}")
        return children[name]

    @staticmethod
    def _check_writable(item: GItem, path: str) -> None:
        if item.virtual in ("root", "shared", "drives"):
            where = path.strip("/") or "the top level"
            raise OSError(f"GDrive: cannot create items in {where}")

    # -- VFS API --

    def read_dir(self, path: str) -> list[VFile]:
        self._client()
        path = path.strip("/")
        item = self._item(path)
        children = self._children(path, item, refresh=True)
        return sort_files(
            [
                (
                    VFile(
                        name=name, file_type=FILE_TYPE_DIR, mod_time=it.mod_time
                    )
                    if it.is_dir
                    else VFile(name=name, size=it.size, mod_time=it.mod_time)
                )
                for name, it in children.items()
            ]
        )

    def read_file(self, path: str) -> io.IOBase:
        self._client()
        item = self._item(path)
        if item.is_dir:
            raise OSError(f"is a folder: {path}")
        from googleapiclient.http import MediaIoBaseDownload

        if item.native and not item.export:
            raise OSError(f"Google file type cannot be exported: {path}")
        if item.export:
            # Export is limited to 10 MB by Google.
            request = self.service.files().export_media(
                fileId=item.id, mimeType=item.export
            )
        else:
            request = self.service.files().get_media(
                fileId=item.id, supportsAllDrives=True
            )
        buf = ProgressWriter()
        downloader = MediaIoBaseDownload(
            buf, request, chunksize=4 * 1024 * 1024
        )
        done = False
        while not done:
            _, done = downloader.next_chunk()
        buf.seek(0)
        return buf

    def write_file(self, path: str, data: io.IOBase) -> None:
        self._client()
        parent_path, _, name = path.strip("/").rpartition("/")
        parent = self._item(parent_path)
        self._check_writable(parent, parent_path)
        existing = self._children(parent_path, parent, refresh=True).get(name)
        if existing is not None and existing.is_dir:
            raise OSError(f"is a folder: {path}")
        if existing is not None and existing.native:
            raise OSError(f"cannot overwrite a Google Docs file: {path}")
        from googleapiclient.http import MediaIoBaseUpload

        media = MediaIoBaseUpload(
            upload_source(data),
            mimetype="application/octet-stream",
            chunksize=8 * 1024 * 1024,
            resumable=True,
        )
        if existing is not None:
            self.service.files().update(
                fileId=existing.id,
                media_body=media,
                supportsAllDrives=True,
            ).execute()
        else:
            self.service.files().create(
                body={"name": name, "parents": [parent.id]},
                media_body=media,
                supportsAllDrives=True,
            ).execute()
        self._listing.pop(parent_path, None)

    def mkdir_all(self, path: str) -> None:
        self._client()
        current = ""
        for part in path.strip("/").split("/"):
            parent_path, current = current, (
                f"{current}/{part}" if current else part
            )
            parent = self._item(parent_path)
            existing = self._children(parent_path, parent).get(part)
            if existing is not None:
                if not existing.is_dir:
                    raise OSError(f"not a folder: {current}")
                continue
            self._check_writable(parent, parent_path)
            self.service.files().create(
                body={
                    "name": part,
                    "mimeType": GDRIVE_FOLDER,
                    "parents": [parent.id],
                },
                fields="id",
                supportsAllDrives=True,
            ).execute()
            self._listing.pop(parent_path, None)

    def leave(self) -> None:
        self.service = None
        self.session = None
        self._listing.clear()


# Upload session chunk (a multiple of 4 MB); each one is a blocking request.
DROPBOX_UPLOAD_CHUNK = 8 * 1024 * 1024


def _dropbox_revoke(token: str) -> None:
    import dropbox
    from dropbox import exceptions

    try:
        dropbox.Dropbox(
            oauth2_access_token=token, timeout=5
        ).auth_token_revoke()
    except exceptions.AuthError:
        pass  # Already revoked or expired: nothing left to revoke.


def _dropbox_login(app_key: str, account: str) -> OAuthSession:
    """Run the PKCE copy-paste OAuth2 flow on the main screen.

    Requests a short-lived access token only (no refresh token), so the
    login expires after about 4 hours. Raises OSError if the user aborts.
    """
    import dropbox

    flow = dropbox.DropboxOAuth2FlowNoRedirect(
        app_key, use_pkce=True, token_access_type="online"
    )
    url = flow.start()
    with _MainScreen():
        print(f"\nDropbox login for account '{account}'.\n")
        print("Open this URL in a browser, allow access, and copy the code:\n")
        print(f"  {url}\n")
        _open_browser(url)
        try:
            code = input("Enter the code (empty to cancel): ").strip()
        except (EOFError, KeyboardInterrupt):
            code = ""
        if not code:
            raise OSError("Dropbox login cancelled")
        result = flow.finish(code)
    token = result.access_token
    session = OAuthSession(
        kind="dropbox",
        account=account,
        client_id=app_key,
        access_token=token,
        expires_at=result.expires_at,
        revoke=lambda: _dropbox_revoke(token),
    )
    OAUTH_SESSIONS[session.key] = session
    log.info("dropbox login account=%s expires=%s", account, result.expires_at)
    return session


class DropboxFS(VFS):
    label = "Dropbox"

    def __init__(self) -> None:
        self.dbx = None
        self.root = ""
        self.session: OAuthSession | None = None

    def probe(self, header: bytes, filename: str) -> bool:
        if not filename.lower().endswith(".dropbox"):
            return False
        return header.startswith(b"type=dropbox")

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        import dropbox
        from dropbox import common, exceptions

        cfg, account = _read_kv_config(filename)
        app_key = cfg.get("app_key", "")
        if not app_key:
            raise OSError(f"no app_key specified in {filename}")
        team = cfg.get("team", "").lower() in ("1", "true", "yes")

        session = oauth_session("dropbox", account, app_key)

        for attempt in range(2):
            if session is None:
                session = _dropbox_login(app_key, account)
            dbx = dropbox.Dropbox(oauth2_access_token=session.access_token)
            try:
                acc = dbx.users_get_current_account()
                break
            except exceptions.AuthError:
                OAUTH_SESSIONS.pop(session.key, None)
                if attempt:
                    raise
                log.info("dropbox token rejected account=%s", account)
                session = None

        log.info("dropbox account=%s account_id=%s", account, acc.account_id)
        try:
            oauth_pin_account(session.key, acc.account_id)
        except OSError:
            oauth_logout(session.key)
            raise

        if team:
            ns = acc.root_info.root_namespace_id
            dbx = dbx.with_path_root(common.PathRoot.root(ns))

        fs = DropboxFS()
        fs.dbx = dbx
        fs.session = session
        fs.root = cfg.get("root", "").strip("/")
        return fs

    def _client(self):
        s = self.session
        if not self.dbx or s is None:
            raise OSError("Dropbox not connected")
        if not s.live():
            raise OSError("Dropbox login expired; re-open the remote")
        return self.dbx

    def _path(self, path: str) -> str:
        p = "/".join(x for x in (self.root, path.strip("/")) if x)
        return "/" + p if p else ""

    @staticmethod
    def _ts(dt: datetime | None) -> float:
        if dt is None:
            return 0.0
        return dt.replace(tzinfo=timezone.utc).timestamp()

    def read_dir(self, path: str) -> list[VFile]:
        self._client()
        from dropbox import files as dbf

        out: list[VFile] = []
        res = self.dbx.files_list_folder(self._path(path), limit=2000)
        while True:
            for e in res.entries:
                if isinstance(e, dbf.FolderMetadata):
                    out.append(VFile(name=e.name, file_type=FILE_TYPE_DIR))
                elif isinstance(e, dbf.FileMetadata):
                    out.append(
                        VFile(
                            name=e.name,
                            size=e.size,
                            mod_time=self._ts(e.client_modified),
                        )
                    )
            if not res.has_more:
                break
            res = self.dbx.files_list_folder_continue(res.cursor)
        return sort_files(out)

    def read_file(self, path: str) -> io.IOBase:
        self._client()
        _, resp = self.dbx.files_download(self._path(path))
        buf = ProgressWriter()
        try:
            for chunk in resp.iter_content(TRANSFER_CHUNK):
                buf.write(chunk)
        finally:
            resp.close()
        buf.seek(0)
        return buf

    def write_file(self, path: str, data: io.IOBase) -> None:
        self._client()
        from dropbox import files as dbf

        target = self._path(path)
        mode = dbf.WriteMode.overwrite
        chunk = data.read(DROPBOX_UPLOAD_CHUNK)
        if len(chunk) < DROPBOX_UPLOAD_CHUNK:
            self.dbx.files_upload(chunk, target, mode=mode, mute=True)
            return
        start = self.dbx.files_upload_session_start(chunk)
        cursor = dbf.UploadSessionCursor(
            session_id=start.session_id, offset=len(chunk)
        )
        while True:
            chunk = data.read(DROPBOX_UPLOAD_CHUNK)
            if len(chunk) < DROPBOX_UPLOAD_CHUNK:
                commit = dbf.CommitInfo(path=target, mode=mode, mute=True)
                self.dbx.files_upload_session_finish(chunk, cursor, commit)
                return
            self.dbx.files_upload_session_append_v2(chunk, cursor)
            cursor.offset += len(chunk)

    def mkdir_all(self, path: str) -> None:
        self._client()
        from dropbox import exceptions

        try:
            self.dbx.files_create_folder_v2(self._path(path))
        except exceptions.ApiError as e:
            err = e.error
            if not (
                err.is_path()
                and err.get_path().is_conflict()
                and err.get_path().get_conflict().is_folder()
            ):
                raise

    def leave(self) -> None:
        self.dbx = None
        self.session = None


def _parse_ls_line(line: str) -> VFile | None:
    """Parse one line of ``ls -la`` output into a VFile."""
    # Expected format:
    #   perms links user group size month day time_or_year name
    # e.g. -rw-r--r--  1 user group  1234 Mar 12 10:00 file.txt
    #      lrwxrwxrwx  1 user group    12 Mar 12 10:00 link -> target
    parts = line.split(None, 8)
    if len(parts) < 9:
        return None

    perms = parts[0]
    try:
        size = int(parts[4])
    except ValueError:
        size = 0
    name_field = parts[8]

    file_type = FILE_TYPE_FILE
    link_target = ""
    executable = False

    if perms.startswith("d"):
        file_type = FILE_TYPE_DIR
    elif perms.startswith("l"):
        file_type = FILE_TYPE_SYMLINK
        if " -> " in name_field:
            name_field, link_target = name_field.split(" -> ", 1)

    mode = 0
    for index, char in enumerate(perms[1:10]):
        if char in "rwxst":
            mode |= 1 << (8 - index)
    if len(perms) >= 10:
        if perms[3] in "sS":
            mode |= stat.S_ISUID
        if perms[6] in "sS":
            mode |= stat.S_ISGID
        if perms[9] in "tT":
            mode |= stat.S_ISVTX
    executable = file_type == FILE_TYPE_FILE and bool(mode & 0o111)

    months = {
        "Jan": 1,
        "Feb": 2,
        "Mar": 3,
        "Apr": 4,
        "May": 5,
        "Jun": 6,
        "Jul": 7,
        "Aug": 8,
        "Sep": 9,
        "Oct": 10,
        "Nov": 11,
        "Dec": 12,
    }
    try:
        month = months.get(parts[5], 1)
        day = int(parts[6])
        if ":" in parts[7]:
            hour, minute = parts[7].split(":")
            year = datetime.now().year
            dt = datetime(year, month, day, int(hour), int(minute))
        else:
            year = int(parts[7])
            dt = datetime(year, month, day)
        mod_time = dt.timestamp()
    except (ValueError, KeyError):
        mod_time = 0.0

    return VFile(
        name=name_field,
        size=size,
        file_type=file_type,
        mod_time=mod_time,
        executable=executable,
        link_target=link_target,
        mode=mode,
    )


def ssh_helper(argv):
    """Runs on the server of an SSH remote, not in xc: SSHFS sends this
    function's source with ``python3 -c`` (see ``ssh_helper_command``) for
    the file operations ``ls``/``cat`` cannot do exactly and portably.

    It must stay self-contained: standard library imports inside, no
    references to the rest of xc.py, no type annotations and no syntax
    newer than Python 3.6 (servers can be old; a test checks this).

    stat PATH            print lstat metadata as JSON
    setmeta PATH JSON    apply mode and times, not following symlinks
    symlink PATH TARGET  replace PATH with a symlink to TARGET
    write PATH SIZE      store exactly SIZE bytes from stdin at PATH
    """
    import json
    import os
    import shutil
    import signal
    import stat
    import sys
    import tempfile

    def do_stat(p):
        # ls rounds times and loses special bits; lstat keeps links
        # (also dangling ones) as links.
        st = os.lstat(p)
        mode = st.st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            raise OSError("unsupported special file")
        print(
            json.dumps(
                {
                    "mode": stat.S_IMODE(mode),
                    "atime_ns": st.st_atime_ns,
                    "mtime_ns": st.st_mtime_ns,
                    "link_target": (
                        os.readlink(p) if stat.S_ISLNK(mode) else None
                    ),
                }
            )
        )

    def do_setmeta(p, payload):
        m = json.loads(payload)
        link = os.path.islink(p)
        if m["mode"] is not None and (
            not link or os.chmod in os.supports_follow_symlinks
        ):
            os.chmod(p, m["mode"], follow_symlinks=False)
        if m["mtime_ns"] is not None:
            atime = (
                m["atime_ns"] if m["atime_ns"] is not None else m["mtime_ns"]
            )
            os.utime(p, ns=(atime, m["mtime_ns"]), follow_symlinks=False)

    def do_symlink(p, target):
        if os.path.lexists(p):
            os.unlink(p)
        os.symlink(target, p)

    def do_write(p, size):
        # A temp file next to the target receives the upload; only a
        # complete one replaces the target (a regular file is rewritten in
        # place, keeping its inode). A cancelled or broken transfer (EOF
        # early, SIGHUP) leaves the target untouched.
        signal.signal(signal.SIGHUP, lambda *a: sys.exit(1))
        size = int(size)
        fd, tmp = tempfile.mkstemp(
            prefix=".xc-copy-", dir=os.path.dirname(os.path.abspath(p))
        )
        try:
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(sys.stdin.buffer, out)
            got = os.path.getsize(tmp)
            if got != size:
                sys.exit("incomplete upload: %d of %d bytes" % (got, size))
            if os.path.exists(p) and not os.path.islink(p):
                with open(tmp, "rb") as src, open(p, "wb") as out:
                    shutil.copyfileobj(src, out)
            else:
                os.replace(tmp, p)
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)

    commands = {
        "stat": do_stat,
        "setmeta": do_setmeta,
        "symlink": do_symlink,
        "write": do_write,
    }
    if not argv or argv[0] not in commands:
        sys.exit("ssh_helper: unknown command %r" % (argv[:1],))
    try:
        commands[argv[0]](*argv[1:])
    except (OSError, ValueError) as e:
        sys.exit("%s: %s" % (argv[0], e))


_ssh_helper_source = ""


def ssh_helper_command(*args: str) -> str:
    """Shell command running ``ssh_helper(args)`` with the server's
    python3."""
    global _ssh_helper_source
    if not _ssh_helper_source:
        _ssh_helper_source = (
            inspect.getsource(ssh_helper)
            + "\nimport sys\nssh_helper(sys.argv[1:])\n"
        )
    quoted = " ".join(shlex.quote(a) for a in args)
    return f"python3 -c {shlex.quote(_ssh_helper_source)} {quoted}"


class SSHFS(VFS):
    """SSH virtual filesystem using the ``ssh`` executable."""

    label = "SSH"

    def get_metadata(self, path: str) -> FileMetadata:
        result = self._run(
            ssh_helper_command("stat", path), what=f"helper stat {path!r}"
        )
        return FileMetadata(**json.loads(result))

    def set_metadata(self, path: str, metadata: FileMetadata) -> None:
        payload = json.dumps(vars(metadata))
        self._run(
            ssh_helper_command("setmeta", path, payload),
            what=f"helper setmeta {path!r} {payload}",
        )

    def write_symlink(self, path: str, target: str) -> None:
        self._run(
            ssh_helper_command("symlink", path, target),
            what=f"helper symlink {path!r} -> {target!r}",
        )

    def __init__(self) -> None:
        self.host = ""
        self.user = ""
        self.port = ""
        self.identity = ""
        self._control_path = ""

    def _ssh_args(self) -> list[str]:
        args = ["ssh"]
        if self.port:
            args += ["-p", self.port]
        if self.identity:
            args += ["-i", self.identity]
        args += [
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={self._control_path}",
            "-o",
            "ControlPersist=60",
        ]
        target = f"{self.user}@{self.host}" if self.user else self.host
        args.append(target)
        return args

    def _run(self, cmd: str, *, timeout: int = 30, what: str = "") -> str:
        """Run *cmd* on the server; *what* names it in the log (instead of
        the command, e.g. the helper source)."""
        args = self._ssh_args() + [cmd]
        began = time.monotonic()
        r = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout
        )
        log.debug(
            "ssh %s: %s -> exit %d in %.2fs",
            self.host,
            what or shorten_middle(cmd, 160),
            r.returncode,
            time.monotonic() - began,
        )
        if r.returncode != 0:
            log.warning("ssh %s stderr: %s", self.host, r.stderr.strip())
            raise OSError(r.stderr.strip() or f"ssh command failed: {cmd}")
        return r.stdout

    def _popen(self, cmd: str, what: str = "", **kwargs) -> subprocess.Popen:
        log.debug(
            "ssh %s: start %s", self.host, what or shorten_middle(cmd, 160)
        )
        return subprocess.Popen(self._ssh_args() + [cmd], **kwargs)

    def probe(self, header: bytes, filename: str) -> bool:
        if not filename.lower().endswith(".ssh"):
            return False
        text = header.decode(errors="ignore")
        return "kind=ssh" in text or "host=" in text

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        host = user = port = identity = ""
        with open(filename) as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, _, val = line.partition("=")
                else:
                    key, _, val = line.partition(" ")
                key = key.strip().lower()
                val = val.strip()
                if key == "host":
                    host = val
                elif key == "user":
                    user = val
                elif key == "port":
                    port = val
                elif key == "identity":
                    identity = val
        if not host:
            raise OSError(f"no host specified in {filename}")

        fs = SSHFS()
        fs.host = host
        fs.user = user
        fs.port = port
        if identity:
            fs.identity = _expand_home(identity)
        fs._control_path = os.path.join(
            tempfile.gettempdir(),
            f"xc-ssh-{user or 'default'}-{host}-{port or '22'}",
        )

        log.info(
            "ssh connect host=%s user=%s port=%s identity=%s",
            host,
            user or "-",
            port or "-",
            fs.identity or "-",
        )
        # verify connectivity
        try:
            fs._run("echo ok")
        except Exception as e:
            raise OSError(f"SSH connection to {host} failed: {e}") from e
        return fs

    def read_dir(self, path: str) -> list[VFile]:
        remote = path if path else "."
        q = remote.replace("'", "'\\''")
        output = self._run(f"LANG=C ls -la '{q}'")
        files: list[VFile] = []
        for line in output.splitlines():
            if line.startswith("total ") or not line.strip():
                continue
            vf = _parse_ls_line(line)
            if vf and vf.name not in (".", ".."):
                files.append(vf)
        return sort_files(files)

    def read_file(self, path: str) -> io.IOBase:
        """Stream ``cat`` output in chunks (no time limit; the transfer hook
        shows progress and kills ssh when the user cancels)."""
        proc = self._popen(
            f"cat {shlex.quote(path)}",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        buf = ProgressWriter()
        try:
            assert proc.stdout is not None and proc.stderr is not None
            while True:
                chunk = proc.stdout.read1(TRANSFER_CHUNK)
                if not chunk:
                    break
                buf.write(chunk)
            err = proc.stderr.read()
            rc = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        if rc != 0:
            raise OSError(
                err.decode(errors="replace").strip() or "ssh cat failed"
            )
        buf.seek(0)
        return buf

    def write_file(self, path: str, data: io.IOBase) -> None:
        """Stream the upload into ``ssh_helper write``, which replaces the
        target only when all bytes arrived."""
        src = upload_source(data)
        size = stream_size(src)
        proc = self._popen(
            ssh_helper_command("write", path, str(size)),
            what=f"helper write {path!r} {size} bytes",
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdin is not None and proc.stderr is not None
            try:
                while True:
                    chunk = src.read(TRANSFER_CHUNK)
                    if not chunk:
                        break
                    proc.stdin.write(chunk)
                proc.stdin.close()
            except BrokenPipeError:
                pass  # the remote side failed; its stderr says why
            err = proc.stderr.read()
            rc = proc.wait()
        except BaseException:
            # Cancelled: EOF makes the remote side see a short upload and
            # remove its temp file; kill ssh only if it does not finish.
            with contextlib.suppress(OSError):
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise
        if rc != 0:
            raise OSError(
                err.decode(errors="replace").strip() or "ssh upload failed"
            )

    def mkdir_all(self, path: str) -> None:
        q = path.replace("'", "'\\''")
        self._run(f"mkdir -p '{q}'")

    def leave(self) -> None:
        if self._control_path:
            try:
                target = f"{self.user}@{self.host}" if self.user else self.host
                subprocess.run(
                    [
                        "ssh",
                        "-O",
                        "exit",
                        "-o",
                        f"ControlPath={self._control_path}",
                        target,
                    ],
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass
        self.host = ""


def sftp_config(filename: str) -> dict[str, str]:
    """Read a ``.sftp`` remote: ``host`` (a name or an ``~/.ssh/config``
    alias) and optional ``user``, ``port``, ``identity``, ``root``."""
    cfg: dict[str, str] = {}
    with open(filename) as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, val = line.partition("=")
            if not sep:
                key, _, val = line.partition(" ")
            cfg[key.strip().lower()] = val.strip()
    if not cfg.get("host"):
        raise OSError(f"no host specified in {filename}")
    return cfg


def sftp_load_key(path: str):
    """Load an unencrypted private key for paramiko. paramiko reads only
    the OpenSSH and PKCS#1 formats; PKCS#8 (``BEGIN PRIVATE KEY``), which
    ssh accepts too, is converted through ``cryptography``."""
    import paramiko
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

    try:
        return paramiko.PKey.from_path(path)
    except Exception:
        pass
    with open(path, "rb") as f:
        data = f.read()
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except Exception:
        key = serialization.load_ssh_private_key(data, password=None)
    text = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    if isinstance(key, rsa.RSAPrivateKey):
        cls = paramiko.RSAKey
    elif isinstance(key, ec.EllipticCurvePrivateKey):
        cls = paramiko.ECDSAKey
    elif isinstance(key, ed25519.Ed25519PrivateKey):
        cls = paramiko.Ed25519Key
    else:
        raise OSError(f"{path}: unsupported key type")
    return cls.from_private_key(io.StringIO(text))


def sftp_connect_args(cfg: dict[str, str]) -> dict:
    """Merge the remote file with ``~/.ssh/config`` (the file wins) into
    paramiko ``SSHClient.connect`` arguments."""
    import paramiko

    alias = cfg["host"]
    ssh_cfg: dict = {}
    path = os.path.expanduser("~/.ssh/config")
    if os.path.isfile(path):
        ssh_cfg = paramiko.SSHConfig.from_path(path).lookup(alias)
    if ssh_cfg.get("proxyjump"):
        raise OSError(f"{alias}: ProxyJump is not supported for SFTP remotes")
    args: dict = {
        "hostname": ssh_cfg.get("hostname", alias),
        "port": int(cfg.get("port") or ssh_cfg.get("port") or 22),
        "username": cfg.get("user") or ssh_cfg.get("user") or None,
        "allow_agent": True,
        "look_for_keys": True,
        "timeout": 20,
        "banner_timeout": 20,
        "auth_timeout": 20,
    }
    keys = [_expand_home(cfg["identity"])] if cfg.get("identity") else []
    keys += [os.path.expanduser(k) for k in ssh_cfg.get("identityfile", [])]
    keys = [k for k in keys if os.path.isfile(k)]
    if keys:
        # The configured key first; others are tried by look_for_keys and
        # the agent.
        try:
            args["pkey"] = sftp_load_key(keys[0])
        except Exception as e:
            log.info("sftp: cannot load %s: %s", keys[0], e)
            args["key_filename"] = keys
    if ssh_cfg.get("proxycommand"):
        args["sock"] = paramiko.ProxyCommand(ssh_cfg["proxycommand"])
    return args


class SFTPFS(VFS):
    """SFTP virtual filesystem (paramiko). Works with SFTP-only accounts
    (no shell on the server), unlike SSHFS, which runs commands."""

    label = "SFTP"

    def __init__(self) -> None:
        self.cfg: dict[str, str] = {}
        self.root = ""
        self._client = None
        self._sftp = None

    def probe(self, header: bytes, filename: str) -> bool:
        if not filename.lower().endswith(".sftp"):
            return False
        text = header.decode(errors="ignore")
        return "host=" in text or "host " in text

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        fs = SFTPFS()
        fs.cfg = sftp_config(filename)
        fs.root = fs.cfg.get("root", "").rstrip("/")
        fs._connect()
        return fs

    def _connect(self) -> None:
        import paramiko

        args = sftp_connect_args(self.cfg)
        pkey = args.get("pkey")
        log.info(
            "sftp connect %s -> %s:%s user=%s key=%s files=%s proxy=%s",
            self.cfg["host"],
            args["hostname"],
            args["port"],
            args["username"] or "-",
            pkey.get_name() if pkey else "-",
            args.get("key_filename") or "-",
            "yes" if "sock" in args else "no",
        )
        began = time.monotonic()
        client = paramiko.SSHClient()
        client.load_system_host_keys()
        # Like ssh's StrictHostKeyChecking=accept-new: unknown hosts are
        # trusted, a changed key of a known host is refused.
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(**args)
            self._sftp = client.open_sftp()
        except BaseException as e:
            client.close()
            if isinstance(e, Exception):
                raise OSError(
                    f"SFTP connection to {self.cfg['host']} failed: {e}"
                ) from e
            raise
        self._client = client
        log.info(
            "sftp connected to %s in %.2fs",
            self.cfg["host"],
            time.monotonic() - began,
        )

    def sftp(self):
        """The SFTP session, reconnected if the connection dropped."""
        transport = self._client.get_transport() if self._client else None
        if self._sftp is None or not (transport and transport.is_active()):
            if self._sftp is not None:
                log.warning(
                    "sftp %s: connection lost, reconnecting", self.cfg["host"]
                )
            self.leave_connection()
            self._connect()
        return self._sftp

    def _path(self, path: str) -> str:
        path = path.strip("/")
        if self.root:
            return f"{self.root}/{path}" if path else self.root
        return path or "."

    def read_dir(self, path: str) -> list[VFile]:
        sftp = self.sftp()
        remote = self._path(path)
        files: list[VFile] = []
        for a in sftp.listdir_attr(remote):
            if a.filename in (".", ".."):
                continue
            mode = a.st_mode or 0
            link_target = ""
            if stat.S_ISLNK(mode):
                file_type = FILE_TYPE_SYMLINK
                with contextlib.suppress(OSError):
                    link_target = sftp.readlink(f"{remote}/{a.filename}") or ""
            elif stat.S_ISDIR(mode):
                file_type = FILE_TYPE_DIR
            else:
                file_type = FILE_TYPE_FILE
            mtime = a.st_mtime or 0
            if mtime > time.time() + 5 * 366 * 86400:
                mtime = 0  # e.g. "Jan 1 0001" wrapped around: unknown
            files.append(
                VFile(
                    name=a.filename,
                    size=a.st_size or 0,
                    file_type=file_type,
                    mod_time=float(mtime) if mtime > 0 else 0.0,
                    executable=file_type == FILE_TYPE_FILE
                    and bool(mode & 0o111),
                    link_target=link_target,
                    mode=stat.S_IMODE(mode) if mode else None,
                )
            )
        return sort_files(files)

    def read_file(self, path: str) -> io.IOBase:
        # getfo writes through ProgressWriter, whose transfer hook shows
        # progress and raises OpCancelled when the user cancels.
        buf = ProgressWriter()
        self.sftp().getfo(self._path(path), buf)
        buf.seek(0)
        return buf

    def write_file(self, path: str, data: io.IOBase) -> None:
        """Upload to a temp file next to the target, then rename it over the
        target, so a cancelled or broken upload leaves the target as is."""
        sftp = self.sftp()
        target = self._path(path)
        parent, _, name = target.rpartition("/")
        tmp = f"{parent + '/' if parent else ''}.xc-copy-{os.getpid()}-{name}"
        src = upload_source(data)
        try:
            sftp.putfo(src, tmp, file_size=stream_size(src), confirm=True)
            try:
                sftp.posix_rename(tmp, target)
            except OSError:
                # Servers without posix-rename refuse to replace a file.
                with contextlib.suppress(OSError):
                    sftp.remove(target)
                sftp.rename(tmp, target)
        except BaseException:
            with contextlib.suppress(Exception):
                sftp.remove(tmp)
            raise

    def mkdir_all(self, path: str) -> None:
        sftp = self.sftp()
        current = self.root
        for part in path.strip("/").split("/"):
            if not part:
                continue
            current = f"{current}/{part}" if current else part
            try:
                if stat.S_ISDIR(sftp.stat(current).st_mode or 0):
                    continue
                raise OSError(f"not a directory: {current}")
            except FileNotFoundError:
                sftp.mkdir(current)

    def get_metadata(self, path: str) -> FileMetadata:
        sftp = self.sftp()
        remote = self._path(path)
        a = sftp.lstat(remote)
        mode = a.st_mode or 0
        link = sftp.readlink(remote) if stat.S_ISLNK(mode) else None
        return FileMetadata(
            mode=stat.S_IMODE(mode) if mode else None,
            atime_ns=int(a.st_atime) * 1_000_000_000 if a.st_atime else None,
            mtime_ns=int(a.st_mtime) * 1_000_000_000 if a.st_mtime else None,
            link_target=link,
        )

    def set_metadata(self, path: str, metadata: FileMetadata) -> None:
        sftp = self.sftp()
        remote = self._path(path)
        if metadata.link_target is not None:
            return  # SFTP has no lchmod/lutimes
        if metadata.mode is not None:
            sftp.chmod(remote, metadata.mode)
        if metadata.mtime_ns is not None:
            atime = metadata.atime_ns or metadata.mtime_ns
            sftp.utime(
                remote,
                (atime // 1_000_000_000, metadata.mtime_ns // 1_000_000_000),
            )

    def write_symlink(self, path: str, target: str) -> None:
        sftp = self.sftp()
        remote = self._path(path)
        with contextlib.suppress(FileNotFoundError):
            sftp.remove(remote)
        sftp.symlink(target, remote)

    def leave_connection(self) -> None:
        for obj in (self._sftp, self._client):
            with contextlib.suppress(Exception):
                if obj is not None:
                    obj.close()
        self._sftp = None
        self._client = None

    def leave(self) -> None:
        self.leave_connection()


class GrepFS(VFS):
    label = "GREP"

    def local_path(self, path: str) -> str:
        return os.path.join(self.base_dir, path)

    def get_metadata(self, path: str) -> FileMetadata:
        return local_metadata(self.local_path(path))

    def __init__(self) -> None:
        self.results: list[VFile] = []
        self.base_dir: str = ""

    def probe(self, header: bytes, filename: str) -> bool:
        return False

    def enter(self, header: bytes, filename: str, cwd: str = "") -> VFS:
        raise OSError("GrepFS cannot be entered via probe")

    def add_path(self, rel_path: str) -> None:
        full = os.path.join(self.base_dir, rel_path)
        try:
            st = os.stat(full)
            ft = FILE_TYPE_DIR if stat.S_ISDIR(st.st_mode) else FILE_TYPE_FILE
            vf = VFile(
                name=rel_path,
                size=st.st_size,
                file_type=ft,
                mod_time=st.st_mtime,
                executable=ft == FILE_TYPE_FILE and bool(st.st_mode & 0o111),
            )
        except OSError:
            vf = VFile(name=rel_path)
        self.results.append(vf)

    def read_dir(self, path: str) -> list[VFile]:
        return list(self.results)

    def read_file(self, path: str) -> io.IOBase:
        full = os.path.join(self.base_dir, path)
        return open(full, "rb")

    def write_file(self, path: str, data: io.IOBase) -> None:
        raise OSError("GrepFS is read-only")

    def mkdir_all(self, path: str) -> None:
        raise OSError("GrepFS is read-only")

    def leave(self) -> None:
        self.results = []
        self.base_dir = ""


# ---------------------------------------------------------------------------
# Panel
# ---------------------------------------------------------------------------


PREVIEW_LIMIT = 1 << 20  # bytes of a file loaded into a preview
PREVIEW_FOLLOW_LIMIT = 8 << 20  # larger non-local files load only on request
PREVIEW_FOLLOW_DELAY = 300  # ms the cursor rests before a non-local read
PREVIEW_SAMPLE = 8192  # bytes checked to choose text or hex

# Characters that would break the screen: C0/C1 controls (curses rejects NUL)
# and the Unicode line separators and bidi controls.
_PREVIEW_CHARS = {
    c: "."
    for r in (
        range(0, 32),
        range(127, 160),
        range(0x2028, 0x202F),
        range(0x2066, 0x206A),
    )
    for c in r
}
_HEX_CHARS = bytes(c if 32 <= c < 127 else 0x2E for c in range(256))


def looks_binary(data: bytes) -> bool:
    """Guess from the first block: NUL bytes, invalid UTF-8 or many control
    characters mean binary. UTF-8 and UTF-16 (with a BOM) are text."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    sample = data[:PREVIEW_SAMPLE]
    if b"\0" in sample:
        return True
    try:
        # A character cut by the end of the sample is not an error.
        codecs.getincrementaldecoder("utf-8")().decode(
            sample, final=len(data) <= PREVIEW_SAMPLE
        )
    except UnicodeDecodeError:
        return True
    # Tab, LF, FF, CR and ESC (colored logs) are normal in text.
    odd = sum(c < 32 and c not in b"\t\n\f\r\x1b" for c in sample)
    return odd * 20 > len(sample)


def sniff_file(local: str, data: bytes, *options: str) -> str:
    """Output of the Unix file(1) program for a local path or, when local
    is empty, for the start of a file given as data."""
    cmd = ["file", "-b", *options, *(["-L", local] if local else ["-"])]
    try:
        r = subprocess.run(
            cmd,
            input=b"" if local else data,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
        )
    except FileNotFoundError:
        return "the file program is not installed"
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("file failed for %r: %s", local, e)
        return f"file failed: {e}"
    out = r.stdout.decode("utf-8", "replace")
    # Universal binaries: every line repeats the path.
    return (out.replace(local + " ", "") if local else out).strip()


def file_info(v: Preview) -> str:
    """Text of the information page of a preview."""
    f = v.file
    local = ""
    if isinstance(v.fs, LocalFS):
        local = v.path
    elif isinstance(v.fs, GrepFS):
        local = v.fs.local_path(v.path)
    items = [("Name", v.title), ("Path", local or v.path)]
    if not local:
        items.append(("Source", fs_name(v.fs)))
    size, mode, mtime = f.size, f.mode, f.mod_time
    link = f.link_target
    owner = ""
    if local:
        try:
            if os.path.islink(local):
                link = os.readlink(local)
            st = os.stat(local) if os.path.exists(local) else os.lstat(local)
        except OSError as e:
            return "\n".join([f"Path: {local}", "", error_text(e)])
        size, mode, mtime = st.st_size, st.st_mode, st.st_mtime
        user, group = str(st.st_uid), str(st.st_gid)
        with contextlib.suppress(KeyError):
            user = pwd.getpwuid(st.st_uid).pw_name
        with contextlib.suppress(KeyError):
            group = grp.getgrgid(st.st_gid).gr_name
        owner = f"{user}:{group}"
    if link:
        items.append(("Link to", link))
    exact = f"{size:,} bytes"
    if size >= 1024:
        exact += f" ({format_size(size)})"
    items.append(("Size", exact))
    if mtime:
        when = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        items.append(("Modified", when))
    if mode is not None:
        text = f"{stat.S_IMODE(mode):04o}"
        if stat.S_IFMT(mode):
            text = f"{stat.filemode(mode)} ({text})"
        items.append(("Mode", text))
    if owner:
        items.append(("Owner", owner))
    if not local and v.note:  # nothing was read
        kind = "directory" if f.is_dir() else "unknown, the file is not loaded"
        return "\n".join(
            f"{k + ':':<10}{t}" for k, t in items + [("Type", kind)]
        )
    mime = sniff_file(local, v.data, "--mime").partition("\n")[0]
    items.append(("MIME", mime))
    lines = [f"{k + ':':<10}{t}" for k, t in items]
    return "\n".join(lines + ["", "Type:", sniff_file(local, v.data)])


def wrap_cells(line: str, width: int) -> list[str]:
    """Cut a line into pieces of at most width terminal cells."""
    if line.isascii():
        return [line[i : i + width] for i in range(0, max(len(line), 1), width)]
    out: list[str] = []
    start = used = 0
    for i, ch in enumerate(line):
        w = char_width(ch)
        if used + w > width and i > start:
            out.append(line[start:i])
            start, used = i, 0
        used += w
    out.append(line[start:])
    return out


def skip_cells(line: str, count: int) -> str:
    """The line without its first count terminal cells; a wide character
    cut in half becomes a space."""
    if line.isascii():
        return line[count:]
    used = 0
    for i, ch in enumerate(line):
        w = char_width(ch)
        if used >= count and w:
            return " " * (used - count) + line[i:]
        used += w
    return " " * max(used - count, 0)


class Preview:
    """A file shown in a panel instead of its file list, as text or hex."""

    def __init__(
        self, fs: VFS, path: str, title: str, data: bytes, truncated: bool
    ) -> None:
        self.fs = fs
        self.path = path
        self.title = title
        self.data = data
        self.truncated = truncated  # only the start of the file is loaded
        self.hex = looks_binary(data)
        self.note = False  # data is a message, not the file
        self.file = VFile(name=title)
        self.info: Preview | None = None  # information page shown instead
        self.unloaded = False  # the note is about a file not read yet
        self.full = False  # over both panels while its panel is active
        self.wrap = True  # wrap long text lines, or scroll sideways
        self.left = 0  # first column on screen when not wrapped
        self.top = 0  # first row on screen
        self.rows = 1  # rows on screen, set when drawn
        self._text: list[str] | None = None
        # (hex, wrap, width) that the fields below were made for
        self._layout: tuple[bool, bool, int] | None = None
        self._total = 0  # rows in _layout
        self._lines: list[str] = []  # text rows
        self._line_of: Sequence[int] = []  # row -> line of the text
        self._widest = 0  # cells in the longest line, when not wrapped

    def shows(self, p: Panel, f: VFile) -> bool:
        return self.fs is p.fs and self.path == p.preview_path(f)

    def text_lines(self) -> list[str]:
        if self._text is None:
            utf16 = self.data.startswith((b"\xff\xfe", b"\xfe\xff"))
            decoder = codecs.getincrementaldecoder(
                "utf-16" if utf16 else "utf-8-sig"
            )("replace")
            # The limit may cut the last character: drop it then.
            text = decoder.decode(self.data, final=not self.truncated)
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            self._text = [
                line.expandtabs(8).translate(_PREVIEW_CHARS)
                for line in text.removesuffix("\n").split("\n")
            ]
        return self._text

    @staticmethod
    def hex_columns(width: int) -> tuple[int, int]:
        """(bytes per row, offset digits) that fit in width cells. A row is
        "offset xx xx ... chars"; 5 digits cover PREVIEW_LIMIT."""
        n = 32
        while n > 1 and 5 + 1 + 4 * n > width:
            n //= 2
        return n, max(5, min(8, width - 1 - 4 * n))

    def count(self, width: int) -> int:
        """Rows at this width. When the mode, the wrapping or the width
        changed, keeps the first line shown, or the relative position
        between text and hex."""
        layout = (self.hex, self.wrap, width)
        if layout == self._layout:
            return self._total
        old, old_total, old_lines = self._layout, self._total, self._line_of
        if self.hex:
            n = self.hex_columns(width)[0]
            self._total = max((len(self.data) + n - 1) // n, 1)
        else:
            text = self.text_lines()
            if self.wrap:
                self._lines, self._line_of = [], []
                for i, line in enumerate(text):
                    parts = wrap_cells(line, width)
                    self._lines += parts
                    self._line_of += [i] * len(parts)
            else:
                self._lines, self._line_of = text, range(len(text))
                self._widest = max(map(text_width, text))
            self._total = len(self._lines)
        self._layout = layout
        if old and self.top:
            if old[0] or self.hex:
                self.top = round(self.top * self._total / max(old_total, 1))
            else:
                line = old_lines[min(self.top, old_total - 1)]
                self.top = bisect.bisect_left(self._line_of, line)
        return self._total

    def row(self, i: int, width: int) -> str:
        if not self.hex:
            line = self._lines[i]
            return line if self.wrap else skip_cells(line, self.left)
        n, digits = self.hex_columns(width)
        chunk = self.data[i * n : (i + 1) * n]
        if not chunk:
            return ""
        chars = chunk.translate(_HEX_CHARS).decode("ascii")
        return f"{i * n:0{digits}x} {chunk.hex(' '):<{n * 3}}{chars}"

    def scrolls_sideways(self) -> bool:
        return not (self.hex or self.wrap)

    def clamp_left(self, width: int) -> None:
        """Limit the sideways scroll to the end of the longest line."""
        if self.scrolls_sideways():
            self.left = max(min(self.left, self._widest - width), 0)

    def scroll_to(self, top: int) -> None:
        self.top = max(top, 0)  # the end is clamped when drawn

    def toggle_mode(self) -> None:
        self.info = None
        if not self.note:
            self.hex = not self.hex

    def toggle_info(self) -> None:
        """Show or leave the information page; it scrolls on its own, so
        the position in the file is kept."""
        if self.info:
            self.info = None
            return
        page = Preview(
            self.fs, self.path, self.title, file_info(self).encode(), False
        )
        page.hex = False
        page.note = True
        self.info = page


@dataclass
class VFSEntry:
    fs: VFS
    path: str
    cursor: int
    offset: int
    entry_path: str


class Panel:
    def __init__(
        self,
        path: str,
        fs: VFS,
        probes: list[VFS],
        on_error: Callable[[str], None],
        on_exec: Callable[[str], None],
        on_run: Callable[[str, bool], None] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ):
        self.path = path
        self.fs = fs
        self.probes = probes
        self.on_error = on_error
        self.on_info: Callable[[str], None] | None = None
        self.on_exec = on_exec
        self.on_run = on_run
        self.on_progress = on_progress
        self.files: list[VFile] = []
        self.cursor = 0
        self.offset = 0
        self.stack: list[VFSEntry] = []
        self.tagged: dict[str, bool] = {}
        self.dir_sizes: dict[str, int] = {}
        self.sort_mode = "name"
        self.sort_reverse = False
        self.show_hidden = True
        self.hide_modified = False  # no Modified column
        self.filter = ""  # glob; files that do not match are hidden
        self.preview: Preview | None = None  # shown instead of the files
        self.prev_dir = ""  # previous local directory, for "-"
        self.on_chdir: Callable[[str], None] | None = None
        self._local_path: str | None = None
        self.visible_rows = 1  # file rows on screen, set when drawn
        # Set by App: progress box context for downloads (archive copies).
        self.transfer: Callable[..., contextlib.AbstractContextManager] | None
        self.transfer = None
        self.end_transfer: Callable[[], None] | None = None
        self.load_dir()

    def report_error(self, err: Exception) -> None:
        log.error(
            "panel error fs=%s path=%r: %s",
            fs_name(self.fs),
            self.path,
            err,
            exc_info=err if err.__traceback__ else None,
        )
        if self.on_error:
            self.on_error(error_text(err))

    def report_progress(self, message: str) -> None:
        if self.on_progress:
            self.on_progress(message)

    def load_dir(self) -> None:
        self.tagged = {}
        self.dir_sizes = {}
        show_dotdot = True
        if isinstance(self.fs, LocalFS):
            parent = os.path.dirname(self.path)
            if parent == self.path:
                show_dotdot = False
        base = (
            [VFile(name="..", file_type=FILE_TYPE_DIR)] if show_dotdot else []
        )
        started = time.monotonic()
        try:
            files = self.fs.read_dir(self.path)
        except Exception as e:
            self.report_error(e)
            # Keep ".." so the user can still navigate back out of an
            # unreadable directory instead of being trapped.
            self.files = base
            self._note_chdir()
            return
        log.debug(
            "list fs=%s path=%r: %d entries in %.2fs",
            fs_name(self.fs),
            self.path,
            len(files),
            time.monotonic() - started,
        )
        self.files = base + self.arrange(files)
        self._note_chdir()

    def arrange(self, files: list[VFile]) -> list[VFile]:
        """Apply the hidden-file toggle, the filter and the sort order."""
        if isinstance(self.fs, GrepFS):
            return files
        if not self.show_hidden:
            files = [f for f in files if not f.name.startswith(".")]
        if self.filter:
            pat = self.filter.lower()
            files = [
                f
                for f in files
                if f.is_dir() or fnmatch.fnmatch(f.name.lower(), pat)
            ]
        return sort_panel_files(files, self.sort_mode, self.sort_reverse)

    def resort(self) -> None:
        """Re-apply the sort order without reading the directory again."""
        f = self.selected_file()
        name = f.name if f else ""
        dotdot = [f for f in self.files if f.name == ".."]
        rest = [f for f in self.files if f.name != ".."]
        self.files = dotdot + self.arrange(rest)
        if name:
            self.select_name(name)

    def _note_chdir(self) -> None:
        """Track local directory changes for "-" and the history menu."""
        if self.stack or not isinstance(self.fs, LocalFS):
            return
        if self._local_path == self.path:
            return
        if self._local_path is not None:
            self.prev_dir = self._local_path
        self._local_path = self.path
        if self.on_chdir:
            self.on_chdir(self.path)

    def local_dir(self) -> str:
        """The local directory shown, or the one a VFS was entered from."""
        if self.stack:
            return self.stack[0].path
        if isinstance(self.fs, LocalFS):
            return self.path
        return os.getcwd()

    def chdir(self, path: str, select: str = "") -> bool:
        """Leave any VFS and show local directory *path* (relative paths
        start from the current local directory)."""
        target = os.path.abspath(
            os.path.join(self.local_dir(), expand_home(path.strip()))
        )
        if not os.path.isdir(target):
            self.report_error(OSError(f'not a directory:\n"{path}"'))
            return False
        while self.stack:
            self.fs.release()
            self.fs = self.stack.pop().fs
        self.path = target
        self.cursor = 0
        self.offset = 0
        self.load_dir()
        if select:
            self.select_name(select)
        return True

    def enter(self) -> None:
        if self.cursor >= len(self.files):
            return
        f = self.files[self.cursor]
        if f.name == "..":
            self.go_up()
            return
        if isinstance(self.fs, GrepFS):
            rel_path = f.name
            base_dir = self.fs.base_dir
            self.fs.release()
            prev = self.stack.pop()
            self.fs = prev.fs
            target_dir = os.path.join(base_dir, os.path.dirname(rel_path))
            target_name = os.path.basename(rel_path)
            self.path = target_dir
            self.cursor = 0
            self.offset = 0
            self.load_dir()
            for i, ff in enumerate(self.files):
                if ff.name == target_name:
                    self.cursor = i
                    break
            return
        if f.is_dir():
            self.path = os.path.join(self.path, f.name)
            self.cursor = 0
            self.offset = 0
            self.load_dir()
            return
        if f.is_symlink():
            dp = self.disk_path(f.name)
            if dp:
                try:
                    resolved = os.path.realpath(dp)
                    if os.path.isdir(resolved):
                        self.path = resolved
                        self.cursor = 0
                        self.offset = 0
                        self.load_dir()
                        return
                except OSError:
                    pass
        if f.is_executable() and self.on_exec:
            dp = self.disk_path(f.name)
            # jBASE data files often carry execute bits: browse, never run
            if dp and read_header(dp, 8) not in JBaseFS.READERS:
                log.info("run executable %s", dp)
                self.on_exec(shell_quote(dp))
                return
        full_path = self.disk_path(f.name)
        if not full_path:
            if not self.enter_archive_copy(f):
                self.run_association(f)
            return
        header = read_header(full_path, 32)
        for probe in self.probes:
            if not probe.probe(header, f.name):
                continue
            self.report_progress(f"Opening {f.name}...")
            log.info("open %s as %s", full_path, fs_name(probe))
            started = time.monotonic()
            try:
                new_fs = probe.enter(header, full_path, cwd=self.path)
            except Exception as e:
                self.report_error(e)
                return
            log.info(
                "opened %s as %s in %.2fs",
                full_path,
                fs_name(new_fs),
                time.monotonic() - started,
            )
            self.stack.append(
                VFSEntry(
                    fs=self.fs,
                    path=self.path,
                    cursor=self.cursor,
                    offset=self.offset,
                    entry_path=full_path,
                )
            )
            self.fs = new_fs
            self.path = ""
            self.cursor = 0
            self.offset = 0
            self.load_dir()
            return
        self.run_association(f)

    def run_association(self, f: VFile) -> None:
        if not self.on_run:
            return
        try:
            assoc = find_association(f.ext())
        except OSError as e:
            self.report_error(e)
            return
        if assoc:
            log.info("association %s -> %s", f.name, assoc.cmd)
            self.on_run(assoc.cmd, assoc.fire_and_forget)
        else:
            log.info("no association for %s", f.name)

    def enter_archive_copy(self, f: VFile) -> bool:
        """Open an archive stored in a non-local VFS from a temp copy.

        The copy is owned by the archive VFS and deleted when it is left.
        Returns False when the file is not an archive (nothing reported).
        """
        archive_types = (TarFS, ZipFS, SevenZipFS, CompressedFS)
        probes = [
            p
            for p in self.probes
            if isinstance(p, archive_types) and p.probe(ZIP_MAGIC, f.name)
        ]
        if not probes:
            return False
        src = self.vfs_path(f.name)
        verb = (
            "Reading" if isinstance(self.fs, archive_types) else "Downloading"
        )
        self.report_progress(f"{verb} {f.name}...")
        fd, tmp = tempfile.mkstemp(prefix="xc-", suffix="-" + f.name)
        TEMP_COPIES.add(tmp)
        owned = False
        progress = (
            self.transfer(verb, f.name, f.size)
            if self.transfer
            else contextlib.nullcontext()
        )
        try:
            try:
                with (
                    progress,
                    os.fdopen(fd, "wb") as out,
                    self.fs.read_file(src) as inp,
                ):
                    shutil.copyfileobj(ProgressReader(inp), out)
            except OpCancelled:
                (self.on_info or self.on_error)("cancelled")
                return True
            finally:
                if self.end_transfer:
                    self.end_transfer()
            header = read_header(tmp, 32)
            for probe in probes:
                if not probe.probe(header, f.name):
                    continue
                self.report_progress(f"Opening {f.name}...")
                new_fs = probe.enter(header, tmp, cwd="")
                new_fs.owned_temp = tmp
                owned = True
                base = self.stack[-1].entry_path if self.stack else ""
                self.stack.append(
                    VFSEntry(
                        fs=self.fs,
                        path=self.path,
                        cursor=self.cursor,
                        offset=self.offset,
                        entry_path=f"{base}/{src}" if base else src,
                    )
                )
                self.fs = new_fs
                self.path = ""
                self.cursor = 0
                self.offset = 0
                self.load_dir()
                return True
        except Exception as e:
            self.report_error(e)
            return True
        finally:
            if not owned:
                TEMP_COPIES.discard(tmp)
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return False

    def enter_remote(self, path: str) -> None:
        header = read_header(path, 32)
        name = os.path.basename(path)
        for probe in self.probes:
            if not probe.probe(header, name):
                continue
            self.report_progress(f"Opening {name}...")
            log.info("open remote %s as %s", path, fs_name(probe))
            started = time.monotonic()
            try:
                new_fs = probe.enter(header, path, cwd=self.path)
            except Exception as e:
                self.report_error(e)
                return
            log.info(
                "opened remote %s as %s in %.2fs",
                path,
                fs_name(new_fs),
                time.monotonic() - started,
            )
            self.stack.append(
                VFSEntry(
                    fs=self.fs,
                    path=self.path,
                    cursor=self.cursor,
                    offset=self.offset,
                    entry_path=path,
                )
            )
            self.fs = new_fs
            self.path = ""
            self.cursor = 0
            self.offset = 0
            self.load_dir()
            return

    def leave_session(self, key: str) -> bool:
        """Unwind the VFS stack out of the remote logged in as *key*.

        Returns True if the panel was inside it and has been moved back to
        where the remote was opened from.
        """
        chain = [e.fs for e in self.stack] + [self.fs]
        for k in range(1, len(chain)):
            session = chain[k].session
            if session is not None and session.key == key:
                break
        else:
            return False
        log.info("leave session %s (%s)", key, fs_name(chain[k]))
        for fs in chain[k:]:
            fs.release()
        prev = self.stack[k - 1]
        del self.stack[k - 1 :]
        self.fs = prev.fs
        self.path = prev.path
        self.cursor = prev.cursor
        self.offset = prev.offset
        self.load_dir()
        return True

    def go_up(self) -> None:
        at_root = not self.path or os.path.dirname(self.path) == self.path
        if at_root and self.stack:
            log.info(
                "leave %s back to %s %r",
                fs_name(self.fs),
                fs_name(self.stack[-1].fs),
                self.stack[-1].path,
            )
            self.fs.release()
            prev = self.stack.pop()
            self.fs = prev.fs
            self.path = prev.path
            self.cursor = prev.cursor
            self.offset = prev.offset
            self.load_dir()
            return
        if at_root:
            return
        old_dir = os.path.basename(self.path)
        parent = os.path.dirname(self.path)
        if parent == ".":
            parent = ""
        self.path = parent
        self.load_dir()
        self.cursor = 0
        self.offset = 0
        for i, f in enumerate(self.files):
            if f.name == old_dir:
                self.cursor = i
                break

    def move_to(self, idx: int) -> None:
        if not self.files:
            self.cursor = 0
            return
        self.cursor = max(0, min(idx, len(self.files) - 1))

    def adjust_offset(self, visible: int) -> None:
        if visible <= 0:
            return
        if self.cursor < self.offset:
            self.offset = self.cursor
        if self.cursor >= self.offset + visible:
            self.offset = self.cursor - visible + 1

    def disk_path(self, name: str) -> str:
        if isinstance(self.fs, LocalFS):
            return os.path.join(self.path, name)
        return ""

    def vfs_path(self, name: str) -> str:
        if self.path:
            return self.path + "/" + name
        return name

    def preview_path(self, f: VFile) -> str:
        return self.disk_path(f.name) or self.vfs_path(f.name)

    def display_path(self) -> str:
        if not self.stack:
            return self.path
        base = self.stack[-1].entry_path
        if self.path:
            base = base + "/" + self.path
        if self.fs.label:
            label = self.fs.label
            if self.fs.session is not None:
                left = self.fs.session.time_left()
                if left:
                    label += " " + left
            base = base + " (" + label + ")"
        return base

    def selected_file(self) -> VFile | None:
        if self.cursor < len(self.files):
            return self.files[self.cursor]
        return None

    def reload(self) -> None:
        """Re-read the directory, keeping the cursor on the same file and
        the tags and calculated sizes of files that still exist."""
        cur, off = self.cursor, self.offset
        f = self.selected_file()
        name = f.name if f else ""
        tagged, sizes = self.tagged, self.dir_sizes
        self.load_dir()
        names = {f.name for f in self.files}
        self.tagged = {n: True for n in tagged if n in names}
        self.dir_sizes = {n: v for n, v in sizes.items() if n in names}
        if not (name and self.select_name(name)):
            self.move_to(cur)
        self.offset = off

    def is_dir_link(self, f: VFile) -> bool:
        if not f.is_symlink():
            return False
        dp = self.disk_path(f.name)
        return bool(dp) and os.path.isdir(dp)

    def saved_place(self) -> tuple[str, str, int]:
        """(local directory, file under the cursor, offset) for xc.json.

        Inside a VFS this is the local directory it was entered from, with
        the cursor on the archive/remote config file.
        """
        if self.stack:
            base = self.stack[0]
            return base.path, os.path.basename(base.entry_path), base.offset
        f = self.selected_file()
        return self.path, f.name if f else "", self.offset

    def restore_place(self, name: str, offset: int) -> None:
        if name and self.select_name(name):
            # Keep the saved scroll position if the cursor is still on it;
            # otherwise adjust_offset() scrolls it into view when drawn.
            if offset <= self.cursor:
                self.offset = offset

    def select_name(self, name: str) -> bool:
        for i, f in enumerate(self.files):
            if f.name == name:
                self.cursor = i
                return True
        return False

    def scroll(self, delta: int) -> None:
        self.offset += delta
        mx = len(self.files) - 1
        self.offset = max(0, min(self.offset, mx))
        self.move_to(self.cursor + delta)


# ---------------------------------------------------------------------------
# Menu
# ---------------------------------------------------------------------------


@dataclass
class MenuItem:
    key: str
    label: str  # "-" draws a separator
    action: Callable[[], None]
    hint: str = ""  # action name whose key is shown on the right
    checked: bool = False  # draws a check mark (sort order, toggles)
    submenu: str = ""  # opens this menu as a cascade instead of closing


@dataclass
class Menu:
    name: str
    items: list[MenuItem] = field(default_factory=list)


@dataclass
class MenuState:
    name: str
    cursor: int
    offset: int
    anchor: tuple[int, int] | None = None


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


class CharKey(int):
    """A typed character, as opposed to a curses function key code.

    ``get_wch()`` returns characters as ``str`` and function keys as ``int``.
    Function key codes (257..511) overlap code points such as ``Ŋ`` (330 is
    also ``KEY_DC``), so text input accepts only ``CharKey`` values.
    """


def to_key(k: int | str) -> int:
    return CharKey(ord(k)) if isinstance(k, str) else k


def is_text(key: int) -> bool:
    """True for a printable typed character (not a function key)."""
    return isinstance(key, CharKey) and key >= 32 and key != 127


# Named keys for xc.conf "keys" and the help screen: name -> key codes.
NAMED_KEYS: dict[str, tuple[int, ...]] = {
    "Up": (curses.KEY_UP,),
    "Down": (curses.KEY_DOWN,),
    "Left": (curses.KEY_LEFT,),
    "Right": (curses.KEY_RIGHT,),
    "PgUp": (curses.KEY_PPAGE,),
    "PgDn": (curses.KEY_NPAGE,),
    "Home": (curses.KEY_HOME,),
    "End": (curses.KEY_END,),
    "Enter": (curses.KEY_ENTER, 10, 13),
    "Tab": (9,),
    "Shift-Tab": (curses.KEY_BTAB,),
    "Backspace": (curses.KEY_BACKSPACE, 127, 8),
    "Space": (32,),
    "Insert": (curses.KEY_IC,),
    "Delete": (curses.KEY_DC,),
}


def parse_key_name(name: str) -> tuple[str, tuple[int, ...]]:
    """Parse a key name from xc.conf into (display name, key codes).

    Accepted: a single character (``x``, ``Y``, ``-``), ``F1``..``F24``,
    ``Shift-F1``..``Shift-F12`` (F13..F24 on xterm-like terminals),
    ``Ctrl-A``..``Ctrl-Z`` and the names in NAMED_KEYS (case-insensitive).
    Raises ValueError for anything else.
    """
    if len(name) == 1:
        if name == " ":
            return "Space", (32,)
        return name, (ord(name),)
    low = name.strip().lower()
    for disp, codes in NAMED_KEYS.items():
        if disp.lower() == low:
            return disp, codes
    if low.startswith("ctrl-") and len(low) == 6 and "a" <= low[5] <= "z":
        return f"Ctrl-{low[5].upper()}", (ord(low[5]) - 96,)
    shift = low.startswith("shift-")
    rest = low[6:] if shift else low
    if rest.startswith("f") and rest[1:].isdigit():
        n = int(rest[1:])
        if shift and 1 <= n <= 12:
            return f"Shift-F{n}", (curses.KEY_F0 + n + 12,)
        if not shift and 1 <= n <= 24:
            return f"F{n}", (curses.KEY_F0 + n,)
    raise ValueError(f"unknown key name {name!r}")


@dataclass
class Binding:
    """A built-in action that keys, menus and xc.conf can refer to."""

    name: str  # stable id used in xc.conf, e.g. "copy", "toggle-hidden"
    label: str  # help/menu text
    section: str  # help section
    func: Callable[[], None]
    keys: tuple[str, ...] = ()  # default keys (parse_key_name names)
    short: str = ""  # label in the function key bar


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def read_header(path: str, n: int) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def shell_escape(s: str) -> str:
    """Backslash-escape shell special characters (for Tab completion)."""
    return re.sub(r"([\\\s'\"$&;|()<>*?\[\]#~!{}`])", r"\\\1", s)


def shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def quote_if_needed(s: str) -> str:
    if " " in s:
        return '"' + s + '"'
    return s


def shorten_home(path: str) -> str:
    home = str(Path.home())
    if home and path.startswith(home):
        return "~" + path[len(home) :]
    return path


def expand_home(path: str) -> str:
    if path.startswith("~/") or path == "~":
        return str(Path.home()) + path[1:]
    return path


INTERACTIVE_CMDS = {
    "vi",
    "vim",
    "nano",
    "cot",
    "less",
    "more",
    "open",
    "mcedit",
}


def copy_to_clipboard(text: str) -> str:
    """Copy *text* with pbcopy/wl-copy/xclip/xsel, or the OSC 52 escape
    sequence (works through ssh in most terminals). Returns the method."""
    tools = [
        (["pbcopy"], True),
        (["wl-copy"], bool(os.environ.get("WAYLAND_DISPLAY"))),
        (["xclip", "-selection", "clipboard"], bool(os.environ.get("DISPLAY"))),
        (["xsel", "--clipboard", "--input"], bool(os.environ.get("DISPLAY"))),
    ]
    if not os.environ.get("SSH_TTY"):  # over ssh, the local terminal wins
        for cmd, usable in tools:
            if not usable or not shutil.which(cmd[0]):
                continue
            try:
                subprocess.run(
                    cmd,
                    input=text.encode(),
                    check=True,
                    timeout=5,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return cmd[0]
            except (OSError, subprocess.SubprocessError):
                continue
    seq = "\033]52;c;" + base64.b64encode(text.encode()).decode() + "\a"
    if os.environ.get("TMUX"):
        seq = "\033Ptmux;" + seq.replace("\033", "\033\033") + "\033\\"
    sys.stdout.write(seq)
    sys.stdout.flush()
    return "OSC 52"


# Written by "edit ~/.xc/xc.conf" when the file does not exist yet.
DEFAULT_CONF = """{
  "keys": {
    "ctrl-g": "pager:git log --oneline -30"
  },
  "menus": {
    "user": [
      {"key": "s", "label": "git status", "cmd": "git status", "pager": true},
      {"key": "d", "label": "git diff", "cmd": "git diff"},
      {"key": "y", "label": "copy path", "action": "copy-path"}
    ]
  },
  "associations": []
}
"""


_GITHUB_REMOTE = re.compile(
    r"""(?:
        (?:https?|git)://(?:[^@/]*@)?(?:www\.)?github\.com(?::\d+)?/
        | ssh://(?:[^@/]*@)?(?:ssh\.)?github\.com(?::\d+)?/
        | (?:[^@/:]+@)?(?:ssh\.)?github\.com:/?
    )
    (?P<owner>[\w-]+)/(?P<repo>[\w.-]+?)(?:\.git)?/?""",
    re.VERBOSE | re.IGNORECASE | re.ASCII,
)


def github_url(remote: str) -> str:
    """Web page of a GitHub remote given as an HTTPS, SSH or git URL or as
    git@github.com:owner/repo; "" for anything else. Credentials in the
    remote are dropped."""
    m = _GITHUB_REMOTE.fullmatch(remote.strip())
    if not m or m["repo"] in (".", ".."):
        return ""
    return f"https://github.com/{m['owner']}/{m['repo']}"


def git_remotes(path: str) -> dict[str, str]:
    """Fetch URLs of the git repository containing path, by remote name."""
    try:
        r = subprocess.run(
            ["git", "-C", path, "remote", "-v"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except FileNotFoundError:
        raise OSError("git is not installed") from None
    except subprocess.TimeoutExpired:
        raise OSError("git did not answer") from None
    if r.returncode != 0:
        if "not a git repository" in r.stderr:
            raise OSError(f'not a git repository:\n"{path}"')
        raise OSError(r.stderr.strip() or "git remote failed")
    remotes: dict[str, str] = {}
    for line in r.stdout.splitlines():
        name, _, rest = line.partition("\t")
        url, _, kind = rest.partition(" (")
        if kind.startswith("fetch"):
            remotes[name] = url
    return remotes


def is_interactive_cmd(cmd: str) -> bool:
    parts = cmd.split()
    if not parts:
        return False
    return os.path.basename(parts[0]) in INTERACTIVE_CMDS


def calc_dir_size(
    path: str, cancelled: Callable[[], bool] | None = None
) -> int:
    """Total size of the files under *path*; raises OpCancelled when
    *cancelled* (checked once per directory) returns True."""
    total = 0
    for dirpath, _dirs, filenames in os.walk(path):
        if cancelled and cancelled():
            raise OpCancelled()
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


def vfs_join(fs: VFS, base: str, name: str) -> str:
    if isinstance(fs, LocalFS):
        return os.path.join(base, name)
    if not base:
        return name
    return base + "/" + name


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------


@dataclass
class ProcInfo:
    pid: int
    user: str
    command: str
    ports: list[str] = field(default_factory=list)


def get_processes() -> list[ProcInfo]:
    try:
        out = subprocess.run(
            ["ps", "-axwwo", "pid=,user=,command="],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    result: list[ProcInfo] = []
    for line in out.splitlines():
        parts = line.lstrip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        result.append(ProcInfo(pid=pid, user=parts[1], command=parts[2]))
    return result


def get_listen_ports() -> dict[int, list[str]]:
    ports: dict[int, list[str]] = {}
    probes = (
        ("tcp", ["-iTCP", "-sTCP:LISTEN"]),
        ("udp", ["-iUDP"]),
    )
    for proto, extra in probes:
        cmd = ["lsof", "-P", "-n", "-Fpn"] + extra
        try:
            out = subprocess.run(
                cmd, capture_output=True, text=True, timeout=10
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        pid = 0
        for line in out.splitlines():
            if not line:
                continue
            tag, val = line[0], line[1:]
            if tag == "p":
                try:
                    pid = int(val)
                except ValueError:
                    pid = 0
            elif tag == "n" and pid:
                host_port = val.split("->", 1)[0]
                port = host_port.rsplit(":", 1)[-1]
                if port.isdigit():
                    entry = f"{proto}:{port}"
                    lst = ports.setdefault(pid, [])
                    if entry not in lst:
                        lst.append(entry)
    return ports


def get_process_env(pid: int, command: str) -> list[tuple[str, str]]:
    proc_env = Path(f"/proc/{pid}/environ")
    if proc_env.exists():
        try:
            data = proc_env.read_bytes()
        except OSError:
            return []
        pairs: list[tuple[str, str]] = []
        for item in data.split(b"\0"):
            if not item:
                continue
            s = item.decode("utf-8", errors="replace")
            if "=" in s:
                k, v = s.split("=", 1)
                pairs.append((k, v))
        return pairs
    try:
        out = subprocess.run(
            ["ps", "eww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.rstrip("\n")
    except (OSError, subprocess.SubprocessError):
        return []
    tail = out
    if tail.startswith(command):
        tail = tail[len(command) :].lstrip()
    import re as _re

    env_re = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
    tokens = tail.split(" ") if tail else []
    pairs_m: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if env_re.match(tok):
            buf = [tok]
            j = i + 1
            while j < len(tokens) and not env_re.match(tokens[j]):
                buf.append(tokens[j])
                j += 1
            combined = " ".join(buf)
            k, _, v = combined.partition("=")
            pairs_m.append((k, v))
            i = j
        else:
            i += 1
    return pairs_m


def filter_words(query: str) -> tuple[list[str], list[str]]:
    """Split a filter into words that must match and `-word`s that must
    not (case-insensitive)."""
    includes: list[str] = []
    excludes: list[str] = []
    for t in query.lower().split():
        if t.startswith("-") and len(t) > 1:
            excludes.append(t[1:])
        else:
            includes.append(t)
    return includes, excludes


def matches_words(hay: str, includes: list[str], excludes: list[str]) -> bool:
    return all(w in hay for w in includes) and not any(
        w in hay for w in excludes
    )


def filter_processes(procs: list[ProcInfo], query: str) -> list[ProcInfo]:
    includes, excludes = filter_words(query)
    if not includes and not excludes:
        return procs
    return [
        p
        for p in procs
        if matches_words(
            " ".join(
                [p.command, " ".join(p.ports), str(p.pid), p.user]
            ).lower(),
            includes,
            excludes,
        )
    ]


def filter_env(
    entries: list[tuple[str, str]], query: str
) -> list[tuple[str, str]]:
    """Variables whose `KEY=value` has every word and no `-word`."""
    includes, excludes = filter_words(query)
    if not includes and not excludes:
        return entries
    return [
        (k, v)
        for k, v in entries
        if matches_words(f"{k}={v}".lower(), includes, excludes)
    ]


@dataclass
class PathEntry:
    path: str
    exists: bool
    count: int
    names: list[str] = field(default_factory=list)  # executables


def list_path_entries() -> list[PathEntry]:
    raw = os.environ.get("PATH", "")
    parts = raw.split(os.pathsep)
    seen: set[str] = set()
    entries: list[PathEntry] = []
    for p in parts:
        if not p or p in seen:
            continue
        seen.add(p)
        expanded = expand_home(p)
        if not os.path.isdir(expanded):
            entries.append(PathEntry(path=p, exists=False, count=0))
            continue
        names = list_executables(p)
        entries.append(
            PathEntry(path=p, exists=True, count=len(names), names=names)
        )
    return entries


def filter_path_entries(
    entries: list[PathEntry], query: str
) -> list[PathEntry]:
    """PATH directories whose path or executable names contain every word
    and none of the `-word`s."""
    includes, excludes = filter_words(query)
    if not includes and not excludes:
        return entries
    return [
        e
        for e in entries
        if matches_words(
            "\n".join([e.path] + e.names).lower(), includes, excludes
        )
    ]


def filter_names(names: list[str], query: str) -> list[str]:
    """Names that contain every word and none of the `-word`s."""
    includes, excludes = filter_words(query)
    if not includes and not excludes:
        return names
    return [n for n in names if matches_words(n.lower(), includes, excludes)]


def edit_filter(buf: list[str], key: int) -> bool:
    """Apply a key to a modal's filter text: printable characters append,
    Backspace deletes, Ctrl-W clears. True if the key was used."""
    if key in (curses.KEY_BACKSPACE, 127, 8):
        if buf:
            buf.pop()
        return True
    if key == 23:  # Ctrl-W
        buf.clear()
        return True
    if is_text(key) and chr(key).isprintable():
        buf.append(chr(key))
        return True
    return False


def list_current_env() -> list[tuple[str, str]]:
    return sorted(os.environ.items(), key=lambda kv: kv[0])


def list_executables(path: str) -> list[str]:
    expanded = expand_home(path)
    result: list[str] = []
    try:
        names = sorted(os.listdir(expanded))
    except OSError:
        return []
    for name in names:
        full = os.path.join(expanded, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o111):
            result.append(name)
    return result


def shorten_middle(s: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(s) <= width:
        return s
    if width <= 3:
        return s[:width]
    keep = width - 3
    left = keep // 2 + keep % 2
    right = keep - left
    return s[:left] + "..." + (s[-right:] if right else "")


def slugify(s: str) -> str:
    """Lowercase, collapse non-alphanumeric runs to underscores."""
    out: list[str] = []
    prev_us = False
    for ch in s.lower():
        if ch.isalnum():
            out.append(ch)
            prev_us = False
        elif not prev_us:
            out.append("_")
            prev_us = True
    return "".join(out).strip("_") or "input"


# ---------------------------------------------------------------------------
# Color pairs
# ---------------------------------------------------------------------------

CP_DEF = 1
CP_CURSOR = 2
CP_TAGGED = 3
CP_BORDER = 4
CP_STATUS = 5
CP_CMDLINE = 6
CP_ERR = 7
CP_MENU = 8
CP_MENUSEL = 9
CP_DIR = 10
CP_DIM = 11
CP_EXT_IMAGE = 12
CP_EXT_JS = 13
CP_EXT_MD = 14
CP_EXT_GO = 15
CP_EXT_PY = 16
CP_EXT_JSON = 17
CP_EXT_REMOTE = 18
CP_EXT_ARCHIVE = 19
CP_EXT_ENV = 20
CP_DLG_RED = 21
CP_SHADOW = 22
CP_FRAME = 23
CP_INPUT = 24
CP_BUTTON = 25
CP_BUTTONSEL = 26
CP_HOTKEY = 27  # hotkey letters in menus and the menu bar
CP_MENUKEYSEL = 28  # hotkey letter on the selected menu item
CP_HEADER = 29  # panel column headers
CP_BTNSHADOW = 30  # button shadow on a dialog
CP_BTNSHADOW_RED = 31  # button shadow on a red dialog
CP_BUTTONKEY = 32  # hotkey letter on a button
CP_SCROLL = 33  # panel scroll bar
CP_KEYNUM = 34  # function key names in the key bar
CP_KEYLABEL = 35  # function key labels in the key bar
CP_HISTSIDE = 36  # half blocks around a dialog history button
CP_HISTSIDE_RED = 37  # the same on a red dialog
CP_HELPKEY = 38  # key names in the help window

EXT_COLORS: dict[str, int] = {
    ".jpg": CP_EXT_IMAGE,
    ".jpeg": CP_EXT_IMAGE,
    ".png": CP_EXT_IMAGE,
    ".ico": CP_EXT_IMAGE,
    ".bmp": CP_EXT_IMAGE,
    ".ts": CP_EXT_JS,
    ".js": CP_EXT_JS,
    ".md": CP_EXT_MD,
    ".go": CP_EXT_GO,
    ".py": CP_EXT_PY,
    ".json": CP_EXT_JSON,
    ".s3": CP_EXT_REMOTE,
    ".gcs": CP_EXT_REMOTE,
    ".gdrive": CP_EXT_REMOTE,
    ".dropbox": CP_EXT_REMOTE,
    ".oci": CP_EXT_REMOTE,
    ".ssh": CP_EXT_REMOTE,
    ".sftp": CP_EXT_REMOTE,
    ".tar": CP_EXT_ARCHIVE,
    ".tgz": CP_EXT_ARCHIVE,
    ".tbz2": CP_EXT_ARCHIVE,
    ".txz": CP_EXT_ARCHIVE,
    ".zip": CP_EXT_ARCHIVE,
    ".rar": CP_EXT_ARCHIVE,
    ".gz": CP_EXT_ARCHIVE,
    ".bz2": CP_EXT_ARCHIVE,
    ".xz": CP_EXT_ARCHIVE,
    ".lzma": CP_EXT_ARCHIVE,
    ".z": CP_EXT_ARCHIVE,
    ".taz": CP_EXT_ARCHIVE,
    ".mk": CP_EXT_GO,
    ".just": CP_EXT_GO,
}

NAME_COLORS: dict[str, int] = {
    "Makefile": CP_EXT_GO,
    "Justfile": CP_EXT_GO,
}

DIMMED_NAMES = {"node_modules", "__pycache__", "dist"}


def is_dimmed(name: str) -> bool:
    return name.startswith(".") or name in DIMMED_NAMES


THEMES = ("borland", "classic")

# EGA palette (curses 0-1000 scale) used by the borland theme when the
# terminal can redefine colors: blue/cyan/gray as in the DOS text mode.
EGA_PALETTE = {
    curses.COLOR_BLACK: (0, 0, 0),
    curses.COLOR_RED: (667, 0, 0),
    curses.COLOR_GREEN: (0, 667, 0),
    curses.COLOR_YELLOW: (667, 333, 0),
    curses.COLOR_BLUE: (0, 0, 667),
    curses.COLOR_MAGENTA: (667, 0, 667),
    curses.COLOR_CYAN: (0, 667, 667),
    curses.COLOR_WHITE: (667, 667, 667),
}
EGA_BRIGHT = {
    curses.COLOR_BLACK: (333, 333, 333),
    curses.COLOR_RED: (1000, 333, 333),
    curses.COLOR_GREEN: (333, 1000, 333),
    curses.COLOR_YELLOW: (1000, 1000, 333),
    curses.COLOR_BLUE: (333, 333, 1000),
    curses.COLOR_MAGENTA: (1000, 333, 1000),
    curses.COLOR_CYAN: (333, 1000, 1000),
    curses.COLOR_WHITE: (1000, 1000, 1000),
}


def _bright(c: int) -> int:
    """Bright variant of a base color, or the base color on 8-color terminals."""
    return c + 8 if curses.COLORS >= 16 else c


def init_colors(theme: str = "classic") -> None:
    curses.start_color()
    curses.use_default_colors()
    k = curses
    if theme == "borland":
        if curses.can_change_color() and curses.COLORS >= 16:
            # Keyed by curses (ANSI) numbers: 1 is red and 4 is blue, unlike
            # the DOS/EGA attribute order.
            for n, rgb in EGA_PALETTE.items():
                curses.init_color(n, *rgb)
                curses.init_color(n + 8, *EGA_BRIGHT[n])
        yellow = _bright(k.COLOR_YELLOW)
        white = _bright(k.COLOR_WHITE)
        gray = k.COLOR_WHITE
        dark = _bright(k.COLOR_BLACK)
        blue = k.COLOR_BLUE
        pairs = {
            CP_DEF: (yellow, blue),
            CP_CURSOR: (k.COLOR_BLACK, k.COLOR_CYAN),
            CP_TAGGED: (_bright(k.COLOR_CYAN), blue),
            CP_BORDER: (white, blue),
            CP_STATUS: (k.COLOR_BLACK, gray),
            CP_CMDLINE: (gray, k.COLOR_BLACK),
            CP_ERR: (yellow, k.COLOR_RED),
            CP_MENU: (k.COLOR_BLACK, gray),
            CP_MENUSEL: (k.COLOR_BLACK, k.COLOR_GREEN),
            CP_DIR: (white, blue),
            CP_DIM: (k.COLOR_CYAN, blue),
            CP_EXT_IMAGE: (_bright(k.COLOR_MAGENTA), blue),
            CP_EXT_JS: (k.COLOR_YELLOW, blue),
            CP_EXT_MD: (gray, blue),
            CP_EXT_GO: (_bright(k.COLOR_GREEN), blue),
            CP_EXT_PY: (_bright(k.COLOR_GREEN), blue),
            CP_EXT_JSON: (_bright(k.COLOR_RED), blue),
            CP_EXT_REMOTE: (gray, blue),
            CP_EXT_ARCHIVE: (_bright(k.COLOR_RED), blue),
            CP_EXT_ENV: (k.COLOR_YELLOW, blue),
            CP_DLG_RED: (white, k.COLOR_RED),
            CP_SHADOW: (dark, k.COLOR_BLACK),
            CP_FRAME: (white, gray),
            CP_INPUT: (white, blue),
            CP_BUTTON: (k.COLOR_BLACK, k.COLOR_GREEN),
            CP_BUTTONSEL: (white, k.COLOR_GREEN),
            CP_HOTKEY: (k.COLOR_RED, gray),
            CP_MENUKEYSEL: (k.COLOR_RED, k.COLOR_GREEN),
            CP_HEADER: (yellow, blue),
            CP_BTNSHADOW: (k.COLOR_BLACK, gray),
            CP_BTNSHADOW_RED: (k.COLOR_BLACK, k.COLOR_RED),
            CP_BUTTONKEY: (yellow, k.COLOR_GREEN),
            CP_SCROLL: (k.COLOR_CYAN, blue),
            CP_KEYNUM: (k.COLOR_RED, gray),
            CP_KEYLABEL: (k.COLOR_BLACK, gray),
            CP_HELPKEY: (yellow, gray),
            CP_HISTSIDE: (k.COLOR_GREEN, gray),
            CP_HISTSIDE_RED: (k.COLOR_GREEN, k.COLOR_RED),
        }
    else:
        if curses.can_change_color():
            curses.init_color(curses.COLOR_BLUE, 0, 0, 500)
        blue = k.COLOR_BLUE
        pairs = {
            CP_DEF: (k.COLOR_CYAN, blue),
            CP_CURSOR: (k.COLOR_BLACK, k.COLOR_CYAN),
            CP_TAGGED: (k.COLOR_YELLOW, blue),
            CP_BORDER: (k.COLOR_CYAN, blue),
            CP_STATUS: (k.COLOR_BLACK, k.COLOR_CYAN),
            CP_CMDLINE: (k.COLOR_WHITE, k.COLOR_BLACK),
            CP_ERR: (k.COLOR_YELLOW, k.COLOR_RED),
            CP_MENU: (k.COLOR_WHITE, k.COLOR_BLACK),
            CP_MENUSEL: (k.COLOR_BLACK, k.COLOR_CYAN),
            CP_DIR: (k.COLOR_WHITE, blue),
            CP_DIM: (k.COLOR_CYAN, blue),
            CP_EXT_IMAGE: (k.COLOR_MAGENTA, blue),
            CP_EXT_JS: (k.COLOR_YELLOW, blue),
            CP_EXT_MD: (k.COLOR_WHITE, blue),
            CP_EXT_GO: (k.COLOR_GREEN, blue),
            CP_EXT_PY: (k.COLOR_GREEN, blue),
            CP_EXT_JSON: (k.COLOR_RED, blue),
            CP_EXT_REMOTE: (k.COLOR_WHITE, blue),
            CP_EXT_ARCHIVE: (k.COLOR_RED, blue),
            CP_EXT_ENV: (k.COLOR_YELLOW, blue),
            CP_DLG_RED: (k.COLOR_WHITE, k.COLOR_RED),
            CP_SHADOW: (k.COLOR_BLACK, k.COLOR_BLACK),
            CP_FRAME: (k.COLOR_WHITE, k.COLOR_BLACK),
            CP_INPUT: (k.COLOR_BLACK, k.COLOR_CYAN),
            CP_BUTTON: (k.COLOR_WHITE, k.COLOR_BLACK),
            CP_BUTTONSEL: (k.COLOR_BLACK, k.COLOR_WHITE),
            CP_HOTKEY: (k.COLOR_YELLOW, k.COLOR_BLACK),
            CP_MENUKEYSEL: (k.COLOR_RED, k.COLOR_CYAN),
            CP_HEADER: (k.COLOR_YELLOW, blue),
            CP_BTNSHADOW: (_bright(k.COLOR_BLACK), k.COLOR_BLACK),
            CP_BTNSHADOW_RED: (k.COLOR_BLACK, k.COLOR_RED),
            CP_BUTTONKEY: (k.COLOR_YELLOW, k.COLOR_BLACK),
            CP_SCROLL: (k.COLOR_CYAN, blue),
            CP_KEYNUM: (k.COLOR_WHITE, k.COLOR_BLACK),
            CP_KEYLABEL: (k.COLOR_BLACK, k.COLOR_CYAN),
            CP_HELPKEY: (k.COLOR_YELLOW, k.COLOR_BLACK),
            CP_HISTSIDE: (k.COLOR_BLACK, k.COLOR_BLACK),
            CP_HISTSIDE_RED: (k.COLOR_BLACK, k.COLOR_RED),
        }
    for pair, (fg, bg) in pairs.items():
        curses.init_pair(pair, fg, bg)


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------


@dataclass
class ProgressInfo:
    """What the progress box shows during a long operation."""

    title: str
    text: str
    done: int = 0
    total: int = 0
    rate: float = 0.0


class App:
    # Defaults for state used by file operations (tests build an App with
    # __new__ and set only what they need).
    op_title = ""
    progress_info: ProgressInfo | None = None
    preview_wrap = True  # wrap long lines in previews, for this session

    def __init__(
        self,
        stdscr: curses.window,
        left_dir: str,
        right_dir: str,
        saved: AppState | None,
    ) -> None:
        self.scr = stdscr
        self.panels: list[Panel] = []
        self.active = 0
        self.cmd_mode = 0  # 0=off, 1=direct(;), 2=piped(:)
        self.cmd_line: list[str] = []
        self.cmd_cursor = 0
        self.cmd_history: list[str] = []
        self.theme = "classic"
        self.cmd_hist_mode = False
        self.cmd_hist_idx = -1
        self.cmd_hist_offset = 0
        self.cmd_line_saved: list[str] = []
        self.search_mode = False
        self.search_query: list[str] = []
        # Find dialog checkboxes, remembered for the session.
        self.grep_opts = {
            "case": True,
            "regex": False,
            "hidden": False,
            "gitignore": False,
        }
        # Per-field input history, keyed by purpose.
        self.input_history: dict[str, list[str]] = {}
        # Modal input dialog (replaces inline status-line prompts)
        self.dlg_active = False
        self.dlg_title = ""
        self.dlg_message = ""
        self.dlg_labels: list[str] = []
        self.dlg_fields: list[list[str]] = []
        self.dlg_cursors: list[int] = []
        self.dlg_buttons: list[str] = []
        self.dlg_focus = 0  # 0..nfields-1 = field; nfields+i = button i
        self.dlg_danger = False
        self.dlg_checks: list[list] = []  # [label, checked]
        self.dlg_action: Callable[[list[str]], None] | None = None
        self.dlg_hist_keys: list[str] = []  # history key per field ("" = none)
        self.dlg_hist_idx = -1
        self.dlg_saved: list[str] = []
        self.dlg_center = False  # message box: centered text
        self.menus: dict[str, Menu] = {}
        self.menu_active = ""
        self.menu_cursor = 0
        self.menu_offset = 0
        self.menu_stack: list[MenuState] = []
        self.menu_bar = -1  # index in MENU_BAR while a bar menu is open
        self.last_bar = 0
        self.menu_anchor: tuple[int, int] | None = None
        self.menu_box: tuple[int, int, int, int] | None = None
        self.help_offset = 0
        self.cmd_search: list[str] | None = None  # Ctrl-R query
        self.cmd_search_idx = -1
        self.cmd_search_failed = False
        self.cmd_walk_idx = -1  # Ctrl-P/Ctrl-N position in cmd_history
        # Tab completion popup: (name, is_dir) candidates, the part of the
        # name already on the line, and the directory they were listed in.
        self.cmd_completions: list[tuple[str, bool]] = []
        self.comp_cursor = 0
        self.comp_offset = 0
        self.comp_typed = ""
        self.cmd_cursor_x = 0  # screen column of the command line cursor
        self.keymaps: dict[str, Callable[[], None]] = {}
        self.err_msg = ""
        self.op_cancelled = False  # set when ESC interrupts a group op
        self.overwrite_all = False  # "All" chosen in an overwrite prompt
        # Per-op cache of destination dir listings for existence checks.
        self._ow_dir_cache: dict[tuple[int, str], dict[str, VFile]] = {}
        self.ctrl_c_pending = False
        self.help_mode = False
        self.cursor_pos: tuple[int, int] | None = None  # (y, x) for cursor
        # Process list modal
        self.proc_mode = False
        self.proc_list: list[ProcInfo] = []
        self.proc_filter: list[str] = []
        self.proc_cursor = 0
        self.proc_offset = 0
        self.proc_focus = "filter"  # "filter", "list", or "env"
        self.proc_env_cache: dict[int, list[tuple[str, str]]] = {}
        self.proc_env_offset = 0
        self._proc_env_count = 0
        self.proc_kill_confirm: int = 0  # pid awaiting y/n
        # Env variables viewer modal
        self.envv_mode = False
        self.envv_list: list[tuple[str, str]] = []
        self.envv_cursor = 0
        self.envv_offset = 0
        self.envv_filter: list[str] = []
        self.path_filter: list[str] = []
        self.path_exe_filter: list[str] = []
        # PATH viewer modal
        self.path_mode = False
        self.path_entries: list[PathEntry] = []
        self.path_cursor = 0
        self.path_offset = 0
        self.path_exe_mode = False
        self.path_exe_list: list[str] = []
        self.path_exe_cursor = 0
        self.path_exe_offset = 0
        self.path_exe_path = ""

        local_fs = LocalFS()
        probes: list[VFS] = [
            JBaseFS(),
            RarFS(),
            TarFS(),
            ZipFS(),
            SevenZipFS(),
            CompressedFS(),
            S3FS(),
            GCSFS(),
            OCIFS(),
            GDriveFS(),
            DropboxFS(),
            SSHFS(),
            SFTPFS(),
        ]

        self.panels = [
            Panel(
                left_dir,
                local_fs,
                probes,
                self.set_error,
                lambda cmd: self.run_shell_cmd(cmd, False),
                self.run_assoc,
                on_progress=self.show_progress,
            ),
            Panel(
                right_dir,
                local_fs,
                probes,
                self.set_error,
                lambda cmd: self.run_shell_cmd(cmd, False),
                self.run_assoc,
                on_progress=self.show_progress,
            ),
        ]

        self.dir_history: list[str] = []
        for panel in self.panels:
            panel.transfer = self.transfer
            panel.end_transfer = self.end_transfer
            panel.on_chdir = self.note_dir
            panel.on_info = self.show_info

        if saved:
            self.input_history = saved.input_history
            self.cmd_history = saved.cmd_history
            self.dir_history = list(saved.dir_history)
            if saved.active in (0, 1):
                self.active = saved.active
            for side, p in enumerate(self.panels):
                p.sort_mode, p.sort_reverse = saved.sort[side]
                p.show_hidden = saved.show_hidden[side]
                p.hide_modified = saved.hide_modified[side]
                p.reload()
                if saved.panels[side : side + 1] == [p.path]:
                    p.restore_place(saved.cursors[side], saved.offsets[side])
        for p in self.panels:
            self.note_dir(p.path)

        self.actions: dict[str, Binding] = {}
        self.keytab: dict[int, str] = {}
        self.key_specs: dict[str, str] = {}
        self._conf_stamp: tuple[int, int] | None = None
        self.define_actions()
        self.refresh_config(force=True)

    # -- Actions, keys and xc.conf --

    def define_actions(self) -> None:
        """The built-in actions with their default keys. Keys, menus, the
        help screen and the function key bar are all derived from this."""

        def P() -> Panel:
            return self.panels[self.active]

        def rows() -> int:
            return max(1, P().visible_rows)

        B = Binding
        nav, sel, files = "Navigation", "Selection", "Files"
        acts = [
            B(
                "up",
                "cursor up",
                nav,
                lambda: P().move_to(P().cursor - 1),
                ("Up", "Ctrl-P"),
            ),
            B(
                "down",
                "cursor down",
                nav,
                lambda: P().move_to(P().cursor + 1),
                ("Down", "Ctrl-N", "j"),
            ),
            B(
                "page-up",
                "page up",
                nav,
                lambda: P().move_to(P().cursor - rows()),
                ("PgUp", "Left"),
            ),
            B(
                "page-down",
                "page down",
                nav,
                lambda: P().move_to(P().cursor + rows()),
                ("PgDn", "Right", "Ctrl-V"),
            ),
            B(
                "half-page-up",
                "half a page up",
                nav,
                lambda: P().move_to(P().cursor - max(1, rows() // 2)),
                ("Ctrl-U",),
            ),
            B(
                "half-page-down",
                "half a page down",
                nav,
                lambda: P().move_to(P().cursor + max(1, rows() // 2)),
                ("Ctrl-D",),
            ),
            B(
                "top",
                "first file",
                nav,
                lambda: P().move_to(0),
                ("Home", "Ctrl-A", "^"),
            ),
            B(
                "bottom",
                "last file",
                nav,
                lambda: P().move_to(len(P().files) - 1),
                ("End", "Ctrl-E", "G"),
            ),
            B(
                "enter",
                "open dir, archive, remote; run file",
                nav,
                lambda: P().enter(),
                ("Enter",),
            ),
            B(
                "parent",
                "parent directory",
                nav,
                lambda: P().go_up(),
                ("Backspace",),
            ),
            B(
                "switch-panel",
                "switch panel",
                nav,
                self.action_switch_panel,
                ("Tab",),
            ),
            B("back", "previous directory", nav, self.action_back, ("-",)),
            B(
                "dir-history",
                "directory history",
                nav,
                lambda: self.open_menu("dir-history"),
                ("H",),
            ),
            B(
                "chdir",
                "go to directory...",
                nav,
                self.action_chdir,
                ("g",),
            ),
            B(
                "sync-panels",
                "other panel to this directory",
                nav,
                self.action_sync_panels,
                ("=",),
            ),
            B(
                "swap-panels",
                "swap panels",
                nav,
                self.action_swap_panels,
                ("w",),
            ),
            B("reload", "reload panels", nav, self.action_reload, ("Ctrl-L",)),
            B(
                "tag",
                "tag file, move down",
                sel,
                self.action_tag,
                ("Space", "Insert"),
            ),
            B("tag-all", "tag all files", sel, self.action_tag_all, ("+",)),
            B("untag-all", "untag all", sel, self.action_untag_all, ("_",)),
            B(
                "invert-tags",
                "invert tags",
                sel,
                self.action_invert_tags,
                ("*",),
            ),
            B(
                "dir-size",
                "calculate directory sizes",
                sel,
                self.calc_selected_dir_sizes,
                ("i",),
            ),
            B("view", "view", files, self.action_view, ("F3",), "View"),
            B(
                "preview",
                "preview in the other panel",
                files,
                self.action_preview,
                ("v",),
            ),
            B("edit", "edit", files, self.action_edit, ("F4",), "Edit"),
            B("copy", "copy", files, self.action_copy, ("F5",), "Copy"),
            B("move", "move", files, self.action_move, ("F6",), "Move"),
            B(
                "mkdir",
                "make directory",
                files,
                self.action_mkdir,
                ("F7",),
                "Mkdir",
            ),
            B("delete", "delete", files, self.action_remove, ("F8",), "Delete"),
            B("rename", "rename", files, self.action_rename, ("Shift-F6",)),
            B(
                "touch",
                "create empty file",
                files,
                self.action_touch,
                ("Shift-F4",),
            ),
            B(
                "chmod",
                "change permissions",
                files,
                self.action_chmod,
                ("P",),
            ),
            B(
                "copy-path",
                "copy path to clipboard",
                files,
                self.action_copy_path,
                ("Y",),
            ),
            B(
                "copy-name",
                "copy file name to clipboard",
                files,
                self.action_copy_name,
                ("y",),
            ),
            B(
                "menu-bar",
                "menu bar",
                "Menus",
                self.action_menu_bar,
                ("F9",),
                "Menu",
            ),
            B(
                "user-menu",
                "user menu (xc.conf)",
                "Menus",
                lambda: self.open_menu("user"),
                ("F2",),
                "User",
            ),
            B(
                "command-menu",
                "file commands",
                "Menus",
                lambda: self.open_menu("command"),
                ("x",),
            ),
            B(
                "edit-menu",
                "edit/view with...",
                "Menus",
                lambda: self.open_menu("edit/view"),
                ("e",),
            ),
            B(
                "bookmarks",
                "bookmarks",
                "Menus",
                lambda: self.open_menu("bookmark"),
                ("b",),
            ),
            B("remotes", "remotes", "Menus", self.action_remotes, ("r",)),
            B(
                "sort-menu",
                "sort order",
                "Menus",
                lambda: self.open_menu("sort"),
                (",",),
            ),
            B(
                "quick-search",
                "quick search in panel",
                "Search",
                self.action_quick_search,
                ("/",),
            ),
            B(
                "filter",
                "filter panel by pattern",
                "Search",
                self.action_filter,
                ("f",),
            ),
            B(
                "clear-filter",
                "clear the panel filter",
                "Search",
                self.action_clear_filter,
                ("F",),
            ),
            B(
                "find-files",
                "find files",
                "Search",
                lambda: self.start_grep(False),
                ("s",),
            ),
            B(
                "grep",
                "find text in files",
                "Search",
                lambda: self.start_grep(True),
                ("S",),
            ),
            B(
                "shell",
                "command line (on terminal)",
                "Command line",
                lambda: self.start_cmd(1),
                (";",),
            ),
            B(
                "pager",
                "command line (output in less)",
                "Command line",
                lambda: self.start_cmd(2),
                (":",),
            ),
            B(
                "main-screen",
                "show command output",
                "Command line",
                self.show_main_screen,
                ("Ctrl-O",),
            ),
            B("processes", "processes", "Tools", self.action_processes, ("p",)),
            B(
                "path-viewer",
                "PATH directories",
                "Tools",
                self.action_path_viewer,
                ("o",),
            ),
            B(
                "env-viewer",
                "environment variables",
                "Tools",
                self.action_env_viewer,
                ("k",),
            ),
            B(
                "open-github",
                "open repository on GitHub",
                "Tools",
                self.action_open_github,
                ("R",),
            ),
            B(
                "edit-config",
                "edit ~/.xc/xc.conf",
                "Tools",
                self.action_edit_config,
            ),
            B(
                "toggle-hidden",
                "show/hide dot files",
                "Options",
                self.action_toggle_hidden,
                (".",),
            ),
            B(
                "toggle-modified",
                "show/hide the Modified column",
                "Options",
                self.action_toggle_modified,
                ("M",),
            ),
            B(
                "toggle-theme",
                "next color theme",
                "Options",
                self.action_toggle_theme,
                ("T",),
            ),
            B(
                "sort-name",
                "sort by name",
                "Options",
                lambda: self.action_sort("name"),
            ),
            B(
                "sort-ext",
                "sort by extension",
                "Options",
                lambda: self.action_sort("ext"),
            ),
            B(
                "sort-size",
                "sort by size",
                "Options",
                lambda: self.action_sort("size"),
            ),
            B(
                "sort-time",
                "sort by modified time",
                "Options",
                lambda: self.action_sort("time"),
            ),
            B(
                "sort-reverse",
                "reverse sort order",
                "Options",
                self.action_sort_reverse,
            ),
            B("help", "help", "Other", self.action_help, ("F1", "h"), "Help"),
            B("quit", "quit", "Other", self.action_quit, ("F10", "q"), "Quit"),
        ]
        self.actions = {b.name: b for b in acts}

    def valid_target(self, target: str) -> bool:
        if target in self.actions:
            return True
        kind, sep, arg = target.partition(":")
        return bool(sep and arg) and kind in ("menu", "cmd", "pager", "bg")

    def run_target(self, target: str) -> None:
        """Run an action name or a "menu:", "cmd:", "pager:" or "bg:"
        target (from xc.conf keys and menus)."""
        if target in self.actions:
            self.actions[target].func()
            return
        kind, _, arg = target.partition(":")
        if kind == "menu":
            self.open_menu(arg)
        elif kind == "cmd":
            self.action_run(arg, fire_and_forget=True)
        elif kind == "pager":
            self.action_run(arg)
        elif kind == "bg":
            self.action_run(arg, background=True)

    def apply_keys(self, conf: dict, errors: list[str]) -> None:
        """Build the key table from the defaults and xc.conf "keys"."""
        specs: dict[str, str] = {}  # display key name -> target
        for b in self.actions.values():
            for k in b.keys:
                specs[parse_key_name(k)[0]] = b.name
        user = conf.get("keys", {})
        if not isinstance(user, dict):
            errors.append("'keys' must be an object")
            user = {}
        for name, target in user.items():
            try:
                disp, _ = parse_key_name(name)
            except ValueError as e:
                errors.append(f"keys: {e}")
                continue
            if target is None or target == "":
                specs.pop(disp, None)
            elif isinstance(target, str) and self.valid_target(target):
                specs[disp] = target
            else:
                errors.append(f"keys: {name}: unknown action {target!r}")
        self.key_specs = specs
        self.keytab = {}
        for disp, target in specs.items():
            for code in parse_key_name(disp)[1]:
                self.keytab[code] = target

    def keys_for(self, target: str) -> list[str]:
        return [k for k, t in self.key_specs.items() if t == target]

    def refresh_config(self, force: bool = False) -> None:
        """(Re)load keys and menus when ~/.xc/xc.conf changed."""
        stamp = conf_stamp()
        if not force and stamp == self._conf_stamp:
            return
        self._conf_stamp = stamp
        errors: list[str] = []
        try:
            conf = read_conf()
        except OSError as e:
            if self.keytab:  # keep the last good configuration
                self.set_error(str(e))
                return
            errors.append(str(e).removeprefix("xc.conf: "))
            conf = {}
        self.apply_keys(conf, errors)
        self.build_menus(conf, errors)
        log.info(
            "config %s: %s, %d key bindings, %d errors",
            conf_path(),
            "loaded" if stamp else "none",
            len(self.keytab),
            len(errors),
        )
        if errors:
            more = f" (+{len(errors) - 1} more)" if len(errors) > 1 else ""
            self.set_error(f"xc.conf: {errors[0]}{more}")

    # -- Menus from actions and xc.conf --

    def action_item(
        self, key: str, name: str, label: str = "", checked: bool = False
    ) -> MenuItem:
        b = self.actions[name]
        text = label or b.label[:1].upper() + b.label[1:]
        return MenuItem(
            key, text, lambda: self.run_target(name), hint=name, checked=checked
        )

    @staticmethod
    def separator() -> MenuItem:
        return MenuItem("", "-", lambda: None)

    def default_bookmarks(self) -> list[MenuItem]:
        home = Path.home()
        candidates = [
            ("h", "home", home),
            ("d", "desktop", home / "Desktop"),
            ("w", "downloads", home / "Downloads"),
            ("o", "documents", home / "Documents"),
            ("g", "github", home / "github"),
            ("k", "work", home / "work"),
            ("b", "dropbox", home / "Dropbox"),
            ("t", "temp", Path(tempfile.gettempdir())),
            ("/", "root", Path("/")),
        ]
        items = [
            MenuItem(k, label, lambda p=str(path): self.go_to(p))
            for k, label, path in candidates
            if path.is_dir()
        ]
        if sys.platform == "darwin" and shutil.which("fork"):
            items.append(MenuItem("f", "fork", lambda: self.action_run("fork")))
        return items

    def go_to(self, path: str) -> None:
        self.panels[self.active].chdir(path)

    def conf_menu_items(
        self, items: object, where: str, errors: list[str]
    ) -> list[MenuItem]:
        """Menu items from xc.conf: {"key", "label"} plus one of "cmd"
        (with optional "pager"/"background"), "action", "menu" or "path";
        {"label": "-"} is a separator."""
        if not isinstance(items, list):
            errors.append(f"{where} must be a list")
            return []
        out: list[MenuItem] = []
        for n, it in enumerate(items, 1):
            if not isinstance(it, dict):
                errors.append(f"{where} #{n} must be an object")
                continue
            label = str(it.get("label", ""))
            key = it.get("key", "")
            if label == "-":
                out.append(self.separator())
                continue
            if not isinstance(key, str) or len(key) > 1:
                errors.append(f"{where} #{n}: 'key' must be one character")
                continue
            if "cmd" in it:
                cmd = str(it["cmd"])
                pager = bool(it.get("pager", False))
                bg = bool(it.get("background", False))
                out.append(
                    MenuItem(
                        key,
                        label or cmd,
                        lambda c=cmd, pg=pager, b=bg: self.action_run(
                            c, fire_and_forget=not pg, background=b
                        ),
                    )
                )
            elif "action" in it:
                target = str(it["action"])
                if not self.valid_target(target):
                    errors.append(f"{where} #{n}: unknown action {target!r}")
                    continue
                if target in self.actions and not label:
                    out.append(self.action_item(key, target))
                else:
                    out.append(
                        MenuItem(
                            key,
                            label or target,
                            lambda t=target: self.run_target(t),
                            hint=target if target in self.actions else "",
                        )
                    )
            elif "menu" in it:
                sub = str(it["menu"])
                out.append(
                    MenuItem(
                        key,
                        label or sub,
                        lambda m=sub: self.open_menu(m),
                        submenu=sub,
                    )
                )
            elif "path" in it:
                path = str(it["path"])
                out.append(
                    MenuItem(key, label or path, lambda p=path: self.go_to(p))
                )
            else:
                errors.append(
                    f"{where} #{n}: needs 'cmd', 'action', 'menu' or 'path'"
                )
        return out

    def build_menus(self, conf: dict, errors: list[str]) -> None:
        I = self.action_item
        sep = self.separator
        self.menus = {}
        self.add_menu(
            "command",
            [
                I("c", "copy", "Copy"),
                I("m", "move", "Move"),
                I("d", "delete", "Delete"),
                I("k", "mkdir", "Mkdir"),
                I("t", "touch", "Touch"),
                I("p", "chmod", "Chmod"),
                I("r", "rename", "Rename"),
                I("g", "chdir", "Chdir"),
            ],
        )
        edit = [
            ("e", "vi", "vi %F"),
            ("m", "mcedit", "mcedit %F"),
            ("v", "mcview", "mcview %F"),
            ("l", "less", "less %F"),
            ("j", "jq", "cat %F | jq ."),
            ("x", "xxd", "xxd -g 1 %F"),
        ]
        if sys.platform == "darwin":
            edit.append(("c", "cot", "cot %F"))
        self.add_menu(
            "edit/view",
            [
                MenuItem(k, label, lambda c=cmd: self.action_run(c))
                for k, label, cmd in edit
            ],
        )
        bookmarks = conf.get("bookmarks")
        if bookmarks is None:
            self.add_menu("bookmark", self.default_bookmarks())
        else:
            items = []
            if isinstance(bookmarks, list):
                for n, b in enumerate(bookmarks, 1):
                    if isinstance(b, dict) and "path" in b:
                        items.append(b)
                    else:
                        errors.append(f"bookmarks #{n} needs a 'path'")
            else:
                errors.append("'bookmarks' must be a list")
            self.add_menu(
                "bookmark", self.conf_menu_items(items, "bookmarks", errors)
            )
        self.add_menu(
            "file",
            [
                I("v", "view"),
                I("o", "preview"),
                I("e", "edit"),
                I("c", "copy"),
                I("m", "move"),
                I("r", "rename"),
                I("k", "mkdir"),
                I("t", "touch"),
                I("p", "chmod"),
                I("d", "delete"),
                sep(),
                I("y", "copy-path"),
                I("n", "copy-name"),
                I("u", "user-menu", "User menu"),
                sep(),
                I("q", "quit"),
            ],
        )
        self.add_menu(
            "go",
            [
                I("g", "chdir"),
                I("-", "back"),
                MenuItem(
                    "h",
                    "Directory history",
                    lambda: self.open_menu("dir-history"),
                    hint="dir-history",
                    submenu="dir-history",
                ),
                MenuItem(
                    "b",
                    "Bookmarks",
                    lambda: self.open_menu("bookmark"),
                    hint="bookmarks",
                    submenu="bookmark",
                ),
                I("r", "remotes"),
                sep(),
                I("=", "sync-panels"),
                I("w", "swap-panels"),
                I("l", "reload"),
            ],
        )
        self.add_menu(
            "search",
            [
                I("/", "quick-search"),
                I("f", "filter"),
                I("c", "clear-filter"),
                I("s", "find-files"),
                I("g", "grep"),
            ],
        )
        self.add_menu(
            "tools",
            [
                I("p", "processes"),
                I("o", "path-viewer"),
                I("k", "env-viewer"),
                I("i", "dir-size"),
                I("r", "open-github"),
                sep(),
                I("m", "main-screen"),
                I("c", "edit-config"),
            ],
        )
        self.add_menu("help", [I("k", "help", "Keys"), I("c", "edit-config")])
        menus = conf.get("menus", {})
        if not isinstance(menus, dict):
            errors.append("'menus' must be an object")
            menus = {}
        for name, items in menus.items():
            self.add_menu(
                name, self.conf_menu_items(items, f"menus.{name}", errors)
            )

    def dynamic_menu(self, name: str) -> list[MenuItem] | None:
        """Menus whose items depend on the current state."""
        p = self.panels[self.active]
        I = self.action_item
        if name in ("sort", "options"):
            items = [
                I("n", "sort-name", checked=p.sort_mode == "name"),
                I("e", "sort-ext", checked=p.sort_mode == "ext"),
                I("s", "sort-size", checked=p.sort_mode == "size"),
                I("t", "sort-time", checked=p.sort_mode == "time"),
                I("r", "sort-reverse", checked=p.sort_reverse),
            ]
            if name == "options":
                items += [
                    self.separator(),
                    I(
                        "h",
                        "toggle-hidden",
                        "Show dot files",
                        checked=p.show_hidden,
                    ),
                    I(
                        "m",
                        "toggle-modified",
                        "Hide Modified",
                        checked=p.hide_modified,
                    ),
                    I("c", "toggle-theme", f"Theme: {self.theme}"),
                ]
            return items
        if name == "dir-history":
            here = p.local_dir()
            dirs = [d for d in self.dir_history if d != here][:35]
            keys = "123456789abcdefghijklmnopqrstuvwxyz"
            return [
                MenuItem(
                    keys[i],
                    shorten_middle(shorten_home(d), 64),
                    lambda d=d: self.go_to(d),
                )
                for i, d in enumerate(dirs)
            ]
        return None

    def open_menu(self, name: str) -> None:
        items = self.dynamic_menu(name)
        if items is not None:
            if not items:
                self.show_info("directory history is empty")
                return
            self.add_menu(name, items)
        if name not in self.menus or not self.menus[name].items:
            if name == "user":
                self.set_error(
                    'no user menu: add "menus": {"user": [...]} to '
                    "~/.xc/xc.conf"
                )
            else:
                self.set_error(f"no menu {name!r}")
            return
        self.menu_selector(name)

    # Menu bar: (title, menu name). The first letter is the Alt hotkey.
    MENU_BAR = (
        ("File", "file"),
        ("Edit", "edit/view"),
        ("Go", "go"),
        ("Search", "search"),
        ("Tools", "tools"),
        ("Options", "options"),
        ("Help", "help"),
    )

    def menu_bar_positions(self) -> list[int]:
        xs, x = [], 2
        for title, _ in self.MENU_BAR:
            xs.append(x)
            x += len(title) + 2
        return xs

    def action_menu_bar(self) -> None:
        self.open_bar(max(self.last_bar, 0))

    def open_bar(self, i: int) -> None:
        i %= len(self.MENU_BAR)
        self.menu_active = ""
        self.menu_stack = []
        self.menu_bar = i
        self.last_bar = i
        x = self.menu_bar_positions()[i] - 1
        name = self.MENU_BAR[i][1]
        items = self.dynamic_menu(name)
        if items is not None:
            self.add_menu(name, items)
        self.menu_selector(name, anchor=(x, 1))

    # -- Simple actions --

    def action_switch_panel(self) -> None:
        self.active = 1 - self.active

    def action_reload(self) -> None:
        for p in self.panels:
            p.reload()
        self.scr.clearok(True)  # also repaint the whole terminal

    def action_tag(self) -> None:
        p = self.panels[self.active]
        f = p.selected_file()
        if f and f.name != "..":
            if f.name in p.tagged:
                del p.tagged[f.name]
            else:
                p.tagged[f.name] = True
            p.move_to(p.cursor + 1)

    def action_tag_all(self) -> None:
        p = self.panels[self.active]
        p.tagged = {f.name: True for f in p.files if f.name != ".."}

    def action_untag_all(self) -> None:
        self.panels[self.active].tagged = {}

    def action_invert_tags(self) -> None:
        p = self.panels[self.active]
        p.tagged = {
            f.name: True
            for f in p.files
            if f.name != ".." and not p.tagged.get(f.name)
        }

    def action_back(self) -> None:
        p = self.panels[self.active]
        if not p.prev_dir:
            self.show_info("no previous directory")
            return
        here = p.local_dir()
        old = p.prev_dir
        if p.chdir(old):
            # Put the cursor on the directory we came from if it is here.
            if os.path.dirname(here) == p.path:
                p.select_name(os.path.basename(here))

    def action_swap_panels(self) -> None:
        self.panels[0], self.panels[1] = self.panels[1], self.panels[0]

    def action_quick_search(self) -> None:
        self.search_mode = True
        self.search_query = []

    def start_cmd(self, mode: int) -> None:
        self.cmd_mode = mode

    def action_help(self) -> None:
        self.help_mode = True
        self.help_offset = 0

    def action_quit(self) -> None:
        self.do_save_state()
        raise SystemExit(0)

    def editor_cmd(self) -> str:
        cmd = conf_value("editor")
        if isinstance(cmd, str) and cmd.strip():
            return cmd
        env = os.environ.get("VISUAL") or os.environ.get("EDITOR")
        return f"{env} %F" if env else "vi %F"

    def viewer_cmd(self) -> str:
        cmd = conf_value("viewer")
        if isinstance(cmd, str) and cmd.strip():
            return cmd
        return "less %F"

    def action_view(self) -> None:
        p = self.panels[self.active]
        f = p.selected_file()
        if not f:
            return
        if f.is_dir() or p.is_dir_link(f):
            p.enter()
            return
        self.action_run(self.viewer_cmd(), fire_and_forget=True)

    def action_preview(self) -> None:
        """Preview the file under the cursor in the other panel, where it
        then follows the cursor; the same key closes it."""
        p = self.panels[self.active]
        other = self.panels[1 - self.active]
        f = p.selected_file()
        if not f:
            return
        shown = other.preview
        if shown and not shown.unloaded and shown.shows(p, f):
            other.preview = None
            return
        other.preview = self.load_preview(p, f)

    def stale_preview(self) -> bool:
        """True when the other panel's preview shows a different file than
        the one under the cursor (and nothing modal is open)."""
        p = self.panels[self.active]
        shown = self.panels[1 - self.active].preview
        f = p.selected_file()
        if not shown or p.preview or not f or shown.shows(p, f):
            return False
        return not (
            self.dlg_active
            or self.menu_active
            or self.cmd_mode
            or self.help_mode
            or self.proc_mode
            or self.path_mode
            or self.envv_mode
        )

    def follow_preview(self) -> None:
        """Load the file under the cursor into the open preview."""
        p = self.panels[self.active]
        f = p.selected_file()
        if f:
            self.panels[1 - self.active].preview = self.load_preview(
                p, f, follow=True
            )

    def load_preview(self, p: Panel, f: VFile, follow: bool = False) -> Preview:
        """Read a file for a preview. Directories, errors and large remote
        files (when following the cursor) give a preview with a note."""
        path = p.preview_path(f)

        def note(text: str, unloaded: bool = False) -> Preview:
            v = Preview(p.fs, path, f.name, text.encode(), False)
            v.hex = False
            v.note = True
            v.unloaded = unloaded
            v.file = f
            return v

        if f.is_dir() or p.is_dir_link(f):
            return note("Directory")
        local = isinstance(p.fs, (LocalFS, GrepFS))
        if follow and not local and f.size > PREVIEW_FOLLOW_LIMIT:
            keys = self.keys_for("preview")
            how = f": press {keys[0]} to load it" if keys else ""
            return note(f"Large file ({format_size(f.size)}){how}", True)
        try:
            data = self._read_preview(p, f, path)
        except OpCancelled:
            return note("Cancelled", True)
        except Exception as e:
            log.warning("preview %s %r failed", fs_name(p.fs), path, exc_info=e)
            return note(error_text(e))
        v = Preview(
            p.fs, path, f.name, data[:PREVIEW_LIMIT], len(data) > PREVIEW_LIMIT
        )
        v.file = f
        v.wrap = self.preview_wrap
        log.debug(
            "preview %s %r: %d bytes, %s",
            fs_name(p.fs),
            path,
            len(data),
            "hex" if v.hex else "text",
        )
        return v

    def _read_preview(self, p: Panel, f: VFile, path: str) -> bytes:
        """The start of a file, one byte over PREVIEW_LIMIT if longer."""
        local = path if isinstance(p.fs, LocalFS) else ""
        if isinstance(p.fs, GrepFS):
            local = p.fs.local_path(path)
        if local:
            # Opening a FIFO or a device could block.
            if not stat.S_ISREG(os.stat(local).st_mode):
                raise OSError(f'not a regular file:\n"{f.name}"')
            with open(local, "rb") as inp:
                return inp.read(PREVIEW_LIMIT + 1)
        try:
            with (
                self.transfer("Reading", f.name, f.size, delay_box=True),
                p.fs.read_file(path) as inp,
            ):
                return ProgressReader(inp).read(PREVIEW_LIMIT + 1)
        finally:
            self.end_transfer()

    def action_edit(self) -> None:
        f = self.panels[self.active].selected_file()
        if not f or f.is_dir():
            self.set_error("not a file")
            return
        self.action_run(self.editor_cmd(), fire_and_forget=True)

    def action_edit_config(self) -> None:
        path = conf_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(DEFAULT_CONF)
        cmd = self.editor_cmd()
        quoted = shell_quote(str(path))
        if "%F" in cmd:
            cmd = cmd.replace("%~F", str(path)).replace("%F", quoted)
        else:
            cmd = f"{cmd} {quoted}"
        self.run_shell_cmd(cmd, True)
        self.refresh_config(force=True)

    def _clip_names(self) -> list[str]:
        """The tagged names of the active panel, or the one under the
        cursor (never ..)."""
        p = self.panels[self.active]
        names = [f.name for f in p.files if p.tagged.get(f.name)]
        if not names:
            f = p.selected_file()
            names = [f.name] if f and f.name != ".." else []
        return names

    def _copy_items(self, items: list[str]) -> None:
        """Put one item, or several shell-quoted and space-separated, on
        the clipboard and show them, quoted, one per line."""
        text = (
            " ".join(quote_if_needed(x) for x in items)
            if len(items) > 1
            else items[0]
        )
        how = copy_to_clipboard(text)
        quoted = "\n".join(f'"{x}"' for x in items)
        self.show_info(f"copied ({how}):\n{quoted}")

    def action_copy_path(self) -> None:
        p = self.panels[self.active]
        names = self._clip_names()
        if names:
            self._copy_items([p.disk_path(n) or p.vfs_path(n) for n in names])

    def action_copy_name(self) -> None:
        names = self._clip_names()
        if names:
            self._copy_items(names)

    def action_toggle_hidden(self) -> None:
        p = self.panels[self.active]
        p.show_hidden = not p.show_hidden
        p.reload()
        self.show_info(
            "dot files shown" if p.show_hidden else "dot files hidden"
        )

    def action_toggle_modified(self) -> None:
        p = self.panels[self.active]
        p.hide_modified = not p.hide_modified

    def action_sort(self, mode: str) -> None:
        p = self.panels[self.active]
        p.sort_mode = mode
        p.resort()

    def action_sort_reverse(self) -> None:
        p = self.panels[self.active]
        p.sort_reverse = not p.sort_reverse
        p.resort()

    def action_filter(self) -> None:
        p = self.panels[self.active]

        def apply(pattern: str) -> None:
            p.filter = pattern.strip()
            p.reload()

        self.show_prompt("Filter (glob, empty shows all): ", p.filter, apply)

    def action_clear_filter(self) -> None:
        p = self.panels[self.active]
        if p.filter:
            log.info("filter cleared (was %r)", p.filter)
            p.filter = ""
            p.reload()

    def note_dir(self, path: str) -> None:
        hist = [d for d in self.dir_history if d != path]
        self.dir_history = ([path] + hist)[:50]

    # -- Menus --

    def add_menu(self, name: str, items: list[MenuItem]) -> None:
        self.menus[name] = Menu(name=name, items=items)

    def add_keymap(self, key: str, action: Callable[[], None]) -> None:
        self.keymaps[key] = action

    def menu_selector(
        self, name: str, anchor: tuple[int, int] | None = None
    ) -> None:
        """Open menu *name*: under the menu bar (anchor), as a cascade of an
        open menu, or as a popup at the cursor of the active panel."""
        if self.menu_active:
            self.menu_stack.append(
                MenuState(
                    name=self.menu_active,
                    cursor=self.menu_cursor,
                    offset=self.menu_offset,
                    anchor=self.menu_anchor,
                )
            )
            if anchor is None and self.menu_box:
                bx, by, _, _ = self.menu_box
                anchor = (bx + 3, by + 2 + self.menu_cursor - self.menu_offset)
        self.menu_active = name
        self.menu_cursor = 0
        self.menu_offset = 0
        self.menu_anchor = anchor
        self.menu_box = None
        self._menu_skip_separators(1)

    def menu(self, name: str) -> None:
        self.menu_selector(name)

    def pop_menu(self) -> None:
        if self.menu_stack:
            prev = self.menu_stack.pop()
            self.menu_active = prev.name
            self.menu_cursor = prev.cursor
            self.menu_offset = prev.offset
            self.menu_anchor = prev.anchor
            self.menu_box = None
        else:
            self.close_menus()

    def close_menus(self) -> None:
        self.menu_active = ""
        self.menu_stack = []
        self.menu_bar = -1
        self.menu_box = None

    def _menu_skip_separators(self, step: int) -> None:
        menu = self.menus.get(self.menu_active)
        if not menu or not menu.items:
            return
        n = len(menu.items)
        for _ in range(n):
            if menu.items[self.menu_cursor].label != "-":
                return
            self.menu_cursor = (self.menu_cursor + step) % n

    def exec_menu_item(self, item: MenuItem) -> None:
        if item.label == "-":
            return
        if item.submenu:
            items = self.dynamic_menu(item.submenu)
            if items is not None:
                if not items:
                    return
                self.add_menu(item.submenu, items)
            if item.submenu in self.menus:
                self.menu_selector(item.submenu)
                return
        log.info("menu %s: %s", self.menu_active, item.label)
        self.close_menus()
        item.action()

    # -- Prompt --

    def show_prompt(
        self,
        label: str,
        initial: str,
        action: Callable[[str], None],
    ) -> None:
        title = label.strip().rstrip(":").strip() or "Input"

        def run(vals: list[str]) -> None:
            action(vals[0])

        self.open_dialog(
            title=title,
            labels=[""],
            initials=[initial],
            buttons=["OK", "Cancel"],
            action=run,
            hist_keys=["prompt." + slugify(title)],
        )

    # -- Modal dialog --

    def open_dialog(
        self,
        title: str,
        labels: list[str],
        initials: list[str],
        buttons: list[str],
        action: Callable[[list[str]], None] | None,
        message: str = "",
        danger: bool = False,
        hist_keys: list[str] | None = None,
        checks: list[tuple[str, bool]] | None = None,
    ) -> None:
        """Open a modal dialog: message, input fields, checkboxes, buttons.

        *action* gets the field values followed by one value per checkbox
        ("x" when checked, "" otherwise).
        """
        log.debug("dialog open %r", title)
        self.dlg_checks = [[label, bool(on)] for label, on in (checks or [])]
        self.dlg_active = True
        self.dlg_title = title
        self.dlg_message = message
        self.dlg_labels = list(labels)
        self.dlg_fields = [list(s) for s in initials]
        self.dlg_cursors = [len(s) for s in self.dlg_fields]
        self.dlg_buttons = list(buttons)
        self.dlg_danger = danger
        self.dlg_action = action
        self.dlg_focus = 0  # first field, or first button if no fields
        if hist_keys is None:
            hist_keys = [""] * len(labels)
        # Pad/truncate so there is exactly one key per field.
        keys = list(hist_keys)[: len(labels)]
        keys += [""] * (len(labels) - len(keys))
        self.dlg_hist_keys = keys
        self.dlg_hist_idx = -1
        self.dlg_saved = []
        self.dlg_center = False

    def close_dialog(self) -> None:
        self.dlg_checks = []
        self.dlg_active = False
        self.dlg_action = None
        self.dlg_labels = []
        self.dlg_fields = []
        self.dlg_cursors = []
        self.dlg_buttons = []
        self.dlg_hist_keys = []
        self.dlg_hist_idx = -1
        self.dlg_saved = []

    def _dlg_on_button(self) -> bool:
        return self.dlg_focus >= len(self.dlg_labels) + len(self.dlg_checks)

    def _dlg_on_check(self) -> bool:
        nf = len(self.dlg_labels)
        return nf <= self.dlg_focus < nf + len(self.dlg_checks)

    def _dlg_field_hist_key(self) -> str:
        fi = self.dlg_focus
        if 0 <= fi < len(self.dlg_hist_keys):
            return self.dlg_hist_keys[fi]
        return ""

    def _dlg_confirm(self) -> None:
        action = self.dlg_action
        vals = ["".join(f) for f in self.dlg_fields]
        checks = ["x" if on else "" for _, on in self.dlg_checks]
        # Record each field's value into its own history before closing.
        for i, key in enumerate(self.dlg_hist_keys):
            if key and i < len(vals) and vals[i].strip():
                self.add_input_history(key, vals[i])
        log.info("dialog %r ok %s", self.dlg_title, vals + checks)
        self.close_dialog()
        if action:
            action(vals + checks)

    def _dlg_activate_button(self, bi: int) -> None:
        # Convention: the last button cancels; any other confirms.
        if bi == len(self.dlg_buttons) - 1:
            log.debug(
                "dialog %r closed (%s)", self.dlg_title, self.dlg_buttons[bi]
            )
            self.close_dialog()
        else:
            self._dlg_confirm()

    def _dlg_history_items(self) -> list[str]:
        key = self._dlg_field_hist_key()
        if not key:
            return []
        return self.input_history.get(key, [])[:8]

    def _dlg_history_open(self) -> bool:
        return self.dlg_hist_idx >= 0

    def _dlg_history_down(self) -> bool:
        """Down on a field: the first press opens the history list on the
        newest entry, later presses walk to older ones (items are
        newest-first). The selected entry is shown in the field. Returns
        False when the field has no history."""
        items = self._dlg_history_items()
        if not items:
            return False
        fi = self.dlg_focus
        if self.dlg_hist_idx < 0:
            self.dlg_saved = list(self.dlg_fields[fi])
            self.dlg_hist_idx = 0
        elif self.dlg_hist_idx < len(items) - 1:
            self.dlg_hist_idx += 1
        self.dlg_fields[fi] = list(items[self.dlg_hist_idx])
        self.dlg_cursors[fi] = len(self.dlg_fields[fi])
        return True

    def _dlg_history_up(self) -> None:
        """Up in the open list: toward newer entries; above the newest the
        list closes and the typed text comes back."""
        items = self._dlg_history_items()
        fi = self.dlg_focus
        if self.dlg_hist_idx > 0 and items:
            self.dlg_hist_idx -= 1
            self.dlg_fields[fi] = list(items[self.dlg_hist_idx])
            self.dlg_cursors[fi] = len(self.dlg_fields[fi])
        else:
            self._dlg_history_close(restore=True)

    def _dlg_history_close(self, restore: bool) -> None:
        if self.dlg_hist_idx >= 0 and restore:
            fi = self.dlg_focus
            self.dlg_fields[fi] = list(self.dlg_saved)
            self.dlg_cursors[fi] = len(self.dlg_fields[fi])
        self.dlg_hist_idx = -1

    def sync_choice(
        self,
        title: str,
        message: str,
        buttons: list[str],
        danger: bool = False,
    ) -> str:
        """Blocking button-only dialog usable in the middle of an operation.
        Returns the chosen button label, or "" on ESC."""
        self.open_dialog(
            title=title,
            labels=[],
            initials=[],
            buttons=buttons,
            action=None,
            message=message,
            danger=danger,
        )
        choice = ""
        self.scr.nodelay(False)
        while True:
            self.draw()
            self.scr.refresh()
            try:
                key = to_key(self.scr.get_wch())
            except curses.error:
                continue
            if key == 27:  # ESC
                break
            bi = self.dlg_focus  # no fields: focus is the button index
            if key in (curses.KEY_ENTER, 10, 13, ord(" ")):
                choice = self.dlg_buttons[bi]
                break
            if key in (curses.KEY_LEFT, curses.KEY_BTAB):
                self.dlg_focus = (bi - 1) % len(buttons)
            elif key in (curses.KEY_RIGHT, 9):  # Right / Tab
                self.dlg_focus = (bi + 1) % len(buttons)
            elif is_text(key):
                ch = chr(key).lower()
                for b in buttons:
                    if b and b[0].lower() == ch:
                        choice = b
                        break
                if choice:
                    break
        log.info("ask %r: %r", title, choice or "Esc")
        self.close_dialog()
        self.draw()
        self.scr.refresh()
        return choice

    # -- Overwrite confirmation --

    def _vfs_stat(self, fs: VFS | None, path: str) -> VFile | None:
        """Return a VFile for path, or None if it does not exist.
        fs=None or LocalFS stats directly; other VFS list the parent
        directory (cached per operation in _ow_dir_cache)."""
        if fs is None or isinstance(fs, LocalFS):
            try:
                st = os.lstat(path)
            except OSError:
                return None
            ft = FILE_TYPE_DIR if stat.S_ISDIR(st.st_mode) else FILE_TYPE_FILE
            return VFile(
                name=os.path.basename(path),
                size=st.st_size,
                file_type=ft,
                mod_time=st.st_mtime,
            )
        parent, _, name = path.rpartition("/")
        if not parent and path.startswith("/"):
            parent = "/"
        key = (id(fs), parent)
        listing = self._ow_dir_cache.get(key)
        if listing is None:
            try:
                # The root of a remote VFS is "", not "/".
                listing = {f.name: f for f in fs.read_dir(parent)}
            except Exception:
                listing = {}
            self._ow_dir_cache[key] = listing
        return listing.get(name)

    def _vfs_is_dir(self, panel: "Panel", path: str) -> bool:
        """True if path is an existing directory on a non-local panel's
        VFS (its root, the panel's own directory, or a listed dir)."""
        if path == "" or path == panel.path.rstrip("/"):
            return True
        f = self._vfs_stat(panel.fs, path)
        return f is not None and f.is_dir()

    def _ask_overwrite(
        self,
        dst_path: str,
        new_info: VFile | None,
        existing_info: VFile | None,
        buttons: list[str] | None = None,
    ) -> str:
        """Show the file-exists dialog; returns the chosen button,
        lowercased ("cancel" on ESC)."""

        def fmt(label: str, fi: VFile | None) -> str:
            if fi is None:
                return f"{label}  ?"
            size = "<DIR>" if fi.is_dir() else f"{fi.size:,}"
            if fi.mod_time:
                dt = datetime.fromtimestamp(fi.mod_time).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            else:
                dt = "?"
            return f"{label}  {size:>15}  {dt}"

        name = os.path.basename(dst_path.rstrip("/")) or dst_path
        msg = "\n".join(
            [
                "Target already exists:",
                quote_name(name),
                "",
                fmt("new:     ", new_info),
                fmt("existing:", existing_info),
            ]
        )
        if buttons is None:
            buttons = ["Overwrite", "Skip", "All", "Cancel"]
        choice = self.sync_choice("Overwrite", msg, buttons, danger=True)
        return choice.lower() if choice else "cancel"

    def _confirm_overwrite(
        self,
        src_fs: VFS,
        src_path: str,
        dst_fs: VFS,
        dst_path: str,
    ) -> bool:
        """If the copy target exists, ask the user. Returns True to
        proceed; on Skip returns False; on Cancel/ESC also sets
        op_cancelled to abort the remaining operation."""
        if self.overwrite_all:
            return True
        existing = self._vfs_stat(dst_fs, dst_path)
        if existing is None:
            return True
        new = self._vfs_stat(src_fs, src_path)
        choice = self._ask_overwrite(dst_path, new, existing)
        if choice in ("all", "overwrite"):
            log.info("overwrite %s? %s", dst_path, choice)
        if choice == "all":
            self.overwrite_all = True
            return True
        if choice == "overwrite":
            return True
        log.info("overwrite %s? %s", dst_path, choice or "cancel")
        if choice != "skip":  # cancel / ESC
            self.op_cancelled = True
        return False

    # -- Error --

    # Messages are shown in a modal box with an OK button: red for errors,
    # the regular dialog colors for information. They are queued and shown
    # together before the next redraw, so a group operation that fails on
    # many files gives one box. err_msg keeps the last one (tests, log).
    messages: tuple[tuple[str, bool], ...] = ()
    hint = ""  # transient key hint on the bottom line (Ctrl-C)

    def set_error(self, msg: str) -> None:
        self.notify(msg, error=True)

    def show_info(self, msg: str) -> None:
        self.notify(msg, error=False)

    def notify(self, msg: str, error: bool) -> None:
        self.err_msg = msg
        if not msg:
            return
        exc = sys.exc_info()[1]
        log.log(
            logging.ERROR if error else logging.INFO,
            "status %s: %s",
            "error" if error else "info",
            msg,
            # The traceback of the exception being handled, if any.
            exc_info=(
                exc
                if error and exc and not isinstance(exc, OpCancelled)
                else None
            ),
        )
        self.messages = (*self.messages, (msg, error))

    def flush_messages(self) -> None:
        """Open the queued messages as one message box (unless a dialog
        is already open; then they wait for it to close)."""
        if not self.messages or self.dlg_active:
            return
        queued, self.messages = self.messages, ()
        error = any(e for _, e in queued)
        texts: list[str] = []
        for text, _ in queued:
            if text not in texts:
                texts.append(text)
        more = len(texts) - 8
        h, w = self.scr.getmaxyx()
        width = max(20, min(72, w - 14))
        lines: list[str] = []
        for text in texts[:8]:
            for part in text.split("\n"):
                # break_on_hyphens=False: wrap paths at width, not at "-"
                lines += textwrap.wrap(part, width, break_on_hyphens=False) or [
                    ""
                ]
        if more > 0:
            lines.append(f"... and {more} more")
        self.open_dialog(
            title="Error" if error else "Information",
            labels=[],
            initials=[],
            buttons=["OK"],
            action=None,
            message="\n".join(lines),
            danger=error,
        )
        self.dlg_center = True

    def show_progress(self, msg: str) -> None:
        """Refresh the status line before a blocking operation."""
        h, w = self.scr.getmaxyx()
        self.draw_string(0, h - 2, " " + msg, w, curses.color_pair(CP_STATUS))
        self.scr.refresh()

    def progress(self, msg: str) -> bool:
        """Show progress and check for ESC between group operation steps."""
        self.progress_info = ProgressInfo(
            title=self.op_title or "Working", text=msg
        )
        self.draw()
        self.scr.refresh()
        return self.poll_cancel()

    @contextlib.contextmanager
    def transfer(
        self, verb: str, name: str, total: int = 0, delay_box: bool = False
    ):
        """Show a progress box for one file transfer while the body runs.

        Streams wrapped in ProgressReader/ProgressWriter report positions;
        ESC or Ctrl-C raises OpCancelled out of the transfer (callers
        catch it), and sets op_cancelled so a group operation stops.
        """
        info = ProgressInfo(
            title=self.op_title or verb,
            text=f"{verb} {name}",
            total=max(total, 0),
        )
        start = time.monotonic()
        # delay_box: no box (and no key polling) for a short transfer
        last = [start if delay_box else 0.0]

        def hook(pos: int | None) -> None:
            nonlocal start
            if pos is not None:
                if pos < info.done:  # a new pass (e.g. upload after read)
                    start = time.monotonic()
                info.done = pos
            now = time.monotonic()
            if now - last[0] < 0.1:
                return
            last[0] = now
            elapsed = now - start
            info.rate = info.done / elapsed if elapsed > 0.5 else 0.0
            self.progress_info = info
            self.draw()
            self.scr.refresh()
            if self.poll_cancel():
                raise OpCancelled()

        _transfer_hooks.append(hook)
        began = time.monotonic()
        outcome = "ok"
        log.debug("%s %s: start, size %d", verb, name, total)
        try:
            hook(0)
            yield info
        except OpCancelled:
            outcome = "cancelled"
            raise
        except BaseException as e:
            outcome = f"failed: {e}"
            raise
        finally:
            _transfer_hooks.pop()
            secs = time.monotonic() - began
            log.info(
                "%s %s: %s, %d of %d bytes in %.2fs (%s/s)",
                verb,
                name,
                outcome,
                info.done,
                total,
                secs,
                format_size(int(info.done / secs)) if secs > 0 else "-",
            )

    def end_progress(self) -> None:
        self.progress_info = None
        self.op_title = ""

    def end_transfer(self) -> None:
        """Finish a single transfer outside a group operation."""
        self.op_cancelled = False
        self.end_progress()

    def poll_cancel(self) -> bool:
        """Non-blocking check for ESC or Ctrl-C to cancel a long op."""
        if self.op_cancelled:
            return True
        self.scr.nodelay(True)
        try:
            while True:
                k = self.scr.getch()
                if k == -1:
                    break
                if k in (27, 3):  # ESC, Ctrl-C (raw mode: no SIGINT)
                    self.op_cancelled = True
                    break
        except curses.error:
            pass
        finally:
            self.scr.nodelay(False)
        return self.op_cancelled

    def finish_op(self) -> None:
        """Report the outcome of a finished group operation."""
        self.end_progress()
        if self.op_cancelled:
            self.show_info("cancelled")
        self.op_cancelled = False

    # -- State --

    def do_save_state(self) -> None:
        places = [p.saved_place() for p in self.panels]
        st = AppState(
            panels=[pl[0] for pl in places],
            active=self.active,
            input_history=self.input_history,
            cmd_history=self.cmd_history,
            cursors=[pl[1] for pl in places],
            offsets=[pl[2] for pl in places],
            theme=self.theme,
            sort=[[p.sort_mode, p.sort_reverse] for p in self.panels],
            show_hidden=[p.show_hidden for p in self.panels],
            hide_modified=[p.hide_modified for p in self.panels],
            dir_history=self.dir_history,
        )
        save_state(st)

    def action_toggle_theme(self) -> None:
        i = THEMES.index(self.theme) if self.theme in THEMES else -1
        self.theme = THEMES[(i + 1) % len(THEMES)]
        init_colors(self.theme)
        self.scr.clear()
        self.show_info(f"theme: {self.theme}")

    # -- Macro expansion --

    def expand_macro(
        self, cmd: str, local_path: str | None = None
    ) -> tuple[str, bool]:
        """Expand %-macros; returns (command, background).

        *local_path* stands in for %F/%X (a temp copy of a remote file).
        """
        p = self.panels[self.active]
        f = p.selected_file()
        if f is not None and f.name == "..":
            f = None
        background = False
        result: list[str] = []
        runes = list(cmd)
        i = 0
        while i < len(runes):
            if runes[i] != "%" or i + 1 >= len(runes):
                result.append(runes[i])
                i += 1
                continue
            i += 1
            no_quote = False
            if runes[i] == "~" and i + 1 < len(runes):
                no_quote = True
                i += 1
            ch = runes[i]
            i += 1
            val = ""
            if ch == "&":
                background = True
                continue
            elif ch == "%":
                result.append("%")
                continue
            elif ch == "f":
                val = f.name if f else ""
            elif ch == "F":
                if local_path is not None:
                    val = local_path
                else:
                    val = p.disk_path(f.name) if f else ""
            elif ch == "x":
                val = f.base_name() if f else ""
            elif ch == "X":
                full = local_path
                if full is None:
                    full = p.disk_path(f.name) if f else ""
                if full:
                    val, _ = os.path.splitext(full)
            elif ch in "mM":
                if ch == "m":
                    vals = [ff.name for ff in p.files if p.tagged.get(ff.name)]
                else:
                    vals = [
                        p.disk_path(ff.name)
                        for ff in p.files
                        if p.tagged.get(ff.name) and p.disk_path(ff.name)
                    ]
                if not no_quote:
                    vals = [shell_quote(v) for v in vals]
                result.append(" ".join(vals))
                continue
            elif ch == "d":
                val = os.path.basename(p.path)
            elif ch == "D":
                val = p.path
            else:
                result.append("%")
                result.append(ch)
                continue
            result.append(val if no_quote else shell_quote(val))
        return "".join(result), background

    # -- Grep --

    def start_grep(self, with_grep: bool) -> None:
        """Open the find files (s) / find text (S) dialog."""
        p = self.panels[self.active]
        if p.stack or not isinstance(p.fs, LocalFS):
            self.set_error("search works only on local filesystem")
            return
        o = self.grep_opts
        checks = []
        if with_grep:
            checks += [
                ("case", "Case sensitive"),
                ("regex", "Regular expression"),
            ]
        checks.append(("hidden", "Hidden files and folders"))
        if shutil.which("rg"):
            checks.append(("gitignore", "Skip .gitignore'd files"))
        labels = ["File name:"] + (["Text:"] if with_grep else [])
        initials = [self.input_history.get("search.pattern", ["*"])[0]]
        hist = ["search.pattern"]
        if with_grep:
            initials.append("")
            hist.append("search.text")

        def run(vals: list[str]) -> None:
            nf = len(labels)
            for (key, _), v in zip(checks, vals[nf:]):
                o[key] = bool(v)
            self.exec_grep(
                vals[0].strip(),
                vals[1] if with_grep else "",
                case=o["case"],
                regex=o["regex"],
                hidden=o["hidden"],
                gitignore=o["gitignore"] and bool(shutil.which("rg")),
            )

        self.open_dialog(
            title="Find text in files" if with_grep else "Find files",
            labels=labels,
            initials=initials,
            buttons=["Find", "Cancel"],
            action=run,
            hist_keys=hist,
            checks=[(label, o[key]) for key, label in checks],
        )
        if with_grep:
            self.dlg_focus = 1  # straight to the text

    def search_ticker(self, frame: int, found: int) -> bool:
        """Spinner on the message line; True when ESC/Ctrl-C was pressed."""
        spinner = r"|/-\\"
        h, w = self.scr.getmaxyx()
        attr = curses.color_pair(CP_CMDLINE)
        ch = spinner[frame % len(spinner)]
        self.draw_string(
            0, h - 2, f" searching {ch}  {found} found  (ESC to stop)", w, attr
        )
        self.scr.refresh()
        return self.poll_cancel()

    def _grep_rg(
        self,
        base_dir: str,
        file_pat: str,
        text: str,
        case: bool,
        regex: bool,
        hidden: bool,
        gitignore: bool,
    ) -> Iterator[str | None]:
        """Relative paths from ripgrep; yields None while waiting so the
        caller can update the spinner and check for ESC."""
        cmd = ["rg", "--null", "--no-messages"]
        if text:
            cmd += ["-l", "-s" if case else "-i"]
            if not regex:
                cmd.append("-F")
        else:
            cmd.append("--files")
        if hidden:
            cmd += ["--hidden", "-g", "!.git"]
        if not gitignore:
            cmd.append("--no-ignore")
        if file_pat and file_pat != "*":
            cmd += ["-g", file_pat]
        if text:
            cmd += ["-e", text]
        proc = subprocess.Popen(
            cmd,
            cwd=base_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        pending = b""
        try:
            while True:
                r, _, _ = select.select([fd], [], [], 0.1)
                if not r:
                    yield None
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                pending += chunk
                *done, pending = pending.split(b"\0")
                for path in done:
                    name = os.fsdecode(path)
                    yield name[2:] if name.startswith("./") else name
                yield None
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def _grep_python(
        self,
        base_dir: str,
        file_pat: str,
        text: str,
        case: bool,
        regex: bool,
        hidden: bool,
    ) -> Iterator[str | None]:
        """Pure Python search (no ripgrep). Skips binary files."""
        if text and regex:
            rx = re.compile(text.encode(), 0 if case else re.IGNORECASE)
            match = lambda data: rx.search(data) is not None  # noqa: E731
        elif text and case:
            needle = text.encode()
            match = lambda data: needle in data  # noqa: E731
        elif text:
            needle_l = text.lower()
            match = (
                lambda data: needle_l
                in data.decode("utf-8", errors="ignore").lower()  # noqa: E731
            )
        last = 0.0
        for dirpath, dirnames, filenames in os.walk(base_dir):
            if not hidden:
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            now = time.monotonic()
            if now - last >= 0.1:
                last = now
                yield None
            for name in filenames:
                if not hidden and name.startswith("."):
                    continue
                if file_pat and not fnmatch.fnmatch(name, file_pat):
                    continue
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, base_dir)
                if not text:
                    yield rel
                    continue
                try:
                    with open(full, "rb") as f:
                        data = f.read()
                except OSError:
                    continue
                if b"\x00" in data[:8192]:
                    continue  # skip binary
                if match(data):
                    yield rel

    def exec_grep(
        self,
        file_pat: str,
        search_str: str,
        case: bool = True,
        regex: bool = False,
        hidden: bool = False,
        gitignore: bool = False,
    ) -> None:
        p = self.panels[self.active]
        base_dir = p.path
        if search_str and regex:
            try:
                re.compile(search_str)
            except re.error as e:
                self.set_error(f"bad regular expression: {e}")
                return

        gfs = GrepFS()
        gfs.base_dir = base_dir
        p.stack.append(
            VFSEntry(
                fs=p.fs,
                path=p.path,
                cursor=p.cursor,
                offset=p.offset,
                entry_path=base_dir,
            )
        )
        p.fs = gfs
        p.path = ""
        p.cursor = 0
        p.offset = 0
        p.tagged = {}
        p.files = [VFile(name="..", file_type=FILE_TYPE_DIR)]

        backend = "rg" if shutil.which("rg") else "python"
        log.info(
            "search in %s files=%r text=%r case=%s regex=%s hidden=%s "
            "gitignore=%s backend=%s",
            base_dir,
            file_pat,
            search_str,
            case,
            regex,
            hidden,
            gitignore,
            backend,
        )
        began = time.monotonic()
        if backend == "rg":
            results = self._grep_rg(
                base_dir, file_pat, search_str, case, regex, hidden, gitignore
            )
        else:
            results = self._grep_python(
                base_dir, file_pat, search_str, case, regex, hidden
            )
        frame = 0
        last_spin = 0.0
        cancelled = False
        self.op_cancelled = False
        try:
            for rel in results:
                if rel is not None:
                    gfs.add_path(rel)
                now = time.monotonic()
                if now - last_spin >= 0.1:
                    p.files = [
                        VFile(name="..", file_type=FILE_TYPE_DIR)
                    ] + gfs.results
                    self.draw()
                    if self.search_ticker(frame, len(gfs.results)):
                        cancelled = True
                        break
                    frame += 1
                    last_spin = now
        except Exception as e:
            self.set_error(error_text(e))
        finally:
            close = getattr(results, "close", None)
            if close:
                close()
            self.op_cancelled = False

        gfs.results.sort(key=lambda f: f.name)
        log.info(
            "search done: %d matches%s in %.2fs",
            len(gfs.results),
            ", stopped" if cancelled else "",
            time.monotonic() - began,
        )
        p.load_dir()

        if not gfs.results:
            gfs.release()
            prev = p.stack.pop()
            p.fs = prev.fs
            p.path = prev.path
            p.cursor = prev.cursor
            p.offset = prev.offset
            p.load_dir()
            self.show_info("no matches found")
        elif cancelled:
            self.show_info(f"search stopped, {len(gfs.results)} matches")
        else:
            self.show_info(f"{len(gfs.results)} matches")

    # -- Actions --

    def start_copy_or_move(self, is_move: bool) -> None:
        p = self.panels[self.active]
        other = self.panels[1 - self.active]
        verb = "Move" if is_move else "Copy"
        if p.tagged:
            names = [f.name for f in p.files if p.tagged.get(f.name)]
            self.open_dialog(
                title=verb,
                message=f"{verb} {len(names)} tagged files to:",
                labels=["to:"],
                initials=[other.path],
                buttons=[verb, "Cancel"],
                action=lambda vals: self._exec_copy_move(
                    is_move, None, names, vals[0]
                ),
                hist_keys=["copy.dst"],
            )
        else:
            f = p.selected_file()
            if f and f.name != "..":
                self.open_dialog(
                    title=verb,
                    labels=["from:", "to:"],
                    initials=[f.name, other.path],
                    buttons=[verb, "Cancel"],
                    action=lambda vals: self._exec_copy_move(
                        is_move, vals[0], None, vals[1]
                    ),
                    hist_keys=["copy.src", "copy.dst"],
                )

    def _exec_copy_move(
        self,
        is_move: bool,
        src: str | None,
        names: list[str] | None,
        dest: str,
    ) -> None:
        self.op_cancelled = False
        self.overwrite_all = False
        self._ow_dir_cache = {}
        self._moving = is_move
        self._native_moved: set[str] = set()
        self.op_title = "Move" if is_move else "Copy"
        copied: list[str] = []
        src_fs = self.panels[self.active].fs
        dst_fs = self.panels[1 - self.active].fs
        began = time.monotonic()
        log.info(
            "%s %s (%s) -> %r (%s)",
            self.op_title.lower(),
            names if names is not None else [src],
            fs_name(src_fs),
            dest,
            fs_name(dst_fs),
        )
        try:
            if names is not None:
                copied = self._copy_tagged(names, dest)
                # Only delete sources that were fully copied (nothing
                # skipped or failed inside them).
                if is_move and not self.op_cancelled:
                    for name in copied:
                        if self.op_cancelled:
                            break
                        if name not in self._native_moved:
                            self.do_delete(name)
            else:
                ok = self.do_copy(src or "", dest)
                if ok:
                    copied = [src or ""]
                if (
                    is_move
                    and ok
                    and not self.op_cancelled
                    and src not in self._native_moved
                ):
                    self.do_delete(src or "")
        finally:
            # Reload once at the end: listing a remote per file is slow.
            for panel in self.panels:
                panel.reload()
            # Like mc: files that were copied are untagged.
            src_panel = self.panels[self.active]
            for name in copied:
                src_panel.tagged.pop(name, None)
            total = len(names) if names is not None else 1
            log.info(
                "%s done: %d of %d copied%s in %.2fs",
                self.op_title.lower(),
                len(copied),
                total,
                ", cancelled" if self.op_cancelled else "",
                time.monotonic() - began,
            )
            self.finish_op()
            self._moving = False

    def do_copy(self, src: str, dest: str) -> bool:
        """Copy src to dest; returns True if fully copied (safe for a
        move to delete the source)."""
        src_panel = self.panels[self.active]
        dst_panel = self.panels[1 - self.active]
        src_path = vfs_join(src_panel.fs, src_panel.path, src)
        if isinstance(dst_panel.fs, LocalFS):
            if not dest:
                self.set_error("enter a destination path or filename")
                return False
            if isinstance(src_panel.fs, LocalFS):
                dest = os.path.join(src_panel.path, dest)
        if dest.endswith("/"):
            dest += os.path.basename(src)
        elif isinstance(dst_panel.fs, LocalFS):
            if os.path.isdir(dest):
                dest = os.path.join(dest, os.path.basename(src))
        elif self._vfs_is_dir(dst_panel, dest):
            # Copy into an existing remote directory, keeping the name.
            dest = vfs_join(dst_panel.fs, dest, os.path.basename(src))
        if isinstance(src_panel.fs, LocalFS) and isinstance(
            dst_panel.fs, LocalFS
        ):
            try:
                if same_local_entry(src_path, dest):
                    raise OSError("source and destination are the same file")
                if os.path.isdir(src_path) and not os.path.islink(src_path):
                    source_real = os.path.realpath(src_path)
                    if (
                        os.path.commonpath(
                            [source_real, os.path.realpath(dest)]
                        )
                        == source_real
                    ):
                        raise OSError("cannot copy a directory into itself")
                if getattr(self, "_moving", False):
                    # Keep directory-merge semantics when the target exists.
                    merge = os.path.isdir(src_path) and os.path.isdir(dest)
                    if not merge:
                        if self.progress(
                            "Moving " + os.path.basename(src_path)
                        ):
                            return False
                        if not self._confirm_overwrite(
                            src_panel.fs, src_path, dst_panel.fs, dest
                        ):
                            return False
                        try:
                            os.rename(src_path, dest)
                        except OSError as e:
                            if e.errno != errno.EXDEV:
                                raise
                        else:
                            self._native_moved.add(src)
                            return True
            except Exception as e:
                self.set_error(error_text(e))
                return False
        is_dir = (
            os.path.isdir(src_path) and not os.path.islink(src_path)
            if isinstance(src_panel.fs, LocalFS)
            else False
        )
        size = 0
        for f in src_panel.files:
            if f.name == src:
                is_dir = f.is_dir()
                size = f.size
                break
        if is_dir:
            ok = self._copy_dir(src_panel.fs, src_path, dst_panel.fs, dest)
        else:
            ok = self._copy_file(
                src_panel.fs, src_path, dst_panel.fs, dest, size
            )
        if (
            ok
            and getattr(self, "_moving", False)
            and isinstance(src_panel.fs, LocalFS)
            and not isinstance(dst_panel.fs, LocalFS)
        ):
            self.set_error(
                "Contents copied; source retained because this destination "
                "cannot preserve all native metadata. Use a TAR archive."
            )
            ok = False
        return ok

    def _copy_file(
        self,
        src_fs: VFS,
        src_path: str,
        dst_fs: VFS,
        dst_path: str,
        size: int = 0,
    ) -> bool:
        if self.progress("Copying " + os.path.basename(src_path)):
            return False
        if not self._confirm_overwrite(src_fs, src_path, dst_fs, dst_path):
            return False
        log.info("copy file from=%s to=%s", src_path, dst_path)
        staging = None
        try:
            metadata = src_fs.get_metadata(src_path)
            local_src = src_fs.local_path(src_path)
            if local_src is not None and isinstance(dst_fs, LocalFS):
                if same_local_entry(local_src, dst_path):
                    raise OSError("source and destination are the same file")
            target = dst_path
            if isinstance(dst_fs, LocalFS):
                fd, staging = tempfile.mkstemp(
                    prefix=".xc-copy-",
                    dir=os.path.dirname(os.path.abspath(dst_path)),
                )
                os.close(fd)
                target = staging
            if metadata.link_target is not None:
                if staging is not None:
                    os.unlink(staging)
                dst_fs.write_symlink(target, metadata.link_target)
            else:
                if not size and local_src is not None:
                    with contextlib.suppress(OSError):
                        size = os.path.getsize(local_src)
                with (
                    self.transfer("Copying", os.path.basename(src_path), size),
                    src_fs.read_file(src_path) as inp,
                ):
                    dst_fs.write_file(target, ProgressReader(inp))
            if local_src is not None and isinstance(dst_fs, LocalFS):
                copy_local_metadata(
                    local_src, target, metadata, copy_flags=False
                )
            else:
                dst_fs.set_metadata(target, metadata)
            if staging is not None:
                os.replace(staging, dst_path)
                staging = None
                # Restrictive ACLs and flags can prevent renaming staging.
                if local_src is not None and sys.platform == "darwin":
                    copy_macos_metadata(local_src, dst_path, 1 << 0)
                if local_src is not None and hasattr(os, "chflags"):
                    os.chflags(
                        dst_path,
                        os.lstat(local_src).st_flags,
                        follow_symlinks=False,
                    )
        except OpCancelled:
            self.op_cancelled = True
            return False
        except Exception as e:
            self.set_error(error_text(e))
            return False
        finally:
            if staging is not None and os.path.lexists(staging):
                try:
                    os.unlink(staging)
                except OSError as e:
                    self.set_error(
                        f'copy cleanup failed for\n"{staging}":\n{e}'
                    )
        return True

    def _copy_dir(
        self,
        src_fs: VFS,
        src_path: str,
        dst_fs: VFS,
        dst_path: str,
    ) -> bool:
        if self.poll_cancel():
            return False
        log.info("copy dir from=%s to=%s", src_path, dst_path)
        try:
            metadata = src_fs.get_metadata(src_path)
            if isinstance(dst_fs, LocalFS) and os.path.islink(dst_path):
                raise OSError(
                    f"cannot copy a directory over a symlink: {dst_path}"
                )
            if isinstance(dst_fs, LocalFS):
                os.makedirs(dst_path, mode=0o700, exist_ok=True)
            else:
                dst_fs.mkdir_all(dst_path)
        except Exception as e:
            self.set_error(error_text(e))
            return False
        try:
            files = src_fs.read_dir(src_path)
        except Exception as e:
            self.set_error(error_text(e))
            return False
        ok = True
        for f in files:
            if self.op_cancelled:
                return False
            child_src = vfs_join(src_fs, src_path, f.name)
            child_dst = vfs_join(dst_fs, dst_path, f.name)
            if f.is_dir():
                ok &= self._copy_dir(src_fs, child_src, dst_fs, child_dst)
            else:
                ok &= self._copy_file(
                    src_fs, child_src, dst_fs, child_dst, f.size
                )
        try:
            local_src = src_fs.local_path(src_path)
            if local_src is not None and isinstance(dst_fs, LocalFS):
                copy_local_metadata(local_src, dst_path, metadata)
            else:
                dst_fs.set_metadata(dst_path, metadata)
        except Exception as e:
            self.set_error(error_text(e))
            ok = False
        return ok

    def _copy_tagged(self, names: list[str], dest: str) -> list[str]:
        """Copy tagged names to dest; returns the names that were fully
        copied (safe for a move to delete)."""
        src_panel = self.panels[self.active]
        dst_panel = self.panels[1 - self.active]
        src_fs = src_panel.fs
        # Prefetch regular TAR/7z/RAR members in one pass, then use the same copy
        # and metadata path as individual files (including links/directories).
        batched = isinstance(src_fs, (TarFS, SevenZipFS))
        if batched and len(names) > 1:
            if self.progress("Reading selected archive files..."):
                return []
            paths = set()
            for name in names:
                prefix = vfs_join(src_fs, src_panel.path, name)
                paths.update(
                    path
                    for path in src_fs.file_paths()
                    if path == prefix or path.startswith(prefix + "/")
                )
            try:
                src_fs._batch_data = src_fs.read_files(paths)
            except Exception as e:
                self.set_error(error_text(e))
                return []
        copied: list[str] = []
        try:
            for name in names:
                if self.op_cancelled:
                    break
                if self.do_copy(name, dest):
                    copied.append(name)
            return copied
        finally:
            if batched:
                src_fs._batch_data = {}

    def do_delete(self, name: str) -> None:
        p = self.panels[self.active]
        dp = p.disk_path(name)
        if not dp:
            self.set_error("delete not supported in virtual FS")
            return
        if not os.path.lexists(dp):
            return  # A native move already removed this directory entry.
        if self.progress("Deleting " + name):
            return
        log.info("delete path=%s", dp)
        try:
            if os.path.isdir(dp) and not os.path.islink(dp):
                shutil.rmtree(dp)
            else:
                os.remove(dp)
        except Exception as e:
            self.set_error(error_text(e))
            return
        p.reload()

    def action_copy(self) -> None:
        self.start_copy_or_move(False)

    def action_move(self) -> None:
        self.start_copy_or_move(True)

    def action_remove(self) -> None:
        p = self.panels[self.active]
        if p.tagged:
            names = [f.name for f in p.files if p.tagged.get(f.name)]
            self.open_dialog(
                title="Delete",
                message=f"Delete {len(names)} tagged files?",
                labels=[],
                initials=[],
                buttons=["Delete", "Cancel"],
                action=lambda vals: self._do_remove(names),
                danger=True,
            )
        else:
            f = p.selected_file()
            if f and f.name != "..":
                name = f.name
                kind = "directory" if f.is_dir() else "file"
                self.open_dialog(
                    title="Delete",
                    message=f"Delete {kind}\n{quote_name(name)}?",
                    labels=[],
                    initials=[],
                    buttons=["Delete", "Cancel"],
                    action=lambda vals, n=name: self._do_remove([n]),
                    danger=True,
                )
                self.dlg_center = True

    def _do_remove(self, names: list[str]) -> None:
        self.op_cancelled = False
        self.op_title = "Delete"
        log.info("delete %s", names)
        for n in names:
            if self.op_cancelled:
                log.info("delete cancelled before %s", n)
                break
            self.do_delete(n)
        self.finish_op()

    def action_mkdir(self) -> None:
        def do_it(name: str) -> None:
            p = self.panels[self.active]
            dp = p.disk_path(name)
            if not dp:
                try:
                    p.fs.mkdir_all(vfs_join(p.fs, p.path, name))
                except Exception as e:
                    self.set_error(error_text(e))
            else:
                try:
                    os.makedirs(dp, exist_ok=True)
                except Exception as e:
                    self.set_error(error_text(e))
            p.reload()
            # Point at the new dir (first component of a nested "a/b/c").
            top = [c for c in name.split("/") if c and c != "."]
            if top and not os.path.isabs(name):
                p.select_name(top[0])

        self.show_prompt("mkdir: ", "", do_it)

    def action_touch(self) -> None:
        def do_it(name: str) -> None:
            p = self.panels[self.active]
            dp = p.disk_path(name)
            if not dp:
                self.set_error("new file not supported in virtual FS")
                return
            try:
                open(dp, "a").close()
            except Exception as e:
                self.set_error(error_text(e))
            p.reload()

        self.show_prompt("new file: ", "", do_it)

    def action_chmod(self) -> None:
        p = self.panels[self.active]
        f = p.selected_file()
        if not f or f.name == "..":
            return
        dp = p.disk_path(f.name)
        if not dp:
            self.set_error("chmod not supported in virtual FS")
            return
        try:
            info = os.stat(dp)
        except Exception as e:
            self.set_error(error_text(e))
            return
        current = f"{stat.S_IMODE(info.st_mode):04o}"

        def do_it(mode_str: str) -> None:
            try:
                mode = int(mode_str, 8)
            except ValueError:
                self.set_error("invalid mode: " + mode_str)
                return
            try:
                os.chmod(dp, mode)
            except Exception as e:
                self.set_error(error_text(e))
            p.reload()

        self.show_prompt("chmod: ", current, do_it)

    def action_rename(self) -> None:
        p = self.panels[self.active]
        f = p.selected_file()
        if not f or f.name == "..":
            return
        dp = p.disk_path(f.name)
        if not dp:
            self.set_error("rename not supported in virtual FS")
            return

        def do_it(new_name: str) -> None:
            new_path = os.path.join(p.path, new_name)
            try:
                same = os.path.samefile(dp, new_path)
            except OSError:
                same = False
            if os.path.lexists(new_path) and not same:
                choice = self._ask_overwrite(
                    new_path,
                    self._vfs_stat(None, dp),
                    self._vfs_stat(None, new_path),
                    buttons=["Overwrite", "Cancel"],
                )
                if choice != "overwrite":
                    return
            try:
                os.rename(dp, new_path)
            except Exception as e:
                self.set_error(error_text(e))
            p.reload()

        self.show_prompt("rename to: ", f.name, do_it)

    def action_chdir(self, *paths: str) -> None:
        p = self.panels[self.active]
        if paths:
            p.chdir(paths[0])
            return
        self.show_prompt("chdir: ", p.local_dir(), lambda path: p.chdir(path))

    def action_sync_panels(self) -> None:
        """Change the inactive panel's directory to the active panel's."""
        src = self.panels[self.active]
        dst = self.panels[1 - self.active]
        if src.stack or not isinstance(src.fs, LocalFS):
            self.set_error("active panel is not a local directory")
            return
        while dst.stack:
            dst.fs.release()
            dst.fs = dst.stack.pop().fs
        dst.preview = None
        dst.path = src.path
        dst.cursor = 0
        dst.offset = 0
        dst.load_dir()

    def action_oauth_logout(self, key: str) -> None:
        msg = oauth_logout(key)
        if OAUTH_ACCOUNT_IDS.pop(key, None) and msg.endswith("not logged in"):
            msg = f"{key}: logged out"
        for p in self.panels:
            p.leave_session(key)
        self.show_info(msg)

    def action_open_github(self) -> None:
        """Open the GitHub page of the repository the active panel is in;
        asks which remote when they lead to different pages."""
        path = self.panels[self.active].local_dir()
        try:
            remotes = git_remotes(path)
        except OSError as e:
            self.set_error(str(e))
            return
        pages = {n: github_url(url) for n, url in remotes.items()}
        pages = {n: page for n, page in pages.items() if page}
        if not pages:
            self.show_info(
                "no GitHub remote in this repository"
                if remotes
                else "this repository has no remotes"
            )
            return
        if len(set(pages.values())) == 1:
            self.open_page(next(iter(pages.values())))
            return
        keys = "123456789abcdefghijklmnopqrstuvwxyz"
        names = sorted(pages, key=lambda n: (n != "origin", n))[: len(keys)]
        width = max(map(text_width, names))
        self.add_menu(
            "github",
            [
                MenuItem(
                    keys[i],
                    f"{pad_or_truncate(n, width)}  "
                    + pages[n].removeprefix("https://github.com/"),
                    lambda page=pages[n]: self.open_page(page),
                )
                for i, n in enumerate(names)
            ],
        )
        self.menu_selector("github")

    def open_page(self, url: str) -> None:
        log.info("open %s", url)
        _open_browser(url)

    def action_remotes(self) -> None:
        remotes_dir = os.path.join(os.path.expanduser("~"), ".xc", "remotes")
        if not os.path.isdir(remotes_dir):
            self.show_info("no remotes directory")
            return
        files = sorted(
            f
            for f in os.listdir(remotes_dir)
            if os.path.isfile(os.path.join(remotes_dir, f))
            and f.rsplit(".", 1)[-1]
            in ("s3", "gcs", "oci", "gdrive", "dropbox", "ssh", "sftp")
        )
        if not files:
            self.show_info("no remotes found")
            return
        keys = "abcdefghijklmnopqrstuvwxyz"
        items: list[MenuItem] = []
        for i, name in enumerate(files):
            key = keys[i] if i < len(keys) else str(i)
            path = os.path.join(remotes_dir, name)
            items.append(
                MenuItem(
                    key,
                    name,
                    lambda p=path: self.panels[self.active].enter_remote(p),
                )
            )
        # Logout entries for remotes with an OAuth login (or a pinned account).
        logins: list[str] = []
        for name in files:
            kind = name.rsplit(".", 1)[-1]
            if kind not in ("dropbox", "gdrive"):
                continue
            try:
                _, account = _read_kv_config(os.path.join(remotes_dir, name))
            except OSError:
                continue
            k = f"{kind}:{account}"
            if k not in logins and (
                k in OAUTH_SESSIONS or k in OAUTH_ACCOUNT_IDS
            ):
                logins.append(k)
        for k in logins:
            i = len(items)
            key = keys[i] if i < len(keys) else str(i)
            items.append(
                MenuItem(
                    key,
                    f"logout {k}",
                    lambda k=k: self.action_oauth_logout(k),
                )
            )
        self.add_menu("remote", items)
        self.menu_selector("remote")

    def action_run(
        self,
        cmd: str,
        fire_and_forget: bool = False,
        background: bool = False,
    ) -> None:
        """Expand macros in *cmd* and run it in the active panel's directory.

        ``fire_and_forget`` runs it on the terminal (no ``less``);
        ``background`` (or ``%&``) detaches it with no terminal output.
        """
        p = self.panels[self.active]
        f = p.selected_file()
        if f is not None and f.name == "..":
            f = None
        is_remote = not isinstance(p.fs, LocalFS) and f
        uses_F = "%F" in cmd or "%~F" in cmd or "%X" in cmd or "%~X" in cmd

        if is_remote and uses_F:
            self._action_run_remote(cmd, p, f, fire_and_forget)
            return
        expanded, bg = self.expand_macro(cmd)
        if background or bg:
            self.run_background(expanded)
            return
        fire = fire_and_forget or is_interactive_cmd(expanded)
        self.run_shell_cmd(expanded, fire)

    def shell_cwd(self) -> str:
        """Local directory for shell commands: the panel's directory, or
        the local directory a VFS (archive, remote) was entered from."""
        p = self.panels[self.active]
        if not p.stack and isinstance(p.fs, LocalFS):
            return p.path
        if p.stack:
            return p.stack[0].path
        return os.getcwd()

    def run_background(self, cmd: str) -> None:
        log.info("run background cmd=%s", cmd)
        try:
            subprocess.Popen(
                [os.environ.get("SHELL", "sh"), "-c", cmd],
                cwd=self.shell_cwd(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as e:
            self.set_error(error_text(e))
            return
        self.show_info(f"started in background: {cmd}")

    def pause_after_run(self, rc: int) -> None:
        """Wait for a key on the terminal after a command when ``pause`` in
        xc.conf asks for it ("always", or "error" for a non-zero exit)."""
        mode = conf_value("pause", "never")
        if mode != "always" and not (mode == "error" and rc != 0):
            return
        sys.stdout.write(f"\n[exit code {rc}] press any key to return to xc...")
        sys.stdout.flush()
        fd = sys.stdin.fileno()
        try:
            old_attr = termios.tcgetattr(fd)
        except termios.error:
            return
        try:
            tty.setraw(fd)
            os.read(fd, 64)
        except OSError:
            pass
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attr)
        sys.stdout.write("\n")
        sys.stdout.flush()

    def _action_run_remote(
        self,
        cmd: str,
        p: Panel,
        f: VFile,
        fire_and_forget: bool = False,
    ) -> None:
        remote_path = p.vfs_path(f.name)
        _, ext = os.path.splitext(f.name)
        log.info("run %r on %s file %r", cmd, fs_name(p.fs), remote_path)
        try:
            metadata = p.fs.get_metadata(remote_path)
            with (
                self.transfer("Downloading", f.name, f.size),
                p.fs.read_file(remote_path) as data,
            ):
                content = ProgressReader(data).read()
        except OpCancelled:
            self.op_cancelled = False
            self.end_progress()
            self.show_info("download cancelled")
            return
        except Exception as e:
            self.end_progress()
            self.set_error(f"download: {error_text(e)}")
            return
        self.end_progress()

        tmp_fd, tmp_path = tempfile.mkstemp(suffix=ext, prefix="xc-")
        try:
            with os.fdopen(tmp_fd, "wb") as output:
                output.write(content)
            apply_local_metadata(tmp_path, metadata)
            before = os.stat(tmp_path)

            # expand macros with tmp_path standing in for %F
            expanded, background = self.expand_macro(cmd, tmp_path)
            fire = fire_and_forget or background or is_interactive_cmd(expanded)

            curses.endwin()
            user_shell = os.environ.get("SHELL", "sh")
            if fire:
                shell = expanded
            else:
                shell = f"{{ {expanded}; }} 2>&1 | less"
            rc = subprocess.run(
                [user_shell, "-c", shell], cwd=self.shell_cwd()
            ).returncode
            if fire:
                self.pause_after_run(rc)
            self.scr.refresh()
            curses.raw()

            if rc == 0:
                after = os.stat(tmp_path)
                content_changed = (after.st_mtime_ns, after.st_size) != (
                    before.st_mtime_ns,
                    before.st_size,
                )
                mode_changed = after.st_mode != before.st_mode
                if content_changed:
                    size = os.path.getsize(tmp_path)
                    try:
                        with (
                            self.transfer("Uploading", f.name, size),
                            open(tmp_path, "rb") as fh,
                        ):
                            p.fs.write_file(remote_path, ProgressReader(fh))
                    finally:
                        self.end_progress()
                if (content_changed or mode_changed) and isinstance(
                    p.fs, (SSHFS, SFTPFS)
                ):
                    p.fs.set_metadata(remote_path, local_metadata(tmp_path))
            else:
                self.set_error(f"error: exit code = {rc}")
        except OpCancelled:
            self.op_cancelled = False
            self.show_info("upload cancelled; the remote file is unchanged")
        except Exception as e:
            self.set_error(error_text(e))
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        p.reload()

    # -- Shell --

    def run_shell_cmd(self, cmd: str, fire_and_forget: bool) -> None:
        user_shell = os.environ.get("SHELL", "sh")
        log.info("runShellCmd cmd=%s fireAndForget=%s", cmd, fire_and_forget)
        self.do_save_state()
        self.err_msg = ""

        # Temporarily leave curses mode
        curses.endwin()

        if fire_and_forget:
            shell = cmd
        else:
            shell = f"{{ {cmd}; }} 2>&1 | less"

        began = time.monotonic()
        try:
            rc = subprocess.run(
                [user_shell, "-c", shell], cwd=self.shell_cwd()
            ).returncode
            log.info(
                "command exit=%d in %.2fs cwd=%s",
                rc,
                time.monotonic() - began,
                self.shell_cwd(),
            )
            if fire_and_forget:
                self.pause_after_run(rc)
            if rc != 0:
                self.set_error(f"error: exit code = {rc}")
        except Exception as e:
            self.set_error(str(e))

        # Resume curses
        self.scr.refresh()
        curses.raw()
        self.reload_after_command()

    def reload_after_command(self) -> None:
        """A command may change either directory: reload the active panel
        and the other one too when it is a plain local directory (remote
        listings are slow, so those wait for Ctrl-L)."""
        for i, p in enumerate(self.panels):
            if i == self.active or (not p.stack and isinstance(p.fs, LocalFS)):
                p.reload()

    def run_assoc(self, cmd: str, fire_and_forget: bool) -> None:
        # Through action_run so %F on a remote file uses a temp copy.
        self.action_run(cmd, fire_and_forget)

    def exec_command(self) -> None:
        cmd = "".join(self.cmd_line).strip()
        if not cmd:
            return
        self.add_cmd_history(cmd)
        self.cmd_hist_mode = False
        self.cmd_hist_idx = -1
        self.cmd_search = None
        mode = self.cmd_mode
        self.cmd_mode = 0
        self.cmd_line = []
        self.cmd_cursor = 0

        # A trailing "&" (not "&&") runs the command in the background.
        background = cmd.endswith("&") and not cmd.endswith("&&")
        if background:
            cmd = cmd[:-1].rstrip()
        # ";" runs on the terminal, ":" pipes the output through less.
        self.action_run(cmd, fire_and_forget=mode == 1, background=background)

    def calc_selected_dir_sizes(self) -> None:
        p = self.panels[self.active]

        last = [0.0]

        def cancelled() -> bool:
            now = time.monotonic()
            if now - last[0] < 0.1:
                return False
            last[0] = now
            return self.poll_cancel()

        def calc_for(f: VFile | None) -> None:
            if not f or not f.is_dir() or f.name == "..":
                return
            dp = p.disk_path(f.name)
            if not dp:
                return
            self.op_title = "Directory size"
            self.progress(f"Calculating size of {f.name}...")
            p.dir_sizes[f.name] = calc_dir_size(dp, cancelled)

        try:
            if p.tagged:
                for f in p.files:
                    if p.tagged.get(f.name):
                        calc_for(f)
            else:
                calc_for(p.selected_file())
        except OpCancelled:
            self.op_cancelled = True
        self.finish_op()

    # -- Input history --

    def add_input_history(self, key: str, val: str) -> None:
        hist = [h for h in self.input_history.get(key, []) if h != val]
        hist = [val] + hist
        if len(hist) > 20:
            hist = hist[:20]
        self.input_history[key] = hist

    def add_cmd_history(self, val: str) -> None:
        hist = [h for h in self.cmd_history if h != val]
        self.cmd_history = [val] + hist
        if len(self.cmd_history) > 100:
            self.cmd_history = self.cmd_history[:100]

    # -- Drawing --

    def safe_addstr(self, y: int, x: int, s: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        # Truncate to fit
        max_len = w - x
        if max_len <= 0:
            return
        s = take_width(s, max_len)
        try:
            self.scr.addstr(y, x, s, attr)
        except curses.error:
            pass

    def draw_string(
        self, x: int, y: int, s: str, max_w: int, attr: int
    ) -> None:
        s = take_width(s, max_w)
        self.safe_addstr(y, x, s + " " * (max_w - text_width(s)), attr)

    def set_cell(self, x: int, y: int, ch: int | str, attr: int) -> None:
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x < 0 or x >= w:
            return
        try:
            if isinstance(ch, int):
                self.scr.addch(y, x, ch, attr)
            else:
                self.scr.addstr(y, x, ch, attr)
        except curses.error:
            pass

    def draw(self) -> None:
        """Turbo Vision style screen: menu bar, two framed panels, the
        command/message line and the function key bar."""
        self.scr.erase()
        self.cursor_pos = None
        h, w = self.scr.getmaxyx()
        panel_w = w // 2
        panel_h = max(h - 3, 3)

        self.draw_menu_bar(w)
        current = self.panels[self.active]
        full = current.preview is not None and current.preview.full
        if full:
            self.draw_panel(0, 1, w, panel_h, current, True)
        for side in () if full else (0, 1):
            x = 0 if side == 0 else panel_w
            pw = panel_w if side == 0 else w - panel_w
            self.draw_panel(
                x, 1, pw, panel_h, self.panels[side], self.active == side
            )
        self.draw_cmd_line(0, h - 2, w)
        self.draw_key_bar(h - 1, w)

        if self.cmd_hist_mode:
            self.draw_cmd_history(w, h)
        if self.cmd_completions and self.cmd_mode:
            self.draw_completions(w, h)
        if self.proc_mode:
            self.draw_proc_modal()
        if self.path_mode:
            self.draw_path_modal()
        if self.envv_mode:
            self.draw_env_modal()
        if self.menu_active:
            self.draw_menus()
        if self.help_mode:
            self.draw_help()
        if self.progress_info:
            self.draw_progress()
        if self.dlg_active:
            self.draw_dialog()

        if self.cursor_pos:
            curses.curs_set(1)
            try:
                self.scr.move(self.cursor_pos[0], self.cursor_pos[1])
            except curses.error:
                pass
        else:
            curses.curs_set(0)

    def draw_hotkey_text(
        self, x: int, y: int, text: str, attr: int, key_attr: int
    ) -> None:
        """Draw text with its first character in the hotkey color."""
        if not text:
            return
        self.safe_addstr(y, x, text[0], key_attr)
        self.safe_addstr(y, x + 1, text[1:], attr)

    def draw_menu_bar(self, w: int) -> None:
        attr = curses.color_pair(CP_MENU)
        attr_key = curses.color_pair(CP_HOTKEY)
        attr_sel = curses.color_pair(CP_MENUSEL)
        attr_selkey = curses.color_pair(CP_MENUKEYSEL)
        self.draw_string(0, 0, "", w, attr)
        for i, ((title, _), x) in enumerate(
            zip(self.MENU_BAR, self.menu_bar_positions())
        ):
            if x + len(title) + 1 >= w:
                break
            if i == self.menu_bar:
                self.draw_string(x - 1, 0, "", len(title) + 2, attr_sel)
                self.draw_hotkey_text(x, 0, title, attr_sel, attr_selkey)
            else:
                self.draw_hotkey_text(x, 0, title, attr, attr_key)
        right = f"xc {VERSION} "
        x = w - len(right)
        if x > self.menu_bar_positions()[-1] + 8:
            self.safe_addstr(0, x, right, attr)

    def key_bar_items(self) -> list[tuple[str, str]]:
        """(key name, label) for F1..F10 from the effective key table."""
        items = []
        for n in range(1, 11):
            target = self.key_specs.get(f"F{n}", "")
            if (
                self.panels[self.active].preview
                and target not in self.PREVIEW_ACTIONS
            ):
                target = ""
            if target in self.actions:
                b = self.actions[target]
                label = b.short or b.label.split()[0].capitalize()
            elif target.startswith("menu:"):
                label = target[5:].capitalize()
            elif target:
                label = "Cmd"
            else:
                label = ""
            items.append((str(n), label))
        return items

    def draw_hints(
        self, right: int, y: int, items: list[tuple[str, str]], left: int = 0
    ) -> None:
        """Key hints on a window's bottom frame, ending before `right`, in
        the F-key bar's colors: " Enter Executables  Esc Close ". Leading
        items are dropped when they would not fit after `left`."""
        attr_key = curses.color_pair(CP_KEYNUM)
        attr_label = curses.color_pair(CP_KEYLABEL)

        def width(its: list[tuple[str, str]]) -> int:
            return sum(len(k) + len(l) + 3 for k, l in its)

        while items and right - width(items) < left:
            items = items[1:]
        if not items:
            return
        x = right - width(items)
        for k, label in items:
            self.safe_addstr(y, x, " ", attr_label)
            self.safe_addstr(y, x + 1, k, attr_key)
            self.safe_addstr(y, x + 1 + len(k), f" {label} ", attr_label)
            x += len(k) + len(label) + 3

    def draw_key_bar(self, y: int, w: int) -> None:
        """Function key bar: "F1 Help  F2 User ..." (Turbo Vision status
        line), or mc-style numbered slots when the line is too narrow."""
        attr_num = curses.color_pair(CP_KEYNUM)
        attr_label = curses.color_pair(CP_KEYLABEL)
        # Keys without an action are left out.
        items = [(n, label) for n, label in self.key_bar_items() if label]
        self.draw_string(0, y, "", w, attr_label)
        wide = sum(len(f" F{n} {label} ") for n, label in items)
        if wide <= w:
            x = 0
            for n, label in items:
                self.safe_addstr(y, x, f" F{n}", attr_num)
                x += len(n) + 2
                self.safe_addstr(y, x, f" {label} ", attr_label)
                x += len(label) + 2
            return
        slot = max(w // max(len(items), 1), 3)
        for i, (n, label) in enumerate(items):
            x = i * slot
            self.safe_addstr(y, x, n, attr_num)
            self.draw_string(x + len(n), y, label, slot - len(n), attr_label)

    FRAME_DOUBLE = {
        "tl": "╔",
        "tr": "╗",
        "bl": "╚",
        "br": "╝",
        "h": "═",
        "v": "║",
        "ml": "╟",
        "mr": "╢",
        "ct": "╤",
        "cb": "┴",
        "cbb": "╧",
    }
    FRAME_SINGLE = {
        "tl": "┌",
        "tr": "┐",
        "bl": "└",
        "br": "┘",
        "h": "─",
        "v": "│",
        "ml": "├",
        "mr": "┤",
        "ct": "┬",
        "cb": "┴",
        "cbb": "┴",
    }

    def panel_columns(self, p: Panel, inner_w: int) -> list[int]:
        """Column separator offsets inside a panel (see render_file)."""
        if isinstance(p.fs, GrepFS) or inner_w < (
            17 if p.hide_modified else 32
        ):
            return []
        if p.hide_modified:
            return [inner_w - 7]
        c1 = 1 + (inner_w - 23)
        return [c1, c1 + 7]

    def draw_panel(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        p: Panel,
        active: bool,
    ) -> None:
        if w < 8 or h < 6:
            return
        if p.preview:
            self.draw_preview(x, y, w, h, p.preview, active)
            return
        inner_w = w - 2
        rows = h - 5  # frame, header, separator, info line, frame
        p.visible_rows = rows
        p.adjust_offset(rows)
        p.screen = (x, y, w, h)

        fr = self.FRAME_DOUBLE if active else self.FRAME_SINGLE
        attr_border = curses.color_pair(CP_BORDER)
        if active:
            attr_border |= curses.A_BOLD
        attr_def = curses.color_pair(CP_DEF)
        attr_dir = curses.color_pair(CP_DIR) | curses.A_BOLD
        attr_cursor = curses.color_pair(CP_CURSOR)
        attr_tagged = curses.color_pair(CP_TAGGED)
        attr_dim = curses.color_pair(CP_DIM) | curses.A_DIM
        attr_header = curses.color_pair(CP_HEADER) | curses.A_BOLD
        cols = self.panel_columns(p, inner_w)

        # Frame
        top, sep_y, bottom = y, y + h - 3, y + h - 1
        self.safe_addstr(
            top, x, fr["tl"] + fr["h"] * inner_w + fr["tr"], attr_border
        )
        for row_y in range(top + 1, bottom):
            self.safe_addstr(row_y, x, fr["v"], attr_border)
            self.safe_addstr(row_y, x + w - 1, fr["v"], attr_border)
        self.safe_addstr(
            sep_y, x, fr["ml"] + "─" * inner_w + fr["mr"], attr_border
        )
        self.safe_addstr(
            bottom, x, fr["bl"] + fr["h"] * inner_w + fr["br"], attr_border
        )

        # Title: the path on the left as in mc, then an active filter as
        # white on red "[*.py]" so it is hard to miss. The path is cut
        # first when the title does not fit.
        attr_title = attr_cursor if active else attr_border
        room = max(inner_w - 2, 1)
        flt = f"[{p.filter}]" if p.filter else ""
        if flt and text_width(flt) + 1 > room // 2:
            flt = take_width(flt, max(room // 2 - 2, 1)) + "…"
        title = " " + shorten_home(p.display_path()) + " "
        path_room = room - (text_width(flt) + 1 if flt else 0)
        if text_width(title) > path_room:
            title = " …" + take_width_end(title, max(path_room - 2, 1))
        tx = x + 2
        self.safe_addstr(top, tx, title, attr_title)
        if flt:
            fx = tx + text_width(title)
            self.safe_addstr(
                top, fx, flt, curses.color_pair(CP_DLG_RED) | curses.A_BOLD
            )
            self.safe_addstr(top, fx + text_width(flt), " ", attr_title)

        # Column header
        hy = y + 1
        self.draw_string(x + 1, hy, "", inner_w, attr_def)
        arrow = "↓" if p.sort_reverse else "↑"
        if cols:
            heads = [
                (
                    "Name"
                    + (
                        f" ext{arrow}"
                        if p.sort_mode == "ext"
                        else arrow if p.sort_mode == "name" else ""
                    ),
                    0,
                    cols[0],
                ),
                (
                    "Size" + (arrow if p.sort_mode == "size" else ""),
                    cols[0] + 1,
                    6,
                ),
            ]
            if not p.hide_modified:
                heads.append(
                    (
                        "Modified" + (arrow if p.sort_mode == "time" else ""),
                        cols[1] + 1,
                        inner_w - cols[1] - 1,
                    )
                )
            for text, cx, cw in heads:
                hx = x + 1 + cx + max((cw - len(text)) // 2, 0)
                self.safe_addstr(hy, hx, text[:cw], attr_header)
        else:
            text = "Name"
            self.safe_addstr(
                hy, x + 1 + (inner_w - len(text)) // 2, text, attr_header
            )

        # File rows
        for row in range(rows):
            file_idx = p.offset + row
            row_y = y + 2 + row
            if file_idx >= len(p.files):
                self.draw_string(x + 1, row_y, "", inner_w, attr_def)
                continue
            f = p.files[file_idx]
            if isinstance(p.fs, GrepFS) and f.name != "..":
                line = render_grep_result(f, inner_w)
            else:
                line = render_file(
                    f, inner_w, p.dir_sizes.get(f.name, -1), p.hide_modified
                )
            tagged = p.tagged.get(f.name, False)
            if tagged and line:
                line = "+" + line[1:]
            if file_idx == p.cursor and active:
                style = attr_cursor
            elif tagged:
                style = attr_tagged
            elif is_dimmed(f.name):
                style = attr_dim
            elif f.is_dir():
                style = attr_dir
            else:
                ext = os.path.splitext(f.name)[1].lower()
                ext_cp = NAME_COLORS.get(f.name) or EXT_COLORS.get(ext)
                if ext_cp:
                    style = curses.color_pair(ext_cp)
                elif f.name.lower().startswith(".env"):
                    style = curses.color_pair(CP_EXT_ENV)
                else:
                    style = attr_def
            self.draw_string(x + 1, row_y, line, inner_w, style)

        # Column separators; they stop at the lines without junctions (mc).
        for c in cols:
            cx = x + 1 + c
            for row_y in range(y + 1, sep_y):
                cur_row = p.offset + row_y - (y + 2)
                on_cursor = row_y >= y + 2 and cur_row == p.cursor and active
                self.safe_addstr(
                    row_y, cx, "│", attr_cursor if on_cursor else attr_border
                )

        # Scroll bar on the right frame
        n = len(p.files)
        if n > rows:
            self.draw_scroll_bar(x + w - 1, y + 2, rows, p.cursor, n - 1)

        # Mini status: the file under this panel's cursor
        if self.search_mode and active:
            self.draw_quick_search(x + 1, sep_y + 1, inner_w)
        else:
            self.draw_file_info(p, x + 1, sep_y + 1, inner_w, attr_def)

        # Bottom frame: position, then tagged size or free space
        counter = f" {p.cursor}/{max(len(p.files) - 1, 0)} "
        self.safe_addstr(bottom, x + 2, counter, attr_border)
        suffix = ""
        if p.tagged:
            tag_total = 0
            for f in p.files:
                if not p.tagged.get(f.name):
                    continue
                if f.is_dir():
                    tag_total += max(p.dir_sizes.get(f.name, 0), 0)
                else:
                    tag_total += f.size
            suffix = f" {len(p.tagged)} tagged, {format_size(tag_total)} "
        elif active and not p.stack and isinstance(p.fs, LocalFS):
            try:
                st = os.statvfs(p.path)
                total = st.f_blocks * st.f_frsize
                free = st.f_bavail * st.f_frsize
                if total > 0:
                    suffix = (
                        f" {format_size(free)} free of {format_size(total)}"
                        f" ({free / total * 100:.0f}%) "
                    )
            except OSError:
                pass
        if suffix and len(counter) + len(suffix) + 4 < w:
            style = attr_tagged | curses.A_BOLD if p.tagged else attr_border
            self.safe_addstr(bottom, x + w - 2 - len(suffix), suffix, style)

    def draw_scroll_bar(
        self, x: int, y: int, rows: int, pos: int, last: int
    ) -> None:
        """Vertical scroll bar with the thumb at pos of 0..last."""
        if rows < 3:
            return
        attr = curses.color_pair(CP_SCROLL)
        self.safe_addstr(y, x, "▲", attr)
        self.safe_addstr(y + rows - 1, x, "▼", attr)
        track = rows - 2
        for i in range(track):
            self.safe_addstr(y + 1 + i, x, "░", attr)
        thumb = round((track - 1) * pos / max(last, 1))
        self.safe_addstr(y + 1 + thumb, x, "■", attr)

    def draw_preview(
        self, x: int, y: int, w: int, h: int, v: Preview, active: bool
    ) -> None:
        """A file preview in place of a panel's file list."""
        info = v.info is not None
        hint_esc = ("Esc", "Back" if v.full else "Close")
        hint_full = ("f", "Panels" if v.full else "Full")
        v = v.info or v
        inner_w, rows = w - 2, h - 2
        total = v.count(inner_w)
        last_top = max(total - rows, 0)
        v.rows = rows
        v.top = min(v.top, last_top)
        v.clamp_left(inner_w)

        fr = self.FRAME_DOUBLE if active else self.FRAME_SINGLE
        attr_border = curses.color_pair(CP_BORDER)
        if active:
            attr_border |= curses.A_BOLD
        attr_def = curses.color_pair(CP_DEF)
        bottom = y + h - 1
        self.safe_addstr(
            y, x, fr["tl"] + fr["h"] * inner_w + fr["tr"], attr_border
        )
        self.safe_addstr(
            bottom, x, fr["bl"] + fr["h"] * inner_w + fr["br"], attr_border
        )
        title = v.title.translate(_PREVIEW_CHARS)
        self.safe_addstr(
            y,
            x + 2,
            f" {shorten_name(title, max(inner_w - 4, 1))} ",
            curses.color_pair(CP_CURSOR) if active else attr_border,
        )

        offset_w = v.hex_columns(inner_w)[1] if v.hex else 0
        for i in range(rows):
            row_y = y + 1 + i
            line = v.row(v.top + i, inner_w) if v.top + i < total else ""
            self.safe_addstr(row_y, x, fr["v"], attr_border)
            self.draw_string(x + 1, row_y, line, inner_w, attr_def)
            if offset_w:
                self.safe_addstr(
                    row_y,
                    x + 1,
                    line[:offset_w],
                    curses.color_pair(CP_HEADER) | curses.A_BOLD,
                )
            self.safe_addstr(row_y, x + w - 1, fr["v"], attr_border)
        if last_top:
            self.draw_scroll_bar(x + w - 1, y + 1, rows, v.top, last_top)

        if v.note:
            if active:
                self.draw_hints(
                    x + w - 2,
                    bottom,
                    [hint_esc, hint_full, ("i", "File" if info else "Info")],
                    left=x + 2,
                )
            return
        percent = min(v.top + rows, total) * 100 // total
        status = f" {'Hex' if v.hex else 'Text'} {percent}%"
        if v.truncated:
            first = "first " if inner_w >= 50 else ""
            status += f" of {first}{format_size(len(v.data))}"
        status = take_width(status + " ", inner_w - 2)
        self.safe_addstr(bottom, x + 2, status, attr_border)
        if active:
            hints = [hint_esc, ("i", "Info"), hint_full]
            if not v.hex:
                hints.append(("w", "Unwrap" if v.wrap else "Wrap"))
            hints.append(("v", "Text" if v.hex else "Hex"))
            self.draw_hints(
                x + w - 2,
                bottom,
                hints,
                left=x + 2 + len(status),
            )

    def draw_file_info(
        self, p: Panel, x: int, y: int, w: int, attr: int
    ) -> None:
        f = p.selected_file()
        if not f:
            self.draw_string(x, y, "", w, attr)
            return
        text = ""
        dp = p.disk_path(f.name)
        if dp:
            try:
                info = os.lstat(dp)
                dt = datetime.fromtimestamp(info.st_mtime).strftime(
                    "%Y-%m-%d %H:%M"
                )
                prefix = f"{stat.filemode(info.st_mode)} {info.st_size:,} {dt} "
                text = prefix + shorten_name(f.name, max(w - len(prefix), 1))
            except OSError:
                text = f.name
        else:
            kind = "dir" if f.is_dir() else "file"
            if f.is_hardlink():
                kind = "hard link"
            dt = (
                datetime.fromtimestamp(f.mod_time).strftime("%Y-%m-%d %H:%M")
                if f.mod_time
                else ""
            )
            prefix = f"{kind} {format_size(f.size)} {dt} "
            text = prefix + shorten_name(f.name, max(w - len(prefix), 1))
        self.draw_string(x, y, text, w, attr)

    def draw_quick_search(self, x: int, y: int, w: int) -> None:
        """Quick search prompt on the active panel's info line (where the
        file under the cursor is shown otherwise)."""
        q = "".join(self.search_query)
        matches = self.search_matches()
        p = self.panels[self.active]
        info = ""
        if q:
            if matches:
                pos = matches.index(p.cursor) + 1 if p.cursor in matches else 0
                info = f"  {pos}/{len(matches)}" + (
                    "  ↓ next  ↑ previous" if len(matches) > 1 else ""
                )
            else:
                info = "  no match"
        attr = curses.color_pair(CP_DEF)
        label = "Search: "
        self.draw_string(x, y, "", w, attr)
        self.safe_addstr(
            y, x, label, curses.color_pair(CP_HEADER) | curses.A_BOLD
        )
        qx = x + len(label)
        self.draw_string(qx, y, q, max(w - len(label), 0), attr | curses.A_BOLD)
        ix = qx + text_width(q)
        if info and ix < x + w:
            self.draw_string(ix, y, info, x + w - ix, attr)
        self.cursor_pos = (y, min(ix, x + w - 1))

    def draw_cmd_line(self, x: int, y: int, w: int) -> None:
        attr = curses.color_pair(CP_CMDLINE)
        if self.cmd_mode == 0:
            if self.hint:
                self.draw_string(
                    x,
                    y,
                    self.hint,
                    w,
                    curses.color_pair(CP_ERR) | curses.A_BOLD,
                )
            else:
                self.draw_string(x, y, "", w, attr)
            return

        if self.cmd_search is not None:
            state = "failed " if self.cmd_search_failed else ""
            prompt = f"({state}reverse-i-search)`{''.join(self.cmd_search)}': "
        else:
            where = shorten_home(self.shell_cwd())
            if len(where) > w // 3:
                where = "…" + where[-(w // 3) :]
            prompt = where + ("> " if self.cmd_mode == 1 else "] ")
        pw = text_width(prompt)
        self.draw_string(x, y, prompt, pw, attr | curses.A_BOLD)
        edit_w = max(w - pw, 1)
        view_offset = 0
        if self.cmd_cursor > edit_w - 1:
            view_offset = self.cmd_cursor - edit_w + 1
        visible = "".join(self.cmd_line[view_offset : view_offset + edit_w])
        self.draw_string(x + pw, y, visible, edit_w, attr)
        self.cursor_pos = (y, x + pw + self.cmd_cursor - view_offset)
        self.cmd_cursor_x = x + pw + self.cmd_cursor - view_offset

    def draw_completions(self, screen_w: int, screen_h: int) -> None:
        """Tab completion popup above the command line: a scrollable list,
        Enter inserts the selected name, Esc returns to the line."""
        names = self.cmd_completions
        total = len(names)
        cmd_y = screen_h - 2
        visible = max(min(total, cmd_y - 3), 1)  # under the menu bar
        self.comp_cursor = max(0, min(self.comp_cursor, total - 1))
        if self.comp_cursor < self.comp_offset:
            self.comp_offset = self.comp_cursor
        if self.comp_cursor >= self.comp_offset + visible:
            self.comp_offset = self.comp_cursor - visible + 1
        labels = [n + ("/" if d else "") for n, d in names]
        title = f" {total} matches "
        box_w = max(max(text_width(l) for l in labels) + 4, len(title) + 6)
        box_w = max(min(box_w, screen_w - 2), 10)
        box_h = visible + 2
        # Start under the word being completed, like a drop-up menu.
        word_x = self.cmd_cursor_x - text_width(self.comp_typed)
        x0 = max(0, min(word_x - 2, screen_w - box_w - 2))
        y0 = cmd_y - box_h
        self._draw_box(x0, y0, box_w, box_h, title)
        self._draw_shadow(x0, y0, box_w, box_h)
        attr = curses.color_pair(CP_MENU)
        attr_sel = curses.color_pair(CP_MENUSEL)
        attr_dir = attr | curses.A_BOLD
        for i in range(visible):
            idx = self.comp_offset + i
            if idx >= total:
                break
            style = (
                attr_sel
                if idx == self.comp_cursor
                else attr_dir if names[idx][1] else attr
            )
            self.draw_string(
                x0 + 1, y0 + 1 + i, " " + labels[idx], box_w - 2, style
            )
        if total > visible and visible >= 3:  # scroll bar on the frame
            attr_sb = curses.color_pair(CP_FRAME)
            sx = x0 + box_w - 1
            self.safe_addstr(y0 + 1, sx, "▲", attr_sb)
            self.safe_addstr(y0 + visible, sx, "▼", attr_sb)
            track = visible - 2
            for i in range(track):
                self.safe_addstr(y0 + 2 + i, sx, "░", attr_sb)
            if track > 0:
                pos = round((track - 1) * self.comp_cursor / max(total - 1, 1))
                self.safe_addstr(y0 + 2 + pos, sx, "■", attr_sb)
        counter = f" {self.comp_cursor + 1}/{total} "
        self.safe_addstr(y0 + box_h - 1, x0 + 2, counter, attr)

    def menu_geometry(
        self, menu: Menu, anchor: tuple[int, int] | None
    ) -> tuple[int, int, int, int, int]:
        """(x, y, width, height, visible rows) of a drop-down menu box."""
        h, w = self.scr.getmaxyx()
        label_w = max((text_width(i.label) for i in menu.items), default=1)
        hints = [self.menu_hint(i) for i in menu.items]
        hint_w = max((len(x) for x in hints), default=0)
        inner = 1 + 1 + 1 + 2 + label_w + (2 + hint_w if hint_w else 0) + 1
        box_w = min(inner + 2, w - 2)
        visible = max(min(len(menu.items), h - 5), 1)
        box_h = visible + 2
        if anchor is None:
            p = self.panels[self.active]
            px, py, _, _ = getattr(p, "screen", (0, 1, w, h))
            anchor = (px + 4, py + 3 + p.cursor - p.offset)
        x, y = anchor
        x = max(0, min(x, w - box_w - 2))
        if y + box_h > h - 1:
            y = max(1, h - 1 - box_h)
        return x, y, box_w, box_h, visible

    def menu_hint(self, item: MenuItem) -> str:
        """The key of the item's action (e.g. F5), unless it is the item's
        own letter."""
        if not item.hint:
            return ""
        keys = [k for k in self.keys_for(item.hint) if k != item.key]
        return keys[0] if keys else ""

    def draw_menu_box(
        self,
        menu: Menu,
        anchor: tuple[int, int] | None,
        cursor: int,
        offset: int,
        current: bool,
    ) -> tuple[int, int, int, int, int]:
        x0, y0, box_w, box_h, visible = self.menu_geometry(menu, anchor)
        if cursor < offset:
            offset = cursor
        if cursor >= offset + visible:
            offset = cursor - visible + 1
        if current:
            self.menu_offset = offset
        attr = curses.color_pair(CP_MENU)
        attr_key = curses.color_pair(CP_HOTKEY)
        attr_sel = curses.color_pair(CP_MENUSEL)
        attr_selkey = curses.color_pair(CP_MENUKEYSEL)
        self._draw_box(x0, y0, box_w, box_h, "", attr)
        attr_frame = curses.color_pair(CP_FRAME)  # as _draw_box's frame
        self._draw_shadow(x0, y0, box_w, box_h)
        inner_w = box_w - 2
        for i in range(visible):
            idx = offset + i
            if idx >= len(menu.items):
                break
            item = menu.items[idx]
            ry = y0 + 1 + i
            if item.label == "-":
                self.safe_addstr(ry, x0, "╟" + "─" * inner_w + "╢", attr_frame)
                continue
            sel = idx == cursor
            a, ak = (attr_sel, attr_selkey) if sel else (attr, attr_key)
            self.draw_string(x0 + 1, ry, "", inner_w, a)
            self.safe_addstr(ry, x0 + 2, "✓" if item.checked else " ", a)
            self.safe_addstr(ry, x0 + 3, item.key or " ", ak)
            label = take_width(item.label, max(inner_w - 6, 1))
            self.safe_addstr(ry, x0 + 6, label, a)
            hint = "►" if item.submenu else self.menu_hint(item)
            if hint and len(hint) + text_width(label) + 7 < inner_w:
                self.safe_addstr(ry, x0 + box_w - 2 - len(hint), hint, a)
        if len(menu.items) > visible:
            if offset > 0:
                self.safe_addstr(y0, x0 + box_w - 3, "▲", attr_frame)
            if offset + visible < len(menu.items):
                self.safe_addstr(
                    y0 + box_h - 1, x0 + box_w - 3, "▼", attr_frame
                )
        return x0, y0, box_w, box_h, visible

    def draw_menus(self) -> None:
        for st in self.menu_stack:
            menu = self.menus.get(st.name)
            if menu and menu.items:
                self.draw_menu_box(menu, st.anchor, st.cursor, st.offset, False)
        menu = self.menus.get(self.menu_active)
        if menu and menu.items:
            x0, y0, bw, bh, _ = self.draw_menu_box(
                menu,
                self.menu_anchor,
                self.menu_cursor,
                self.menu_offset,
                True,
            )
            self.menu_box = (x0, y0, bw, bh)

    def draw_cmd_history(self, screen_w: int, screen_h: int) -> None:
        if not self.cmd_history:
            return
        total = len(self.cmd_history)
        visible_h = min(8, total)
        cmd_y = screen_h - 2
        if self.cmd_hist_idx < self.cmd_hist_offset:
            self.cmd_hist_offset = self.cmd_hist_idx
        if self.cmd_hist_idx >= self.cmd_hist_offset + visible_h:
            self.cmd_hist_offset = self.cmd_hist_idx - visible_h + 1
        box_w = min(
            max(text_width(c) for c in self.cmd_history) + 4, screen_w - 2
        )
        box_w = max(box_w, 24)
        y0 = cmd_y - visible_h - 2
        self._draw_box(0, y0, box_w, visible_h + 2, " History ")
        attr = curses.color_pair(CP_MENU)
        attr_sel = curses.color_pair(CP_MENUSEL)
        for i in range(visible_h):
            idx = self.cmd_hist_offset + i
            if idx >= total:
                break
            style = attr_sel if idx == self.cmd_hist_idx else attr
            self.draw_string(
                1, y0 + 1 + i, " " + self.cmd_history[idx], box_w - 2, style
            )

    def help_lines(self) -> list[str]:
        """Help text generated from the key table plus fixed sections."""
        sections: dict[str, list[tuple[str, str]]] = {}
        user: list[tuple[str, str]] = []
        for key, target in self.key_specs.items():
            if target not in self.actions:
                user.append((key, target))
        for b in self.actions.values():
            keys = self.keys_for(b.name)
            if keys:
                sections.setdefault(b.section, []).append(
                    (", ".join(keys), b.label)
                )
        sections["Command line keys"] = [
            ("Tab", "complete path (popup: Enter inserts, Esc back)"),
            ("Ctrl-R", "search history"),
            ("Ctrl-P, Ctrl-N", "previous / next command"),
            ("Esc Enter", "insert tagged / current name"),
            ("Esc h", "history list"),
            ("Ctrl-A/E/U/K/W", "edit the line"),
        ]
        sections["Quick search (/)"] = [
            ("letters", "jump to a matching name"),
            ("Ctrl-S, Down", "next match"),
            ("Ctrl-R, Up", "previous match"),
        ]
        sections["Preview (v, then Tab)"] = [
            ("v", "switch text / hex"),
            ("w", "wrap / unwrap long lines"),
            ("Left, Right", "scroll sideways (unwrapped)"),
            ("i", "file information"),
            ("f", "full screen / panels"),
            ("arrows, PgUp/PgDn", "scroll"),
            ("Esc", "leave full screen, close"),
            ("q", "close"),
        ]
        sections["Anywhere"] = [
            ("F9, Alt-F...", "menu bar (Alt = Esc, letter)"),
            ("Esc v/n/p/</>", "scroll (Emacs style)"),
            ("Esc Esc", "show command output"),
            ("Esc, Ctrl-C", "cancel a copy or search"),
            ("Ctrl-C Ctrl-C", "quit"),
        ]
        if user:
            sections["Your keys (xc.conf)"] = user
        kw = min(
            max(len(k) for entries in sections.values() for k, _ in entries),
            16,
        )
        lines: list[str] = []
        for name, entries in sections.items():
            lines.append(name)
            for k, label in entries:
                lines.append(f"  {k:<{kw}}  {label}")
            lines.append("")
        lines.append("Keys and menus: ~/.xc/xc.conf (see README)")
        return lines

    def draw_help(self) -> None:
        h, w = self.scr.getmaxyx()
        lines = self.help_lines()
        # Split into columns at section boundaries.
        blocks: list[list[str]] = [[]]
        for line in lines:
            blocks[-1].append(line)
            if line == "":
                blocks.append([])
        col_w = max(text_width(line) for line in lines) + 2
        if (w - 6) // col_w < 2 and (w - 6) // 2 >= 48:
            col_w = (w - 6) // 2  # two columns; the longest lines are cut
        ncols = max(min((w - 6) // col_w, 3), 1)
        target = -(-len(lines) // ncols)
        cols: list[list[str]] = [[]]
        for block in blocks:
            if (
                cols[-1]
                and len(cols[-1]) + len(block) > target * 1.15
                and len(cols) < ncols
            ):
                cols.append([])
            cols[-1].extend(block)
        rows = max(len(c) for c in cols)
        box_w = min(col_w * len(cols) + 4, w)
        # At most as high as the PATH window.
        box_h = min(rows + 2, max(h - 4, 3))
        view = box_h - 2
        self.help_offset = min(self.help_offset, max(rows - view, 0))
        x0 = (w - box_w) // 2
        y0 = max((h - box_h) // 2, 1)
        self._draw_box(x0, y0, box_w, box_h, " Keys ")
        self._draw_shadow(x0, y0, box_w, box_h)
        attr = curses.color_pair(CP_MENU)
        attr_title = curses.color_pair(CP_HOTKEY) | curses.A_BOLD
        attr_key = curses.color_pair(CP_HELPKEY) | curses.A_BOLD
        for ci, col in enumerate(cols):
            cx = x0 + 2 + ci * col_w
            for ri in range(view):
                li = self.help_offset + ri
                if li >= len(col):
                    break
                line = col[li]
                a = attr_title if line and not line.startswith(" ") else attr
                self.draw_string(cx, y0 + 1 + ri, line, col_w - 1, a)
                if line.startswith("  "):
                    # "  <key>  <label>": key names have no double space
                    key = line[2:].split("  ", 1)[0]
                    kw = min(text_width(key), col_w - 3)
                    if kw > 0:
                        self.draw_string(cx + 2, y0 + 1 + ri, key, kw, attr_key)
        if rows > view:
            hint = (
                f" ↑↓ {self.help_offset + 1}-{self.help_offset + view}"
                f"/{rows} "
            )
            self.safe_addstr(
                y0 + box_h - 1,
                x0 + box_w - len(hint) - 2,
                hint,
                curses.color_pair(CP_FRAME),
            )

    def draw_progress(self) -> None:
        """Progress box of a copy/move/delete/download (Turbo Vision style
        dialog with a bar)."""
        info = self.progress_info
        if info is None:
            return
        h, w = self.scr.getmaxyx()
        box_w = min(64, w - 4)
        box_h = 8
        x0 = (w - box_w) // 2
        y0 = max((h - box_h) // 2, 1)
        attr = curses.color_pair(CP_MENU)
        self._draw_box(x0, y0, box_w, box_h, f" {info.title} ")
        self._draw_shadow(x0, y0, box_w, box_h)
        inner = box_w - 6
        self.draw_string(
            x0 + 3, y0 + 2, shorten_middle(info.text, inner), inner, attr
        )
        bar_y = y0 + 3
        if info.total > 0:
            frac = min(info.done / info.total, 1.0)
            filled = int(inner * frac)
            self.safe_addstr(
                bar_y, x0 + 3, "█" * filled, curses.color_pair(CP_INPUT)
            )
            self.safe_addstr(
                bar_y, x0 + 3 + filled, "░" * (inner - filled), attr
            )
            stats = f"{format_size(info.done)} of {format_size(info.total)}"
            stats += f"  {frac * 100:3.0f}%"
        else:
            self.safe_addstr(bar_y, x0 + 3, "░" * inner, attr)
            stats = format_size(info.done) if info.done else ""
        if info.rate > 0:
            stats += f"  {format_size(int(info.rate))}/s"
            if info.total > info.done:
                left = int((info.total - info.done) / info.rate)
                stats += f"  {left // 60}:{left % 60:02d} left"
        self.draw_string(x0 + 3, y0 + 4, stats, inner, attr)
        self.draw_string(
            x0 + 3, y0 + 5, "Esc or Ctrl-C cancels", inner, attr | curses.A_DIM
        )

    # -- Processes --

    def action_processes(self) -> None:
        self.proc_mode = True
        self.proc_focus = "filter"
        self.proc_filter = []
        self.proc_cursor = 0
        self.proc_offset = 0
        self.proc_env_offset = 0
        self.proc_env_cache = {}
        self.proc_kill_confirm = 0
        self.reload_processes()

    def reload_processes(self) -> None:
        procs = get_processes()
        ports = get_listen_ports()
        for p in procs:
            p.ports = ports.get(p.pid, [])
        self.proc_list = procs
        self.proc_env_cache = {}

    def current_proc_filtered(self) -> list[ProcInfo]:
        return filter_processes(self.proc_list, "".join(self.proc_filter))

    def selected_proc(self) -> ProcInfo | None:
        filtered = self.current_proc_filtered()
        if not filtered:
            return None
        if self.proc_cursor < 0:
            self.proc_cursor = 0
        if self.proc_cursor >= len(filtered):
            self.proc_cursor = len(filtered) - 1
        return filtered[self.proc_cursor]

    def draw_proc_modal(self) -> None:
        h, w = self.scr.getmaxyx()
        box_w = max(60, w - 4)
        box_h = max(20, h - 4)
        if box_w > w:
            box_w = w
        if box_h > h:
            box_h = h
        x0 = (w - box_w) // 2
        y0 = (h - box_h) // 2
        attr = curses.color_pair(CP_MENU)
        attr_title = curses.color_pair(CP_FRAME) | curses.A_BOLD
        attr_sel = curses.color_pair(CP_MENUSEL)
        attr_border = curses.color_pair(CP_FRAME)

        self._draw_box(x0, y0, box_w, box_h, "")

        title = " Processes "
        tx = x0 + (box_w - len(title)) // 2
        self.draw_string(tx, y0, title, len(title), attr_title)

        inner_x = x0 + 2
        inner_w = box_w - 4

        # Layout inside the box
        # row 0: filter
        # row 1: column headers
        # rows 2..list_end: process list
        # separator
        # full command: 2 lines
        # separator
        # env: rest
        filter_y = y0 + 2
        header_y = y0 + 4
        list_top = y0 + 5
        env_lines_reserve = max(6, box_h // 3)
        full_cmd_lines = 2
        # bottom area: list_bottom = box_h - 2 - env_lines - 1 (sep) - full_cmd - 1 (sep)
        bottom_info_height = env_lines_reserve + 1 + full_cmd_lines + 1
        list_bottom = y0 + box_h - 2 - bottom_info_height
        if list_bottom < list_top + 1:
            list_bottom = list_top + 1
        list_visible = list_bottom - list_top

        full_cmd_y = list_bottom + 1
        env_start_y = full_cmd_y + full_cmd_lines + 1

        # Filter row
        focus_mark = ">" if self.proc_focus == "filter" else " "
        filter_label = f"{focus_mark} Filter: "
        filter_text = "".join(self.proc_filter)
        self.draw_string(
            inner_x, filter_y, filter_label + filter_text, inner_w, attr
        )
        if self.proc_focus == "filter" and not self.proc_kill_confirm:
            cur_x = inner_x + len(filter_label) + len(filter_text)
            if cur_x < x0 + box_w - 1:
                self.cursor_pos = (filter_y, cur_x)

        # Column headers
        pid_w = 7
        user_w = 10
        ports_w = 14
        cmd_w = inner_w - pid_w - user_w - ports_w - 3
        if cmd_w < 10:
            cmd_w = 10
        header = (
            "PID".ljust(pid_w)
            + " "
            + "USER".ljust(user_w)
            + " "
            + "COMMAND".ljust(cmd_w)
            + " "
            + "PORTS".ljust(ports_w)
        )
        self.draw_string(inner_x, header_y, header, inner_w, attr_title)

        # Filtered list
        filtered = self.current_proc_filtered()
        if self.proc_cursor >= len(filtered):
            self.proc_cursor = max(0, len(filtered) - 1)
        if self.proc_cursor < 0:
            self.proc_cursor = 0
        if self.proc_cursor < self.proc_offset:
            self.proc_offset = self.proc_cursor
        if self.proc_cursor >= self.proc_offset + list_visible:
            self.proc_offset = self.proc_cursor - list_visible + 1
        if self.proc_offset < 0:
            self.proc_offset = 0

        for i in range(list_visible):
            idx = self.proc_offset + i
            if idx >= len(filtered):
                break
            p = filtered[idx]
            ports_str = ",".join(p.ports)
            row = (
                str(p.pid).rjust(pid_w - 1).ljust(pid_w)
                + " "
                + shorten_middle(p.user, user_w).ljust(user_w)
                + " "
                + shorten_middle(p.command, cmd_w).ljust(cmd_w)
                + " "
                + shorten_middle(ports_str, ports_w).ljust(ports_w)
            )
            style = (
                attr_sel
                if idx == self.proc_cursor and self.proc_focus == "list"
                else (
                    attr_sel | curses.A_DIM if idx == self.proc_cursor else attr
                )
            )
            self.draw_string(inner_x, list_top + i, row, inner_w, style)

        # Separator
        for i in range(inner_w):
            self.set_cell(
                inner_x + i, list_bottom, curses.ACS_HLINE, attr_border
            )

        sel = self.selected_proc()
        # Full command (may wrap up to full_cmd_lines)
        if sel:
            label = f"PID {sel.pid} ({sel.user}) "
            cmd_text = sel.command
            full = label + cmd_text
            for li in range(full_cmd_lines):
                seg = full[li * inner_w : (li + 1) * inner_w]
                self.draw_string(
                    inner_x,
                    full_cmd_y + li,
                    seg,
                    inner_w,
                    attr_title if li == 0 else attr,
                )

        # Env separator
        for i in range(inner_w):
            self.set_cell(
                inner_x + i, env_start_y - 1, curses.ACS_HLINE, attr_border
            )
        env_focus_mark = ">" if self.proc_focus == "env" else " "
        env_label = f"{env_focus_mark} Environment:"
        self.draw_string(inner_x, env_start_y, env_label, inner_w, attr_title)

        env_list_top = env_start_y + 1
        env_visible = (y0 + box_h - 1) - env_list_top - 1
        if env_visible < 0:
            env_visible = 0
        self._proc_env_count = 0
        if sel:
            pairs = self.proc_env_cache.get(sel.pid)
            if pairs is None:
                pairs = get_process_env(sel.pid, sel.command)
                self.proc_env_cache[sel.pid] = pairs
            pairs_sorted = sorted(pairs, key=lambda kv: kv[0])
            self._proc_env_count = len(pairs_sorted)
            if not pairs_sorted:
                self.proc_env_offset = 0
                self.draw_string(
                    inner_x,
                    env_list_top,
                    "(no environment available)",
                    inner_w,
                    attr | curses.A_DIM,
                )
            else:
                max_off = max(0, len(pairs_sorted) - env_visible)
                if self.proc_env_offset > max_off:
                    self.proc_env_offset = max_off
                if self.proc_env_offset < 0:
                    self.proc_env_offset = 0
                off = self.proc_env_offset
                for i in range(env_visible):
                    idx = off + i
                    if idx >= len(pairs_sorted):
                        break
                    k, v = pairs_sorted[idx]
                    line = f"{k}={v}"
                    self.draw_string(
                        inner_x,
                        env_list_top + i,
                        shorten_middle(line, inner_w),
                        inner_w,
                        attr,
                    )
                hidden_below = len(pairs_sorted) - off - env_visible
                if hidden_below > 0 and env_visible > 0:
                    more = f"... +{hidden_below} more"
                    self.draw_string(
                        inner_x,
                        env_list_top + env_visible - 1,
                        shorten_middle(more, inner_w),
                        inner_w,
                        attr | curses.A_DIM,
                    )
                if off > 0:
                    up_hint = f"^ +{off} above"
                    self.draw_string(
                        x0 + box_w - 2 - len(up_hint),
                        env_start_y,
                        up_hint,
                        len(up_hint),
                        attr | curses.A_DIM,
                    )

        # Footer hints
        self.draw_hints(
            x0 + box_w - 2,
            y0 + box_h - 1,
            [
                ("Tab", "Focus"),
                ("k", "Kill"),
                ("Ctrl-R", "Refresh"),
                ("Esc", "Close"),
            ],
            x0 + 2,
        )

        # Kill confirm overlay on the bottom line
        if self.proc_kill_confirm:
            msg = f" Kill -9 PID {self.proc_kill_confirm}? (y/N) "
            mx = x0 + (box_w - len(msg)) // 2
            self.draw_string(
                mx,
                y0 + box_h - 1,
                msg,
                len(msg),
                curses.color_pair(CP_ERR) | curses.A_BOLD,
            )

    def handle_proc_key(self, key: int) -> None:
        if self.proc_kill_confirm:
            if key in (ord("y"), ord("Y")):
                pid = self.proc_kill_confirm
                self.proc_kill_confirm = 0
                try:
                    os.kill(pid, 9)
                    self.show_info(f"sent SIGKILL to pid {pid}")
                except OSError as e:
                    self.set_error(f"kill {pid} failed: {e}")
                self.reload_processes()
            else:
                self.proc_kill_confirm = 0
            return

        if key == 27:  # ESC
            self.proc_mode = False
            return
        if key == 9:  # Tab: cycle filter -> list -> env -> filter
            order = ["filter", "list", "env"]
            try:
                i = order.index(self.proc_focus)
            except ValueError:
                i = 0
            self.proc_focus = order[(i + 1) % len(order)]
            if self.proc_focus == "env":
                self.proc_env_offset = 0
            return

        page = 10

        # Navigation keys behave per-focus for scrolling
        if self.proc_focus == "env":
            env_count = self._proc_env_count
            if key == curses.KEY_UP or key == 16:  # Ctrl-P
                self.proc_env_offset = max(0, self.proc_env_offset - 1)
                return
            if key == curses.KEY_DOWN or key == 14:  # Ctrl-N
                self.proc_env_offset = min(
                    max(0, env_count - 1), self.proc_env_offset + 1
                )
                return
            if key in (curses.KEY_PPAGE, curses.KEY_LEFT, 21):
                self.proc_env_offset = max(0, self.proc_env_offset - page)
                return
            if key in (curses.KEY_NPAGE, curses.KEY_RIGHT, 4):
                self.proc_env_offset = min(
                    max(0, env_count - 1), self.proc_env_offset + page
                )
                return
            if key == curses.KEY_HOME or key == 1:
                self.proc_env_offset = 0
                return
            if key == curses.KEY_END or key == 5:
                self.proc_env_offset = max(0, env_count - 1)
                return
            if key == 18:  # Ctrl-R
                self.reload_processes()
                return
            if key == 11:  # Ctrl-K
                sel = self.selected_proc()
                if sel:
                    self.proc_kill_confirm = sel.pid
                return
            if key in (curses.KEY_BACKSPACE, 127, 8):
                if self.proc_filter:
                    self.proc_filter.pop()
                    self.proc_cursor = 0
                    self.proc_offset = 0
                return
            if is_text(key):
                ch = chr(key)
                if ch == "k":
                    sel = self.selected_proc()
                    if sel:
                        self.proc_kill_confirm = sel.pid
                    return
                if ch == "/":
                    self.proc_focus = "filter"
                    return
                # Other printable switches to filter
                self.proc_focus = "filter"
                self.proc_filter.append(ch)
                self.proc_cursor = 0
                self.proc_offset = 0
            return

        filtered = self.current_proc_filtered()

        if key == curses.KEY_UP or key == 16:  # Ctrl-P
            self.proc_cursor = max(0, self.proc_cursor - 1)
            self.proc_env_offset = 0
            return
        if key == curses.KEY_DOWN or key == 14:  # Ctrl-N
            self.proc_cursor = min(len(filtered) - 1, self.proc_cursor + 1)
            self.proc_env_offset = 0
            return
        if key in (curses.KEY_PPAGE, curses.KEY_LEFT, 21):  # PgUp / Ctrl-U
            self.proc_cursor = max(0, self.proc_cursor - page)
            self.proc_env_offset = 0
            return
        if key in (curses.KEY_NPAGE, curses.KEY_RIGHT, 4):  # PgDn / Ctrl-D
            self.proc_cursor = min(len(filtered) - 1, self.proc_cursor + page)
            self.proc_env_offset = 0
            return
        if key == curses.KEY_HOME or key == 1:  # Home / Ctrl-A
            self.proc_cursor = 0
            self.proc_env_offset = 0
            return
        if key == curses.KEY_END or key == 5:  # End / Ctrl-E
            self.proc_cursor = max(0, len(filtered) - 1)
            self.proc_env_offset = 0
            return
        if key == 18:  # Ctrl-R
            self.reload_processes()
            return
        if key == 11:  # Ctrl-K
            sel = self.selected_proc()
            if sel:
                self.proc_kill_confirm = sel.pid
            return
        if key in (curses.KEY_BACKSPACE, 127, 8):
            if self.proc_filter:
                self.proc_filter.pop()
                self.proc_cursor = 0
                self.proc_offset = 0
                self.proc_env_offset = 0
            return

        if is_text(key):
            ch = chr(key)
            if self.proc_focus == "list":
                if ch == "k":
                    sel = self.selected_proc()
                    if sel:
                        self.proc_kill_confirm = sel.pid
                    return
                if ch == "/":
                    self.proc_focus = "filter"
                    return
                # Any other printable switches to filter and appends
                self.proc_focus = "filter"
            self.proc_filter.append(ch)
            self.proc_cursor = 0
            self.proc_offset = 0
            self.proc_env_offset = 0

    # -- PATH viewer --

    def action_path_viewer(self) -> None:
        self.path_mode = True
        self.path_exe_mode = False
        self.path_entries = list_path_entries()
        self.path_cursor = 0
        self.path_offset = 0
        self.path_exe_list = []
        self.path_exe_cursor = 0
        self.path_exe_offset = 0
        self.path_exe_path = ""
        self.path_filter = []
        self.path_exe_filter = []

    def current_path_filtered(self) -> list[PathEntry]:
        return filter_path_entries(self.path_entries, "".join(self.path_filter))

    def current_exe_filtered(self) -> list[str]:
        return filter_names(self.path_exe_list, "".join(self.path_exe_filter))

    def _draw_filter_row(self, x: int, y: int, w: int, buf: list[str]) -> None:
        """The `> Filter: ...` line of a list modal, with the text cursor."""
        label = "> Filter: "
        text = "".join(buf)
        self.draw_string(x, y, label + text, w, curses.color_pair(CP_MENU))
        cur_x = x + len(label) + text_width(text)
        if cur_x < x + w:
            self.cursor_pos = (y, cur_x)

    def _draw_shadow(self, x0: int, y0: int, box_w: int, box_h: int) -> None:
        """Turbo Vision shadow: the cells right of and below the box keep
        their text but turn dark gray on black."""
        h, w = self.scr.getmaxyx()
        sh = curses.color_pair(CP_SHADOW)

        def darken(y: int, x: int, n: int) -> None:
            if y < 0 or y >= h or x >= w:
                return
            n = min(n, w - x)
            if n <= 0:
                return
            try:
                self.scr.chgat(y, x, n, sh)
            except curses.error:
                pass

        for dy in range(1, box_h + 1):
            darken(y0 + dy, x0 + box_w, 2)
        darken(y0 + box_h, x0 + 2, box_w)

    def _draw_box(
        self,
        x0: int,
        y0: int,
        box_w: int,
        box_h: int,
        title: str,
        attr: int | None = None,
        double: bool = True,
    ) -> None:
        """Filled window with a frame (double unless double=False) and a
        centered title."""
        if attr is None:
            attr = curses.color_pair(CP_MENU)
        attr_border = attr
        if attr == curses.color_pair(CP_MENU):
            attr_border = curses.color_pair(CP_FRAME)
        attr_title = attr_border | curses.A_BOLD
        fr = self.FRAME_DOUBLE if double else self.FRAME_SINGLE
        inner = max(box_w - 2, 0)
        for dy in range(box_h):
            self.draw_string(x0, y0 + dy, "", box_w, attr)
        self.safe_addstr(
            y0, x0, fr["tl"] + fr["h"] * inner + fr["tr"], attr_border
        )
        for dy in range(1, box_h - 1):
            self.safe_addstr(y0 + dy, x0, fr["v"], attr_border)
            self.safe_addstr(y0 + dy, x0 + box_w - 1, fr["v"], attr_border)
        self.safe_addstr(
            y0 + box_h - 1,
            x0,
            fr["bl"] + fr["h"] * inner + fr["br"],
            attr_border,
        )
        if title:
            tx = x0 + (box_w - text_width(title)) // 2
            self.safe_addstr(y0, tx, title, attr_title)

    def draw_dialog(self) -> None:
        h, w = self.scr.getmaxyx()
        nf = len(self.dlg_labels)
        nc = len(self.dlg_checks)
        nb = len(self.dlg_buttons)
        has_msg = bool(self.dlg_message)
        msg_lines = self.dlg_message.split("\n") if has_msg else []
        maxlabel = max([len(l) for l in self.dlg_labels], default=0)

        btn_texts = [
            f" {b} ".center(max(len(b) + 2, 10)) for b in self.dlg_buttons
        ]
        buttons_w = sum(len(t) + 1 for t in btn_texts) + 2 * max(nb - 1, 0)

        longest = max((len(f) for f in self.dlg_fields), default=0)
        desired_input = min(max(46, longest + 3), max(w - maxlabel - 16, 20))
        field_w = (maxlabel + 1 + desired_input + 3) if nf else 0
        checks_w = max((len(c[0]) + 5 for c in self.dlg_checks), default=0)
        title_disp = f" {self.dlg_title} "
        inner_need = max(
            max((text_width(l) for l in msg_lines), default=0),
            field_w,
            checks_w,
            buttons_w,
            len(title_disp) + 6,
        )
        box_w = max(min(inner_need + 6, w - 4), 24)

        # Interior row layout (offsets from the first interior row).
        interior = 1  # top padding
        msg_r = -1
        if has_msg:
            msg_r = interior
            interior += len(msg_lines) + 1
        field_rs: list[int] = []
        for _ in range(nf):
            field_rs.append(interior)
            interior += 1
        check_rs: list[int] = []
        if nc:
            if nf:
                interior += 1
            for _ in range(nc):
                check_rs.append(interior)
                interior += 1
        if nf or nc:
            interior += 1  # blank before the buttons
        btn_r = interior
        interior += 2  # buttons and their shadow
        box_h = interior + 2

        x0 = (w - box_w) // 2
        y0 = (h - box_h) // 2
        if x0 + box_w + 2 > w:
            x0 = w - box_w - 2
        if y0 + box_h + 1 > h:
            y0 = h - box_h - 1
        x0 = max(0, x0)
        y0 = max(0, y0)

        base = CP_DLG_RED if self.dlg_danger else CP_MENU
        attr = curses.color_pair(base)
        attr_field = curses.color_pair(CP_INPUT)
        attr_btn = curses.color_pair(CP_BUTTON)
        attr_btn_sel = curses.color_pair(CP_BUTTONSEL) | curses.A_BOLD
        attr_btn_key = curses.color_pair(CP_BUTTONKEY) | curses.A_BOLD
        attr_btn_shadow = curses.color_pair(
            CP_BTNSHADOW_RED if self.dlg_danger else CP_BTNSHADOW
        )

        self._draw_box(x0, y0, box_w, box_h, title_disp, attr)
        self._draw_shadow(x0, y0, box_w, box_h)
        # Close box, as on every Turbo Vision window (Esc closes).
        attr_close = attr if self.dlg_danger else curses.color_pair(CP_FRAME)
        self.safe_addstr(y0, x0 + 2, "[■]", attr_close | curses.A_BOLD)

        interior_x = x0 + 3
        interior_w = box_w - 6
        row_y = y0 + 1

        if has_msg:
            for i, ml in enumerate(msg_lines):
                if self.dlg_center:  # message box: centered plain text
                    la = attr
                    ml = " " * max((interior_w - text_width(ml)) // 2, 0) + ml
                else:
                    la = (attr | curses.A_BOLD) if i == 0 else attr
                self.draw_string(
                    interior_x, row_y + msg_r + i, ml, interior_w, la
                )

        input_x = interior_x + maxlabel + 1
        input_w = max(interior_w - maxlabel - 1, 1)
        self.cursor_pos = None
        focused_fy = -1
        for i, fr in enumerate(field_rs):
            fy = row_y + fr
            if self.dlg_labels[i]:
                self.draw_string(
                    interior_x, fy, self.dlg_labels[i], maxlabel, attr
                )
            has_hist = (
                bool(self.dlg_hist_keys[i])
                if i < len(self.dlg_hist_keys)
                else False
            )
            fw = input_w - 3 if has_hist else input_w
            text = "".join(self.dlg_fields[i])
            cur = self.dlg_cursors[i]
            view = 0
            if cur > fw - 1:
                view = cur - fw + 1
            visible = text[view : view + fw]
            self.draw_string(input_x, fy, " " + visible, fw, attr_field)
            if view > 0:
                self.safe_addstr(fy, input_x, "◄", attr_field)
            if len(text) - view > fw - 1:
                self.safe_addstr(fy, input_x + fw - 1, "►", attr_field)
            if has_hist:
                # Turbo Vision history button next to the input line.
                # The half blocks round the green arrow off against the
                # dialog background (green on gray), so no dark edges.
                attr_side = curses.color_pair(
                    CP_HISTSIDE_RED if self.dlg_danger else CP_HISTSIDE
                )
                self.safe_addstr(fy, input_x + fw, "▐", attr_side)
                self.safe_addstr(
                    fy, input_x + fw + 1, "↓", curses.color_pair(CP_BUTTON)
                )
                self.safe_addstr(fy, input_x + fw + 2, "▌", attr_side)
            if self.dlg_focus == i:
                self.cursor_pos = (fy, input_x + 1 + (cur - view))
                focused_fy = fy

        for ci, cr in enumerate(check_rs):
            cy = row_y + cr
            label, on = self.dlg_checks[ci]
            focused = self.dlg_focus == nf + ci
            ca = attr | curses.A_BOLD if focused else attr
            self.draw_string(
                interior_x,
                cy,
                f" [{'X' if on else ' '}] {label}",
                interior_w,
                ca,
            )
            if focused:
                self.cursor_pos = (cy, interior_x + 2)

        # Buttons with Turbo Vision shadows, centered.
        bx = interior_x + max((interior_w - buttons_w) // 2, 0)
        by = row_y + btn_r
        for bi, t in enumerate(btn_texts):
            focused = self.dlg_focus == nf + nc + bi
            battr = attr_btn_sel if focused else attr_btn
            self.safe_addstr(by, bx, t, battr)
            label = self.dlg_buttons[bi]
            kx = bx + t.index(label[0]) if label else bx
            if label:
                self.safe_addstr(by, kx, label[0], attr_btn_key)
            self.safe_addstr(by, bx + len(t), "▄", attr_btn_shadow)
            self.safe_addstr(by + 1, bx + 1, "▀" * len(t), attr_btn_shadow)
            bx += len(t) + 3

        # History list for the focused field, opened by Down (drawn on
        # top, below the box).
        if (
            focused_fy >= 0
            and self._dlg_history_open()
            and not self._dlg_on_button()
            and not self._dlg_on_check()
        ):
            items = self._dlg_history_items()
            if items:
                self._draw_dlg_history(
                    input_x, y0, box_w, box_h, input_w, items
                )

    def _draw_dlg_history(
        self,
        list_x: int,
        y0: int,
        box_w: int,
        box_h: int,
        list_w: int,
        items: list[str],
    ) -> None:
        h, w = self.scr.getmaxyx()
        n = len(items)
        list_w = min(max(list_w, 10), w - list_x - 3)
        list_y = y0 + box_h + 1  # below the dialog and its shadow
        if list_y + n + 2 > h:  # not enough room below → above the box
            list_y = max(1, y0 - n - 1)
        self._draw_box(
            list_x - 1, list_y - 1, list_w + 2, n + 2, " History ", double=False
        )
        self._draw_shadow(list_x - 1, list_y - 1, list_w + 2, n + 2)
        attr = curses.color_pair(CP_MENU)
        attr_sel = curses.color_pair(CP_MENUSEL)
        for i, item in enumerate(items):
            ry = list_y + i
            if ry < 0 or ry >= h:
                continue
            style = attr_sel if i == self.dlg_hist_idx else attr
            shown = " " + shorten_middle(item, list_w - 1)
            self.draw_string(list_x, ry, shown, list_w, style)

    def draw_path_modal(self) -> None:
        h, w = self.scr.getmaxyx()
        box_w = min(max(60, w - 8), w)
        box_h = min(max(15, h - 4), h)
        x0 = (w - box_w) // 2
        y0 = (h - box_h) // 2
        self._draw_box(x0, y0, box_w, box_h, " PATH ")

        attr = curses.color_pair(CP_MENU)
        attr_sel = curses.color_pair(CP_MENUSEL)
        attr_err = curses.color_pair(CP_ERR) | curses.A_BOLD

        inner_x = x0 + 2
        inner_w = box_w - 4
        list_top = y0 + 4
        list_bottom = y0 + box_h - 2
        list_visible = max(list_bottom - list_top, 1)
        query = "".join(self.path_filter)
        if not self.path_exe_mode:
            self._draw_filter_row(inner_x, y0 + 2, inner_w, self.path_filter)
        else:
            self.draw_string(
                inner_x, y0 + 2, "> Filter: " + query, inner_w, attr
            )

        entries = self.current_path_filtered()
        if not entries:
            self.draw_string(
                inner_x,
                list_top,
                "(no matches)" if self.path_entries else "(empty PATH)",
                inner_w,
                attr | curses.A_DIM,
            )
        if self.path_cursor >= len(entries):
            self.path_cursor = max(0, len(entries) - 1)
        if self.path_cursor < self.path_offset:
            self.path_offset = self.path_cursor
        if self.path_cursor >= self.path_offset + list_visible:
            self.path_offset = self.path_cursor - list_visible + 1
        if self.path_offset < 0:
            self.path_offset = 0

        count_w = 12
        path_w = inner_w - count_w - 1

        for i in range(list_visible):
            idx = self.path_offset + i
            if idx >= len(entries):
                break
            e = entries[idx]
            if e.exists:
                if query.strip():
                    # how many of its executables match by name
                    n = len(filter_names(e.names, query))
                    info = f"{n} of {e.count}"
                else:
                    info = f"{e.count} files"
                style = attr_sel if idx == self.path_cursor else attr
            else:
                info = "missing"
                style = (
                    attr_sel
                    if idx == self.path_cursor
                    else (attr | curses.A_DIM)
                )
            row = (
                shorten_middle(e.path, path_w).ljust(path_w)
                + " "
                + info.rjust(count_w)
            )
            if not e.exists and idx != self.path_cursor:
                self.draw_string(inner_x, list_top + i, row, inner_w, attr_err)
            else:
                self.draw_string(inner_x, list_top + i, row, inner_w, style)

        footer = (
            f" {len(entries)} of {len(self.path_entries)} dirs "
            if query
            else f" {len(entries)} dirs "
        )
        self.draw_string(x0 + 2, y0 + box_h - 1, footer, len(footer), attr)
        self.draw_hints(
            x0 + box_w - 2,
            y0 + box_h - 1,
            [("Enter", "Executables"), ("Ctrl-W", "Clear"), ("Esc", "Close")],
            x0 + 2 + len(footer) + 1,
        )
        # Draw executables sub-modal on top if active
        if self.path_exe_mode:
            self.draw_path_exe_modal()

    def draw_path_exe_modal(self) -> None:
        h, w = self.scr.getmaxyx()
        box_w = min(max(60, w - 12), w)
        box_h = min(max(15, h - 6), h)
        x0 = (w - box_w) // 2
        y0 = (h - box_h) // 2
        title = f" {shorten_middle(self.path_exe_path, box_w - 4)} "
        self._draw_box(x0, y0, box_w, box_h, title)

        attr = curses.color_pair(CP_MENU)
        attr_sel = curses.color_pair(CP_MENUSEL)

        inner_x = x0 + 2
        inner_w = box_w - 4
        list_top = y0 + 4
        list_bottom = y0 + box_h - 2
        list_visible = max(list_bottom - list_top, 1)
        self._draw_filter_row(inner_x, y0 + 2, inner_w, self.path_exe_filter)

        exes = self.current_exe_filtered()
        if self.path_exe_cursor >= len(exes):
            self.path_exe_cursor = max(0, len(exes) - 1)
        if self.path_exe_cursor < self.path_exe_offset:
            self.path_exe_offset = self.path_exe_cursor
        if self.path_exe_cursor >= self.path_exe_offset + list_visible:
            self.path_exe_offset = self.path_exe_cursor - list_visible + 1
        if self.path_exe_offset < 0:
            self.path_exe_offset = 0

        if not exes:
            self.draw_string(
                inner_x,
                list_top,
                "(no matches)" if self.path_exe_list else "(no executables)",
                inner_w,
                attr | curses.A_DIM,
            )
        else:
            for i in range(list_visible):
                idx = self.path_exe_offset + i
                if idx >= len(exes):
                    break
                name = exes[idx]
                style = attr_sel if idx == self.path_exe_cursor else attr
                self.draw_string(
                    inner_x,
                    list_top + i,
                    shorten_middle(name, inner_w),
                    inner_w,
                    style,
                )

        footer = (
            f" {len(exes)} of {len(self.path_exe_list)} executables "
            if self.path_exe_filter
            else f" {len(exes)} executables "
        )
        self.draw_string(x0 + 2, y0 + box_h - 1, footer, len(footer), attr)
        self.draw_hints(
            x0 + box_w - 2,
            y0 + box_h - 1,
            [("Ctrl-W", "Clear"), ("Esc", "Back")],
            x0 + 2 + len(footer) + 1,
        )

    def handle_path_key(self, key: int) -> None:
        if self.path_exe_mode:
            self._handle_path_exe_key(key)
            return

        page = 10
        entries = self.current_path_filtered()

        if key == 27:  # ESC
            self.path_mode = False
            return
        if key in (curses.KEY_ENTER, 10, 13):
            if 0 <= self.path_cursor < len(entries):
                e = entries[self.path_cursor]
                if e.exists:
                    self.path_exe_path = e.path
                    self.path_exe_list = list_executables(e.path)
                    self.path_exe_cursor = 0
                    self.path_exe_offset = 0
                    self.path_exe_filter = []
                    self.path_exe_mode = True
            return
        if key in (curses.KEY_UP, 16):
            self.path_cursor = max(0, self.path_cursor - 1)
            return
        if key in (curses.KEY_DOWN, 14):
            self.path_cursor = min(len(entries) - 1, self.path_cursor + 1)
            return
        if key in (curses.KEY_PPAGE, curses.KEY_LEFT, 21):
            self.path_cursor = max(0, self.path_cursor - page)
            return
        if key in (curses.KEY_NPAGE, curses.KEY_RIGHT, 4):
            self.path_cursor = min(len(entries) - 1, self.path_cursor + page)
            return
        if key in (curses.KEY_HOME, 1):
            self.path_cursor = 0
            return
        if key in (curses.KEY_END, 5):
            self.path_cursor = max(0, len(entries) - 1)
            return
        if key == 18:  # Ctrl-R
            self.path_entries = list_path_entries()
            return
        if edit_filter(self.path_filter, key):
            self.path_cursor = 0
            self.path_offset = 0

    def _handle_path_exe_key(self, key: int) -> None:
        page = 10
        exes = self.current_exe_filtered()
        if key == 27:  # ESC
            self.path_exe_mode = False
            return
        if key in (curses.KEY_UP, 16):
            self.path_exe_cursor = max(0, self.path_exe_cursor - 1)
            return
        if key in (curses.KEY_DOWN, 14):
            self.path_exe_cursor = min(len(exes) - 1, self.path_exe_cursor + 1)
            return
        if key in (curses.KEY_PPAGE, curses.KEY_LEFT, 21):
            self.path_exe_cursor = max(0, self.path_exe_cursor - page)
            return
        if key in (curses.KEY_NPAGE, curses.KEY_RIGHT, 4):
            self.path_exe_cursor = min(
                len(exes) - 1, self.path_exe_cursor + page
            )
            return
        if key in (curses.KEY_HOME, 1):
            self.path_exe_cursor = 0
            return
        if key in (curses.KEY_END, 5):
            self.path_exe_cursor = max(0, len(exes) - 1)
            return
        if edit_filter(self.path_exe_filter, key):
            self.path_exe_cursor = 0
            self.path_exe_offset = 0

    # -- Env viewer --

    def action_env_viewer(self) -> None:
        self.envv_mode = True
        self.envv_list = list_current_env()
        self.envv_cursor = 0
        self.envv_offset = 0
        self.envv_filter = []

    def current_env_filtered(self) -> list[tuple[str, str]]:
        return filter_env(self.envv_list, "".join(self.envv_filter))

    def draw_env_modal(self) -> None:
        h, w = self.scr.getmaxyx()
        box_w = min(max(60, w - 4), w)
        box_h = min(max(20, h - 2), h)
        x0 = (w - box_w) // 2
        y0 = (h - box_h) // 2
        self._draw_box(x0, y0, box_w, box_h, " Environment ")

        attr = curses.color_pair(CP_MENU)
        attr_title = curses.color_pair(CP_FRAME) | curses.A_BOLD
        attr_sel = curses.color_pair(CP_MENUSEL)

        inner_x = x0 + 2
        inner_w = box_w - 4

        # Layout: filter, blank, list ... separator ... full value area
        full_area_h = max(4, box_h // 4)
        filter_y = y0 + 2
        list_top = y0 + 4
        list_bottom = y0 + box_h - 2 - full_area_h - 1
        if list_bottom < list_top + 1:
            list_bottom = list_top + 1
        list_visible = list_bottom - list_top

        self._draw_filter_row(inner_x, filter_y, inner_w, self.envv_filter)

        entries = self.current_env_filtered()
        if not entries:
            self.draw_string(
                inner_x,
                list_top,
                "(no matches)" if self.envv_list else "(empty)",
                inner_w,
                attr | curses.A_DIM,
            )
        if self.envv_cursor >= len(entries):
            self.envv_cursor = max(0, len(entries) - 1)
        if self.envv_cursor < 0:
            self.envv_cursor = 0
        if self.envv_cursor < self.envv_offset:
            self.envv_offset = self.envv_cursor
        if self.envv_cursor >= self.envv_offset + list_visible:
            self.envv_offset = self.envv_cursor - list_visible + 1
        if self.envv_offset < 0:
            self.envv_offset = 0

        for i in range(list_visible):
            idx = self.envv_offset + i
            if idx >= len(entries):
                break
            k, v = entries[idx]
            line = f"{k}={v}"
            style = attr_sel if idx == self.envv_cursor else attr
            self.draw_string(
                inner_x,
                list_top + i,
                shorten_middle(line, inner_w),
                inner_w,
                style,
            )

        # Separator
        for i in range(inner_w):
            self.set_cell(
                inner_x + i, list_bottom, curses.ACS_HLINE, attr | curses.A_DIM
            )

        # Full value of selected var (wrapped across full_area_h lines)
        full_y = list_bottom + 1
        if entries:
            k, v = entries[self.envv_cursor]
            self.draw_string(inner_x, full_y, k, inner_w, attr_title)
            for li in range(full_area_h - 1):
                seg = v[li * inner_w : (li + 1) * inner_w]
                if not seg and li > 0:
                    break
                self.draw_string(inner_x, full_y + 1 + li, seg, inner_w, attr)
            # Indicator if value truncated beyond full_area_h - 1 lines
            shown_chars = (full_area_h - 1) * inner_w
            if len(v) > shown_chars:
                more = f"... +{len(v) - shown_chars} chars"
                self.draw_string(
                    x0 + box_w - 2 - len(more),
                    full_y + full_area_h - 1,
                    more,
                    len(more),
                    attr | curses.A_DIM,
                )

        footer = (
            f" {len(entries)} of {len(self.envv_list)} vars "
            if self.envv_filter
            else f" {len(entries)} vars "
        )
        self.draw_string(x0 + 2, y0 + box_h - 1, footer, len(footer), attr)
        self.draw_hints(
            x0 + box_w - 2,
            y0 + box_h - 1,
            [("Ctrl-W", "Clear"), ("Ctrl-R", "Refresh"), ("Esc", "Close")],
            x0 + 2 + len(footer) + 1,
        )

    def handle_env_key(self, key: int) -> None:
        page = 10
        entries = self.current_env_filtered()
        if key == 27:  # ESC
            self.envv_mode = False
            return
        if key in (curses.KEY_UP, 16):
            self.envv_cursor = max(0, self.envv_cursor - 1)
            return
        if key in (curses.KEY_DOWN, 14):
            self.envv_cursor = min(len(entries) - 1, self.envv_cursor + 1)
            return
        if key in (curses.KEY_PPAGE, curses.KEY_LEFT, 21):
            self.envv_cursor = max(0, self.envv_cursor - page)
            return
        if key in (curses.KEY_NPAGE, curses.KEY_RIGHT, 4):
            self.envv_cursor = min(len(entries) - 1, self.envv_cursor + page)
            return
        if key in (curses.KEY_HOME, 1):
            self.envv_cursor = 0
            return
        if key in (curses.KEY_END, 5):
            self.envv_cursor = max(0, len(entries) - 1)
            return
        if key == 18:  # Ctrl-R
            self.envv_list = list_current_env()
            return
        if edit_filter(self.envv_filter, key):
            self.envv_cursor = 0
            self.envv_offset = 0

    # -- Key handling --

    def cmd_insert_string(self, s: str) -> None:
        chars = list(s)
        self.cmd_line = (
            self.cmd_line[: self.cmd_cursor]
            + chars
            + self.cmd_line[self.cmd_cursor :]
        )
        self.cmd_cursor += len(chars)

    def handle_dialog_key(self, key: int) -> None:
        nf = len(self.dlg_labels)
        nc = len(self.dlg_checks)
        nb = len(self.dlg_buttons)
        total = nf + nc + nb
        if total == 0:
            self.close_dialog()
            return

        if self._dlg_history_open():
            # The history list has the keys: Enter keeps the entry, Esc
            # brings the typed text back, both close only the list.
            if key == 27:
                self._dlg_history_close(restore=True)
                return
            if key in (curses.KEY_ENTER, 10, 13):
                self._dlg_history_close(restore=False)
                return
        if key == 27:  # ESC
            log.debug("dialog %r closed (Esc)", self.dlg_title)
            self.close_dialog()
            return
        if key in (curses.KEY_ENTER, 10, 13):
            if self._dlg_on_button():
                self._dlg_activate_button(self.dlg_focus - nf - nc)
            else:
                self._dlg_confirm()
            return
        if key == 9:  # Tab
            self.dlg_focus = (self.dlg_focus + 1) % total
            self.dlg_hist_idx = -1
            return
        if key == curses.KEY_BTAB:  # Shift-Tab
            self.dlg_focus = (self.dlg_focus - 1) % total
            self.dlg_hist_idx = -1
            return

        if self._dlg_on_check():
            ci = self.dlg_focus - nf
            if key == 32:
                self.dlg_checks[ci][1] = not self.dlg_checks[ci][1]
            elif key == curses.KEY_UP and self.dlg_focus > 0:
                self.dlg_focus -= 1
            elif key == curses.KEY_DOWN:
                self.dlg_focus += 1
            return

        if self._dlg_on_button():
            bi = self.dlg_focus - nf - nc
            if key == curses.KEY_LEFT and bi > 0:
                self.dlg_focus -= 1
            elif key == curses.KEY_RIGHT and bi < nb - 1:
                self.dlg_focus += 1
            elif key == curses.KEY_UP and nf + nc > 0:
                self.dlg_focus = nf + nc - 1
            elif key == ord(" "):
                self._dlg_activate_button(bi)
            elif is_text(key):
                ch = chr(key).lower()
                for i, b in enumerate(self.dlg_buttons):
                    if b[:1].lower() == ch:
                        self._dlg_activate_button(i)
                        break
            return

        # Focus is on a text field.
        fi = self.dlg_focus
        if key == curses.KEY_UP:
            if self._dlg_history_open():
                self._dlg_history_up()
            elif fi > 0:
                self.dlg_focus -= 1
            return
        if key == curses.KEY_DOWN:
            if not self._dlg_history_down() and self.dlg_focus < total - 1:
                self.dlg_focus += 1
            return

        edit = self.dlg_fields[fi]
        cur = self.dlg_cursors[fi]
        if key in (curses.KEY_BACKSPACE, 127, 8):
            self.dlg_hist_idx = -1
            if cur > 0:
                self.dlg_fields[fi] = edit[: cur - 1] + edit[cur:]
                self.dlg_cursors[fi] = cur - 1
        elif key == curses.KEY_LEFT:
            if cur > 0:
                self.dlg_cursors[fi] = cur - 1
        elif key == curses.KEY_RIGHT:
            if cur < len(edit):
                self.dlg_cursors[fi] = cur + 1
        elif key == 1:  # Ctrl-A
            self.dlg_cursors[fi] = 0
        elif key == 5:  # Ctrl-E
            self.dlg_cursors[fi] = len(edit)
        elif key == 21:  # Ctrl-U
            self.dlg_hist_idx = -1
            self.dlg_fields[fi] = edit[cur:]
            self.dlg_cursors[fi] = 0
        elif key == 11:  # Ctrl-K
            self.dlg_hist_idx = -1
            self.dlg_fields[fi] = edit[:cur]
        elif key == curses.KEY_DC:
            self.dlg_hist_idx = -1
            self.dlg_fields[fi] = edit[:cur] + edit[cur + 1 :]
        elif key == curses.KEY_HOME:
            self.dlg_cursors[fi] = 0
        elif key == curses.KEY_END:
            self.dlg_cursors[fi] = len(edit)
        elif is_text(key):
            self.dlg_hist_idx = -1
            ch = chr(key)
            self.dlg_fields[fi] = edit[:cur] + [ch] + edit[cur:]
            self.dlg_cursors[fi] = cur + 1

    def handle_menu_key(self, key: int) -> None:
        menu = self.menus.get(self.menu_active)
        if not menu or not menu.items:
            self.close_menus()
            return
        n = len(menu.items)
        on_bar = self.menu_bar >= 0 and not self.menu_stack
        if key == 27:
            self.pop_menu()
        elif key in (curses.KEY_F0 + 9, curses.KEY_F0 + 10):
            self.close_menus()
        elif key in (curses.KEY_UP, 16):
            self.menu_cursor = (self.menu_cursor - 1) % n
            self._menu_skip_separators(-1)
        elif key in (curses.KEY_DOWN, 14):
            self.menu_cursor = (self.menu_cursor + 1) % n
            self._menu_skip_separators(1)
        elif key in (curses.KEY_HOME, curses.KEY_PPAGE):
            self.menu_cursor = 0
            self._menu_skip_separators(1)
        elif key in (curses.KEY_END, curses.KEY_NPAGE):
            self.menu_cursor = n - 1
            self._menu_skip_separators(-1)
        elif key == curses.KEY_LEFT:
            if on_bar:
                self.open_bar(self.menu_bar - 1)
            elif self.menu_stack:
                self.pop_menu()
        elif key == curses.KEY_RIGHT:
            item = menu.items[self.menu_cursor]
            if item.submenu:
                self.exec_menu_item(item)
            elif self.menu_bar >= 0:
                self.open_bar(self.menu_bar + 1)
        elif key in (curses.KEY_ENTER, 10, 13):
            self.exec_menu_item(menu.items[self.menu_cursor])
        elif is_text(key):
            ch = chr(key)
            for item in menu.items:
                if item.key and item.key == ch:
                    self.exec_menu_item(item)
                    return
            for item in menu.items:  # letters are case-insensitive
                if item.key and item.key.lower() == ch.lower():
                    self.exec_menu_item(item)
                    return

    def handle_search_key(self, key: int) -> None:
        if key == 27:
            self.search_mode = False
            self.search_query = []
        elif key in (curses.KEY_ENTER, 10, 13):
            self.search_mode = False
            self.search_query = []
            p = self.panels[self.active]
            f = p.selected_file()
            if f and f.name != "..":
                if f.is_dir() or p.is_dir_link(f):
                    p.enter()
                else:
                    self.cmd_mode = 1
                    self.cmd_line = list(quote_if_needed(f.name))
                    self.cmd_cursor = len(self.cmd_line)
        elif key in (curses.KEY_BACKSPACE, 127, 8):
            if self.search_query:
                self.search_query.pop()
                self.search_navigate()
        elif key in (19, curses.KEY_DOWN):  # Ctrl-S / Down: next match
            self.search_step(1)
        elif key in (18, curses.KEY_UP):  # Ctrl-R / Up: previous match
            self.search_step(-1)
        elif is_text(key):
            self.search_query.append(chr(key))
            self.search_navigate()
        else:
            # Any other key ends the search and does its usual job.
            self.search_mode = False
            self.search_query = []
            self.handle_key(key)

    def search_matches(self) -> list[int]:
        """Indexes of files whose name contains the query (any case)."""
        q = "".join(self.search_query).lower()
        p = self.panels[self.active]
        if not q:
            return []
        return [
            i
            for i, f in enumerate(p.files)
            if f.name != ".." and q in f.name.lower()
        ]

    def search_navigate(self) -> None:
        """Jump to the first name starting with the query, else to the
        first name containing it."""
        p = self.panels[self.active]
        prefix = "".join(self.search_query).lower()
        if not prefix:
            return
        for i, f in enumerate(p.files):
            if f.name.lower().startswith(prefix):
                p.move_to(i)
                return
        matches = self.search_matches()
        if matches:
            p.move_to(matches[0])

    def search_step(self, step: int) -> None:
        p = self.panels[self.active]
        matches = self.search_matches()
        if not matches:
            return
        if step > 0:
            later = [i for i in matches if i > p.cursor]
            p.move_to(later[0] if later else matches[0])
        else:
            earlier = [i for i in matches if i < p.cursor]
            p.move_to(earlier[-1] if earlier else matches[-1])

    # -- Command line editing --

    def cmd_history_step(self, step: int) -> None:
        """Ctrl-P (step 1, older) / Ctrl-N (step -1, newer) in the command
        line, readline style; past the newest entry restores the text."""
        if not self.cmd_history:
            return
        if self.cmd_walk_idx < 0:
            if step < 0:
                return
            self.cmd_line_saved = list(self.cmd_line)
        idx = self.cmd_walk_idx + step
        if idx >= len(self.cmd_history):
            return
        self.cmd_walk_idx = idx
        if idx < 0:
            self.cmd_line = list(self.cmd_line_saved)
        else:
            self.cmd_line = list(self.cmd_history[idx])
        self.cmd_cursor = len(self.cmd_line)

    def handle_cmd_search_key(self, key: int) -> None:
        """Ctrl-R reverse incremental search through the command history."""
        q = self.cmd_search if self.cmd_search is not None else []
        if key == 18:  # Ctrl-R again: older match
            self._cmd_search_find(self.cmd_search_idx + 1)
        elif key in (27, 7):  # ESC / Ctrl-G: cancel
            self.cmd_search = None
            self.cmd_line = list(self.cmd_line_saved)
            self.cmd_cursor = len(self.cmd_line)
        elif key in (curses.KEY_ENTER, 10, 13):
            self.cmd_search = None
            self.exec_command()
        elif key in (curses.KEY_BACKSPACE, 127, 8):
            if q:
                q.pop()
            self._cmd_search_find(0)
        elif is_text(key):
            q.append(chr(key))
            self._cmd_search_find(max(self.cmd_search_idx, 0))
        else:
            # Accept the match and edit it.
            self.cmd_search = None
            self.handle_cmd_key(key)

    def _cmd_search_find(self, start: int) -> None:
        q = "".join(self.cmd_search or [])
        for i in range(max(start, 0), len(self.cmd_history)):
            if q in self.cmd_history[i]:
                self.cmd_search_idx = i
                self.cmd_line = list(self.cmd_history[i])
                self.cmd_cursor = len(self.cmd_line)
                self.cmd_search_failed = False
                return
        self.cmd_search_failed = True

    def completion_candidates(
        self,
    ) -> tuple[str, str, list[tuple[str, bool]]] | None:
        """(search dir, typed name prefix, sorted (name, is_dir) matches)
        for the word before the cursor, or None when there is no word."""
        line = "".join(self.cmd_line[: self.cmd_cursor])
        i = len(line)
        while i > 0 and not (
            line[i - 1] == " " and line[i - 2 : i - 1] != "\\"
        ):
            i -= 1
        word = line[i:]
        if not word:
            return None
        raw = re.sub(r"\\(.)", r"\1", word)
        first_word = not line[:i].strip()
        expanded = expand_home(raw)
        dir_part, prefix = os.path.split(expanded)
        search_dir = os.path.join(self.shell_cwd(), dir_part)
        cands: dict[str, bool] = {}
        try:
            for name in os.listdir(search_dir):
                if name.startswith(prefix) and (
                    prefix.startswith(".") or not name.startswith(".")
                ):
                    cands[name] = os.path.isdir(os.path.join(search_dir, name))
        except OSError:
            pass
        if first_word and "/" not in raw:
            for d in os.environ.get("PATH", "").split(os.pathsep):
                try:
                    for name in os.listdir(d or "."):
                        if name.startswith(prefix):
                            cands.setdefault(name, False)
                except OSError:
                    continue
        return search_dir, prefix, sorted(cands.items())

    def complete_cmd(self) -> None:
        """Tab: complete the path (or, for the first word, the command)
        before the cursor; with nothing typed, insert the file name. More
        than one match opens the completion popup."""
        p = self.panels[self.active]
        self.cmd_completions = []
        found = self.completion_candidates()
        if found is None:
            f = p.selected_file()
            if f and f.name != "..":
                self.cmd_insert_string(quote_if_needed(f.name))
            return
        _, prefix, names = found
        if not names:
            return
        if len(names) == 1:
            name, is_dir = names[0]
            add = name[len(prefix) :]
            self.cmd_insert_string(shell_escape(add) + ("/" if is_dir else " "))
            return
        common = os.path.commonprefix([n for n, _ in names])
        self.cmd_insert_string(shell_escape(common[len(prefix) :]))
        self.cmd_completions = names
        self.comp_typed = common
        self.comp_cursor = 0
        self.comp_offset = 0
        log.debug("completion popup: %d matches for %r", len(names), common)

    def refresh_completions(self) -> None:
        """Narrow the open popup after the line changed; close it when the
        word is gone or nothing matches."""
        found = self.completion_candidates()
        if not found or not found[2]:
            self.cmd_completions = []
            return
        _, prefix, names = found
        self.cmd_completions = names
        self.comp_typed = prefix
        self.comp_cursor = 0
        self.comp_offset = 0

    def handle_completion_key(self, key: int) -> bool:
        """Keys of the completion popup. False: the key goes on to the
        command line (which then narrows the popup)."""
        n = len(self.cmd_completions)
        page = 10
        if key == 27:  # Esc: back to the command line
            self.cmd_completions = []
        elif key in (curses.KEY_UP, 16):
            self.comp_cursor = (self.comp_cursor - 1) % n
        elif key in (curses.KEY_DOWN, 14, 9):  # Tab cycles too
            self.comp_cursor = (self.comp_cursor + 1) % n
        elif key == curses.KEY_BTAB:
            self.comp_cursor = (self.comp_cursor - 1) % n
        elif key == curses.KEY_PPAGE:
            self.comp_cursor = max(0, self.comp_cursor - page)
        elif key == curses.KEY_NPAGE:
            self.comp_cursor = min(n - 1, self.comp_cursor + page)
        elif key == curses.KEY_HOME:
            self.comp_cursor = 0
        elif key == curses.KEY_END:
            self.comp_cursor = n - 1
        elif key in (curses.KEY_ENTER, 10, 13):
            name, is_dir = self.cmd_completions[self.comp_cursor]
            self.cmd_completions = []
            if name.startswith(self.comp_typed):
                add = name[len(self.comp_typed) :]
                self.cmd_insert_string(
                    shell_escape(add) + ("/" if is_dir else " ")
                )
        else:
            return False
        return True

    def handle_cmd_key(self, key: int) -> None:
        p = self.panels[self.active]
        if self.cmd_completions:
            if self.handle_completion_key(key):
                return
            # Editing keys change the line, then narrow the popup.
            if key in (curses.KEY_BACKSPACE, 127, 8) or (
                is_text(key) and chr(key).isprintable()
            ):
                self.handle_cmd_key_line(key)
                self.refresh_completions()
                return
            self.cmd_completions = []
        self.handle_cmd_key_line(key)

    def handle_cmd_key_line(self, key: int) -> None:
        p = self.panels[self.active]
        if self.cmd_search is not None:
            self.handle_cmd_search_key(key)
            return
        if key != 16 and key != 14:
            self.cmd_walk_idx = -1
        if key == 18:  # Ctrl-R: reverse search through the history
            if self.cmd_history:
                self.cmd_search = []
                self.cmd_search_idx = 0
                self.cmd_search_failed = False
                self.cmd_line_saved = list(self.cmd_line)
            return
        if key == 27:
            if self.cmd_hist_mode:
                self.cmd_hist_mode = False
                self.cmd_line = list(self.cmd_line_saved)
                self.cmd_cursor = len(self.cmd_line)
                self.cmd_hist_idx = -1
                return
            # Read next key with timeout to detect ESC+key vs bare ESC
            self.scr.timeout(500)
            try:
                next_key = self.scr.get_wch()
            except curses.error:
                next_key = None
            self.scr.timeout(-1)
            if next_key is None:
                # Bare ESC → exit cmd mode
                self.cmd_mode = 0
                self.cmd_hist_mode = False
                return
            next_key = to_key(next_key)
            if next_key in (curses.KEY_ENTER, 10, 13):
                if p.tagged:
                    names = [
                        quote_if_needed(f.name)
                        for f in p.files
                        if p.tagged.get(f.name)
                    ]
                    self.cmd_insert_string(" ".join(names))
                else:
                    f = p.selected_file()
                    if f and f.name != "..":
                        self.cmd_insert_string(quote_if_needed(f.name))
            elif next_key == ord("h"):
                if self.cmd_history:
                    self.cmd_hist_mode = True
                    self.cmd_hist_idx = 0
                    self.cmd_hist_offset = 0
                    self.cmd_line_saved = list(self.cmd_line)
                    self.cmd_line = list(self.cmd_history[0])
                    self.cmd_cursor = len(self.cmd_line)
            return

        if self.cmd_hist_mode:
            if key == curses.KEY_UP:
                if self.cmd_hist_idx > 0:
                    self.cmd_hist_idx -= 1
                    self.cmd_line = list(self.cmd_history[self.cmd_hist_idx])
                    self.cmd_cursor = len(self.cmd_line)
            elif key == curses.KEY_DOWN:
                if self.cmd_hist_idx < len(self.cmd_history) - 1:
                    self.cmd_hist_idx += 1
                    self.cmd_line = list(self.cmd_history[self.cmd_hist_idx])
                    self.cmd_cursor = len(self.cmd_line)
            elif key in (curses.KEY_ENTER, 10, 13):
                self.cmd_hist_mode = False
            else:
                self.cmd_hist_mode = False
                self.cmd_hist_idx = -1
                if is_text(key):
                    self.cmd_insert_string(chr(key))
            return

        if key in (curses.KEY_ENTER, 10, 13):
            self.exec_command()
        elif key == 9:  # Tab
            self.complete_cmd()
        elif key == 16:  # Ctrl-P
            self.cmd_history_step(1)
        elif key == 14:  # Ctrl-N
            self.cmd_history_step(-1)
        elif key == curses.KEY_DC:
            if self.cmd_cursor < len(self.cmd_line):
                del self.cmd_line[self.cmd_cursor]
        elif key == curses.KEY_HOME:
            self.cmd_cursor = 0
        elif key == curses.KEY_END:
            self.cmd_cursor = len(self.cmd_line)
        elif key == 23:  # Ctrl-W: delete the word before the cursor
            i = self.cmd_cursor
            while i > 0 and self.cmd_line[i - 1] == " ":
                i -= 1
            while i > 0 and self.cmd_line[i - 1] != " ":
                i -= 1
            del self.cmd_line[i : self.cmd_cursor]
            self.cmd_cursor = i
        elif key == curses.KEY_UP:
            p.move_to(p.cursor - 1)
        elif key == curses.KEY_DOWN:
            p.move_to(p.cursor + 1)
        elif key in (curses.KEY_BACKSPACE, 127, 8):
            if self.cmd_cursor > 0:
                self.cmd_line = (
                    self.cmd_line[: self.cmd_cursor - 1]
                    + self.cmd_line[self.cmd_cursor :]
                )
                self.cmd_cursor -= 1
        elif key == curses.KEY_LEFT:
            if self.cmd_cursor > 0:
                self.cmd_cursor -= 1
        elif key == curses.KEY_RIGHT:
            if self.cmd_cursor < len(self.cmd_line):
                self.cmd_cursor += 1
        elif key == 1:  # Ctrl-A
            self.cmd_cursor = 0
        elif key == 5:  # Ctrl-E
            self.cmd_cursor = len(self.cmd_line)
        elif key == 21:  # Ctrl-U
            self.cmd_line = self.cmd_line[self.cmd_cursor :]
            self.cmd_cursor = 0
        elif key == 11:  # Ctrl-K
            self.cmd_line = self.cmd_line[: self.cmd_cursor]
        elif is_text(key):
            self.cmd_insert_string(chr(key))

    def show_main_screen(self) -> None:
        """Switch to main screen to see command output."""
        log.debug("main screen")
        curses.endwin()
        sys.stdout.write("\n--- press ESC or Ctrl-O to return ---\n")
        sys.stdout.flush()
        fd = sys.stdin.fileno()
        old_attr = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            while True:
                ch = sys.stdin.read(1)
                if not ch:
                    break
                c = ord(ch)
                if c == 15:  # Ctrl-O
                    break
                if c == 27:  # ESC
                    # Bare ESC vs escape sequence
                    r, _, _ = select.select([fd], [], [], 0.05)
                    if not r:
                        break
                    # Consume escape sequence
                    while r:
                        sys.stdin.read(1)
                        r, _, _ = select.select([fd], [], [], 0.01)
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attr)
        self.scr.refresh()
        curses.raw()

    def handle_meta(self, key: int) -> None:
        log.debug("key Esc %s", key_name(key))
        p = self.panels[self.active]
        page_size = max(1, p.visible_rows)
        if is_text(key):
            ch = chr(key)
            # Alt-F, Alt-E, ... open the menu bar (Esc then the letter).
            for i, (title, _) in enumerate(self.MENU_BAR):
                if ch == title[0].lower():
                    self.open_bar(i)
                    return
            if ch == "v":
                p.move_to(p.cursor - page_size)
            elif ch == "n":
                p.scroll(1)
            elif ch == "p":
                p.scroll(-1)
            elif ch == "<":
                p.move_to(0)
            elif ch == ">":
                p.move_to(len(p.files) - 1)

    def handle_key(self, key: int) -> None:
        if self.help_mode:
            self.handle_help_key(key)
            return
        if self.dlg_active:
            self.handle_dialog_key(key)
            return
        if self.proc_mode:
            self.handle_proc_key(key)
            return
        if self.path_mode:
            self.handle_path_key(key)
            return
        if self.envv_mode:
            self.handle_env_key(key)
            return
        if self.menu_active:
            self.handle_menu_key(key)
            return
        if self.search_mode:
            self.handle_search_key(key)
            return
        if self.cmd_mode > 0:
            self.handle_cmd_key(key)
            return
        preview = self.panels[self.active].preview
        if preview:
            self.handle_preview_key(key, preview)
            return

        # ESC + key → meta combo, ESC ESC → main screen
        if key == 27:
            self.scr.timeout(500)
            try:
                next_key = self.scr.get_wch()
            except curses.error:
                next_key = None
            self.scr.timeout(-1)
            if next_key is not None:
                next_key = to_key(next_key)
                if next_key == 27:
                    self.show_main_screen()
                else:
                    self.handle_meta(next_key)
            return

        # Keymaps added by editing the script (add_keymap) come first.
        if is_text(key) and chr(key) in self.keymaps:
            log.debug("key %s -> keymap", key_name(key))
            self.keymaps[chr(key)]()
            return
        target = self.keytab.get(key)
        if target:
            log.debug("key %s -> %s", key_name(key), target)
            self.run_target(target)
        else:
            log.debug("key %s: not bound", key_name(key))

    # Actions that work while the active panel shows a preview. The others
    # would act on the file list hidden behind it.
    PREVIEW_ACTIONS = (
        "switch-panel",
        "swap-panels",
        "reload",
        "main-screen",
        "processes",
        "path-viewer",
        "env-viewer",
        "toggle-theme",
        "help",
        "quit",
    )

    def handle_preview_key(self, key: int, v: Preview) -> None:
        """Keys of a preview in the active panel; the scrolling keys are
        the ones bound to the cursor actions of a file list."""
        if v.full and key == 27:
            v.full = False
            return
        if key == 27 or (is_text(key) and chr(key) == "q"):
            self.panels[self.active].preview = None
            return
        if is_text(key) and chr(key) == "f":
            v.full = not v.full
            return
        if is_text(key) and chr(key) in "vV":
            v.toggle_mode()
            return
        if is_text(key) and chr(key) == "i":
            v.toggle_info()
            return
        if is_text(key) and chr(key) == "w":
            if not (v.info or v.note or v.hex):
                self.preview_wrap = v.wrap = not v.wrap
            return
        target = self.keytab.get(key, "")
        if target in ("switch-panel", "swap-panels"):
            v.full = False  # show the file list that is going to be active
        v = v.info or v  # the page to scroll
        if v.scrolls_sideways() and key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            step = 8 if key == curses.KEY_RIGHT else -8
            v.left = max(v.left + step, 0)  # the end is clamped when drawn
            return
        half = max(v.rows // 2, 1)
        steps = {
            "up": -1,
            "down": 1,
            "page-up": -v.rows,
            "page-down": v.rows,
            "half-page-up": -half,
            "half-page-down": half,
        }
        if target in steps:
            v.scroll_to(v.top + steps[target])
        elif key == 32:
            v.scroll_to(v.top + v.rows)
        elif target == "top":
            v.scroll_to(0)
        elif target == "bottom":
            v.scroll_to(1 << 30)  # clamped when drawn
        elif target in self.PREVIEW_ACTIONS:
            self.run_target(target)
        else:
            log.debug("key %s: not used in a preview", key_name(key))

    def handle_help_key(self, key: int) -> None:
        if key in (curses.KEY_UP, 16):
            self.help_offset -= 1
        elif key in (curses.KEY_DOWN, 14):
            self.help_offset += 1
        elif key in (curses.KEY_PPAGE, curses.KEY_LEFT):
            self.help_offset -= 10
        elif key in (curses.KEY_NPAGE, curses.KEY_RIGHT, 32):
            self.help_offset += 10
        elif key == curses.KEY_HOME:
            self.help_offset = 0
        elif key == curses.KEY_END:
            self.help_offset = 1 << 30
        else:
            self.help_mode = False
        self.help_offset = max(0, self.help_offset)

    def run(self) -> None:
        self.scr.keypad(True)
        self.scr.timeout(-1)
        curses.set_escdelay(25)
        curses.raw()
        while True:
            self.flush_messages()
            self.draw()
            self.scr.refresh()
            # Wake up periodically while an OAuth login is live so the
            # remaining time in the panel header keeps counting down.
            timeout = 30000 if OAUTH_SESSIONS else -1
            # A preview follows the cursor once no key is waiting, so that
            # a held arrow key is not slowed down by reading every file.
            stale = self.stale_preview()
            if stale:
                fs = self.panels[self.active].fs
                local = isinstance(fs, (LocalFS, GrepFS))
                timeout = 0 if local else PREVIEW_FOLLOW_DELAY
            self.scr.timeout(timeout)
            try:
                key = self.scr.get_wch()
            except curses.error:
                if stale:
                    self.follow_preview()
                continue
            key = to_key(key)
            if key == 3:  # Ctrl-C
                if self.ctrl_c_pending:
                    self.do_save_state()
                    break
                self.ctrl_c_pending = True
                self.hint = "press Ctrl-C again to terminate"
                continue
            if key == curses.KEY_RESIZE:
                h, w = self.scr.getmaxyx()
                log.debug("resize %dx%d", w, h)
                continue  # redrawn at the new size
            self.ctrl_c_pending = False
            self.hint = ""
            self.err_msg = ""
            self.refresh_config()
            try:
                self.handle_key(key)
            except OpCancelled:
                # Safety net: every transfer catches its own cancel.
                self.op_cancelled = False
                self.end_progress()
                self.show_info("cancelled")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def pick_theme(saved: AppState | None) -> str:
    """Theme from ``XC_THEME``, then the saved state, then the default."""
    env = os.environ.get("XC_THEME", "").strip().lower()
    if env in THEMES:
        return env
    if saved and saved.theme in THEMES:
        return saved.theme
    return THEMES[0]


def disable_terminal_rep() -> bool:
    """ncurses before 6.1 sends a run of identical non-ASCII characters
    with the terminal's `rep` capability as `%c` with the code point cut
    to one byte, so a line of `═` (U+2550) shows as `PPPP` and `─` (U+2500)
    as NULs that leave holes. Clear `rep` in the loaded terminfo entry
    (found by the pointer `tigetstr` returns) so ncurses writes the
    characters themselves. Returns True if it was cleared."""
    if curses.ncurses_version >= (6, 1):
        return False
    try:
        import ctypes

        lib = ctypes.CDLL(None)
        lib.tigetstr.restype = ctypes.c_void_p
        lib.tigetstr.argtypes = [ctypes.c_char_p]
        rep = lib.tigetstr(b"rep")
        if not rep or rep == ctypes.c_void_p(-1).value:
            return False
        term = ctypes.c_void_p.in_dll(lib, "cur_term").value
        if not term:
            return False
        # TERMINAL starts with TERMTYPE: term_names, str_table, Booleans,
        # Numbers, Strings (char **).
        strings = ctypes.cast(
            term + 4 * ctypes.sizeof(ctypes.c_void_p),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
        )[0]
        for i in range(1024):
            if strings[i] == rep:
                strings[i] = None
                log.info(
                    "disabled terminfo rep (ncurses %s)", curses.ncurses_version
                )
                return True
    except Exception as e:
        log.info("cannot disable terminfo rep: %s", e)
    return False


def main(stdscr: curses.window, dirs: list[str]) -> None:
    rep_off = disable_terminal_rep()
    saved = load_state()
    theme = pick_theme(saved)
    init_colors(theme)
    h, w = stdscr.getmaxyx()
    log.info(
        "screen %dx%d colors=%d pairs=%d can_change_color=%s theme=%s "
        "rep_disabled=%s state=%s",
        w,
        h,
        curses.COLORS,
        curses.COLOR_PAIRS,
        curses.can_change_color(),
        theme,
        rep_off,
        "loaded" if saved else "none",
    )
    curses.curs_set(0)

    home = str(Path.home())
    cwd = os.getcwd() or home

    active = saved.active if saved and saved.active in (0, 1) else 0
    paths = [cwd, home] if active == 0 else [home, cwd]
    if saved:
        for side, path in enumerate(saved.panels[:2]):
            if path and os.path.isdir(path):
                paths[side] = path
    if dirs:
        paths[active] = dirs[0]
    if len(dirs) > 1:
        paths[1 - active] = dirs[1]

    app = App(stdscr, paths[0], paths[1], saved)
    app.theme = theme
    # Menus and keys come from App.define_actions/build_menus and
    # ~/.xc/xc.conf ("keys", "menus", "bookmarks"); see the README.
    app.run()


def _parse_version(text: str) -> tuple[int, ...]:
    import re

    m = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not m:
        return (0,)
    return tuple(int(x) for x in m.group(1).split("."))


REMOTE_URL = "https://raw.githubusercontent.com/begoon/xc/main/xc.py"


def _fetch_remote() -> str:
    print(f"fetching {REMOTE_URL} ...")
    try:
        with urllib.request.urlopen(REMOTE_URL) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        sys.exit(f"download failed: {e}")


def self_update() -> None:
    exe = Path(sys.argv[0]).resolve()
    prev = exe.with_name("xc.prev")
    remote_text = _fetch_remote()
    remote_version = _parse_version(remote_text)
    local_version = _parse_version(exe.read_text())
    rv = ".".join(str(x) for x in remote_version)
    lv = ".".join(str(x) for x in local_version)
    if remote_version <= local_version:
        print(f"already up to date (local {lv}, remote {rv})")
        return
    shutil.copy2(exe, prev)
    exe.write_text(remote_text, encoding="utf-8")
    os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR | stat.S_IXGRP)
    print(f"updated {lv} -> {rv}, previous version saved to {prev}")


def entry():
    args = sys.argv[1:]
    if args and args[0] == "-u":
        self_update()
        sys.exit(0)
    if any(a.startswith("-") for a in args) or len(args) > 2:
        sys.exit(f"usage: {Path(sys.argv[0]).name} [-u] [folder1 [folder2]]")
    dirs: list[str] = []
    for a in args:
        d = os.path.abspath(os.path.expanduser(a))
        if not os.path.isdir(d):
            sys.exit(f"not a directory: {a}")
        dirs.append(d)
    init_logging()
    log_startup(dirs)
    reason = "quit"
    try:
        curses.wrapper(main, dirs)
    except (SystemExit, KeyboardInterrupt) as e:
        reason = type(e).__name__
    except BaseException:
        reason = "crash"  # the traceback is logged by sys.excepthook
        raise
    finally:
        log.info("exit (%s)", reason)
        oauth_logout_all()
        remove_temp_copies()


if __name__ == "__main__":
    entry()
