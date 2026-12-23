"""早報明細：類股指數、成交統計、ETF 個別成交、三大法人個股排行。

每天早上 8 點的「台股大盤資金流向分析」報表原本自己去讀證交所網頁，
常拿到幾天前的舊副本（2026-12-22 的報表因此只有 52.4% 完整）。
這裡改由收集器直接抓、存成逐日檔，再組成一份網址固定的
data/market_report.json 給報表讀。

## 兩種檔

  data/report/YYYY-MM-DD.json   逐日原始值，一天一檔，不回頭改
  data/market_report.json       最新一個交易日的彙整，每次收集整份重算

彙整檔是由逐日檔、data/stocks/（T86）與每日快照算出來的，
任何一天都能重算，不是會漂移的滾動狀態。與 top5_streaks.json 同一套做法。

## 缺值與日期

每一段都帶自己的 as_of。當天沒有的段落標 missing 並留空，
**不拿前一天的頂替** —— 早報要防的正是「舊資料看起來像當天」。

## 定版

下午 3 點半以前的成交金額還會再變（外幣 ETF 要等當日匯率、盤後交易也還沒
併入）：2026-12-22 15:28 讀到 7,260.05 億，晚上是 7,313.93 億。
所以 final 要兩個條件都成立：

  1. 「成交統計的總計」與「FMTQIK 成交金額」相差 0.01 億以內。
  2. 這一份是資料日 21:00 以後收的。

只有第 1 條不夠：兩支端點在盤後初值階段也會一致，2026-12-23 16:54 就是
兩邊都還停在 15:01 的 7,315.67 億而互相對得上。21:00 取自實測：
2026-12-18 那天 21:57 收到的已經是最後的值。證交所沒有公布定版時刻。
"""

from __future__ import annotations

import json
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Iterable

from eos import stockflow, store
from eos.streaks_core import SHARES_PER_LOT, is_etf
from sources.twse import (INSTITUTIONS, stock_institutional_url,
                          stock_prices_url, turnover_amount)

ROOT = Path(__file__).resolve().parent.parent
REPORTS = ROOT / "data" / "report"
LATEST = ROOT / "data" / "market_report.json"

MARKET = "TWMARKET"
E8 = 1e8
FINAL_TOLERANCE_100M = 0.01
FINAL_AFTER = time(21, 0)      # 台北時間；workflow 與本機都設 Asia/Taipei

TOP_STOCKS = 20          # 每個法人、每一側列幾檔
TOP_ETFS = 15            # 成交背離規格要前 15 名
HISTORY_DAYS = 10        # 前 5 日基準要用，多留幾天給中間有缺的情況

# 報表讀取端超過約 3.9 萬字會截斷，彙整檔必須明顯小於它（tests 會檢查）
MAX_CHARS = 38_000

# 報表〈上市八大類股強弱〉用的八個指數，左邊是報表上的簡稱
EIGHT_SECTORS = (
    ("金融", "金融保險類指數"), ("營建", "建材營造類指數"),
    ("造紙", "造紙類指數"), ("紡織", "紡織纖維類指數"),
    ("食品", "食品類指數"), ("塑化", "塑膠化工類指數"),
    ("泥窯", "水泥窯製類指數"), ("機電", "機電類指數"),
)

# 排行用的法人與 T86 欄位。外資取「外陸資（不含外資自營商）」，
# 與證交所 TWT38U 的第一組、BFI82U 的外資列同一口徑。
RANK_COLUMNS = (("foreign", "外資", INSTITUTIONS.index("foreign")),
                ("trust", "投信", INSTITUTIONS.index("trust")),
                ("dealer", "自營商", INSTITUTIONS.index("dealer")))


# ---------------------------------------------------------------- 逐日檔

def day_path(day: date) -> Path:
    return REPORTS / f"{day.isoformat()}.json"


def save_day(day: date, parsed: dict[str, Any], *, url: str) -> Path:
    p = day_path(day)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"trade_date": day.isoformat(),
               "collected_at": datetime.now().isoformat(timespec="seconds"),
               "source": "TWSE MI_INDEX", "url": url, **parsed}
    p.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                 encoding="utf-8")
    return p


def load_day(day: date) -> dict[str, Any] | None:
    p = day_path(day)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def available_days() -> list[date]:
    days = []
    for p in REPORTS.glob("*.json") if REPORTS.exists() else ():
        try:
            days.append(date.fromisoformat(p.stem))
        except ValueError:
            continue
    return sorted(days)


def _market_value(day: date, name: str) -> Any:
    f = ((store.load(MARKET, day) or {}).get("fields") or {}).get(name) or {}
    return f.get("value") if f.get("status") in ("ok", "stale") else None


def _is_trading_day(day: date) -> bool:
    return _market_value(day, "taiex") is not None


def _100m(yuan: int | None) -> float | None:
    return None if yuan is None else round(yuan / E8, 4)


def collected_late_enough(day: date, raw: dict[str, Any] | None) -> bool:
    at = (raw or {}).get("collected_at")
    return bool(at) and datetime.fromisoformat(at) >= datetime.combine(day, FINAL_AFTER)


def is_final(day: date, raw: dict[str, Any] | None) -> bool:
    """兩邊總計相符、而且是資料日 21:00 以後收的，才算定版。缺任一邊都不算。"""
    if not collected_late_enough(day, raw):
        return False
    total = turnover_amount((raw or {}).get("turnover") or [], "總計")
    fmtqik = _market_value(day, "market_turnover_100m")
    if total is None or fmtqik is None:
        return False
    # 先四捨五入到元再比，避免億元浮點數的尾差落在門檻上
    return abs(total - round(fmtqik * E8)) <= FINAL_TOLERANCE_100M * E8


def pending_days(wanted: Iterable[date]) -> list[date]:
    """還沒有逐日檔、或有但尚未定版的交易日。給 W4 回補用。"""
    return [d for d in sorted(wanted)
            if _is_trading_day(d) and not is_final(d, load_day(d))]


# ---------------------------------------------------------------- 彙整

def _trading_days_until(end: date, limit: int) -> list[date]:
    """end 當日（含）往前最多 limit 個交易日，由新到舊。"""
    out = [end] if _is_trading_day(end) else []
    for d in store.days_before(MARKET, end, limit * 3):
        if len(out) >= limit:
            break
        if _is_trading_day(d):
            out.append(d)
    return out[:limit]


def _turnover_row(day: date) -> dict[str, Any]:
    raw = load_day(day)
    rows = (raw or {}).get("turnover") or []
    fmtqik = _market_value(day, "market_turnover_100m")
    return {
        "date": day.isoformat(),
        "stock_100m": _100m(turnover_amount(rows, "一般股票")),
        "etf_100m": _100m(turnover_amount(rows, "ETF")),
        "total_100m": _100m(turnover_amount(rows, "總計")),
        "fmtqik_100m": None if fmtqik is None else round(fmtqik, 4),
        "final": is_final(day, raw),
    }


def sectors(raw: dict[str, Any]) -> dict[str, Any]:
    rows = raw["indices"]
    by_name = {r["name"]: r for r in rows}
    eight = [{"label": label, **by_name[name]}
             for label, name in EIGHT_SECTORS if name in by_name]
    # 缺漲跌幅的排最後，不當成 0% 插進中間
    eight.sort(key=lambda r: (r["change_pct"] is None, -(r["change_pct"] or 0)))
    return {"eight": eight,
            "all": [r for r in rows if r["name"].endswith("類指數")]}


def _etfs(raw: dict[str, Any], prev: dict[str, Any] | None) -> list[dict[str, Any]]:
    before = (prev or {}).get("etfs") or {}
    rows = sorted(((c, e) for c, e in raw["etfs"].items() if e["amount"]),
                  key=lambda x: (-x[1]["amount"], x[0]))[:TOP_ETFS]
    out = []
    for i, (code, e) in enumerate(rows, 1):
        old = (before.get(code) or {}).get("amount")
        out.append({"rank": i, "code": code, "name": e["name"],
                    "amount_100m": round(e["amount"] / E8, 2),
                    "prev_100m": None if old is None else round(old / E8, 2),
                    "close": e["close"], "change_pct": e["change_pct"]})
    return out


def _rankings(day: date) -> dict[str, Any]:
    """三大法人個股買賣超排行，由 T86 以程式排序。

    單位是張；金額是「淨股數 × 當日收盤」的估算，不是證交所公布值。
    """
    nets = stockflow.load_day(day) or {}
    if not nets:
        return {"status": "missing", "as_of": None}
    names = stockflow.load_names()
    prices = stockflow.load_price_day(day) or {}

    def row(i: int, code: str, shares: int) -> dict[str, Any]:
        close, pct = (prices.get(code) or [None, None])[:2]
        return {"rank": i, "code": code, "name": names.get(code, code),
                "etf": is_etf(code),
                "lots": round(shares / SHARES_PER_LOT),
                "est_100m": None if close is None else round(shares * close / E8, 2),
                "close": close,
                "change_pct": None if pct is None else round(pct * 100, 2)}

    out: dict[str, Any] = {"status": "ok", "as_of": day.isoformat()}
    for key, label, col in RANK_COLUMNS:
        side = [(c, v[col]) for c, v in nets.items() if v[col]]
        buy = sorted((x for x in side if x[1] > 0), key=lambda x: (-x[1], x[0]))
        sell = sorted((x for x in side if x[1] < 0), key=lambda x: (x[1], x[0]))
        out[key] = {"label": label,
                    "buy": [row(i, c, n) for i, (c, n) in enumerate(buy[:TOP_STOCKS], 1)],
                    "sell": [row(i, c, n) for i, (c, n) in enumerate(sell[:TOP_STOCKS], 1)]}
    return out


def _checks(day: date, raw: dict[str, Any]) -> list[dict[str, Any]]:
    """能互相對帳的都對一次，結果寫進檔案，讀的人不用自己驗。"""
    def one(name: str, a: float | None, b: float | None, tol: float) -> dict[str, Any]:
        diff = None if a is None or b is None else round(a - b, 4) + 0.0   # 去掉 -0.0
        return {"name": name, "a": a, "b": b, "diff": diff,
                "ok": diff is not None and abs(diff) <= tol}

    rows = raw["turnover"]
    total = turnover_amount(rows, "總計")
    parts = sum(r["amount"] or 0 for r in rows if r["item"][:1].isdigit())
    index = next((r["close"] for r in raw["indices"]
                  if r["name"] == "發行量加權股價指數"), None)
    # 外幣計價的 ETF 逐檔金額是原幣、成交統計已換算成台幣，因此只求接近
    etf_sum = sum(e["amount"] or 0 for e in raw["etfs"].values())
    return [
        one("成交統計總計 vs FMTQIK 成交金額（億）", _100m(total),
            _market_value(day, "market_turnover_100m"), FINAL_TOLERANCE_100M),
        one("成交統計各項加總 vs 總計（億）", _100m(parts), _100m(total), FINAL_TOLERANCE_100M),
        one("ETF 逐檔加總 vs 成交統計 ETF（億）", _100m(etf_sum),
            _100m(turnover_amount(rows, "ETF")), 1.0),
        one("加權指數 MI_INDEX vs FMTQIK（點）", index, _market_value(day, "taiex"), 0.005),
    ]


def build_report(end: date) -> dict[str, Any] | None:
    raw = load_day(end)
    if raw is None:
        return None
    days = _trading_days_until(end, HISTORY_DAYS)
    prev_day = next((d for d in days if d < end), None)
    prev = load_day(prev_day) if prev_day else None
    return {
        "trade_date": end.isoformat(),
        "collected_at": raw["collected_at"],
        "final": is_final(end, raw),
        "prev_trade_date": prev_day.isoformat() if prev_day else None,
        "sources": {"mi_index": stock_prices_url(end), "t86": stock_institutional_url(end)},
        "notes": [
            "final=true 才算定版：資料日 21:00 後收集，且成交統計總計與 FMTQIK 成交金額相差 0.01 億以內",
            "外資不含外資自營商（同 TWT38U 第一組）；自營商為自行買賣＋避險合計（同 TWT43U 第三組）；皆不含權證",
            "est_100m 為淨買賣股數乘當日收盤的估算，不是證交所公布的金額",
            "null 代表證交所沒有這個值，不是 0",
        ],
        "checks": _checks(end, raw),
        "sectors": {"as_of": end.isoformat(), **sectors(raw)},
        "turnover": {"as_of": end.isoformat(),
                     "items": [r for r in raw["turnover"] if r["amount"]],
                     "history": [_turnover_row(d) for d in days]},
        "etf_top": {"as_of": end.isoformat(), "rows": _etfs(raw, prev)},
        "rankings": _rankings(end),
    }


def write_report() -> Path | None:
    """以最新一個有逐日檔的交易日重算彙整檔。還沒有任何逐日檔就不寫。"""
    days = available_days()
    rep = build_report(days[-1]) if days else None
    if rep is None:
        return None
    LATEST.write_text(json.dumps(rep, ensure_ascii=False, separators=(",", ":")),
                      encoding="utf-8")
    return LATEST
