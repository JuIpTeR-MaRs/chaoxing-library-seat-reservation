"""Move the source account's next-day reservations over to the target account.

The nightly scheduled runs book the next day separately for every account.  This
extra step then redistributes the source account's reservations to the target at
the configured time (default 22:30) by cancelling the source records and
re-booking the same room, seat and time slot with the target.  ``from``/``to`` are
1-based account numbers chosen in the GUI (default 2 -> 1).  The school merges
neighbouring submissions into one record, so a record is split back into at most
four-hour chunks before it is re-submitted.

The decision always uses the school's own reservation list (``curReserves``),
never the per-submit return values:

* the target already covers the window as one record -> cancel the source
  records only;
* the target covers the window but only as several fragment records (often on
  different seats) while the source holds one record for the whole window ->
  cancel the target's fragments first, then move the source record to the target
  so the target ends up with one contiguous record;
* the source covers the window but the target does not -> cancel the target's
  partial records, then move every source record to the target;
* the source covers only part of the target's missing slots -> cancel those
  source records and book the overlapping part to the target (``fill_gaps``);
* the source does not cover the window -> cancel what the target already holds
  (it can only become a no-show), otherwise do nothing.

A chunk the target fails to re-book is written back to the source right away
(``restored``) as a crash guard.  After the move the source account is emptied
(``cleanup``): a record left on a buffer account is never checked in, and the
school counts every miss as a no-show -- three restored leftovers in one week
reached the weekly violation cap on 2026-12-05 and blocked the account from
booking.  The final result is verified again and reported as ``complete`` or
``partial``.
"""

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

import scheduled_provenance as provenance
from reservation_records import cancel_reservation
from reserve_segments import (
    LOCAL_TZ,
    _record_span as record_span,
    _solve_captcha as solve_captcha,
    chunk_landed,
    current_reservations,
    emit_line,
    exclusive_file_lock,
    install_log_stamps,
    login_with_retry,
    seat_page_token,
    set_log_phase,
    trace_http_timings,
    reservation_fid_enc,
    reservation_plans,
    submit_chunk,
    time_minutes,
    uncovered_segments,
    wait_for_scheduled_runs,
)
from utils import reserve

TRANSFER_KEY = "transferToAccount"
TRANSFER_STATE = "seat-transfer-state.json"
TRANSFER_LOCK = "seat-transfer.lock"
DEFAULT_AT = "22:30"
TRANSFER_TASK_LIMIT = 20 * 60.0
TRANSFER_WAIT_DEADLINE = TRANSFER_TASK_LIMIT - 2 * 60.0
# Never start cancelling when a wait ate most of the task's own time limit: a
# kill in the middle of "cancel -> rebook" would leave the seat without owner.
MIN_TRANSFER_BUDGET = 3 * 60.0
PROCESS_STARTED = time.monotonic()
# Same budget as the post-run retries: the school can take 13-19s to answer a
# submit, and an 8s cut-off only produced "unknown" outcomes (2026-11-27).
SUBMIT_TIMEOUT = 20.0
MAX_SUBMIT_ATTEMPTS = 3
RETRY_BACKOFF = 1.5
READ_TIMEOUT = 10.0


class TransferUnavailable(RuntimeError):
    """The reservation state cannot be trusted (login or query failed)."""


def _hhmm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _span_text(span):
    return [_hhmm(span[0]), _hhmm(span[1])]


def _parse_at(value):
    text = str(value or "").strip()
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", text):
        raise ValueError(f"{TRANSFER_KEY}.at 需要 HH:MM 时间")
    return text


def transfer_settings(config):
    """Read and normalize the shared ``transferToAccount`` setting.

    ``from``/``to`` are 1-based account numbers so they match the GUI and the
    log files.  A missing setting means "disabled", which keeps old configs
    working unchanged.
    """
    raw = config.get(TRANSFER_KEY)
    if raw is None:
        return {"enabled": False, "from": 2, "to": 1, "at": DEFAULT_AT}
    if not isinstance(raw, dict):
        raise ValueError(f"{TRANSFER_KEY} 必须是对象")
    enabled = raw.get("enabled") is True
    try:
        source = int(raw.get("from", 2))
        target = int(raw.get("to", 1))
    except (TypeError, ValueError):
        raise ValueError(f"{TRANSFER_KEY} 的 from/to 必须是账号序号") from None
    at = _parse_at(raw.get("at", DEFAULT_AT))
    users = config.get("reserve") or []
    if enabled:
        if len(users) < 2:
            raise ValueError("转预约需要至少两个账号")
        for number in (source, target):
            if not 1 <= number <= len(users):
                raise ValueError(f"{TRANSFER_KEY} 的账号序号超出范围")
        if source == target:
            raise ValueError(f"{TRANSFER_KEY} 的 from 和 to 不能是同一个账号")
    settings = {"enabled": enabled, "from": source, "to": target, "at": at}
    if raw.get("fillGapsOnly") is True:
        settings["fillGapsOnly"] = True
    if raw.get("consolidateOnSuccess") is True:
        settings["consolidateOnSuccess"] = True
    return settings


def usable_records(records, target_day):
    """The account's still-pending records for *target_day*, sorted by start.

    ``status`` 0 is "待履约"; cancelled or finished records of other days are
    ignored.  A record ending after midnight is clipped to the day by
    ``record_span``.
    """
    parsed = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        try:
            status = int(record.get("status"))
        except (TypeError, ValueError):
            continue
        if status != 0:
            continue
        span = record_span(record, target_day)
        if span is None:
            continue
        parsed.append({
            "raw": record,
            "id": record.get("id"),
            "span": span,
            "roomid": str(record.get("roomId") or "").strip(),
            "seat": str(record.get("seatNum") or "").strip(),
            "status": status,
        })
    return sorted(parsed, key=lambda item: (item["span"], str(item["id"])))


def window_missing(window, records):
    """Chunks of *window* that *records* do not fully cover."""
    return uncovered_segments(window[0], window[1], [item["span"] for item in records])


def overlaps_window(record, window):
    begin, finish = record["span"]
    return begin < time_minutes(window[1]) and time_minutes(window[0]) < finish


def plan_window(user, target_day):
    """The account's primary next-day window as (start, end) HH:MM strings."""
    plan = reservation_plans(user, {}, target_day.strftime("%A"))[0]
    return [plan["segments"][0][0], plan["segments"][-1][1]]


def _login_client(username, password, target_day):
    tomorrow = dt.date.today() + dt.timedelta(days=1)
    client = reserve(sleep_time=0.2, max_attempt=2, enable_slider=True,
                     reserve_next_day=(target_day == tomorrow))
    trace_http_timings(client.requests)
    logged_in, message = login_with_retry(
        client, {"username": username, "password": password}, {},
        deadline=dt.datetime.now() + dt.timedelta(seconds=30))
    if not logged_in:
        raise TransferUnavailable(f"登录失败：{message or '未知原因'}")
    client.requests.headers.update({"Host": "office.chaoxing.com"})
    return client


def _read_records(client, user, config, target_day, timeout=READ_TIMEOUT):
    """The school's reservation list for *target_day*, or None when unreadable."""
    try:
        roomid = reservation_plans(user, {}, target_day.strftime("%A"))[0]["roomid"]
        fid_enc = (reservation_fid_enc(client, roomid, target_day)
                   or user.get("deptIdEnc") or config.get("deptIdEnc"))
        return current_reservations(client, fid_enc, timeout=timeout)
    except Exception:
        return None


def classify_records(usable, window):
    """Coverage report for one account's pending records."""
    missing = window_missing(window, usable)
    return {"usable": usable, "missing": missing,
            "verified": "complete" if not missing else ("partial" if usable else "none"),
            "coverage": [item["span"] for item in usable]}


def _verify_day(client, user, config, target_day, window):
    """Read and classify one account's coverage of *window*."""
    records = _read_records(client, user, config, target_day)
    if records is None:
        return None
    return classify_records(usable_records(records, target_day), window)


def _cancel(client, record, account, emit):
    """Cancel one record; the school may refuse a started or stale one."""
    event = {"account": account, "id": record["id"], "time": _span_text(record["span"]),
             "seat": record["seat"], "room": record["roomid"]}
    try:
        cancel_reservation(client, record["id"])
    except Exception as error:
        emit(json.dumps({"transfer": "cancel_failed", **event,
                         "error": type(error).__name__, "message": str(error)[:200]},
                        ensure_ascii=True))
        return False
    emit(json.dumps({"transfer": "cancelled", **event}, ensure_ascii=True))
    return True


def _chunk_held(client, user, config, target_day, chunk):
    """True/False/None: does the school's record list already cover *chunk*?

    ``None`` means the read failed, which must never be treated as "free".
    """
    records = _read_records(client, user, config, target_day)
    if records is None:
        return None
    return chunk_landed(chunk, target_day, records)


def _prefetch_token(client, record, chunks):
    """Fetch the first chunk's seat-page token before a cancel.

    2026-12-02 cancelled seat 145's record and only then solved the captcha and
    fetched the page: the seat sat unheld for 17.6s.  Any failure here just means
    the token is fetched the normal way later.
    """
    if not chunks:
        return None
    try:
        token, value = seat_page_token(client, record["roomid"], record["seat"])
    except Exception:
        return None
    return (token, value) if token and value else None


def _warm_captcha(client, captcha_box):
    """Solve the slider once before the cancel so only the submit is left to do."""
    if not client.enable_slider or captcha_box.get("value"):
        return
    try:
        captcha_box["value"] = solve_captcha(client)
    except Exception:
        captcha_box["value"] = ""


def _book_chunk(client, chunk, roomid, seat, captcha_box, verify=None, prepared=None,
                emit=None, stop_on_unknown=False):
    """Submit one chunk with a fresh page token, retrying a few times.

    The seat may need a moment to become free after account 2's cancellation,
    and a timed-out submit may still land server-side.  The authoritative answer
    is the final reservation read, not this return value.  ``verify`` turns an
    "already held" reply into a fact-checked result: a held reply without the
    matching record is a false negative (2026-11-27 booked 10:00-14:00 and was
    told it was already held), so the chunk is retried instead of given up.
    """
    result = {"success": False, "reason": None, "message": "", "outcome": "rejected"}
    for attempt in range(MAX_SUBMIT_ATTEMPTS):
        captcha = captcha_box.get("value")
        if client.enable_slider and not captcha:
            captcha = solve_captcha(client)
            captcha_box["value"] = captcha
        kwargs = {"timeout": SUBMIT_TIMEOUT}
        if prepared and attempt == 0:
            kwargs["prepared_token"] = prepared
        try:
            result = submit_chunk(client, chunk, roomid, seat, captcha or "",
                                  **kwargs)
        except Exception as error:
            result = {"success": False, "reason": None, "outcome": "unknown",
                      "message": type(error).__name__}
        if result.get("success"):
            return result
        if stop_on_unknown and result.get("outcome") == "unknown":
            return result
        if result.get("reason") == "already_held":
            held = verify(chunk) if verify is not None else None
            if held is None or held:
                if held:
                    result.update(success=True, outcome="confirmed",
                                  message="已有预约，核对记录确认已生效")
                return result
            # The record list says the slot is still free: keep trying, with a
            # fresh token, instead of handing the slot back on a false reply.
            if emit is not None:
                emit(json.dumps({"transfer": "held_unconfirmed",
                                 "time": list(chunk), "seat": str(seat)},
                                ensure_ascii=True))
            result.update(reason=None, outcome="rejected",
                          message="已有预约但记录未查到，重试该时段")
            prepared = None
            captcha_box["value"] = ""
            if attempt + 1 >= MAX_SUBMIT_ATTEMPTS:
                return result
            time.sleep(RETRY_BACKOFF * (attempt + 1))
            continue
        if "验证" in str(result.get("message") or ""):
            captcha_box["value"] = ""
        if attempt + 1 < MAX_SUBMIT_ATTEMPTS:
            time.sleep(RETRY_BACKOFF * (attempt + 1))
    return result


def _book_chunks(client, record, chunks, captcha_box, account, emit,
                 verify=None, prepared=None, stop_on_unknown=False):
    prepared = prepared or {}
    booked = []
    for chunk in chunks:
        result = _book_chunk(client, chunk, record["roomid"], record["seat"],
                             captcha_box, verify=verify, emit=emit,
                             stop_on_unknown=stop_on_unknown,
                             prepared=prepared.get((chunk[0], chunk[1])))
        event = {"transfer": "booked", "account": account, "time": list(chunk),
                 "seat": record["seat"], "room": record["roomid"],
                 "success": bool(result.get("success")),
                 "reason": result.get("reason"),
                 "message": result.get("message", "")}
        if result.get("outcome") == "unknown":
            event["outcome"] = "unknown"
        if result.get("token_source"):
            event["token_source"] = result["token_source"]
        if result.get("error"):
            event["error"] = result["error"]
        emit(json.dumps(event, ensure_ascii=True))
        booked.append(event)
    return booked


def _record_chunks(record, covered=()):
    """Split one reserved span into re-submittable gaps of at most four hours."""
    start, finish = _span_text(record["span"])
    return uncovered_segments(start, finish, list(covered))


def _outside_chunks(record, window):
    """The parts of *record* outside *window* (the school cancels a record whole)."""
    start, finish = _span_text(record["span"])
    bounds = [(time_minutes(window[0]), time_minutes(window[1]))]
    return uncovered_segments(start, finish, bounds)


def _outside_spans(record, window):
    return [(time_minutes(chunk[0]), time_minutes(chunk[1]))
            for chunk in _outside_chunks(record, window)]


def _inside_chunks(record, window):
    """The chunks of *record* that fall inside the transfer window."""
    start = max(record["span"][0], time_minutes(window[0]))
    finish = min(record["span"][1], time_minutes(window[1]))
    if finish <= start:
        return []
    return uncovered_segments(_hhmm(start), _hhmm(finish), [])


def _gap_inside_chunks(record, gaps):
    """The parts of *record* that overlap any target gap, as HH:MM chunks.

    *gaps* is the target account's missing list, each entry an ``[HH:MM, HH:MM]``
    pair.  The (merged) overlap of the record with those gaps is split back into
    at-most-four-hour chunks ready for re-submission.
    """
    begin, finish = record["span"]
    overlaps = []
    for gap in gaps or []:
        start = max(begin, time_minutes(gap[0]))
        end = min(finish, time_minutes(gap[1]))
        if end > start:
            overlaps.append((start, end))
    return _merge_split(overlaps)


def _merge_split(spans):
    """Merge overlapping minute spans and split them into <=4h HH:MM chunks."""
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    chunks = []
    for start, end in merged:
        chunks.extend(uncovered_segments(_hhmm(start), _hhmm(end), []))
    return chunks


def _gap_outside_chunks(record, gaps):
    """The parts of *record* not overlapping any target gap, as HH:MM chunks."""
    start, finish = _span_text(record["span"])
    bounds = [(time_minutes(gap[0]), time_minutes(gap[1])) for gap in gaps or []]
    return uncovered_segments(start, finish, bounds)


def _gap_outside_spans(record, gaps):
    return [(time_minutes(chunk[0]), time_minutes(chunk[1]))
            for chunk in _gap_outside_chunks(record, gaps)]


def _fillable_records(source_state, target_state):
    """Source records that overlap at least one of the target's missing slots."""
    gaps = target_state.get("missing") or []
    return [record for record in source_state["usable"]
            if _gap_inside_chunks(record, gaps)]


def _ordered_fill_records(source_state, target_state):
    return sorted(_fillable_records(source_state, target_state),
                  key=lambda record: bool(_gap_outside_chunks(record, target_state["missing"])))


def _confirmed_spans(chunks, events):
    """Spans the school already confirmed (or reported as already held)."""
    spans = []
    for chunk, event in zip(chunks, events):
        if event["success"] or event.get("reason") == "already_held":
            spans.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
    return spans


def _definite_failure(event):
    """True when a submit certainly did not land (timeouts stay unknown)."""
    return (not event["success"]
            and event.get("reason") != "already_held"
            and event.get("outcome") != "unknown")


def _verify_retry(client, user, config, target_day, window, attempts=3,
                  sleep_fn=time.sleep):
    """Read the reservation list, retrying a few times when the query fails."""
    state = None
    for attempt in range(attempts):
        state = _verify_day(client, user, config, target_day, window)
        if state is not None:
            return state
        if attempt + 1 < attempts:
            sleep_fn(1.0)
    return None


def _read_state(config_path):
    try:
        payload = json.loads(Path(config_path).with_name(TRANSFER_STATE)
                             .read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_state(config_path, payload):
    state_path = Path(config_path).with_name(TRANSFER_STATE)
    temp_path = state_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
    os.replace(temp_path, state_path)


def _base_result(settings, target_day, window):
    return {
        "transfer": "result", "date": str(target_day),
        "at": dt.datetime.now(LOCAL_TZ).strftime("%H:%M:%S"),
        "mode": "none", "result": "skipped", "message": "",
        "window": list(window or []),
        "from": settings["from"], "to": settings["to"],
        "source": {"index": settings["from"], "verified": "unavailable",
                   "remaining": [], "coverage": [], "records": []},
        "target": {"index": settings["to"], "verified": "unavailable",
                   "missing": [], "coverage": [], "records": []},
        "cancelled": [], "booked": [], "restored": [], "wait_timeout": None,
    }


def _fill_account(result, key, state):
    if state is None:
        result[key].update(verified="unavailable", coverage=[], records=[],
                           remaining=[], missing=[])
        return
    result[key]["verified"] = state["verified"]
    result[key]["coverage"] = [_span_text(span) for span in state["coverage"]]
    result[key]["records"] = [
        {"time": _span_text(item["span"]), "seat": item["seat"],
         "room": item["roomid"], "id": item["id"],
         "status": item.get("status")}
        for item in state["usable"]]
    if key == "source":
        result[key]["remaining"] = [list(chunk) for chunk in state["missing"]]
    else:
        result[key]["missing"] = [list(chunk) for chunk in state["missing"]]


def _fill_combined_missing(result, source, target):
    result["combined_missing"] = None
    if source is not None and target is not None:
        result["combined_missing"] = uncovered_segments(
            *result["window"], source["coverage"] + target["coverage"])


def _source_fully_covered(source_state, target_state):
    """True when account 1 already holds every span account 2 holds.

    Such a source record cannot fill anything (it is redundant), so cancelling it
    loses no coverage -- it would only become a no-show.
    """
    coverage = sorted(target_state["coverage"])
    for begin, finish in source_state["coverage"]:
        cursor = begin
        for start, end in coverage:
            if start <= cursor < end:
                cursor = max(cursor, end)
        if cursor < finish:
            return False
    return bool(source_state["coverage"])


def _window_records(state, window):
    """The records of one account that overlap the transfer window."""
    return [record for record in state["usable"] if overlaps_window(record, window)]


def _full_window_record(state, window):
    """The account's single record that covers the whole window, or None."""
    records = _window_records(state, window)
    if len(records) != 1:
        return None
    record = records[0]
    if record["span"][0] > time_minutes(window[0]) or \
            record["span"][1] < time_minutes(window[1]):
        return None
    return record


def _prefers_consolidation(source_state, target_state, window):
    """True when account 1 is complete but split, account 2 holds one full record.

    This is the shape seen on 2026-11-29: account 1 covered the window with two
    fragment records on different seats (10:00-14:00 on 155, 14:00-21:00 on 144)
    while account 2 held one 10:00-21:00 record.  Keeping account 1's fragments
    and only releasing account 2 leaves account 1 split across seats, so prefer
    cancelling the fragments and moving account 2's single record over.
    """
    if target_state["verified"] != "complete":
        return False
    if len(_window_records(target_state, window)) < 2:
        return False
    return _full_window_record(source_state, window) is not None


def _decide(source_state, target_state, window):
    """Pick the action from the two verified coverage reports."""
    if target_state["verified"] == "complete":
        if _prefers_consolidation(source_state, target_state, window):
            return "transfer"
        return "cancel_source"
    if source_state["verified"] == "complete":
        return "transfer"
    if _fillable_records(source_state, target_state):
        return "fill_gaps"
    return "none"


def _record_event(account, record):
    return {"account": account, "id": record["id"],
            "time": _span_text(record["span"]), "seat": record["seat"],
            "room": record["roomid"]}


def _scheduled_records(records, evidence, user, target_day):
    return [record for record in records
            if provenance.eligible(evidence, user["username"], target_day, record["raw"])]


def _cancel_source_leftovers(source_client, source_user, config, target_day, settings,
                             result, emit, evidence):
    """Sweep scheduled records while keeping all usable records in the account summary."""
    def read_leftovers():
        records = _read_records(source_client, source_user, config, target_day)
        return None if records is None else usable_records(records, target_day)

    leftovers = read_leftovers()
    if leftovers is None:
        emit(json.dumps({"transfer": "cleanup_unavailable", "account": settings["from"]},
                        ensure_ascii=True))
        return {"cancelled": [], "failed": [], "remaining": None, "state": None}
    cancelled, failed, seen = [], [], set()
    for _pass in range(2):
        for record in _scheduled_records(leftovers, evidence, source_user, target_day):
            key = str(record["id"])
            if key in seen:
                continue
            seen.add(key)
            event = _record_event(settings["from"], record)
            if _cancel(source_client, record, settings["from"], emit):
                cancelled.append(event)
                result["cancelled"].append(event)
            else:
                failed.append(event)
        if not leftovers:
            break
        leftovers = read_leftovers()
        if leftovers is None or not leftovers:
            break
    cleanup = {"cancelled": cancelled, "failed": failed,
               "remaining": (None if leftovers is None else
                             len(_scheduled_records(leftovers, evidence, source_user, target_day)))}
    emit(json.dumps({"transfer": "source_cleared",
                     "account": settings["from"],
                     "cancelled": len(cancelled), "failed": len(failed),
                     "remaining": cleanup["remaining"]}, ensure_ascii=True))
    state = None if leftovers is None else classify_records(leftovers,
                                                            result["window"])
    return {**cleanup, "state": state}


def _apply_cleanup(result, cleanup, source_number):
    """Fold the source cleanup into the result message and status."""
    remaining = cleanup["remaining"]
    if remaining is None:
        suffix = f"账号{source_number}剩余定时预约未能核对，请到学习通确认"
        if result["result"] != "partial":
            result["result"] = "partial"
    elif remaining:
        suffix = f"账号{source_number}仍有 {remaining} 条定时预约未能取消，请到学习通核对"
        if result["result"] != "partial":
            result["result"] = "partial"
    elif cleanup["cancelled"]:
        suffix = f"账号{source_number}的剩余定时预约已全部取消"
    else:
        return
    message = (result.get("message") or "").rstrip("。")
    result["message"] = f"{message}；{suffix}" if message else suffix


def _planned_actions(mode, source_state, target_state, window, settings):
    """Read-only description of what a real run would do."""
    plan = {"mode": mode, "cancels": [], "books": [], "rebooks_outside": []}
    if mode == "cancel_source":
        records = [record for record in source_state["usable"]
                   if overlaps_window(record, window)]
        plan["cancels"] = [_record_event(settings["from"], record)
                           for record in records]
    elif mode == "transfer":
        target_records = [record for record in target_state["usable"]
                          if overlaps_window(record, window)]
        source_records = [record for record in source_state["usable"]
                          if overlaps_window(record, window)]
        plan["cancels"] = ([_record_event(settings["to"], record)
                            for record in target_records]
                           + [_record_event(settings["from"], record)
                              for record in source_records])
        plan["rebooks_outside"] = [
            {"account": account, "time": list(chunk), "seat": record["seat"],
             "room": record["roomid"]}
            for account, records in ((settings["to"], target_records),
                                     (settings["from"], source_records))
            for record in records for chunk in _outside_chunks(record, window)]
        plan["books"] = [{"account": settings["to"], "time": list(chunk),
                          "seat": record["seat"], "room": record["roomid"]}
                         for record in source_records
                         for chunk in _inside_chunks(record, window)]
    elif mode == "fill_gaps":
        gaps = target_state["missing"]
        candidates = (_ordered_fill_records if settings.get("fillGapsOnly") else _fillable_records)
        for record in candidates(source_state, target_state):
            plan["cancels"].append(_record_event(settings["from"], record))
            plan["rebooks_outside"] += [
                {"account": settings["from"], "time": list(chunk),
                 "seat": record["seat"], "room": record["roomid"]}
                for chunk in _gap_outside_chunks(record, gaps)]
            plan["books"] += [
                {"account": settings["to"], "time": list(chunk),
                 "seat": record["seat"], "room": record["roomid"]}
                for chunk in _gap_inside_chunks(record, gaps)]
    return plan


def transfer_day(config, config_path, target_day, *, settings=None, emit=emit_line,
                 client_factory=None, check_only=False, force=False,
                 wait_seconds=0.0):
    """Run one transfer decision for *target_day* and return the result event.

    Everything the school says is read back through *client_factory* (injectable
    for offline tests); ``check_only`` performs the same reads and reports the
    planned action without cancelling or submitting anything.
    """
    set_log_phase("transfer")
    settings = settings or transfer_settings(config)
    users = config.get("reserve") or []
    source_user = users[settings["from"] - 1]
    target_user = users[settings["to"] - 1]
    fill_only = settings.get("fillGapsOnly", False)
    consolidate = fill_only and settings.get("consolidateOnSuccess", False)
    source_number = settings["from"]
    target_number = settings["to"]
    window = plan_window(target_user if fill_only else source_user, target_day)
    if consolidate:
        source_window = plan_window(source_user, target_day)
        window = [min(window[0], source_window[0]), max(window[1], source_window[1])]
    result = _base_result(settings, target_day, window)
    if fill_only:
        result.update(combined_missing=None, pending_verification=[])
    emit(json.dumps({"transfer": "start", "date": str(target_day),
                     "from": settings["from"], "to": settings["to"],
                     "window": window, "at": settings["at"]},
                    ensure_ascii=True))

    state = _read_state(config_path)
    if not force and not check_only and state.get("date") == str(target_day) \
            and state.get("result") == "complete":
        result["message"] = "今天已经完成过转预约，已跳过"
        emit(json.dumps(result, ensure_ascii=True))
        return result

    if wait_seconds > 0:
        emit(json.dumps({"transfer": "waiting",
                         "accounts": list(range(1, len(users) + 1))},
                        ensure_ascii=True))
        pending = wait_for_scheduled_runs(
            config_path, target_day, list(range(1, len(users) + 1)),
            wait_seconds=wait_seconds)
        if pending:
            result["wait_timeout"] = pending
            emit(json.dumps({"transfer": "wait_timeout", "pending": pending},
                            ensure_ascii=True))
        budget = TRANSFER_TASK_LIMIT - (time.monotonic() - PROCESS_STARTED)
        if budget < MIN_TRANSFER_BUDGET:
            result["result"] = "skipped"
            result["message"] = (f"等待账号定时任务结束后只剩 {int(budget)} 秒，"
                                 "为避免任务被系统终止时座位没有归属，本次未执行转预约")
            emit(json.dumps(result, ensure_ascii=True))
            return result

    factory = client_factory or _login_client
    try:
        source_client = factory(source_user["username"], source_user["password"],
                                target_day)
        target_client = factory(target_user["username"], target_user["password"],
                                target_day)
    except TransferUnavailable as error:
        result.update(result="unavailable", message=str(error))
        emit(json.dumps(result, ensure_ascii=True))
        return result
    except Exception as error:
        result.update(result="unavailable",
                      message=f"登录失败：{type(error).__name__}: {error}")
        emit(json.dumps(result, ensure_ascii=True))
        return result

    source_state = _verify_day(source_client, source_user, config, target_day, window)
    target_state = _verify_day(target_client, target_user, config, target_day, window)
    _fill_account(result, "source", source_state)
    _fill_account(result, "target", target_state)
    if source_state is None or target_state is None:
        result.update(result="unavailable",
                      message="无法读取学习通预约记录，未做任何取消或预约")
        emit(json.dumps(result, ensure_ascii=True))
        return result

    def sweep_source():
        """Cancel and report the source account’s remaining scheduled records."""
        cleanup = _cancel_source_leftovers(source_client, source_user, config,
                                           target_day, settings, result, emit, evidence)
        _apply_cleanup(result, cleanup, settings["from"])
        result["cleanup"] = {key: cleanup[key] for key in ("cancelled", "failed", "remaining")}
        if cleanup["state"] is not None:
            _fill_account(result, "source", cleanup["state"])
        return cleanup

    def sweep_auxiliary_accounts():
        sweep_source()
        for number, user in enumerate(users, start=1):
            if number in (source_number, target_number):
                continue
            try:
                client = factory(user["username"], user["password"], target_day)
                cleanup = _cancel_source_leftovers(
                    client, user, config, target_day, {**settings, "from": number}, result, emit, evidence)
            except Exception as error:
                emit(json.dumps({"transfer": "cleanup_unavailable", "account": number,
                                 "error_type": type(error).__name__}, ensure_ascii=True))
                cleanup = {"cancelled": [], "failed": [], "remaining": None}
            result.setdefault("other_cleanup", {})[number] = {
                key: cleanup[key] for key in ("cancelled", "failed", "remaining")}
            _apply_cleanup(result, cleanup, number)

    if fill_only:
        _fill_combined_missing(result, source_state, target_state)
        mode = "fill_gaps" if _fillable_records(source_state, target_state) else "none"
    else:
        mode = _decide(source_state, target_state, window)
    consolidating = (mode == "transfer" and target_state["verified"] == "complete")
    evidence = provenance.read(config_path)
    source_records = [r for r in source_state["usable"] if overlaps_window(r, window)]
    target_records = [r for r in target_state["usable"] if overlaps_window(r, window)]
    acting_source = (_fillable_records(source_state, target_state)
                     if mode == "fill_gaps" else source_records)
    plan_source = source_state
    if mode == "cancel_source" or (fill_only and mode == "fill_gaps"):
        trusted = _scheduled_records(acting_source, evidence, source_user, target_day)
        if len(trusted) != len(acting_source):
            emit(json.dumps({"transfer": "warning",
                             "message": "部分来源记录缺少定时预约凭据，已排除"},
                            ensure_ascii=True))
        acting_source = trusted
        plan_source = {**source_state, "usable": trusted}
    required = [(source_user, acting_source)]
    if mode == "transfer":
        required.append((target_user, target_records))
    untrusted = any(not provenance.eligible(evidence, user["username"], target_day, r["raw"])
                    for user, records in required for r in records)
    if mode != "none" and (not acting_source or untrusted
                            or (mode == "transfer"
                                and source_state["verified"] != "complete")):
        result["message"] = "仅处理定时预约成功记录：缺少凭据、记录已变化或覆盖不足，已跳过"
        if check_only:
            emit(json.dumps({"transfer": "plan", "mode": "none", "cancels": [],
                             "books": [], "rebooks_outside": []}, ensure_ascii=True))
        emit(json.dumps(result, ensure_ascii=True))
        return result
    result["mode"] = mode
    emit(json.dumps({"transfer": "state", "date": str(target_day), "mode": mode,
                     "window": window, "source": result["source"],
                     "target": result["target"]}, ensure_ascii=True))

    if check_only:
        plan = _planned_actions(mode, plan_source, target_state, window, settings)
        if consolidate:
            plan["clear_scheduled_accounts_after_verification"] = [
                number for number in range(1, len(users) + 1) if number != target_number
            ]
        elif (mode != "none" or target_state["verified"] == "complete"
                or _source_fully_covered(source_state, target_state)):
            plan["clear_source"] = [_record_event(settings["from"], record)
                                    for record in _scheduled_records(
                                        source_state["usable"], evidence, source_user, target_day)]
        emit(json.dumps({"transfer": "plan", **plan}, ensure_ascii=True))
        if fill_only and mode == "none":
            result["message"] = (f"只检查：账号{target_number}已约满，保留现有记录"
                                 if not target_state["missing"]
                                 else f"只检查：账号{source_number}没有可用于补齐的预约")
        elif consolidating:
            result["message"] = (f"只检查：账号{target_number}是分段约满，将先取消账号"
                                 f"{target_number}的分段记录，"
                                 f"再把账号{source_number}的整段预约转给账号{target_number}")
        else:
            result["message"] = {
                "cancel_source": f"只检查：账号{target_number}已约满，将只取消账号"
                                 f"{source_number}的定时预约",
                "transfer": f"只检查：账号{source_number}已约满，将先取消账号"
                            f"{target_number}部分记录，"
                            f"再把账号{source_number}的预约转给账号{target_number}",
                "fill_gaps": f"只检查：账号{target_number}有空缺时段，将把账号"
                             f"{source_number}对应时段的预约补给账号{target_number}",
                "none": f"只检查：账号{source_number}没有约满，不会执行转预约"}[mode]
        emit(json.dumps(result, ensure_ascii=True))
        return result
    if mode == "none":
        if fill_only and not target_state["missing"]:
            result.update(result="complete",
                          message=f"账号{target_number}已约满，保留现有记录")
        elif fill_only:
            result["message"] = f"账号{source_number}没有可用于补齐的预约"
        else:
            result["message"] = (f"账号{source_number}没有约满且账号{target_number}"
                                 "也未约满，没有可转移的整段预约")
        if consolidate and result["result"] == "complete":
            sweep_auxiliary_accounts()
        elif not consolidate and (target_state["verified"] == "complete"
                or _source_fully_covered(source_state, target_state)):
            sweep_source()
        emit(json.dumps(result, ensure_ascii=True))
        return result

    if mode == "cancel_source":
        failed = 0
        for record in acting_source:
            if not _cancel(source_client, record, settings["from"], emit):
                failed += 1
                continue
            result["cancelled"].append(_record_event(settings["from"], record))
        source_after = _verify_retry(source_client, source_user, config, target_day,
                                     window)
        _fill_account(result, "source", source_after)
        remaining = ([record for record in _scheduled_records(
                         source_after["usable"], evidence, source_user, target_day)
                      if overlaps_window(record, window)]
                     if source_after is not None else None)
        if remaining is not None and not remaining:
            result["result"] = "complete"
            result["message"] = f"账号{target_number}已约满；已取消账号{source_number}的定时预约"
        elif failed:
            result["result"] = "partial"
            result["message"] = (f"账号{target_number}已约满，但有账号{source_number}"
                                 "的定时预约取消失败，请到学习通核对")
        else:
            result["result"] = "partial"
            result["message"] = (f"账号{target_number}已约满，但账号{source_number}"
                                 "仍有该窗口内的定时预约，请到学习通核对")
    elif mode == "fill_gaps" and fill_only:
        _fill_target_gaps(source_client, target_client, source_user, target_user,
                          config, target_day, source_state, target_state, window,
                          settings, result, emit, _ordered_fill_records(plan_source, target_state))
    elif mode == "fill_gaps":
        _fill_gaps_records(source_client, target_client, source_user, target_user,
                           config, target_day, source_state, target_state, window,
                           settings, result, emit)
    else:
        _transfer_records(source_client, target_client, source_user, target_user,
                          config, target_day, source_state, target_state, window,
                          settings, result, emit, consolidate=consolidating)

    # Clear leftover scheduled bookings after a transfer has acted or the
    # target already has the coverage. Keep the source intact on an aborted run.
    acted = bool(result["cancelled"] or result["booked"] or result["restored"])
    if consolidate and result["result"] == "complete":
        sweep_auxiliary_accounts()
    elif not consolidate and (acted or target_state["verified"] == "complete"
            or _source_fully_covered(source_state, target_state)):
        sweep_source()

    if result["result"] in ("complete", "partial"):
        try:
            _write_state(config_path, {"date": str(target_day),
                                       "result": result["result"],
                                       "at": result["at"],
                                       "mode": result["mode"]})
        except OSError as error:
            # Never report a finished transfer as failed just because the guard
            # file could not be written; it only prevents a second run.
            emit(json.dumps({"transfer": "warning",
                             "message": f"写入防重复状态失败：{error}"},
                            ensure_ascii=True))
    emit(json.dumps(result, ensure_ascii=True))
    return result


def _rebook_outside(client, record, window, captcha_box, account, result, emit,
                    verify=None, prepared=None):
    """After cancelling a whole record, book back the part outside the window.

    The school cancels a reservation record as a whole, so a record that starts
    before or ends after the transfer window would silently lose that part.
    Booking it back to the same account keeps "window外不动" true in effect.
    Returns how many chunks could not be booked back.
    """
    chunks = _outside_chunks(record, window)
    if not chunks:
        return 0
    events = _book_chunks(client, record, chunks, captcha_box, account, emit,
                          verify=verify, prepared=prepared)
    result["restored"].extend(events)
    return sum(1 for event in events
               if not (event["success"] or event.get("reason") == "already_held"))


def _transfer_records(source_client, target_client, source_user, target_user, config,
                      target_day, source_state, target_state, window, settings,
                      result, emit, consolidate=False):
    """Move the source account's records to the target, restoring chunks that fail.

    The target's own records overlapping the window are cancelled first (fragment
    records when it is already complete, so the transfer ends with one contiguous
    record): a re-book of an overlapping slot is rejected with "当前时间段您已有预约".
    A cancelled record that reaches outside the window gets its outside part
    booked back to its owner.  Window chunks the target does not end up holding
    are booked back to the source as a crash guard.
    """
    target_captcha = {}
    source_captcha = {}
    outside_failed = 0

    def verify_target(chunk):
        return _chunk_held(target_client, target_user, config, target_day, chunk)

    def verify_source(chunk):
        return _chunk_held(source_client, source_user, config, target_day, chunk)

    for record in target_state["usable"]:
        if not overlaps_window(record, window):
            continue
        if not _cancel(target_client, record, settings["to"], emit):
            continue
        result["cancelled"].append(_record_event(settings["to"], record))
        outside_failed += _rebook_outside(target_client, record, window,
                                          target_captcha, settings["to"], result,
                                          emit, verify=verify_target)

    moved = []
    restored_spans = []
    confirmed_spans = []
    for record in source_state["usable"]:
        if not overlaps_window(record, window):
            continue
        # Prepare the first re-booking before the cancel: otherwise the seat is
        # free for the captcha + page fetch (17.6s on 2026-12-02).  The outside
        # part is booked back first; when there is none, the target booking is.
        outside = _outside_chunks(record, window)
        chunks = _inside_chunks(record, window)
        prepared = None
        if outside:
            _warm_captcha(source_client, source_captcha)
            prepared = _prefetch_token(source_client, record, outside)
        else:
            _warm_captcha(target_client, target_captcha)
            prepared = _prefetch_token(target_client, record, chunks)
        if not _cancel(source_client, record, settings["from"], emit):
            continue
        result["cancelled"].append(_record_event(settings["from"], record))
        moved.append(record)
        outside_failed += _rebook_outside(
            source_client, record, window, source_captcha, settings["from"], result,
            emit, verify=verify_source,
            prepared={(outside[0][0], outside[0][1]): prepared}
            if outside and prepared else None)
        booked = _book_chunks(target_client, record, chunks, target_captcha,
                              settings["to"], emit, verify=verify_target,
                              prepared={(chunks[0][0], chunks[0][1]): prepared}
                              if not outside and prepared and chunks else None)
        result["booked"].extend(booked)
        confirmed_spans.extend(_confirmed_spans(chunks, booked))
        if all(event["success"] for event in booked):
            continue
        # Some submits looked failed: only the school's records decide what
        # really landed.  Give back what certainly failed even when the read
        # itself is unavailable, so a cancelled chunk cannot just disappear.
        check = _verify_retry(target_client, target_user, config, target_day, window)
        if check is None:
            failed_chunks = [chunk for chunk, event in zip(chunks, booked)
                             if _definite_failure(event)]
            if failed_chunks:
                restored_spans.extend(
                    _restore_chunks(source_client, record, failed_chunks,
                                    source_captcha, settings["from"], result, emit,
                                    verify=verify_source))
            continue
        covered = (_outside_spans(record, window) + list(check["coverage"])
                   + restored_spans + confirmed_spans)
        gaps = _record_chunks(record, covered)
        if gaps:
            restored_spans.extend(
                _restore_chunks(source_client, record, gaps, source_captcha,
                                settings["from"], result, emit,
                                verify=verify_source))

    target_after = _verify_retry(target_client, target_user, config, target_day, window)
    source_after = _verify_retry(source_client, source_user, config, target_day, window)
    _fill_account(result, "target", target_after)
    _fill_account(result, "source", source_after)
    if target_after is None:
        result.update(result="partial",
                      message="转预约已提交，但无法重新读取预约记录；请到学习通核对")
        return
    if not target_after["missing"] and not outside_failed:
        result["result"] = "complete"
        result["message"] = (
            f"账号{settings['to']}原是分段约满，已取消其记录并把账号"
            f"{settings['from']}的整段预约转给账号{settings['to']}"
            if consolidate else
            f"账号{settings['from']}的预约已全部转给账号{settings['to']}")
        return
    # Final safety net: restore everything account 1 does not hold.
    for record in moved:
        covered = (_outside_spans(record, window) + list(target_after["coverage"])
                   + restored_spans + confirmed_spans)
        gaps = _record_chunks(record, covered)
        if gaps:
            restored_spans.extend(
                _restore_chunks(source_client, record, gaps, source_captcha,
                                settings["from"], result, emit))
    final_target = _verify_retry(target_client, target_user, config, target_day, window)
    final_source = _verify_retry(source_client, source_user, config, target_day, window)
    _fill_account(result, "target", final_target)
    _fill_account(result, "source", final_source)
    result["result"] = "partial"
    result["message"] = (f"账号{settings['to']}未能约满，请到学习通核对"
                         if not outside_failed else
                         f"账号{settings['to']}未能约满，且窗口外时段补回失败，请到学习通核对")


def _fill_target_gaps(source_client, target_client, source_user, target_user, config,
                      target_day, source_state, target_state, window, settings,
                      result, emit, candidates):
    """Move only confirmed gaps, refreshing both accounts after each cancellation."""
    source_captcha, target_captcha = {}, {}
    pending = result["pending_verification"]

    def still_held(record, state):
        return any(item["id"] == record["id"] and item["span"] == record["span"]
                   and item["seat"] == record["seat"] and item["roomid"] == record["roomid"]
                   for item in state["usable"])

    def verify_target(chunk):
        return _chunk_held(target_client, target_user, config, target_day, chunk)

    def verify_source(chunk):
        return _chunk_held(source_client, source_user, config, target_day, chunk)

    def refresh():
        source = _verify_retry(source_client, source_user, config, target_day, window)
        target = _verify_retry(target_client, target_user, config, target_day, window)
        return source, target

    for record in candidates:
        if not target_state["missing"]:
            break
        if not still_held(record, source_state):
            continue
        gaps = target_state["missing"]
        inside = _gap_inside_chunks(record, gaps)
        if not inside:
            continue
        outside = _gap_outside_chunks(record, gaps)
        _warm_captcha(target_client, target_captcha)
        prepared = _prefetch_token(target_client, record, inside)
        if not prepared or (target_client.enable_slider and not target_captcha.get("value")):
            emit(json.dumps({"transfer": "prepare_failed", **_record_event(settings["from"], record)},
                            ensure_ascii=True))
            continue
        if not _cancel(source_client, record, settings["from"], emit):
            source_state, target_state = refresh()
            if source_state is None or target_state is None or not still_held(record, source_state):
                pending.append({"account": settings["from"], "time": _span_text(record["span"]),
                                "operation": "cancel"})
                break
            continue
        result["cancelled"].append(_record_event(settings["from"], record))
        booked = _book_chunks(target_client, record, inside, target_captcha, settings["to"], emit,
                              verify=verify_target, prepared={tuple(inside[0]): prepared},
                              stop_on_unknown=True)
        result["booked"].extend(booked)
        target_state = _verify_retry(target_client, target_user, config, target_day, window)
        coverage = target_state["coverage"] if target_state is not None else []
        restore = outside + [gap for event in booked if _definite_failure(event)
                             for gap in uncovered_segments(*event["time"], coverage)]
        restored = _book_chunks(source_client, record, restore, source_captcha, settings["from"],
                                emit, verify=verify_source, stop_on_unknown=True)
        result["restored"].extend(restored)
        source_state, final_target = refresh()
        read_failed = target_state is None or source_state is None or final_target is None
        target_state = final_target
        for events, state, operation in ((booked, target_state, "book"), (restored, source_state, "restore")):
            for event in events:
                if state is not None and not uncovered_segments(*event["time"], state["coverage"]):
                    continue
                if state is None or not _definite_failure(event):
                    pending.append({"account": event["account"], "time": event["time"],
                                    "operation": operation})
                elif operation == "restore":
                    result.setdefault("restore_failed", []).append(
                        {"account": event["account"], "time": event["time"]})
        if read_failed or pending:
            break

    _fill_account(result, "source", source_state)
    _fill_account(result, "target", target_state)
    _fill_combined_missing(result, source_state, target_state)
    if pending or source_state is None or target_state is None:
        result.update(result="partial", message="部分转预约结果待核对，已暂停后续取消")
    elif not target_state["missing"] and not result.get("restore_failed"):
        result.update(result="complete",
                      message=f"已核对账号{settings['to']}的预约，目标时段已约满")
    else:
        result.update(result="partial",
                      message=f"账号{settings['to']}仍有空缺，请到学习通核对")


def _fill_gaps_records(source_client, target_client, source_user, target_user, config,
                       target_day, source_state, target_state, window, settings,
                       result, emit):
    """Fill the target's missing slots from the source's overlapping records.

    Only source records that overlap a target gap are touched: each is cancelled
    whole, its outside part is booked back to the source, and the gap-overlapping
    part is booked to the target.  A chunk the target fails to hold is restored to
    the source as a crash guard.
    """
    gaps = target_state["missing"]
    source_captcha = {}
    target_captcha = {}
    outside_failed = 0
    moved = []
    restored_spans = []
    confirmed_spans = []

    def verify_target(chunk):
        return _chunk_held(target_client, target_user, config, target_day, chunk)

    def verify_source(chunk):
        return _chunk_held(source_client, source_user, config, target_day, chunk)

    for record in _fillable_records(source_state, target_state):
        outside = _gap_outside_chunks(record, gaps)
        inside = _gap_inside_chunks(record, gaps)
        # Prepare the first re-booking before the cancel: otherwise the seat is
        # free for the captcha + page fetch (17.6s on 2026-12-02).
        prepared = None
        if outside:
            _warm_captcha(source_client, source_captcha)
            prepared = _prefetch_token(source_client, record, outside)
        else:
            _warm_captcha(target_client, target_captcha)
            prepared = _prefetch_token(target_client, record, inside)
        if not _cancel(source_client, record, settings["from"], emit):
            continue
        result["cancelled"].append(_record_event(settings["from"], record))
        moved.append(record)
        outside_events = _book_chunks(
            source_client, record, outside, source_captcha, settings["from"], emit,
            verify=verify_source,
            prepared={(outside[0][0], outside[0][1]): prepared}
            if outside and prepared else None)
        result["restored"].extend(outside_events)
        outside_failed += sum(1 for event in outside_events
                              if not (event["success"]
                                      or event.get("reason") == "already_held"))
        booked = _book_chunks(
            target_client, record, inside, target_captcha, settings["to"], emit,
            verify=verify_target,
            prepared={(inside[0][0], inside[0][1]): prepared}
            if not outside and prepared else None)
        result["booked"].extend(booked)
        confirmed_spans.extend(_confirmed_spans(inside, booked))
        if all(event["success"] for event in booked):
            continue
        check = _verify_retry(target_client, target_user, config, target_day, window)
        if check is None:
            failed_chunks = [chunk for chunk, event in zip(inside, booked)
                             if _definite_failure(event)]
            if failed_chunks:
                restored_spans.extend(
                    _restore_chunks(source_client, record, failed_chunks,
                                    source_captcha, settings["from"], result, emit,
                                    verify=verify_source))
            continue
        covered = (_gap_outside_spans(record, gaps) + list(check["coverage"])
                   + restored_spans + confirmed_spans)
        gaps_in_record = _record_chunks(record, covered)
        if gaps_in_record:
            restored_spans.extend(
                _restore_chunks(source_client, record, gaps_in_record,
                                source_captcha, settings["from"], result, emit,
                                verify=verify_source))

    target_after = _verify_retry(target_client, target_user, config, target_day, window)
    source_after = _verify_retry(source_client, source_user, config, target_day, window)
    _fill_account(result, "target", target_after)
    _fill_account(result, "source", source_after)
    if target_after is None:
        result.update(result="partial",
                      message="补位已提交，但无法重新读取预约记录；请到学习通核对")
        return
    if not target_after["missing"] and not outside_failed:
        result["result"] = "complete"
        result["message"] = (f"已用账号{settings['from']}的预约补上账号"
                             f"{settings['to']}的空缺时段")
        return
    # Final safety net: restore everything account 1 does not hold.
    for record in moved:
        covered = (_gap_outside_spans(record, gaps) + list(target_after["coverage"])
                   + restored_spans + confirmed_spans)
        gaps_in_record = _record_chunks(record, covered)
        if gaps_in_record:
            restored_spans.extend(
                _restore_chunks(source_client, record, gaps_in_record,
                                source_captcha, settings["from"], result, emit,
                                verify=verify_source))
    final_target = _verify_retry(target_client, target_user, config, target_day, window)
    final_source = _verify_retry(source_client, source_user, config, target_day, window)
    _fill_account(result, "target", final_target)
    _fill_account(result, "source", final_source)
    result["result"] = "partial"
    result["message"] = (f"账号{settings['to']}的空缺时段未能全部补上，请到学习通核对"
                         if not outside_failed else
                         f"账号{settings['to']}有空缺未补上，且账号{settings['from']}"
                         "窗口外时段补回失败，请到学习通核对")


def _restore_chunks(source_client, record, chunks, captcha_box, account, result, emit,
                    verify=None):
    events = _book_chunks(source_client, record, chunks, captcha_box, account, emit,
                          verify=verify)
    result["restored"].extend(events)
    spans = []
    for chunk, event in zip(chunks, events):
        if event["success"] or event.get("reason") == "already_held":
            spans.append((time_minutes(chunk[0]), time_minutes(chunk[1])))
    failed = [chunk for chunk, event in zip(chunks, events)
              if not (event["success"] or event.get("reason") == "already_held")]
    if failed:
        # Make the failure explicit: without this the seat silently disappears and
        # only the final verify shows a gap.
        result.setdefault("restore_failed", []).extend(
            {"account": account, "time": list(chunk)} for chunk in failed)
        emit(json.dumps({"transfer": "restore_failed", "account": account,
                         "chunks": [list(chunk) for chunk in failed]},
                        ensure_ascii=True))
    return spans


def wait_for_transfer_time(settings, now_fn=dt.datetime.now, sleep_fn=time.sleep,
                           max_wait=600.0):
    """Wait the last minutes before the configured time; skip when it is too early.

    The Windows task fires exactly at the configured time, but a manual run or a
    clock that is still early must not transfer before the account tasks had a
    chance to finish.  Returns True when the transfer may run now.
    """
    try:
        at = dt.datetime.strptime(settings["at"], "%H:%M")
    except ValueError:
        return True
    now = now_fn()
    remaining = (now.replace(hour=at.hour, minute=at.minute, second=0,
                             microsecond=0) - now).total_seconds()
    if remaining <= 0:
        return True
    if remaining <= max_wait:
        sleep_fn(remaining)
        return True
    return False


def main(argv=None):
    install_log_stamps()
    set_log_phase("transfer")
    parser = argparse.ArgumentParser(
        description="Move the source account's fully-booked next-day seat to the target")
    parser.add_argument("-u", "--user", help="config.local.json path")
    parser.add_argument("--check-only", action="store_true",
                        help="only read the reservations and print the planned action")
    parser.add_argument("--force", action="store_true",
                        help="ignore the already-transferred state and the configured time")
    parser.add_argument("--no-wait", action="store_true",
                        help="do not wait for the scheduled account runs")
    parser.add_argument("--date", help="target day YYYY-MM-DD (default: tomorrow)")
    args = parser.parse_args(argv)

    if not args.user:
        parser.error("-u/--user is required")
    try:
        config = json.loads(Path(args.user).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(json.dumps({"transfer": "error", "message": f"读取配置失败：{error}"},
                         ensure_ascii=True), flush=True)
        return 1

    today = dt.date.today()
    try:
        target_day = (dt.date.fromisoformat(args.date) if args.date
                      else today + dt.timedelta(days=1))
    except ValueError:
        print(json.dumps({"transfer": "error", "message": "日期格式应为 YYYY-MM-DD"},
                         ensure_ascii=True), flush=True)
        return 1
    if target_day not in (today, today + dt.timedelta(days=1)):
        print(json.dumps({"transfer": "error", "message": "只处理今天或明天的预约"},
                         ensure_ascii=True), flush=True)
        return 1

    try:
        settings = transfer_settings(config)
    except ValueError as error:
        print(json.dumps({"transfer": "error", "message": str(error)},
                         ensure_ascii=True), flush=True)
        return 1
    if not settings["enabled"]:
        print(json.dumps({"transfer": "result", "date": str(target_day),
                          "at": dt.datetime.now(LOCAL_TZ).strftime("%H:%M:%S"),
                          "mode": "none", "result": "skipped",
                          "message": "转预约未启用"}, ensure_ascii=True), flush=True)
        return 0

    if not args.check_only and not args.force:
        if not wait_for_transfer_time(settings):
            print(json.dumps({"transfer": "result", "date": str(target_day),
                              "at": dt.datetime.now(LOCAL_TZ).strftime("%H:%M:%S"),
                              "mode": "none", "result": "skipped",
                              "message": f"还没到设定的转预约时间 {settings['at']}"},
                             ensure_ascii=True), flush=True)
            return 0

    wait_seconds = 0.0
    if not args.check_only and not args.no_wait:
        wait_seconds = max(0.0, TRANSFER_WAIT_DEADLINE
                           - (time.monotonic() - PROCESS_STARTED))

    lock_path = Path(args.user).with_name(TRANSFER_LOCK)
    try:
        with exclusive_file_lock(lock_path):
            result = transfer_day(config, args.user, target_day, settings=settings,
                                  check_only=args.check_only, force=args.force,
                                  wait_seconds=wait_seconds)
    except Exception as error:
        print(json.dumps({"transfer": "result", "date": str(target_day),
                          "mode": "none", "result": "error",
                          "message": f"{type(error).__name__}: {error}"},
                         ensure_ascii=True), flush=True)
        return 1
    return 0 if result.get("result") in ("complete", "skipped") else 1


if __name__ == "__main__":
    sys.exit(main())
