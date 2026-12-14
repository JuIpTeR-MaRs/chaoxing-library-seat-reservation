"""Offline checks for moving account 2's next-day reservation to account 1."""

import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import transfer_seats as transfer
from run_log_view import format_transfer_log

LOCAL_TZ = dt.timezone(dt.timedelta(hours=8))
DAY = dt.date(2026, 11, 12)  # the day being booked by the nightly run


def epoch(day, text):
    return int(dt.datetime.fromisoformat(f"{day}T{text}")
               .replace(tzinfo=LOCAL_TZ).timestamp() * 1000)


def record_span(record):
    return (record["startTime"], record["endTime"])


class FakeSchool:
    """A minimal stand-in for the school's reservation API."""

    def __init__(self):
        self.records = []
        self.next_id = 100
        self.cancelled = []
        self.submitted = []
        self.prepared = []
        self.fail_cancel = set()
        self.fail_submit = set()  # (username, seat, chunk start) that must fail
        self.fail_then_unavailable = False
        self.unavailable = set()

    def add(self, username, roomid, seat, start, end, status=0, day=DAY):
        record = {"id": self.next_id, "username": username, "roomId": roomid,
                  "seatNum": seat, "startTime": epoch(day, start),
                  "endTime": epoch(day, end), "status": status}
        self.next_id += 1
        self.records.append(record)
        return record

    def records_of(self, username):
        return [record for record in self.records if record["username"] == username]

    def cancel(self, client, record_id):
        self.cancelled.append((client.username, str(record_id)))
        if int(record_id) in self.fail_cancel:
            raise RuntimeError("不可取消")
        self.records = [record for record in self.records
                        if not (record["username"] == client.username
                                and str(record["id"]) == str(record_id))]

    def _overlapping(self, record, chunk):
        start, end = epoch(DAY, chunk[0]), epoch(DAY, chunk[1])
        return record["startTime"] < end and start < record["endTime"]

    def submit(self, client, chunk, roomid, seat, captcha="", timeout=None,
               prepared_token=None):
        self.submitted.append((client.username, str(seat), chunk[0], chunk[1]))
        self.prepared.append(bool(prepared_token))
        if (client.username, str(seat), chunk[0]) in self.fail_submit:
            if self.fail_then_unavailable:
                # Simulate a network drop right after the failed submit: the
                # follow-up reservation query is then unavailable.
                self.unavailable.add(client.username)
            return {"success": False, "reason": "seat_taken",
                    "message": "该时间段已被预约"}
        for record in self.records:
            if record["status"] != 0 or not self._overlapping(record, chunk):
                continue
            if record["username"] == client.username:
                return {"success": False, "reason": "already_held",
                        "message": "当前时间段您已有预约"}
            if (str(record["seatNum"]) == str(seat)
                    and str(record["roomId"]) == str(roomid)):
                return {"success": False, "reason": "seat_taken",
                        "message": "该时间段已被预约"}
        self.add(client.username, roomid, seat, chunk[0], chunk[1])
        return {"success": True, "reason": None, "message": ""}


class FakeClient:
    def __init__(self, username, school):
        self.username = username
        self.school = school
        self.enable_slider = False
        self.requests = type("FakeRequests", (), {"headers": {}})()


class TransferTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config_path = Path(self.temp.name) / "config.local.json"
        self.school = FakeSchool()
        self.config = {
            "reserve": [
                {"username": "u1", "password": "p1", "roomid": "11031",
                 "seatid": ["144"], "time": ["11:00", "22:00"],
                 "daysofweek": ["Thursday"], "backups": []},
                {"username": "u2", "password": "p2", "roomid": "11031",
                 "seatid": ["142"], "time": ["11:00", "22:00"],
                 "daysofweek": ["Thursday"], "backups": []},
            ],
            "deptIdEnc": "dept",
            "transferToAccount": {"enabled": True, "from": 2, "to": 1,
                                  "at": "22:30"},
        }
        self.write_config()
        self.events = []
        sleep_patch = mock.patch.object(transfer.time, "sleep", return_value=None)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)
        for target, value in (
                ("reservation_fid_enc", mock.Mock(return_value="fid")),
                ("current_reservations", mock.Mock(side_effect=self._read)),
                ("cancel_reservation", mock.Mock(side_effect=self.school.cancel)),
                ("submit_chunk", mock.Mock(side_effect=self.school.submit)),
                ("solve_captcha", mock.Mock(return_value="captcha"))):
            patcher = mock.patch.object(transfer, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_config(self):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")

    def _read(self, client, fid_enc, timeout=None):
        if client.username in self.school.unavailable:
            return None
        return [dict(record) for record in self.school.records_of(client.username)]

    def seed_evidence(self):
        import scheduled_provenance as provenance
        data = {"version": 1, "accounts": {}}
        for user in self.config["reserve"]:
            data["accounts"][provenance.identity(user["username"])] = {
                "date": str(DAY), "records": [provenance.fingerprint(r)
                    for r in self.school.records_of(user["username"])]}
        self.config_path.with_name(provenance.STATE).write_text(json.dumps(data), encoding="utf-8")

    def run_transfer(self, **kwargs):
        if kwargs.pop("seed_evidence", True):
            self.seed_evidence()
        factory = kwargs.pop("client_factory",
                             lambda username, password, day: FakeClient(username,
                                                                        self.school))
        return transfer.transfer_day(self.config, str(self.config_path), DAY,
                                     emit=self.events.append, client_factory=factory,
                                     **kwargs)

    def parsed_events(self):
        return [json.loads(event) for event in self.events]


class ProvenanceGateTests(TransferTestBase):
    def setUp(self):
        super().setUp()
        self.source = self.school.add("u2", "11031", "142", "11:00", "22:00")

    def test_missing_evidence_including_force_and_preview(self):
        for options in ({}, {"force": True}, {"check_only": True}):
            result = self.run_transfer(seed_evidence=False, **options)
            self.assertEqual(result["result"], "skipped")
            self.assertEqual(self.school.cancelled, [])
            self.assertEqual(self.school.submitted, [])

    def test_changed_record_and_account_are_rejected(self):
        for key, value in (("id", 999), ("seatNum", "999"), ("roomId", "999"),
                           ("endTime", epoch(DAY, "23:00"))):
            self.seed_evidence()
            previous = self.source[key]
            self.source[key] = value
            self.assertEqual(self.run_transfer(seed_evidence=False)["result"], "skipped")
            self.source[key] = previous
        self.seed_evidence()
        self.config["reserve"][1]["username"] = "different"
        self.assertEqual(self.run_transfer(seed_evidence=False)["result"], "skipped")
        self.assertEqual(self.school.cancelled, [])

    def test_manual_target_conflict_blocks_entire_transfer(self):
        self.seed_evidence()
        self.school.add("u1", "11031", "144", "11:00", "15:00")
        self.assertEqual(self.run_transfer(seed_evidence=False)["result"], "skipped")
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])

    def test_corrupt_evidence_is_rejected(self):
        import scheduled_provenance as provenance
        self.config_path.with_name(provenance.STATE).write_text("{broken", encoding="utf-8")
        self.assertEqual(self.run_transfer(seed_evidence=False)["result"], "skipped")
        self.assertEqual(self.school.cancelled, [])


class ProvenanceCaptureTests(unittest.TestCase):
    def test_only_new_fully_submitted_records_get_evidence(self):
        import scheduled_provenance as provenance
        school = FakeSchool()
        record = school.add("u2", "11031", "0142", "11:00", "15:00")
        attempt = {"day": str(DAY), "roomId": "11031", "seatNum": "0142",
                   "startTime": "11:00", "endTime": "15:00"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.local.json"
            for before, attempts, expected in (([], [attempt], True),
                    (None, [attempt], False), ([record], [attempt], False),
                    ([], [], False), ([], [{**attempt, "endTime": "14:00"}], False)):
                provenance.save(path, "u2", DAY, before, attempts, [record])
                self.assertEqual(provenance.eligible(provenance.read(path), "u2", DAY, record), expected)
            old = {**record, "id": 99, "endTime": epoch(DAY, "12:00")}
            provenance.save(path, "u2", DAY, [old], [attempt], [record])
            self.assertFalse(provenance.eligible(provenance.read(path), "u2", DAY, record))


class SettingsTests(unittest.TestCase):
    def test_missing_setting_is_disabled(self):
        self.assertEqual(transfer.transfer_settings({"reserve": [{}, {}]}),
                         {"enabled": False, "from": 2, "to": 1, "at": "22:30"})

    def test_enabled_setting_is_read(self):
        settings = transfer.transfer_settings({"reserve": [{}, {}], "transferToAccount": {
            "enabled": True, "from": 2, "to": 1, "at": "22:30"}})
        self.assertEqual(settings, {"enabled": True, "from": 2, "to": 1,
                                    "at": "22:30"})

    def test_bad_time_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "HH:MM"):
            transfer.transfer_settings({"reserve": [{}, {}], "transferToAccount": {
                "enabled": True, "at": "22:3"}})

    def test_same_account_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "不能是同一个账号"):
            transfer.transfer_settings({"reserve": [{}, {}], "transferToAccount": {
                "enabled": True, "from": 1, "to": 1}})

    def test_out_of_range_account_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "超出范围"):
            transfer.transfer_settings({"reserve": [{}, {}], "transferToAccount": {
                "enabled": True, "from": 3, "to": 1}})

    def test_disabled_setting_does_not_validate_accounts(self):
        settings = transfer.transfer_settings({"reserve": [{}], "transferToAccount": {
            "enabled": False, "from": 5, "to": 1}})
        self.assertFalse(settings["enabled"])


class DecisionTests(TransferTestBase):
    def test_account1_complete_cancels_account2_only(self):
        account1 = self.school.add("u1", "11031", "144", "11:00", "22:00")
        account2 = self.school.add("u2", "11031", "142", "11:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "cancel_source")
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.cancelled, [("u2", str(account2["id"]))])
        self.assertEqual(self.school.submitted, [])
        self.assertEqual([record["id"] for record in self.school.records],
                         [account1["id"]])

    def test_fragmented_complete_target_is_replaced_by_single_source_record(self):
        first = self.school.add("u1", "11031", "144", "11:00", "15:00")
        second = self.school.add("u1", "11031", "155", "15:00", "19:00")
        third = self.school.add("u1", "11031", "144", "19:00", "22:00")
        source = self.school.add("u2", "11031", "142", "11:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "transfer")
        self.assertEqual(result["result"], "complete")
        self.assertIn("原是分段约满", result["message"])
        self.assertEqual({item[1] for item in self.school.cancelled},
                         {str(first["id"]), str(second["id"]),
                          str(third["id"]), str(source["id"])})
        self.assertEqual([item[2:] for item in self.school.submitted],
                         [("11:00", "15:00"), ("15:00", "19:00"),
                          ("19:00", "22:00")])
        self.assertEqual(self.school.records_of("u2"), [])
        held = sorted(record_span(record) for record in self.school.records_of("u1"))
        self.assertEqual(held[0][0], epoch(DAY, "11:00"))
        self.assertEqual(held[-1][1], epoch(DAY, "22:00"))
        self.assertEqual({record["seatNum"] for record in self.school.records_of("u1")},
                         {"142"})

    def test_fragmented_target_stays_when_source_is_also_fragmented(self):
        self.school.add("u1", "11031", "144", "11:00", "15:00")
        self.school.add("u1", "11031", "155", "15:00", "22:00")
        self.school.add("u2", "11031", "142", "11:00", "15:00")
        self.school.add("u2", "11031", "145", "15:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "cancel_source")
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.submitted, [])
        self.assertEqual(len(self.school.records_of("u1")), 2)
        self.assertEqual(self.school.records_of("u2"), [])

    def test_consolidation_is_skipped_without_evidence_for_account1_fragments(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.seed_evidence()
        self.school.add("u1", "11031", "144", "11:00", "15:00")
        self.school.add("u1", "11031", "155", "15:00", "22:00")
        result = self.run_transfer(seed_evidence=False)
        self.assertEqual(result["result"], "skipped")
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])

    def test_check_only_plan_for_consolidation(self):
        self.school.add("u1", "11031", "144", "11:00", "15:00")
        self.school.add("u1", "11031", "155", "15:00", "22:00")
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        result = self.run_transfer(check_only=True)
        plan = next(event for event in self.parsed_events()
                    if event.get("transfer") == "plan")
        self.assertEqual(plan["mode"], "transfer")
        self.assertEqual(len(plan["cancels"]), 3)
        self.assertEqual(len(plan["books"]), 3)
        self.assertIn("分段约满", result["message"])
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])

    def test_account2_complete_moves_every_record_to_account1(self):
        account2 = self.school.add("u2", "11031", "142", "11:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "transfer")
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.cancelled, [("u2", str(account2["id"]))])
        self.assertEqual([item[2:] for item in self.school.submitted],
                         [("11:00", "15:00"), ("15:00", "19:00"),
                          ("19:00", "22:00")])
        coverage = [record_span(record) for record in self.school.records_of("u1")]
        self.assertEqual(coverage[0][0], epoch(DAY, "11:00"))
        self.assertEqual(coverage[-1][1], epoch(DAY, "22:00"))
        # The result event carries the queried reservation details for the popup.
        records = result["target"]["records"]
        self.assertEqual(len(records), 3)
        self.assertEqual({item["seat"] for item in records}, {"142"})
        self.assertTrue(all(item["id"] for item in records))

    def test_account1_partial_records_are_cancelled_before_the_move(self):
        account1 = self.school.add("u1", "11031", "144", "11:00", "15:00")
        account2 = self.school.add("u2", "11031", "142", "11:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["result"], "complete")
        self.assertIn(("u1", str(account1["id"])), self.school.cancelled)
        self.assertIn(("u2", str(account2["id"])), self.school.cancelled)
        # Account 1 must be able to re-book 11:00-15:00 after its own record was
        # cancelled first; the submits therefore only come from u1.
        self.assertEqual({item[0] for item in self.school.submitted}, {"u1"})

    def test_partial_source_is_cancelled_when_target_complete(self):
        """Account 1 complete -> account 2's records are cancelled even when partial."""
        account1 = self.school.add("u1", "11031", "144", "11:00", "22:00")
        account2 = self.school.add("u2", "11031", "142", "11:00", "15:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "cancel_source")
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.cancelled, [("u2", str(account2["id"]))])
        self.assertEqual(self.school.submitted, [])
        self.assertEqual([record["id"] for record in self.school.records],
                         [account1["id"]])

    def test_cross_window_target_record_keeps_its_outside_part(self):
        """A cancelled whole record must not lose the part outside the window."""
        self.school.add("u1", "11031", "144", "10:00", "14:00")
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "transfer")
        self.assertEqual(result["result"], "complete")
        held = sorted(record_span(record) for record in self.school.records_of("u1"))
        self.assertEqual(held[0], (epoch(DAY, "10:00"), epoch(DAY, "11:00")))
        self.assertEqual(held[-1][1], epoch(DAY, "22:00"))

    def test_check_only_does_not_write_the_state_file(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.run_transfer(check_only=True)
        self.assertFalse((Path(self.temp.name) / transfer.TRANSFER_STATE).exists())

    def test_partial_account2_fills_target_gap(self):
        """A partial source now fills the target's gap instead of doing nothing."""
        account2 = self.school.add("u2", "11031", "142", "11:00", "15:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "fill_gaps")
        self.assertEqual(result["result"], "partial")
        self.assertEqual(self.school.cancelled, [("u2", str(account2["id"]))])
        held1 = [record_span(record) for record in self.school.records_of("u1")]
        self.assertEqual(held1, [(epoch(DAY, "11:00"), epoch(DAY, "15:00"))])
        self.assertEqual(self.school.records_of("u2"), [])

    def test_nothing_booked_makes_no_changes(self):
        result = self.run_transfer()
        self.assertEqual(result["result"], "skipped")
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])

    def test_other_days_and_finished_records_are_ignored(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00",
                        day=DAY - dt.timedelta(days=1))
        self.school.add("u2", "11031", "142", "11:00", "22:00", status=2)
        result = self.run_transfer()
        self.assertEqual(result["result"], "skipped")
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])

    def test_check_only_prints_the_plan_without_touching_anything(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        result = self.run_transfer(check_only=True)
        self.assertEqual(result["result"], "skipped")
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])
        plan = next(event for event in self.parsed_events()
                    if event.get("transfer") == "plan")
        self.assertEqual(plan["mode"], "transfer")
        self.assertEqual(len(plan["books"]), 3)

    def test_login_failure_reports_unavailable(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")

        def failing_factory(username, password, day):
            raise transfer.TransferUnavailable("登录失败：密码错误")

        result = self.run_transfer(client_factory=failing_factory)
        self.assertEqual(result["result"], "unavailable")
        self.assertIn("登录失败", result["message"])
        self.assertEqual(self.school.cancelled, [])

    def test_unreadable_account2_records_report_unavailable(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.school.unavailable = {"u2"}
        result = self.run_transfer()
        self.assertEqual(result["result"], "unavailable")
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])

    def test_completed_day_is_skipped_by_the_state_file(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        (Path(self.temp.name) / transfer.TRANSFER_STATE).write_text(
            json.dumps({"date": str(DAY), "result": "complete"}), encoding="utf-8")
        result = self.run_transfer()
        self.assertEqual(result["result"], "skipped")
        self.assertIn("已经完成过转预约", result["message"])
        self.assertEqual(self.school.cancelled, [])

    def test_force_ignores_the_completed_state(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        (Path(self.temp.name) / transfer.TRANSFER_STATE).write_text(
            json.dumps({"date": str(DAY), "result": "complete"}), encoding="utf-8")
        result = self.run_transfer(force=True)
        self.assertEqual(result["result"], "complete")


class RebookSafetyTests(TransferTestBase):
    """2026-12-02: the seat sat unheld for 17.6s between cancel and re-book."""

    def test_the_first_rebooking_token_is_prepared_before_the_cancel(self):
        order = []
        self.school.add("u1", "11031", "144", "15:00", "22:00")
        source = self.school.add("u2", "11031", "142", "11:00", "18:00")
        original_cancel = self.school.cancel

        def cancel(client, record_id):
            order.append("cancel")
            return original_cancel(client, record_id)

        def prefetch(*_args, **_kwargs):
            order.append("prefetch")
            return "token", "value"

        with mock.patch.object(transfer, "seat_page_token", side_effect=prefetch), \
                mock.patch.object(transfer, "cancel_reservation", side_effect=cancel):
            result = self.run_transfer()
        self.assertEqual(result["mode"], "fill_gaps")
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.cancelled[0], ("u2", str(source["id"])))
        self.assertLess(order.index("prefetch"), order.index("cancel"))
        # The prepared token is used for the very first submit after the cancel.
        self.assertTrue(self.school.prepared[0])
        self.assertFalse(any(self.school.prepared[1:]))
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "15:00"), epoch(DAY, "18:00"))])

    def test_transfer_mode_prepares_the_outside_rebooking_too(self):
        order = []
        self.school.add("u1", "11031", "144", "11:00", "15:00")   # partial target
        self.school.add("u2", "11031", "142", "10:00", "22:00")   # crosses the window
        original_cancel = self.school.cancel

        def cancel(client, record_id):
            order.append("cancel")
            return original_cancel(client, record_id)

        def prefetch(*_args, **_kwargs):
            order.append("prefetch")
            return "token", "value"

        with mock.patch.object(transfer, "seat_page_token", side_effect=prefetch), \
                mock.patch.object(transfer, "cancel_reservation", side_effect=cancel):
            result = self.run_transfer()
        self.assertEqual(result["mode"], "transfer")
        # target record cancel, then the source record's outside part is prepared
        # and only then cancelled.
        self.assertEqual(order[:3], ["cancel", "prefetch", "cancel"])
        self.assertTrue(self.school.prepared[0])
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "10:00"), epoch(DAY, "11:00"))])


class AlreadyHeldTests(unittest.TestCase):
    """An "already held" reply is a claim, not proof (2026-11-27)."""

    def setUp(self):
        sleep = mock.patch.object(transfer.time, "sleep", return_value=None)
        sleep.start()
        self.addCleanup(sleep.stop)
        self.client = FakeClient("u1", FakeSchool())

    def test_a_held_reply_with_a_matching_record_counts_as_booked(self):
        answer = {"success": False, "reason": "already_held",
                  "message": "当前时间段您已有预约"}
        with mock.patch.object(transfer, "submit_chunk", return_value=answer):
            result = transfer._book_chunk(self.client, ["11:00", "15:00"], "11031",
                                          "144", {}, verify=lambda _chunk: True)
        self.assertTrue(result["success"])
        self.assertEqual(result["outcome"], "confirmed")
        self.assertIn("核对记录", result["message"])

    def test_a_held_reply_without_a_record_is_resubmitted(self):
        answers = [{"success": False, "reason": "already_held",
                    "message": "当前时间段您已有预约"},
                   {"success": True, "reason": None, "message": ""}]
        with mock.patch.object(transfer, "submit_chunk",
                               side_effect=answers) as submit:
            result = transfer._book_chunk(self.client, ["11:00", "15:00"], "11031",
                                          "144", {}, verify=lambda _chunk: False)
        self.assertTrue(result["success"])
        self.assertEqual(submit.call_count, 2)

    def test_an_unreadable_check_keeps_the_held_reply(self):
        answer = {"success": False, "reason": "already_held",
                  "message": "当前时间段您已有预约"}
        with mock.patch.object(transfer, "submit_chunk", return_value=answer):
            result = transfer._book_chunk(self.client, ["11:00", "15:00"], "11031",
                                          "144", {}, verify=lambda _chunk: None)
        self.assertFalse(result["success"])
        self.assertEqual(result["reason"], "already_held")


class RestoreFailureTests(TransferTestBase):
    def test_an_unrestorable_chunk_is_reported_explicitly(self):
        self.school.add("u1", "11031", "144", "15:00", "22:00")
        self.school.add("u2", "11031", "142", "11:00", "18:00")
        # The gap part, the outside re-booking and the restore all fail.
        self.school.fail_submit = {("u1", "142", "11:00"), ("u2", "142", "15:00"),
                                   ("u2", "142", "11:00")}
        result = self.run_transfer()
        self.assertEqual(result["result"], "partial")
        self.assertTrue(result.get("restore_failed"))
        self.assertTrue(any(event.get("transfer") == "restore_failed"
                            for event in self.parsed_events()))


class FillGapsTests(TransferTestBase):
    def test_partial_gap_fill_moves_only_the_overlapping_part(self):
        target = self.school.add("u1", "11031", "144", "15:00", "22:00")
        source = self.school.add("u2", "11031", "142", "11:00", "18:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "fill_gaps")
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.cancelled[0], ("u2", str(source["id"])))
        # Outside part is rebooked to account 2 for the gap between the cancel
        # and the target submit, but the run ends with account 2 empty.
        self.assertEqual(self.school.submitted[:2], [
            ("u2", "142", "15:00", "18:00"),
            ("u1", "142", "11:00", "15:00")])
        held1 = sorted(record_span(record) for record in self.school.records_of("u1"))
        self.assertEqual(held1, [(epoch(DAY, "11:00"), epoch(DAY, "15:00")),
                                 (epoch(DAY, "15:00"), epoch(DAY, "22:00"))])
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "15:00"), epoch(DAY, "18:00"))])

    def test_fill_gaps_leaves_target_records_untouched(self):
        target = self.school.add("u1", "11031", "144", "15:00", "22:00")
        self.school.add("u2", "11031", "142", "11:00", "18:00")
        self.run_transfer()
        self.assertNotIn(("u1", str(target["id"])), self.school.cancelled)

    def test_redundant_source_is_cancelled_when_it_cannot_fill_the_gap(self):
        """Account 1 already holds the whole source span: it can only no-show."""
        target = self.school.add("u1", "11031", "144", "15:00", "22:00")
        source = self.school.add("u2", "11031", "142", "15:00", "18:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "none")
        self.assertEqual(result["result"], "skipped")
        self.assertEqual(self.school.cancelled, [("u2", str(source["id"]))])
        self.assertEqual(self.school.submitted, [])
        self.assertEqual(self.school.records_of("u2"), [])

    def test_fill_gaps_failed_chunk_preserves_fallback(self):
        self.school.add("u1", "11031", "144", "15:00", "22:00")
        self.school.add("u2", "11031", "142", "11:00", "18:00")
        self.school.fail_submit = {("u1", "142", "11:00")}
        result = self.run_transfer()
        self.assertEqual(result["result"], "partial")
        self.assertTrue(result["restored"])
        held1 = sorted(record_span(record) for record in self.school.records_of("u1"))
        self.assertEqual(held1, [(epoch(DAY, "15:00"), epoch(DAY, "22:00"))])
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "15:00"), epoch(DAY, "18:00")),
             (epoch(DAY, "11:00"), epoch(DAY, "15:00"))])
        self.assertEqual(result["cleanup"]["remaining"], 0)

    def test_fill_gaps_check_only_prints_plan(self):
        self.school.add("u1", "11031", "144", "15:00", "22:00")
        source = self.school.add("u2", "11031", "142", "11:00", "18:00")
        result = self.run_transfer(check_only=True)
        self.assertEqual(result["result"], "skipped")
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])
        plan = next(event for event in self.parsed_events()
                    if event.get("transfer") == "plan")
        self.assertEqual(plan["mode"], "fill_gaps")
        self.assertEqual(plan["books"], [{"account": 1, "time": ["11:00", "15:00"],
                                          "seat": "142", "room": "11031"}])
        self.assertEqual(plan["cancels"], [{"account": 2, "id": source["id"],
                                            "time": ["11:00", "18:00"],
                                            "seat": "142", "room": "11031"}])


class ConsolidatedAccountsTests(TransferTestBase):
    def setUp(self):
        super().setUp()
        self.config["transferToAccount"].update(
            {"from": 3, "fillGapsOnly": True, "consolidateOnSuccess": True})
        self.config["reserve"][0]["time"] = ["14:00", "22:00"]
        self.config["reserve"].append({
            **self.config["reserve"][1], "username": "u3", "time": ["10:00", "14:00"],
        })
        self.afternoon = self.school.add("u1", "11031", "144", "14:00", "22:00")
        self.other = self.school.add("u2", "11031", "145", "10:00", "18:00")
        self.morning = self.school.add("u3", "11031", "144", "10:00", "14:00")
        token = mock.patch.object(transfer, "seat_page_token", return_value=("token", "value"))
        token.start()
        self.addCleanup(token.stop)

    def test_transfers_morning_before_clearance_and_preserves_afternoon(self):
        original_cancel = self.school.cancel

        def check_before_cancel(client, record_id):
            if client.username == "u2":
                self.assertTrue(any(record_span(record) == record_span(self.morning)
                                    for record in self.school.records_of("u1")))
            return original_cancel(client, record_id)

        with mock.patch.object(transfer, "cancel_reservation", side_effect=check_before_cancel):
            result = self.run_transfer()
        self.assertEqual(result["window"], ["10:00", "22:00"])
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.submitted, [("u1", "144", "10:00", "14:00")])
        self.assertIn(self.afternoon, self.school.records_of("u1"))
        self.assertEqual(self.school.records_of("u2"), [])
        self.assertEqual(self.school.records_of("u3"), [])

    def test_cleanup_preserves_manual_bookings_on_source_and_auxiliary_accounts(self):
        self.school.add("u1", "11031", "144", "10:00", "14:00")
        self.seed_evidence()
        manual_auxiliary = self.school.add("u2", "11031", "145", "18:00", "22:00")
        manual_source = self.school.add("u3", "11031", "144", "14:00", "18:00")

        result = self.run_transfer(seed_evidence=False)

        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.records_of("u2"), [manual_auxiliary])
        self.assertEqual(self.school.records_of("u3"), [manual_source])
        self.assertCountEqual(self.school.cancelled, [
            ("u2", str(self.other["id"])), ("u3", str(self.morning["id"])),
        ])

    def test_failed_transfer_keeps_restored_morning_and_other_account(self):
        self.school.fail_submit.add(("u1", "144", "10:00"))
        result = self.run_transfer()
        self.assertEqual(result["result"], "partial")
        self.assertEqual(self.school.records_of("u2"), [self.other])
        self.assertEqual([record_span(record) for record in self.school.records_of("u3")],
                         [record_span(self.morning)])
        self.assertEqual(self.school.records_of("u1"), [self.afternoon])

    def test_cleanup_retries_when_one_auxiliary_account_cannot_cancel(self):
        self.school.fail_cancel.add(self.other["id"])
        result = self.run_transfer()
        self.assertEqual(result["result"], "partial")
        self.assertEqual(result["other_cleanup"][2]["remaining"], 1)
        self.school.fail_cancel.clear()
        result = self.run_transfer()
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.records_of("u2"), [])
        self.assertEqual(self.school.submitted, [("u1", "144", "10:00", "14:00")])


class FillGapsOnlyTests(TransferTestBase):
    def setUp(self):
        super().setUp()
        self.config["transferToAccount"]["fillGapsOnly"] = True
        self.config["reserve"][0]["time"] = ["10:00", "22:00"]
        self.config["reserve"][1]["time"] = ["11:00", "22:00"]
        token = mock.patch.object(transfer, "seat_page_token", return_value=("token", "value"))
        token.start()
        self.addCleanup(token.stop)

    def test_split_target_stays_and_source_is_cleared(self):
        self.school.add("u1", "11031", "144", "10:00", "14:00")
        self.school.add("u1", "11031", "145", "14:00", "22:00")
        source = self.school.add("u2", "11031", "142", "10:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["result"], "complete")
        self.assertEqual(result["combined_missing"], [])
        # Account 1 is untouched; account 2 keeps nothing, so it cannot no-show.
        self.assertEqual(self.school.cancelled, [("u2", str(source["id"]))])
        self.assertEqual(len(self.school.records_of("u1")), 2)
        self.assertEqual(self.school.records_of("u2"), [])

    def test_source_full_only_fills_target_gap_before_restoring_outside(self):
        existing = self.school.add("u1", "11031", "144", "14:00", "22:00")
        source = self.school.add("u2", "11031", "142", "10:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["window"], ["10:00", "22:00"])
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.cancelled[0], ("u2", str(source["id"])))
        self.assertEqual(self.school.submitted[0], ("u1", "142", "10:00", "14:00"))
        self.assertTrue(self.school.prepared[0])
        self.assertIn(existing, self.school.records_of("u1"))
        self.assertEqual(len(result["restored"]), 2)
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "14:00"), epoch(DAY, "18:00")),
             (epoch(DAY, "18:00"), epoch(DAY, "22:00"))])

    def test_whole_gap_transfers_first_and_reports_common_gap(self):
        self.school.add("u1", "11031", "144", "13:00", "14:00")
        split = self.school.add("u2", "11031", "142", "10:00", "14:00")
        whole = self.school.add("u2", "11031", "142", "14:00", "18:00")
        result = self.run_transfer()
        self.assertEqual(self.school.cancelled[:2],
                         [("u2", str(whole["id"])), ("u2", str(split["id"]))])
        self.assertEqual(result["target"]["missing"], [["18:00", "22:00"]])
        self.assertEqual(result["combined_missing"], [["18:00", "22:00"]])
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "13:00"), epoch(DAY, "14:00"))])

    def test_definite_rejection_restores_and_failed_read_stops_next_cancel(self):
        first = self.school.add("u2", "11031", "142", "10:00", "14:00")
        second = self.school.add("u2", "11031", "142", "14:00", "18:00")
        self.school.fail_submit.add(("u1", "142", "10:00"))
        self.school.fail_then_unavailable = True
        result = self.run_transfer()
        self.assertIn(("u2", str(first["id"])), self.school.cancelled)
        self.assertIn(("u2", str(second["id"])), self.school.cancelled)
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "10:00"), epoch(DAY, "14:00"))])
        self.assertIn(("u2", "142", "10:00", "14:00"), self.school.submitted)
        self.assertIsNone(result["combined_missing"])
        self.assertEqual(result["pending_verification"][0]["time"], ["10:00", "14:00"])

    def test_unknown_submit_is_not_repeated_or_restored_while_unconfirmed(self):
        first = self.school.add("u2", "11031", "142", "10:00", "14:00")
        second = self.school.add("u2", "11031", "142", "14:00", "18:00")
        with mock.patch.object(transfer, "submit_chunk",
                               return_value={"success": False, "outcome": "unknown"}) as submit:
            result = self.run_transfer()
        self.assertEqual(self.school.cancelled,
                         [("u2", str(first["id"])), ("u2", str(second["id"]))])
        self.assertEqual(submit.call_count, 1)
        self.assertEqual(result["pending_verification"],
                         [{"account": 1, "time": ["10:00", "14:00"], "operation": "book"}])

    def test_prepare_failure_leaves_source_intact(self):
        source = self.school.add("u2", "11031", "142", "10:00", "14:00")
        with mock.patch.object(transfer, "seat_page_token", return_value=(None, None)):
            result = self.run_transfer()
        self.assertIn(source, self.school.records_of("u2"))
        self.assertEqual(self.school.cancelled, [])
        self.assertEqual(self.school.submitted, [])
        self.assertEqual(result["combined_missing"], [["14:00", "18:00"], ["18:00", "22:00"]])


class CleanupTests(TransferTestBase):
    """The buffer account must not keep a reservation nobody will check in."""

    def test_the_run_clears_account2_and_says_so(self):
        self.config["transferToAccount"]["fillGapsOnly"] = True
        self.write_config()
        self.school.add("u1", "11031", "144", "11:00", "22:00")
        source = self.school.add("u2", "11031", "142", "11:00", "15:00")
        result = self.run_transfer()
        self.assertEqual(result["result"], "complete")
        self.assertEqual(self.school.records_of("u2"), [])
        self.assertEqual(result["cleanup"]["remaining"], 0)
        self.assertEqual(result["cleanup"]["cancelled"][0]["id"], source["id"])
        self.assertIn("账号2的剩余定时预约已全部取消", result["message"])

    def test_check_only_lists_the_source_records_that_will_be_cleared(self):
        source = self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.run_transfer(check_only=True)
        plan = next(event for event in self.parsed_events()
                    if event.get("transfer") == "plan")
        self.assertEqual(plan["clear_source"], [
            {"account": 2, "id": source["id"], "time": ["11:00", "22:00"],
             "seat": "142", "room": "11031"}])
        self.assertEqual(self.school.cancelled, [])

    def test_an_aborted_run_keeps_the_source(self):
        """Nothing was cancelled or booked, so the only coverage must survive."""
        self.config["transferToAccount"]["fillGapsOnly"] = True
        self.config["reserve"][0]["time"] = ["10:00", "22:00"]
        self.config["reserve"][1]["time"] = ["11:00", "22:00"]
        self.write_config()
        self.school.add("u1", "11031", "144", "15:00", "22:00")
        source = self.school.add("u2", "11031", "142", "11:00", "15:00")
        with mock.patch.object(transfer, "seat_page_token", return_value=(None, None)):
            result = self.run_transfer()
        self.assertNotIn("cleanup", result)
        self.assertIn(source, self.school.records_of("u2"))

    def test_a_cancel_that_keeps_failing_is_reported(self):
        self.school.add("u1", "11031", "144", "11:00", "22:00")
        blocked = self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.school.fail_cancel = {blocked["id"]}
        result = self.run_transfer()
        self.assertEqual(result["result"], "partial")
        self.assertEqual(result["cleanup"]["remaining"], 1)
        self.assertIn("未能取消", result["message"])
        self.assertEqual(self.school.records_of("u2"), [blocked])


class FailureTests(TransferTestBase):
    def test_cross_window_source_record_is_cleared_after_the_move(self):
        self.school.add("u1", "11031", "144", "11:00", "22:00")
        self.school.add("u2", "11031", "142", "10:00", "22:00")
        result = self.run_transfer()
        self.assertEqual(result["mode"], "cancel_source")
        self.assertEqual(result["result"], "complete")
        # The part outside the window is not re-booked to account 2 any more:
        # a record left on the buffer account only becomes a no-show.
        self.assertEqual(self.school.records_of("u2"), [])
        self.assertEqual(result["cleanup"]["remaining"], 0)

    def test_cleanup_keeps_the_restore_when_the_target_read_failed(self):
        """Keep the fallback when the target read cannot confirm coverage."""
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.school.fail_submit = {("u1", "142", "15:00")}
        self.school.fail_then_unavailable = True
        result = self.run_transfer()
        self.assertEqual(result["result"], "partial")
        self.assertTrue(result["restored"])
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "15:00"), epoch(DAY, "19:00"))])
        self.assertEqual(result["cleanup"]["remaining"], 0)

    def test_state_write_failure_does_not_turn_success_into_error(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        with mock.patch.object(transfer, "_write_state",
                               side_effect=OSError("disk full")):
            result = self.run_transfer()
        self.assertEqual(result["result"], "complete")
        self.assertTrue(any(event.get("transfer") == "warning"
                            for event in self.parsed_events()))

    def test_failed_rebook_is_restored_and_kept(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.school.fail_submit = {("u1", "142", "15:00")}
        result = self.run_transfer()
        self.assertEqual(result["result"], "partial")
        self.assertTrue(result["restored"])
        self.assertTrue(all(item["success"] for item in result["restored"]))
        held = [record_span(record) for record in self.school.records_of("u1")]
        self.assertEqual(held, [(epoch(DAY, "11:00"), epoch(DAY, "15:00")),
                                (epoch(DAY, "19:00"), epoch(DAY, "22:00"))])
        self.assertCountEqual(
            [record_span(record) for record in self.school.records_of("u2")],
            [(epoch(DAY, "15:00"), epoch(DAY, "19:00"))])
        self.assertEqual(result["cleanup"]["remaining"], 0)

    def test_account2_record_that_cannot_be_cancelled_stays(self):
        blocked = self.school.add("u2", "11031", "142", "11:00", "15:00")
        moving = self.school.add("u2", "11031", "142", "15:00", "22:00")
        self.school.fail_cancel = {blocked["id"]}
        result = self.run_transfer()
        self.assertEqual(result["result"], "partial")
        self.assertIn(("u2", str(blocked["id"])), self.school.cancelled)
        self.assertIn(("u2", str(moving["id"])), self.school.cancelled)
        self.assertEqual([record["id"] for record in self.school.records_of("u2")],
                         [blocked["id"]])
        self.assertEqual(len(self.school.records_of("u1")), 2)

    def test_account2_cancel_failure_when_account1_is_complete(self):
        self.school.add("u1", "11031", "144", "11:00", "22:00")
        blocked = self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.school.fail_cancel = {blocked["id"]}
        result = self.run_transfer()
        self.assertEqual(result["mode"], "cancel_source")
        self.assertEqual(result["result"], "partial")
        self.assertEqual([record["id"] for record in self.school.records_of("u2")],
                         [blocked["id"]])

    def test_rebook_timeout_resolved_by_the_school_records(self):
        """An 'unknown' submit is not failure: the record list decides."""
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        original = self.school.submit

        def timed_out_then_landed(client, chunk, roomid, seat, captcha="", timeout=None):
            answer = original(client, chunk, roomid, seat, captcha, timeout)
            if chunk[0] == "11:00":
                return {"success": False, "reason": None, "outcome": "unknown",
                        "message": "ReadTimeout"}
            return answer

        with mock.patch.object(transfer, "submit_chunk",
                               side_effect=timed_out_then_landed):
            result = self.run_transfer()
        self.assertEqual(result["result"], "complete")
        self.assertEqual(result["restored"], [])


class StateTests(TransferTestBase):
    def test_a_completed_run_is_recorded_in_the_state_file(self):
        self.school.add("u2", "11031", "142", "11:00", "22:00")
        self.run_transfer()
        state = json.loads((Path(self.temp.name) / transfer.TRANSFER_STATE)
                           .read_text(encoding="utf-8"))
        self.assertEqual(state["date"], str(DAY))
        self.assertEqual(state["result"], "complete")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config_path = Path(self.temp.name) / "config.local.json"

    def run_main(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = transfer.main(["-u", str(self.config_path), *argv])
        lines = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
        return code, lines

    def test_disabled_config_skips_without_network(self):
        self.config_path.write_text(json.dumps({"reserve": [{}, {}]}),
                                    encoding="utf-8")
        code, lines = self.run_main("--check-only")
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1]["result"], "skipped")
        self.assertIn("未启用", lines[-1]["message"])

    def test_invalid_date_is_rejected(self):
        self.config_path.write_text(json.dumps({"reserve": [{}, {}]}),
                                    encoding="utf-8")
        code, lines = self.run_main("--date", "2020-01-01")
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["transfer"], "error")

    def test_bad_settings_are_reported(self):
        self.config_path.write_text(json.dumps({
            "reserve": [{}, {}],
            "transferToAccount": {"enabled": True, "from": 1, "to": 1},
        }), encoding="utf-8")
        code, lines = self.run_main("--check-only")
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["transfer"], "error")


class TransferTimeTests(unittest.TestCase):
    def test_too_early_run_is_skipped(self):
        now = dt.datetime(2026, 11, 11, 15, 0)
        self.assertFalse(transfer.wait_for_transfer_time({"at": "22:30"},
                                                         now_fn=lambda: now))

    def test_last_minutes_are_waited_out(self):
        slept = []
        now = dt.datetime(2026, 11, 11, 22, 25)
        self.assertTrue(transfer.wait_for_transfer_time(
            {"at": "22:30"}, now_fn=lambda: now, sleep_fn=slept.append))
        self.assertEqual(slept, [300.0])

    def test_time_already_passed_runs_at_once(self):
        now = dt.datetime(2026, 11, 11, 22, 31)
        self.assertTrue(transfer.wait_for_transfer_time({"at": "22:30"},
                                                        now_fn=lambda: now))


@unittest.skipUnless(sys.platform == "win32", "Windows desktop GUI")
class GuiScheduleDirtyTests(unittest.TestCase):
    """The schedule tab must not look dirty just because config changed externally."""

    def _write_config(self, path, weekend_start):
        data = {
            "reserve": [
                {"username": "u1", "password": "p1", "roomid": "11031",
                 "seatid": ["144"], "time": ["10:00", "22:00"],
                 "timesByWeekday": {"Saturday": [weekend_start, "21:00"],
                                    "Sunday": [weekend_start, "21:00"]},
                 "daysofweek": ["Monday"], "backups": []},
                {"username": "u2", "password": "p2", "roomid": "11031",
                 "seatid": ["142"], "time": ["10:00", "22:00"],
                 "timesByWeekday": {"Saturday": [weekend_start, "21:00"],
                                    "Sunday": [weekend_start, "21:00"]},
                 "daysofweek": ["Monday"], "backups": []},
            ],
            "deptIdEnc": "1234567890abcdef", "scheduleAt": "22:00",
        }
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_switch_works_and_external_change_is_not_dirty(self):
        import desktop_gui

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.local.json"
            self._write_config(config, "11:00")
            prompts = []

            def fake_askyesno(title, message, **_kwargs):
                prompts.append(title)
                return False  # a phantom prompt would then keep us on account 2

            def fake_task_status(**_kwargs):
                return {"state": "Ready", "at": None, "daysOfWeek": 0,
                        "nextRunTime": None, "lastRunTime": None,
                        "lastTaskResult": None}

            with mock.patch.object(desktop_gui, "CONFIG_PATH", config), \
                    mock.patch.object(desktop_gui, "task_status", fake_task_status), \
                    mock.patch.object(desktop_gui.SeatApp, "_load_rooms",
                                      lambda _self: None), \
                    mock.patch.object(desktop_gui.messagebox, "askyesno",
                                      fake_askyesno):
                app = desktop_gui.SeatApp()
                try:
                    app.withdraw()
                    values = app.account_combo["values"]
                    app.account_combo.set(values[1])
                    app._select_account()
                    self.assertEqual(app.account_index, 1)
                    # Change the file outside the window (e.g. weekend window).
                    self._write_config(config, "10:00")
                    self.assertFalse(app._schedule_dirty())
                    app.account_combo.set(values[0])
                    app._select_account()
                    self.assertEqual(app.account_index, 0)
                    self.assertEqual(prompts, [])
                    # A real edit is still detected.
                    app.schedule_seat.set("999")
                    self.assertTrue(app._schedule_dirty())
                finally:
                    app.destroy()


class TransferLogViewTests(unittest.TestCase):
    def test_result_events_are_rendered(self):
        result = {
            "transfer": "result", "date": str(DAY), "at": "22:30:05",
            "mode": "transfer", "result": "complete",
            "message": "账号2的预约已全部转给账号1",
            "from": 2, "to": 1, "window": ["11:00", "22:00"],
            "source": {"index": 2, "verified": "none", "remaining": [],
                       "coverage": [], "records": []},
            "target": {"index": 1, "verified": "complete", "missing": [],
                       "coverage": [["11:00", "15:00"], ["15:00", "22:00"]],
                       "records": [{"time": ["11:00", "15:00"], "seat": "142",
                                    "room": "11031", "id": 21, "status": 0}]},
            "cancelled": [{"account": 2, "id": 7, "time": ["11:00", "22:00"],
                           "seat": "142", "room": "11031"}],
            "booked": [{"account": 1, "time": ["11:00", "15:00"], "seat": "142",
                        "room": "11031", "success": True, "reason": None,
                        "message": ""}],
            "restored": [], "wait_timeout": None,
        }
        raw = "\n".join([json.dumps({"transfer": "start", "date": str(DAY)}),
                         json.dumps(result)])
        text = format_transfer_log(raw, "2026-11-11 22:31")
        self.assertIn("转预约", text)
        self.assertIn("完成", text)
        self.assertIn("账号 2 → 账号 1", text)
        self.assertIn("已取消", text)
        self.assertIn("11:00–15:00", text)
        self.assertIn("记录号 21", text)
        self.assertIn("待履约", text)
        self.assertIn("请在学习通", text)


if __name__ == "__main__":
    unittest.main()
