"""Offline checks for the account-1 fast sprint (token -> submit, verify, retry)."""

import argparse
import contextlib
import datetime as dt
import io
import json
import unittest
from unittest import mock

import requests

import reserve_segments as runner
import scheduled_provenance


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.text = ""
        self.content = json.dumps(payload).encode("utf-8")

    def json(self):
        return self._payload


class FakeRequests:
    def __init__(self, records=None, verify_fails=False):
        self.records = records
        self.verify_fails = verify_fails
        self.calls = []
        self.headers = {}
        self.post = None

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        if "/front/apps/seat/select" in url:
            response = FakeResponse({})
            response.text = "fidEnc = 'fid-123'"
            return response
        if "/data/apps/seat/index" in url:
            if self.verify_fails:
                raise requests.exceptions.Timeout("verify slow")
            return FakeResponse({"success": True, "data": {"curReserves": self.records or []}})
        raise AssertionError(url)


class FakeClient:
    """Scripted stand-in for utils.reserve: each submit pops one outcome."""

    def __init__(self, outcomes, records=None, verify_fails=False):
        self.reserve_next_day = True
        self.enable_slider = True
        self.url = "https://office.chaoxing.com/front/third/apps/seat/code?id={}&seatNum={}"
        self.submit_url = "https://office.chaoxing.com/data/apps/seat/submit"
        self.last_submit_payload = {}
        self.submit_attempts = []
        self.outcomes = list(outcomes)
        self.requests = FakeRequests(records, verify_fails)
        self.token_calls = 0
        self.captcha_calls = 0
        self.no_token = False
        self.submits = []
        self.timeouts = []
        self.retry = []

    def _get_page_token(self, url, require_value=False):
        self.token_calls += 1
        if self.no_token:
            return "", ""
        return f"token{self.token_calls}", f"value{self.token_calls}"

    def resolve_captcha(self):
        self.captcha_calls += 1
        return "captcha-1"

    def get_submit(self, url, times, token, roomid, seatid, captcha, action, value, timeout=None):
        self.submits.append({"times": list(times), "token": token, "captcha": captcha,
                             "seat": seatid, "timeout": timeout})
        outcome = self.outcomes.pop(0)
        if outcome == "timeout":
            raise requests.exceptions.Timeout("submit slow")
        if outcome == "malformed":
            raise ValueError("response is not json")
        if outcome.startswith("msg:"):
            payload = {"success": False, "msg": outcome[4:]}
            self.last_submit_payload = payload
            return False
        payload = {"success": outcome == "ok", "msg": "" if outcome == "ok" else outcome}
        if outcome == "ok":
            payload["data"] = {"seatReserve": {"id": len(self.submits)}}
        self.last_submit_payload = payload
        return outcome == "ok"


def plans():
    return [{"plan": 1, "roomid": "11031", "seatid": ["144"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]}]


def run(client, config=None, now=None, sleep=None, **kwargs):
    events = []
    covered = runner.fast_race(
        client, config or {"scheduleAt": "22:00"}, plans(), "10:00", "22:00",
        "2026-11-05", emit=events.append,
        now_fn=now or (lambda: dt.datetime.combine(dt.date.today(), dt.time(21, 59, 58))),
        sleep_fn=sleep or (lambda seconds: None), **kwargs)
    return covered, [json.loads(e) for e in events]


class PatientSubmitTests(unittest.TestCase):
    """Per-account A/B: only the submit wait changes; the final check does not."""

    def test_only_opted_in_account_changes_the_submit_timeout(self):
        self.assertEqual(runner.submit_timeouts({}),
                         (runner.FAST_SUBMIT_TIMEOUT, runner.VERIFY_TIMEOUT))
        self.assertEqual(runner.submit_timeouts({"patientSubmit": True}),
                         (runner.PATIENT_SUBMIT_TIMEOUT, runner.VERIFY_TIMEOUT))
        # Anything that is not exactly True keeps the sprint parameters.
        self.assertEqual(runner.submit_timeouts({"patientSubmit": "yes"}),
                         (runner.FAST_SUBMIT_TIMEOUT, runner.VERIFY_TIMEOUT))

    def test_the_post_race_check_is_never_cut_short(self):
        """A 2s check budget lost a 2.007s answer and reported a booked run as failed."""
        for user in ({}, {"patientSubmit": True}, {"patientSubmit": "yes"}):
            self.assertEqual(runner.submit_timeouts(user)[1], runner.VERIFY_TIMEOUT)
        self.assertGreaterEqual(runner.VERIFY_TIMEOUT, 10.0)

    def test_patient_race_waits_longer_for_submit_and_verify(self):
        client = FakeClient(["ok", "timeout", "ok", "ok"], records=[])
        covered, events = run(client, submit_timeout=runner.PATIENT_SUBMIT_TIMEOUT,
                              verify_timeout=runner.VERIFY_TIMEOUT)
        self.assertEqual([submit["timeout"] for submit in client.submits],
                         [runner.PATIENT_SUBMIT_TIMEOUT] * 3
                         + [runner.RETRY_SUBMIT_TIMEOUT_PATIENT])
        index_calls = [call for call in client.requests.calls
                       if "/data/apps/seat/index" in call["url"]]
        self.assertEqual(index_calls[0]["timeout"], runner.VERIFY_TIMEOUT)
        sprint = [e for e in events if e.get("progress") == "fast_sprint"][0]
        self.assertEqual(sprint["submit_timeout"], runner.PATIENT_SUBMIT_TIMEOUT)
        self.assertEqual(sprint["verify_timeout"], runner.VERIFY_TIMEOUT)

    def test_default_race_keeps_sprint_timeouts(self):
        client = FakeClient(["ok", "ok", "ok"])
        events = run(client)[1]
        self.assertEqual({submit["timeout"] for submit in client.submits},
                         {runner.FAST_SUBMIT_TIMEOUT})
        sprint = [e for e in events if e.get("progress") == "fast_sprint"][0]
        self.assertEqual(sprint["submit_timeout"], runner.FAST_SUBMIT_TIMEOUT)
        self.assertEqual(sprint["verify_timeout"], runner.VERIFY_TIMEOUT)


class FastModeTests(unittest.TestCase):
    def test_only_opted_in_account_uses_fast_path(self):
        self.assertTrue(runner.fast_mode({"fastSprint": True}))
        self.assertFalse(runner.fast_mode({}))
        self.assertFalse(runner.fast_mode({"fastSprint": "yes"}))


class FastRaceTests(unittest.TestCase):
    def test_other_seat_coverage_does_not_confirm_attempted_seat(self):
        begin, end = runner.chunk_bounds(["18:00", "22:00"], "2026-11-05")
        client = FakeClient(["timeout", "ok", "ok"], records=[{
            "id": 42, "roomId": "11031", "seatNum": "142",
            "startTime": begin, "endTime": end}])
        covered, events = run(client)
        attempts = [e for e in events if e.get("time") == ["18:00", "22:00"]
                    and "success" in e]
        self.assertEqual(len(attempts), 1)
        self.assertFalse(attempts[0]["success"])
        self.assertEqual(attempts[0]["seatid"], ["144"])
        self.assertIn((1080, 1320), covered)
        self.assertEqual(len(client.submits), 3)

    def test_submit_budgets_allow_observed_slow_responses(self):
        # 2026-12-02: answers landed at 13-18.7s, so a 12s cut-off only made
        # "unknown" outcomes; both budgets must stay above the observed tail.
        self.assertEqual(runner.submit_timeouts({})[0], 18)
        self.assertGreater(runner.submit_timeouts({"patientSubmit": True})[0],
                           runner.submit_timeouts({})[0])
        self.assertGreaterEqual(runner.FAST_SUBMIT_TIMEOUT, 18.0)
        self.assertGreaterEqual(runner.RETRY_SUBMIT_TIMEOUT_PATIENT, 20.0)

    def test_congestion_retry_waits_longer_after_all_initial_slots(self):
        client = FakeClient(["timeout", "ok", "ok", "ok"], records=[])
        _, events = run(client)
        self.assertEqual([s["timeout"] for s in client.submits],
                         [runner.FAST_SUBMIT_TIMEOUT] * 3
                         + [runner.RETRY_SUBMIT_TIMEOUT])
        self.assertEqual([s["times"] for s in client.submits], [
            ["18:00", "22:00"], ["14:00", "18:00"],
            ["10:00", "14:00"], ["18:00", "22:00"]])
        self.assertTrue(any(e.get("progress") == "retry_missing" for e in events))

    def test_fires_evening_chunks_before_morning_ones(self):
        client = FakeClient(["ok", "ok", "ok"])
        covered, events = run(client)
        self.assertEqual(client.token_calls, 3)
        self.assertEqual(client.captcha_calls, 1)      # one captcha result reused
        self.assertEqual([s["times"] for s in client.submits],
                         [["18:00", "22:00"], ["14:00", "18:00"], ["10:00", "14:00"]])
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        submitting = [e for e in events if e.get("progress") == "submitting"]
        self.assertEqual([e["time"] for e in submitting],
                         [["18:00", "22:00"], ["14:00", "18:00"], ["10:00", "14:00"]])

    def test_timeout_is_verified_and_confirmed_without_retry(self):
        records = [{"id": 7, "roomId": "11031", "seatNum": "144", "startTime": runner.chunk_bounds(["14:00", "18:00"], "2026-11-05")[0],
                    "endTime": runner.chunk_bounds(["14:00", "18:00"], "2026-11-05")[1]}]
        client = FakeClient(["ok", "timeout", "ok"], records=records)
        covered, events = run(client)
        self.assertEqual(client.token_calls, 3)        # no extra token for a retry
        self.assertEqual(client.submits[1]["timeout"], runner.FAST_SUBMIT_TIMEOUT)
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        confirmed = [e for e in events if e.get("message") == "提交超时，核对后确认已生效"]
        self.assertEqual(len(confirmed), 1)
        self.assertTrue(confirmed[0]["success"])
        self.assertEqual(confirmed[0]["elapsed_ms"] >= 0, True)
        self.assertEqual([e for e in events if e.get("verify")], [{"verify": "checked", "deferred": 1}])

    def test_unverified_timeout_blocks_retry(self):
        client = FakeClient(["timeout", "ok", "ok", "ok"], verify_fails=True)
        covered, events = run(client)
        self.assertEqual(client.token_calls, 3)        # verification failed: no retry
        self.assertFalse(any(e.get("progress") == "retry_unverified" for e in events))
        self.assertEqual(len(covered), 2)
        self.assertTrue(any(e.get("verify") == "unavailable" for e in events))

    def test_timeout_missing_from_records_is_retried_once(self):
        """A slot the check proved empty gets one more chance after the burst."""
        client = FakeClient(["timeout", "ok", "ok", "ok"], records=[])
        covered, events = run(client)
        self.assertEqual(client.token_calls, 4)
        self.assertEqual(len(covered), 3)
        self.assertTrue(any(e.get("progress") == "retry_missing" for e in events))
        retried = [e for e in events if e.get("time") == ["18:00", "22:00"] and e.get("success")]
        self.assertEqual(len(retried), 1)

    def test_missing_slot_that_is_taken_again_stays_failed(self):
        client = FakeClient(["timeout", "ok", "ok", "msg:该时间段已被占用！"], records=[])
        covered, events = run(client)
        self.assertEqual(client.token_calls, 4)
        self.assertEqual(len(covered), 2)
        self.assertEqual(len([e for e in events
                              if e.get("message") == "提交超时且核对未查到预约"]), 1)
        final = [e for e in events
                 if e.get("time") == ["18:00", "22:00"] and "success" in e][-1]
        self.assertFalse(final["success"])
        self.assertEqual(final.get("reason"), "seat_taken")

    def test_missing_slot_falls_back_to_backup_seat_on_retry(self):
        """The primary retry timing out again hands the slot to the backup seat."""
        two_plans = [
            {"plan": 1, "roomid": "11031", "seatid": ["144"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
            {"plan": 2, "roomid": "11031", "seatid": ["143"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
        ]
        client = FakeClient(["timeout", "ok", "ok", "timeout", "ok"], records=[])
        events = []
        covered = runner.fast_race(
            client, {"scheduleAt": "22:00"}, two_plans, "10:00", "22:00", "2026-11-05",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(21, 59, 58)),
            sleep_fn=lambda _seconds: None)
        logged = [json.loads(event) for event in events]
        self.assertEqual([s["seat"] for s in client.submits],
                         ["144", "144", "144", "144", "143"])
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        retried = [e for e in logged if e.get("progress") == "retry_missing"]
        self.assertEqual([e["plan_number"] for e in retried], [1, 2])

    def test_backup_seat_taken_keeps_slot_missing(self):
        """A missing slot stays failed when every plan rejects it."""
        two_plans = [
            {"plan": 1, "roomid": "11031", "seatid": ["144"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
            {"plan": 2, "roomid": "11031", "seatid": ["143"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
        ]
        client = FakeClient(["timeout", "ok", "ok",
                             "msg:该时间段已被占用！", "msg:该时间段已被占用！"], records=[])
        events = []
        covered = runner.fast_race(
            client, {"scheduleAt": "22:00"}, two_plans, "10:00", "22:00", "2026-11-05",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(21, 59, 58)),
            sleep_fn=lambda _seconds: None)
        logged = [json.loads(event) for event in events]
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080)])
        final = [e for e in logged
                 if e.get("time") == ["18:00", "22:00"] and "success" in e][-1]
        self.assertFalse(final["success"])
        self.assertEqual(final.get("reason"), "seat_taken")

    def test_unconfirmed_timeout_is_reported_as_unknown(self):
        client = FakeClient(["timeout", "ok", "ok", "ok"], verify_fails=True)
        _, events = run(client)
        self.assertTrue(any(e.get("outcome") == "unknown" for e in events))

    def test_too_early_for_sprint_falls_back(self):
        clock = dt.datetime.combine(dt.date.today(), dt.time(21, 50))
        client = FakeClient([])
        covered = runner.fast_race(client, {"scheduleAt": "22:00"}, plans(), "10:00", "22:00",
                                  "2026-11-05", emit=lambda _: None, now_fn=lambda: clock,
                                  sleep_fn=lambda _: None)
        self.assertIsNone(covered)
        self.assertEqual(client.submits, [])

    def test_waits_until_opening_before_submitting(self):
        opening = dt.datetime.combine(dt.date.today(), dt.time(22, 0))
        clock = {"now": opening - dt.timedelta(seconds=10)}
        sleeps = []

        def sleep(seconds):
            if not sleeps:
                self.assertEqual(client.token_calls, 1)
            self.assertFalse(client.submits)
            sleeps.append(round(seconds, 2))
            clock["now"] += dt.timedelta(seconds=seconds)

        client = FakeClient(["ok", "ok", "ok"])
        runner.fast_race(client, {"scheduleAt": "22:00"}, plans(), "10:00", "22:00",
                         "2026-11-05", emit=lambda _: None, now_fn=lambda: clock["now"],
                         sleep_fn=sleep)
        self.assertEqual(sleeps, [7.5, 2.8])
        self.assertEqual([s["token"] for s in client.submits], ["token1", "token2", "token3"])
        self.assertGreaterEqual(clock["now"], opening + dt.timedelta(seconds=0.3))

    def test_partial_held_does_not_hide_the_morning_gap_and_302_is_retried(self):
        """A timed-out submit can explain "already held"; the rest is still free."""
        client = FakeClient(
            ["ok", "timeout",
             "msg:您在页面停留过久，本次操作安全验证已超时。请刷新后再提交预约(代码:302)",
             "timeout", "msg:当前时间段您已有预约，请选择其他时间段",
             "timeout", "timeout", "ok"],
            verify_fails=True)
        two_plans = [
            {"plan": 1, "roomid": "11031", "seatid": ["144"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
            {"plan": 2, "roomid": "11031", "seatid": ["143"],
             "segments": [["11:00", "15:00"], ["15:00", "19:00"], ["19:00", "22:00"]]},
        ]
        events = []
        covered = runner.fast_race(
            client, {"scheduleAt": "22:00"}, two_plans, "10:00", "22:00", "2026-11-05",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(21, 59, 58)),
            sleep_fn=lambda _seconds: None)
        logged = [json.loads(event) for event in events]
        self.assertEqual([submit["times"] for submit in client.submits],
                         [["18:00", "22:00"], ["14:00", "18:00"], ["10:00", "14:00"],
                          ["15:00", "18:00"], ["11:00", "15:00"],
                          ["10:00", "14:00"]])
        self.assertTrue(any(event.get("progress") == "retry_rejected" for event in logged))
        self.assertTrue(any(event.get("outcome") == "unknown" and
                            event.get("time") == ["10:00", "14:00"] for event in logged))
        self.assertEqual(sorted(covered), [(1080, 1320)])
        self.assertNotIn((660, 900), covered)     # 11:00-15:00 is not fully held
        self.assertEqual(runner.uncovered_segments("10:00", "22:00", covered),
                         [["10:00", "14:00"], ["14:00", "18:00"]])
        self.assertEqual(client.captcha_calls, 2)  # sprint + post-pass refresh


class VerifyRetryTests(unittest.TestCase):
    """The check can prove a timed-out submit landed; already-held must count."""

    def test_failed_verification_does_not_assume_already_held(self):
        client = FakeClient(["timeout", "ok", "ok",
                             "msg:当前时间段您已有预约，请选择其他时间段"],
                            verify_fails=True)
        covered, events = run(client)
        self.assertEqual(client.token_calls, 3)
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080)])
        held = [e for e in events if e.get("reason") == "already_held"]
        self.assertEqual(len(held), 0)

    def test_one_retry_per_timeslot_across_backup_plans(self):
        two_plans = [
            {"plan": 1, "roomid": "11031", "seatid": ["144"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
            {"plan": 2, "roomid": "11031", "seatid": ["143"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
        ]
        client = FakeClient(["timeout"] * 3 +
                            ["msg:当前时间段您已有预约，请选择其他时间段"] * 3,
                            verify_fails=True)
        events = []
        covered = runner.fast_race(
            client, {"scheduleAt": "22:00"}, two_plans, "10:00", "22:00", "2026-11-05",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(21, 59, 58)),
            sleep_fn=lambda _seconds: None)
        logged = [json.loads(event) for event in events]
        self.assertEqual(len(client.submits), 3)       # no retry without verification
        self.assertEqual(len([e for e in logged
                              if e.get("progress") == "retry_unverified"]), 0)
        self.assertEqual(covered, [])


class ResilienceTests(unittest.TestCase):
    def test_missing_token_does_not_abort_the_sprint(self):
        client = FakeClient(["ok", "ok", "ok"])
        client.no_token = True
        covered, events = run(client)
        self.assertEqual(covered, [])
        messages = [e.get("message", "") for e in events if "success" in e]
        # Three sprint attempts plus one bounded retry per slot after the check.
        self.assertEqual(len(messages), 6)
        self.assertTrue(all("未提供提交令牌" in message for message in messages))
        self.assertEqual(len([e for e in events
                              if e.get("progress") == "retry_missing"]), 3)

    def test_malformed_submit_response_does_not_abort_the_sprint(self):
        client = FakeClient(["malformed", "ok", "ok", "msg:该时间段已被占用！"], records=[])
        covered, events = run(client)
        self.assertEqual(len(covered), 2)
        self.assertTrue(any("无法解析" in (e.get("message") or "") for e in events))


class RetryPolicyTests(unittest.TestCase):
    """2026-12-02: 64 of 110 submits timed out; retries hammered one slot."""

    def _plans(self, seats):
        return [{"plan": index + 1, "roomid": "11031", "seatid": [seat],
                 "segments": [["10:00", "14:00"], ["14:00", "18:00"],
                              ["18:00", "22:00"]]}
                for index, seat in enumerate(seats)]

    def _race(self, client, plans, sleeps=None):
        events = []
        covered = runner.fast_race(
            client, {"scheduleAt": "22:00"}, plans, "10:00", "22:00", "2026-11-05",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(21, 59, 58)),
            sleep_fn=(sleeps.append if sleeps is not None else (lambda _s: None)))
        return covered, [json.loads(event) for event in events]

    def test_backoff_runs_before_resubmitting_a_timed_out_slot(self):
        sleeps = []
        client = FakeClient(["timeout", "ok", "ok", "ok"], records=[])
        _, events = self._race(client, plans(), sleeps)
        self.assertIn(runner.SUBMIT_RETRY_BACKOFF, sleeps)
        self.assertEqual([e["seconds"] for e in events
                          if e.get("progress") == "retry_backoff"],
                         [runner.SUBMIT_RETRY_BACKOFF])

    def test_a_slot_stops_after_three_submits(self):
        client = FakeClient(["timeout"] * 9, records=[])
        _, events = self._race(client, self._plans(["144", "143", "155"]))
        per_slot = {}
        for submit in client.submits:
            per_slot[tuple(submit["times"])] = per_slot.get(tuple(submit["times"]), 0) + 1
        self.assertTrue(all(count <= runner.MAX_CHUNK_SUBMIT_ATTEMPTS
                            for count in per_slot.values()), per_slot)
        self.assertTrue(any(e.get("verify") == "attempt_cap" for e in events))

    def test_two_seat_taken_replies_end_the_slot(self):
        client = FakeClient(["timeout", "ok", "ok",
                             "msg:该时间段已被占用！", "msg:该时间段已被占用！",
                             "msg:该时间段已被占用！"],
                            records=[])
        _, events = self._race(client, self._plans(["144", "143", "155"]))
        evening = [submit["seat"] for submit in client.submits
                   if submit["times"] == ["18:00", "22:00"]]
        self.assertEqual(evening, ["144", "144", "143"])
        self.assertTrue(any(e.get("verify") == "seat_taken_stop" for e in events))

    def test_the_retry_phase_uses_the_longer_budget(self):
        client = FakeClient(["timeout", "ok", "ok", "ok"], records=[])
        self._race(client, plans())
        self.assertEqual(client.submits[-1]["timeout"], runner.RETRY_SUBMIT_TIMEOUT)
        self.assertGreaterEqual(runner.RETRY_SUBMIT_TIMEOUT,
                                runner.FAST_SUBMIT_TIMEOUT)


class PreparedTokenTests(unittest.TestCase):
    def test_a_prepared_token_skips_the_page_fetch(self):
        client = FakeClient(["ok"])
        result = runner.submit_chunk(client, ["10:00", "14:00"], "11031", "145",
                                     "", prepared_token=("prepared", "value"))
        self.assertTrue(result["success"])
        self.assertEqual(client.token_calls, 0)
        self.assertEqual(result.get("token_source"), "prepared")

    def test_without_a_prepared_token_the_page_is_fetched(self):
        client = FakeClient(["ok"])
        result = runner.submit_chunk(client, ["10:00", "14:00"], "11031", "145", "")
        self.assertEqual(client.token_calls, 1)
        self.assertEqual(result.get("token_source"), "fetched")


class LogStampTests(unittest.TestCase):
    """Every log line needs wall-clock time: 2026-12-02 had none at all."""

    def test_json_lines_get_ts_run_id_and_phase(self):
        output = io.StringIO()
        runner.set_log_phase("race")
        stream = runner.install_log_stamps(output)
        stream.write(json.dumps({"progress": "submitting"}) + "\n")

        line = json.loads(output.getvalue())
        self.assertIn("ts", line)
        self.assertIn("T", line["ts"])              # ISO-8601, not HH:MM:SS
        self.assertEqual(line["run_id"], runner.log_run_id())
        self.assertEqual(line["phase"], "race")

    def test_a_phase_change_is_visible(self):
        output = io.StringIO()
        runner.set_log_phase("retry")
        stream = runner.install_log_stamps(output)
        stream.write(json.dumps({"progress": "retry_missing"}) + "\n")
        stream.flush()
        self.assertEqual(json.loads(output.getvalue())["phase"], "retry")
        runner.set_log_phase("run")

    def test_plain_text_lines_pass_through(self):
        output = io.StringIO()
        stream = runner.install_log_stamps(output)
        stream.write("Traceback (most recent call last):\n")
        self.assertEqual(output.getvalue(), "Traceback (most recent call last):\n")

    def test_the_stream_is_wrapped_only_once(self):
        output = io.StringIO()
        first = runner.install_log_stamps(output)
        second = runner.install_log_stamps(first)
        self.assertIs(first, second)


class ChunkMatchTests(unittest.TestCase):
    def test_chunk_bounds_use_shanghai_time(self):
        start, end = runner.chunk_bounds(["10:00", "14:00"], "2026-11-05")
        self.assertEqual(end - start, 4 * 3600 * 1000)

    def test_partial_overlap_is_not_coverage(self):
        """A neighbouring 13:00-15:00 booking must not count as 14:00-18:00."""
        record = {"startTime": runner.chunk_bounds(["13:00", "15:00"], "2026-11-05")[0],
                  "endTime": runner.chunk_bounds(["13:00", "15:00"], "2026-11-05")[1]}
        self.assertFalse(runner.chunk_landed(["14:00", "18:00"], "2026-11-05", [record]))
        self.assertFalse(runner.chunk_landed(["15:00", "19:00"], "2026-11-05", [record]))

    def test_full_coverage_is_required(self):
        exact = {"startTime": runner.chunk_bounds(["14:00", "18:00"], "2026-11-05")[0],
                 "endTime": runner.chunk_bounds(["14:00", "18:00"], "2026-11-05")[1]}
        self.assertTrue(runner.chunk_landed(["14:00", "18:00"], "2026-11-05", [exact]))
        shorter = {"startTime": runner.chunk_bounds(["14:00", "17:00"], "2026-11-05")[0],
                   "endTime": runner.chunk_bounds(["14:00", "17:00"], "2026-11-05")[1]}
        self.assertFalse(runner.chunk_landed(["14:00", "18:00"], "2026-11-05", [shorter]))

    def test_contiguous_records_cover_a_chunk(self):
        first = {"startTime": runner.chunk_bounds(["14:00", "16:00"], "2026-11-05")[0],
                 "endTime": runner.chunk_bounds(["14:00", "16:00"], "2026-11-05")[1]}
        second = {"startTime": runner.chunk_bounds(["16:00", "18:00"], "2026-11-05")[0],
                  "endTime": runner.chunk_bounds(["16:00", "18:00"], "2026-11-05")[1]}
        self.assertTrue(runner.chunk_landed(["14:00", "18:00"], "2026-11-05", [second, first]))

    def test_unreadable_records_are_ignored(self):
        self.assertFalse(runner.chunk_landed(["14:00", "18:00"], "2026-11-05", None))
        self.assertFalse(runner.chunk_landed(["14:00", "18:00"], "2026-11-05", [{"bad": 1}]))


class ReconcileTests(unittest.TestCase):
    @staticmethod
    def _record(start, end):
        return {"id": 1, "roomId": "11031", "seatNum": "144",
                "startTime": runner.chunk_bounds([start, end], "2026-11-05")[0],
                "endTime": runner.chunk_bounds([start, end], "2026-11-05")[1]}

    def test_slot_reported_as_failed_is_credited_when_records_show_it(self):
        """The 302 above was our own landed submit; the records prove it."""
        records = [self._record("18:00", "22:00"), self._record("14:00", "18:00")]
        client = FakeClient(
            ["msg:您在页面停留过久，本次操作安全验证已超时。请刷新后再提交预约(代码:302)",
             "timeout", "ok"], records=records)
        covered, events = run(client)
        self.assertEqual(len(covered), 3)
        self.assertTrue(any(event.get("verify") == "reconciled" for event in events))
        self.assertEqual(len([event for event in events if event.get("verify") == "reconciled"][0]["added"]), 1)

    def test_held_slot_counts_as_covered_without_retry(self):
        """A genuine already-held reply is confirmed by the record and not retried."""
        record = {"id": 9, "roomId": "11031", "seatNum": "144",
                  "startTime": runner.chunk_bounds(["18:00", "22:00"], "2026-11-05")[0],
                  "endTime": runner.chunk_bounds(["18:00", "22:00"], "2026-11-05")[1]}
        client = FakeClient(["msg:当前时间段您已有预约，请选择其他时间段", "ok", "ok"],
                            records=[record])
        covered, events = run(client)
        self.assertEqual(len(covered), 3)
        self.assertEqual(client.token_calls, 3)
        held = [event for event in events if event.get("reason") == "already_held"]
        self.assertEqual(len(held), 1)


class HeldConfirmationTests(unittest.TestCase):
    """2026-12-01: two accounts were told "already held" yet held nothing.

    The school's record list is the only proof of a booking, so a held reply has
    to be checked before it can stand in for coverage.
    """

    def test_false_held_does_not_trigger_success_callback(self):
        client = FakeClient(["msg:该时间段您已有预约！"] * 3 + ["taken"] * 3)
        callback = mock.Mock()
        covered, events = run(client, on_success=callback)
        self.assertEqual(covered, [])
        callback.assert_not_called()
        self.assertEqual(len(client.submits), 6)

    def test_held_unavailable_is_not_success_and_does_not_resubmit(self):
        client = FakeClient(["msg:该时间段您已有预约！"] * 3, verify_fails=True)
        callback = mock.Mock()
        covered, events = run(client, on_success=callback)
        self.assertEqual(covered, [])
        callback.assert_not_called()
        self.assertEqual(len(client.submits), 3)
        self.assertEqual(len([e for e in events if e.get("verify") == "held_unavailable"]), 3)

    def test_retry_held_unavailable_stops_without_claiming_coverage(self):
        client = FakeClient(["timeout", "ok", "ok", "msg:该时间段您已有预约！"])
        callback = mock.Mock()
        with mock.patch.object(runner, "current_reservations", side_effect=[[], None]):
            covered, events = run(client, on_success=callback)
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080)])
        self.assertEqual(callback.call_count, 2)
        self.assertEqual(len(client.submits), 4)
        self.assertTrue(any(e.get("verify") == "held_unavailable" for e in events))

    def test_held_reply_without_a_school_record_is_retried(self):
        client = FakeClient(["msg:当前时间段您已有预约，请选择其他时间段", "ok", "ok",
                             "msg:该时间段已被占用！"], records=[])
        covered, events = run(client)
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080)])
        self.assertTrue(any(event.get("verify") == "held_unconfirmed" for event in events))
        self.assertEqual(len(client.submits), 4)      # the unconfirmed slot is retried

    def test_false_held_on_retry_falls_back_to_the_next_seat(self):
        """The retry must not stop at a held reply the records cannot prove."""
        two_plans = [
            {"plan": 1, "roomid": "11031", "seatid": ["144"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
            {"plan": 2, "roomid": "11031", "seatid": ["143"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
        ]
        records = [{"id": 1, "roomId": "11031", "seatNum": "144",
                    "startTime": runner.chunk_bounds(["10:00", "14:00"], "2026-11-05")[0],
                    "endTime": runner.chunk_bounds(["10:00", "14:00"], "2026-11-05")[1]},
                   {"id": 2, "roomId": "11031", "seatNum": "144",
                    "startTime": runner.chunk_bounds(["14:00", "18:00"], "2026-11-05")[0],
                    "endTime": runner.chunk_bounds(["14:00", "18:00"], "2026-11-05")[1]}]
        client = FakeClient(["timeout", "ok", "ok",
                             "msg:该时间段您已有预约！", "ok"], records=records)
        events = []
        covered = runner.fast_race(
            client, {"scheduleAt": "22:00"}, two_plans, "10:00", "22:00", "2026-11-05",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(21, 59, 58)),
            sleep_fn=lambda _seconds: None)
        logged = [json.loads(event) for event in events]
        self.assertEqual([submit["seat"] for submit in client.submits],
                         ["144", "144", "144", "144", "143"])
        self.assertEqual(sorted(covered), [(600, 840), (840, 1080), (1080, 1320)])
        self.assertTrue(any(event.get("verify") == "held_unconfirmed" for event in logged))
        landed = [event for event in logged
                  if event.get("time") == ["18:00", "22:00"] and event.get("success")]
        self.assertEqual(len(landed), 1)
        self.assertEqual(landed[0]["seatid"], ["143"])


class RunAccountRoutingTests(unittest.TestCase):
    """Account 1 must use the fast path; other accounts keep the legacy flow."""

    def test_legacy_held_unavailable_blocks_backup_without_success(self):
        user = {"username": "u", "password": "p", "roomid": "11031",
                "seatid": ["144"], "time": ["10:00", "14:00"],
                "daysofweek": [], "backups": [{"roomid": "11031", "seatid": ["143"],
                                               "time": ["10:00", "14:00"]}]}
        client = FakeClient([])
        client.get_login_status = lambda: None
        client.login = lambda *args: (True, "")
        client.requests.post = mock.Mock(return_value=FakeResponse(
            {"success": False, "msg": "该时间段您已有预约！"}))
        def submit(*args):
            client.requests.post("https://office.chaoxing.com/data/apps/seat/submit")
            return False
        client.submit = mock.Mock(side_effect=submit)
        callback = mock.Mock()
        args = argparse.Namespace(user="config.json", check_only=False, account=1,
                                  roomid=None, seatid=None, start=None, end=None,
                                  ignore_weekday=True, ignore_holiday=True, today=True)
        output = io.StringIO()
        with mock.patch.object(runner, "reserve", return_value=client), \
                mock.patch.object(runner, "trace_http_timings"), \
                mock.patch.object(runner, "clock_offset", return_value=0.0), \
                mock.patch.object(runner, "current_reservations", return_value=None), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = runner.run_account(args, {"skipHolidays": False}, user, on_success=callback)
        self.assertEqual(code, 1)
        callback.assert_not_called()
        self.assertEqual(client.submit.call_count, 1)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertTrue(any(e.get("verify") == "held_unavailable" for e in events))

    def _run(self, user):
        client = FakeClient(["ok", "ok", "ok", "ok"])
        client.requests.headers = {}
        client.requests.request = None
        client.get_login_status = lambda: None
        client.login = lambda username, password: (True, "")
        client.submit = lambda times, roomid, seatid, action, prepared=None: (
            client.submits.append({"legacy": list(times)}), False)[1]
        args = argparse.Namespace(user="config.json", check_only=False, account=1,
                                  roomid=None, seatid=None, start=None, end=None,
                                  ignore_weekday=True, ignore_holiday=True, today=False)
        config = {"reserve": [user], "scheduleAt": "00:00", "skipHolidays": False,
                  "adjustments": {}}
        with mock.patch.object(runner, "reserve", return_value=client), \
                mock.patch.object(runner, "clock_offset", return_value=0.0), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = runner.run_account(args, config, user)
        return client, code

    def test_fast_account_submits_without_legacy_submit(self):
        user = {"username": "u1", "password": "p", "roomid": "11031", "seatid": ["144"],
                "time": ["10:00", "22:00"], "daysofweek": ["Monday", "Tuesday", "Wednesday",
                                                           "Thursday", "Friday",
                                                           "Saturday", "Sunday"],
                "fastSprint": True, "backups": []}
        client, code = self._run(user)
        self.assertEqual(code, 0)
        self.assertEqual([s["times"] for s in client.submits],
                         [["18:00", "22:00"], ["14:00", "18:00"], ["10:00", "14:00"]])
        self.assertNotIn("legacy", client.submits[0])
        self.assertEqual({s["timeout"] for s in client.submits},
                         {runner.FAST_SUBMIT_TIMEOUT})

    def test_patient_account_waits_for_each_submit(self):
        user = {"username": "u1", "password": "p", "roomid": "11031", "seatid": ["144"],
                "time": ["10:00", "22:00"], "daysofweek": ["Monday", "Tuesday", "Wednesday",
                                                           "Thursday", "Friday",
                                                           "Saturday", "Sunday"],
                "fastSprint": True, "patientSubmit": True, "backups": []}
        client, code = self._run(user)
        self.assertEqual(code, 0)
        self.assertEqual({s["timeout"] for s in client.submits},
                         {runner.PATIENT_SUBMIT_TIMEOUT})

    def test_other_account_keeps_legacy_flow(self):
        user = {"username": "u2", "password": "p", "roomid": "11031", "seatid": ["142"],
                "time": ["10:00", "22:00"],
                "daysofweek": ["Monday", "Tuesday", "Wednesday", "Thursday",
                               "Friday", "Saturday", "Sunday"], "backups": []}
        client, code = self._run(user)
        self.assertEqual(code, 1)
        self.assertEqual([s.get("legacy") for s in client.submits],
                         [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]])
        self.assertEqual(len(client.outcomes), 4)   # fast-path get_submit never ran


class GapFillDeadlineTests(unittest.TestCase):
    def test_deadline_is_read_per_account_then_from_the_file(self):
        self.assertEqual(runner.gap_fill_deadline({"gapFillUntil": "22:10"}, {}),
                         dt.time(22, 10))
        self.assertEqual(runner.gap_fill_deadline({}, {"gapFillUntil": "22:05"}),
                         dt.time(22, 5))
        self.assertEqual(runner.gap_fill_deadline({"gapFillUntil": "22:20"},
                                                  {"gapFillUntil": "22:05"}),
                         dt.time(22, 20))

    def test_an_unparsable_or_missing_time_disables_the_fill(self):
        for user, config in (({}, {}), ({"gapFillUntil": ""}, {}),
                             ({"gapFillUntil": "22:60"}, {}),
                             ({"gapFillUntil": "2212"}, {}),
                             ({"gapFillUntil": 2212}, {})):
            self.assertIsNone(runner.gap_fill_deadline(user, config))


class ComplementarySprintTests(unittest.TestCase):
    def test_account_orders_override_global_priority_and_late_check_is_read_only(self):
        day = "2026-11-05"
        for order, starts in (("latest_first", ["18:00", "14:00", "10:00"]),
                              ("earliest_first", ["10:00", "14:00", "18:00"])):
            with self.subTest(order=order):
                begin, end = runner.chunk_bounds(
                    [starts[0], "22:00" if starts[0] == "18:00" else "14:00"], day)
                record = {"startTime": begin, "endTime": end, "roomId": "11031", "seatNum": "144"}
                client = FakeClient(["timeout", "ok", "ok"], records=[])
                events = []
                clock = dt.datetime.combine(dt.date.today(), dt.time(22, 1))
                with mock.patch.object(runner, "current_reservations",
                                       side_effect=[[], [record]]) as read:
                    covered = runner.fast_race(
                        client, {"scheduleAt": "22:00", "fastPriorityStart": "14:00"},
                        plans(), "10:00", "22:00", day, emit=events.append,
                        now_fn=lambda: clock, sleep_fn=lambda _: None, sprint_order=order,
                        gap_fill_until=dt.time(22, 10))
                logged = [json.loads(event) for event in events]
                self.assertEqual([event["time"][0] for event in logged
                                  if event.get("progress") == "submitting"], starts)
                self.assertEqual(len(client.submits), 3)
                self.assertEqual(read.call_count, 2)
                self.assertEqual(runner.uncovered_segments("10:00", "22:00", covered), [])
                self.assertEqual([event["result"] for event in logged
                                  if event.get("verify") == "late_result"], ["checked"])

    def test_late_check_does_not_start_after_deadline(self):
        client = FakeClient(["timeout", "ok", "ok"], records=[])
        clock = dt.datetime.combine(dt.date.today(), dt.time(22, 10))
        with mock.patch.object(runner, "current_reservations", return_value=[]) as read:
            runner.fast_race(client, {"scheduleAt": "22:00"}, plans(),
                             "10:00", "22:00", "2026-11-05",
                             now_fn=lambda: clock, sleep_fn=lambda _: self.fail("past deadline"),
                             sprint_order="latest_first", emit=lambda _: None)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(len(client.submits), 3)


class GapFillTests(unittest.TestCase):
    """The gap fill starts as soon as the burst ends and retries until a deadline."""

    def test_no_fill_without_the_setting(self):
        client = FakeClient(["ok", "ok", "ok"], records=[])
        _, events = run(client)
        self.assertEqual(len(client.submits), 3)
        self.assertFalse(any(str(e.get("progress", "")).startswith("gap_fill")
                             for e in events))

    def test_a_complete_run_does_not_enter_the_fill(self):
        client = FakeClient(["ok", "ok", "ok"], records=[])
        _, events = run(client, gap_fill_until=dt.time(22, 10))
        self.assertEqual(len(client.submits), 3)
        self.assertFalse(any(e.get("progress") == "gap_fill_round" for e in events))

    def test_the_gap_is_retried_on_the_seat_already_held(self):
        """2026-12-03: 18:00-22:00 lost to seat contention while the rest sat on 143.

        The fill must retry 18:00-22:00 on 143 (the seat the account already
        holds), not start over at the primary 144 and split the day across seats.
        """
        two_plans = [
            {"plan": 1, "roomid": "11031", "seatid": ["144"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
            {"plan": 2, "roomid": "11031", "seatid": ["143"],
             "segments": [["10:00", "14:00"], ["14:00", "18:00"], ["18:00", "22:00"]]},
        ]
        held = [{"id": 1, "roomId": "11031", "seatNum": "143",
                 "startTime": runner.chunk_bounds(["10:00", "14:00"], "2026-12-03")[0],
                 "endTime": runner.chunk_bounds(["10:00", "14:00"], "2026-12-03")[1]},
                {"id": 2, "roomId": "11031", "seatNum": "143",
                 "startTime": runner.chunk_bounds(["14:00", "18:00"], "2026-12-03")[0],
                 "endTime": runner.chunk_bounds(["14:00", "18:00"], "2026-12-03")[1]}]
        client = FakeClient(["msg:该时间段已被占用！", "msg:该时间段已被占用！",
                             "msg:该时间段已被占用！", "msg:该时间段已被占用！",
                             "ok", "ok", "ok"],
                            records=held)
        events = []
        covered = runner.fast_race(
            client, {"scheduleAt": "22:00"}, two_plans, "10:00", "22:00", "2026-12-03",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(22, 0, 30)),
            sleep_fn=lambda _seconds: None, gap_fill_until=dt.time(22, 10))
        logged = [json.loads(event) for event in events]
        self.assertEqual([s["seat"] for s in client.submits],
                         ["144", "144", "144", "143", "143", "143", "143"])
        # The fill must not start over at 144: the day stays on 143.
        late = [e for e in logged if e.get("phase") == "gap_fill" and "success" in e]
        self.assertEqual([e["seatid"] for e in late], [["143"]])
        self.assertEqual(client.submits[-1]["timeout"],
                         runner.GAP_FILL_SUBMIT_TIMEOUT)
        self.assertIn((1080, 1320), covered)
        self.assertTrue(any(e.get("progress") == "gap_fill_round" for e in logged))
        done = [e for e in logged if e.get("progress") == "gap_fill_done"][-1]
        self.assertEqual(done["missing"], [])
        self.assertEqual(done["gained"], [["18:00", "22:00"]])

    def test_a_timed_out_fill_waits_for_the_next_round(self):
        """One seat per round: a cut-off submit may still be queued server-side."""
        client = FakeClient(["timeout", "ok", "ok", "timeout"]
                            + ["timeout"] * runner.GAP_FILL_MAX_ATTEMPTS,
                            records=[])
        events = []
        runner.fast_race(
            client, {"scheduleAt": "22:00"}, plans(), "10:00", "22:00", "2026-11-05",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(22, 0, 30)),
            sleep_fn=lambda _seconds: None, gap_fill_until=dt.time(22, 10))
        logged = [json.loads(event) for event in events]
        fills = [e for e in logged if e.get("progress") == "gap_fill"]
        self.assertEqual(len(fills), runner.GAP_FILL_MAX_ATTEMPTS)
        self.assertEqual([e["round"] for e in fills],
                         sorted(e["round"] for e in fills))

    def test_the_fill_skips_a_slot_the_school_recorded_late(self):
        """A burst timeout that did land must never be submitted twice."""
        record = {"id": 9, "roomId": "11031", "seatNum": "144",
                  "startTime": runner.chunk_bounds(["18:00", "22:00"], "2026-11-05")[0],
                  "endTime": runner.chunk_bounds(["18:00", "22:00"], "2026-11-05")[1]}
        client = FakeClient(["timeout", "ok", "ok"], records=[record])
        events = []
        runner.fast_race(
            client, {"scheduleAt": "22:00"}, plans(), "10:00", "22:00", "2026-11-05",
            emit=events.append,
            now_fn=lambda: dt.datetime.combine(dt.date.today(), dt.time(22, 0, 30)),
            sleep_fn=lambda _seconds: None, gap_fill_until=dt.time(22, 10))
        self.assertEqual(len(client.submits), 3)
        logged = [json.loads(event) for event in events]
        self.assertFalse(any(e.get("progress") == "gap_fill_round" for e in logged))

    def test_the_fill_starts_at_once_and_stops_at_the_deadline(self):
        clock = {"now": dt.datetime.combine(dt.date.today(), dt.time(22, 0, 30))}

        def sleep(seconds):
            clock["now"] += dt.timedelta(seconds=seconds)

        submitted_at = []
        client = FakeClient(["timeout", "ok", "ok", "msg:该时间段已被占用！"]
                            + ["timeout"] * runner.GAP_FILL_MAX_ATTEMPTS,
                            records=[])
        original = client.get_submit

        def timed_submit(*args, **kwargs):
            submitted_at.append(clock["now"])
            return original(*args, **kwargs)

        client.get_submit = timed_submit
        events = []
        runner.fast_race(
            client, {"scheduleAt": "22:00"}, plans(), "10:00", "22:00", "2026-11-05",
            emit=events.append, now_fn=lambda: clock["now"], sleep_fn=sleep,
            gap_fill_until=dt.time(22, 10))
        logged = [json.loads(event) for event in events]
        fill_rounds = [e["round"] for e in logged if e.get("progress") == "gap_fill"]
        self.assertEqual(len(fill_rounds), runner.GAP_FILL_MAX_ATTEMPTS)
        # The first round runs right after the burst (no waiting for a clock time).
        first_round = submitted_at[4]
        self.assertLess(first_round, dt.datetime.combine(dt.date.today(),
                                                         dt.time(22, 1)))
        self.assertTrue(all(moment < dt.datetime.combine(dt.date.today(),
                                                         dt.time(22, 10))
                            for moment in submitted_at))


class RecordingSubmitClient(FakeClient):
    """FakeClient whose submit goes through ``requests.post`` (the traced call)."""

    def get_submit(self, url, times, token, roomid, seatid, captcha="", action=False,
                   value="", timeout=None):
        self.submits.append({"times": list(times), "seat": seatid, "timeout": timeout})
        response = self.requests.post(url=url, params={
            "roomId": roomid, "seatNum": seatid,
            "day": (dt.date.today() + dt.timedelta(days=1)).isoformat(),
            "startTime": times[0], "endTime": times[1]})
        payload = json.loads(response.content.decode("utf-8"))
        self.last_submit_payload = payload
        return bool(payload.get("success"))


class SprintAccountGapFillTests(unittest.TestCase):
    """2026-12-07: a sprint account stopped after the late check and kept the gap.

    ``fastSprintOrder`` used to disable the fill, so one timed-out submit cost the
    whole chunk until the 22:30 transfer.  The fill now runs for these accounts
    too, and only after the late check (which keeps it from re-sending a submit
    that already landed).
    """

    @staticmethod
    def _clock():
        return dt.datetime.combine(dt.date.today(), dt.time(22, 0, 30))

    def test_a_sprint_account_fills_the_gap_after_the_late_check(self):
        client = FakeClient(["ok", "timeout", "ok", "ok"], records=[])
        covered, events = run(client, sprint_order="latest_first",
                              gap_fill_until=dt.time(22, 10), now=self._clock)
        self.assertEqual([s["times"] for s in client.submits],
                         [["18:00", "22:00"], ["14:00", "18:00"], ["10:00", "14:00"],
                          ["14:00", "18:00"]])
        self.assertEqual(client.submits[-1]["timeout"], runner.GAP_FILL_SUBMIT_TIMEOUT)
        self.assertTrue(any(e.get("verify") == "late_result" for e in events))
        self.assertTrue(any(e.get("progress") == "gap_fill_round" for e in events))
        self.assertEqual(runner.uncovered_segments("10:00", "22:00", covered), [])

    def test_without_the_setting_the_sprint_still_stops_after_the_check(self):
        client = FakeClient(["ok", "timeout", "ok"], records=[])
        _, events = run(client, sprint_order="latest_first", now=self._clock)
        self.assertEqual(len(client.submits), 3)
        self.assertFalse(any(e.get("progress") == "gap_fill_round" for e in events))


class ProvenanceCaptureTests(unittest.TestCase):
    """2026-12-07: the submit answered "already held" created the record."""

    def test_an_already_held_submit_is_recorded_before_the_send(self):
        user = {"username": "u3", "password": "p", "roomid": "11031",
                "seatid": ["144"], "time": ["10:00", "14:00"],
                "daysofweek": ["Monday", "Tuesday", "Wednesday", "Thursday",
                               "Friday", "Saturday", "Sunday"],
                "fastSprint": True, "backups": []}
        client = RecordingSubmitClient([])
        client.requests.headers = {}
        client.get_login_status = lambda: None
        client.login = lambda username, password: (True, "")
        client.requests.post = mock.Mock(return_value=FakeResponse(
            {"success": False, "msg": "当前时间段您已有预约，请选择其他时间段"}))
        args = argparse.Namespace(user="config.json", check_only=False, account=3,
                                  roomid=None, seatid=None, start=None, end=None,
                                  ignore_weekday=True, ignore_holiday=True, today=False)
        config = {"reserve": [user], "scheduleAt": "00:00", "skipHolidays": False,
                  "adjustments": {}}
        saved = {}

        def capture_save(path, username, day, before, attempts, after):
            saved.update(day=str(day), attempts=list(attempts), after=after)

        with mock.patch.object(runner, "reserve", return_value=client), \
                mock.patch.object(runner, "clock_offset", return_value=0.0), \
                mock.patch.object(runner, "current_reservations", return_value=[]), \
                mock.patch.object(runner, "exclusive_file_lock",
                                  lambda *a, **k: contextlib.nullcontext()), \
                mock.patch.object(scheduled_provenance, "save", side_effect=capture_save), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            runner.run_account(args, config, user)
        self.assertTrue(saved["attempts"],
                        "an already-held reply still proves the submit went out")
        self.assertEqual(saved["attempts"][0]["seatNum"], "144")
        self.assertEqual(saved["attempts"][0]["roomId"], "11031")
        self.assertEqual([saved["attempts"][0]["startTime"],
                          saved["attempts"][0]["endTime"]], ["10:00", "14:00"])


if __name__ == "__main__":
    unittest.main()
