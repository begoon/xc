"""R opens the GitHub page of the repository in the active panel."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import xc  # noqa: E402

PAGE = "https://github.com/owner/my.repo-1"


class UrlTests(unittest.TestCase):
    def test_github(self):
        for remote in (
            "https://github.com/owner/my.repo-1.git",
            "https://github.com/owner/my.repo-1",
            "https://github.com/owner/my.repo-1/",
            "https://user:token@github.com/owner/my.repo-1.git",
            "http://www.github.com/owner/my.repo-1",
            "https://GitHub.com/owner/my.repo-1.git",
            "git@github.com:owner/my.repo-1.git",
            "github.com:owner/my.repo-1",
            "ssh://git@github.com/owner/my.repo-1.git",
            "ssh://git@ssh.github.com:443/owner/my.repo-1.git",
            "git://github.com/owner/my.repo-1.git",
        ):
            self.assertEqual(xc.github_url(remote), PAGE, remote)

    def test_others(self):
        for remote in (
            "",
            "git@gitlab.com:owner/repo.git",
            "https://github.com.evil.org/owner/repo",
            "https://evil.org/github.com/owner/repo",
            "https://notgithub.com/owner/repo",
            "https://github.com/owner",
            "https://github.com/owner/repo/extra",
            "https://github.com/owner/..",
            "/home/me/repos/github.com/repo.git",
            "file:///github.com/owner/repo",
        ):
            self.assertEqual(xc.github_url(remote), "", remote)


@unittest.skipUnless(shutil.which("git"), "needs git")
class ActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.repo = self.dir / "repo"
        (self.repo / "sub").mkdir(parents=True)
        self.git("init", "-q")
        a: Any = xc.App.__new__(xc.App)
        a.panels = [
            xc.Panel(str(self.repo), xc.LocalFS(), [], self.fail, self.fail)
            for _ in range(2)
        ]
        a.active = 0
        a.menus = {}
        a.show_info = mock.Mock()
        a.set_error = mock.Mock()
        a.menu_selector = mock.Mock()
        self.app = a
        patcher = mock.patch.object(xc, "_open_browser")
        self.browser = patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.repo), *args], check=True)

    def test_key_and_menu(self):
        self.app.define_actions()
        self.app.apply_keys({}, [])
        self.assertEqual(self.app.keys_for("open-github"), ["R"])
        self.app.build_menus({}, [])
        hints = [i.hint for i in self.app.menus["tools"].items]
        self.assertIn("open-github", hints)

    def test_one_remote_from_a_subdirectory(self):
        self.git("remote", "add", "origin", "git@github.com:o/r.git")
        self.git("remote", "add", "lab", "git@gitlab.com:o/r.git")
        self.app.panels[0].path = str(self.repo / "sub")
        self.app.action_open_github()
        self.browser.assert_called_once_with("https://github.com/o/r")

    def test_same_page_twice(self):
        self.git("remote", "add", "origin", "git@github.com:o/r.git")
        self.git("remote", "add", "web", "https://github.com/o/r")
        self.app.action_open_github()
        self.browser.assert_called_once_with("https://github.com/o/r")

    def test_choice(self):
        self.git("remote", "add", "fork", "https://github.com/me/r.git")
        self.git("remote", "add", "origin", "git@github.com:o/r.git")
        self.app.action_open_github()
        self.browser.assert_not_called()
        self.app.menu_selector.assert_called_once_with("github")
        items = self.app.menus["github"].items
        self.assertEqual(
            [(i.key, i.label) for i in items],
            [("1", "origin  o/r"), ("2", "fork    me/r")],
        )
        items[1].action()
        self.browser.assert_called_once_with("https://github.com/me/r")

    def test_nothing_to_open(self):
        self.app.action_open_github()
        self.app.show_info.assert_called_with("this repository has no remotes")
        self.git("remote", "add", "origin", "git@gitlab.com:o/r.git")
        self.app.action_open_github()
        self.assertIn("no GitHub", self.app.show_info.call_args.args[0])
        self.app.panels[0].path = str(self.dir)
        self.app.action_open_github()
        self.assertIn("not a git", self.app.set_error.call_args.args[0])
        self.browser.assert_not_called()


if __name__ == "__main__":
    unittest.main()
