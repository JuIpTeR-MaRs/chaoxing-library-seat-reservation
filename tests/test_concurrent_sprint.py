"""Offline checks for the concurrent first round (concurrentSprint opt-in)."""

import datetime as dt
import json
import threading
import unittest

import requests

import reserve_segments as runner


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.text = ""
        self.content = json.dumps(payload).encode("utf-8")

    def json(self):
        return self._payload


class ScriptedRequests:
    """GET endpoints like the serial fakes; POST outcomes keyed by seat and slot.

    Outcomes are keyed by ``(seatNum, startTime, endTime)`` so the same slot can
    answer differently on the primary and the backup seat.  A value may be a
    list to script successive attempts of one key; anything not scripted
    answers ``default``.  ``max_in_flight`` records how many POSTs overlapped,
    which proves the first round really fired concurrently.
    """

    def __init__(self, outcomes=None, records=None, default="ok"):
        self.outcomes = dict(outcomes or {})
        self.records = records
        self.default = default
        self.headers = {}
        self.lock = threading.Lock()
        self.posts = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.first_round = None

    def get(self, url, params=None, timeout=None):
        if "/front/apps/seat/select" in url:
            response = FakeResponse({})
            response.text = "fidEnc = 'fid-123'"
            return response
        if "/data/apps/seat/index" in url:
            return FakeResponse({"success": True,
                                 "data": {"curReserves": self.records or []}})
        raise AssertionError(url)

    def post(self, url, params=None, verify=None, timeout=None):
        key = (str(params["seatNum"]), str(params["startTime"]),
               str(params["endTime"]))
        with self.lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.posts.append({"key": key, "token": params.get("token"),
                               "timeout": timeout})
            round_barrier = self.first_round
            if round_barrier and len(self.posts) > round_barrier.parties:
                round_barrier = None
            scripted = self.outcomes.get(key, [self.default])
            if isinstance(scripted, list):
                outcome = scripted.pop(0) if len(scripted) > 1 else scripted[0]
            else:
                outcome = scripted
        try:
            if round_barrier:
                round_barrier.wait()
            if outcome == "timeout":
                raise requests.exceptions.Timeout("submit slow")
            if outcome == "malformed":
                raise ValueError("response is not json")
            if outcome == "ok":
                return FakeResponse({"success": True, "msg": "",
                                     "data": {"seatReserve": {"id": 1}}})
            return FakeResponse({"success": False, "msg": outcome})
        finally:
            with self.lock:
                self.in_flight -= 1


class ConcurrentClient:
    """Slot-scripted stand-in: POSTs run through the real concurrent path.

    ``get_submit`` exists for the serial fallback (degraded passes and the
    post-race retry), mirroring the serial test fake.
    """

    def __init__(self, outcomes=None, records=None, default="ok"):
        self.reserve_next_day = True
        self.enable_slider = True
        self.url = "https://office.chaoxing.com/front/third/apps/seat/code?id={}&seatNum={}"
        self.submit_url = "https://office.chaoxing.com/data/apps/seat/submit"
        self.last_submit_payload = {}
        self.requests = ScriptedRequests(outcomes, records, default)
        self.token_calls = 0
        self.captcha_calls = 0
        self.no_token = False
        self.submits = []  # serial get_submit trail (fallback/retry only)

    def _get_page_token(self, url, require_value=False):
        self.token_calls += 1
        if self.no_token:
            return "", ""
        return f"token{self.token_calls}", f"value{self.token_calls}"

    def resolve_captcha(self):
        self.captcha_calls += 1
        return "captcha-1"

    def get_submit(self, url, times, token, roomid, seatid, captcha, action,
                   value, timeout=None):
        self.submits.append({"times": list(times), "token": token,
                             "seat": seatid, "timeout": timeout})
        try:
            response = self.requests.post(
                url, params={"seatNum": seatid, "startTime": times[0],
                             "endTime": times[1]},
                verify=True, timeout=timeout)
        except requests.exceptions.Timeout:
            raise
        payload = json.loads(response.content.decode("utf-8"))
        self.last_submit_payload = payload
        return bool(payload.get("success"))


def plans():
    return [{"plan": 1, "roomid": "11031", "seatid": ["144"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]}]


def two_plans():
    return [
        {"plan": 1, "roomid": "11031", "seatid": ["144"],
         "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
        {"plan": 2, "roomid": "11031", "seatid": ["143"],
         "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
    ]


def run(client, plans_override=None, concurrent=True, first_round=None, **kwargs):
    target = plans_override or plans()
    if first_round is not None:
        client.requests.first_round = threading.Barrier(first_round, timeout=5)
    events = []
    covered = runner.fast_race(
        client, {"scheduleAt": "22:00"}, target,
        target[0]["segments"][0][0], target[0]["segments"][-1][1],
        "2026-11-05", emit=events.append,
        now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(21, 59, 50)),
        sleep_fn=lambda seconds: None, concurrent=concurrent, **kwargs)
    return covered, [json.loads(event) for event in events]


class ConcurrentFlagTests(unittest.TestCase):
    def test_only_exactly_true_opts_in(self):
        self.assertTrue(runner.concurrent_sprint({"concurrentSprint": True}))
        self.assertFalse(runner.concurrent_sprint({}))
        self.assertFalse(runner.concurrent_sprint({"concurrentSprint": "yes"}))
        self.assertFalse(runner.concurrent_sprint({"concurrentSprint": False}))


class ConcurrentRaceTests(unittest.TestCase):
    def test_prefetch_failure_keeps_concurrent_opening(self):
        client = ConcurrentClient()
        original = client._get_page_token

        def fail_once(url, require_value):
            client._get_page_token = original
            raise requests.exceptions.Timeout()

        client._get_page_token = fail_once
        covered, events = run(client, first_round=3)
        self.assertEqual(len(covered), 3)
        self.assertEqual(client.requests.max_in_flight, 3)
        self.assertTrue(any(e.get("progress") == "token_prefetch"
                            and not e["ready"] for e in events))

    def test_expired_shared_token_refreshes_every_rejected_slot(self):
        client = ConcurrentClient({
            ("144", start, end): ["页面停留过久(代码:302)", "ok"]
            for start, end in plans()[0]["segments"]})
        covered, events = run(client)
        self.assertEqual(len(covered), 3)
        self.assertEqual([r["token"] for r in client.submits],
                         ["token2", "token3", "token4"])
        self.assertEqual(sum(e.get("progress") == "retry_rejected"
                             for e in events), 3)

    def test_three_chunks_fire_together_on_one_token(self):
        client = ConcurrentClient()
        covered, events = run(client, first_round=3)
        self.assertEqual(client.token_calls, 1)   # one shared token, no per-chunk fetch
        self.assertEqual(client.captcha_calls, 1)
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        self.assertEqual(client.requests.max_in_flight, 3)
        self.assertCountEqual(
            [post["key"] for post in client.requests.posts],
            [("144", start, end) for start, end in plans()[0]["segments"]],
        )
        self.assertEqual({post["token"] for post in client.requests.posts}, {"token1"})
        self.assertTrue(any(e.get("progress") == "token_prefetch"
                            and e["ready"] for e in events))
        firing = [e for e in events if e.get("progress") == "concurrent_firing"]
        self.assertEqual(len(firing), 1)
        self.assertEqual(firing[0]["chunks"], 3)
        self.assertFalse(any(e.get("verify") == "concurrent_degraded" for e in events))

    def test_a_timed_out_chunk_only_defers_itself(self):
        records = [{"id": 7, "roomId": "11031", "seatNum": "144",
                    "startTime": runner.chunk_bounds(["14:00", "18:00"], "2026-11-05")[0],
                    "endTime": runner.chunk_bounds(["14:00", "18:00"], "2026-11-05")[1]}]
        client = ConcurrentClient(
            {("144", "14:00", "18:00"): "timeout"}, records=records)
        covered, events = run(client, first_round=3)
        self.assertEqual(client.requests.max_in_flight, 3)
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        confirmed = [e for e in events if e.get("message") == "提交超时，核对后确认已生效"]
        self.assertEqual(len(confirmed), 1)
        self.assertTrue(confirmed[0]["success"])
        self.assertTrue(any(e.get("verify") == "checked" and e["deferred"] == 1
                            for e in events))

    def test_a_missing_timed_out_chunk_is_retried_serially(self):
        client = ConcurrentClient(
            {("144", "18:00", "22:00"): ["timeout", "ok"]}, records=[])
        covered, events = run(client, first_round=3)
        self.assertEqual(client.requests.max_in_flight, 3)  # only round one is concurrent
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        self.assertEqual(client.token_calls, 2)  # 1 shared + 1 for the serial retry
        self.assertTrue(any(e.get("progress") == "retry_missing" for e in events))
        retried = [e for e in events
                   if e.get("time") == ["18:00", "22:00"] and e.get("success")]
        self.assertEqual(len(retried), 1)

    def test_backup_seats_stay_serial_after_the_burst(self):
        outcomes = {
            ("144", "14:00", "18:00"): "该时间段已被占用！",
            ("143", "14:00", "18:00"): "ok",
        }
        client = ConcurrentClient(outcomes)
        covered, events = run(client, plans_override=two_plans(), first_round=3)
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        seats = sorted(post["key"][0] for post in client.requests.posts)
        self.assertEqual(seats, ["143", "144", "144", "144"])
        self.assertEqual(client.requests.max_in_flight, 3)

    def test_a_single_chunk_falls_back_to_the_serial_pass(self):
        single = [{"plan": 1, "roomid": "11031", "seatid": ["144"],
                   "segments": [["10:00", "14:00"]]}]
        client = ConcurrentClient()
        covered, events = run(client, plans_override=single)
        self.assertEqual(sorted(covered), [(600, 840)])
        self.assertEqual(client.requests.max_in_flight, 1)
        self.assertFalse(any(e.get("progress") == "concurrent_firing" for e in events))

    def test_missing_shared_token_degrades_to_serial(self):
        client = ConcurrentClient()
        client.no_token = True
        events = []
        covered, deferred, confirmed, held, rejected = runner._concurrent_race_pass(
            client, plans(), "10:00", "22:00", [], "captcha-1", "2026-11-05",
            emit=events.append, tried=set(), deferred=[],
            attempts={}, timed_out=set(), taken={})
        logged = [json.loads(event) for event in events]
        self.assertTrue(any(e.get("verify") == "concurrent_degraded"
                            and e["reason"] == "no_shared_token" for e in logged))
        # 1 shared fetch (two page attempts) + 3 serial chunks (two page attempts each)
        self.assertEqual(client.token_calls, 8)
        self.assertEqual(covered, [])
        self.assertEqual(deferred, [])
        self.assertEqual(confirmed, [])
        self.assertEqual(held, [])
        self.assertEqual(rejected, [])
        self.assertEqual([e.get("error") for e in logged if e.get("error")],
                         ["NoToken"] * 3)

    def test_concurrent_false_keeps_the_serial_pass(self):
        client = ConcurrentClient()
        covered, events = run(client, concurrent=False)
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        self.assertEqual(client.token_calls, 3)   # one fetch per chunk, serial
        self.assertEqual(client.requests.max_in_flight, 1)
        self.assertFalse(any(e.get("progress") == "concurrent_firing" for e in events))
        sprint = [e for e in events if e.get("progress") == "fast_sprint"][0]
        self.assertFalse(sprint["concurrent"])


if __name__ == "__main__":
    unittest.main()
