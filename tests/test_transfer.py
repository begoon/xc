"""Progress and cancellation of copies, downloads and uploads.

A transfer hook (installed by App.transfer while a copy runs) raises
OpCancelled when the user presses ESC/Ctrl-C. These tests install a hook
that cancels after a number of bytes and check that each backend stops
the transfer and leaves the destination untouched.
"""

import ast
import base64
import contextlib
import hashlib
import http.server
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import types
import unittest
import urllib.parse

import xc

MB = 1024 * 1024


@contextlib.contextmanager
def cancel_after(limit):
    """Cancel the transfer once a stream reaches *limit* bytes."""
    seen = []

    def hook(pos):
        if pos is not None:
            seen.append(pos)
            if pos >= limit:
                raise xc.OpCancelled()

    xc._transfer_hooks.append(hook)
    try:
        yield seen
    finally:
        xc._transfer_hooks.pop()


def has_module(name: str) -> bool:
    """True if the SDK is installed; CI runs without the cloud SDKs."""
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


class StreamTests(unittest.TestCase):
    def test_reader_reports_positions_in_chunks(self):
        data = os.urandom(3 * MB + 5)
        with cancel_after(1 << 62) as seen:
            out = xc.ProgressReader(io.BytesIO(data)).read()
        self.assertEqual(out, data)
        self.assertEqual(seen[-1], len(data))
        self.assertGreater(len(seen), 10)  # many ticks, not one

    def test_reader_cancels_mid_read(self):
        reader = xc.ProgressReader(io.BytesIO(bytes(4 * MB)))
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            reader.read()

    def test_cancel_is_not_an_exception(self):
        # SDK code catching Exception (and retrying) must not swallow it.
        self.assertFalse(issubclass(xc.OpCancelled, Exception))

    def test_upload_source_buffers_non_seekable_streams(self):
        class Pipe(io.RawIOBase):
            def __init__(self):
                self.data = io.BytesIO(b"payload")

            def readable(self):
                return True

            def readinto(self, b):
                return self.data.readinto(b)

        src = xc.upload_source(Pipe())
        self.assertTrue(src.seekable())
        self.assertEqual(xc.stream_size(src), 7)
        self.assertEqual(src.read(), b"payload")

    def test_writer_reports_download_size(self):
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            buf = xc.ProgressWriter()
            for _ in range(8):
                buf.write(bytes(256 * 1024))


class SSHTransferTests(unittest.TestCase):
    """SSHFS whose ssh commands run in a local shell."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fs = xc.SSHFS()
        self.fs._popen = lambda command, what="", **kw: subprocess.Popen(
            ["/bin/sh", "-c", command], **kw
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_large_download_streams(self):
        src = self.root / "big"
        data = os.urandom(5 * MB)
        src.write_bytes(data)
        with cancel_after(1 << 62) as seen:
            self.assertEqual(self.fs.read_file(str(src)).read(), data)
        self.assertGreater(len(seen), 5)

    def test_download_cancel(self):
        src = self.root / "big"
        src.write_bytes(bytes(16 * MB))
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            self.fs.read_file(str(src))

    def test_upload_cancel_keeps_existing_file(self):
        dst = self.root / "target"
        dst.write_bytes(b"original")
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            self.fs.write_file(str(dst), io.BytesIO(bytes(8 * MB)))
        self.assertEqual(dst.read_bytes(), b"original")
        self.assertEqual(
            [p.name for p in self.root.iterdir()], ["target"]
        )  # no .xc-copy- temp file left behind

    def test_upload_rewrites_existing_file_in_place(self):
        dst = self.root / "target"
        dst.write_bytes(b"original")
        inode = dst.stat().st_ino
        data = os.urandom(3 * MB)
        self.fs.write_file(str(dst), io.BytesIO(data))
        self.assertEqual(dst.read_bytes(), data)
        self.assertEqual(dst.stat().st_ino, inode)

    def test_remote_error_is_reported(self):
        with self.assertRaises(OSError):
            self.fs.write_file(
                str(self.root / "missing" / "x"), io.BytesIO(b"data")
            )
        with self.assertRaises(OSError):
            self.fs.read_file(str(self.root / "missing"))


class SSHHelperTests(unittest.TestCase):
    """ssh_helper runs on servers: old Pythons, nothing from xc.py."""

    def run_helper(self, *args, data=b""):
        # Like the server: the generated command in a plain shell, with an
        # isolated python3 (-I via PYTHONSAFEPATH is not needed: the
        # source is self-contained).
        cmd = xc.ssh_helper_command(*args)
        return subprocess.run(
            ["/bin/sh", "-c", cmd], input=data, capture_output=True
        )

    def test_source_parses_as_python_3_6(self):
        src = inspect.getsource(xc.ssh_helper)
        ast.parse(src, feature_version=(3, 6))

    def test_uses_nothing_from_xc(self):
        # Every global the helper (and its nested functions) loads must be
        # a builtin: the server runs its source alone. Walk the bytecode;
        # inspect.getclosurevars counts local imports as globals on 3.11.
        import builtins
        import dis

        def global_loads(code):
            for ins in dis.get_instructions(code):
                if ins.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
                    yield ins.argval
            for const in code.co_consts:
                if inspect.iscode(const):
                    yield from global_loads(const)

        used = set(global_loads(xc.ssh_helper.__code__))
        self.assertEqual(used - set(dir(builtins)), set())
        self.assertEqual(xc.ssh_helper.__code__.co_freevars, ())

    def test_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "f.txt")
            r = self.run_helper("write", target, "5", data=b"hello")
            self.assertEqual(r.returncode, 0, r.stderr)
            meta = {"mode": 0o600, "atime_ns": 10**18, "mtime_ns": 10**18}
            meta["link_target"] = None
            r = self.run_helper("setmeta", target, json.dumps(meta))
            self.assertEqual(r.returncode, 0, r.stderr)
            r = self.run_helper("stat", target)
            got = json.loads(r.stdout)
            self.assertEqual((got["mode"], got["mtime_ns"]), (0o600, 10**18))
            link = os.path.join(tmp, "l")
            r = self.run_helper("symlink", link, "f.txt")
            self.assertEqual(os.readlink(link), "f.txt")
            r = self.run_helper("write", target, "9", data=b"short")
            self.assertIn(b"incomplete upload: 5 of 9", r.stderr)
            with open(target, "rb") as f:
                self.assertEqual(f.read(), b"hello")
            self.assertEqual(sorted(os.listdir(tmp)), ["f.txt", "l"])

    def test_errors_are_one_line(self):
        r = self.run_helper("stat", "/nonexistent/x")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(r.stderr.decode().startswith("stat: "), r.stderr)
        self.assertNotIn(b"Traceback", r.stderr)
        r = self.run_helper("nope")
        self.assertIn(b"unknown command", r.stderr)


class FakeS3(http.server.BaseHTTPRequestHandler):
    """Just enough S3 for put_object/get_object with path addressing."""

    objects: dict = {}

    def log_message(self, *args):
        pass

    def _body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", ""):
            out = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0], 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b""):
                        pass  # trailers (aws-chunked checksums)
                    return out
                out += self.rfile.read(size)
                self.rfile.readline()
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def do_PUT(self):
        try:
            body = self._body()
        except Exception:
            return  # client went away mid-upload: store nothing
        expected = self.headers.get("x-amz-decoded-content-length")
        if expected is not None and int(expected) != len(body):
            return
        self.objects[self.path] = body
        self.send_response(200)
        self.send_header("ETag", '"x"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        body = self.objects.get(self.path.split("?")[0])
        if body is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


@unittest.skipUnless(has_module("boto3"), "boto3 is not installed")
class S3TransferTests(unittest.TestCase):
    """Real boto3 against a local HTTP server: a cancel must get through
    botocore (no retry, no wrapping) and no object may be stored."""

    @classmethod
    def setUpClass(cls):
        import boto3
        from botocore.config import Config

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = boto3.client(
            "s3",
            endpoint_url=f"http://127.0.0.1:{cls.server.server_port}",
            aws_access_key_id="x",
            aws_secret_access_key="x",
            region_name="us-east-1",
            config=Config(
                s3={"addressing_style": "path"},
                retries={"max_attempts": 1},
            ),
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeS3.objects.clear()
        self.fs = xc.S3FS()
        self.fs.client = self.client
        self.fs.bucket = "bucket"

    def test_upload(self):
        data = os.urandom(3 * MB)
        with cancel_after(1 << 62) as seen:
            self.fs.write_file("dir/key", io.BytesIO(data))
        self.assertEqual(FakeS3.objects["/bucket/dir/key"], data)
        self.assertEqual(max(seen), len(data))

    def test_upload_cancel(self):
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            self.fs.write_file("key", io.BytesIO(bytes(8 * MB)))
        self.assertNotIn("/bucket/key", FakeS3.objects)

    def test_download_cancel(self):
        FakeS3.objects["/bucket/key"] = bytes(8 * MB)
        body = self.fs.read_file("key")
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            xc.ProgressReader(body).read()


def md5(data):
    return base64.b64encode(hashlib.md5(data).digest()).decode()


class FakeGCS(http.server.BaseHTTPRequestHandler):
    """Media download and resumable upload of the GCS JSON API."""

    objects: dict = {}
    uploads: dict = {}

    def log_message(self, *args):
        pass

    def reply(self, code, body=b"", headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        name = urllib.parse.unquote(path.rsplit("/o/", 1)[-1])
        if name not in self.objects:
            return self.reply(404)
        data = self.objects[name]
        self.reply(200, data, {"x-goog-hash": f"md5={md5(data)}"})

    def do_POST(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        name = q.get("name", [None])[0] or json.loads(body or b"{}")["name"]
        upload_id = str(len(self.uploads) + 1)
        self.uploads[upload_id] = [name, b""]
        host = self.headers["Host"]
        self.reply(
            200, headers={"Location": f"http://{host}/up?upload_id={upload_id}"}
        )

    def do_PUT(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        upload = self.uploads[q["upload_id"][0]]
        upload[1] += self.rfile.read(int(self.headers.get("Content-Length", 0)))
        total = self.headers.get("Content-Range", "").rsplit("/", 1)[-1]
        if total != "*" and int(total) == len(upload[1]):
            self.objects[upload[0]] = upload[1]
            meta = {
                "name": upload[0],
                "bucket": "bucket",
                "size": total,
                "md5Hash": md5(upload[1]),
            }
            return self.reply(200, json.dumps(meta).encode())
        self.reply(308, headers={"Range": f"bytes=0-{len(upload[1]) - 1}"})


@unittest.skipUnless(
    has_module("google.cloud.storage"), "google-cloud-storage is not installed"
)
class GCSTransferTests(unittest.TestCase):
    """google-cloud-storage against a local server: chunked resumable
    uploads read the stream between requests, so a cancel stops them."""

    @classmethod
    def setUpClass(cls):
        from google.auth.credentials import AnonymousCredentials
        from google.cloud import storage

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGCS)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = storage.Client(
            project="test",
            credentials=AnonymousCredentials(),
            client_options={
                "api_endpoint": f"http://127.0.0.1:{cls.server.server_port}"
            },
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeGCS.objects.clear()
        self.fs = xc.GCSFS()
        self.fs.client = self.client
        self.fs.bucket_name = "bucket"

    def test_upload_and_download(self):
        data = os.urandom(9 * MB)  # more than one 8 MB chunk
        self.fs.write_file("dir/key", io.BytesIO(data))
        self.assertEqual(FakeGCS.objects["dir/key"], data)
        with cancel_after(1 << 62) as seen:
            self.assertEqual(self.fs.read_file("dir/key").read(), data)
        self.assertGreater(len(seen), 5)

    def test_upload_cancel(self):
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            self.fs.write_file("key", io.BytesIO(bytes(20 * MB)))
        self.assertNotIn("key", FakeGCS.objects)

    def test_download_cancel(self):
        FakeGCS.objects["key"] = bytes(8 * MB)
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            self.fs.read_file("key")


class FakeResponse:
    def __init__(self, data):
        self.data = data
        self.closed = False
        self.raw = self  # OCI: resp.data.raw.stream(...)

    def iter_content(self, size):
        for i in range(0, len(self.data), size):
            yield self.data[i : i + size]

    def stream(self, size, decode_content=False):
        return self.iter_content(size)

    def close(self):
        self.closed = True


class SDKLoopTests(unittest.TestCase):
    """Dropbox and OCI downloads are read in chunks (fake SDK clients)."""

    def test_dropbox_download_streams_and_cancels(self):
        fs = xc.DropboxFS()
        resp = FakeResponse(bytes(8 * MB))
        fs.dbx = types.SimpleNamespace(files_download=lambda path: (None, resp))
        fs._client = lambda: None
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            fs.read_file("key")
        self.assertTrue(resp.closed)
        data = os.urandom(MB + 3)
        fs.dbx.files_download = lambda path: (None, FakeResponse(data))
        self.assertEqual(fs.read_file("key").read(), data)

    @unittest.skipUnless(has_module("dropbox"), "dropbox is not installed")
    def test_dropbox_upload_session_cancels(self):
        fs = xc.DropboxFS()
        calls = []
        fs.dbx = types.SimpleNamespace(
            files_upload_session_start=lambda chunk: (
                calls.append(len(chunk))
                or types.SimpleNamespace(session_id="s")
            ),
            files_upload_session_append_v2=lambda chunk, cursor: calls.append(
                len(chunk)
            ),
        )
        fs._client = lambda: None
        src = xc.ProgressReader(io.BytesIO(bytes(40 * MB)))
        with cancel_after(20 * MB), self.assertRaises(xc.OpCancelled):
            fs.write_file("key", src)
        self.assertEqual(sum(calls), 16 * MB)  # two chunks, never finished

    def test_oci_download_streams_and_cancels(self):
        fs = xc.OCIFS()
        fs.client = types.SimpleNamespace(
            get_object=lambda ns, bucket, path: types.SimpleNamespace(
                data=FakeResponse(bytes(8 * MB))
            )
        )
        with cancel_after(MB), self.assertRaises(xc.OpCancelled):
            fs.read_file("key")

    def test_oci_upload_passes_a_sized_stream(self):
        fs = xc.OCIFS()
        got = {}

        def put_object(ns, bucket, path, body, content_length):
            got["data"] = body.read()
            got["length"] = content_length

        fs.client = types.SimpleNamespace(put_object=put_object)
        fs.write_file("key", io.BytesIO(b"payload"))
        self.assertEqual(got, {"data": b"payload", "length": 7})


if __name__ == "__main__":
    unittest.main()
