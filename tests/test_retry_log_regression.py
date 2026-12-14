import json
import unittest
from unittest import mock
from test_fast_sprint import FakeClient, run
import reserve_segments as runner
import pod_reservation as pod

class RegressionTests(unittest.TestCase):
    def test_initial_check_unavailable_blocks_retry(self):
        client = FakeClient(["timeout", "ok", "ok"], verify_fails=True)
        covered, events = run(client)
        self.assertEqual(len(client.submits), 3)
        self.assertEqual(len(covered), 2)

    def test_rejected_retry_timeout_checked_before_resubmit(self):
        for records in (None, [{"roomId": "11031", "seatNum": "144",
                               "startTime": "2026-11-05 10:00", "endTime": "2026-11-05 14:00"}]):
            client = FakeClient(["msg:安全验证已超时(代码:302)", "ok", "ok", "timeout"])
            with mock.patch.object(runner, "current_reservations", side_effect=[[], records]), mock.patch.object(runner, "chunk_landed", side_effect=lambda chunk, day, rows: bool(rows)):
                covered, events = run(client)
            self.assertEqual(len(client.submits), 4)
            self.assertTrue(any(e.get("verify") == "retry_result" for e in events))
            self.assertEqual(len(covered), 3 if records else 2)

    def test_retry_timeouts_are_checked_together_after_other_slots(self):
        client = FakeClient(["timeout"] * 3 + ["timeout"] * 3)
        order = []
        original = runner.submit_chunk
        def submit(*args, **kwargs):
            order.append(("submit", list(args[1])))
            return original(*args, **kwargs)
        def read(*args, **kwargs):
            order.append(("verify", None))
            return []
        with mock.patch.object(runner, "submit_chunk", side_effect=submit), mock.patch.object(
                runner, "current_reservations", side_effect=read):
            covered, events = run(client)
        self.assertEqual([kind for kind, _ in order],
                         ["submit"] * 3 + ["verify"] + ["submit"] * 3 + ["verify"])
        self.assertEqual(covered, [])
        self.assertEqual(len([e for e in events if e.get("verify") == "retry_result"]), 3)

    def test_overlapping_retry_waits_until_other_missing_slot_is_attempted(self):
        client = FakeClient(["msg:安全验证已超时(代码:302)", "timeout", "ok",
                             "timeout", "ok", "ok"])
        order = []
        original = runner.submit_chunk
        def submit(*args, **kwargs):
            order.append(("submit", list(args[1])))
            return original(*args, **kwargs)
        def read(*args, **kwargs):
            order.append(("verify", None))
            return []
        with mock.patch.object(runner, "submit_chunk", side_effect=submit), mock.patch.object(
                runner, "current_reservations", side_effect=read):
            run(client)
        # Evening 302 -> afternoon timeout -> morning success. The evening
        # retry times out; afternoon is attempted before evening is checked.
        self.assertEqual(order[4:8], [("submit", ["18:00", "22:00"]),
                                    ("submit", ["14:00", "18:00"]),
                                    ("verify", None),
                                    ("submit", ["18:00", "22:00"])])

    def test_adjacent_confirmed_timeouts_do_not_resubmit_merged_window(self):
        client = FakeClient(["msg:安全验证已超时(代码:302)"] * 2 + ["timeout"] * 2)
        chunks = [["12:00", "13:00"], ["13:00", "14:00"]]
        with mock.patch.object(runner, "fast_ordered_segments", return_value=chunks), mock.patch.object(
                runner, "current_reservations", side_effect=[[], [{"roomId": "11031", "seatNum": "144"}]]), mock.patch.object(
                runner, "chunk_landed", side_effect=lambda chunk, day, rows: bool(rows)):
            covered = runner.fast_race(client, {}, [{"plan": 1, "roomid": "11031", "seatid": ["144"],
                                                  "segments": chunks}], "12:00", "14:00", "2026-11-05",
                                       emit=lambda _: None)
        self.assertEqual(len(client.submits), 4)
        self.assertEqual(runner.uncovered_segments("12:00", "14:00", covered), [])

    def test_pod_http_logs_response_without_payload(self):
        client = pod.PodClient.__new__(pod.PodClient)
        client.session = mock.Mock()
        client.session.post.return_value.status_code = 200
        client.session.post.return_value.content = json.dumps({"success": False, "msg": "未开放"}).encode()
        with mock.patch.object(pod, "pod_log") as log:
            with self.assertRaises(RuntimeError):
                client.request("multiple/submit", {"password": "secret"}, post=True)
        fields = log.call_args.kwargs
        self.assertEqual(fields["message"], "未开放")
        self.assertEqual(fields["http_status"], 200)
        self.assertNotIn("secret", str(fields))

if __name__ == "__main__":
    unittest.main()
