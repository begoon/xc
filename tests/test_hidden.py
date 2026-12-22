"""The dot file toggle is per panel and saved per panel."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import xc  # noqa: E402


class HiddenTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_toggle_changes_only_the_active_panel(self):
        (self.dir / ".dot").touch()
        a: Any = xc.App.__new__(xc.App)
        a.show_info = lambda msg: None
        a.panels = [
            xc.Panel(str(self.dir), xc.LocalFS(), [], self.fail, self.fail)
            for _ in range(2)
        ]

        def shown():
            return [any(f.name == ".dot" for f in p.files) for p in a.panels]

        a.active = 1
        a.action_toggle_hidden()
        self.assertEqual(shown(), [True, False])
        a.active = 0
        a.action_toggle_hidden()
        self.assertEqual(shown(), [False, False])
        a.action_toggle_hidden()
        self.assertEqual(shown(), [True, False])

    def test_state(self):
        with mock.patch.object(xc, "xc_dir", lambda: self.dir):
            xc.save_state(xc.AppState(show_hidden=[True, False]))
            self.assertEqual(xc.load_state().show_hidden, [True, False])
            for old, want in (
                (False, [False, False]),
                (True, [True, True]),
                ("bad", [True, True]),
            ):
                (self.dir / "xc.json").write_text(
                    json.dumps({"show_hidden": old})
                )
                self.assertEqual(xc.load_state().show_hidden, want)


if __name__ == "__main__":
    unittest.main()
