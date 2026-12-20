"""Messages are shown as one modal message box per batch."""

import sys
import types
import unittest
from typing import Any
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import xc  # noqa: E402


def app() -> Any:
    a: Any = xc.App.__new__(xc.App)
    a.err_msg = ""
    a.dlg_active = False
    a.scr = types.SimpleNamespace(getmaxyx=lambda: (40, 120))
    a.opened = []

    def open_dialog(**kw):
        a.opened.append(kw)
        a.dlg_active = True

    a.open_dialog = open_dialog
    return a


class MessageTests(unittest.TestCase):
    def test_info_box(self):
        a = app()
        a.show_info("dot files hidden")
        a.flush_messages()
        (box,) = a.opened
        self.assertEqual(box["title"], "Information")
        self.assertFalse(box["danger"])
        self.assertEqual(box["buttons"], ["OK"])
        self.assertEqual(box["message"], "dot files hidden")
        self.assertTrue(a.dlg_center)

    def test_batch_is_one_red_box_without_duplicates(self):
        a = app()
        a.show_info("cancelled")
        a.set_error("a: permission denied")
        a.set_error("a: permission denied")
        a.flush_messages()
        (box,) = a.opened
        self.assertEqual(box["title"], "Error")
        self.assertTrue(box["danger"])
        self.assertEqual(box["message"], "cancelled\na: permission denied")
        self.assertEqual(a.err_msg, "a: permission denied")

    def test_waits_for_open_dialog_and_caps_the_list(self):
        a = app()
        a.dlg_active = True
        for i in range(11):
            a.set_error(f"file{i}: failed")
        a.flush_messages()
        self.assertEqual(a.opened, [])
        a.dlg_active = False
        a.flush_messages()
        lines = a.opened[0]["message"].split("\n")
        self.assertEqual(len(lines), 9)
        self.assertEqual(lines[-1], "... and 3 more")
        a.dlg_active = False
        a.flush_messages()
        self.assertEqual(len(a.opened), 1)  # queue was emptied

    def test_long_message_wraps(self):
        a = app()
        a.set_error("x " * 100)
        a.flush_messages()
        lines = a.opened[0]["message"].split("\n")
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(len(line) <= 72 for line in lines))

    def test_copied_path_is_quoted_on_its_own_line(self):
        a = app()
        a.panels = [
            types.SimpleNamespace(
                files=[xc.VFile("solid-fee-calculator.zip")],
                tagged={},
                selected_file=lambda: xc.VFile("solid-fee-calculator.zip"),
                disk_path=lambda n: "/Users/x/github/grafana/dist/" + n,
            )
        ]
        a.active = 0
        copied = []
        orig = xc.copy_to_clipboard
        xc.copy_to_clipboard = lambda text: copied.append(text) or "pbcopy"
        try:
            a.action_copy_path()
        finally:
            xc.copy_to_clipboard = orig
        a.flush_messages()
        path = "/Users/x/github/grafana/dist/solid-fee-calculator.zip"
        self.assertEqual(copied, [path])  # the clipboard gets no quotes
        self.assertEqual(a.opened[0]["message"], f'copied (pbcopy):\n"{path}"')

    def test_copy_name_copies_names_only(self):
        a = app()
        files = [xc.VFile(".."), xc.VFile("a b.txt"), xc.VFile("c.txt")]
        panel = types.SimpleNamespace(
            files=files,
            tagged={},
            selected_file=lambda: files[1],
            disk_path=lambda n: "/x/" + n,
        )
        a.panels = [panel]
        a.active = 0
        copied = []
        orig = xc.copy_to_clipboard
        xc.copy_to_clipboard = lambda text: copied.append(text) or "pbcopy"
        try:
            a.action_copy_name()  # the file under the cursor
            panel.tagged = {"a b.txt": True, "c.txt": True}
            a.action_copy_name()  # the tagged files, quoted if needed
            panel.selected_file = lambda: files[0]
            panel.tagged = {}
            a.action_copy_name()  # .. is never copied
        finally:
            xc.copy_to_clipboard = orig
        self.assertEqual(copied, ["a b.txt", '"a b.txt" c.txt'])
        a.flush_messages()
        self.assertEqual(
            a.opened[0]["message"],
            'copied (pbcopy):\n"a b.txt"\ncopied (pbcopy):\n"a b.txt"\n"c.txt"',
        )

    def test_long_path_wraps_at_width_not_at_hyphens(self):
        a = app()
        path = "/" + "a-b" * 30
        a.show_info(f'copied:\n"{path}"')
        a.flush_messages()
        lines = a.opened[0]["message"].split("\n")
        self.assertEqual(len(lines[1]), 72)
        self.assertEqual("".join(lines[1:]), f'"{path}"')


class McLookTests(unittest.TestCase):
    def test_directories_render_as_slash_name(self) -> None:
        up = xc.VFile("..", file_type=xc.FILE_TYPE_DIR)
        sub = xc.VFile("build", file_type=xc.FILE_TYPE_DIR)
        f = xc.VFile("notes.txt", size=2)
        self.assertTrue(xc.render_file(up, 40).startswith("/.. "))
        self.assertTrue(xc.render_file(sub, 40).startswith("/build "))
        self.assertNotIn("build/", xc.render_file(sub, 40))
        self.assertTrue(xc.render_file(f, 40).startswith(" notes.txt "))

    def test_quote_name(self) -> None:
        self.assertEqual(xc.quote_name("a b.zip"), '"a b.zip"')
        q = xc.quote_name("x" * 100 + ".zip", 20)
        self.assertEqual(len(q), 22)
        self.assertTrue(q.endswith('~.zip"'))


class EnvFilterTests(unittest.TestCase):
    ENV = [
        ("HOME", "/Users/x"),
        ("PATH", "/usr/bin:/opt/homebrew/bin"),
        ("TERM", "xterm-256color"),
        ("XC_THEME", "borland"),
    ]

    def test_empty_filter_keeps_all(self):
        self.assertEqual(xc.filter_env(self.ENV, "  "), self.ENV)

    def test_words_match_key_or_value_case_insensitive(self):
        self.assertEqual(
            [k for k, _ in xc.filter_env(self.ENV, "home")], ["HOME", "PATH"]
        )
        self.assertEqual(
            [k for k, _ in xc.filter_env(self.ENV, "path brew")], ["PATH"]
        )
        self.assertEqual(
            [k for k, _ in xc.filter_env(self.ENV, "theme=")], ["XC_THEME"]
        )

    def test_minus_word_excludes(self):
        self.assertEqual(
            [k for k, _ in xc.filter_env(self.ENV, "home -path")], ["HOME"]
        )

    def test_processes_filter_unchanged(self):
        p = xc.ProcInfo(pid=42, user="root", command="/usr/sbin/sshd -D")
        p.ports = ["tcp:22"]
        self.assertEqual(xc.filter_processes([p], "sshd tcp:22 42"), [p])
        self.assertEqual(xc.filter_processes([p], "sshd -root"), [])


class PathFilterTests(unittest.TestCase):
    def entries(self):
        return [
            xc.PathEntry(
                "/opt/homebrew/bin", True, 3, ["brew", "python3", "rg"]
            ),
            xc.PathEntry("/usr/bin", True, 2, ["python3", "ls"]),
            xc.PathEntry("/Users/x/.cargo/bin", True, 1, ["cargo"]),
            xc.PathEntry("/missing", False, 0),
        ]

    def paths(self, query):
        return [e.path for e in xc.filter_path_entries(self.entries(), query)]

    def test_matches_path_or_executable_names(self):
        self.assertEqual(
            self.paths("python"), ["/opt/homebrew/bin", "/usr/bin"]
        )
        self.assertEqual(self.paths("cargo"), ["/Users/x/.cargo/bin"])
        self.assertEqual(self.paths("MISSING"), ["/missing"])
        self.assertEqual(len(self.paths("")), 4)

    def test_minus_word_excludes(self):
        self.assertEqual(self.paths("python -brew"), ["/usr/bin"])

    def test_filter_names(self):
        names = ["python3", "python3-config", "pip3", "ls"]
        self.assertEqual(xc.filter_names(names, "py -config"), ["python3"])
        self.assertEqual(xc.filter_names(names, ""), names)

    def test_list_path_entries_keeps_names(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            for name, mode in (("tool", 0o755), ("data", 0o644)):
                path = os.path.join(d, name)
                Path(path).write_text("")
                os.chmod(path, mode)
            os.mkdir(os.path.join(d, "sub"))
            old = os.environ.get("PATH", "")
            os.environ["PATH"] = d + os.pathsep + d + "/nope"
            try:
                found = xc.list_path_entries()
            finally:
                os.environ["PATH"] = old
        self.assertEqual(found[0].names, ["tool"])
        self.assertEqual(found[0].count, 1)
        self.assertFalse(found[1].exists)

    def test_edit_filter(self):
        buf: list[str] = []
        self.assertTrue(xc.edit_filter(buf, xc.CharKey(ord("a"))))
        self.assertTrue(xc.edit_filter(buf, xc.CharKey(ord("b"))))
        self.assertEqual(buf, ["a", "b"])
        self.assertTrue(xc.edit_filter(buf, 127))
        self.assertEqual(buf, ["a"])
        self.assertTrue(xc.edit_filter(buf, 23))
        self.assertEqual(buf, [])
        self.assertFalse(xc.edit_filter(buf, xc.curses.KEY_UP))


class CompletionPopupTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        for n in ("folder-alpha", "folder-beta"):
            (d / n).mkdir()
        for i in range(30):
            (d / f"file-{i:02}.txt").write_text("")
        a: Any = xc.App.__new__(xc.App)
        a.cmd_line = []
        a.cmd_cursor = 0
        a.cmd_completions = []
        a.comp_cursor = a.comp_offset = 0
        a.comp_typed = ""
        a.shell_cwd = lambda: self.tmp.name
        a.panels = [types.SimpleNamespace(selected_file=lambda: None)]
        a.active = 0
        self.app = a

    def tearDown(self):
        self.tmp.cleanup()

    def type(self, text):
        self.app.cmd_insert_string(text)

    def line(self):
        return "".join(self.app.cmd_line)

    def test_several_matches_open_the_popup(self):
        self.type("ls f")
        self.app.complete_cmd()
        self.assertEqual(len(self.app.cmd_completions), 32)
        self.assertEqual(self.line(), "ls f")  # no longer common start

    def test_common_prefix_then_enter_inserts_folder(self):
        self.type("ls fo")
        self.app.complete_cmd()
        self.assertEqual(self.line(), "ls folder-")
        self.assertEqual(
            self.app.cmd_completions,
            [("folder-alpha", True), ("folder-beta", True)],
        )
        self.app.handle_completion_key(9)  # Tab: next
        self.app.handle_completion_key(10)  # Enter
        self.assertEqual(self.line(), "ls folder-beta/")
        self.assertEqual(self.app.cmd_completions, [])

    def test_typing_narrows_and_esc_keeps_the_line(self):
        self.type("cat fi")
        self.app.complete_cmd()
        self.assertEqual(self.line(), "cat file-")
        self.type("1")
        self.app.refresh_completions()
        self.assertEqual(len(self.app.cmd_completions), 10)  # 10..19
        self.app.handle_completion_key(xc.curses.KEY_END)
        self.app.handle_completion_key(10)
        self.assertEqual(self.line(), "cat file-19.txt ")
        self.type("fi")
        self.app.complete_cmd()
        self.app.handle_completion_key(27)
        self.assertEqual(self.app.cmd_completions, [])
        self.assertEqual(self.line(), "cat file-19.txt file-")

    def test_no_match_closes(self):
        self.type("ls fo")
        self.app.complete_cmd()
        self.type("zz")
        self.app.refresh_completions()
        self.assertEqual(self.app.cmd_completions, [])


if __name__ == "__main__":
    unittest.main()
