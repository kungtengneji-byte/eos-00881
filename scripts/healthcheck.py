"""收集與跑分的健康檢查。

  python -m scripts.healthcheck
  python -m scripts.healthcheck --days 15
  python -m scripts.healthcheck --schedule "5 1 * * 2-6"   # W4 排程用

回答一個問題：**已經該到齊的交易日，分數是正常的嗎？**

「該到齊」指檢查截止日（預設今天；排程執行時為該 cron 原定觸發的那天）
**之前**的交易日。截止日當天及之後的資料本來就還在收：當天 NAV 晚上才公布、
洗盤 W4 要隔日才補，拿它們來判異常只會天天誤報。W4 的排程常延遲十幾個小時，
晚上才跑時當天的快照已經由 W1 寫出，若不排除就會被當成「最新交易日」檢查
（2026-12-16 20:12 的失敗就是這樣來的）。

只讀 data/ 底下已經 commit 的檔案，不連外網 —— 所以在任何一份 clone 上
都跑得起來，也不會因為來源暫時掛掉而誤報。

## 什麼叫「不正常」

覆蓋率不足而不出分**不是**錯誤，是設計好的行為；非交易日有空快照也不是。
真正該警告的是「本來該有、卻安靜消失」的東西：

  * 交易日卻沒出分
  * 交易日的某個構面缺值（可得滿分不到 100）
  * 最新交易日落後太多天

這三種都不會讓收集器報錯 —— 這支腳本的存在就是為了讓它們不要靜悄悄地過去。
離開碼 0 代表一切正常，1 代表有發現，方便排程直接判讀。
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from typing import Any

from eos import schedule, store

MARKET = "TWMARKET"
ETF = "00881"
FULL = 100.0


def _snap(inst: str, day: date) -> dict[str, Any]:
    return store.load(inst, day) or {}


def _field(snap: dict[str, Any], name: str) -> dict[str, Any]:
    return (snap.get("fields") or {}).get(name) or {}


def is_trading_day(snap: dict[str, Any]) -> bool:
    """有大盤收盤才算交易日。與 store.write_series_index 的 presence_field 同一條慣例。"""
    return _field(snap, "taiex").get("status") in ("ok", "stale")


def _missing_dims(block: dict[str, Any]) -> list[str]:
    return sorted(k for k, v in (block.get("dimensions") or {}).items()
                  if v.get("earned") is None)


def _line(label: str, block: dict[str, Any]) -> str:
    if not block:
        return f"{label}：無資料"
    score = block.get("eos") if block.get("published") else "--"
    avail = block.get("available")
    miss = _missing_dims(block)
    out = (f"{label}：{score}　可得 {avail:.0f}" if avail is not None
           else f"{label}：{score}")
    if block.get("published"):
        out += f"　{block.get('rating', '')}"
    else:
        out += "　未出分"
    if miss:
        out += f"　缺 {', '.join(miss)}"
    return out


def next_weekday(d: date) -> date:
    n = d + timedelta(days=1)
    while n.weekday() >= 5:
        n += timedelta(days=1)
    return n


def nav_due(d: date, before: date) -> bool:
    """d 的 NAV 在截止日之前是否該到了。

    國泰投信擋 GitHub 後，NAV 靠證交所 MIS 的「前一營業日淨值」，d 的值要到
    下一個營業日才揭露。週六的 W4 檢查週五時，下一個營業日（週一）還沒到，
    缺值是必然的，不算異常；週二的 W4 再檢查就是真的缺。
    """
    return next_weekday(d) <= before


def check(days: int, before: date | None = None) -> tuple[list[str], list[str]]:
    """回傳 (報告行, 警告行)。

    before 是檢查截止日：只有早於它的交易日才判異常，預設今天。
    """
    report: list[str] = []
    warn: list[str] = []
    if before is None:
        before = date.today()

    market_days = sorted(store.all_days(MARKET))
    if not market_days:
        return report, ["TWMARKET 沒有任何快照"]

    trading = [d for d in market_days if is_trading_day(_snap(MARKET, d))]
    if not trading:
        return report, ["沒有任何交易日的快照"]
    latest = trading[-1]

    report.append(f"最新交易日 {latest}（{MARKET} 共 {len(market_days)} 份快照，"
                  f"其中 {len(trading)} 個交易日）")
    gap = (date.today() - latest).days
    if gap > 4:
        warn.append(f"最新交易日是 {latest}，距今 {gap} 天 —— 收集器可能停了")

    # -- 最新交易日的三個模型 ------------------------------------------
    m = _snap(MARKET, latest)
    report.append("  " + _line("燈號", m.get("eos") or {}))
    report.append("  " + _line("洗盤", (m.get("eos") or {}).get("washout") or {}))
    e = _snap(ETF, latest)
    report.append("  " + _line(f"{ETF} EOS", e.get("eos") or {}))

    if latest >= before:
        report.append(f"  （{latest} 尚在收集中，資料還沒到齊，不列入異常檢查）")

    # -- 近 N 個交易日的異常（只看截止日之前、該到齊的）------------------
    window = [d for d in trading if d < before][-days:]
    for d in window:
        snap = _snap(MARKET, d)
        eos = snap.get("eos") or {}
        wash = eos.get("washout") or {}

        if not eos.get("published"):
            warn.append(f"{d} 是交易日卻沒有燈號分數（可得 {eos.get('available')}）")
        if wash:
            avail = wash.get("available")
            if avail is not None and avail < FULL:
                warn.append(f"{d} 洗盤可得滿分僅 {avail:.0f}，"
                            f"缺 {', '.join(_missing_dims(wash)) or '未知'}")

    # 00881 的 NAV 是最常延遲的一欄，單獨統計
    etf_days = [d for d in window if _snap(ETF, d)]
    nav_ok = sum(1 for d in etf_days
                 if _field(_snap(ETF, d), "nav").get("status") in ("ok", "stale"))
    report.append(f"近 {len(etf_days)} 個交易日的 {ETF} NAV：{nav_ok} 天取得")
    for d in etf_days:
        if _field(_snap(ETF, d), "nav").get("status") in ("ok", "stale"):
            continue
        if not nav_due(d, before):
            report.append(f"  （{d} 的 NAV 要等下一個營業日 {next_weekday(d)} "
                          f"才揭露，暫不列入異常）")
            continue
        warn.append(f"{d} 的 {ETF} NAV 缺值（折溢價構面 15 分不計分）")

    return report, warn


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="收集與跑分的健康檢查")
    ap.add_argument("--days", type=int, default=15, help="往回檢查幾個交易日")
    ap.add_argument("--before", help="檢查截止日 YYYY-MM-DD（不含），預設今天")
    ap.add_argument("--schedule",
                    help="觸發這一跑的 cron 字串；截止日取該 cron 原定觸發的台北日期，"
                         "不受排程延遲影響")
    args = ap.parse_args(argv)

    if args.before:
        before = date.fromisoformat(args.before)
    elif args.schedule:
        before = schedule.scheduled_day(args.schedule, datetime.now(schedule.TAIPEI))
    else:
        before = None
    report, warn = check(args.days, before)
    for line in report:
        print(line)

    print()
    if warn:
        print(f"發現 {len(warn)} 項異常：")
        for w in warn:
            print(f"  ! {w}")
        return 1
    print(f"近 {args.days} 個交易日未發現異常。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
