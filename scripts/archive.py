#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
만기가 지난 월물을 봉인해 백업으로 남긴다. 매일 수집 뒤에 자동으로 한 번 돈다.

만기 후 API 재조회 가능 여부에 의존하지 않도록 시세 사본을 보관한다.
개인 마킹·메모는 이 공개 보관본에 포함하지 않는다.

  archive/{YYMM}.json   공개 시세 보관본 (앱에서 다시 열 수 있음)
  archive/{YYMM}.xlsx   행사가마다 시트 1개인 엑셀 (앱 없이 그냥 열어 보는 용도)
  archive/INDEX.md      무엇이 언제 봉인됐는지 목록

한 번 봉인된 월물은 다시 건드리지 않는다. 다시 만들려면 --force.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import shutil
from collect import COMPLETE, NO_TRADE_CONFLICT
from expiry_notice import expiry_of
from public_data import public_doc, assert_public, atomic_json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
ARCH = os.path.join(ROOT, "archive")

RED, BLUE = "FFC8102E", "FF1B4FA8"


def fmt_strike(s):
    s = float(s)
    return ("%g" % s) if s % 1 else str(int(s))


def is_conflict(item):
    return item.get("status") == "invalid" and item.get("error") == NO_TRADE_CONFLICT


def seal_check(collection):
    """(봉인을 막는 미완료 수, 확인 필요로 함께 보관할 거래량 0 상충 수)."""
    blocking = conflicts = 0
    for state in collection.values():
        if state.get("status") == "complete":
            continue
        if not state.get("expected"):
            blocking += 1
            continue
        for identity in state["expected"]:
            item = state.get("contracts", {}).get(identity, {})
            if item.get("status") in COMPLETE:
                continue
            if is_conflict(item):
                conflicts += 1
            else:
                blocking += 1
    return blocking, conflicts


def this_month():
    n = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    return "%s%02d" % (str(n.year)[2:], n.month)


def write_xlsx(doc, marks, memos, path):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Border, Side, PatternFill, Alignment
    except ImportError:
        print("    openpyxl 이 없어 엑셀 봉인은 건너뜁니다 (json 은 남았습니다)")
        return False

    thin_r = Side(style="medium", color=RED)
    thin_b = Side(style="medium", color=BLUE)
    box_r = Border(left=thin_r, right=thin_r, top=thin_r, bottom=thin_r)
    box_b = Border(left=thin_b, right=thin_b, top=thin_b, bottom=thin_b)
    ul_r = Border(bottom=thin_r)
    ul_b = Border(bottom=thin_b)
    font_r = Font(bold=True, color=RED)
    font_b = Font(bold=True, color=BLUE)
    head_font = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="FFF2EFE7")
    conflict_fill = PatternFill("solid", fgColor="FFD9D9D9")  # 거래량 0 상충 — 확인 필요
    ref_font = Font(italic=True, color="FF8B8474")  # 거래 없는 날의 기준가 — 체결가가 아님

    idx = {fmt_strike(r["strike"]) + "|" + r["date"]: r for r in doc["rows"]}
    wb = Workbook()
    wb.remove(wb.active)

    for strike in doc["strikes"]:
        sk = fmt_strike(strike)
        ws = wb.create_sheet(sk)
        head = ["콜 시가", "콜 고가", "콜 저가", "콜 종가",
                "%s / %s" % (sk, doc.get("label", doc["expiry"])),
                "풋 시가", "풋 고가", "풋 저가", "풋 종가", "메모 1", "메모 2"]
        ws.append(head)
        for c in ws[1]:
            c.font, c.fill = head_font, head_fill
            c.alignment = Alignment(horizontal="center")

        for date in doc["dates"]:
            r = idx.get(sk + "|" + date) or {"c": [None] * 4, "p": [None] * 4,
                                             "memo1": "", "memo2": ""}
            k = doc["expiry"] + "|" + sk + "|" + date
            mm = memos.get(k)
            ws.append(r["c"][:4] + [date] + r["p"][:4] +
                      [mm[0] if mm else (r.get("memo1") or ""),
                       mm[1] if mm else (r.get("memo2") or "")])
            row = ws.max_row
            contracts = doc.get("collection", {}).get(date, {}).get("contracts", {})
            for side, first in (("c", 1), ("p", 6)):
                item = contracts.get(sk + "|" + side, {})
                if is_conflict(item):
                    for col in range(first, first + 4):
                        ws.cell(row=row, column=col).fill = conflict_fill
                ref = item.get("ref")
                if item.get("status") == "no_trade" and isinstance(ref, (int, float)):
                    for col in range(first, first + 4):
                        cell = ws.cell(row=row, column=col)
                        if cell.value is None:
                            cell.value, cell.font = ref, ref_font
            mk = marks.get(k) or {}
            for cid, col in (("cH", 2), ("cL", 3), ("pH", 7), ("pL", 8)):
                shape = mk.get(cid)
                if not shape:
                    continue
                cell = ws.cell(row=row, column=col)
                hi = cid.endswith("H")
                cell.font = font_r if hi else font_b
                cell.border = (box_r if hi else box_b) if shape == "box" else (ul_r if hi else ul_b)

        for col, w in (("A", 9), ("B", 9), ("C", 9), ("D", 9), ("E", 12),
                       ("F", 9), ("G", 9), ("H", 9), ("I", 9), ("J", 26), ("K", 26)):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"

    wb.save(path)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="이미 봉인된 월물도 다시 만든다")
    ap.add_argument("--expiry", help="특정 월물만 (예: 2607)")
    args = ap.parse_args()

    os.makedirs(ARCH, exist_ok=True)
    # Public archives never open marks.json, even when run on the owner's PC.
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).date()
    sealed = []

    names = sorted(f[:-5] for f in os.listdir(DATA)
                   if len(f) == 9 and f.endswith(".json") and f[:4].isdigit())
    for ex in names:
        if args.expiry and ex != args.expiry:
            continue
        expiry = expiry_of(2000 + int(ex[:2]), int(ex[2:]))
        if expiry >= today:
            continue
        out_json = os.path.join(ARCH, ex + ".json")
        out_xlsx = os.path.join(ARCH, ex + ".xlsx")
        if os.path.exists(out_json) and not args.force:
            if not os.path.exists(out_xlsx):
                previous = json.loads(Path(out_json).read_text(encoding="utf-8"))
                assert_public(previous, out_json)
                write_xlsx(public_doc(previous), {}, {}, out_xlsx)
            continue

        doc = json.loads((Path(DATA) / (ex + ".json")).read_text(encoding="utf-8"))
        assert_public(doc, ex)
        blocking, conflicts = seal_check(doc.get("collection", {}))
        if blocking:
            print("  %s 수집 미완료 %d건 — 봉인하지 않습니다" % (ex, blocking))
            continue
        if not doc.get("dates") or max(doc["dates"]) < expiry.isoformat():
            print("  %s 최종거래일 기록이 없습니다 — 봉인하지 않습니다" % ex)
            continue
        doc = public_doc(doc)
        doc["sealed"] = datetime.datetime.now(
            datetime.timezone(datetime.timedelta(hours=9))).isoformat(timespec="seconds")
        if args.force and os.path.exists(out_json):
            backup = os.path.join(ROOT, ".private", "archive-backups", doc["sealed"].replace(":", "-"))
            os.makedirs(backup, exist_ok=True)
            shutil.copy2(out_json, backup)
            if os.path.exists(out_xlsx):
                shutil.copy2(out_xlsx, backup)
        atomic_json(out_json, doc)
        ok = write_xlsx(doc, {}, {}, out_xlsx)
        sealed.append((ex, doc, ok))
        print("  공개 시세 봉인 %s — 거래일 %d일, 행사가 %d개" % (ex, len(doc["dates"]), len(doc["strikes"])))
        if conflicts:
            print("    거래량 0 상충 %d건은 기존 값과 확인 필요 표시를 함께 보관했습니다 (엑셀 회색 칸)" % conflicts)

    write_index()
    if not sealed:
        print("새로 봉인할 월물이 없습니다.")
    return 0


def write_index():
    rows = []
    for f in sorted(os.listdir(ARCH)):
        if not f.endswith(".json"):
            continue
        d = json.loads((Path(ARCH) / f).read_text(encoding="utf-8"))
        assert_public(d, f)
        rows.append("| %s | %s | %d일 | %s ~ %s | %s | %s |" % (
            d["expiry"], d.get("label", ""), len(d.get("dates", [])),
            (d.get("dates") or [""])[0], (d.get("dates") or [""])[-1],
            "%d건" % len(d.get("marks", {})),
            (d.get("sealed") or "")[:10]))
    body = ["# 봉인된 월물", "",
            "공개 시세 보관본입니다. 개인 마킹·메모는 Firebase 개인 저장소와 개인 백업 파일에 보관합니다.",
            "`.json` 은 앱의 **데이터 불러오기** 로 열 수 있고, `.xlsx` 는 그냥 엑셀로 열면 됩니다.", "",
            "| 월물 | 이름 | 거래일 | 기간 | 마킹 | 봉인일 |",
            "|---|---|---|---|---|---|"] + rows + [""]
    (Path(ARCH) / "INDEX.md").write_text("\n".join(body), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
