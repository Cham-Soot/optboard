#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Verified daily prices. Exit: 0 complete/closed, 2 config, 3 retryable, 4 incomplete."""
import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from expiry_notice import expiry_of
from kis import Kis, KisError, kst_now
from public_data import assert_public, atomic_json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
NOT_LISTED = "not_listed"
COMPLETE = {"ok", "no_trade", NOT_LISTED}
RECHECK_DAYS = 7
# The stored price is kept, so this contract stays invalid; archive.py seals it as 확인 필요.
NO_TRADE_CONFLICT = "기존 시세와 거래량 0 응답이 상충합니다. 기존 값은 보존합니다"


class CollectionIncomplete(KisError):
    pass


def load_config():
    cfg = {"STRIKE_MIN": None, "STRIKE_MAX": None, "MONTHS": "near2",
           "RANGE_MODE": "atm", "ATM_SPAN": 40, "PRODUCT": "KOSPI200 옵션"}
    path = Path(ROOT) / "config.json"
    if path.exists():
        cfg.update(json.loads(path.read_text(encoding="utf-8")))
    for key in ("STRIKE_MIN", "STRIKE_MAX", "MONTHS", "RANGE_MODE", "ATM_SPAN"):
        if os.environ.get(key):
            cfg[key] = os.environ[key]
    for key in ("STRIKE_MIN", "STRIKE_MAX"):
        cfg[key] = None if cfg[key] in (None, "", "null") else float(cfg[key])
    cfg["ATM_SPAN"] = int(cfg["ATM_SPAN"])
    if not 1 <= cfg["ATM_SPAN"] <= 600 or cfg["RANGE_MODE"] not in ("atm", "fixed", "all"):
        raise ValueError("행사가 범위 설정을 확인하세요")
    if cfg["MONTHS"] not in ("near", "near2", "all"):
        raise ValueError("MONTHS는 near, near2, all 중 하나여야 합니다")
    return cfg


def load_codes(yyyymm):
    path = Path(DATA) / "optcodes.json"
    if not path.exists():
        return {}
    obj = json.loads(path.read_text(encoding="utf-8"))
    return {float(k): v for k, v in obj.get("months", {}).get(yyyymm, {}).items()}


def pick_strikes(all_strikes, center, cfg):
    ks = sorted(set(all_strikes))
    if cfg["RANGE_MODE"] == "fixed":
        lo, hi = cfg["STRIKE_MIN"], cfg["STRIKE_MAX"]
        return [s for s in ks if (lo is None or s >= lo) and (hi is None or s <= hi)]
    if cfg["RANGE_MODE"] == "all":
        return ks
    if center is None or not math.isfinite(center) or center <= 0:
        raise ValueError("해당 거래일의 KOSPI200 지수가 없어 ATM 범위를 정할 수 없습니다")
    n = cfg["ATM_SPAN"]
    return [s for s in ks if s <= center][-n:] + [s for s in ks if s > center][:n]


def check_expiry(value):
    value = (value or "").strip()
    if len(value) == 6 and value.isdigit() and 2000 <= int(value[:4]) <= 2099 and "01" <= value[4:] <= "12":
        return value
    raise ValueError("월물은 YYYYMM 6자리입니다. 예: 202609 (날짜는 --date 2026-08-28)")


def expiry_key(yyyymm):
    return yyyymm[2:6]


def doc_path(yyyymm):
    return os.path.join(DATA, expiry_key(yyyymm) + ".json")


def load_doc(yyyymm, product):
    path = Path(doc_path(yyyymm))
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"expiry": expiry_key(yyyymm), "label": "%s년 %s월물" % (yyyymm[2:4], int(yyyymm[4:])),
            "product": product, "strikes": [], "dates": [], "updated": None, "rows": []}


def save_doc(doc):
    doc["strikes"] = sorted(set(float(s) for s in doc["strikes"]))
    doc["dates"] = sorted(set(doc["dates"]))
    doc["updated"] = kst_now().isoformat(timespec="seconds")
    doc["rows"].sort(key=lambda r: (r["date"], float(r["strike"])))
    assert_public(doc, doc["expiry"])
    atomic_json(doc_path("20" + doc["expiry"]), doc)


def upsert(doc, date, strike, c, p):
    """Missing/failed responses never replace a previously successful side."""
    for row in doc["rows"]:
        if row["date"] == date and float(row["strike"]) == strike:
            for side, values in (("c", c), ("p", p)):
                if values is not None and any(v is not None for v in values):
                    row[side] = list(values)
            return False
    doc["rows"].append({"date": date, "strike": strike,
                        "c": list(c) if c is not None else [None] * 4,
                        "p": list(p) if p is not None else [None] * 4})
    if strike not in doc["strikes"]:
        doc["strikes"].append(strike)
    if date not in doc["dates"]:
        doc["dates"].append(date)
    return True


def calendar_data():
    obj = json.loads((Path(DATA) / "calendar.json").read_text(encoding="utf-8"))
    if not obj.get("from") or not obj.get("to"):
        raise ValueError("거래일 달력을 먼저 갱신해야 합니다")
    return obj


def open_day(day, cal):
    d = dt.date.fromisoformat(day)
    if not cal["from"] <= day <= cal["to"]:
        raise ValueError("달력이 확인되지 않은 날짜입니다: " + day)
    return d.weekday() < 5 and day not in set(cal.get("closed", []))


def recent_open_days(days=7, end=None):
    cal = calendar_data()
    today = dt.date.fromisoformat(end) if end else kst_now().date()
    out = []
    for i in range(1, days + 1):
        d = (today - dt.timedelta(days=i)).isoformat()
        if d >= cal["from"] and open_day(d, cal):
            out.append(d)
    return sorted(out)


def quote_values(row):
    values = [row.get(k) for k in ("open", "high", "low", "close")]
    if any(v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                              or not math.isfinite(v) or v < 0) for v in values):
        raise ValueError("잘못된 가격 값")
    if row.get("volume") == 0:
        return None, "no_trade"
    if any(v is None for v in values):
        raise ValueError("거래 시세의 OHLC 일부 누락")
    op, high, low, close = values
    if not low <= min(op, close) <= max(op, close) <= high:
        raise ValueError("시가·고가·저가·종가 관계 불일치 (시가=%s, 고가=%s, 저가=%s, 종가=%s)" % tuple(values))
    return values, "ok"


def keep_board_strikes(doc, codes):
    """A strike once on the board stays on every checked day, so a blank can only mean no trade."""
    states = doc.get("collection", {})
    strikes = {float(s) for s in doc["strikes"]}
    for state in states.values():
        strikes.update(float(c["strike"]) for c in state.get("expected", {}).values())
    for state in states.values():
        if not state.get("expected"):
            continue
        for strike in strikes:
            for side in ("c", "p"):
                code = codes.get(strike, {}).get(side)
                if code:
                    state["expected"].setdefault("%g|%s" % (strike, side),
                                                 {"strike": strike, "side": side, "code": code})


def unresolved(item):
    return item.get("status") not in COMPLETE and item.get("error") != NO_TRADE_CONFLICT


def owed(item):
    """No verdict yet, or a no-trade verdict saved before its base price was kept."""
    return unresolved(item) or (item.get("status") == "no_trade" and "ref" not in item)


def collect_range(api, yyyymm, cfg, dates, repair_only=False):
    """Query each needed contract once for its entire required date range.

    Days outside `dates` are only revisited for contracts that are still owed something;
    their failures stay in the history report instead of failing the requested days.
    """
    dates = sorted(set(dates))
    if not dates:
        return 0
    codes = load_codes(yyyymm)
    if not codes:
        raise CollectionIncomplete("%s 종목마스터가 없습니다. 잘린 전광판으로 대체하지 않습니다." % yyyymm)
    doc = load_doc(yyyymm, cfg["PRODUCT"])
    states = doc.setdefault("collection", {})
    unplanned = [day for day in dates if not states.get(day, {}).get("expected")]
    indices = api.index_ohlc(min(unplanned), max(unplanned)) if unplanned and cfg["RANGE_MODE"] == "atm" else {}
    needed, failures, retryable, touched, kept = {}, [], False, 0, 0
    checked = kst_now().isoformat(timespec="seconds")
    for day in dates:
        state = states.setdefault(day, {"contracts": {}})
        if not state.get("expected"):
            center = indices.get(day)
            try:
                picked = pick_strikes(codes, center, cfg)
                if not picked:
                    raise ValueError("수집할 행사가가 없습니다")
            except ValueError as exc:
                state.update(status="incomplete", checked=checked, error=str(exc))
                failures.append(day + ": " + str(exc))
                continue
            expected = {"%g|%s" % (strike, side): {"strike": strike, "side": side,
                         "code": codes[strike].get(side)} for strike in picked for side in ("c", "p")}
            state.update(expected=expected, center=center, index_source="KIS KOSPI200 daily" if center else "configured range")
    keep_board_strikes(doc, codes)
    for day, state in sorted(states.items()):
        for identity, contract in state.get("expected", {}).items():
            previous = state.setdefault("contracts", {}).get(identity, {})
            if day in dates:
                if repair_only and previous.get("status") in COMPLETE:
                    continue
            elif not owed(previous):
                continue
            code = contract.get("code")
            if not code:
                code = codes.get(float(contract["strike"]), {}).get(contract["side"])
                if code:
                    contract["code"] = code
            if not code:
                state["contracts"][identity] = {"status": "missing_code", "checked": checked}
                if day in dates:
                    failures.append(day + ": 종목코드 누락")
                continue
            needed.setdefault(code, []).append((day, identity, contract))

    for code, targets in needed.items():
        start, end = min(t[0] for t in targets), max(t[0] for t in targets)
        error, rows = None, {}
        try:
            series = api.daily_ohlc(code, start.replace("-", ""), end.replace("-", ""))
            for row in series:
                day = row.get("date", "")
                if start <= day <= end:
                    if day in rows and rows[day] != row:
                        raise ValueError("같은 거래일에 상충하는 응답")
                    rows[day] = row
        except (KisError, ValueError) as exc:
            error = str(exc)
            retryable = retryable or getattr(exc, "retryable", False)
        for day, identity, contract in targets:
            state = states[day]
            status, values = "missing", None
            message = error
            previous = state["contracts"].get(identity, {})
            if not message and day in rows:
                try:
                    values, status = quote_values(rows[day])
                    if status == "no_trade":
                        existing = next((r for r in doc["rows"] if r["date"] == day
                                         and float(r["strike"]) == float(contract["strike"])), None)
                        if existing and any(v is not None for v in existing[contract["side"]]):
                            raise ValueError(NO_TRADE_CONFLICT)
                except ValueError as exc:
                    message, status = str(exc), "invalid"
            elif message:
                status = "error"
            elif rows and day < min(rows) and not previous.get("status"):
                status = NOT_LISTED
            else:
                message = "요청 거래일의 응답이 없습니다"
            # A failed re-check says nothing about the earlier verdict, and KIS can serve a
            # half-updated row for the latest session at night.
            if (status in ("error", "missing") and previous.get("status") in COMPLETE | {"invalid"}) or (
                    status == "invalid" and message != NO_TRADE_CONFLICT and previous.get("status") == "ok"):
                kept += 1
                continue
            item = {"status": status, "checked": checked}
            if status == "no_trade":
                # KIS still sends the base price of a session without trades. It is not a trade,
                # so it stays out of the price rows that marking and the ATM guess read.
                item["ref"] = rows[day].get("close") or None
            if message:
                item["error"] = message[:200]
                if day in dates:
                    failures.append("%s %s: %s" % (day, identity, message))
            state["contracts"][identity] = item
            if status in ("ok", "no_trade"):
                upsert(doc, day, contract["strike"], values if contract["side"] == "c" else None,
                       values if contract["side"] == "p" else None)
                touched += 1
        time.sleep(0.15)

    if kept:
        print("  [%s] 재확인 응답 없음 %d건 — 기존 판정을 유지합니다" % (yyyymm, kept))
    for day in sorted(set(dates) | {t[0] for targets in needed.values() for t in targets}):
        state = states[day]
        expected = state.get("expected", {})
        successful = sum(state.get("contracts", {}).get(k, {}).get("status") in COMPLETE for k in expected)
        state.update(checked=checked, expected_count=len(expected), complete_count=successful,
                     status="complete" if expected and successful == len(expected) else "incomplete")
        print("  [%s] %s: %d/%d 종목 확인 (%s)" % (yyyymm, day, successful, len(expected), state["status"]))
    save_doc(doc)
    if failures or any(states[d]["status"] != "complete" for d in dates):
        raise CollectionIncomplete("%s: 미완료 %d건. 성공한 값은 보존했습니다. %s" %
                                   (yyyymm, len(failures), "; ".join(failures[:3])), retryable=retryable)
    return touched


def recheck_days(doc, date):
    """KIS adds late trades and corrects closes after the session, so recent days are read again."""
    since = (dt.date.fromisoformat(date) - dt.timedelta(days=RECHECK_DAYS)).isoformat()
    return [day for day in doc.get("collection", {}) if since <= day < date]


def collect_one(api, yyyymm, cfg, date, use_board=False):
    # Compatible argument, but current quotes are never used, even with True.
    return collect_range(api, yyyymm, cfg, recheck_days(load_doc(yyyymm, cfg["PRODUCT"]), date) + [date])


def last_session(yyyymm):
    return expiry_of(int(yyyymm[:4]), int(yyyymm[4:])).isoformat()


def closing_months(day, listed):
    """KIS drops a month from its list after the last session; a late run still owes it that day."""
    since = (dt.date.fromisoformat(day) - dt.timedelta(days=RECHECK_DAYS)).isoformat()
    out = []
    for path in sorted(Path(DATA).glob("[0-9][0-9][0-9][0-9].json")):
        ym = "20" + path.stem
        last = last_session(ym)
        if ym < min(listed) and since <= last <= day and \
                load_doc(ym, "").get("collection", {}).get(last, {}).get("status") != "complete":
            out.append((ym, last))
    return out


def heal_missing(api, targets, cfg, today):
    errors = []
    for ym in targets:
        doc = load_doc(ym, cfg["PRODUCT"])
        if not doc.get("dates"):
            continue
        first = min(doc["dates"])
        days = [day for day in recent_open_days(7, today) if first <= day <= last_session(ym)
                and doc.get("collection", {}).get(day, {}).get("status") != "complete"]
        try:
            collect_range(api, ym, cfg, days, repair_only=True)
        except KisError as exc:
            errors.append(exc)
    if errors:
        raise CollectionIncomplete("누락 복구 미완료: " + "; ".join(str(e) for e in errors),
                                   retryable=any(getattr(e, "retryable", False) for e in errors))


def collection_summary(targets, cfg, day):
    daily = {"expected_count": 0, "complete_count": 0}
    history = {"status": "complete", "incomplete_count": 0, "days": []}
    for ym in targets:
        states = load_doc(ym, cfg["PRODUCT"]).get("collection", {})
        current = states.get(day, {})
        for key in daily:
            daily[key] += current.get(key, 0)
        for previous_day, state in sorted(states.items()):
            if previous_day >= day or state.get("status") == "complete":
                continue
            expected, complete = state.get("expected_count", 0), state.get("complete_count", 0)
            history["days"].append({"expiry": ym, "date": previous_day,
                                    "expected_count": expected, "complete_count": complete})
            history["incomplete_count"] += max(0, expected - complete)
    if history["days"]:
        history["status"] = "incomplete"
    return daily, history


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--expiry", help="월물 YYYYMM")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--date", help="실제 거래일 YYYY-MM-DD")
    ap.add_argument("--heal", action="store_true", help="지정일 수집과 함께 최근 7일 누락분 복구")
    ap.add_argument("--force", action="store_true", help="장 마감 시각 검사만 생략")
    args = ap.parse_args()
    report = {"checked": kst_now().isoformat(timespec="seconds"), "status": "failed", "errors": [], "warnings": []}
    try:
        ym_arg = check_expiry(args.expiry) if args.expiry else None
        cfg, cal, now = load_config(), calendar_data(), kst_now()
        day = dt.date.fromisoformat(args.date) if args.date else now.date()
        if day > now.date():
            raise ValueError("미래 날짜는 수집할 수 없습니다")
        report["date"] = day.isoformat()
        if not open_day(day.isoformat(), cal):
            if args.date:
                raise ValueError("지정한 날짜는 거래일이 아닙니다")
            report["status"] = "closed"
            return 0
        if day == now.date() and now.hour < 16 and not args.force:
            raise ValueError("정규장 종가 수집은 16시 이후 실행하세요")
        if str(cal.get("updated", ""))[:10] != now.date().isoformat():
            raise ValueError("오늘의 휴장일 확인이 필요합니다. calendar_sync.py를 먼저 실행하세요")
        api = Kis()
        expiries = [ym_arg] if ym_arg else api.option_expiries()
        targets = expiries if ym_arg or args.all or cfg["MONTHS"] == "all" else expiries[:1 if cfg["MONTHS"] == "near" else 2]
        if not targets:
            raise KisError("월물 목록이 없습니다", retryable=True)
        jobs = [(ym, day.isoformat()) for ym in targets]
        if not ym_arg:
            jobs = closing_months(day.isoformat(), expiries) + jobs
            targets = [ym for ym, _ in jobs]
        errors = []
        for ym, date in jobs:
            try:
                collect_one(api, ym, cfg, date)
            except CollectionIncomplete as exc:
                print("미완료 종목만 한 번 더 확인합니다: " + str(exc))
                time.sleep(2)
                try:
                    collect_range(api, ym, cfg, [date], repair_only=True)
                except KisError as retry_error:
                    errors.append(retry_error)
            except KisError as exc:
                errors.append(exc)
        if args.heal or (not args.date and not ym_arg):
            try:
                heal_missing(api, targets, cfg, day.isoformat())
            except KisError as exc:
                report["warnings"].append(str(exc)[:1200])
        report["targets"] = targets
        report["daily"], report["history"] = collection_summary(targets, cfg, day.isoformat())
        if report["history"]["status"] == "incomplete":
            report["warnings"].insert(0, "과거 자료 %d건은 확인이 필요합니다. 기존 가격과 미완료 표시는 보존했습니다." %
                                      report["history"]["incomplete_count"])
        if errors:
            report["errors"] = [str(e)[:600] for e in errors]
            report["status"] = "incomplete"
            return 3 if any(getattr(e, "retryable", False) for e in errors) else 4
        report["status"] = "complete_with_warnings" if report["warnings"] else "complete"
        return 0
    except (ValueError, FileNotFoundError) as exc:
        report["errors"] = [str(exc)]
        return 2
    except KisError as exc:
        report["errors"] = [str(exc)[:600]]
        return 3 if getattr(exc, "retryable", False) else 4
    finally:
        atomic_json(Path(DATA) / "collection_status.json", report)
        print("수집 상태: " + report["status"])
        for message in report["errors"]:
            print(message)
        for message in report["warnings"]:
            print("주의: " + message)


if __name__ == "__main__":
    sys.exit(main())
