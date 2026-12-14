"""Adding a second/third account must not ask for the school link again."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import desktop_gui as gui

DEPT = "5f39e4d995092852"


class AddAccountTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config.local.json"
        self.path.write_text(json.dumps({
            "reserve": [
                {"username": "u1", "password": "p1", "deptIdEnc": DEPT,
                 "time": ["10:00", "21:00"], "daysofweek": ["Monday"]},
                {"username": "u2", "password": "p2", "deptIdEnc": DEPT,
                 "time": ["10:00", "21:00"], "daysofweek": ["Monday"]},
            ],
            "deptIdEnc": DEPT,
        }, ensure_ascii=False), encoding="utf-8")
        patcher = mock.patch.object(gui, "CONFIG_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        # No network, no Windows task queries.
        for name in ("_load_rooms", "_refresh_schedule"):
            patch = mock.patch.object(gui.SeatApp, name)
            patch.start()
            self.addCleanup(patch.stop)
        self.app = gui.SeatApp()
        self.app.withdraw()
        self.addCleanup(self.app.destroy)

    def config(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_a_new_account_inherits_the_school_and_saves(self):
        self.app._navigate("accounts", refresh=False)
        self.app._add_account()
        self.assertEqual(self.app.account_index, 2)
        self.assertEqual(self.app.dept_id.get(), DEPT)
        # A blank account is not an unsaved schedule edit.
        self.assertFalse(self.app._schedule_dirty())
        # Typing the username of a blank account is not a school switch.
        self.app.username.set("13427668618")
        self.app.password.set("secret")
        self.assertEqual(self.app.dept_id.get(), DEPT)
        self.assertFalse(self.app._schedule_dirty())
        with mock.patch.object(gui.messagebox, "showerror") as showerror:
            self.app._save_account()
        showerror.assert_not_called()
        third = self.config()["reserve"][2]
        self.assertEqual(third["username"], "13427668618")
        self.assertEqual(third["deptIdEnc"], DEPT)

    def test_an_existing_account_renamed_still_needs_its_school_confirmed(self):
        self.app.account_combo.current(1)
        self.app._select_account()
        self.assertEqual(self.app.dept_id.get(), DEPT)
        self.app.username.set("renamed")
        # Renaming an existing account clears the inherited link on purpose.
        self.assertEqual(self.app.dept_id.get(), "")
        with mock.patch.object(gui.messagebox, "showerror") as showerror:
            self.app._save_account()
        self.assertTrue(showerror.called)
        self.assertIn("deptIdEnc", showerror.call_args.args[1])

    def test_an_account_can_switch_school_from_the_account_page(self):
        self.app._navigate("accounts", refresh=False)
        self.app._add_account()
        self.app.username.set("13427668618")
        self.app.password.set("secret")
        new_dept = "0123456789abcdef"
        self.app.dept_id.set(new_dept)
        with mock.patch.object(gui.messagebox, "showerror") as showerror:
            self.app._save_account()
        showerror.assert_not_called()
        self.assertEqual(self.config()["reserve"][2]["deptIdEnc"], new_dept)


if __name__ == "__main__":
    unittest.main()
