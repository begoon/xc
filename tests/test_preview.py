"""File preview in the opposite panel: text/hex guess, layout and keys."""

import curses
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import xc  # noqa: E402


def preview(data: bytes, truncated: bool = False) -> xc.Preview:
    return xc.Preview(xc.LocalFS(), "/f", "f", data, truncated)


def rows(v: xc.Preview, width: int) -> list[str]:
    return [v.row(i, width) for i in range(v.count(width))]


class GuessTests(unittest.TestCase):
    def test_text(self):
        for data in (
            b"",
            b"plain\ttext\r\n",
            "привет, мир\n".encode(),
            b"\x1b[31mred\x1b[0m\n",
            "text".encode("utf-16"),
            # a two-byte character across the end of the sample
            b"x" * (xc.PREVIEW_SAMPLE - 1) + "я".encode() * 10,
        ):
            self.assertFalse(xc.looks_binary(data), data[:20])

    def test_binary(self):
        for data in (
            b"\x7fELF\x02\x01\x01\0",
            b"\x89PNG\r\n\x1a\n",
            b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n",
            b"\x01\x02\x03\x04abc",
            b"cut \xd1",
        ):
            self.assertTrue(xc.looks_binary(data), data)


class LayoutTests(unittest.TestCase):
    def test_text_rows(self):
        v = preview(b"abcdef\n\n\tx\0\n")
        v.hex = False  # guessed as binary because of the NUL
        self.assertEqual(rows(v, 4), ["abcd", "ef", "", "    ", "    ", "x."])

    def test_wide_characters_fit(self):
        v = preview("日本語abc\n".encode())
        for width in (1, 3, 5, 80):
            lines = rows(v, width)
            self.assertEqual("".join(lines), "日本語abc")
            if width > 1:
                self.assertLessEqual(max(map(xc.text_width, lines)), width)

    def test_cut_character_is_dropped(self):
        v = preview("яя".encode()[:-1], truncated=True)
        v.hex = False  # real cut files are longer than the sample
        self.assertEqual(rows(v, 10), ["я"])

    def test_hex_rows(self):
        v = preview(bytes(range(60, 71)) + b"\0\xff")
        v.hex = True
        self.assertEqual(
            rows(v, 38),  # a panel on an 80-column terminal
            [
                "00000 3c 3d 3e 3f 40 41 42 43 <=>?@ABC",
                "00008 44 45 46 00 ff          DEF..",
            ],
        )
        for width in range(10, 200):
            self.assertLessEqual(max(map(len, rows(v, width))), width)

    def test_mode_switch_keeps_the_position(self):
        v = preview(b"0123456\n" * 1000)
        v.count(38)
        v.top = 500
        v.toggle_mode()
        self.assertEqual(v.count(38), 1000)
        self.assertEqual(v.top, 500)


class UnwrapTests(unittest.TestCase):
    def test_rows_scroll_sideways(self):
        v = preview("0123456789abc\nшорт\n日本語\n".encode())
        v.wrap = False
        self.assertEqual(rows(v, 10), ["0123456789abc", "шорт", "日本語"])
        v.left = 3
        # half of a wide character is a space
        self.assertEqual(rows(v, 10), ["3456789abc", "т", " 語"])
        v.left = 100
        v.clamp_left(10)
        self.assertEqual(v.left, 3)
        v.clamp_left(80)
        self.assertEqual(v.left, 0)

    def test_wrapping_keeps_the_first_line(self):
        v = preview(b"x" * 1000 + b"\n" + b"short\n" * 100)
        v.count(10)
        v.top = 100 + 7  # line 7 below the long one
        v.wrap = False
        self.assertEqual(v.count(10), 101)
        self.assertEqual(v.top, 8)
        v.wrap = True
        v.count(10)
        self.assertEqual(v.top, 107)


class ActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "a.txt").write_text("hello\n")
        (self.dir / "b.bin").write_bytes(b"\0\1\2")
        (self.dir / "sub").mkdir()
        a: Any = xc.App.__new__(xc.App)
        a.panels = [
            xc.Panel(str(self.dir), xc.LocalFS(), [], self.fail, self.fail)
            for _ in range(2)
        ]
        a.active = 0
        a.show_info = mock.Mock()
        a.help_mode = a.dlg_active = a.proc_mode = a.path_mode = False
        a.envv_mode = a.search_mode = False
        a.menu_active = ""
        a.cmd_mode = 0
        a.keymaps = {}
        a.define_actions()
        a.apply_keys({}, [])
        self.app = a

    def key(self, k: str | int) -> None:
        self.app.handle_key(xc.to_key(k))

    def open(self, name: str) -> Any:
        self.assertTrue(self.app.panels[0].select_name(name))
        self.key("v")
        return self.app.panels[1].preview

    def test_open_replace_close(self):
        self.assertFalse(self.open("a.txt").hex)
        self.assertEqual(self.app.active, 0)
        self.assertIsNone(self.app.panels[0].preview)
        self.assertTrue(self.open("b.bin").hex)
        self.assertIsNone(self.open("b.bin"))

    def test_directory_shows_a_note(self):
        v = self.open("sub")
        self.assertTrue(v.note)
        self.assertEqual(v.data, b"Directory")
        v.toggle_mode()
        self.assertFalse(v.hex)

    def test_follows_the_cursor(self):
        a = self.app
        self.assertFalse(a.stale_preview())  # no preview open
        self.open("a.txt")
        self.assertFalse(a.stale_preview())
        a.panels[0].select_name("b.bin")
        self.assertTrue(a.stale_preview())
        a.menu_active = "file"
        self.assertFalse(a.stale_preview())
        a.menu_active = ""
        a.follow_preview()
        self.assertEqual(a.panels[1].preview.title, "b.bin")
        self.assertFalse(a.stale_preview())
        a.panels[0].select_name("a.txt")
        self.key("\t")  # the preview panel is active: nothing to follow
        self.assertFalse(a.stale_preview())

    def test_large_remote_file_waits_for_the_key(self):
        a = self.app
        p = a.panels[0]
        p.fs = mock.Mock(spec=xc.S3FS)
        f = xc.VFile(name="big", size=xc.PREVIEW_FOLLOW_LIMIT + 1)
        p.files = [f]
        p.cursor = 0
        v = a.load_preview(p, f, follow=True)
        self.assertTrue(v.note and v.unloaded)
        self.assertIn(b"press v", v.data)
        p.fs.read_file.assert_not_called()
        a.panels[1].preview = v
        with mock.patch.object(a, "_read_preview", return_value=b"data"):
            self.key("v")
        self.assertEqual(a.panels[1].preview.data, b"data")

    def test_wrap_key(self):
        v = self.open("a.txt")
        self.key("\t")
        with mock.patch.object(self.app, "run_target") as run:
            self.key("w")  # swaps the panels in the file list
            self.assertFalse(v.wrap)
            self.key(curses.KEY_RIGHT)
            self.assertEqual((v.left, v.top), (8, 0))
            self.key(curses.KEY_LEFT)
            self.key(curses.KEY_LEFT)
            self.assertEqual(v.left, 0)
            run.assert_not_called()
        self.key("\t")
        self.app.panels[0].select_name("b.bin")
        self.app.follow_preview()
        v = self.app.panels[1].preview
        self.assertFalse(v.wrap)  # kept for the next file
        self.key("\t")
        self.key("w")  # nothing to wrap in hex
        self.assertFalse(v.wrap)
        self.key(curses.KEY_RIGHT)  # a page down, as before
        self.assertEqual((v.left, v.top), (0, v.rows))

    def drawn_panels(self) -> list[tuple[int, int, int]]:
        """(side, x, width) of the panels drawn on a 100x30 screen."""
        a = self.app
        a.scr = mock.Mock()
        a.scr.getmaxyx.return_value = (30, 100)
        a.cmd_hist_mode = False
        a.cmd_completions = []
        for name in ("draw_menu_bar", "draw_cmd_line", "draw_key_bar"):
            setattr(a, name, mock.Mock())
        with (
            mock.patch.object(a, "draw_panel") as draw,
            mock.patch.object(curses, "curs_set"),
        ):
            a.draw()
        return [
            (a.panels.index(c.args[4]), c.args[0], c.args[2])
            for c in draw.call_args_list
        ]

    def test_full_screen(self):
        both, full = [(0, 0, 50), (1, 50, 50)], [(1, 0, 100)]
        self.open("a.txt")
        self.key("\t")
        self.assertEqual(self.drawn_panels(), both)
        for leave in ("f", "\x1b"):
            self.key("f")
            self.assertEqual(self.drawn_panels(), full)
            self.key(leave)
            self.assertEqual(self.drawn_panels(), both)
            self.assertIsNotNone(self.app.panels[1].preview)
        self.key("f")
        self.key("\t")  # to the file list, which must be visible
        self.assertEqual((self.app.active, self.drawn_panels()), (0, both))
        self.key("\t")
        self.assertEqual(self.drawn_panels(), both)
        self.key("f")
        self.key("q")
        self.assertIsNone(self.app.panels[1].preview)
        self.assertEqual(self.drawn_panels(), both)

    def test_info_page(self):
        v = self.open("a.txt")
        with mock.patch.object(self.app, "run_target") as run:
            self.key("i")  # another action in the file list
        run.assert_called_once_with("dir-size")
        self.assertIsNone(v.info)
        self.key("\t")
        v.top = 3
        with mock.patch.object(xc, "sniff_file", return_value="ASCII text"):
            self.key("i")
        text = v.info.data.decode()
        for part in ("a.txt", "6 bytes", "Mode:", "Owner:", "ASCII text"):
            self.assertIn(part, text)
        self.key(curses.KEY_DOWN)
        self.assertEqual((v.info.top, v.top), (1, 3))
        self.key("i")
        self.assertIsNone(v.info)
        self.assertEqual(v.top, 3)

    def test_info_of_a_remote_file(self):
        v = preview(b"data")
        v.fs = mock.Mock(spec=xc.S3FS)
        v.file = xc.VFile(name="f", size=2048, mode=0o644)
        with mock.patch.object(xc, "sniff_file", return_value="T") as sniff:
            text = xc.file_info(v)
            self.assertEqual(sniff.call_args.args, ("", b"data"))
            self.assertIn("2,048 bytes (2.0k)", text)
            self.assertIn("0644", text)
            sniff.reset_mock()
            v.note = True  # not loaded: the note must not be sniffed
            self.assertIn("not loaded", xc.file_info(v))
            sniff.assert_not_called()

    @unittest.skipUnless(shutil.which("file"), "needs file(1)")
    def test_sniff(self):
        path = str(self.dir / "a.txt")
        self.assertIn("ASCII text", xc.sniff_file(path, b""))
        self.assertIn("ASCII text", xc.sniff_file("", b"hello\n"))
        self.assertIn("text/plain", xc.sniff_file(path, b"", "--mime"))

    def test_sniff_without_the_program(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            self.assertIn("not installed", xc.sniff_file("", b"x"))

    def test_cancelled_read(self):
        a = self.app
        with mock.patch.object(
            a, "_read_preview", side_effect=xc.OpCancelled()
        ):
            v = self.open("a.txt")
        self.assertTrue(v.unloaded)
        self.assertFalse(a.stale_preview())  # not retried by itself

    def test_fifo_is_refused(self):
        os.mkfifo(self.dir / "pipe")
        self.app.panels[0].reload()
        v = self.open("pipe")
        self.assertTrue(v.note)
        self.assertIn(b"not a regular file", v.data)

    def test_file_in_an_archive(self):
        with zipfile.ZipFile(self.dir / "z.zip", "w") as z:
            z.writestr("in/c.txt", "inside\n")
        p = self.app.panels[0]
        p.probes = [xc.ZipFS()]
        p.reload()
        p.select_name("z.zip")
        p.enter()
        p.select_name("in")
        p.enter()
        self.app.scr = mock.Mock()
        self.app.draw = mock.Mock()
        self.app.poll_cancel = lambda: False
        self.app.op_title = ""
        self.assertEqual(self.open("c.txt").data, b"inside\n")
        self.assertIsNone(self.app.progress_info)

    def test_large_file_is_cut(self):
        (self.dir / "a.txt").write_bytes(b"x" * (xc.PREVIEW_LIMIT + 5))
        v = self.open("a.txt")
        self.assertTrue(v.truncated)
        self.assertEqual(len(v.data), xc.PREVIEW_LIMIT)

    def test_keys_in_the_preview(self):
        v = self.open("a.txt")
        self.key("\t")
        self.assertEqual(self.app.active, 1)
        for k in "Vv":
            before = v.hex
            self.key(k)
            self.assertNotEqual(v.hex, before)
        self.key(curses.KEY_DOWN)
        self.assertEqual(v.top, 1)
        self.key("\x1b")
        self.assertIsNone(self.app.panels[1].preview)

    def test_file_commands_do_not_reach_the_hidden_list(self):
        self.open("a.txt")
        self.key("\t")
        with mock.patch.object(self.app, "run_target") as run:
            for k in (curses.KEY_F0 + 8, curses.KEY_F0 + 6, 10, "x", "P"):
                self.key(k)
            run.assert_not_called()
        labels = dict(self.app.key_bar_items())
        self.assertEqual((labels["8"], labels["10"]), ("", "Quit"))
        drawn: list[str] = []
        self.app.safe_addstr = lambda y, x, s, attr=0: drawn.append(s)
        with mock.patch.object(curses, "color_pair", return_value=0):
            self.app.draw_key_bar(0, 80)
        self.assertEqual("".join(drawn).split(), ["F1", "Help", "F10", "Quit"])


if __name__ == "__main__":
    unittest.main()
