"""Reserve consecutive seat slots of at most four hours each."""

import argparse
from contextlib import contextmanager
import datetime as dt
import email.utils
import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
import requests

from utils import holidays, holiday_update, reserve, verify_param

if os.name == "nt":
    import msvcrt


@contextmanager
def exclusive_file_lock(lock_path):
    """Hold a cross-process lock on *lock_path* for the body of the block."""
    with Path(lock_path).open("a+b") as lock:
        if os.name == "nt":
            # Windows permits locking beyond EOF; never write a byte another process locks.
            while True:
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.1)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def scheduled_account_guard(config_path, target_day, username):
    """Serialize scheduled accounts and keep the first successful account for a day."""
    lock_path = Path(config_path).with_name("scheduled-account.lock")
    state_path = Path(config_path).with_name("scheduled-account-state.json")
    with exclusive_file_lock(lock_path):
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict):
            raise ValueError("Scheduled account state is invalid")

        def mark_success():
            temp_path = state_path.with_suffix(".tmp")
            temp_path.write_text(json.dumps({"date": str(target_day), "winner": username}), encoding="utf-8")
            os.replace(temp_path, state_path)

        yield state.get("date") == str(target_day) and bool(state.get("winner")), mark_success


SCHEDULED_RUN_STATE = "scheduled-run-state.json"
SCHEDULED_RUN_LOCK = "scheduled-run.lock"
# Waiting for the other accounts has no fixed give-up delay: it ends when those
# accounts really finish (or their process is gone). The only backstop is the
# task's own execution limit, which run-local.ps1 keeps at 30 minutes, so the
# process stops waiting early enough to still log its own check before Windows
# kills the task (a sibling cannot outlive its own 30-minute limit either).
TASK_TIME_LIMIT = 30 * 60.0
WAIT_DEADLINE = TASK_TIME_LIMIT - 2 * 60.0
PROCESS_STARTED = time.monotonic()


def _account_numbers(values):
    numbers = set()
    for value in values or []:
        try:
            numbers.add(int(value))
        except (TypeError, ValueError):
            continue
    return sorted(numbers)


def _account_pids(values):
    pids = {}
    if isinstance(values, dict):
        for key, value in values.items():
            try:
                pids[int(key)] = int(value)
            except (TypeError, ValueError):
                continue
    return pids


def process_alive(pid):
    """True while *pid* is a live process; never raises."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes

            synchronize, still_running = 0x00100000, 0x00000102
            handle = ctypes.windll.kernel32.OpenProcess(synchronize, False, pid)
            if not handle:
                return False
            try:
                return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == still_running
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _run_state(path, target_day):
    """Completion markers for one day; a new day starts from scratch."""
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        state = {}
    if not isinstance(state, dict) or state.get("date") != str(target_day):
        return {"date": str(target_day), "started": [], "finished": [], "pids": {}}
    return {"date": str(target_day),
            "started": _account_numbers(state.get("started")),
            "finished": _account_numbers(state.get("finished")),
            "pids": _account_pids(state.get("pids"))}


def scheduled_run_state(config_path, target_day):
    """Read how far this day's scheduled accounts have got."""
    return _run_state(Path(config_path).with_name(SCHEDULED_RUN_STATE), target_day)


def mark_scheduled_run(config_path, target_day, account, phase):
    """Record that *account* started or finished its scheduled run for a day."""
    if phase not in ("started", "finished"):
        raise ValueError("phase must be 'started' or 'finished'")
    state_path = Path(config_path).with_name(SCHEDULED_RUN_STATE)
    changed = False
    with exclusive_file_lock(Path(config_path).with_name(SCHEDULED_RUN_LOCK)):
        state = _run_state(state_path, target_day)
        if int(account) not in state[phase]:
            state[phase] = sorted({*state[phase], int(account)})
            changed = True
        if phase == "started" and state["pids"].get(int(account)) != os.getpid():
            # The PID lets the other accounts tell "still booking" from "gone".
            state["pids"][int(account)] = os.getpid()
            changed = True
        if changed:
            temp_path = state_path.with_suffix(".tmp")
            temp_path.write_text(json.dumps(state, ensure_ascii=True), encoding="utf-8")
            os.replace(temp_path, state_path)
    return state


def wait_for_scheduled_runs(config_path, target_day, expected, wait_seconds=WAIT_DEADLINE,
                            sleep_fn=time.sleep, clock=time.monotonic,
                            alive_fn=process_alive):
    """Wait until every scheduled account that actually started has finished.

    There is no fixed give-up delay: an account counts as still running while its
    process is alive, so a slow run is waited for until it really ends, while an
    account that died without writing its marker stops blocking immediately.
    Only accounts that already wrote a "started" marker are awaited, so a
    single-account setup, or an account whose task was never registered, cannot
    keep the other account idle. ``wait_seconds`` is only the backstop that keeps
    this process inside its own task execution limit; it returns the accounts
    still pending at that deadline (empty when everything finished).
    """
    deadline = clock() + max(0.0, wait_seconds)
    while True:
        state = scheduled_run_state(config_path, target_day)
        pending = sorted((set(state["started"]) & set(expected)) - set(state["finished"]))
        pending = [index for index in pending
                   if state["pids"].get(index) is None or alive_fn(state["pids"][index])]
        if not pending or clock() >= deadline:
            return pending
        sleep_fn(0.5)


CLASSIC_ROOM_ID = "11031"
AFTERNOON_START = "15:00"
CLASSIC_EVENING_FIRST_KEY = "classicEveningFirst"
TIMES_BY_WEEKDAY_KEY = "timesByWeekday"
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

SPRINT_WINDOW_MAX = 300.0
SPRINT_TOKEN_LEAD = 4.0
FAST_TOKEN_LEAD = 10.0
SPRINT_CAPTCHA_LEAD = 2.5
SPRINT_FIRE_AFTER = 0.3

# Clock-sync reference: the school's own server decides when a room flips to
# "open", so its HTTP Date header is the exact clock the sprint must align to.
CLOCK_REF_HOST = "office.chaoxing.com"
CLOCK_REF_PATH = "/front/apps/seat/select"
CLOCK_REF_TIMEOUT = 5.0

# A login-page redirect loop is normally a short-lived network/proxy or site
# hiccup. The nightly task starts a minute before the opening, so retry with a
# clean HTTP session until shortly after the opening instead of aborting five
# seconds in (2026-11-13: both accounts died on TooManyRedirects at 21:59).
LOGIN_RETRY_SECONDS = 90.0
LOGIN_RETRY_AFTER_OPENING = 30.0
LOGIN_RETRY_MAX_SLEEP = 5.0

SEAT_TAKEN_MARKERS = ("已被预约", "已经预约", "已预约", "已被占用", "已占用", "冲突")
SEAT_HELD_MARKERS = ("已有预约",)
TRANSIENT_SUBMIT_MARKERS = ("页面停留过久", "安全验证已超时")


def seat_taken_message(message):
    """True when the school rejected a submit because the slot is no longer free.

    The school returns the same HTTP 200 for this rejection, so the text is the
    only signal. It can also mean an earlier retry of ours already landed.
    """
    text = str(message or "")
    return any(marker in text for marker in SEAT_TAKEN_MARKERS)


def seat_held_message(message):
    """True when the school says the account already holds this slot.

    A submit whose response timed out can still be processed server-side, so
    later attempts see this message instead of a fresh booking.  The message
    only proves an overlap, not that the whole attempted chunk is held.
    """
    text = str(message or "")
    return any(marker in text for marker in SEAT_HELD_MARKERS)


def transient_submit_message(message):
    """True when the school rejected a submit before it could be processed.

    A 302 ("页面停留过久") means the one-shot page/security token expired.  The
    slot is certainly not booked, so a fresh token and captcha can still win it
    after every other chunk has been fired.
    """
    text = str(message or "")
    return any(marker in text for marker in TRANSIENT_SUBMIT_MARKERS)


def measure_clock_offset(timeout=CLOCK_REF_TIMEOUT):
    """Seconds the local clock is ahead of the school server's clock, or None.

    The server's HTTP ``Date`` header is its own clock at the moment it answered,
    so aligning to it also aligns to when the school flips a room to "open".  The
    one-way latency is estimated as half the round trip; on a stable link that is
    within ~0.1s, far tighter than the drift it corrects.
    """
    started = time.perf_counter()
    try:
        response = requests.get(
            f"https://{CLOCK_REF_HOST}{CLOCK_REF_PATH}", timeout=timeout,
            stream=True)
        rtt = time.perf_counter() - started
        date_text = response.headers.get("Date")
        response.close()
    except Exception:
        return None
    if not date_text:
        return None
    try:
        server_time = email.utils.parsedate_to_datetime(date_text)
    except (TypeError, ValueError):
        return None
    if server_time is None:
        return None
    if server_time.tzinfo is None:
        # RFC 7231 mandates a GMT Date; treat a naive one as UTC defensively.
        server_time = server_time.replace(tzinfo=dt.timezone.utc)
    return time.time() - (server_time.timestamp() + rtt / 2.0)


_CLOCK_OFFSET = 0.0


def clock_offset():
    """Measure and cache the local clock's offset from the school server (seconds).

    Called once from the run flow before the sprint; ``sprint_opening`` then reads
    the cached value.  A failed measurement leaves the offset at 0.0 (uncorrected),
    which is the pre-sync behaviour, so a network hiccup can never make things worse.
    """
    global _CLOCK_OFFSET
    measured = measure_clock_offset()
    _CLOCK_OFFSET = float(measured) if measured is not None else 0.0
    event = {"clock_offset": round(_CLOCK_OFFSET, 3)}
    if measured is None:
        event["clock_sync"] = "unavailable"
    print(json.dumps(event, ensure_ascii=True), flush=True)
    return _CLOCK_OFFSET


def current_clock_offset():
    """The cached local-vs-school clock offset (0.0 until :func:`clock_offset` runs)."""
    return _CLOCK_OFFSET


def sprint_opening(config):
    """Local datetime when next-day reservations open, from the saved schedule time.

    The local clock is free-running (w32time is off) and can drift ahead of the
    school server, so the opening is shifted by the measured offset to fire at the
    school's real open moment rather than the local one.
    """
    text = str(config.get("scheduleAt") or "").strip()
    try:
        parsed = dt.datetime.strptime(text, "%H:%M").time()
    except ValueError:
        return None
    opening = dt.datetime.combine(dt.date.today(), parsed)
    return opening + dt.timedelta(seconds=current_clock_offset())


def sprint_window(opening, now_fn=dt.datetime.now):
    """Seconds until opening; None when opening is unknown or already passed."""
    if opening is None:
        return None
    lead = (opening - now_fn()).total_seconds()
    if lead < 0:
        return None
    return lead


def prepare_sprint(client, plans, evening_first, target_start, target_end, config,
                   now_fn=dt.datetime.now):
    """Wait out the last seconds before opening and return a submit-ready package.

    Returns None when there is no sprint opportunity, so callers fall back to
    the normal flow. Callers must never submit before the opening time.
    """
    opening = sprint_opening(config)
    lead = sprint_window(opening, now_fn)
    if lead is None or lead > SPRINT_WINDOW_MAX:
        return None
    if lead > SPRINT_TOKEN_LEAD:
        time.sleep(lead - SPRINT_TOKEN_LEAD)
    first = plans[0]
    window_start = max(time_minutes(target_start), time_minutes(first["segments"][0][0]))
    window_end = min(time_minutes(target_end), time_minutes(first["segments"][-1][1]))
    segments = ordered_uncovered_segments(
        f"{window_start // 60:02d}:{window_start % 60:02d}",
        f"{window_end // 60:02d}:{window_end % 60:02d}", [],
        evening_first and first["roomid"] == CLASSIC_ROOM_ID)
    if not segments:
        return None
    start, end = segments[0]
    seat = first["seatid"][0]
    print(json.dumps({"progress": "sprint_preparing", "time": [start, end],
                      "roomid": first["roomid"], "seatid": [seat],
                      "opening": opening.strftime("%H:%M:%S")}, ensure_ascii=True), flush=True)
    token, value = "", ""
    try:
        token, value = client._get_page_token(
            client.url.format(first["roomid"], seat), require_value=True)
        if not token or not value:
            day = (dt.date.today() + dt.timedelta(days=1)).isoformat()
            token, value = client._get_page_token(
                f"https://office.chaoxing.com/front/apps/seat/select?id={first['roomid']}&day={day}&backLevel=2",
                require_value=True)
    except Exception:
        token, value = "", ""
    if not token or not value:
        return None
    remaining = (opening - now_fn()).total_seconds()
    if remaining > SPRINT_CAPTCHA_LEAD:
        time.sleep(remaining - SPRINT_CAPTCHA_LEAD)
    try:
        captcha = client.resolve_captcha() if client.enable_slider else ""
    except Exception:
        captcha = ""
    remaining = (opening - now_fn()).total_seconds()
    if remaining > 0:
        time.sleep(remaining + SPRINT_FIRE_AFTER)
    print(json.dumps({"progress": "sprint_firing", "time": [start, end],
                      "seatid": [seat]}, ensure_ascii=True), flush=True)
    return {"start": start, "end": end, "roomid": first["roomid"], "seat": seat,
            "token": token, "value": value, "captcha": captcha, "used": False}


# --- fast sprint (opt-in per account, used by account 1) ---------------------
#
# The school rejects any submit that carries a page token fetched before the
# reservation window opened ("页面停留过久"), and invalidates a token as soon as
# the seat page is fetched again. So a preheated token can never be used: the
# fast path fetches one token right after the opening and submits immediately,
# reusing a single captcha result for every chunk.

FAST_SPRINT_KEY = "fastSprint"
# The 22:00 opening burst answers submit in 13-19s: on 2026-12-02 a 12s cut-off
# turned 70% of the sprint's submits into "unknown" while the server was still
# processing them, and retries that did land took up to 18.7s.
FAST_SUBMIT_TIMEOUT = 18.0
# The seat page is the second bottleneck of the burst (5-11s in the logs).
SEAT_PAGE_TIMEOUT = 12.0
SEAT_PAGE_TIMEOUT_RETRY = 15.0

# Per-account opt-in: wait for the submit answer before fetching the next seat
# page.  The school voids a page token as soon as the seat page is fetched again,
# so a short cut-off followed by an immediate refetch can kill a submit that is
# still queued server-side.  Only accounts with ``patientSubmit: true`` wait.
PATIENT_SUBMIT_KEY = "patientSubmit"
PATIENT_SUBMIT_TIMEOUT = 20.0

# Post-race retries: the school's queue may still be draining, so each bounded
# retry waits longer than the sprint itself (18.7s was still a success).
RETRY_SUBMIT_TIMEOUT = 20.0
RETRY_SUBMIT_TIMEOUT_PATIENT = 25.0
# A timed-out submit can still be queued server-side; re-submitting immediately
# only queues behind it.  Wait out the first seconds of the burst first.
SUBMIT_RETRY_BACKOFF = 8.0
# Per timeslot: at most three submits and two "seat taken" answers.  On
# 2026-12-02 one slot burned four submits (145, 142, 146, 147) after the seat
# was already gone, while the other slots never got their retry.
MAX_CHUNK_SUBMIT_ATTEMPTS = 3
MAX_CHUNK_SEAT_TAKEN = 2

# Immediate gap fill: the first minutes after the opening are when the morning
# slots are still free but the school's submit queue is still draining, so the
# fill starts the moment the burst ends and tries again every
# ``GAP_FILL_ROUND_BACKOFF`` seconds until ``gapFillUntil`` (default 22:10) or no
# gap is left.  Waiting for a fixed late time only loses seats: the slots the run
# misses are the ones other people take next.
GAP_FILL_KEY = "gapFillUntil"
FAST_SPRINT_ORDER_KEY = "fastSprintOrder"
# Opt-in: fire the first round of the sprint concurrently (one thread per
# uncovered chunk, sharing one token and captcha), so a slow answer for one
# slot no longer delays the others.  Requires ``fastSprint`` to have any
# effect; accounts with a single chunk fall back to the serial pass.
CONCURRENT_SPRINT_KEY = "concurrentSprint"
LATE_VERIFY_UNTIL = dt.time(22, 10)
LATE_VERIFY_DELAY = 60.0
GAP_FILL_SUBMIT_TIMEOUT = 25.0
GAP_FILL_ROUND_BACKOFF = 60.0
GAP_FILL_MAX_ROUNDS = 6
# Per timeslot in this phase (the race and the first retry pass keep their own
# budgets).  Three tries spread over the draining queue beat one burst: the first
# submit usually lands while the school is still processing the opening wave.
GAP_FILL_MAX_ATTEMPTS = 3
# Hard stop so the run still ends well inside the 30-minute task limit and before
# the 22:30 transfer, whatever the configured ``gapFillUntil`` says.
GAP_FILL_MAX_SECONDS = 480.0

# The post-race check is the only trustworthy source, so it must not be cut
# short per account: on 2026-11-12 a 2s budget lost a query that answered in
# 2.007s, which turned a complete booking into a false failure.  Submit timeouts
# stay per-account; the check timeout is shared.
VERIFY_TIMEOUT = 10.0
LOCAL_TZ = dt.timezone(dt.timedelta(hours=8))


def fast_mode(user):
    """True when the account opted in to the token-then-submit sprint."""
    return user.get(FAST_SPRINT_KEY) is True


def concurrent_sprint(user):
    """True when the account opted in to the concurrent first round.

    Only the ``fastSprint`` path honours this flag; a non-sprint account keeps
    the legacy serial flow regardless.
    """
    return user.get(CONCURRENT_SPRINT_KEY) is True


def submit_timeouts(user):
    """(submit, verify) seconds for one account.

    ``patientSubmit`` only changes how long a submit waits for its answer (20s vs
    18s), so the two settings can still be compared side by side in the same
    night.  The post-race check always gets ``VERIFY_TIMEOUT``: it runs after the
    race, so waiting longer costs nothing, while a false "check failed" makes the
    run report the opposite of what actually happened.
    """
    if user.get(PATIENT_SUBMIT_KEY) is True:
        return PATIENT_SUBMIT_TIMEOUT, VERIFY_TIMEOUT
    return FAST_SUBMIT_TIMEOUT, VERIFY_TIMEOUT


def gap_fill_deadline(user, config):
    """Clock time until which the immediate gap fill keeps trying, or None.

    ``gapFillUntil`` is read per account first (so one account can A/B it) and from
    the file-wide config second.  An unparsable value disables the fill instead of
    guessing a time.
    """
    text = str((user or {}).get(GAP_FILL_KEY)
               or (config or {}).get(GAP_FILL_KEY) or "").strip()
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", text):
        return None
    hour, minute = (int(part) for part in text.split(":"))
    return dt.time(hour, minute)


def fast_sprint_order(user):
    order = user.get(FAST_SPRINT_ORDER_KEY)
    if order is not None and order not in ("earliest_first", "latest_first", "afternoon_first"):
        raise ValueError("fastSprintOrder must be earliest_first, latest_first or afternoon_first")
    return order


def _solve_captcha(client):
    try:
        return client.resolve_captcha() if client.enable_slider else ""
    except Exception:
        return ""


def seat_page_token(client, roomid, seat):
    """Fetch a fresh submission token; reloading the page invalidates older ones."""
    token, value = client._get_page_token(
        client.url.format(roomid, seat), require_value=True)
    if not token or not value:
        day = (dt.date.today() + dt.timedelta(
            days=1 if client.reserve_next_day else 0)).isoformat()
        token, value = client._get_page_token(
            f"https://office.chaoxing.com/front/apps/seat/select?id={roomid}"
            f"&day={day}&backLevel=2",
            require_value=True)
    return token, value


def submit_chunk(client, chunk, roomid, seat, captcha, timeout=FAST_SUBMIT_TIMEOUT,
                 prepared_token=None):
    """One token fetch plus exactly one submit.

    ``prepared_token`` is a ``(token, value)`` pair fetched before a cancel, so
    the seat is re-held the moment it becomes free instead of after another
    5-10s page fetch (2026-12-02 left seat 145 unheld for 17.6s).  A timeout is
    *not* a failure: the request may still be processed server-side, so it is
    returned as ``outcome: unknown`` and resolved by verification later.
    """
    started = time.perf_counter()
    result = {"time": [str(chunk[0]), str(chunk[1])], "roomid": str(roomid),
              "seatid": [str(seat)], "success": False, "message": "",
              "reason": None, "reservation_id": None, "outcome": "rejected"}
    try:
        if prepared_token:
            token, value = prepared_token
            result["token_source"] = "prepared"
        else:
            token, value = seat_page_token(client, roomid, seat)
            result["token_source"] = "fetched"
    except Exception as error:
        # A single broken page must not abort the whole sprint.
        result.update(error=type(error).__name__, message="座位页面加载失败，未提交",
                      elapsed_ms=round((time.perf_counter() - started) * 1000))
        return result
    if not token or not value:
        result.update(error="NoToken", message="座位页面未提供提交令牌，未提交",
                      elapsed_ms=round((time.perf_counter() - started) * 1000))
        return result
    client.last_submit_payload = {}
    try:
        success = client.get_submit(
            client.submit_url, times=[str(chunk[0]), str(chunk[1])], token=token,
            roomid=str(roomid), seatid=str(seat), captcha=captcha, action=False,
            value=value, timeout=timeout)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as error:
        result.update(outcome="unknown", error=type(error).__name__,
                      elapsed_ms=round((time.perf_counter() - started) * 1000))
        return result
    except Exception as error:
        result.update(error=type(error).__name__,
                      message="提交返回无法解析（可能被重定向），请核对预约记录",
                      elapsed_ms=round((time.perf_counter() - started) * 1000))
        return result
    payload = client.last_submit_payload or {}
    record = (payload.get("data") or {}).get("seatReserve") or {}
    message = payload.get("msg", "")
    result.update(success=bool(success), message=message,
                  reservation_id=record.get("id"),
                  outcome="success" if success else "rejected",
                  elapsed_ms=round((time.perf_counter() - started) * 1000))
    if not success:
        if seat_taken_message(message):
            result["reason"] = "seat_taken"
        elif seat_held_message(message):
            # "当前时间段您已有预约" means an earlier timed-out submit of ours landed.
            result["reason"] = "already_held"
    return result


def _submit_post(client, times, roomid, seatid, token, captcha, value, timeout):
    """One submit POST returning ``(success, payload)`` without client shared state.

    Mirrors ``reserve.get_submit`` parameter building exactly, but keeps the
    response local so several submits can run in parallel threads on one
    session without clobbering ``last_submit_payload``.
    """
    day = dt.date.today() + dt.timedelta(days=1 if client.reserve_next_day else 0)
    parm = {
        "roomId": roomid,
        "startTime": times[0],
        "endTime": times[1],
        "day": str(day),
        "seatNum": seatid,
        "captcha": captcha,
        "token": token,
        "type": "1",
        "verifyData": "1",
    }
    parm["enc"] = verify_param(parm, value)
    response = client.requests.post(
        client.submit_url, params=parm, verify=True, timeout=timeout)
    payload = json.loads(response.content.decode("utf-8"))
    return bool(payload.get("success")), payload


def _submit_once(client, chunk, roomid, seat, token, value, captcha, timeout):
    """Thread-safe one-shot submit with the same result shape as ``submit_chunk``.

    The token is the pre-fetched shared one, so this performs no page fetch and
    is safe to call from several threads at once.  Timeouts are reported as
    ``outcome: unknown`` exactly like ``submit_chunk``, so the caller's deferred
    verification and retry rules apply unchanged.
    """
    started = time.perf_counter()
    result = {"time": [str(chunk[0]), str(chunk[1])], "roomid": str(roomid),
              "seatid": [str(seat)], "success": False, "message": "",
              "reason": None, "reservation_id": None, "outcome": "rejected",
              "token_source": "shared"}
    try:
        success, payload = _submit_post(
            client, [str(chunk[0]), str(chunk[1])], str(roomid), str(seat),
            token, captcha, value, timeout)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as error:
        result.update(outcome="unknown", error=type(error).__name__,
                      elapsed_ms=round((time.perf_counter() - started) * 1000))
        return result
    except Exception as error:
        result.update(error=type(error).__name__,
                      message="提交返回无法解析（可能被重定向），请核对预约记录",
                      elapsed_ms=round((time.perf_counter() - started) * 1000))
        return result
    record = (payload.get("data") or {}).get("seatReserve") or {}
    message = payload.get("msg", "")
    result.update(success=bool(success), message=message,
                  reservation_id=record.get("id"),
                  outcome="success" if success else "rejected",
                  elapsed_ms=round((time.perf_counter() - started) * 1000))
    if not success:
        if seat_taken_message(message):
            result["reason"] = "seat_taken"
        elif seat_held_message(message):
            result["reason"] = "already_held"
    return result


def _fire_shared_submit(client, chunk, roomid, seat, token, value, captcha, timeout,
                        barrier, results, index):
    """Worker for the concurrent first round: one submit, fired at the barrier."""
    barrier.wait()
    try:
        results[index] = _submit_once(client, chunk, roomid, seat, token, value,
                                      captcha, timeout)
    except Exception as error:  # _submit_once guards everything; this is a backstop
        results[index] = {"time": [str(chunk[0]), str(chunk[1])],
                          "roomid": str(roomid), "seatid": [str(seat)],
                          "success": False, "message": str(error),
                          "reason": None, "reservation_id": None,
                          "outcome": "rejected", "error": type(error).__name__,
                          "token_source": "shared"}


def chunk_bounds(chunk, day):
    """Epoch milliseconds of a chunk on the target day (Asia/Shanghai)."""
    start = dt.datetime.fromisoformat(f"{day}T{chunk[0]}").replace(tzinfo=LOCAL_TZ)
    end = dt.datetime.fromisoformat(f"{day}T{chunk[1]}").replace(tzinfo=LOCAL_TZ)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def chunk_landed(chunk, day, records):
    """True when the reservations *fully* cover the chunk.

    Partial overlap is not enough: a neighbouring 18:00-22:00 booking overlaps a
    15:00-19:00 chunk without covering 15:00-18:00.
    """
    start, end = chunk_bounds(chunk, day)
    spans = []
    for record in records or []:
        try:
            record_start, record_end = int(record["startTime"]), int(record["endTime"])
        except (KeyError, TypeError, ValueError):
            continue
        spans.append((max(record_start, start), min(record_end, end)))
    cursor = start
    for span_start, span_end in sorted(spans):
        if span_start <= cursor < span_end:
            cursor = span_end
        if cursor >= end:
            return True
    return False


def reservation_fid_enc(client, roomid, day):
    """Read the account's fidEnc from the seat selection page."""
    try:
        page = client.requests.get(
            "https://office.chaoxing.com/front/apps/seat/select",
            params={"id": roomid, "day": str(day), "backLevel": 2})
        match = re.search(r"fidEnc\s*=\s*'([^']+)'", page.text)
    except Exception:
        return None
    return match.group(1) if match else None


def current_reservations(client, fid_enc, timeout=VERIFY_TIMEOUT):
    """Current reservations, or None when the check itself fails (bounded by *timeout*)."""
    if not fid_enc:
        return None
    try:
        response = client.requests.get(
            "https://office.chaoxing.com/data/apps/seat/index",
            params={"fidEnc": fid_enc}, timeout=timeout)
        payload = response.json()
    except Exception:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    records = (data or {}).get("curReserves")
    return records if isinstance(records, list) else None


def _record_span(record, target_day):
    """One reservation record as (start, end) minutes from midnight of *target_day*.

    Records for other days, and records whose times cannot be parsed, return None;
    a record ending after midnight is clipped to 23:59 so the span stays on one day.
    """
    try:
        begin_ms, finish_ms = int(record["startTime"]), int(record["endTime"])
    except (KeyError, TypeError, ValueError):
        return None
    midnight = int(dt.datetime.combine(target_day, dt.time(), tzinfo=LOCAL_TZ).timestamp() * 1000)
    begin = max(0, (begin_ms - midnight) // 60000)
    finish = min(1439, (finish_ms - midnight) // 60000)
    if finish <= begin:
        return None
    return begin, finish


def emit_line(line):
    """Write one log line to stdout and flush it, even when stdout is piped."""
    print(line, flush=True)


# Serializes log prints that can happen on several threads at once (the HTTP
# timing entries of the concurrent first round).  ``print`` is two stream
# writes, so without the lock two threads could merge into one unparsable line.
_LOG_LOCK = threading.Lock()


_LOG_RUN_ID = None
_LOG_PHASE = "run"


def log_run_id():
    """Stable id shared by every line of this process, to correlate the logs."""
    global _LOG_RUN_ID
    if _LOG_RUN_ID is None:
        _LOG_RUN_ID = (dt.datetime.now(LOCAL_TZ).strftime("%Y%m%d-%H%M%S-")
                       + uuid.uuid4().hex[:6])
    return _LOG_RUN_ID


def set_log_phase(name):
    """Label the current phase (race/retry/verify/transfer) on later lines."""
    global _LOG_PHASE
    _LOG_PHASE = str(name or "run")


def _now_text():
    return dt.datetime.now(LOCAL_TZ).isoformat(timespec="milliseconds")


class _JsonLogStream:
    """Stamp every JSON log line with ``ts``, ``run_id`` and ``phase``.

    The nightly logs carried no wall-clock time at all (2026-12-02 had only the
    ``elapsed_ms`` of finished requests), which made the 22:00 burst impossible to
    tune from the file.  Stamping at the stream keeps every existing
    ``print(json.dumps(...))`` call unchanged; non-JSON lines pass through.
    """

    stamped = True

    def __init__(self, stream):
        self._stream = stream
        self._pending = ""

    def write(self, text):
        self._pending += text
        while "\n" in self._pending:
            line, self._pending = self._pending.split("\n", 1)
            self._write_line(line)

    def _write_line(self, line):
        stripped = line.strip()
        payload = None
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                payload = json.loads(stripped)
            except ValueError:
                payload = None
        if isinstance(payload, dict):
            stamped = {"ts": payload.get("ts") or _now_text(),
                       "run_id": payload.get("run_id") or log_run_id(),
                       "phase": payload.get("phase") or _LOG_PHASE}
            stamped.update({key: value for key, value in payload.items()
                            if key not in stamped})
            line = json.dumps(stamped, ensure_ascii=True)
        self._stream.write(line + "\n")
        # The nightly pipe is read line by line while the run is still going, so
        # every line must reach it immediately (print(..., flush=True) did this
        # before the wrapper existed).
        self._stream.flush()

    def flush(self):
        if self._pending:
            self._write_line(self._pending)
            self._pending = ""
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def install_log_stamps(stream=None):
    """Wrap stdout once so every log line carries ts/run_id/phase."""
    target = sys.stdout if stream is None else stream
    if getattr(target, "stamped", False):
        return target
    wrapped = _JsonLogStream(target)
    if stream is None:
        sys.stdout = wrapped
    return wrapped


def verify_account_reservations(config, index, user, target_day, emit=emit_line, timeout=10):
    """Log back in and record what the school actually holds for *target_day*.

    This runs once every scheduled account of the day has finished, so a submit
    that timed out can no longer change the answer: the school's own record list
    is the only trustworthy source. A failing check is reported, never raised, so
    it can never turn a successful booking into a failed run.
    """
    event = {"verify": "account_result", "account_index": index,
             "username": user.get("username", ""), "date": str(target_day),
             "checked_at": dt.datetime.now(LOCAL_TZ).strftime("%H:%M:%S"),
             "target": None, "reservations": [], "missing": [],
             "verified": "unavailable", "message": "", "error": None}
    try:
        plan = reservation_plans(user, {}, target_day.strftime("%A"))[0]
        start, end = plan["segments"][0][0], plan["segments"][-1][1]
        event["target"] = [start, end]
        client = reserve(sleep_time=0.2, max_attempt=1, enable_slider=True,
                         reserve_next_day=False)
        trace_http_timings(client.requests)
        logged_in, message = login_with_retry(
            client, user, {}, deadline=dt.datetime.now() + dt.timedelta(seconds=30))
        if not logged_in:
            event.update(verified="unavailable", error="LoginFailed",
                         message=message or "登录失败")
        else:
            client.requests.headers.update({"Host": "office.chaoxing.com"})
            fid_enc = (reservation_fid_enc(client, plan["roomid"], target_day)
                       or user.get("deptIdEnc") or config.get("deptIdEnc"))
            records = current_reservations(client, fid_enc, timeout=timeout)
            if records is None:
                event.update(error="VerifyUnavailable", message="预约记录查询失败")
            else:
                covered = []
                for record in records:
                    span = _record_span(record, target_day)
                    if span is None:
                        continue
                    begin, finish = span
                    covered.append((begin, finish))
                    event["reservations"].append({
                        "time": [f"{begin // 60:02d}:{begin % 60:02d}",
                                 f"{finish // 60:02d}:{finish % 60:02d}"],
                        "seat": str(record.get("seatNum") or "").strip(),
                        "room": str(record.get("roomId") or "").strip(),
                        "id": record.get("id"),
                        "status": record.get("status"),
                    })
                event["missing"] = uncovered_segments(start, end, covered)
                if not event["reservations"]:
                    event["verified"] = "none"
                elif not event["missing"]:
                    event["verified"] = "complete"
                else:
                    event["verified"] = "partial"
                event["message"] = ("已核对学习通预约记录" if event["verified"] != "none"
                                    else "核对未查到该日的预约记录")
    except Exception as error:
        event.update(verified="unavailable", error=type(error).__name__,
                     message=str(error)[:200])
    emit(json.dumps(event, ensure_ascii=True))
    return event


def _chunk_event(target_day, plan, chunk, result, phase=None, attempt=None,
                 timeout=None):
    event = {
        "date": str(target_day),
        "plan": plan["plan"],
        "time": [chunk[0], chunk[1]],
        "roomid": str(plan["roomid"]),
        "seatid": result.get("seatid") or [str(plan["seatid"][0])],
        "success": bool(result.get("success")),
        "message": result.get("message", ""),
        "reason": result.get("reason"),
        "reservation_id": result.get("reservation_id"),
        "elapsed_ms": result.get("elapsed_ms"),
    }
    if phase is not None:
        event["phase"] = phase
    if attempt is not None:
        event["attempt"] = attempt
    if timeout is not None:
        event["timeout"] = timeout
    if result.get("token_source"):
        event["token_source"] = result["token_source"]
    if result.get("outcome") == "unknown":
        event["outcome"] = "unknown"
    if result.get("error"):
        event["error"] = result["error"]
    if result.get("attempts"):
        event["attempts"] = result["attempts"]
    return event


def _race_pass(client, plans, target_start, target_end, covered, captcha,
               target_day, emit, tried, deferred, on_success=None,
               submit_timeout=FAST_SUBMIT_TIMEOUT, priority_start=None,
               attempts=None, timed_out=None, taken=None, sprint_order=None, prepared_token=None):
    """Fire every chunk once, in time order, without waiting for retries.

    Returns ``covered`` (scheduling coverage), ``deferred`` (timed-out chunks),
    ``confirmed`` (successful submits only), ``held`` (chunks the school
    reported as already held) and ``rejected`` (transient security rejections
    such as 302).  ``attempts`` counts every real submit per timeslot,
    ``timed_out`` records the slots whose answer was cut off and ``taken`` counts
    definite "seat taken" rejections, so the retry pass can back off and stop
    instead of hammering one slot.
    """
    attempts = {} if attempts is None else attempts
    timed_out = set() if timed_out is None else timed_out
    taken = {} if taken is None else taken
    confirmed, held, rejected = [], [], []
    for plan in plans:
        window_start = max(time_minutes(target_start), time_minutes(plan["segments"][0][0]))
        window_end = min(time_minutes(target_end), time_minutes(plan["segments"][-1][1]))
        if window_start >= window_end:
            continue
        start_text = f"{window_start // 60:02d}:{window_start % 60:02d}"
        end_text = f"{window_end // 60:02d}:{window_end % 60:02d}"
        for chunk in fast_ordered_segments(start_text, end_text, covered, priority_start,
                                           sprint_order):
            key = (chunk[0], chunk[1], str(plan["roomid"]), str(plan["seatid"][0]))
            # Do not resubmit an unresolved slot on every backup seat.
            if any((spans_overlap(chunk, pending) if sprint_order else chunk == pending)
                   for pending, _plan, _result in deferred):
                continue
            if key in tried:
                continue
            tried.add(key)
            slot = (chunk[0], chunk[1])
            next_attempt = attempts.get(slot, 0) + 1
            emit(json.dumps({"progress": "submitting", "plan_number": plan["plan"],
                             "time": chunk, "roomid": plan["roomid"],
                             "attempt": next_attempt,
                             "timeout": submit_timeout}, ensure_ascii=True))
            result = submit_chunk(client, chunk, plan["roomid"], plan["seatid"][0],
                                  captcha, timeout=submit_timeout,
                                  prepared_token=prepared_token if plan is plans[0] else None)
            prepared_token = None
            if result.get("token_source"):
                # A broken seat page never reached the submit endpoint, so it does
                # not consume this slot's attempt budget.
                attempts[slot] = next_attempt
            if result["outcome"] == "unknown":
                timed_out.add(slot)
                deferred.append((chunk, plan, result))
                emit(json.dumps({"progress": "submit_timeout", "plan_number": plan["plan"],
                                 "time": chunk, "error": result.get("error")},
                                ensure_ascii=True))
                continue
            if result.get("reason") == "seat_taken":
                taken[slot] = taken.get(slot, 0) + 1
            emit(json.dumps(_chunk_event(target_day, plan, chunk, result,
                                         phase="race", attempt=next_attempt,
                                         timeout=submit_timeout),
                            ensure_ascii=True))
            if result["success"] or result.get("reason") == "already_held":
                if result["success"] and on_success is not None:
                    on_success()
                # already_held keeps the sprint from re-submitting the same chunk,
                # but it is not proof that the whole chunk is booked; the caller
                # decides later whether it can be trusted for coverage.
                covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                if result["success"]:
                    confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                else:
                    held.append((chunk, plan))
            elif transient_submit_message(result.get("message")):
                rejected.append((chunk, plan))
    return covered, deferred, confirmed, held, rejected


def _concurrent_race_pass(client, plans, target_start, target_end, covered, captcha,
                          target_day, emit, tried, deferred, on_success=None,
                          submit_timeout=FAST_SUBMIT_TIMEOUT, priority_start=None,
                          attempts=None, timed_out=None, taken=None, sprint_order=None, prepared_token=None):
    """``_race_pass`` with the primary plan's first round fired concurrently.

    The primary plan's uncovered chunks share one seat-page token prepared before
    opening or fetched on demand (fetching the page again voids the previous token, so a
    per-chunk fetch would invalidate the sibling chunks) and fire together on
    one thread each.  Every thread captures its own response, and the main
    thread merges the results in chunk order afterwards, so every downstream
    rule (deferred verification, held handling, retry budgets) stays identical
    to the serial pass.  Backup plans run serially right after the primary,
    exactly as in ``_race_pass``.

    With fewer than two chunks, or when the shared token cannot be fetched, the
    pass degrades to the serial ``_race_pass``.
    """
    attempts = {} if attempts is None else attempts
    timed_out = set() if timed_out is None else timed_out
    taken = {} if taken is None else taken
    confirmed, held, rejected = [], [], []
    primary = plans[0] if plans else None
    candidates = []
    if primary is not None:
        window_start = max(time_minutes(target_start), time_minutes(primary["segments"][0][0]))
        window_end = min(time_minutes(target_end), time_minutes(primary["segments"][-1][1]))
        if window_start < window_end:
            start_text = f"{window_start // 60:02d}:{window_start % 60:02d}"
            end_text = f"{window_end // 60:02d}:{window_end % 60:02d}"
            for chunk in fast_ordered_segments(start_text, end_text, covered,
                                               priority_start, sprint_order):
                key = (chunk[0], chunk[1], str(primary["roomid"]),
                       str(primary["seatid"][0]))
                if any((spans_overlap(chunk, pending) if sprint_order else chunk == pending)
                       for pending, _plan, _result in deferred):
                    continue
                if key in tried:
                    continue
                candidates.append((chunk, key))
    if len(candidates) < 2:
        return _race_pass(client, plans, target_start, target_end, covered, captcha,
                          target_day, emit, tried, deferred, on_success=on_success,
                          submit_timeout=submit_timeout, priority_start=priority_start,
                          attempts=attempts, timed_out=timed_out, taken=taken,
                          sprint_order=sprint_order, prepared_token=prepared_token)
    token, value = "", ""
    try:
        token, value = prepared_token or seat_page_token(
            client, primary["roomid"], primary["seatid"][0])
    except Exception:
        token, value = "", ""
    if not token or not value:
        emit(json.dumps({"verify": "concurrent_degraded",
                         "reason": "no_shared_token"}, ensure_ascii=True))
        return _race_pass(client, plans, target_start, target_end, covered, captcha,
                          target_day, emit, tried, deferred, on_success=on_success,
                          submit_timeout=submit_timeout, priority_start=priority_start,
                          attempts=attempts, timed_out=timed_out, taken=taken,
                          sprint_order=sprint_order)
    chunks = [chunk for chunk, _key in candidates]
    for _chunk, key in candidates:
        tried.add(key)
    emit(json.dumps({"progress": "concurrent_firing", "chunks": len(chunks),
                     "roomid": str(primary["roomid"]),
                     "seatid": [str(primary["seatid"][0])],
                     "submit_timeout": submit_timeout}, ensure_ascii=True))
    for chunk in chunks:
        slot = (chunk[0], chunk[1])
        emit(json.dumps({"progress": "submitting", "plan_number": primary["plan"],
                         "time": chunk, "roomid": primary["roomid"],
                         "attempt": attempts.get(slot, 0) + 1,
                         "timeout": submit_timeout}, ensure_ascii=True))
    barrier = threading.Barrier(len(chunks))
    results = [None] * len(chunks)
    workers = [
        threading.Thread(target=_fire_shared_submit,
                         args=(client, chunk, primary["roomid"], primary["seatid"][0],
                               token, value, captcha, submit_timeout, barrier,
                               results, index))
        for index, chunk in enumerate(chunks)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    for chunk, result in zip(chunks, results):
        slot = (chunk[0], chunk[1])
        next_attempt = attempts.get(slot, 0) + 1
        if result.get("token_source"):
            attempts[slot] = next_attempt
        if result["outcome"] == "unknown":
            timed_out.add(slot)
            deferred.append((chunk, primary, result))
            emit(json.dumps({"progress": "submit_timeout", "plan_number": primary["plan"],
                             "time": chunk, "error": result.get("error")},
                            ensure_ascii=True))
            continue
        if result.get("reason") == "seat_taken":
            taken[slot] = taken.get(slot, 0) + 1
        emit(json.dumps(_chunk_event(target_day, primary, chunk, result,
                                     phase="race", attempt=next_attempt,
                                     timeout=submit_timeout),
                        ensure_ascii=True))
        if result["success"] or result.get("reason") == "already_held":
            if result["success"] and on_success is not None:
                on_success()
            covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
            if result["success"]:
                confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
            else:
                held.append((chunk, primary))
        elif transient_submit_message(result.get("message")):
            rejected.append((chunk, primary))
    if len(plans) > 1:
        covered, deferred, backup_confirmed, backup_held, backup_rejected = _race_pass(
            client, plans[1:], target_start, target_end, covered, captcha,
            target_day, emit, tried, deferred, on_success=on_success,
            submit_timeout=submit_timeout, priority_start=priority_start,
            attempts=attempts, timed_out=timed_out, taken=taken,
            sprint_order=sprint_order)
        confirmed.extend(backup_confirmed)
        held.extend(backup_held)
        rejected.extend(backup_rejected)
    return covered, deferred, confirmed, held, rejected


def _reconcile_coverage(covered, plans, target_start, target_end, target_day,
                        records, emit):
    """Add coverage the school actually recorded, even when a submit looked failed.

    A submit that timed out can be committed server-side and then answer "302" or
    "您已有预约" to our retry, so one final read of the real reservations is the
    only trustworthy source.
    """
    added = []
    for chunk in uncovered_segments(target_start, target_end, covered):
        if chunk_landed(chunk, target_day, records):
            covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
            added.append(chunk)
    if added:
        emit(json.dumps({"verify": "reconciled", "added": added}, ensure_ascii=True))
    return covered


def _uncover_span(covered, chunk):
    """Drop the coverage credited for *chunk* so it counts as missing again."""
    span = (time_minutes(chunk[0]), time_minutes(chunk[1]))
    covered[:] = [entry for entry in covered if entry != span]


def _plans_for_chunk(plans, chunk):
    """Plans whose configured window contains *chunk*, in configured order.

    The primary plan spans the whole target, so it always matches first; backup
    plans join the list only when their own range covers the chunk.  The caller
    only passes chunks inside the primary window, so the ``[plans[0]]`` fallback
    is purely defensive.
    """
    matches = [plan for plan in plans
               if plan.get("segments")
               and plan["segments"][0][0] <= chunk[0]
               and chunk[1] <= plan["segments"][-1][1]]
    return matches or [plans[0]]


def _gap_fill_plans(plans, chunk, preferred_seats):
    """Candidate plans for a gap fill, anchored on the seat already held.

    Keeping the whole day on one seat is the goal, so a plan whose seat matches a
    record this account already holds for the same day comes before the numbered
    order (which would otherwise start over at the primary seat and split the day
    across two seats).
    """
    candidates = _plans_for_chunk(plans, chunk)
    return sorted(candidates,
                  key=lambda plan: (str(plan["seatid"][0]) not in preferred_seats,
                                    plan["plan"]))


def fast_race(client, config, plans, target_start, target_end, target_day,
              emit=print, now_fn=dt.datetime.now, sleep_fn=time.sleep,
              on_success=None, submit_timeout=FAST_SUBMIT_TIMEOUT,
              verify_timeout=VERIFY_TIMEOUT, gap_fill_until=None, sprint_order=None,
              concurrent=False):
    """Sprint at the opening, then read the real reservations once and retry only those.

    ``submit_timeout``/``verify_timeout`` make the waiting configurable per account
    (see ``submit_timeouts``): the submit wait defaults to 18s (20s for a patient
    account), while the post-race check always waits ``VERIFY_TIMEOUT`` because
    it runs after the race and a false "check failed" is worse than the seconds
    it costs.  Retries wait ``RETRY_SUBMIT_TIMEOUT(_PATIENT)``: the school's
    answer can take up to 18.7s, so a shorter cut-off only manufactures
    "unknown" outcomes.

    Returns confirmed (start, end) minutes, or None when this run is too early for
    a sprint so the caller should use the legacy flow.  A chunk the school answered
    with "already held" is scheduling coverage only: it proves an overlap, not that
    the whole chunk is booked, so it is trusted for coverage only when no timed-out
    submit overlaps it *and* the record list shows the chunk covered — a reply with
    no matching record hands the slot back for the retry pass (2026-11-30: two
    accounts were told "already held" for 10:00-14:00 and held nothing).  A 302
    security rejection is retried once with a fresh captcha after every other chunk
    has been fired.  Slots the final check proves empty are retried once more after
    the server has recovered, with a bounded backoff and a per-slot attempt cap.
    With ``gap_fill_until`` set, the slots still empty are retried from the moment
    the race ends, in short rounds, until that clock time.

    With ``concurrent`` true the first round fires the primary plan's chunks
    together instead of one after the other (see ``_concurrent_race_pass``);
    everything after the first round is unchanged.
    """
    opening = sprint_opening(config)
    lead = sprint_window(opening, now_fn)
    if lead is not None and lead > SPRINT_WINDOW_MAX:
        return None
    client.requests.seat_page_timeout = SEAT_PAGE_TIMEOUT
    captcha = ""
    prepared_token = None
    if lead is not None:
        if lead > FAST_TOKEN_LEAD:
            sleep_fn(lead - FAST_TOKEN_LEAD)
        budget = (opening - now_fn()).total_seconds() - SPRINT_CAPTCHA_LEAD
        if budget > 0:
            # Only one page request before opening. Leave the alternate URL
            # and normal timeout to the existing on-demand fallback.
            primary = plans[0]
            client.requests.seat_page_timeout = min(SEAT_PAGE_TIMEOUT, budget)
            try:
                token, value = client._get_page_token(
                    client.url.format(primary["roomid"], primary["seatid"][0]),
                    require_value=True)
                if token and value:
                    prepared_token = (token, value)
            except Exception as exc:
                emit(json.dumps({"progress": "token_prefetch_error",
                                 "error": type(exc).__name__}))
            finally:
                client.requests.seat_page_timeout = SEAT_PAGE_TIMEOUT
            emit(json.dumps({"progress": "token_prefetch",
                             "ready": bool(prepared_token)}))
        remaining = (opening - now_fn()).total_seconds()
        if remaining > SPRINT_CAPTCHA_LEAD:
            sleep_fn(remaining - SPRINT_CAPTCHA_LEAD)
        captcha = _solve_captcha(client)
        remaining = (opening - now_fn()).total_seconds()
        if remaining > 0:
            sleep_fn(remaining + SPRINT_FIRE_AFTER)
    if client.enable_slider and not captcha:
        captcha = _solve_captcha(client)
    emit(json.dumps({"progress": "fast_sprint", "seatid": [str(plans[0]["seatid"][0])],
                     "roomid": str(plans[0]["roomid"]),
                     "captcha": bool(captcha),
                     "submit_timeout": submit_timeout,
                     "verify_timeout": verify_timeout,
                     "concurrent": bool(concurrent),
                     "seat_page_timeout": SEAT_PAGE_TIMEOUT}, ensure_ascii=True))
    set_log_phase("race")

    attempts, timed_out, taken = {}, set(), {}
    race_pass = _concurrent_race_pass if concurrent else _race_pass
    covered, deferred, confirmed, held, rejected = race_pass(
        client, plans, target_start, target_end, [], captcha, target_day, emit,
        set(), [], on_success=on_success, submit_timeout=submit_timeout,
        priority_start=config.get("fastPriorityStart"),
        attempts=attempts, timed_out=timed_out, taken=taken, sprint_order=sprint_order,
        prepared_token=prepared_token)
    # After all initial slots have had a chance, prioritize reliable answers.
    submit_timeout = (RETRY_SUBMIT_TIMEOUT_PATIENT
                      if submit_timeout >= PATIENT_SUBMIT_TIMEOUT
                      else RETRY_SUBMIT_TIMEOUT)
    client.requests.seat_page_timeout = SEAT_PAGE_TIMEOUT_RETRY
    unknown_spans = [chunk for chunk, _plan, _result in deferred]
    # One read of the real reservations decides what actually landed; it runs after
    # every chunk has been fired, so it never delays the race itself.
    records = None
    fid_enc = None

    def read_records(timeout=verify_timeout, refresh_fid=True):
        """Read the school's record list: the only proof a slot is really booked."""
        nonlocal records, fid_enc
        if refresh_fid and (not sprint_order or not fid_enc):
            fid_enc = reservation_fid_enc(client, plans[0]["roomid"], target_day)
            if sprint_order and not fid_enc:
                fid_enc = config.get("deptIdEnc")
        records = current_reservations(client, fid_enc, timeout=timeout)
        return records

    set_log_phase("verify")
    read_records()
    blocked_retries = []
    if deferred:
        for chunk, plan, result in deferred:
            # Coverage of a timeslot does not identify the attempted seat.
            matching = [record for record in records or []
                        if str(record.get("roomId", "")) == str(plan["roomid"])
                        and str(record.get("seatNum", "")) == str(plan["seatid"][0])]
            landed = records is not None and chunk_landed(chunk, target_day, matching)
            if landed:
                result.update(success=True, outcome="confirmed", reason=None,
                              message="提交超时，核对后确认已生效")
                covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                if on_success is not None:
                    on_success()
            elif records is None or (sprint_order and not chunk_landed(chunk, target_day, records)):
                result.update(outcome="unknown",
                              message="提交超时，预约记录待确认")
                # An unavailable check cannot authorize another submission.
                blocked_retries.append(chunk)
            else:
                result.update(outcome="rejected",
                              message=("该时段已有其他座位预约，本次座位未确认"
                                       if chunk_landed(chunk, target_day, records)
                                       else "提交超时且核对未查到预约"))
            emit(json.dumps(_chunk_event(target_day, plan, chunk, result),
                            ensure_ascii=True))
        emit(json.dumps({"verify": "checked" if records is not None else "unavailable",
                         "deferred": len(deferred)}, ensure_ascii=True))
    if records is not None:
        confirmed = _reconcile_coverage(confirmed, plans, target_start, target_end,
                                        target_day, records, emit)
        for span in confirmed:
            if span not in covered:
                covered.append(span)
    if sprint_order:
        emit(json.dumps({"verify": "race_coverage",
                         "records_available": records is not None,
                         "missing": uncovered_segments(target_start, target_end, confirmed)},
                        ensure_ascii=True))
    # "当前时间段您已有预约" only proves an overlap.  When a timed-out submit could
    # explain that overlap, the rest of the chunk may still be free: do not credit
    # the whole chunk as covered.  A held reply with no matching record in the
    # account's own list is not a booking at all, so hand the slot back.
    for chunk, plan in held:
        if any(spans_overlap(chunk, unknown) for unknown in unknown_spans):
            continue
        if span_covered(chunk, confirmed):
            continue
        if records is None:
            _uncover_span(covered, chunk)
            blocked_retries.append(chunk)
            emit(json.dumps({"verify": "held_unavailable", "time": list(chunk)},
                            ensure_ascii=True))
            continue
        if records is not None and not chunk_landed(chunk, target_day, records):
            _uncover_span(covered, chunk)
            emit(json.dumps({"verify": "held_unconfirmed", "time": list(chunk),
                             "seatid": [str(plan["seatid"][0])]}, ensure_ascii=True))
            continue
        confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
        if on_success is not None:
            on_success()
    pending_retries = []

    def verify_pending_retries():
        if not pending_retries:
            return
        read_records()
        for chunk, roomid, seatid, result in pending_retries:
            matching = [r for r in records or []
                        if str(r.get("roomId", "")) == str(roomid)
                        and str(r.get("seatNum", "")) == str(seatid)]
            landed = records is not None and chunk_landed(chunk, target_day, matching)
            emit(json.dumps({"verify": "retry_result", "time": chunk,
                             "result": "confirmed" if landed else
                             "unavailable" if records is None else "missing"},
                            ensure_ascii=True))
            if landed:
                result.update(success=True, outcome="confirmed", reason=None,
                              message="提交超时，核对后确认已生效")
                covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                if on_success is not None:
                    on_success()
            elif records is None or sprint_order:
                blocked_retries.append(chunk)
        pending_retries.clear()
        if records is not None:
            reconciled = _reconcile_coverage(confirmed, plans, target_start, target_end,
                                             target_day, records, emit)
            for span in reconciled:
                if span not in confirmed:
                    confirmed.append(span)
                if span not in covered:
                    covered.append(span)

    def checked_submit(client, chunk, roomid, seatid, captcha, timeout):
        # Do not delay other slots. Read once only when an overlapping retry is
        # about to be submitted, or after every other slot has had its chance.
        if any(spans_overlap(chunk, pending[0]) for pending in pending_retries):
            verify_pending_retries()
        if any(spans_overlap(chunk, blocked) for blocked in blocked_retries):
            return dict(success=False, outcome="unknown", reason=None,
                        message="核对未成功，已停止该时段重复提交", reservation_id=None,
                        elapsed_ms=0)
        if not uncovered_segments(chunk[0], chunk[1], confirmed):
            return dict(success=True, outcome="confirmed", reason=None, skipped=True,
                        message="已核对预约记录，未重复提交", reservation_id=None,
                        elapsed_ms=0)
        slot = (chunk[0], chunk[1])
        next_attempt = attempts.get(slot, 0) + 1
        result = submit_chunk(client, chunk, roomid, seatid, captcha, timeout=timeout)
        if result.get("token_source"):
            attempts[slot] = next_attempt
        if result.get("outcome") == "unknown":
            timed_out.add(slot)
            pending_retries.append((chunk, roomid, seatid, result))
        return result

    if rejected:
        set_log_phase("retry")
        try:
            # A 302 is a one-shot security-token rejection, so the slot certainly
            # did not land.  Retry it only here, after every primary/backup chunk,
            # with a fresh captcha; this stays completely off the sprint path.
            fresh_captcha = _solve_captcha(client) if client.enable_slider else ""
            if client.enable_slider and not fresh_captcha:
                fresh_captcha = captcha
            # A shared token can expire for every concurrent chunk.
            retried_slots = set()
            for chunk, plan in rejected:
                slot = (chunk[0], chunk[1])
                if slot in retried_slots or any(spans_overlap(chunk, pending)
                                                for pending in unknown_spans):
                    continue
                retried_slots.add(slot)
                if records is not None and chunk_landed(chunk, target_day, records):
                    continue
                if span_covered(chunk, confirmed):
                    continue
                if attempts.get(slot, 0) >= MAX_CHUNK_SUBMIT_ATTEMPTS:
                    continue
                emit(json.dumps({"progress": "retry_rejected",
                                 "plan_number": plan["plan"], "time": chunk,
                                 "roomid": plan["roomid"],
                                 "attempt": attempts.get(slot, 0) + 1,
                                 "timeout": submit_timeout}, ensure_ascii=True))
                result = checked_submit(client, chunk, plan["roomid"],
                                      plan["seatid"][0], fresh_captcha,
                                      timeout=submit_timeout)
                emit(json.dumps(_chunk_event(target_day, plan, chunk, result,
                                             phase="retry_rejected",
                                             attempt=attempts.get(slot),
                                             timeout=submit_timeout),
                                ensure_ascii=True))
                if result["success"] and not result.get("skipped"):
                    if on_success is not None:
                        on_success()
                    covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                    confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
        except Exception as error:
            emit(json.dumps({"verify": "post_pass_error",
                             "error": type(error).__name__}, ensure_ascii=True))
    # Slots the verification proved empty were probably lost to a seat-page or
    # submit timeout during the opening burst.  The server has usually recovered
    # by the time we get here, so give each such slot one more bounded attempt;
    # without it the gap would survive until the 22:30 transfer.
    if records is not None:
        missing = uncovered_segments(target_start, target_end, covered)
        if missing and client.enable_slider:
            # The sprint captcha result is minutes old by now; a fresh one avoids
            # spending these bounded retries on a rejected security check.
            fresh_captcha = _solve_captcha(client)
            if fresh_captcha:
                captcha = fresh_captcha
        # Existing pending slots go last, so a same-slot verification never
        # holds up the other missing slots.
        missing.sort(key=lambda chunk: any(spans_overlap(chunk, p[0])
                                           for p in pending_retries))
        set_log_phase("retry")
        backoff_done = set()
        for chunk in missing:
            slot = (chunk[0], chunk[1])
            if span_covered(chunk, confirmed):
                continue
            if any(spans_overlap(chunk, pending) for pending in blocked_retries):
                continue
            if attempts.get(slot, 0) >= MAX_CHUNK_SUBMIT_ATTEMPTS:
                emit(json.dumps({"verify": "attempt_cap", "time": list(chunk),
                                 "attempts": attempts.get(slot, 0),
                                 "limit": MAX_CHUNK_SUBMIT_ATTEMPTS},
                                ensure_ascii=True))
                continue
            if slot in timed_out and slot not in backoff_done:
                # The cut-off does not mean the submit failed: it may still be
                # queued.  Give the server a few seconds to answer it before
                # queueing a duplicate behind it (2026-12-02: 40s of back-to-back
                # retries on one slot while the other seats were taken).
                backoff_done.add(slot)
                emit(json.dumps({"progress": "retry_backoff", "time": list(chunk),
                                 "seconds": SUBMIT_RETRY_BACKOFF}, ensure_ascii=True))
                sleep_fn(SUBMIT_RETRY_BACKOFF)
            for plan in _plans_for_chunk(plans, chunk):
                if span_covered(chunk, confirmed):
                    break
                if any(spans_overlap(chunk, pending) for pending in blocked_retries):
                    break
                if taken.get(slot, 0) >= MAX_CHUNK_SEAT_TAKEN:
                    emit(json.dumps({"verify": "seat_taken_stop", "time": list(chunk),
                                     "seat_taken": taken.get(slot, 0)},
                                    ensure_ascii=True))
                    break
                if attempts.get(slot, 0) >= MAX_CHUNK_SUBMIT_ATTEMPTS:
                    emit(json.dumps({"verify": "attempt_cap", "time": list(chunk),
                                     "attempts": attempts.get(slot, 0),
                                     "limit": MAX_CHUNK_SUBMIT_ATTEMPTS},
                                    ensure_ascii=True))
                    break
                emit(json.dumps({"progress": "retry_missing",
                                 "plan_number": plan["plan"], "time": chunk,
                                 "roomid": plan["roomid"],
                                 "attempt": attempts.get(slot, 0) + 1,
                                 "timeout": submit_timeout}, ensure_ascii=True))
                result = checked_submit(client, chunk, plan["roomid"],
                                      plan["seatid"][0], captcha,
                                      timeout=submit_timeout)
                if (not result["success"] and result.get("reason") != "already_held"
                        and transient_submit_message(result.get("message"))
                        and client.enable_slider):
                    fresh_captcha = _solve_captcha(client)
                    if fresh_captcha and fresh_captcha != captcha:
                        captcha = fresh_captcha
                        result = checked_submit(client, chunk, plan["roomid"],
                                              plan["seatid"][0], captcha,
                                              timeout=submit_timeout)
                if result.get("reason") == "seat_taken":
                    taken[slot] = taken.get(slot, 0) + 1
                emit(json.dumps(_chunk_event(target_day, plan, chunk, result,
                                             phase="retry",
                                             attempt=attempts.get(slot),
                                             timeout=submit_timeout),
                                ensure_ascii=True))
                if result.get("skipped"):
                    # A pending retry just confirmed the slot is already held.
                    break
                if result["success"]:
                    if on_success is not None:
                        on_success()
                    covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                    confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                    break
                if result.get("reason") == "already_held":
                    # The same trap as in the race pass: a held reply can come from
                    # a submit that never committed.  Only the record list decides,
                    # and an unproven slot moves on to the next backup seat.
                    current = read_records()
                    if current is None:
                        blocked_retries.append(chunk)
                        emit(json.dumps({"verify": "held_unavailable", "time": list(chunk)},
                                        ensure_ascii=True))
                        break
                    if current is not None and not chunk_landed(chunk, target_day, current):
                        emit(json.dumps({"verify": "held_unconfirmed", "time": list(chunk),
                                         "seatid": [str(plan["seatid"][0])]},
                                        ensure_ascii=True))
                        continue
                    if on_success is not None:
                        on_success()
                    covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                    confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                    break
    verify_pending_retries()

    if sprint_order:
        missing = uncovered_segments(target_start, target_end, confirmed)
        deadline = dt.datetime.combine(now_fn().date(), LATE_VERIFY_UNTIL)
        budget = (deadline - now_fn()).total_seconds()
        if missing and fid_enc and budget > verify_timeout:
            delay = min(LATE_VERIFY_DELAY, budget - verify_timeout)
            emit(json.dumps({"progress": "late_verify_wait", "seconds": delay,
                             "missing": missing}, ensure_ascii=True))
            sleep_fn(delay)
            remaining = (deadline - now_fn()).total_seconds()
            if remaining > 0:
                set_log_phase("verify")
                checked = read_records(timeout=min(verify_timeout, remaining), refresh_fid=False)
                if checked is not None:
                    verification_day = dt.date.fromisoformat(str(target_day))
                    for record in checked:
                        span = _record_span(record, verification_day)
                        if span is not None and span not in confirmed:
                            confirmed.append(span)
                    if (on_success is not None and
                            missing != uncovered_segments(target_start, target_end, confirmed)):
                        on_success()
                emit(json.dumps({"verify": "late_result",
                                 "result": "checked" if checked is not None else "unavailable",
                                 "missing": uncovered_segments(target_start, target_end, confirmed)},
                                ensure_ascii=True))
        for span in confirmed:
            if span not in covered:
                covered.append(span)
        # Until 2026-12-07 a sprint account stopped here: the late check only
        # *reported* the missing chunk, so one timed-out submit meant the slot
        # stayed empty until the 22:30 transfer (four runs in a row).  The fill
        # below is the only safe retry for these accounts, because it re-reads the
        # record list before every round and so never re-sends a submit that
        # already landed.  Without ``gapFillUntil`` the old behaviour is kept.
        if gap_fill_until is None:
            return confirmed

    def fill_gaps():
        """Fill the slots the burst left empty, starting immediately.

        The school's submit queue keeps draining for a couple of minutes after the
        opening, so this phase begins as soon as the race ends and retries the gaps
        every ``GAP_FILL_ROUND_BACKOFF`` seconds until ``gap_fill_until`` (22:10 by
        default) or until nothing is missing.  Starting immediately is the point:
        the slots the burst missed are the ones other people take next, so a fixed
        late hour would only arrive after the seats are gone.  Each round re-reads
        the record list first (a timed-out submit may have landed) and candidates
        start with the seat this account already holds, so a day that lost one
        chunk ends up on a single seat instead of two.
        """
        if records is None or gap_fill_until is None:
            return
        deadline = dt.datetime.combine(now_fn().date(), gap_fill_until)
        hard_stop = now_fn() + dt.timedelta(seconds=GAP_FILL_MAX_SECONDS)
        if hard_stop < deadline:
            deadline = hard_stop
        if now_fn() >= deadline:
            emit(json.dumps({"verify": "gap_fill_skipped", "reason": "past_deadline",
                             "until": deadline.strftime("%H:%M")}, ensure_ascii=True))
            return
        if not uncovered_segments(target_start, target_end, covered):
            return
        set_log_phase("gap_fill")
        attempts, taken = {}, {}
        filled, landed, rounds = [], [], 0
        while rounds < GAP_FILL_MAX_ROUNDS:
            if rounds:
                remaining = (deadline - now_fn()).total_seconds()
                if remaining <= 1.0:
                    break
                sleep_fn(min(GAP_FILL_ROUND_BACKOFF, remaining))
            rounds += 1
            if read_records() is None:
                emit(json.dumps({"verify": "gap_fill_unavailable"}, ensure_ascii=True))
                break
            before = uncovered_segments(target_start, target_end, covered)
            _reconcile_coverage(confirmed, plans, target_start, target_end, target_day,
                                records, emit)
            for span in confirmed:
                if span not in covered:
                    covered.append(span)
            gaps = uncovered_segments(target_start, target_end, covered)
            for chunk in before:
                if span_covered(chunk, covered) and list(chunk) not in landed:
                    # Missing at the round's start, held by the school now: a
                    # timed-out submit landed late. Never submit it again.
                    landed.append(list(chunk))
            emit(json.dumps({"progress": "gap_fill_round", "round": rounds,
                             "missing": [list(chunk) for chunk in gaps]},
                            ensure_ascii=True))
            if not gaps or now_fn() >= deadline:
                break
            # A slot that already used its attempts or kept answering "seat taken"
            # will not change by waiting another round; stop instead of idling.
            actionable = [chunk for chunk in gaps
                          if attempts.get((chunk[0], chunk[1]), 0) < GAP_FILL_MAX_ATTEMPTS
                          and taken.get((chunk[0], chunk[1]), 0) < MAX_CHUNK_SEAT_TAKEN]
            if not actionable:
                break
            preferred = {str(record.get("seatNum")) for record in records or []
                         if str(record.get("roomId", "")) in
                         {str(plan["roomid"]) for plan in plans}}
            fresh_captcha = _solve_captcha(client) if client.enable_slider else captcha
            if client.enable_slider and not fresh_captcha:
                emit(json.dumps({"verify": "gap_fill_no_captcha"}, ensure_ascii=True))
                break
            captcha_used = fresh_captcha or captcha
            for chunk in actionable:
                slot = (chunk[0], chunk[1])
                if span_covered(chunk, confirmed):
                    continue
                for plan in _gap_fill_plans(plans, chunk, preferred):
                    if now_fn() >= deadline or span_covered(chunk, confirmed):
                        break
                    if attempts.get(slot, 0) >= GAP_FILL_MAX_ATTEMPTS:
                        break
                    if taken.get(slot, 0) >= MAX_CHUNK_SEAT_TAKEN:
                        break
                    emit(json.dumps({"progress": "gap_fill", "round": rounds,
                                     "plan_number": plan["plan"], "time": list(chunk),
                                     "roomid": plan["roomid"],
                                     "seatid": [str(plan["seatid"][0])],
                                     "timeout": GAP_FILL_SUBMIT_TIMEOUT},
                                    ensure_ascii=True))
                    result = submit_chunk(client, chunk, plan["roomid"],
                                          plan["seatid"][0], captcha_used,
                                          timeout=GAP_FILL_SUBMIT_TIMEOUT)
                    if result.get("token_source"):
                        attempts[slot] = attempts.get(slot, 0) + 1
                    emit(json.dumps(_chunk_event(target_day, plan, chunk, result,
                                                 phase="gap_fill",
                                                 attempt=attempts.get(slot),
                                                 timeout=GAP_FILL_SUBMIT_TIMEOUT),
                                    ensure_ascii=True))
                    if result["success"]:
                        if on_success is not None:
                            on_success()
                        covered.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                        confirmed.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
                        filled.append(list(chunk))
                        break
                    if result.get("outcome") == "unknown":
                        # Still queued server-side: the next round's record read
                        # decides, and a second seat would only double-book it.
                        break
                    if result.get("reason") != "seat_taken":
                        break
                    taken[slot] = taken.get(slot, 0) + 1
            # Stop before the next round's wait when nothing left can change.
            remaining_gaps = uncovered_segments(target_start, target_end, covered)
            if not remaining_gaps:
                break
            if not any(attempts.get((chunk[0], chunk[1]), 0) < GAP_FILL_MAX_ATTEMPTS
                       and taken.get((chunk[0], chunk[1]), 0) < MAX_CHUNK_SEAT_TAKEN
                       for chunk in remaining_gaps):
                break
        missing = [[chunk[0], chunk[1]] for chunk in uncovered_segments(
            target_start, target_end, covered)]
        emit(json.dumps({"progress": "gap_fill_done", "rounds": rounds,
                         "landed": landed, "gained": filled,
                         "missing": missing}, ensure_ascii=True))
        set_log_phase("verify")

    try:
        fill_gaps()
    except Exception as error:
        # The burst already booked most of the day; a failure in the fill must
        # never abort the run and lose the status/provenance it earned.
        emit(json.dumps({"verify": "gap_fill_error",
                         "error": type(error).__name__}, ensure_ascii=True))
        set_log_phase("verify")
    return confirmed


def build_segments(start_text, end_text):
    start = dt.datetime.strptime(start_text, "%H:%M")
    end = dt.datetime.strptime(end_text, "%H:%M")
    if end <= start:
        raise ValueError("End time must be after start time on the same day")
    segments = []
    while start < end:
        next_end = min(start + dt.timedelta(hours=4), end)
        segments.append([start.strftime("%H:%M"), next_end.strftime("%H:%M")])
        start = next_end
    return segments


def weekday_window(user, weekday=None):
    """Return the window for the day being booked (not the day the task runs).

    ``timesByWeekday`` maps a weekday name to ``[start, end]`` and overrides
    ``time`` for that weekday, for example ``{"Saturday": ["10:00", "21:00"]}``:
    the same room often closes earlier at weekends than on weekdays.
    """
    overrides = user.get(TIMES_BY_WEEKDAY_KEY)
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, dict):
        raise ValueError(f"{TIMES_BY_WEEKDAY_KEY} must map a weekday to [start, end]")
    unknown = sorted(name for name in overrides if name not in WEEKDAY_NAMES)
    if unknown:
        raise ValueError(f"{TIMES_BY_WEEKDAY_KEY} has unknown weekday: {', '.join(unknown)}")
    selected = overrides.get(weekday) if weekday else None
    if selected is None:
        return user.get("time") or []
    if not isinstance(selected, (list, tuple)) or len(selected) != 2:
        raise ValueError(f"{TIMES_BY_WEEKDAY_KEY}.{weekday} must be [start, end]")
    start, end = (str(value).strip() for value in selected)
    for value in (start, end):
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError(f"{TIMES_BY_WEEKDAY_KEY}.{weekday} needs HH:MM times")
    if time_minutes(end) <= time_minutes(start):
        raise ValueError(f"{TIMES_BY_WEEKDAY_KEY}.{weekday} end must be later than start")
    return [start, end]


def reservation_plans(user, overrides=None, weekday=None):
    """Return the primary plan followed by ordered alternatives.

    ``weekday`` is the day being booked: the primary window comes from
    ``timesByWeekday`` when that day has one. Backups keep their own range and
    the caller clamps them to the primary window, so they never book outside it.
    """
    overrides = overrides or {}
    raw_plans = [user] if overrides else [user, *user.get("backups", [])]
    window = weekday_window(user, weekday)
    plans = []
    for index, item in enumerate(raw_plans):
        roomid = str(overrides.get("roomid") or item["roomid"]).strip()
        seatids = ([str(overrides["seatid"])] if overrides.get("seatid")
                   else [str(value).strip() for value in item["seatid"]])
        times = window if index == 0 else (item.get("time") or [])
        start = overrides.get("start") or times[0]
        end = overrides.get("end") or times[1]
        if not roomid.isdecimal() or not seatids or any(not seat.isdecimal() or int(seat) < 1 for seat in seatids):
            raise ValueError(f"Invalid room or seat in plan {index + 1}")
        plans.append({
            "plan": index + 1,
            "roomid": roomid,
            "seatid": seatids,
            "segments": build_segments(start, end),
        })
    return plans


def time_minutes(value):
    parsed = dt.datetime.strptime(value, "%H:%M")
    return parsed.hour * 60 + parsed.minute


def spans_overlap(first, second):
    """True when two [start, end] HH:MM windows share at least one minute."""
    first_start, first_end = time_minutes(first[0]), time_minutes(first[1])
    second_start, second_end = time_minutes(second[0]), time_minutes(second[1])
    return first_start < second_end and second_start < first_end


def span_covered(span, covered):
    """True when a single HH:MM window is fully inside the minute coverage list."""
    start, end = time_minutes(span[0]), time_minutes(span[1])
    return any(begin <= start and end <= finish for begin, finish in covered)


def uncovered_segments(start, end, covered):
    """Split the unreserved part of one time window into slots up to four hours."""
    beginning, ending = time_minutes(start), time_minutes(end)
    cursor = beginning
    gaps = []
    for booked_start, booked_end in sorted(covered):
        if booked_end <= cursor or booked_start >= ending:
            continue
        if booked_start > cursor:
            gaps.append((cursor, min(booked_start, ending)))
        cursor = max(cursor, min(booked_end, ending))
        if cursor >= ending:
            break
    if cursor < ending:
        gaps.append((cursor, ending))
    return [segment for gap_start, gap_end in gaps
            for segment in build_segments(f"{gap_start // 60:02d}:{gap_start % 60:02d}",
                                          f"{gap_end // 60:02d}:{gap_end % 60:02d}")]


def fast_ordered_segments(start, end, covered, priority_start=None, sprint_order=None):
    """Move the configured starting slot first, preserving the remaining order."""
    segments = uncovered_segments(start, end, covered)
    if sprint_order == "afternoon_first":
        return sorted(segments, key=lambda chunk: chunk[0] != "14:00")
    if sprint_order == "earliest_first":
        return segments
    segments.reverse()
    if priority_start and sprint_order is None:
        segments.sort(key=lambda chunk: chunk[0] != priority_start)
    return segments


def ordered_uncovered_segments(start, end, covered, evening_first=False):
    """Prioritize slots from 15:00 onward without changing the target window."""
    if not evening_first or time_minutes(end) <= time_minutes(AFTERNOON_START):
        return uncovered_segments(start, end, covered)
    later_start = max(start, AFTERNOON_START)
    later = uncovered_segments(later_start, end, covered)
    earlier = (uncovered_segments(start, AFTERNOON_START, covered)
               if time_minutes(start) < time_minutes(AFTERNOON_START) else [])
    return later + earlier


def adjustment_decision(config, target_day):
    """Return the saved per-date decision for one date: "reserve", "skip" or None."""
    decisions = config.get("adjustments") or {}
    if not isinstance(decisions, dict):
        return None
    value = decisions.get(str(target_day))
    return value if value in ("reserve", "skip") else None


def trace_http_timings(session):
    """Retry temporary access failures and log safe request durations.

    ``session.temporary_retry_attempts`` caps the internal retries and is read on
    every attempt, so the fast sprint can lower it to 1 right before wrapping: a
    submit carries a single-use page token, so retrying the same request only
    burns seconds and comes back as "页面停留过久(302)".
    """
    if not hasattr(session, "request"):
        return
    original_request = session.request

    def timed_request(method, url, *args, **kwargs):
        deadline = time.monotonic() + 60
        kwargs.setdefault("timeout", getattr(session, "seat_page_timeout", 10) if urlsplit(url).path == "/front/third/apps/seat/code" else 10)
        attempt = 0
        while True:
            attempt += 1
            # Read the cap on every attempt: the fast sprint lowers it to 1 just
            # before wrapping, and an install-time snapshot would keep 5 in force.
            max_attempts = max(1, int(getattr(session, "temporary_retry_attempts", 5) or 5))
            started = time.perf_counter()
            response = None
            error_type = None
            try:
                response = original_request(method, url, *args, **kwargs)
                if response.status_code not in (429, 500, 502, 503, 504):
                    return response
                if attempt >= max_attempts or time.monotonic() >= deadline:
                    response.raise_for_status()
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as error:
                error_type = type(error).__name__
                if attempt >= max_attempts or time.monotonic() >= deadline:
                    raise
            finally:
                parsed = urlsplit(url)
                entry = {"timing": "http", "method": method.upper(),
                         "host": parsed.hostname, "path": parsed.path,
                         "elapsed_ms": round((time.perf_counter() - started) * 1000)}
                if response is not None:
                    entry["status"] = response.status_code
                if error_type:
                    entry["error"] = error_type
                with _LOG_LOCK:
                    print(json.dumps(entry, ensure_ascii=True), flush=True)
            with _LOG_LOCK:
                print(json.dumps({"retry": "temporary access failure", "attempt": attempt},
                                 ensure_ascii=True), flush=True)
            time.sleep(min(0.5 * attempt, 3, max(0, deadline - time.monotonic())))

    session.request = timed_request


def login_retry_deadline(config, now_fn=dt.datetime.now):
    """Latest local datetime at which a transient login failure is retried.

    The nightly task starts a minute before the opening, so a redirect loop that
    clears within that minute is worth riding out: the window ends shortly after
    the opening. A run far from the opening (a manual run) gets a fixed window
    instead of waiting for hours.
    """
    now = now_fn()
    deadline = now + dt.timedelta(seconds=LOGIN_RETRY_SECONDS)
    opening = sprint_opening(config)
    if opening is not None:
        grace = opening + dt.timedelta(seconds=LOGIN_RETRY_AFTER_OPENING)
        if now <= grace:
            deadline = min(deadline, grace)
    return deadline


def _retry_delay(attempt):
    return min(float(attempt), LOGIN_RETRY_MAX_SLEEP)


def _redirect_hops(error, limit=5):
    """The tail of a redirect chain, so the next loop can be diagnosed."""
    response = getattr(error, "response", None)
    history = list(getattr(response, "history", None) or [])
    hops = []
    for item in history[-limit:]:
        target = (item.headers or {}).get("Location") or item.url
        hops.append(f"{item.status_code} {str(target)[:160]}")
    return hops


def _log_login_timing(name, started):
    print(json.dumps({"timing": name, "elapsed_ms":
                      round((time.perf_counter() - started) * 1000)}), flush=True)


@contextmanager
def _login_request_budget(session, remaining):
    """Bound each redirect hop and leave retries to the outer login loop."""
    original_send = getattr(session, "send", None)
    previous_attempts = getattr(session, "temporary_retry_attempts", None)
    session.temporary_retry_attempts = 1
    expires = time.monotonic() + remaining

    def send(request, **kwargs):
        budget = expires - time.monotonic()
        if budget <= 0:
            raise requests.exceptions.Timeout("Login retry deadline reached")
        from urllib3.util import Timeout
        kwargs["timeout"] = Timeout(total=budget, connect=min(10, budget),
                                    read=min(10, budget))
        return original_send(request, **kwargs)

    if original_send is not None:
        session.send = send
    try:
        yield
    finally:
        if original_send is not None:
            session.send = original_send
        if previous_attempts is None:
            del session.temporary_retry_attempts
        else:
            session.temporary_retry_attempts = previous_attempts


def login_with_retry(client, user, config, fast_sprint=False, deadline=None,
                     now_fn=dt.datetime.now, sleep_fn=time.sleep,
                     session_factory=requests.session):
    """Log in, retrying transient HTTP failures with a fresh HTTP session.

    ``TooManyRedirects`` is a response-level failure: on 2026-11-13 the login
    page bounced 30 times inside one cookie jar and the whole nightly run died
    five seconds before the opening. A fresh session clears any cookie that
    keeps the loop going, and the retry window reaches past the opening so a
    late recovery can still race. A credential rejection (``login_ok`` false)
    is a definitive answer and is returned untouched.
    """
    if deadline is None:
        deadline = login_retry_deadline(config, now_fn)
    attempt = 0
    failure = requests.exceptions.Timeout("Login retry deadline reached")
    while True:
        remaining = (deadline - now_fn()).total_seconds()
        if remaining <= 0:
            print(json.dumps({"login_ok": False,
                              "message": f"{type(failure).__name__}: {failure}"}), flush=True)
            raise failure
        attempt += 1
        started = time.perf_counter()
        try:
            with _login_request_budget(client.requests, remaining):
                client.get_login_status()
                _log_login_timing("login_page", started)
                started = time.perf_counter()
                # The page request may have consumed the whole window.
                if now_fn() >= deadline:
                    raise requests.exceptions.Timeout("Login retry deadline reached")
                login_ok, message = client.login(user["username"], user["password"])
        except requests.exceptions.RequestException as error:
            failure = error
        else:
            _log_login_timing("login", started)
            return login_ok, message
        delay = _retry_delay(attempt)
        remaining = (deadline - now_fn()).total_seconds()
        entry = {"progress": "login_retry", "attempt": attempt,
                 "error": type(failure).__name__, "detail": str(failure)[:200]}
        hops = _redirect_hops(failure)
        if hops:
            entry["redirects"] = hops
        print(json.dumps(entry, ensure_ascii=True), flush=True)
        if remaining <= 0:
            print(json.dumps({"login_ok": False,
                              "message": f"{type(failure).__name__}: {failure}"},
                             ensure_ascii=True), flush=True)
            raise failure
        sleep_fn(min(delay, remaining))
        if now_fn() >= deadline:
            continue
        session = session_factory()
        if fast_sprint:
            session.temporary_retry_attempts = 1
        trace_http_timings(session)
        old_session = client.requests
        client.requests = session
        close = getattr(old_session, "close", None)
        if close is not None:
            close()


def update_holidays(args, emit=emit_line):
    """``--update-holidays``: refresh ``holidays.json`` from the official arrangement."""
    year = dt.date.today().year
    years = [args.holiday_year] if args.holiday_year else [year, year + 1]
    results = holiday_update.fetch_all(years, timeout=10)
    for line in holiday_update.describe(results):
        emit(json.dumps({"holidays": "source", "detail": line}, ensure_ascii=True))
    path = holidays.default_path()
    summary = holiday_update.apply(path, results)
    emit(json.dumps({"holidays": "written" if summary["written"] else "unchanged",
                     "path": str(path), "years": summary["years"],
                     "pending": summary["pending"], "errors": summary["errors"]},
                    ensure_ascii=True))
    return 0 if not summary["errors"] else 1


def ensure_holiday_calendar(target_day, emit=emit_line):
    """Fill the target year once per run; a bad network never blocks the run."""
    path = holidays.default_path()
    try:
        summary = holiday_update.ensure_year(path, target_day.year, timeout=4)
    except Exception as error:
        emit(json.dumps({"warning": f"节假日表自动更新失败：{type(error).__name__}: {error}"},
                        ensure_ascii=True))
        return None
    if summary.get("written"):
        emit(json.dumps({"holidays": "updated", "year": target_day.year,
                         "pending": summary.get("pending"),
                         "sources": summary.get("sources")}, ensure_ascii=True))
    elif summary.get("errors"):
        emit(json.dumps({"warning": "节假日表更新失败：" + "；".join(summary["errors"])},
                        ensure_ascii=True))
    return summary


def main():
    install_log_stamps()
    parser = argparse.ArgumentParser()
    parser.add_argument("-u", "--user")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--account", type=int)
    parser.add_argument("--roomid")
    parser.add_argument("--seatid")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--ignore-weekday", action="store_true")
    parser.add_argument("--ignore-holiday", action="store_true")
    parser.add_argument("--today", action="store_true", help="Book today instead of tomorrow for a one-off run")
    parser.add_argument("--verify-only", action="store_true",
                        help="Only query and log each account's recorded reservations")
    parser.add_argument("--update-holidays", action="store_true",
                        help="Fetch the official holiday arrangement into holidays.json")
    parser.add_argument("--holiday-year", type=int,
                        help="Year to fetch with --update-holidays (default: this year and the next)")
    args = parser.parse_args()

    if args.update_holidays:
        return update_holidays(args)
    if not args.user:
        parser.error("-u/--user is required unless --update-holidays is used")

    with open(args.user, encoding="utf-8") as file:
        config = json.load(file)
    users = config["reserve"]
    if not users:
        raise ValueError("Configure at least one account")
    if args.account is not None and not 1 <= args.account <= len(users):
        raise ValueError("Account number is out of range")
    planned = [(index, user) for index, user in enumerate(users, start=1)
               if user.get("scheduleEnabled", True) and
               str(user.get("roomid", "")).isdecimal() and user.get("seatid")]
    ready = [(index, user) for index, user in planned
             if args.account is None or index == args.account]
    if not ready:
        raise ValueError("No account has a saved reservation plan")
    if len({user.get("username") for _, user in ready}) != len(ready):
        raise ValueError("Account usernames must be unique")
    target_day = dt.date.today() + dt.timedelta(days=0 if args.today else 1)
    if args.verify_only:
        # Re-runs the same check the scheduled runs do, without booking anything.
        for index, user in ready:
            verify_account_reservations(config, index, user, target_day)
        return 0
    if not args.check_only:
        # Never let a stale holidays.json silently stop skipping holidays.
        ensure_holiday_calendar(target_day)
    results = []
    outcomes = []
    lead = sprint_window(sprint_opening(config)) if not args.check_only and not args.today else None
    race = lead is not None and lead <= SPRINT_WINDOW_MAX
    # The nightly batch is spread over one scheduled task per account, so every
    # process marks itself: the post-run check waits until all accounts that
    # actually started are done, then reads the school's records for each one.
    scheduled = not args.check_only and not args.today
    if scheduled:
        for index, _user in ready:
            mark_scheduled_run(args.user, target_day, index, "started")
    attempted = False
    try:
        for index, user in ready:
            if len(users) > 1:
                print(json.dumps({"account": index, "username": user.get("username", "")}, ensure_ascii=True), flush=True)
            outcome = {}
            try:
                if (args.account is not None and not args.check_only and
                        config.get("autoCancelOtherOnSuccess") is True and len(users) == 2
                        and not (scheduled and any(fast_mode(account) and fast_sprint_order(account)
                                                   for account in users))
                        and not race):
                    with scheduled_account_guard(args.user, target_day, user["username"]) as (other_won, mark_success):
                        if other_won:
                            print(json.dumps({"date": str(target_day), "skipped": "other account succeeded"}), flush=True)
                            outcome["skipped"] = "other account succeeded"
                            results.append(0)
                        else:
                            results.append(run_account(args, config, user, on_success=mark_success,
                                                       outcome=outcome))
                else:
                    results.append(run_account(args, config, user, outcome=outcome))
            except Exception as error:
                print(json.dumps({"account": index, "error": type(error).__name__,
                                  "detail": str(error), "status": "failed"}, ensure_ascii=True), flush=True)
                results.append(1)
            attempted = attempted or bool(outcome.get("attempted"))
            outcomes.append(outcome)
    finally:
        if scheduled:
            for index, _user in ready:
                mark_scheduled_run(args.user, target_day, index, "finished")
    if scheduled and attempted:
        # No fixed "give up" delay: keep waiting until every started account is
        # really done, which is what "check after all accounts finished" means.
        # The deadline only shields this task from its own execution limit.
        remaining = max(60.0, WAIT_DEADLINE - (time.monotonic() - PROCESS_STARTED))
        pending = wait_for_scheduled_runs(args.user, target_day,
                                          [index for index, _user in planned],
                                          wait_seconds=remaining)
        if pending:
            print(json.dumps({"verify": "wait_timeout", "pending": pending,
                              "waited_seconds": round(remaining, 1),
                              "checked_accounts": [index for index, _user in ready]},
                             ensure_ascii=True), flush=True)
        checks = []
        for index, user in ready:
            checks.append((index, verify_account_reservations(config, index, user, target_day)))
        # The school's own record list is the only authoritative result: a submit
        # that timed out can have landed, so the earlier per-submit status line may
        # say "failed" while the booking is actually complete.  Re-state the final
        # outcome (and the process exit code) from this check so the log, the log
        # viewer and the Windows task result all agree.
        for position, (index, event) in enumerate(checks):
            outcome = outcomes[position] if position < len(outcomes) else {}
            if outcome.get("skipped"):
                continue
            state = (event or {}).get("verified")
            if state not in ("complete", "partial", "none"):
                continue
            if state == "complete":
                status, code = "complete", 0
            elif state == "partial":
                status, code = "partial_success", 1
            else:
                status, code = "failed", 1
            if position < len(results):
                results[position] = code
            print(json.dumps({"status": status,
                              "date": str(target_day),
                              "target": (event or {}).get("target"),
                              "missing": (event or {}).get("missing") or [],
                              "account": index,
                              "verified": True,
                              "source": "学习通预约记录核对"},
                             ensure_ascii=True), flush=True)
    return int(any(results))


def run_account(args, config, user, on_success=None, outcome=None):
    """Reserve one account's window.

    ``outcome`` is filled in for the caller: ``attempted`` becomes True once a
    login succeeded (so the post-run check knows a booking was actually tried)
    and ``skipped`` names the reason when nothing was submitted.
    """
    notes = outcome if outcome is not None else {}
    sprint_order = fast_sprint_order(user)
    overrides = {key: value for key in ("roomid", "seatid", "start", "end")
                 if (value := getattr(args, key)) is not None}
    today = dt.date.today()
    target_day = today + dt.timedelta(days=0 if args.today else 1)
    plans = reservation_plans(user, overrides, target_day.strftime("%A"))
    evening_first = user.get(CLASSIC_EVENING_FIRST_KEY) is True
    skip_holidays = user.get("skipHolidays", config.get("skipHolidays", True))
    if skip_holidays is None:
        skip_holidays = True
    holiday_calendar = holidays.calendar()
    decision = adjustment_decision({"adjustments": user.get("adjustments", config.get("adjustments"))}, target_day)
    adjustment = holiday_calendar.adjustment(target_day)
    if args.check_only:
        fast = fast_mode(user)
        target_start = plans[0]["segments"][0][0]
        target_end = plans[0]["segments"][-1][1]
        attempt_order = []
        for plan in plans:
            # Mirror the real run: every plan is clamped to the primary window, so
            # backups cannot preview (or submit) slots outside it.
            window_start = max(time_minutes(target_start), time_minutes(plan["segments"][0][0]))
            window_end = min(time_minutes(target_end), time_minutes(plan["segments"][-1][1]))
            if window_start >= window_end:
                continue
            start_text = f"{window_start // 60:02d}:{window_start % 60:02d}"
            end_text = f"{window_end // 60:02d}:{window_end % 60:02d}"
            segments = (fast_ordered_segments(start_text, end_text, [],
                                               config.get("fastPriorityStart"), sprint_order)
                        if fast else
                        ordered_uncovered_segments(start_text, end_text, [],
                                                   evening_first and plan["roomid"] == CLASSIC_ROOM_ID))
            attempt_order.append({"plan": plan["plan"], "segments": segments})
        # The preview must mirror the real run: since 2026-12-07 the fill also runs
        # for sprint accounts, so ``sprint_order`` no longer suppresses it.
        gap_fill = gap_fill_deadline(user, config)
        print(json.dumps({"plans": plans, "targetDate": str(target_day),
                          "weekday": target_day.strftime("%A"),
                          "attemptOrder": attempt_order,
                          "sprint": "fast" if fast else "preheated",
                          "fastSprintOrder": sprint_order if fast else None,
                          "concurrentSprint": bool(concurrent_sprint(user)),
                          "lateVerifyUntil": "22:10" if fast and sprint_order else None,
                          "submitTimeout": submit_timeouts(user)[0],
                          "verifyTimeout": submit_timeouts(user)[1],
                          "gapFillUntil": gap_fill.strftime("%H:%M") if gap_fill else None,
                          "holiday": holiday_calendar.name(target_day),
                          "adjustment": adjustment,
                          "decision": decision,
                          "skipHolidays": bool(skip_holidays)}, ensure_ascii=True))
        if holiday_calendar.error:
            print(json.dumps({"warning": holiday_calendar.error}, ensure_ascii=True),
                  file=sys.stderr, flush=True)
        return 0

    if not args.ignore_weekday and today.strftime("%A") not in user["daysofweek"]:
        print(json.dumps({"date": str(today), "skipped": "weekday not configured"}))
        notes["skipped"] = "weekday not configured"
        return 0

    if holiday_calendar.error:
        print(json.dumps({"warning": holiday_calendar.error}, ensure_ascii=True),
              file=sys.stderr, flush=True)
    elif not holiday_calendar.covers(target_day):
        print(json.dumps({"warning": f"holidays.json has no {target_day.year} entries; "
                                     "update it to skip statutory holidays"}, ensure_ascii=True),
              file=sys.stderr, flush=True)
    pending_break = holiday_calendar.pending_for(target_day)
    if pending_break:
        # The arrangement is published, but its legal days are not known yet: never
        # guess, just make the gap visible so the user can decide for that date.
        print(json.dumps({"warning": f"{target_day} 在{pending_break}放假区间内，法定节假日日期尚未确认"
                                     "（等待数据源更新），本次不会自动跳过"}, ensure_ascii=True),
              file=sys.stderr, flush=True)
    holiday = holiday_calendar.name(target_day)
    if decision == "skip":
        print(json.dumps({"date": str(target_day), "skipped": "user decision",
                          "holiday": holiday,
                          "adjustment": (adjustment or {}).get("name")}, ensure_ascii=True))
        notes["skipped"] = "user decision"
        return 0
    if holiday and decision != "reserve" and skip_holidays and not args.ignore_holiday:
        print(json.dumps({"date": str(target_day), "skipped": "statutory holiday",
                          "holiday": holiday}, ensure_ascii=True))
        notes["skipped"] = "statutory holiday"
        return 0
    if adjustment and decision is None:
        print(json.dumps({"warning": f"{target_day} is an adjusted {adjustment['kind']} "
                                     f"({adjustment['name']}); no decision saved, "
                                     "reserving by default"}, ensure_ascii=True),
              file=sys.stderr, flush=True)

    client = reserve(
        sleep_time=0.2,
        max_attempt=2,
        enable_slider=True,
        reserve_next_day=not args.today,
    )
    # Account 1 opts into the fast sprint: one fresh token per chunk, fired right
    # after the opening; other accounts keep the legacy preheated-token flow.
    fast_sprint = fast_mode(user) and client.reserve_next_day
    if concurrent_sprint(user) and not fast_sprint:
        print(json.dumps({"warning": "concurrentSprint 需要 fastSprint 才会生效，"
                                     "本账号未启用 fastSprint"},
                         ensure_ascii=True), file=sys.stderr, flush=True)
    if fast_sprint:
        # One submit carries one single-use token: an internal retry only burns
        # seconds and comes back as "页面停留过久(302)". Set the cap *before* the
        # tracer wraps the session, so even the first submit is capped.
        client.requests.temporary_retry_attempts = 1
    trace_http_timings(client.requests)
    set_log_phase("login")
    print(json.dumps({"progress": "logging_in", "date": str(target_day)}, ensure_ascii=True), flush=True)
    login_ok, message = login_with_retry(client, user, config, fast_sprint)
    if not login_ok:
        print(json.dumps({"login_ok": False, "message": message}, ensure_ascii=True))
        return 1

    notes["attempted"] = True
    client.requests.headers.update({"Host": "office.chaoxing.com"})
    import scheduled_provenance as provenance
    provenance_before = None
    provenance_attempts = []
    fid = None
    if not args.today:
        try:
            fid = (reservation_fid_enc(client, plans[0]["roomid"], target_day)
                   or user.get("deptIdEnc") or config.get("deptIdEnc"))
            provenance_before = current_reservations(client, fid, timeout=10)
        except Exception:
            pass
    original_post = client.requests.post
    submit_response = None

    def capture_submit(*args, **kwargs):
        nonlocal submit_response
        url = kwargs.get("url") or (args[0] if args else "")
        is_submit = "/seat/submit" in url
        params = kwargs.get("params")
        attempt = ({key: params.get(key) for key in
                    ("roomId", "seatNum", "day", "startTime", "endTime")}
                   if is_submit and isinstance(params, dict) else None)
        try:
            response = original_post(*args, **kwargs)
        except requests.exceptions.Timeout:
            if attempt is not None:
                provenance_attempts.append(attempt)
            raise
        if is_submit:
            submit_response = response
            try:
                payload = response.json()
            except (ValueError, AttributeError):
                payload = {}
            # A success *or* "already held" answer both mean the record list will
            # show this chunk, so the submit counts as evidence.  Waiting for
            # ``success`` alone dropped every submit that the transport retried
            # internally and then answered "already held": on 2026-12-07 that
            # submit created record 205130267 on seat 149, provenance stayed
            # empty, and the 22:30 transfer skipped.  A plain rejection (seat
            # taken, window not open) must still record nothing, or the transfer
            # could claim a record this run did not create.
            if attempt is not None and (payload.get("success") is True
                                        or seat_held_message(str(payload.get("msg") or ""))):
                provenance_attempts.append(attempt)
        return response

    client.requests.post = capture_submit
    target_start = plans[0]["segments"][0][0]
    target_end = plans[0]["segments"][-1][1]
    covered = None
    # Align the sprint to the school server's own clock.  The local clock is
    # free-running (w32time is off) and can drift ahead, which makes an
    # uncorrected sprint fire before the room actually opens.
    clock_offset()
    if fast_sprint:
        submit_timeout, verify_timeout = submit_timeouts(user)
        covered = fast_race(client, config, plans, target_start, target_end, target_day,
                            on_success=on_success, submit_timeout=submit_timeout,
                            verify_timeout=verify_timeout,
                            gap_fill_until=gap_fill_deadline(user, config),
                            sprint_order=sprint_order,
                            concurrent=concurrent_sprint(user))
    if covered is None:
        covered = []
        held_unavailable = []
        prepared = None
        if client.reserve_next_day:
            prepared = prepare_sprint(client, plans, evening_first, target_start,
                                      target_end, config)
            if prepared is None:
                opening = sprint_opening(config)
                lead = sprint_window(opening)
                if lead is not None and lead <= SPRINT_WINDOW_MAX:
                    time.sleep(lead + SPRINT_FIRE_AFTER)
                elif lead is not None:
                    print(json.dumps({"warning": f"本次运行比开放时间早 {lead / 60:.0f} 分钟，"
                                                 "超出抢点预热范围；请把定时预约时间改到开放时间附近"}, 
                                      ensure_ascii=True), file=sys.stderr, flush=True)
        for plan in plans:
            window_start = max(time_minutes(target_start), time_minutes(plan["segments"][0][0]))
            window_end = min(time_minutes(target_end), time_minutes(plan["segments"][-1][1]))
            if window_start >= window_end:
                continue
            start_text = f"{window_start // 60:02d}:{window_start % 60:02d}"
            end_text = f"{window_end // 60:02d}:{window_end % 60:02d}"
            for start, end in ordered_uncovered_segments(
                    start_text, end_text, covered,
                    evening_first and plan["roomid"] == CLASSIC_ROOM_ID):
                if any(spans_overlap([start, end], chunk) for chunk in held_unavailable):
                    continue
                print(json.dumps({"progress": "submitting", "plan_number": plan["plan"],
                                  "time": [start, end], "roomid": plan["roomid"]}, ensure_ascii=True), flush=True)
                use_prepared = (prepared is not None and not prepared["used"]
                                and plan["plan"] == 1
                                and [start, end] == [prepared["start"], prepared["end"]]
                                and str(plan["roomid"]) == str(prepared["roomid"])
                                and str(plan["seatid"][0]) == str(prepared["seat"]))
                client.max_attempt = 2
                submit_response = None
                client.submit_attempts = []
                started = time.perf_counter()
                try:
                    success = client.submit([start, end], plan["roomid"], plan["seatid"], False,
                                            prepared if use_prepared else None)
                    response = submit_response.json() if submit_response is not None else {}
                    record = (response.get("data") or {}).get("seatReserve") or {}
                    message = response.get("msg", "")
                    result = {
                        "date": str(target_day),
                        "plan": plan["plan"],
                        "time": [start, end],
                        "roomid": plan["roomid"],
                        "seatid": plan["seatid"],
                        "success": bool(success),
                        "message": message,
                        "reason": "seat_taken" if not success and seat_taken_message(message) else None,
                        "reservation_id": record.get("id"),
                    }
                except Exception as error:
                    result = {
                        "date": str(target_day),
                        "plan": plan["plan"],
                        "time": [start, end],
                        "roomid": plan["roomid"],
                        "seatid": plan["seatid"],
                        "success": False,
                        "error": type(error).__name__,
                    }
                    # A timeout may still be processed server-side, so never report
                    # it as a plain failure; a dropped connection never arrived.
                    if isinstance(error, requests.exceptions.Timeout):
                        result["outcome"] = "unknown"
                        result["message"] = "提交超时，结果未确认（可能已在服务端生效，请核对预约记录）"
                    elif isinstance(error, requests.exceptions.ConnectionError):
                        result["message"] = "网络中断，提交未送达（请检查网络或代理设置）"
                if not result["success"] and result.get("reason") is None and \
                        seat_held_message(result.get("message", "")):
                    result["reason"] = "already_held"
                if getattr(client, "submit_attempts", None):
                    result["attempts"] = list(client.submit_attempts)
                result["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
                print(json.dumps(result, ensure_ascii=True), flush=True)
                if result["success"]:
                    if on_success is not None:
                        on_success()
                    covered.append((time_minutes(start), time_minutes(end)))
                elif result.get("reason") == "already_held":
                    # Same rule as the sprint: the record list has to show the
                    # booking, otherwise the slot stays missing and the next plan
                    # (backup seat) gets its chance.
                    fid_enc = fid or reservation_fid_enc(client, plan["roomid"], target_day)
                    held_now = current_reservations(client, fid_enc, timeout=10)
                    if held_now is not None and not chunk_landed([start, end], target_day,
                                                                 held_now):
                        print(json.dumps({"verify": "held_unconfirmed",
                                          "time": [start, end],
                                          "seatid": [str(plan["seatid"][0])]},
                                         ensure_ascii=True), flush=True)
                    elif held_now is not None:
                        if on_success is not None:
                            on_success()
                        covered.append((time_minutes(start), time_minutes(end)))
                    else:
                        print(json.dumps({"verify": "held_unavailable",
                                          "time": [start, end]}, ensure_ascii=True), flush=True)
                        held_unavailable.append([start, end])
    if not args.today:
        try:
            after = current_reservations(client, fid, timeout=10) if provenance_before is not None else None
            with exclusive_file_lock(Path(args.user).with_name("scheduled-provenance.lock")):
                provenance.save(args.user, user["username"], target_day,
                                provenance_before, provenance_attempts, after)
        except Exception as error:
            print(json.dumps({"warning": "定时预约来源凭据写入失败，转预约将跳过无法核对的记录",
                              "error": type(error).__name__}, ensure_ascii=True), flush=True)
    missing = uncovered_segments(target_start, target_end, covered)
    if not missing:
        print(json.dumps({"status": "complete", "target": [target_start, target_end]}), flush=True)
        return 0
    print(json.dumps({"status": "partial_success" if covered else "failed",
                      "target": [target_start, target_end], "missing": missing}), flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
