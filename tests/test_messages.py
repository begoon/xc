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


if __name__ == "__main__":
    unittest.main()
