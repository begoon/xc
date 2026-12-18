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
# ]
# ///
"""xc - two-panel console file manager."""

from __future__ import annotations

import bz2
import curses
import errno
import fnmatch
import gzip
import io
import json
import logging
import lzma
import os
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import termios
import time
import tty
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "0.2.55"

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
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        msg = record.getMessage()
        return f"{ts} {record.levelname} {msg}"


def init_logging() -> None:
    log_path = xc_dir() / "xc.log"
    truncate_log(log_path)
    handler = logging.FileHandler(str(log_path), mode="a")
    handler.setFormatter(LogFormatter())
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)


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


def render_file(f: VFile, width: int, dir_size: int = -1) -> str:
    if f.mod_time:
        dt = datetime.fromtimestamp(f.mod_time)
        date_str = dt.strftime("%y-%m-%d %H:%M")
    else:
        date_str = "             "
    size_width = 6
    name_ext_width = width - 23
    if name_ext_width < 1:
        name_ext_width = 1

    prefix = " "
    if f.is_dir():
        if dir_size >= 0:
            size_str = format_size(dir_size).rjust(size_width)
        else:
            size_str = "<DIR>".rjust(size_width)
        name_ext = pad_or_truncate(f.name + "/", name_ext_width)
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

    return prefix + name_ext + " " + size_str + " " + date_str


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
    path = Path.home() / ".xc" / "xc.conf"
    try:
        st = path.stat()
    except OSError:
        _user_assoc_cache = None
        return []
    stamp = (st.st_mtime_ns, st.st_size)
    if _user_assoc_cache is not None and _user_assoc_cache[0] == stamp:
        return _user_assoc_cache[1]
    try:
        conf = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise OSError(f"xc.conf: {e}") from e
    items = conf.get("associations", []) if isinstance(conf, dict) else None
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
            raise OSError(f"not a directory: {path}")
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
        body = data.read()
        self.client.put_object(Bucket=self.bucket, Key=path, Body=body)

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
        buf = io.BytesIO()
        blob.download_to_file(buf)
        buf.seek(0)
        return buf

    def write_file(self, path: str, data: io.IOBase) -> None:
        if not self.client:
            raise OSError("GCS not connected")
        bucket = self.client.bucket(self.bucket_name)
        blob = bucket.blob(path)
        blob.upload_from_file(data)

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
        buf = io.BytesIO(resp.data.content)
        return buf

    def write_file(self, path: str, data: io.IOBase) -> None:
        if not self.client:
            raise OSError("OCI not connected")
        body = data.read()
        self.client.put_object(self.namespace, self.bucket, path, body)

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
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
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
            data, mimetype="application/octet-stream", resumable=True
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


DROPBOX_UPLOAD_CHUNK = 32 * 1024 * 1024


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
        try:
            return io.BytesIO(resp.content)
        finally:
            resp.close()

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


class SSHFS(VFS):
    """SSH virtual filesystem using the ``ssh`` executable."""

    label = "SSH"

    def get_metadata(self, path: str) -> FileMetadata:
        # ls output rounds timestamps and loses special permission bits.
        # Use lstat so links are copied as links, including dangling ones.
        script = (
            "import json, os, stat, sys; p=sys.argv[1]; s=os.lstat(p); "
            "assert stat.S_ISREG(s.st_mode) or stat.S_ISDIR(s.st_mode) or stat.S_ISLNK(s.st_mode), 'unsupported special file'; "
            "print(json.dumps(dict(mode=stat.S_IMODE(s.st_mode), "
            "atime_ns=s.st_atime_ns, mtime_ns=s.st_mtime_ns, "
            "link_target=os.readlink(p) if stat.S_ISLNK(s.st_mode) else None)))"
        )
        result = self._run(
            f"python3 -c {shlex.quote(script)} {shlex.quote(path)}"
        )
        return FileMetadata(**json.loads(result))

    def set_metadata(self, path: str, metadata: FileMetadata) -> None:
        script = (
            "import json, os, sys; p=sys.argv[1]; m=json.loads(sys.argv[2]); "
            "link=os.path.islink(p)\n"
            "if m['mode'] is not None and (not link or os.chmod in os.supports_follow_symlinks): os.chmod(p,m['mode'],follow_symlinks=False)\n"
            "if m['mtime_ns'] is not None:\n"
            " a=m['atime_ns'] if m['atime_ns'] is not None else m['mtime_ns']\n"
            " os.utime(p, ns=(a,m['mtime_ns']), follow_symlinks=False)\n"
        )
        payload = json.dumps(vars(metadata))
        self._run(
            f"python3 -c {shlex.quote(script)} {shlex.quote(path)} {shlex.quote(payload)}"
        )

    def write_symlink(self, path: str, target: str) -> None:
        script = (
            "import os, sys; p=sys.argv[1]; "
            "os.unlink(p) if os.path.lexists(p) else None; "
            "os.symlink(sys.argv[2],p)"
        )
        self._run(
            f"python3 -c {shlex.quote(script)} {shlex.quote(path)} {shlex.quote(target)}"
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

    def _run(self, cmd: str, *, timeout: int = 30) -> str:
        args = self._ssh_args() + [cmd]
        r = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout
        )
        if r.returncode != 0:
            raise OSError(r.stderr.strip() or f"ssh command failed: {cmd}")
        return r.stdout

    def _run_bytes(
        self,
        cmd: str,
        *,
        timeout: int = 60,
        stdin: bytes | None = None,
    ) -> bytes:
        args = self._ssh_args() + [cmd]
        r = subprocess.run(
            args,
            capture_output=True,
            input=stdin,
            timeout=timeout,
        )
        if r.returncode != 0:
            raise OSError(r.stderr.decode(errors="replace").strip())
        return r.stdout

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
        q = path.replace("'", "'\\''")
        data = self._run_bytes(f"cat '{q}'")
        return io.BytesIO(data)

    def write_file(self, path: str, data: io.IOBase) -> None:
        content = data.read()
        if isinstance(content, str):
            content = content.encode()
        script = (
            "import os, shutil, stat, sys, tempfile\n"
            "p=sys.argv[1]\n"
            "if os.path.exists(p) and not os.path.islink(p):\n"
            " with open(p,'wb') as out: shutil.copyfileobj(sys.stdin.buffer,out)\n"
            " sys.exit(0)\n"
            "fd,tmp=tempfile.mkstemp(prefix='.xc-copy-',dir=os.path.dirname(os.path.abspath(p)))\n"
            "try:\n"
            " with os.fdopen(fd,'wb') as out: shutil.copyfileobj(sys.stdin.buffer,out)\n"
            " os.replace(tmp,p)\n"
            "finally:\n"
            " if os.path.lexists(tmp): os.unlink(tmp)\n"
        )
        self._run_bytes(
            f"python3 -c {shlex.quote(script)} {shlex.quote(path)}",
            stdin=content,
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
        self.on_exec = on_exec
        self.on_run = on_run
        self.on_progress = on_progress
        self.files: list[VFile] = []
        self.cursor = 0
        self.offset = 0
        self.stack: list[VFSEntry] = []
        self.tagged: dict[str, bool] = {}
        self.dir_sizes: dict[str, int] = {}
        self.load_dir()

    def report_error(self, err: Exception) -> None:
        log.error("panel error path=%s err=%s", self.path, err)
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
        try:
            files = self.fs.read_dir(self.path)
        except Exception as e:
            self.report_error(e)
            # Keep ".." so the user can still navigate back out of an
            # unreadable directory instead of being trapped.
            self.files = base
            return
        self.files = base + files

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
            try:
                new_fs = probe.enter(header, full_path, cwd=self.path)
            except Exception as e:
                self.report_error(e)
                return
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
            self.on_run(assoc.cmd, assoc.fire_and_forget)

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
        try:
            with os.fdopen(fd, "wb") as out, self.fs.read_file(src) as inp:
                shutil.copyfileobj(inp, out)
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
            try:
                new_fs = probe.enter(header, path, cwd=self.path)
            except Exception as e:
                self.report_error(e)
                return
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
        cur, off = self.cursor, self.offset
        self.load_dir()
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
    label: str
    action: Callable[[], None]


@dataclass
class Menu:
    name: str
    items: list[MenuItem] = field(default_factory=list)


@dataclass
class MenuState:
    name: str
    cursor: int
    offset: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def read_header(path: str, n: int) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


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


def is_interactive_cmd(cmd: str) -> bool:
    parts = cmd.split()
    if not parts:
        return False
    return os.path.basename(parts[0]) in INTERACTIVE_CMDS


def calc_dir_size(path: str) -> int:
    total = 0
    for dirpath, _dirs, filenames in os.walk(path):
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


def filter_processes(procs: list[ProcInfo], query: str) -> list[ProcInfo]:
    tokens = [w for w in query.lower().split() if w]
    includes: list[str] = []
    excludes: list[str] = []
    for t in tokens:
        if t.startswith("-") and len(t) > 1:
            excludes.append(t[1:])
        else:
            includes.append(t)
    if not includes and not excludes:
        return procs
    out = []
    for p in procs:
        hay = (
            p.command.lower()
            + " "
            + " ".join(p.ports).lower()
            + " "
            + str(p.pid)
            + " "
            + p.user.lower()
        )
        if all(w in hay for w in includes) and not any(
            w in hay for w in excludes
        ):
            out.append(p)
    return out


@dataclass
class PathEntry:
    path: str
    exists: bool
    count: int


def _count_executables(expanded: str) -> int:
    count = 0
    try:
        names = os.listdir(expanded)
    except OSError:
        return 0
    for name in names:
        full = os.path.join(expanded, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o111):
            count += 1
    return count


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
        entries.append(
            PathEntry(path=p, exists=True, count=_count_executables(expanded))
        )
    return entries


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
        }
    for pair, (fg, bg) in pairs.items():
        curses.init_pair(pair, fg, bg)


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------


class App:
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
        self.grep_mode = 0  # 0=off, 1=file pattern, 2=search string
        self.grep_sensitive = True
        self.grep_with_grep = False
        self.grep_edit: list[str] = []
        self.grep_cursor = 0
        self.grep_file_pattern = ""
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
        self.dlg_action: Callable[[list[str]], None] | None = None
        self.dlg_hist_keys: list[str] = []  # history key per field ("" = none)
        self.dlg_hist_idx = -1
        self.dlg_saved: list[str] = []
        self.menus: dict[str, Menu] = {}
        self.menu_active = ""
        self.menu_cursor = 0
        self.menu_offset = 0
        self.menu_stack: list[MenuState] = []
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

        if saved:
            self.input_history = saved.input_history
            self.cmd_history = saved.cmd_history
            if saved.active in (0, 1):
                self.active = saved.active
            for side, p in enumerate(self.panels):
                if saved.panels[side : side + 1] == [p.path]:
                    p.restore_place(saved.cursors[side], saved.offsets[side])

    # -- Menus --

    def add_menu(self, name: str, items: list[MenuItem]) -> None:
        self.menus[name] = Menu(name=name, items=items)

    def add_keymap(self, key: str, action: Callable[[], None]) -> None:
        self.keymaps[key] = action

    def menu_selector(self, name: str) -> None:
        if self.menu_active:
            self.menu_stack.append(
                MenuState(
                    name=self.menu_active,
                    cursor=self.menu_cursor,
                    offset=self.menu_offset,
                )
            )
        self.menu_active = name
        self.menu_cursor = 0
        self.menu_offset = 0

    def menu(self, name: str) -> None:
        self.menu_selector(name)

    def pop_menu(self) -> None:
        if self.menu_stack:
            prev = self.menu_stack.pop()
            self.menu_active = prev.name
            self.menu_cursor = prev.cursor
            self.menu_offset = prev.offset
        else:
            self.menu_active = ""

    def exec_menu_item(self, item: MenuItem) -> None:
        self.menu_active = ""
        self.menu_stack = []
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
    ) -> None:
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

    def close_dialog(self) -> None:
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
        return self.dlg_focus >= len(self.dlg_labels)

    def _dlg_field_hist_key(self) -> str:
        fi = self.dlg_focus
        if 0 <= fi < len(self.dlg_hist_keys):
            return self.dlg_hist_keys[fi]
        return ""

    def _dlg_confirm(self) -> None:
        action = self.dlg_action
        vals = ["".join(f) for f in self.dlg_fields]
        # Record each field's value into its own history before closing.
        for i, key in enumerate(self.dlg_hist_keys):
            if key and i < len(vals) and vals[i].strip():
                self.add_input_history(key, vals[i])
        self.close_dialog()
        if action:
            action(vals)

    def _dlg_activate_button(self, bi: int) -> None:
        # Convention: the last button cancels; any other confirms.
        if bi == len(self.dlg_buttons) - 1:
            self.close_dialog()
        else:
            self._dlg_confirm()

    def _dlg_history_items(self) -> list[str]:
        key = self._dlg_field_hist_key()
        if not key:
            return []
        return self.input_history.get(key, [])[:8]

    def _dlg_history_prev(self) -> None:
        # Up = walk toward older entries (items are newest-first).
        items = self._dlg_history_items()
        if not items:
            return
        fi = self.dlg_focus
        if self.dlg_hist_idx < 0:
            self.dlg_saved = list(self.dlg_fields[fi])
            self.dlg_hist_idx = 0
        elif self.dlg_hist_idx < len(items) - 1:
            self.dlg_hist_idx += 1
        self.dlg_fields[fi] = list(items[self.dlg_hist_idx])
        self.dlg_cursors[fi] = len(self.dlg_fields[fi])

    def _dlg_history_next(self) -> None:
        # Down = walk toward newer entries, then back to the typed text.
        if self.dlg_hist_idx < 0:
            return
        items = self._dlg_history_items()
        fi = self.dlg_focus
        if self.dlg_hist_idx > 0:
            self.dlg_hist_idx -= 1
            self.dlg_fields[fi] = list(items[self.dlg_hist_idx])
        else:
            self.dlg_hist_idx = -1
            self.dlg_fields[fi] = list(self.dlg_saved)
        self.dlg_cursors[fi] = len(self.dlg_fields[fi])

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
            key = self.scr.getch()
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
            elif 32 <= key <= 0x10FFFF:
                ch = chr(key).lower()
                for b in buttons:
                    if b and b[0].lower() == ch:
                        choice = b
                        break
                if choice:
                    break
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
                f"Target already exists: {shorten_name(name, 40)}",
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
        if choice == "all":
            self.overwrite_all = True
            return True
        if choice == "overwrite":
            return True
        if choice != "skip":  # cancel / ESC
            self.op_cancelled = True
        return False

    # -- Error --

    def set_error(self, msg: str) -> None:
        if msg:
            log.info("status error: %s", msg)
        self.err_msg = msg

    def show_progress(self, msg: str) -> None:
        """Refresh the status line before a blocking operation."""
        h, w = self.scr.getmaxyx()
        self.draw_string(0, h - 3, " " + msg, w, curses.color_pair(CP_STATUS))
        self.scr.refresh()

    def progress(self, msg: str) -> bool:
        """Show progress and check for ESC between group operation steps."""
        self.show_progress(msg)
        return self.poll_cancel()

    def poll_cancel(self) -> bool:
        """Non-blocking check for an ESC keypress to cancel a long op."""
        if self.op_cancelled:
            return True
        self.scr.nodelay(True)
        try:
            while True:
                k = self.scr.getch()
                if k == -1:
                    break
                if k == 27:
                    self.op_cancelled = True
                    break
        except curses.error:
            pass
        finally:
            self.scr.nodelay(False)
        return self.op_cancelled

    def finish_op(self) -> None:
        """Report the outcome of a finished group operation."""
        if self.op_cancelled:
            self.set_error("cancelled")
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
        )
        save_state(st)

    def action_toggle_theme(self) -> None:
        i = THEMES.index(self.theme) if self.theme in THEMES else -1
        self.theme = THEMES[(i + 1) % len(THEMES)]
        init_colors(self.theme)
        self.scr.clear()
        self.set_error(f"theme: {self.theme}")

    # -- Macro expansion --

    def expand_macro(self, cmd: str) -> tuple[str, bool]:
        p = self.panels[self.active]
        f = p.selected_file()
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
            elif ch == "f":
                val = f.name if f else ""
            elif ch == "F":
                val = p.disk_path(f.name) if f else ""
            elif ch == "x":
                val = f.base_name() if f else ""
            elif ch == "X":
                if f:
                    dp = p.disk_path(f.name)
                    if dp:
                        base, _ = os.path.splitext(dp)
                        val = base
            elif ch == "m":
                names = [ff.name for ff in p.files if p.tagged.get(ff.name)]
                if no_quote:
                    val = " ".join(names)
                else:
                    val = " ".join(shell_quote(n) for n in names)
                result.append(val)
                continue
            elif ch == "M":
                paths = [
                    p.disk_path(ff.name)
                    for ff in p.files
                    if p.tagged.get(ff.name) and p.disk_path(ff.name)
                ]
                if no_quote:
                    val = " ".join(paths)
                else:
                    val = " ".join(shell_quote(pp) for pp in paths)
                result.append(val)
                continue
            elif ch == "d":
                val = os.path.basename(p.path)
            elif ch == "D":
                val = p.path
            else:
                result.append("%")
                result.append(ch)
                continue
            if no_quote:
                result.append(val)
            else:
                result.append(shell_quote(val))
        return "".join(result), background

    # -- Grep --

    def start_grep(self, with_grep: bool) -> None:
        p = self.panels[self.active]
        if not isinstance(p.fs, LocalFS):
            self.set_error("search works only on local filesystem")
            return
        self.grep_sensitive = True
        self.grep_with_grep = with_grep
        self.grep_mode = 1
        self.grep_edit = list("*.*")
        self.grep_cursor = len(self.grep_edit)
        self.grep_file_pattern = ""

    def spinner_check_esc(self, frame: int) -> bool:
        """Update spinner on cmd line row. Returns True if ESC pressed."""
        spinner = r"|/-\\"
        h, w = self.scr.getmaxyx()
        y = h - 2
        attr = curses.color_pair(CP_CMDLINE)
        ch = spinner[frame % len(spinner)]
        self.draw_string(0, y, f" searching {ch} (ESC to stop)", w, attr)
        self.scr.refresh()
        try:
            key = self.scr.get_wch()
            if isinstance(key, str):
                key = ord(key)
            if key == 27:
                return True
        except curses.error:
            pass
        return False

    def exec_grep(self) -> None:
        search_str = "".join(self.grep_edit).strip()
        file_pat = self.grep_file_pattern
        p = self.panels[self.active]
        base_dir = p.path
        self.grep_mode = 0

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

        frame = 0
        last_spin = 0.0
        cancelled = False
        self.scr.nodelay(True)
        try:
            for dirpath, dirnames, filenames in os.walk(base_dir):
                # Skip hidden directories
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                now = time.monotonic()
                if now - last_spin >= 0.1:
                    p.files = [
                        VFile(name="..", file_type=FILE_TYPE_DIR)
                    ] + gfs.results
                    self.draw()
                    if self.spinner_check_esc(frame):
                        cancelled = True
                        break
                    frame += 1
                    last_spin = now
                for name in filenames:
                    if file_pat and not fnmatch.fnmatch(name, file_pat):
                        continue
                    full = os.path.join(dirpath, name)
                    rel = os.path.relpath(full, base_dir)
                    if not search_str:
                        gfs.add_path(rel)
                        continue
                    try:
                        with open(full, "rb") as f:
                            chunk = f.read(8192)
                            if b"\x00" in chunk:
                                continue  # skip binary
                            text = chunk
                            rest = f.read()
                            if rest:
                                text += rest
                        content = text.decode("utf-8", errors="ignore")
                        if self.grep_sensitive:
                            if search_str in content:
                                gfs.add_path(rel)
                        else:
                            if search_str.lower() in content.lower():
                                gfs.add_path(rel)
                    except (OSError, PermissionError):
                        continue
        except Exception as e:
            self.set_error(error_text(e))
        finally:
            self.scr.nodelay(False)

        p.load_dir()

        if not gfs.results:
            gfs.release()
            prev = p.stack.pop()
            p.fs = prev.fs
            p.path = prev.path
            p.cursor = prev.cursor
            p.offset = prev.offset
            p.load_dir()
            self.set_error("no matches found")
        elif cancelled:
            self.set_error(f"search stopped, {len(gfs.results)} matches")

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
            if (
                is_move
                and ok
                and not self.op_cancelled
                and src not in self._native_moved
            ):
                self.do_delete(src or "")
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
                            self.panels[0].reload()
                            self.panels[1].reload()
                            return True
            except Exception as e:
                self.set_error(error_text(e))
                return False
        is_dir = (
            os.path.isdir(src_path) and not os.path.islink(src_path)
            if isinstance(src_panel.fs, LocalFS)
            else False
        )
        for f in src_panel.files:
            if f.name == src:
                is_dir = f.is_dir()
                break
        if is_dir:
            ok = self._copy_dir(src_panel.fs, src_path, dst_panel.fs, dest)
        else:
            ok = self._copy_file(src_panel.fs, src_path, dst_panel.fs, dest)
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
        self.panels[0].reload()
        self.panels[1].reload()
        return ok

    def _copy_file(
        self,
        src_fs: VFS,
        src_path: str,
        dst_fs: VFS,
        dst_path: str,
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
                with src_fs.read_file(src_path) as inp:
                    dst_fs.write_file(target, inp)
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
        except Exception as e:
            self.set_error(error_text(e))
            return False
        finally:
            if staging is not None and os.path.lexists(staging):
                try:
                    os.unlink(staging)
                except OSError as e:
                    self.set_error(f"copy cleanup failed for {staging}: {e}")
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
                ok &= self._copy_file(src_fs, child_src, dst_fs, child_dst)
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
                action=lambda vals: self._do_remove_tagged(),
                danger=True,
            )
        else:
            f = p.selected_file()
            if f and f.name != "..":
                name = f.name
                self.open_dialog(
                    title="Delete",
                    message=f"Delete {name}?",
                    labels=[],
                    initials=[],
                    buttons=["Delete", "Cancel"],
                    action=lambda vals, n=name: self.do_delete(n),
                    danger=True,
                )

    def _do_remove_tagged(self) -> None:
        p = self.panels[self.active]
        names = [f.name for f in p.files if p.tagged.get(f.name)]
        self.op_cancelled = False
        for n in names:
            if self.op_cancelled:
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
        if paths:
            path = expand_home(paths[0])
            p = self.panels[self.active]
            p.path = path
            p.cursor = 0
            p.offset = 0
            p.load_dir()
        else:

            def do_it(path: str) -> None:
                path = expand_home(path)
                p = self.panels[self.active]
                p.path = path
                p.cursor = 0
                p.offset = 0
                p.load_dir()

            self.show_prompt("chdir: ", self.panels[self.active].path, do_it)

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
        self.set_error(msg)

    def action_remotes(self) -> None:
        remotes_dir = os.path.join(os.path.expanduser("~"), ".xc", "remotes")
        if not os.path.isdir(remotes_dir):
            self.set_error("no remotes directory")
            return
        files = sorted(
            f
            for f in os.listdir(remotes_dir)
            if os.path.isfile(os.path.join(remotes_dir, f))
            and f.rsplit(".", 1)[-1]
            in ("s3", "gcs", "oci", "gdrive", "dropbox", "ssh")
        )
        if not files:
            self.set_error("no remotes found")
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

    def action_run(self, cmd: str, fire_and_forget: bool = False) -> None:
        p = self.panels[self.active]
        f = p.selected_file()
        is_remote = not isinstance(p.fs, LocalFS) and f
        uses_F = "%F" in cmd or "%~F" in cmd or "%X" in cmd or "%~X" in cmd

        if is_remote and uses_F:
            self._action_run_remote(cmd, p, f, fire_and_forget)
        else:
            expanded, background = self.expand_macro(cmd)
            fire = fire_and_forget or background or is_interactive_cmd(expanded)
            self.run_shell_cmd(expanded, fire)

    def _action_run_remote(
        self,
        cmd: str,
        p: Panel,
        f: VFile,
        fire_and_forget: bool = False,
    ) -> None:
        remote_path = p.vfs_path(f.name)
        _, ext = os.path.splitext(f.name)
        self.show_progress(f"Downloading {f.name}...")
        try:
            metadata = p.fs.get_metadata(remote_path)
            with p.fs.read_file(remote_path) as data:
                content = data.read()
        except Exception as e:
            self.set_error(f"download: {error_text(e)}")
            return

        tmp_fd, tmp_path = tempfile.mkstemp(suffix=ext, prefix="xc-")
        try:
            with os.fdopen(tmp_fd, "wb") as output:
                output.write(content)
            apply_local_metadata(tmp_path, metadata)
            before = os.stat(tmp_path)

            # expand macros with tmp_path standing in for %F
            expanded, background = self._expand_macro_with_path(cmd, tmp_path)
            fire = fire_and_forget or background or is_interactive_cmd(expanded)

            curses.endwin()
            user_shell = os.environ.get("SHELL", "sh")
            if fire:
                shell = expanded
            else:
                shell = f"{{ {expanded}; }} 2>&1 | less"
            rc = subprocess.run([user_shell, "-c", shell]).returncode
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
                    self.show_progress(f"Uploading {f.name}...")
                    with open(tmp_path, "rb") as fh:
                        p.fs.write_file(remote_path, fh)
                if (content_changed or mode_changed) and isinstance(
                    p.fs, SSHFS
                ):
                    p.fs.set_metadata(remote_path, local_metadata(tmp_path))
            else:
                self.set_error(f"error: exit code = {rc}")
        except Exception as e:
            self.set_error(error_text(e))
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        p.reload()

    def _expand_macro_with_path(
        self,
        cmd: str,
        local_path: str,
    ) -> tuple[str, bool]:
        """Like expand_macro but %F/%X resolve to *local_path*."""
        p = self.panels[self.active]
        f = p.selected_file()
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
            elif ch == "f":
                val = f.name if f else ""
            elif ch == "F":
                val = local_path
            elif ch == "x":
                val = f.base_name() if f else ""
            elif ch == "X":
                base, _ = os.path.splitext(local_path)
                val = base
            elif ch == "m":
                names = [ff.name for ff in p.files if p.tagged.get(ff.name)]
                if no_quote:
                    val = " ".join(names)
                else:
                    val = " ".join(shell_quote(n) for n in names)
                result.append(val)
                continue
            elif ch == "M":
                paths = [
                    p.disk_path(ff.name)
                    for ff in p.files
                    if p.tagged.get(ff.name) and p.disk_path(ff.name)
                ]
                if no_quote:
                    val = " ".join(paths)
                else:
                    val = " ".join(shell_quote(pp) for pp in paths)
                result.append(val)
                continue
            elif ch == "d":
                val = os.path.basename(p.path)
            elif ch == "D":
                val = p.path
            else:
                result.append("%")
                result.append(ch)
                continue
            if no_quote:
                result.append(val)
            else:
                result.append(shell_quote(val))
        return "".join(result), background

    # -- Shell --

    def run_shell_cmd(self, cmd: str, fire_and_forget: bool) -> None:
        p = self.panels[self.active]
        user_shell = os.environ.get("SHELL", "sh")
        log.info("runShellCmd cmd=%s fireAndForget=%s", cmd, fire_and_forget)
        self.do_save_state()
        self.err_msg = ""

        # Temporarily leave curses mode
        curses.endwin()

        if fire_and_forget:
            shell = f"cd {shell_quote(p.path)} && {cmd}"
        else:
            shell = f"cd {shell_quote(p.path)} && {{ {cmd}; }} 2>&1 | less"

        try:
            rc = subprocess.run([user_shell, "-c", shell]).returncode
            if rc != 0:
                self.err_msg = f"error: exit code = {rc}"
        except Exception as e:
            self.err_msg = str(e)

        # Resume curses
        self.scr.refresh()
        curses.raw()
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
        mode = self.cmd_mode
        self.cmd_mode = 0
        self.cmd_line = []
        self.cmd_cursor = 0

        fire_and_forget = cmd.endswith("&")
        if fire_and_forget:
            cmd = cmd[:-1].strip()
        elif mode == 1:
            fire_and_forget = True
        else:
            fire_and_forget = is_interactive_cmd(cmd)
        self.run_shell_cmd(cmd, fire_and_forget)

    def calc_selected_dir_sizes(self) -> None:
        p = self.panels[self.active]

        def calc_for(f: VFile | None) -> None:
            if not f or not f.is_dir() or f.name == "..":
                return
            dp = p.disk_path(f.name)
            if not dp:
                return
            self.show_progress(f"Calculating size of {f.name}...")
            p.dir_sizes[f.name] = calc_dir_size(dp)

        if p.tagged:
            for f in p.files:
                if p.tagged.get(f.name):
                    calc_for(f)
        else:
            calc_for(p.selected_file())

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
        self.scr.erase()
        self.cursor_pos = None
        h, w = self.scr.getmaxyx()
        panel_w = w // 2
        panel_h = h - 3

        self.draw_panel(
            0,
            0,
            panel_w,
            panel_h,
            self.panels[0],
            self.active == 0,
        )
        self.draw_panel(
            panel_w,
            0,
            w - panel_w,
            panel_h,
            self.panels[1],
            self.active == 1,
        )
        # Version in top-right corner (keep corner char + char before it)
        ver = " " + VERSION + " "
        vx = w - 2 - len(ver)
        if vx > panel_w + 1:
            attr_border = curses.color_pair(CP_BORDER)
            for i, ch in enumerate(ver):
                self.set_cell(vx + i, 0, ch, attr_border)

        self.draw_status_line(0, h - 3, w)
        self.draw_cmd_line(0, h - 2, w)
        self.draw_err_line(0, h - 1, w)

        if self.menu_active:
            self.draw_menu()
        if self.cmd_hist_mode:
            self.draw_cmd_history(w, h)
        if self.help_mode:
            self.draw_help()
        if self.proc_mode:
            self.draw_proc_modal()
        if self.path_mode:
            self.draw_path_modal()
        if self.envv_mode:
            self.draw_env_modal()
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

    def draw_panel(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        p: Panel,
        active: bool,
    ) -> None:
        if w < 4 or h < 3:
            return
        inner_w = w - 2
        visible_rows = h - 2
        p.adjust_offset(visible_rows)

        attr_border = curses.color_pair(CP_BORDER)
        attr_def = curses.color_pair(CP_DEF)
        attr_dir = curses.color_pair(CP_DIR) | curses.A_BOLD
        attr_cursor = curses.color_pair(CP_CURSOR)
        attr_tagged = curses.color_pair(CP_TAGGED)
        attr_dim = curses.color_pair(CP_DIM) | curses.A_DIM

        if active:
            attr_border |= curses.A_BOLD
        ul, ur = curses.ACS_ULCORNER, curses.ACS_URCORNER
        ll, lr = curses.ACS_LLCORNER, curses.ACS_LRCORNER
        hline, vline = curses.ACS_HLINE, curses.ACS_VLINE

        # Top border with path
        self.set_cell(x, y, ul, attr_border)
        self.set_cell(x + w - 1, y, ur, attr_border)
        display_path = shorten_home(p.display_path())
        title = " " + display_path + " "
        attr_title = attr_cursor if active else attr_border
        for i in range(1, w - 1):
            idx = i - 1
            if idx < len(title):
                self.set_cell(x + i, y, title[idx], attr_title)
            else:
                self.set_cell(x + i, y, hline, attr_border)

        # File rows
        for row in range(visible_rows):
            file_idx = p.offset + row
            row_y = y + 1 + row
            self.set_cell(x, row_y, vline, attr_border)
            self.set_cell(x + w - 1, row_y, vline, attr_border)

            if file_idx < len(p.files):
                f = p.files[file_idx]
                if isinstance(p.fs, GrepFS) and f.name != "..":
                    line = render_grep_result(f, inner_w)
                else:
                    dir_size = p.dir_sizes.get(f.name, -1)
                    line = render_file(f, inner_w, dir_size)
                tagged = p.tagged.get(f.name, False)
                if tagged:
                    chars = list(line)
                    if chars:
                        chars[0] = "+"
                        line = "".join(chars)

                dimmed = is_dimmed(f.name)
                if file_idx == p.cursor and active:
                    style = attr_cursor
                elif tagged:
                    style = attr_tagged
                elif file_idx == p.cursor:
                    style = attr_def
                elif dimmed:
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
            else:
                self.draw_string(x + 1, row_y, "", inner_w, attr_def)

        # Bottom border
        bottom_y = y + h - 1
        counter = f"[{p.cursor}/{len(p.files)}]"
        suffix = ""
        if p.tagged:
            tag_total = 0
            for f in p.files:
                if not p.tagged.get(f.name):
                    continue
                if f.is_dir():
                    ds = p.dir_sizes.get(f.name)
                    if ds is not None:
                        tag_total += ds
                else:
                    tag_total += f.size
            suffix = f" selected {format_size(tag_total)} "
        elif active:
            try:
                st = os.statvfs(p.path)
                disk_total = st.f_blocks * st.f_frsize
                disk_free = st.f_bavail * st.f_frsize
                if disk_total > 0:
                    free_pct = disk_free / disk_total * 100
                    suffix = f" {format_size(disk_free)} / {format_size(disk_total)} ({free_pct:.0f}%) "
            except OSError:
                pass

        suffix_start = w - 1 - len(suffix)
        for i in range(w):
            if i < len(counter):
                self.set_cell(x + i, bottom_y, counter[i], attr_border)
            elif suffix and suffix_start <= i < suffix_start + len(suffix):
                self.set_cell(
                    x + i,
                    bottom_y,
                    suffix[i - suffix_start],
                    attr_border,
                )
            elif i == w - 1:
                self.set_cell(x + i, bottom_y, lr, attr_border)
            else:
                self.set_cell(x + i, bottom_y, hline, attr_border)

    def draw_status_line(self, x: int, y: int, w: int) -> None:
        attr = curses.color_pair(CP_STATUS)
        p = self.panels[self.active]
        f = p.selected_file()
        if not f:
            self.draw_string(x, y, "", w, attr)
            return
        parts = []
        dp = p.disk_path(f.name)
        if dp:
            try:
                info = os.lstat(dp)
                mode = stat.filemode(info.st_mode)
                nlinks = info.st_nlink
                dt = datetime.fromtimestamp(info.st_mtime).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                prefix = f"{mode} {nlinks} {info.st_size} {dt} "
                avail = w - len(prefix)
                name = shorten_name(f.name, max(avail, 1))
                parts.append(prefix + name)
            except OSError:
                pass
        else:
            type_str = "dir" if f.is_dir() else "file"
            if f.is_hardlink():
                type_str = "hard link"
            dt = (
                datetime.fromtimestamp(f.mod_time).strftime("%Y-%m-%d %H:%M:%S")
                if f.mod_time
                else ""
            )
            prefix = f"{type_str} {format_size(f.size)} {dt} "
            avail = w - len(prefix)
            name = shorten_name(f.name, max(avail, 1))
            parts.append(prefix + name)
        self.draw_string(x, y, " ".join(parts), w, attr)

    def draw_cmd_line(self, x: int, y: int, w: int) -> None:
        attr = curses.color_pair(CP_CMDLINE)
        if self.grep_mode > 0:
            if self.grep_mode == 1:
                prompt = "search "
            else:
                pat = self.grep_file_pattern or "*"
                prompt = f"search {pat} grep for "
            pw = len(prompt)
            self.draw_string(x, y, prompt, pw, attr)
            edit_w = w - pw
            text = "".join(self.grep_edit)
            self.draw_string(x + pw, y, text, edit_w, attr)
            self.cursor_pos = (y, x + pw + self.grep_cursor)
            return

        if self.search_mode:
            prompt = "/ "
            pw = 2
            self.draw_string(x, y, prompt, pw, attr)
            edit_w = w - pw
            text = "".join(self.search_query)
            self.draw_string(x + pw, y, text, edit_w, attr)
            self.cursor_pos = (y, x + pw + len(self.search_query))
            return

        if self.cmd_mode == 0:
            self.draw_string(x, y, "", w, attr)
            return

        prompt = "> " if self.cmd_mode == 1 else "] "
        pw = 2
        self.draw_string(x, y, prompt, pw, attr)
        edit_w = w - pw
        view_offset = 0
        if self.cmd_cursor > edit_w - 1:
            view_offset = self.cmd_cursor - edit_w + 1
        end = view_offset + edit_w
        if end > len(self.cmd_line):
            end = len(self.cmd_line)
        visible = "".join(self.cmd_line[view_offset:end])
        self.draw_string(x + pw, y, visible, edit_w, attr)
        self.cursor_pos = (y, x + pw + self.cmd_cursor - view_offset)

    def draw_err_line(self, x: int, y: int, w: int) -> None:
        if self.err_msg:
            attr = curses.color_pair(CP_ERR) | curses.A_BOLD
        else:
            attr = curses.color_pair(CP_CMDLINE)
        self.draw_string(x, y, self.err_msg, w, attr)

    def draw_menu(self) -> None:
        menu = self.menus.get(self.menu_active)
        if not menu:
            return
        h, w = self.scr.getmaxyx()
        panel_w = w // 2
        panel_h = h - 3
        panel_x = 0
        pw = panel_w
        if self.active == 1:
            panel_x = panel_w
            pw = w - panel_w
        inner_w = pw - 2
        max_menu_h = min(10, panel_h - 2)
        visible_h = min(len(menu.items), max_menu_h)
        if self.menu_cursor < self.menu_offset:
            self.menu_offset = self.menu_cursor
        if self.menu_cursor >= self.menu_offset + visible_h:
            self.menu_offset = self.menu_cursor - visible_h + 1
        menu_start_y = panel_h - 1 - visible_h
        attr_menu = curses.color_pair(CP_MENU)
        attr_sel = curses.color_pair(CP_MENUSEL)
        for i in range(visible_h):
            idx = self.menu_offset + i
            row_y = menu_start_y + i
            if idx >= len(menu.items):
                break
            item = menu.items[idx]
            line = f" {item.key}  {item.label}"
            style = attr_sel if idx == self.menu_cursor else attr_menu
            self.draw_string(panel_x + 1, row_y, line, inner_w, style)

    def draw_cmd_history(self, screen_w: int, screen_h: int) -> None:
        if not self.cmd_history:
            return
        total = len(self.cmd_history)
        visible_h = min(5, total)
        cmd_y = screen_h - 2
        if self.cmd_hist_idx < self.cmd_hist_offset:
            self.cmd_hist_offset = self.cmd_hist_idx
        if self.cmd_hist_idx >= self.cmd_hist_offset + visible_h:
            self.cmd_hist_offset = self.cmd_hist_idx - visible_h + 1
        attr = curses.color_pair(CP_CMDLINE)
        attr_sel = curses.color_pair(CP_CURSOR)
        for i in range(visible_h):
            idx = self.cmd_hist_offset + i
            if idx >= total:
                break
            row_y = cmd_y - visible_h + i
            if row_y < 0:
                continue
            style = attr_sel if idx == self.cmd_hist_idx else attr
            self.draw_string(
                0, row_y, " " + self.cmd_history[idx], screen_w, style
            )

    def draw_help(self) -> None:
        columns = [
            [
                "Navigation",
                "  ↑/↓  j        move cursor",
                "  Enter         enter directory / open file",
                "  Backspace     go to parent directory",
                "  Tab           switch panel",
                "  =             other panel to this directory",
                "  PgUp/PgDn     page up / page down",
                "  Home/End      first / last file",
                "  Space         tag file",
                "  +/_           tag all / untag all",
                "",
                "Menus",
                "  x             command menu",
                "  e             edit/view menu",
                "  b             bookmark menu",
                "  r             remotes",
            ],
            [
                "Commands",
                "  ;             command line (shell)",
                "  :             command line (internal)",
                "  s/S           search / search with grep",
                "  /             search in file list",
                "  i             calculate directory sizes",
                "",
                "Viewers",
                "  p             processes",
                "  o             PATH viewer",
                "  k             env variables",
                "  T             toggle color theme",
                "",
                "Other",
                "  ESC ESC       show main screen",
                "  Ctrl-L        reload panel",
                "  Ctrl-C ×2     quit",
                "  q             quit",
                "  h             this help",
            ],
        ]
        col_widths = [max(len(line) for line in col) for col in columns]
        col_gap = 3
        rows = max(len(col) for col in columns)
        h, w = self.scr.getmaxyx()
        pad_x = 3
        pad_y = 2
        box_w = sum(col_widths) + col_gap * (len(columns) - 1) + pad_x * 2
        box_h = rows + pad_y * 2
        x0 = (w - box_w) // 2
        y0 = (h - box_h) // 2
        attr = curses.color_pair(CP_MENU)
        attr_title = curses.color_pair(CP_FRAME) | curses.A_BOLD
        attr_border = curses.color_pair(CP_FRAME)
        # fill background
        for dy in range(box_h):
            self.draw_string(x0, y0 + dy, "", box_w, attr)
        # border
        self.set_cell(x0, y0, curses.ACS_ULCORNER, attr_border)
        self.set_cell(x0 + box_w - 1, y0, curses.ACS_URCORNER, attr_border)
        self.set_cell(x0, y0 + box_h - 1, curses.ACS_LLCORNER, attr_border)
        self.set_cell(
            x0 + box_w - 1, y0 + box_h - 1, curses.ACS_LRCORNER, attr_border
        )
        for i in range(1, box_w - 1):
            self.set_cell(x0 + i, y0, curses.ACS_HLINE, attr_border)
            self.set_cell(x0 + i, y0 + box_h - 1, curses.ACS_HLINE, attr_border)
        for i in range(1, box_h - 1):
            self.set_cell(x0, y0 + i, curses.ACS_VLINE, attr_border)
            self.set_cell(x0 + box_w - 1, y0 + i, curses.ACS_VLINE, attr_border)
        # content
        cx = x0 + pad_x
        for ci, col in enumerate(columns):
            for ri, line in enumerate(col):
                a = attr_title if line and not line.startswith(" ") else attr
                self.draw_string(cx, y0 + pad_y + ri, line, col_widths[ci], a)
            cx += col_widths[ci] + col_gap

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
        box_h = max(20, h - 2)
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

        # fill background
        for dy in range(box_h):
            self.draw_string(x0, y0 + dy, "", box_w, attr)
        # border
        self.set_cell(x0, y0, curses.ACS_ULCORNER, attr_border)
        self.set_cell(x0 + box_w - 1, y0, curses.ACS_URCORNER, attr_border)
        self.set_cell(x0, y0 + box_h - 1, curses.ACS_LLCORNER, attr_border)
        self.set_cell(
            x0 + box_w - 1, y0 + box_h - 1, curses.ACS_LRCORNER, attr_border
        )
        for i in range(1, box_w - 1):
            self.set_cell(x0 + i, y0, curses.ACS_HLINE, attr_border)
            self.set_cell(x0 + i, y0 + box_h - 1, curses.ACS_HLINE, attr_border)
        for i in range(1, box_h - 1):
            self.set_cell(x0, y0 + i, curses.ACS_VLINE, attr_border)
            self.set_cell(x0 + box_w - 1, y0 + i, curses.ACS_VLINE, attr_border)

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
        hints = "Tab:filter/list/env  k:kill  Ctrl-R:refresh  Esc:close"
        self.draw_string(inner_x, y0 + box_h - 1, "", inner_w, attr_border)
        self.draw_string(
            x0 + box_w - 2 - len(hints),
            y0 + box_h - 1,
            hints,
            len(hints),
            attr,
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
                    self.err_msg = f"sent SIGKILL to pid {pid}"
                except OSError as e:
                    self.err_msg = f"kill {pid} failed: {e}"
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
            if 32 <= key <= 0x10FFFF:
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

        if 32 <= key <= 0x10FFFF:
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

    def _draw_shadow(self, x0: int, y0: int, box_w: int, box_h: int) -> None:
        sh = curses.color_pair(CP_SHADOW)
        # Right edge (2 cols), shifted one row down.
        for dy in range(1, box_h + 1):
            self.set_cell(x0 + box_w, y0 + dy, " ", sh)
            self.set_cell(x0 + box_w + 1, y0 + dy, " ", sh)
        # Bottom edge, shifted two cols right.
        for dx in range(2, box_w):
            self.set_cell(x0 + dx, y0 + box_h, " ", sh)

    def _draw_box(
        self,
        x0: int,
        y0: int,
        box_w: int,
        box_h: int,
        title: str,
        attr: int | None = None,
    ) -> None:
        if attr is None:
            attr = curses.color_pair(CP_MENU)
        attr_border = attr
        if attr == curses.color_pair(CP_MENU):
            attr_border = curses.color_pair(CP_FRAME)
        attr_title = attr_border | curses.A_BOLD
        for dy in range(box_h):
            self.draw_string(x0, y0 + dy, "", box_w, attr)
        self.set_cell(x0, y0, curses.ACS_ULCORNER, attr_border)
        self.set_cell(x0 + box_w - 1, y0, curses.ACS_URCORNER, attr_border)
        self.set_cell(x0, y0 + box_h - 1, curses.ACS_LLCORNER, attr_border)
        self.set_cell(
            x0 + box_w - 1, y0 + box_h - 1, curses.ACS_LRCORNER, attr_border
        )
        for i in range(1, box_w - 1):
            self.set_cell(x0 + i, y0, curses.ACS_HLINE, attr_border)
            self.set_cell(x0 + i, y0 + box_h - 1, curses.ACS_HLINE, attr_border)
        for i in range(1, box_h - 1):
            self.set_cell(x0, y0 + i, curses.ACS_VLINE, attr_border)
            self.set_cell(x0 + box_w - 1, y0 + i, curses.ACS_VLINE, attr_border)
        if title:
            tx = x0 + (box_w - len(title)) // 2
            self.draw_string(tx, y0, title, len(title), attr_title)

    def draw_dialog(self) -> None:
        h, w = self.scr.getmaxyx()
        nf = len(self.dlg_labels)
        nb = len(self.dlg_buttons)
        has_msg = bool(self.dlg_message)
        msg_lines = self.dlg_message.split("\n") if has_msg else []
        maxlabel = max([len(l) for l in self.dlg_labels], default=0)

        btn_texts = [f"[ {b} ]" for b in self.dlg_buttons]
        buttons_w = sum(len(t) for t in btn_texts) + 2 * max(nb - 1, 0)

        desired_input = 46
        field_w = (maxlabel + 1 + desired_input) if nf else 0
        title_disp = f" {self.dlg_title} "
        inner_need = max(
            max((len(l) for l in msg_lines), default=0),
            field_w,
            buttons_w,
            len(title_disp),
        )
        box_w = inner_need + 4
        box_w = min(box_w, w - 4)
        box_w = max(box_w, 24)

        # Interior row layout (offsets from first interior row).
        interior = 1  # top padding
        msg_r = -1
        if has_msg:
            msg_r = interior
            interior += len(msg_lines) + 1  # message lines + blank
        field_rs: list[int] = []
        for _ in range(nf):
            field_rs.append(interior)
            interior += 1
        if nf:
            interior += 1  # blank between fields and buttons
        btn_r = interior
        interior += 1
        interior += 1  # bottom padding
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
        if self.dlg_danger:
            attr_btn, attr_btn_sel = attr, attr | curses.A_REVERSE
        else:
            attr_btn = curses.color_pair(CP_BUTTON)
            attr_btn_sel = curses.color_pair(CP_BUTTONSEL) | curses.A_BOLD

        self._draw_shadow(x0, y0, box_w, box_h)
        self._draw_box(x0, y0, box_w, box_h, title_disp, attr)

        interior_x = x0 + 2
        interior_w = box_w - 4
        row_y = y0 + 1  # first interior row

        if has_msg:
            for i, ml in enumerate(msg_lines):
                # First line bold, detail lines plain.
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
            text = "".join(self.dlg_fields[i])
            cur = self.dlg_cursors[i]
            view = 0
            if cur > input_w - 1:
                view = cur - input_w + 1
            visible = text[view : view + input_w]
            self.draw_string(input_x, fy, visible, input_w, attr_field)
            if self.dlg_focus == i:
                self.cursor_pos = (fy, input_x + (cur - view))
                focused_fy = fy

        # Buttons row, centered.
        bx = interior_x + max((interior_w - buttons_w) // 2, 0)
        by = row_y + btn_r
        for bi, t in enumerate(btn_texts):
            focused = self.dlg_focus == nf + bi
            battr = attr_btn_sel if focused else attr_btn
            self.draw_string(bx, by, t, len(t), battr)
            bx += len(t) + 2

        # History dropdown for the focused field (drawn on top, below the box).
        if focused_fy >= 0 and not self._dlg_on_button():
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
        list_w = min(max(list_w, 10), w - list_x - 1)
        list_y = y0 + box_h  # just below the dialog box
        if list_y + n + 1 > h:  # not enough room below → place above the box
            list_y = max(0, y0 - n)
        attr = curses.color_pair(CP_CMDLINE)
        attr_sel = curses.color_pair(CP_CURSOR)
        self._draw_shadow(list_x, list_y - 1, list_w, n + 1)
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
        list_top = y0 + 2
        list_bottom = y0 + box_h - 2
        list_visible = list_bottom - list_top

        entries = self.path_entries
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

        hints = "Enter:executables  Esc:close"
        self.draw_string(
            x0 + box_w - 2 - len(hints),
            y0 + box_h - 1,
            hints,
            len(hints),
            attr,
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
        list_top = y0 + 2
        list_bottom = y0 + box_h - 2
        list_visible = list_bottom - list_top

        exes = self.path_exe_list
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
                "(no executables)",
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

        footer = f" {len(exes)} executables "
        hints = "Esc:back"
        self.draw_string(x0 + 2, y0 + box_h - 1, footer, len(footer), attr)
        self.draw_string(
            x0 + box_w - 2 - len(hints),
            y0 + box_h - 1,
            hints,
            len(hints),
            attr,
        )

    def handle_path_key(self, key: int) -> None:
        if self.path_exe_mode:
            self._handle_path_exe_key(key)
            return

        page = 10
        entries = self.path_entries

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

    def _handle_path_exe_key(self, key: int) -> None:
        page = 10
        exes = self.path_exe_list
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

    # -- Env viewer --

    def action_env_viewer(self) -> None:
        self.envv_mode = True
        self.envv_list = list_current_env()
        self.envv_cursor = 0
        self.envv_offset = 0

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

        # Layout: list top ... separator ... full value area (4 lines)
        full_area_h = max(4, box_h // 4)
        list_top = y0 + 2
        list_bottom = y0 + box_h - 2 - full_area_h - 1
        if list_bottom < list_top + 1:
            list_bottom = list_top + 1
        list_visible = list_bottom - list_top

        entries = self.envv_list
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

        hints = "Esc:close"
        self.draw_string(
            x0 + box_w - 2 - len(hints),
            y0 + box_h - 1,
            hints,
            len(hints),
            attr,
        )
        footer = f" {len(entries)} vars "
        self.draw_string(x0 + 2, y0 + box_h - 1, footer, len(footer), attr)

    def handle_env_key(self, key: int) -> None:
        page = 10
        entries = self.envv_list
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
        nb = len(self.dlg_buttons)
        total = nf + nb
        if total == 0:
            self.close_dialog()
            return

        if key == 27:  # ESC
            self.close_dialog()
            return
        if key in (curses.KEY_ENTER, 10, 13):
            if self._dlg_on_button():
                self._dlg_activate_button(self.dlg_focus - nf)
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

        if self._dlg_on_button():
            bi = self.dlg_focus - nf
            if key == curses.KEY_LEFT and bi > 0:
                self.dlg_focus -= 1
            elif key == curses.KEY_RIGHT and bi < nb - 1:
                self.dlg_focus += 1
            elif key == curses.KEY_UP and nf > 0:
                self.dlg_focus = nf - 1
            elif key == ord(" "):
                self._dlg_activate_button(bi)
            return

        # Focus is on a text field.
        fi = self.dlg_focus
        is_hist = bool(self._dlg_field_hist_key())
        if key == curses.KEY_UP:
            if is_hist:
                self._dlg_history_prev()
            elif fi > 0:
                self.dlg_focus -= 1
            return
        if key == curses.KEY_DOWN:
            if is_hist:
                self._dlg_history_next()
            elif self.dlg_focus < total - 1:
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
        elif 32 <= key <= 0x10FFFF:
            self.dlg_hist_idx = -1
            ch = chr(key)
            self.dlg_fields[fi] = edit[:cur] + [ch] + edit[cur:]
            self.dlg_cursors[fi] = cur + 1

    def handle_menu_key(self, key: int) -> None:
        menu = self.menus.get(self.menu_active)
        if not menu:
            self.menu_active = ""
            return
        if key == 27:
            self.pop_menu()
        elif key == curses.KEY_UP:
            if self.menu_cursor > 0:
                self.menu_cursor -= 1
        elif key == curses.KEY_DOWN:
            if self.menu_cursor < len(menu.items) - 1:
                self.menu_cursor += 1
        elif key in (curses.KEY_ENTER, 10, 13):
            self.exec_menu_item(menu.items[self.menu_cursor])
        elif 32 <= key <= 0x10FFFF:
            ch = chr(key)
            for item in menu.items:
                if item.key == ch:
                    self.exec_menu_item(item)
                    return

    def handle_grep_key(self, key: int) -> None:
        if key == 27:
            self.grep_mode = 0
            return
        if key in (curses.KEY_ENTER, 10, 13):
            if self.grep_mode == 1:
                self.grep_file_pattern = "".join(self.grep_edit).strip()
                self.grep_edit = []
                self.grep_cursor = 0
                if self.grep_with_grep:
                    self.grep_mode = 2
                else:
                    self.exec_grep()
            else:
                self.exec_grep()
            return
        if key in (curses.KEY_BACKSPACE, 127, 8):
            if self.grep_cursor > 0:
                self.grep_edit = (
                    self.grep_edit[: self.grep_cursor - 1]
                    + self.grep_edit[self.grep_cursor :]
                )
                self.grep_cursor -= 1
        elif key == curses.KEY_LEFT:
            if self.grep_cursor > 0:
                self.grep_cursor -= 1
        elif key == curses.KEY_RIGHT:
            if self.grep_cursor < len(self.grep_edit):
                self.grep_cursor += 1
        elif key == 1:  # Ctrl-A
            self.grep_cursor = 0
        elif key == 5:  # Ctrl-E
            self.grep_cursor = len(self.grep_edit)
        elif key == 21:  # Ctrl-U
            self.grep_edit = self.grep_edit[self.grep_cursor :]
            self.grep_cursor = 0
        elif key == 11:  # Ctrl-K
            self.grep_edit = self.grep_edit[: self.grep_cursor]
        elif 32 <= key <= 0x10FFFF:
            ch = chr(key)
            self.grep_edit = (
                self.grep_edit[: self.grep_cursor]
                + [ch]
                + self.grep_edit[self.grep_cursor :]
            )
            self.grep_cursor += 1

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
        elif 32 <= key <= 0x10FFFF:
            self.search_query.append(chr(key))
            self.search_navigate()

    def search_navigate(self) -> None:
        p = self.panels[self.active]
        prefix = "".join(self.search_query).lower()
        if not prefix:
            return
        for i, f in enumerate(p.files):
            if f.name.lower().startswith(prefix):
                p.move_to(i)
                return

    def handle_cmd_key(self, key: int) -> None:
        p = self.panels[self.active]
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
            if isinstance(next_key, str):
                next_key = ord(next_key)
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
                if 32 <= key <= 0x10FFFF:
                    self.cmd_insert_string(chr(key))
            return

        if key in (curses.KEY_ENTER, 10, 13):
            self.exec_command()
        elif key == 9:  # Tab
            f = p.selected_file()
            if f and f.name != "..":
                self.cmd_insert_string(quote_if_needed(f.name))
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
        elif 32 <= key <= 0x10FFFF:
            self.cmd_insert_string(chr(key))

    def show_main_screen(self) -> None:
        """Switch to main screen to see command output."""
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
        p = self.panels[self.active]
        h, _ = self.scr.getmaxyx()
        page_size = max(1, h - 3)
        if 32 <= key <= 0x10FFFF:
            ch = chr(key)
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
            self.help_mode = False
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
        if self.grep_mode > 0:
            self.handle_grep_key(key)
            return
        if self.search_mode:
            self.handle_search_key(key)
            return
        if self.cmd_mode > 0:
            self.handle_cmd_key(key)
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
                if isinstance(next_key, str):
                    next_key = ord(next_key)
                if next_key == 27:
                    self.show_main_screen()
                else:
                    self.handle_meta(next_key)
            return

        p = self.panels[self.active]
        h, _ = self.scr.getmaxyx()
        page_size = max(1, h - 3)
        half_page = max(1, page_size // 2)

        if key == curses.KEY_UP:
            p.move_to(p.cursor - 1)
        elif key == curses.KEY_DOWN:
            p.move_to(p.cursor + 1)
        elif key == curses.KEY_LEFT:
            p.move_to(p.cursor - page_size)
        elif key == curses.KEY_RIGHT:
            p.move_to(p.cursor + page_size)
        elif key in (curses.KEY_ENTER, 10, 13):
            p.enter()
        elif key == 9:  # Tab
            self.active = 1 - self.active
        elif key in (curses.KEY_BACKSPACE, 127, 8):
            p.go_up()
        elif key == curses.KEY_PPAGE:
            p.move_to(p.cursor - page_size)
        elif key == curses.KEY_NPAGE:
            p.move_to(p.cursor + page_size)
        elif key == curses.KEY_HOME:
            p.move_to(0)
        elif key == curses.KEY_END:
            p.move_to(len(p.files) - 1)
        elif key == 14:  # Ctrl-N
            p.move_to(p.cursor + 1)
        elif key == 16:  # Ctrl-P
            p.move_to(p.cursor - 1)
        elif key == 1:  # Ctrl-A
            p.move_to(0)
        elif key == 5:  # Ctrl-E
            p.move_to(len(p.files) - 1)
        elif key == 4:  # Ctrl-D
            p.move_to(p.cursor + half_page)
        elif key == 21:  # Ctrl-U
            p.move_to(p.cursor - half_page)
        elif key == 22:  # Ctrl-V
            p.move_to(p.cursor + page_size)
        elif key == 12:  # Ctrl-L
            p.reload()
        elif key == 15:  # Ctrl-O - toggle main screen to see command output
            self.show_main_screen()
        elif 32 <= key <= 0x10FFFF:
            ch = chr(key)
            # Check keymaps first
            if ch in self.keymaps:
                self.keymaps[ch]()
                return
            if ch == "q":
                self.do_save_state()
                raise SystemExit(0)
            elif ch == "k":
                p.move_to(p.cursor - 1)
            elif ch == "j":
                p.move_to(p.cursor + 1)
            elif ch == "h":
                self.help_mode = True
            elif ch == "^":
                p.move_to(0)
            elif ch == "G":
                p.move_to(len(p.files) - 1)
            elif ch == "/":
                self.search_mode = True
                self.search_query = []
            elif ch == " ":
                f = p.selected_file()
                if f and f.name != "..":
                    if f.name in p.tagged:
                        del p.tagged[f.name]
                    else:
                        p.tagged[f.name] = True
                    p.move_to(p.cursor + 1)
            elif ch == "i":
                self.calc_selected_dir_sizes()
            elif ch == "+":
                p.tagged = {f.name: True for f in p.files if f.name != ".."}
            elif ch == "_":
                p.tagged = {}

    def run(self) -> None:
        self.scr.keypad(True)
        self.scr.timeout(-1)
        curses.set_escdelay(25)
        curses.raw()
        while True:
            self.draw()
            self.scr.refresh()
            # Wake up periodically while an OAuth login is live so the
            # remaining time in the panel header keeps counting down.
            self.scr.timeout(30000 if OAUTH_SESSIONS else -1)
            try:
                key = self.scr.get_wch()
            except curses.error:
                continue
            if isinstance(key, str):
                key = ord(key)
            if key == 3:  # Ctrl-C
                if self.ctrl_c_pending:
                    self.do_save_state()
                    break
                self.ctrl_c_pending = True
                self.err_msg = "press Ctrl-C again to terminate"
                continue
            if self.ctrl_c_pending:
                self.ctrl_c_pending = False
                self.err_msg = ""
            self.handle_key(key)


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


def main(stdscr: curses.window, dirs: list[str]) -> None:
    saved = load_state()
    theme = pick_theme(saved)
    init_colors(theme)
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

    # Register menus
    app.add_menu(
        "command",
        [
            MenuItem("c", "copy", app.action_copy),
            MenuItem("m", "move", app.action_move),
            MenuItem("d", "delete", app.action_remove),
            MenuItem("k", "mkdir", app.action_mkdir),
            MenuItem("t", "touch", app.action_touch),
            MenuItem("p", "chmod", app.action_chmod),
            MenuItem("r", "rename", app.action_rename),
            MenuItem("g", "chdir", app.action_chdir),
        ],
    )

    app.add_menu(
        "bookmark",
        [
            MenuItem("h", "home", lambda: app.action_chdir(home)),
            MenuItem(
                "d",
                "desktop",
                lambda: app.action_chdir(os.path.join(home, "Desktop")),
            ),
            MenuItem(
                "w",
                "downloads",
                lambda: app.action_chdir(os.path.join(home, "Downloads")),
            ),
            MenuItem(
                "g",
                "github",
                lambda: app.action_chdir(os.path.join(home, "github")),
            ),
            MenuItem(
                "i",
                "iproov",
                lambda: app.action_chdir(os.path.join(home, "iproov")),
            ),
            MenuItem(
                "b",
                "dropbox",
                lambda: app.action_chdir(os.path.join(home, "Dropbox")),
            ),
        ]
        + (
            [
                MenuItem(
                    "f",
                    "fork",
                    lambda: app.action_run("fork"),
                ),
            ]
            if sys.platform == "darwin"
            else []
        ),
    )

    app.add_menu(
        "edit/view",
        [
            MenuItem("e", "vi", lambda: app.action_run("vi %F")),
            MenuItem("m", "mcedit", lambda: app.action_run("mcedit %F")),
            MenuItem("v", "mcview", lambda: app.action_run("mcview %F")),
            MenuItem("l", "less", lambda: app.action_run("less %F")),
            MenuItem("j", "jq", lambda: app.action_run("cat %F | jq .")),
            MenuItem("x", "xxd", lambda: app.action_run("xxd -g 1 %F")),
        ]
        + (
            [MenuItem("c", "cot", lambda: app.action_run("cot %F"))]
            if sys.platform == "darwin"
            else []
        ),
    )

    # Register keymaps
    app.add_keymap("x", lambda: app.menu_selector("command"))
    app.add_keymap("b", lambda: app.menu_selector("bookmark"))
    app.add_keymap("e", lambda: app.menu_selector("edit/view"))
    app.add_keymap(";", lambda: setattr(app, "cmd_mode", 1))
    app.add_keymap(":", lambda: setattr(app, "cmd_mode", 2))
    app.add_keymap("r", lambda: app.action_remotes())
    app.add_keymap("s", lambda: app.start_grep(False))
    app.add_keymap("S", lambda: app.start_grep(True))
    app.add_keymap("p", lambda: app.action_processes())
    app.add_keymap("o", lambda: app.action_path_viewer())
    app.add_keymap("k", lambda: app.action_env_viewer())
    app.add_keymap("=", lambda: app.action_sync_panels())
    app.add_keymap("T", lambda: app.action_toggle_theme())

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
    log.info("starting xc.py")
    try:
        curses.wrapper(main, dirs)
    except (SystemExit, KeyboardInterrupt):
        pass
    finally:
        oauth_logout_all()
        remove_temp_copies()


if __name__ == "__main__":
    entry()
