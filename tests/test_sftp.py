"""SFTP remote (SFTPFS) against a local paramiko SFTP server.

The server serves a temp directory, like an SFTP-only hosting account (no
shell). The client logs in with a PKCS#8 RSA key, the format paramiko
cannot read by itself.
"""

import io
import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import xc  # noqa: E402

paramiko: Any
try:
    import paramiko as _paramiko

    paramiko = _paramiko
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
except ImportError:  # CI runs without the remote SDKs
    paramiko = None


def cancel_after(limit: int):
    def hook(pos):
        if pos is not None and pos >= limit:
            raise xc.OpCancelled()

    return hook


if paramiko:

    class Handle(paramiko.SFTPHandle):
        def stat(self):
            return paramiko.SFTPAttributes.from_stat(
                os.fstat(self.readfile.fileno())  # type: ignore[attr-defined]
            )

    class StubSFTP(paramiko.SFTPServerInterface):
        root = ""

        def _real(self, path):
            path = self.canonicalize(path)
            return os.path.join(self.root, path.lstrip("/"))

        def _wrap(self, fn, *args):
            try:
                return fn(*args)
            except OSError as e:
                return paramiko.SFTPServer.convert_errno(e.errno)

        def canonicalize(self, path):
            return os.path.normpath("/" + path).replace("//", "/")

        def list_folder(self, path):
            def run():
                real = self._real(path)
                out = []
                for name in os.listdir(real):
                    attr = paramiko.SFTPAttributes.from_stat(
                        os.lstat(os.path.join(real, name))
                    )
                    attr.filename = name
                    out.append(attr)
                return out

            return self._wrap(run)

        def stat(self, path):
            return self._wrap(
                lambda: paramiko.SFTPAttributes.from_stat(
                    os.stat(self._real(path))
                )
            )

        def lstat(self, path):
            return self._wrap(
                lambda: paramiko.SFTPAttributes.from_stat(
                    os.lstat(self._real(path))
                )
            )

        def open(self, path, flags, attr):
            def run():
                fd = os.open(self._real(path), flags, 0o644)
                mode = "rb" if not flags & (os.O_WRONLY | os.O_RDWR) else "wb"
                f = os.fdopen(fd, mode)
                h = Handle(flags)
                h.filename = self._real(path)
                h.readfile = f
                h.writefile = f
                return h

            return self._wrap(run)

        def remove(self, path):
            return self._wrap(lambda: os.remove(self._real(path)) or 0)

        def rename(self, old, new):
            def run():
                if os.path.exists(self._real(new)):
                    raise FileExistsError(17, "exists")
                os.rename(self._real(old), self._real(new))
                return 0

            return self._wrap(run)

        def posix_rename(self, old, new):
            return self._wrap(
                lambda: os.replace(self._real(old), self._real(new)) or 0
            )

        def mkdir(self, path, attr):
            return self._wrap(lambda: os.mkdir(self._real(path)) or 0)

        def chattr(self, path, attr):
            def run():
                real = self._real(path)
                if attr.st_mode is not None:
                    os.chmod(real, attr.st_mode)
                if attr.st_atime is not None:
                    os.utime(real, (attr.st_atime, attr.st_mtime))
                return 0

            return self._wrap(run)

        def symlink(self, target, path):
            return self._wrap(lambda: os.symlink(target, self._real(path)) or 0)

        def readlink(self, path):
            return self._wrap(lambda: os.readlink(self._real(path)))

    class Server(paramiko.ServerInterface):
        def __init__(self, allowed):
            self.allowed = allowed

        def check_auth_publickey(self, username, key):
            if username == "deploy" and key.asbytes() == self.allowed.asbytes():
                return paramiko.AUTH_SUCCESSFUL
            return paramiko.AUTH_FAILED

        def get_allowed_auths(self, username):
            return "publickey"

        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED

        def check_channel_exec_request(self, channel, command):
            return False  # SFTP only, like the hosting accounts


@unittest.skipUnless(paramiko, "paramiko is not installed")
class SFTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        base = Path(cls.temp.name)
        cls.root = base / "srv"
        cls.root.mkdir()
        cls.home = base / "home"
        (cls.home / ".ssh").mkdir(parents=True)
        StubSFTP.root = str(cls.root)

        client_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        cls.key_path = cls.home / ".ssh" / "site.key"
        cls.key_path.write_bytes(
            client_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,  # "BEGIN PRIVATE KEY"
                serialization.NoEncryption(),
            )
        )
        allowed = paramiko.RSAKey(key=client_key)
        host_key = paramiko.RSAKey.generate(2048)

        cls.sock = socket.socket()
        cls.sock.bind(("127.0.0.1", 0))
        cls.sock.listen(8)
        cls.port = cls.sock.getsockname()[1]
        cls.transports = []

        def serve():
            while True:
                try:
                    conn, _ = cls.sock.accept()
                except OSError:
                    return
                t = paramiko.Transport(conn)
                t.add_server_key(host_key)
                t.set_subsystem_handler("sftp", paramiko.SFTPServer, StubSFTP)
                t.start_server(server=Server(allowed))
                cls.transports.append(t)

        threading.Thread(target=serve, daemon=True).start()
        # ~/.ssh/config maps the alias like the user's hosting entry.
        (cls.home / ".ssh" / "config").write_text(
            "Host site\n"
            "  HostName 127.0.0.1\n"
            "  User deploy\n"
            f"  Port {cls.port}\n"
            f"  IdentityFile {cls.key_path}\n"
        )
        cls.conf = cls.home / "site.sftp"
        cls.conf.write_text("kind=sftp\nhost=site\n")

    @classmethod
    def tearDownClass(cls):
        cls.sock.close()
        for t in cls.transports:
            t.close()
        cls.temp.cleanup()

    def setUp(self):
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.fs: Any = xc.SFTPFS().enter(b"", str(self.conf))
        self.addCleanup(self.fs.leave)
        self.addCleanup(xc._transfer_hooks.clear)

    def test_probe(self):
        self.assertTrue(xc.SFTPFS().probe(b"kind=sftp\nhost=site\n", "x.sftp"))
        self.assertFalse(xc.SFTPFS().probe(b"host=site\n", "x.ssh"))

    def test_write_list_read(self):
        self.fs.mkdir_all("site/public_html")
        self.fs.write_file("site/public_html/index.html", io.BytesIO(b"hello"))
        names = {f.name: f for f in self.fs.read_dir("site/public_html")}
        self.assertEqual(names["index.html"].size, 5)
        self.assertGreater(names["index.html"].mod_time, 0)
        self.assertTrue(
            {f.name: f for f in self.fs.read_dir("")}["site"].is_dir()
        )
        data = self.fs.read_file("site/public_html/index.html").read()
        self.assertEqual(data, b"hello")

    def test_overwrite_replaces_without_temp(self):
        self.fs.write_file("a.txt", io.BytesIO(b"old"))
        self.fs.write_file("a.txt", io.BytesIO(b"new content"))
        self.assertEqual((self.root / "a.txt").read_bytes(), b"new content")
        self.assertEqual(
            [n for n in os.listdir(self.root) if n.startswith(".xc-copy")], []
        )

    def test_upload_cancel_keeps_existing_file(self):
        (self.root / "big.bin").write_bytes(b"original")
        xc._transfer_hooks.append(cancel_after(256 * 1024))
        with self.assertRaises(xc.OpCancelled):
            self.fs.write_file("big.bin", io.BytesIO(b"x" * (4 << 20)))
        self.assertEqual((self.root / "big.bin").read_bytes(), b"original")
        self.assertEqual(
            [n for n in os.listdir(self.root) if n.startswith(".xc-copy")], []
        )

    def test_download_cancel(self):
        (self.root / "dl.bin").write_bytes(b"y" * (4 << 20))
        xc._transfer_hooks.append(cancel_after(256 * 1024))
        with self.assertRaises(xc.OpCancelled):
            self.fs.read_file("dl.bin")

    def test_metadata_round_trip(self):
        self.fs.write_file("m.txt", io.BytesIO(b"m"))
        meta = xc.FileMetadata(
            mode=0o640,
            atime_ns=1_700_000_000 * 10**9,
            mtime_ns=1_700_000_000 * 10**9,
        )
        self.fs.set_metadata("m.txt", meta)
        st = os.stat(self.root / "m.txt")
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)
        self.assertEqual(int(st.st_mtime), 1_700_000_000)
        got = self.fs.get_metadata("m.txt")
        self.assertEqual((got.mode, got.mtime_ns), (0o640, meta.mtime_ns))

    def test_root_key(self):
        self.fs.mkdir_all("www/docs")
        conf = self.home / "docs.sftp"
        conf.write_text("host=site\nroot=/www\n")
        fs: Any = xc.SFTPFS().enter(b"", str(conf))
        try:
            self.assertEqual([f.name for f in fs.read_dir("")], ["docs"])
        finally:
            fs.leave()

    def test_bad_login_is_reported(self):
        conf = self.home / "bad.sftp"
        conf.write_text("host=site\nuser=nobody\n")
        with self.assertRaisesRegex(OSError, "SFTP connection to site failed"):
            xc.SFTPFS().enter(b"", str(conf))


if __name__ == "__main__":
    unittest.main()
