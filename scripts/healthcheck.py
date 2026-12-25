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

只讀 data/ 與 raw/twse_mis/ 底下已經 commit 的檔案，不連外網 —— 所以在任何
一份 clone 上都跑得起來，也不會因為來源暫時掛掉而誤報。

## 什麼叫「不正常」

覆蓋率不足而不出分**不是**錯誤，是設計好的行為；非交易日有空快照也不是。
真正該警告的是「本來該有、卻安靜消失」的東西：

  * 交易日卻沒出分
  * 交易日的某個構面缺值（可得滿分不到 100）
  * 最新交易日之後，有好幾個平日既沒有大盤資料、也看不出是休市

這三種都不會讓收集器報錯 —— 這支腳本的存在就是為了讓它們不要靜悄悄地過去。
離開碼 0 代表一切正常，1 代表有發現，方便排程直接判讀。

## 國定假日怎麼認

不維護行事曆（每年要更新，颱風假也不在裡面），改從收到的資料推
（見 business_day）。收集器在假日照常會跑，所以假日留下的是「大盤來源答覆了、
但沒有當天的資料」，跟「根本沒收到」分得開。
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from typing import Any

from eos import schedule, store

MARKET = "TWMARKET"
ETF = "00881"
FULL = 100.0
MIS_CACHE = store.ROOT / "raw" / "twse_mis"

# 最新交易日與今天之間，有這麼多個平日看不出是休市，就當收集器可能停了。
# 春節前有兩天「市場無交易、僅辦理結算交割」，證交所 MIS 可能照常換檔，
# 會被當成營業日；設 3 才不會在那段期間誤報。
MAX_UNEXPLAINED_WEEKDAYS = 3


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


def mis_file_days(inst: str) -> set[date]:
    """證交所 MIS 揭露檔出過哪幾天（檔名 etf_YYYYMMDD.json，由 collect.part_nav 存下）。

    揭露檔只在營業日換日期，所以某天有檔案，就代表那天是營業日。
    """
    out: set[date] = set()
    d = MIS_CACHE / inst
    for p in d.glob("etf_*.json") if d.exists() else ():
        try:
            out.add(datetime.strptime(p.stem.removeprefix("etf_"), "%Y%m%d").date())
        except ValueError:
            continue
    return out


def business_day(d: date, mis_days: set[date]) -> bool | None:
    """d 是不是營業日：True 是，False 休市，None 還看不出來。

    營業日的證據有三種，任一種成立就算：有大盤收盤、MIS 揭露檔出過當天、
    00881 有當天的 NAV。後兩種來自不同的主機，證交所主站回空資料時仍然認得出來。

    沒有證據時，大盤來源「答覆了但沒有當天」才當休市；快照不存在、或來源失敗
    而沒有這個欄位，就是不知道。今天早上還沒收盤時也會長得像休市，所以呼叫端
    只能拿 True 當作今天的結論。
    """
    market = _snap(MARKET, d)
    if is_trading_day(market) or d in mis_days or _has_nav(_snap(ETF, d)):
        return True
    if d.weekday() >= 5 or _field(market, "taiex").get("status") == "missing":
        return False
    return None


def _has_nav(snap: dict[str, Any]) -> bool:
    return _field(snap, "nav").get("status") in ("ok", "stale")


def _between(a: date, b: date) -> list[date]:
    """a 與 b 之間的每一天，兩端都不含。"""
    return [a + timedelta(days=i) for i in range(1, (b - a).days)]


def nav_due(d: date, before: date, mis_days: set[date]) -> bool:
    """d 的 NAV 在截止日（含）之前是否該到了。

    國泰投信擋 GitHub 後，NAV 靠證交所 MIS 的「前一營業日淨值」，d 的值要到
    下一個營業日才揭露。所以要先看到 d 之後的營業日，缺值才算異常：
    週五的 NAV 在週六、連假前一天的 NAV 在整段連假裡，都還不該有。

    截止日當天是不是營業日，W4 跑的時候大盤還沒收盤，只能靠 MIS 換檔看出來。
    那一跑 MIS 剛好抓不到的話，會晚一個交易日才報，不會漏報。
    """
    return any(business_day(n, mis_days) is True
               for n in [*_between(d, before), before] if n > d)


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
    mis_days = mis_file_days(ETF)
    today = date.today()
    unexplained = [d for d in _between(latest, today)
                   if d.weekday() < 5 and business_day(d, mis_days) is not False]
    if len(unexplained) >= MAX_UNEXPLAINED_WEEKDAYS:
        warn.append(f"最新交易日是 {latest}，距今 {(today - latest).days} 天，"
                    f"其中 {len(unexplained)} 個平日沒有大盤資料也看不出是休市 "
                    f"—— 收集器可能停了")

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
    nav_ok = sum(1 for d in etf_days if _has_nav(_snap(ETF, d)))
    report.append(f"近 {len(etf_days)} 個交易日的 {ETF} NAV：{nav_ok} 天取得")
    for d in etf_days:
        if _has_nav(_snap(ETF, d)):
            continue
        if not nav_due(d, before, mis_days):
            report.append(f"  （{d} 的 NAV 要到下一個營業日才揭露，截至 {before} "
                          f"還沒看到下一個營業日，暫不列入異常）")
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
