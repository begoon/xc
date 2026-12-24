"""The Modified column toggle is per panel and saved per panel."""

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import xc  # noqa: E402


class ModifiedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def app(self) -> Any:
        a: Any = xc.App.__new__(xc.App)
        a.panels = [
            xc.Panel(str(self.dir), xc.LocalFS(), [], self.fail, self.fail)
            for _ in range(2)
        ]
        a.active = 1
        return a

    def test_toggle_changes_only_the_active_panel(self):
        a = self.app()
        a.action_toggle_modified()
        self.assertEqual([p.hide_modified for p in a.panels], [False, True])
        a.action_toggle_modified()
        self.assertEqual([p.hide_modified for p in a.panels], [False, False])

    def test_key(self):
        a = self.app()
        binding = {b.name: b for b in self.bindings(a)}["toggle-modified"]
        self.assertEqual(tuple(binding.keys), ("M",))

    def bindings(self, a):
        a.define_actions()
        return a.actions.values()

    def test_row_matches_columns(self):
        (self.dir / "notes.txt").write_text("x" * 5)
        a = self.app()
        p = a.panels[1]
        f = next(f for f in p.files if f.name == "notes.txt")
        for hide, count in ((False, 2), (True, 1)):
            p.hide_modified = hide
            row = xc.render_file(f, 40, hide_modified=hide)
            cols = a.panel_columns(p, 40)
            self.assertEqual(len(row), 40)
            self.assertEqual(len(cols), count)
            for c in cols:
                self.assertEqual(row[c], " ")
            size = row[cols[0] + 1 : cols[0] + 7]
            self.assertEqual(size.strip(), xc.format_size(5).strip())

    def test_state(self):
        with mock.patch.object(xc, "xc_dir", lambda: self.dir):
            xc.save_state(xc.AppState(hide_modified=[True, False]))
            self.assertEqual(xc.load_state().hide_modified, [True, False])
            (self.dir / "xc.json").write_text("{}")
            self.assertEqual(xc.load_state().hide_modified, [False, False])


if __name__ == "__main__":
    unittest.main()
