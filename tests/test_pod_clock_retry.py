import datetime as dt
import json
import unittest
from unittest import mock

import pod_reservation as pod


class PodRetryTests(unittest.TestCase):
    def test_runner_waits_until_corrected_opening(self):
        settings = dict(enabled=True, itemId="38541", start="16:00", remark="学习")
        config = {"reserve": [dict(username="u", password="p", pod=settings)]}
        before = dt.datetime(2026, 11, 22, 22, tzinfo=pod.TZ)
        after = before + dt.timedelta(seconds=5)
        with mock.patch("sys.argv", ["pod_reservation.py"]), \
                mock.patch.object(pod.Path, "read_text", return_value=json.dumps(config)), \
                mock.patch.object(pod, "clock_offset", return_value=5), \
                mock.patch.object(pod, "PodClient") as client, \
                mock.patch.object(pod.dt, "datetime", wraps=dt.datetime) as clock, \
                mock.patch.object(pod.time, "sleep") as sleep, \
                mock.patch("pod_team.book_with_accounts", return_value="ok"):
            clock.now.side_effect = lambda *args: after if sleep.called else before
            self.assertEqual(pod.main(), 0)
            self.assertEqual(client.return_value.clock_offset, 5)
            sleep.assert_called_once_with(.2)

    def test_unopened_is_bounded(self):
        client = pod.PodClient.__new__(pod.PodClient)
        client.request = mock.Mock(side_effect=pod.PodRejected("当前预约时间段未开放，请重新选择"))
        client.matching = mock.Mock(return_value=[])
        with mock.patch.object(pod.time, "sleep"), self.assertRaises(RuntimeError):
            client.submit_verified({}, "38541", "2026-11-15", "16:00", "17:00")
        self.assertEqual(client.request.call_count, 11)
        self.assertEqual(client.matching.call_count, 21)

    def test_record_or_unknown_outcome_stops_retry(self):
        for case in ("record", "read_failure", "timeout", "other"):
            with self.subTest(case=case):
                client = pod.PodClient.__new__(pod.PodClient)
                rejected = pod.PodRejected("当前预约时间段未开放，请重新选择")
                client.request = mock.Mock(side_effect=[rejected, TimeoutError("timeout")])
                client.matching = mock.Mock(return_value=[])
                if case == "record":
                    client.matching.side_effect = [[], [{"id": 1}]]
                elif case == "read_failure":
                    client.matching.side_effect = TimeoutError("read")
                elif case == "other":
                    client.request.side_effect = pod.PodRejected("已满")
                with mock.patch.object(pod.time, "sleep"):
                    if case == "record":
                        client.submit_verified({}, "38541", "2026-11-15", "16:00", "17:00")
                    else:
                        with self.assertRaises(RuntimeError):
                            client.submit_verified({}, "38541", "2026-11-15", "16:00", "17:00")
                self.assertEqual(client.request.call_count, 2 if case == "timeout" else 1)

    def test_release_check_uses_offset(self):
        client = pod.PodClient.__new__(pod.PodClient)
        client.clock_offset = 5
        with mock.patch.object(pod.dt, "datetime", wraps=dt.datetime) as clock:
            clock.now.return_value = dt.datetime(2026, 11, 14, 22, 0, 2, tzinfo=pod.TZ)
            with self.assertRaisesRegex(ValueError, "尚未开放"):
                client.book(dict(itemId="38541", start="16:00", remark="学习"), "2026-11-15")
