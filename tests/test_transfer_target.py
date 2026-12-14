"""The transfer section can pick which account receives the seats."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import desktop_gui as gui

DEPT = "5f39e4d995092852"


def account(username, schedule_at="22:00"):
    return {"username": username, "password": "secret", "roomid": "11031",
            "seatid": ["144"], "time": ["10:00", "21:00"],
            "daysofweek": ["Monday"], "scheduleAt": schedule_at}


class TransferTargetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "config.local.json"
        self.config.write_text(json.dumps({
            "deptIdEnc": DEPT,
            "reserve": [account("u1"), account("u2"), account("u3")],
            "transferToAccount": {"enabled": False, "from": 2, "to": 1, "at": "22:30"},
        }, ensure_ascii=False), encoding="utf-8")
        for target, value in (("CONFIG_PATH", self.config), ("_refresh_schedule", None)):
            patch = mock.patch.object(gui, target, value) if value is not None \
                else mock.patch.object(gui.SeatApp, target)
            patch.start()
            self.addCleanup(patch.stop)
        self.task_calls = []
        task_patch = mock.patch.object(gui, "task_status", self._task_status)
        task_patch.start()
        self.addCleanup(task_patch.stop)
        self.app = gui.SeatApp()
        self.app.withdraw()
        self.addCleanup(self.app.destroy)
        self.app.loaded_dept = DEPT
        self.app.room_names = {"主区域（11031）": "11031"}
        self.app.schedule_room.set("主区域（11031）")
        self.app.schedule_seat.set("144")
        self.app.schedule_start.set("10:00")
        self.app.schedule_end.set("21:00")
        self.app.schedule_at.set("22:00")
        for name, _label in gui.WEEKDAYS:
            self.app.schedule_days[name].set(False)
        self.app.schedule_days["Monday"].set(True)
        self.app.weekday_times = {}
        self.app.backup_plans = []
        self.app._work = lambda task, done, *args, **kwargs: done(task())

    def _task_status(self, action="Inspect", at=None, days=None, account=1, kind="reserve"):
        self.task_calls.append((action, at, days, account, kind))
        return {"state": "Ready", "at": None, "daysOfWeek": 0, "nextRunTime": None,
                "lastRunTime": None, "lastTaskResult": None}

    def _saved(self):
        return json.loads(self.config.read_text(encoding="utf-8"))

    def test_the_account_lists_offer_every_account(self):
        self.assertEqual(tuple(self.app.transfer_from_combo["values"]),
                         ("账号 1", "账号 2", "账号 3"))
        self.assertEqual(tuple(self.app.transfer_to_combo["values"]),
                         ("账号 1", "账号 2", "账号 3"))
        self.assertEqual(self.app.transfer_from.get(), "账号 2")
        self.assertEqual(self.app.transfer_to.get(), "账号 1")

    def test_choosing_the_recipient_is_saved_and_synced(self):
        self.app.transfer_enabled.set(True)
        self.app.transfer_from.set("账号 3")
        self.app.transfer_to.set("账号 1")
        self.app.transfer_at.set("22:30")
        self.app._save_schedule()
        transfer = self._saved()["transferToAccount"]
        self.assertEqual((transfer["enabled"], transfer["from"], transfer["to"], transfer["at"]),
                         (True, 3, 1, "22:30"))
        self.assertIn(("Set", "22:30", ["Monday"], 3, "transfer"), self.task_calls)

    def test_the_same_account_on_both_sides_is_rejected(self):
        self.app.transfer_enabled.set(True)
        self.app.transfer_from.set("账号 2")
        self.app.transfer_to.set("账号 2")
        before = self.config.read_text(encoding="utf-8")
        with mock.patch.object(gui.messagebox, "showerror") as error:
            self.app._save_schedule()
        self.assertTrue(error.called)
        self.assertIn("不能是同一个", error.call_args.args[1])
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_the_transfer_must_be_later_than_the_source_run(self):
        data = self._saved()
        data["reserve"][2]["scheduleAt"] = "23:00"
        self.config.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.app.transfer_enabled.set(True)
        self.app.transfer_from.set("账号 3")
        self.app.transfer_to.set("账号 1")
        self.app.transfer_at.set("22:30")
        with mock.patch.object(gui.messagebox, "showerror") as error:
            self.app._save_schedule()
        self.assertTrue(error.called)
        self.assertIn("账号 3", error.call_args.args[1])
        self.assertIn("23:00", error.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
