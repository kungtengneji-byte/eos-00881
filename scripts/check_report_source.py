"""對真實來源核對早報明細，不寫任何檔案。

  python -m scripts.check_report_source                 # 最近 2 個交易日
  python -m scripts.check_report_source --days 5
  python -m scripts.check_report_source --date 2026-12-22

回答兩個問題：

  1. MI_INDEX 的三張表還解析得出來嗎？成交統計總計和 FMTQIK 對得上嗎？
  2. 用 T86 排出來的法人排行，和證交所自己的 TWT38U（外資）、
     TWT44U（投信）、TWT43U（自營商）是同一個口徑嗎？

第 2 點是逐檔比淨買賣股數，不是只比名次。TWT43U 含權證、T86 這份不含，
所以只比兩邊都有的代號，另外列出「官方有、T86 沒有」的檔數。

離開碼 0 代表全部相符，1 代表有出入或抓不到。
"""

from __future__ import annotations

import argparse
import time
from datetime import date
from typing import Any

from eos import dayreport, stockflow, store
from sources import twse
from sources.base import SourceError, fetch_json, rows_of, to_float

INTERVAL = 5.0
BASE = "https://www.twse.com.tw/rwd/zh/fund"

# 端點 -> (法人, 代號欄, 淨買賣股數欄)。
# TWT38U 第一組是外陸資（不含外資自營商）；TWT43U 第三組是自行買賣＋避險合計。
OFFICIAL = {
    "TWT38U": ("foreign", 1, 5),
    "TWT44U": ("trust", 1, 5),
    "TWT43U": ("dealer", 0, 10),
}


def parse_official(payload: dict[str, Any], day: date, endpoint: str) -> dict[str, int]:
    """官方買賣超彙總表 -> {代號: 淨買賣股數}。日期不符當成沒有資料。"""
    _, code_col, net_col = OFFICIAL[endpoint]
    if str(payload.get("date", "")) != f"{day:%Y%m%d}":
        return {}
    out = {}
    for row in rows_of(payload, url=endpoint):
        if len(row) > net_col and to_float(row[net_col]) is not None:
            out[str(row[code_col]).strip()] = int(to_float(row[net_col]))
    return out


def compare(official: dict[str, int], nets: dict[str, list[int]], inst: str) -> dict[str, Any]:
    col = twse.INSTITUTIONS.index(inst)
    both = official.keys() & nets.keys()
    diff = {c: (official[c], nets[c][col]) for c in both if official[c] != nets[c][col]}
    # T86 有淨額、官方表卻沒有這一檔，也是口徑不同
    lost = [c for c, v in nets.items() if v[col] and c not in official]
    return {"compared": len(both), "diff": diff, "lost": lost,
            "only_official": len(official.keys() - nets.keys())}


def check_day(day: date) -> bool:
    ok = True
    print(f"\n== {day}")
    parsed, url = twse.fetch_market_report(day)
    if parsed is None:
        print(f"  MI_INDEX 尚未公布或休市：{url}")
        return False
    total = twse.turnover_amount(parsed["turnover"], "總計") / 1e8
    snap = ((store.load(dayreport.MARKET, day) or {}).get("fields") or {})
    fmtqik = (snap.get("market_turnover_100m") or {}).get("value")
    etf = twse.turnover_amount(parsed["turnover"], "ETF") / 1e8
    etf_sum = sum(e["amount"] or 0 for e in parsed["etfs"].values()) / 1e8
    print(f"  指數 {len(parsed['indices'])} 個　ETF {len(parsed['etfs'])} 檔")
    print(f"  成交統計總計 {total:,.4f} 億　每日檔的 FMTQIK {fmtqik} 億")
    print(f"  一般股票 {twse.turnover_amount(parsed['turnover'], '一般股票') / 1e8:,.4f} 億"
          f"　ETF {etf:,.4f} 億　逐檔加總 {etf_sum:,.4f} 億")
    if fmtqik is None or abs(total - fmtqik) > dayreport.FINAL_TOLERANCE_100M:
        print("  ! 總計與 FMTQIK 不符")
        ok = False
    for r in dayreport.sectors(parsed)["eight"]:
        print(f"    {r['label']} {r['close']} {r['change_pct']}%")

    nets = stockflow.load_day(day)
    if not nets:
        print("  ! data/stocks 沒有這一天的 T86")
        return False
    for endpoint, (inst, _, _) in OFFICIAL.items():
        time.sleep(INTERVAL)
        payload = fetch_json(f"{BASE}/{endpoint}?date={day:%Y%m%d}&response=json")
        official = parse_official(payload, day, endpoint)
        if not official:
            print(f"  ! {endpoint} 沒有 {day} 的資料")
            ok = False
            continue
        r = compare(official, nets, inst)
        same = not r["diff"] and not r["lost"]
        ok = ok and same
        print(f"  {endpoint} vs T86：比對 {r['compared']} 檔，不同 {len(r['diff'])} 檔，"
              f"官方缺 {len(r['lost'])} 檔，只在官方 {r['only_official']} 檔"
              f"　{'相符' if same else '有出入'}")
        for c, (a, b) in list(r["diff"].items())[:5]:
            print(f"    ! {c} 官方 {a:,} / T86 {b:,}")
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="對真實來源核對早報明細（不寫檔）")
    ap.add_argument("--days", type=int, default=2, help="最近幾個有 T86 的交易日")
    ap.add_argument("--date", help="只查這一天 YYYY-MM-DD")
    args = ap.parse_args(argv)

    days = ([date.fromisoformat(args.date)] if args.date
            else stockflow.available_days()[-args.days:])
    ok = True
    for i, day in enumerate(days):
        if i:
            time.sleep(INTERVAL)
        try:
            ok = check_day(day) and ok
        except SourceError as exc:
            print(f"  ! 來源失敗：{exc}")
            ok = False
    print("\n全部相符" if ok else "\n有出入或抓不到，見上方 ! 標記")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
