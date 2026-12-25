"""每日收集協調器。

  python collect.py --window w1              # 台股收盤窗
  python collect.py --window w2 --date 2026-09-24
  python collect.py --window w4              # 回補過去 N 天的缺值
  python collect.py --window all             # 一次跑完（手動補救用）

四個窗對應資料實際可得的時間，不是硬要湊整點：

  W1 交易日 15:10   TWSE 收盤（00881 與 Top10 成分股）、三大法人
  W2 交易日 19:30   國泰投信正式 NAV 與成分股權重（常延遲，21:30 再試一次）
  W3 次日 05:30     美股前一時段收盤與風險指標
  W4 次日 09:00     回補過去 N 天仍缺的欄位

設計原則：
  * 每個部件（part）獨立 try/except。一個來源掛掉只讓該部件的欄位變成
    UNAVAILABLE，其餘照常收 —— 不讓單一來源拖垮整天的收集。
  * 所有部件都是冪等的。重跑同一個窗不會造成重複或資料損壞。
  * 寫入一律走 store.merge_fields，永不把已取得的值降級成缺值。
"""

from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import yaml

from eos import (dayreport, engine, export, marketflow, schedule, sectorflow,
                 series as series_mod, stockflow, store, summary, usmap, washout)
from eos.models import Field, Status
from eos.rubric import Rubric
from sources import cathay, taifex, twse, twse_mis, yahoo
from sources.base import SourceError, fetch_json

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"
CONFIG_DIR = ROOT / "config" / "instruments"

# constituents 同時排在 W1 與 W2 是刻意的：
#   W1（15:15）時國泰投信多半還是前一日權重，算出來的加權貢獻會標 STALE，
#   但已足以讓覆蓋率達 85 而出「暫定」分數 —— 否則收盤後要等到 19:35 才看得到任何分數。
#   W2（19:35）當日權重發布後再收一次，合併規則會用 OK 覆蓋掉 STALE。
PARTS_BY_WINDOW = {
    "w1": ("prices", "institutional", "constituents"),
    "w2": ("nav", "constituents"),
    "w3": ("overseas",),
}

# 大盤沒有 NAV 與成分股，改收大盤指數、融資餘額與期貨未平倉。
# 期貨同時排在 W1 與 W2：期交所 15:00 後先出次級值，定版較晚，
# W2 再抓一次讓合併規則以較新的覆蓋。
PARTS_BY_WINDOW_MARKET = {
    "w1": ("market_index", "market_institutional", "market_margin",
           "market_futures", "market_stocks", "market_breadth", "market_pcratio",
           "market_report"),
    # 融資同時排在 W2：MI_MARGN 要當天晚上才發布，W1 的 15:15 一定抓不到。
    # 2026-09-25 起連續四週的 margin 都是缺值就是因為只排在 W1。
    # 成交金額、逐檔法人與早報明細也在 W2 再收一次：W1 準時跑的話，這三項都還沒
    # 定案。2026-12-22 15:28 讀到的成交金額是 7,260.05 億，晚上是 7,313.93 億；
    # T86 在同一時間還是空的。只排 W1 就會讓隔天早上 8 點的報表缺法人排行。
    # 順序有意義：market_report 的定版判斷要拿剛更新的成交金額來比。
    "w2": ("market_index", "market_futures", "market_pcratio", "market_margin",
           "market_stocks", "market_report"),
    "w3": ("market_overseas",),
}


# 洗盤模型多要、而且是「抓得到的」欄位。其餘輸入（收盤位置、均線、
# 三日累計、同向家數…）都由既有欄位推導，不是抓來的，**不可以列進回補閘門**：
# 它們不會被寫成 fields，列進去會讓每一天都判成缺值，天天重抓整個視窗。
WASHOUT_FETCHED_INPUTS = ("margin_change_100m", "advance_ratio_pct", "txo_pc_oi_pct")


def windows_for(cfg: dict) -> dict[str, tuple[str, ...]]:
    return PARTS_BY_WINDOW_MARKET if cfg.get("kind") == "market" else PARTS_BY_WINDOW


def rubric_for(cfg: dict) -> Rubric:
    path = cfg.get("rubric")
    return Rubric.load(ROOT / path) if path else Rubric.load()


def washout_rubric_for(cfg: dict) -> Rubric | None:
    """洗盤假說是掛在大盤上的第二份 rubric，不是另一個標的。

    它跟燈號共用同一份每日快照（法人、融資、期貨、指數全部重疊），
    分成兩個 instrument 只會讓同一天的資料抓兩次、存兩份。
    """
    path = cfg.get("washout_rubric")
    return Rubric.load(ROOT / path) if path else None


# ---------------------------------------------------------------- 設定

def load_config(instrument: str) -> dict[str, Any]:
    path = CONFIG_DIR / f"{instrument}.yaml"
    if not path.exists():
        raise SystemExit(f"找不到標的設定：{path}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 原始資料快取

def month_cache_path(stock_no: str, yyyymm: str) -> Path:
    return RAW / "twse" / stock_no / f"STOCK_DAY_{yyyymm}.json"


# TWSE 對連續請求會限流。C 構面一次要抓 10 檔成分股，沒有節流會被擋，
# 而且被擋的表現是回傳空資料而不是錯誤 —— 那會靜默地變成「成分股無報酬」。
TWSE_MIN_INTERVAL = 3.0
_last_twse_call = 0.0


def _throttle_twse() -> None:
    global _last_twse_call
    wait = TWSE_MIN_INTERVAL - (time.monotonic() - _last_twse_call)
    if wait > 0:
        time.sleep(wait)
    _last_twse_call = time.monotonic()


def _month_covers(path: Path, day: date) -> bool:
    """快取的月檔已經涵蓋到這一天了嗎？

    判斷的是「最後一筆日期有沒有到 day」，不是「day 在不在裡面」。
    非交易日永遠不會出現在月檔裡 —— 用「在不在」判斷的話，
    每個週末的每一次收集都會為 00881 加十檔成分股白白重抓十一次。
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    dates = [str(row[0]).strip() for row in (payload.get("data") or []) if row]
    if not dates:
        return False
    # 民國年格式排序即日期排序（同一個月內，零填補的 MM/DD）
    return max(dates) >= f"{day.year - 1911}/{day.month:02d}/{day.day:02d}"


def ensure_month(stock_no: str, day: date, *, force: bool) -> None:
    """抓取並快取該月日線。當月檔會持續增長，所以缺當天就重抓。

    **不可以只用 `path.exists()` 判斷。** 月檔一旦建立就不再更新的話，
    回補窗（W4，force=False）永遠讀到 W1 當天 15:15 抓下來的那一份 ——
    而 TWSE 當天的日線那時候常常還沒進去。結果是每天的收盤都要等到
    T+2 早上才補得回來，遇到週五就拖到下週二（W4 的 cron 是週二到週六）。
    2026-12-11（週五）的 00881 收盤就是這樣在網頁上缺了整個週末。

    改成「快取還沒涵蓋到這一天就重抓」：涵蓋到之後不再打 API，
    真的缺那一天才去要，正好是回補窗需要的行為。

    週末直接跳過。月檔永遠不會有週六日，不排除的話每個週末的每一次
    收集都會為 00881 加十檔成分股白白重抓十一次 —— 而 TWSE 被打太快時
    是回傳空資料而不是錯誤，多餘的請求是有代價的。
    （國定假日仍會多抓一輪，一年幾次，不值得為它維護一份行事曆。）
    """
    yyyymm = f"{day:%Y%m}"
    path = month_cache_path(stock_no, yyyymm)
    if path.exists() and not force:
        if _month_covers(path, day) or day.weekday() >= 5:
            return
    _throttle_twse()
    payload = fetch_json(twse.stock_day_url(stock_no, yyyymm))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def load_all_bars(stock_no: str) -> list:
    bars = []
    d = RAW / "twse" / stock_no
    for f in sorted(d.glob("STOCK_DAY_*.json")):
        bars.extend(twse.parse_stock_day(json.loads(f.read_text(encoding="utf-8")),
                                         url=str(f)))
    return bars


def load_dividends(stock_no: str) -> dict[date, float]:
    p = RAW / "twse" / stock_no / "EXRIGHT.json"
    if not p.exists():
        return {}
    return twse.parse_dividends(json.loads(p.read_text(encoding="utf-8")),
                                stock_no, url=str(p))


# ---------------------------------------------------------------- 部件

def part_prices(cfg: dict, day: date, *, force: bool) -> dict[str, Field]:
    """00881 自身的收盤與所有含息技術指標（B 構面 + F1 量比）。"""
    inst = cfg["instrument"]
    ensure_month(inst, day, force=force)
    bars = load_all_bars(inst)
    rows = series_mod.build(bars, load_dividends(inst))
    idx = {r["date"]: i for i, r in enumerate(rows)}
    key = day.isoformat()
    src = "TWSE STOCK_DAY"
    url = twse.stock_day_url(inst, f"{day:%Y%m}")

    if key not in idx:
        note = "TWSE 尚未發布該日資料（休市或收盤資料未更新）"
        return {n: Field.missing(n, source=src, url=url, note=note)
                for n in ("close", "volume_lots", "turnover_100m", "rsi14", "rv20",
                          "drawdown20", "volume_ratio", "day_direction",
                          "close_adj_gt_ma20", "ma20_gt_ma60",
                          "close_adj_gt_ma120", "ret60_positive")}

    i = idx[key]
    row = rows[i]
    values: dict[str, Any] = {
        "close": row["close"], "open": row["open"], "high": row["high"], "low": row["low"],
        "volume_lots": row["volume_lots"], "turnover_100m": row["turnover_100m"],
        "close_adj": row["close_adj"], "ma20": row["ma20"], "ma60": row["ma60"],
        "ma120": row["ma120"], "ret5": row["ret5"], "ret20": row["ret20"],
        "ret60": row["ret60"], "drawdown20": row["drawdown20"],
        "drawdown60": row["drawdown60"], "rsi14": row["rsi14"], "rv20": row["rv20"],
        "avg_vol20": row["avg_vol20"],
        **series_mod.to_rubric_inputs(rows, i),
    }
    out: dict[str, Field] = {}
    for name, value in values.items():
        if value is None:
            out[name] = Field.missing(name, source=src, url=url, note="序列長度不足或該欄無值")
        else:
            out[name] = Field(name=name, value=value, source=src, url=url,
                              as_of=key, status=Status.OK)
    return out


def part_institutional(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """三大法人（F2）與該標的自身的法人買賣超。"""
    out = twse.fetch_institutional(day)
    # rubric 的 F2 讀 institutional_net（億元）
    total = out["institutional_net_100m"]
    out["institutional_net"] = Field(
        name="institutional_net", value=total.value, source=total.source,
        url=total.url, as_of=total.as_of, status=total.status, note=total.note)
    try:
        out.update(twse.fetch_stock_institutional(cfg["instrument"], day))
    except SourceError as exc:
        for n in ("stock_foreign_net_lots", "stock_institutional_net_lots"):
            out[n] = Field.unavailable(n, "TWSE T86", twse.stock_institutional_url(day), str(exc))
    return out


def part_market_stocks(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """整個市場的逐檔法人買賣超，供〈連續買賣Top5〉使用。

    T86 一次就回傳全市場 1,300 餘檔，不需要逐檔打 API。
    結果存成獨立的逐日檔（data/stocks/）而不是塞進快照 ——
    1,300 筆明細塞進每日快照會讓快照從 30KB 變成 60KB，
    而且燈號模型完全用不到它們。
    """
    _throttle_twse()
    nets, names, url = twse.fetch_stock_institutional_all(day)
    if not nets:
        # TWSE 被限流時回空資料而不是錯誤；空的當天不該覆蓋掉已存的檔
        return {"stock_flow_count": Field.missing(
            "stock_flow_count", source="TWSE T86", url=url,
            note="回傳空資料（休市或被限流）")}
    stockflow.save_day(day, nets, names)

    # 參考價與漲跌：張數在不同價位之間不可比，金額才讀得出規模；
    # 漲跌則是產業資金輪動做「價格同向」確認用的。
    # 失敗不影響連續天數的計算，只是報表少一欄金額。
    try:
        _throttle_twse()
        prices, _ = twse.fetch_stock_prices(day)
        if prices:
            stockflow.save_prices(day, prices)
    except SourceError as exc:
        print(f"  [market_stocks] 參考價取得失敗（不影響連續判定）：{exc}")

    # 產業別對照幾乎不變，七天抓一次就夠 —— 每天抓是白費一個請求
    age = stockflow.industries_age_days(day)
    if age is None or age >= 7:
        try:
            industries, _ = twse.fetch_industries()
            if industries:
                stockflow.save_industries(day, industries)
                print(f"  [market_stocks] 更新產業別對照 {len(industries)} 家")
        except SourceError as exc:
            print(f"  [market_stocks] 產業別對照取得失敗：{exc}")

    return {"stock_flow_count": Field(
        name="stock_flow_count", value=len(nets), source="TWSE T86", url=url,
        as_of=day.isoformat(), status=Status.OK,
        note="當日有法人交易紀錄的檔數，明細存於 data/stocks/")}


def part_market_report(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """早報明細：類股指數、成交統計、ETF 個別成交（見 eos/dayreport.py）。

    完整的表存成獨立逐日檔 data/report/，快照只放三個彙總數字 ——
    快照若超過約 3.9 萬字，早報讀取端會把它截斷，連原本讀得到的欄位都會掉。
    """
    src = "TWSE MI_INDEX 大盤統計資訊"
    names = ("ms_stock_turnover_100m", "ms_etf_turnover_100m", "ms_total_turnover_100m")
    _throttle_twse()
    parsed, url = twse.fetch_market_report(day)
    if parsed is None:
        # 空的不存：不能讓「還沒公布」蓋掉已經收到的那一份
        return {n: Field.missing(n, source=src, url=url, note="尚未公布或休市")
                for n in names}
    dayreport.save_day(day, parsed, url=url)

    out: dict[str, Field] = {}
    for name, label in zip(names, ("一般股票", "ETF", "總計")):
        amount = twse.turnover_amount(parsed["turnover"], label)
        if amount is None:
            out[name] = Field.missing(name, source=src, url=url, note=f"查無「{label}」列")
            continue
        out[name] = Field(name=name, value=amount / 1e8, source=src, url=url,
                          as_of=day.isoformat(), status=Status.OK)
    return out


def part_nav(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """正式 NAV 與折溢價（A 構面）。

    國泰投信優先：一次回 30 個交易日，順帶回補近期缺漏，折溢價是發行商自己算的。
    它失敗或還沒有當天時才改用證交所 MIS（見 sources/twse_mis.py）——
    MIS 只有「前一營業日」一筆，日期推不出來就留白，不猜。
    """
    inst = cfg["instrument"]
    try:
        history, url = cathay.fetch_nav_history(inst)
        _cache(RAW / "cathay" / inst / f"nav30_{day.isoformat()}.json", history_json(history))
        got = cathay.nav_fields(history, day, url=url)
        if got["nav"].usable:
            return got
        cathay_note = "國泰投信尚無當日 NAV"
    except SourceError as exc:
        cathay_note = f"國泰投信失敗：{exc}"
    print(f"  [nav] {cathay_note}，改用證交所 MIS")

    # MIS 偶爾連續回 502 一兩分鐘（2026-12-14 實測），重試拉長一點
    payload = fetch_json(twse_mis.URL, retries=4, backoff=15.0)
    rec = twse_mis.find_record(payload, inst)
    if rec is not None:
        _cache(RAW / "twse_mis" / inst / f"etf_{rec.get('i')}.json", rec)
    got = twse_mis.nav_fields(payload, inst, day,
                              is_trading=_is_trading_day, close=_close_on(inst, day))
    return {k: f if f.usable else dataclasses.replace(f, note=f"{cathay_note}；{f.note}")
            for k, f in got.items()}


def _is_trading_day(d: date) -> bool | None:
    """以大盤快照判斷：有加權指數收盤是交易日，有快照卻沒有是休市。

    週末沒有快照視為休市；平日沒有快照就是不知道 —— 寧可讓 MIS 的 NAV
    留白，也不要把它寫到錯的日子。
    """
    snap = store.load("TWMARKET", d)
    if snap is None:
        return False if d.weekday() >= 5 else None
    status = ((snap.get("fields") or {}).get("taiex") or {}).get("status")
    return status in ("ok", "stale")


def _close_on(stock_no: str, d: date) -> float | None:
    """TWSE 日線快取裡 d 當天的收盤。"""
    for bar in load_all_bars(stock_no):
        if bar.date == d:
            return bar.close
    return None


def history_json(history: dict[date, dict[str, float | None]]) -> dict[str, Any]:
    return {d.isoformat(): v for d, v in sorted(history.items())}


def _cache(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


# 國泰投信權重抓不到時，最多沿用幾個日曆日前存下的快取。
# 原為 7 天；國泰自 2026-12-11 起每次都擋 runner，最新快取停在 12/11，
# 7 天到 12/18 就用完。前十大權重變動慢，2026-12-16 起放寬為 30 天試行一週，
# 沿用的值一律標 STALE。
WEIGHTS_MAX_AGE_DAYS = 30


def cached_weights(instrument: str, day: date) -> tuple[date | None, date | None, list]:
    """最近一份 day 當天或之前存下的權重快取 (快取日, 權重基準日, 成分股)。

    只往前找、不往後找：回補舊日子時不該拿到「未來」的權重。
    """
    from eos.models import Holding

    d = RAW / "cathay" / instrument
    best: tuple[date, Path] | None = None
    for p in d.glob("weights_*.json") if d.exists() else ():
        try:
            fd = date.fromisoformat(p.stem.removeprefix("weights_"))
        except ValueError:
            continue
        if fd > day or (day - fd).days > WEIGHTS_MAX_AGE_DAYS:
            continue
        if best is None or fd > best[0]:
            best = (fd, p)
    if best is None:
        return None, None, []
    try:
        raw = json.loads(best[1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, None, []
    as_of = date.fromisoformat(raw["as_of"]) if raw.get("as_of") else None
    holdings = [Holding(code=str(h["code"]), name=str(h.get("name", "")), weight=float(h["weight"]))
                for h in raw.get("holdings") or [] if h.get("code") and h.get("weight") is not None]
    holdings.sort(key=lambda h: h.weight, reverse=True)
    return best[0], as_of, holdings


def market_prices(day: date, *, force: bool) -> dict[str, list[float | None]]:
    """全市場當日收盤與漲跌幅（MI_INDEX），一次請求涵蓋全部成分股。

    TWMARKET 的 market_stocks 已經每天存一份到 data/stocks/px/，有就直接用；
    沒有（00881 比大盤先跑、或那一跑失敗）才自己抓一次並存起來。
    比逐檔抓月日線少九次請求，也不會因為月檔快取沒更新而整天缺收盤
    （2026-11-30、12-10、12-11 的 C 構面就是這樣缺掉的）。
    抓不到回空 dict，由呼叫端退回逐檔月日線。
    """
    cached = None if force else stockflow.load_price_day(day)
    if cached:
        return cached
    if day.weekday() >= 5:
        return {}
    try:
        _throttle_twse()
        prices, _ = twse.fetch_stock_prices(day)
    except SourceError as exc:
        print(f"  [constituents] 全市場收盤取得失敗，改逐檔：{exc}")
        return {}
    if not prices:
        return {}               # 休市或被限流：空的不存，免得蓋掉之後的正確檔
    stockflow.save_prices(day, prices)
    return {c: [v[0], v[1]] for c, v in prices.items()}


def part_constituents(cfg: dict, day: date, *, force: bool) -> dict[str, Field]:
    """Top10 加權報酬貢獻（WCR）與上漲家數（C 構面）。

    權重來自國泰投信當日公告，個股報酬來自 TWSE —— 兩邊都是官方，
    不使用第三方彙整網站，避免權重基準日與報價來源不一致。
    """
    inst = cfg["instrument"]
    top_n = int(cfg.get("top_n", 10))
    url = cathay.weights_url(cathay.fund_code_for(inst))
    fallback_note = ""
    try:
        as_of, holdings, url = cathay.fetch_weights(inst)
        fail_reason = "國泰投信未回傳成分股權重"
    except SourceError as exc:
        as_of, holdings = None, []
        fail_reason = f"國泰投信權重取得失敗：{exc}"

    if holdings:
        top = cathay.top_n(holdings, top_n)
        _cache(RAW / "cathay" / inst / f"weights_{day.isoformat()}.json",
               {"as_of": as_of.isoformat() if as_of else None,
                "holdings": [{"code": h.code, "name": h.name, "weight": h.weight} for h in top]})
    else:
        # 國泰投信自 2026-12-11 起對 GitHub runner 時常回 403。前十大權重
        # 短期內變動很小（台積電 12/10 44.80% → 12/15 44.49%），所以沿用
        # 最近一次存下的權重，並一律標 STALE，讓 UI 看得出不是當日權重。
        # 快取太舊（超過 WEIGHTS_MAX_AGE_DAYS 天）就寧可缺值，不拿舊權重硬算。
        cached_day, as_of, top = cached_weights(inst, day)
        if not top:
            return {n: Field.missing(n, source="國泰投信 cwapi", url=url, note=fail_reason)
                    for n in ("wcr", "breadth_count")}
        top = top[:top_n]
        fallback_note = f"{fail_reason}；沿用 {cached_day.isoformat()} 存下的權重"

    breakdown, details = holdings_breakdown(top, day, force=force)
    scored = len(breakdown)
    wcr = sum(b["contrib"] for b in breakdown)
    up = sum(1 for b in breakdown if b["ret"] > 0)

    src = "國泰投信權重 + TWSE 個股收盤"
    if scored < len(top):
        note = f"僅 {scored}/{len(top)} 檔取得報酬：" + "；".join(details[-3:])
        return {
            "wcr": Field.missing("wcr", source=src, url=url, note=note),
            "breadth_count": Field.missing("breadth_count", source=src, url=url, note=note),
        }
    # 國泰投信只提供「當日」權重快照，沒有歷史權重。回填歷史日時只能沿用
    # 目前的權重去套當天的個股報酬 —— 那是估計值，不是那天的實際加權貢獻。
    # 標成 STALE 而不是 OK：值仍可計分，但 UI 必須看得出它不是當日權重。
    stale = bool(fallback_note) or (as_of is not None and as_of != day)
    status = Status.STALE if stale else Status.OK
    note = f"權重基準日 {as_of.isoformat() if as_of else '未知'}"
    if stale:
        note += f"，非 {day.isoformat()} 當日權重；歷史日的加權貢獻為估計值"
    if fallback_note:
        note = f"{fallback_note}；{note}"

    as_of_str = (as_of or day).isoformat()
    return {
        "wcr": Field(name="wcr", value=wcr, source=src, url=url,
                     as_of=as_of_str, status=status, note=note),
        "breadth_count": Field(name="breadth_count", value=up, source=src, url=url,
                               as_of=as_of_str, status=status, note=note),
        # 保留每一檔的分解，前端才做得出「前十大持股」明細表。
        # 只存彙總數字的話，看到 WCR -0.24% 也不知道是誰拖累的。
        "top_holdings": Field(name="top_holdings", value=breakdown, source=src, url=url,
                              as_of=as_of_str, status=status, note=note),
    }


def holdings_breakdown(top, day: date, *, force: bool) -> tuple[list[dict[str, Any]], list[str]]:
    """逐檔算出當日漲跌幅與權重貢獻。回傳 (明細, 問題紀錄)。"""
    rows: list[dict[str, Any]] = []
    problems: list[str] = []
    market = market_prices(day, force=force)
    for h in top:
        px = market.get(h.code)
        if px and px[0] is not None and px[1] is not None and px[1] > -1:
            # MI_INDEX 的漲跌是對「參考價」算的，除權息當天也正確。
            cur, r = float(px[0]), float(px[1])
            rows.append({
                "code": h.code, "name": h.name, "weight": h.weight,
                "close": cur, "prev_close": round(cur / (1 + r), 2), "ret": r,
                "contrib": h.weight * r,
            })
            continue
        try:
            ensure_month(h.code, day, force=force)
            bars = load_all_bars(h.code)
        except SourceError as exc:
            problems.append(f"{h.code} 取得失敗：{exc}")
            continue
        by_date = {b.date: b for b in bars}
        dates = sorted(by_date)
        if day not in by_date:
            problems.append(f"{h.code} 無 {day} 收盤")
            continue
        i = dates.index(day)
        if i == 0:
            problems.append(f"{h.code} 無前一交易日可比")
            continue
        prev, cur = by_date[dates[i - 1]].close, by_date[day].close
        if not prev or cur is None:
            problems.append(f"{h.code} 收盤價缺值")
            continue
        r = cur / prev - 1
        rows.append({
            "code": h.code, "name": h.name, "weight": h.weight,
            "close": cur, "prev_close": prev, "ret": r,
            "contrib": h.weight * r,
        })
    return rows, problems


def part_overseas(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """海外科技（D）與風險環境（E）。一律取台股日 T-1 的美股時段。"""
    out: dict[str, Field] = {}
    for name in yahoo.CHANGE_FIELDS:
        out[name] = _safe_yahoo(name, day, as_change=True)
    for name in ("vix", "us10y"):
        out[name] = _safe_yahoo(name, day, as_change=False)

    # 匯率同時需要水準值與日變動；E3 讀的是變動
    symbol = yahoo.SYMBOLS["usdtwd"]
    url = yahoo.chart_url(symbol)
    try:
        s = yahoo.parse_chart(fetch_json(url), url=url)
        out["usdtwd"] = yahoo.to_field("usdtwd", symbol, s, as_change=False,
                                       target_day=day, url=url)
        out["twd_change"] = yahoo.to_field("twd_change", symbol, s, as_change=True,
                                           target_day=day, url=url)
    except SourceError as exc:
        for n in ("usdtwd", "twd_change"):
            out[n] = Field.unavailable(n, f"Yahoo Finance {symbol}", url, str(exc))
    return out


def _safe_yahoo(name: str, day: date, *, as_change: bool) -> Field:
    symbol = yahoo.SYMBOLS[name]
    url = yahoo.chart_url(symbol)
    try:
        return yahoo.fetch_field(name, day, as_change=as_change)
    except SourceError as exc:
        return Field.unavailable(name, f"Yahoo Finance {symbol}", url, str(exc))


# ---------------------------------------------------------------- 大盤部件

def part_market_index(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """加權指數、漲跌、成交值與開高低。TWSE 不提供漲跌幅，由指數與漲跌點數回推。

    盤中高低來自另一支端點（MI_5MINS_HIST）。兩支都是整月回傳，
    收盤欄位在 31 個交易日上實測完全一致，可以混用。
    盤中高是 F4 的分母與壓力2，缺了它 F4 就不計分。
    """
    _throttle_twse()
    out = twse.fetch_market_index(day)
    _throttle_twse()
    try:
        out.update(twse.fetch_taiex_ohlc(day))
    except SourceError as exc:
        url = twse.taiex_ohlc_url(f"{day:%Y%m}")
        for n in ("taiex_open", "taiex_high", "taiex_low"):
            out[n] = Field.unavailable(n, "TWSE MI_5MINS_HIST", url, str(exc))
    return out


def part_market_institutional(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """三大法人買賣超。外資現貨逐日淨額是波段切分的唯一輸入。"""
    _throttle_twse()
    out = twse.fetch_institutional(day)
    foreign = out["foreign_net_100m"]
    # 波段切分讀這個名字；與 00881 的欄位分開命名，避免兩個模型互相污染
    out["market_foreign_net_100m"] = Field(
        name="market_foreign_net_100m", value=foreign.value, source=foreign.source,
        url=foreign.url, as_of=foreign.as_of, status=foreign.status,
        note="上市外資及陸資（不含外資自營商）現貨買賣超")
    return out


def part_market_margin(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """融資餘額。F5 讀 2 日增減，散戶槓桿的代理指標。"""
    _throttle_twse()
    return twse.fetch_margin(day)


def part_market_futures(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """外資台指期未平倉。F3 讀 5 日淨額變化。"""
    return taifex.fetch_futures_oi(day)


def part_market_breadth(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """上漲／下跌家數與漲停／跌停（官方股票口徑）。洗盤模型的 W2b 與 W7b。"""
    _throttle_twse()
    return twse.fetch_breadth(day)


def part_market_pcratio(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """臺指選擇權買賣權比。洗盤模型的 W5b 讀未平倉比。"""
    return taifex.fetch_pc_ratio(day)


def part_market_overseas(cfg: dict, day: date, **_: Any) -> dict[str, Field]:
    """F6 費半、F7 美 10 年債，兩個時點各收一份。

    「當日」用 T-1 美股時段：那是台股 T 日收盤前唯一已知的海外資訊，
    符合 00881 的防前視偏誤規則，可以誠實回測。

    「明日展望」用 T 美股時段：它在台股 T 日收盤之後才結束，
    因此只有隔日清晨的 W3（或 W4 回補）跑過才拿得到 ——
    在 T 日當晚收集時，這兩組值會相同，並由 STALE 標記說明原因。
    這是既有工作表的框架：9/19 早上建檔、指向 9/21。
    """
    out: dict[str, Field] = {}

    sox = _safe_yahoo("sox_ret", day, as_change=True)
    out["sox_prev_session_ret"] = Field(
        name="sox_prev_session_ret", value=sox.value, source=sox.source, url=sox.url,
        as_of=sox.as_of, status=sox.status,
        note="前一完整美股時段（T-1）的費半漲跌，對應當日燈號")
    out["us10y"] = _safe_yahoo("us10y", day, as_change=False)

    # target_day 往後推一天 -> cutoff 變成 day 本身 -> 取 T 日的美股時段
    nxt = day + timedelta(days=1)
    sox_l = _safe_yahoo("sox_ret", nxt, as_change=True)
    out["sox_latest_session_ret"] = Field(
        name="sox_latest_session_ret", value=sox_l.value, source=sox_l.source,
        url=sox_l.url, as_of=sox_l.as_of, status=sox_l.status,
        note="最新已收完的美股時段，對應明日展望燈號")
    u10 = _safe_yahoo("us10y", nxt, as_change=False)
    out["us10y_latest"] = Field(
        name="us10y_latest", value=u10.value, source=u10.source, url=u10.url,
        as_of=u10.as_of, status=u10.status, note="最新已收完的美股時段")
    return out


PARTS: dict[str, Callable[..., dict[str, Field]]] = {
    "prices": part_prices,
    "institutional": part_institutional,
    "nav": part_nav,
    "constituents": part_constituents,
    "overseas": part_overseas,
    "market_index": part_market_index,
    "market_institutional": part_market_institutional,
    "market_margin": part_market_margin,
    "market_futures": part_market_futures,
    "market_overseas": part_market_overseas,
    "market_stocks": part_market_stocks,
    "market_breadth": part_market_breadth,
    "market_pcratio": part_market_pcratio,
    "market_report": part_market_report,
}


# ---------------------------------------------------------------- 執行

def run_parts(cfg: dict, day: date, parts: tuple[str, ...], *, force: bool) -> dict[str, Field]:
    collected: dict[str, Field] = {}
    for name in parts:
        try:
            got = PARTS[name](cfg, day, force=force)
            collected.update(got)
            ok = sum(1 for f in got.values() if f.usable)
            print(f"  [{name}] {ok}/{len(got)} 欄位取得")
        except SourceError as exc:
            # 單一來源失敗不影響其他部件；該部件的欄位留給下次回補
            print(f"  [{name}] 來源失敗：{exc}")
        except Exception as exc:                      # noqa: BLE001
            print(f"  [{name}] 非預期錯誤：{type(exc).__name__}: {exc}")
    return collected


def score_and_save(cfg: dict, day: date, rubric: Rubric,
                   collected: dict[str, Field], window: str | None) -> dict[str, Any]:
    """計分並寫回快照。

    window 為 None 代表「只重算、不是一次收集」（scripts.rescore 用）——
    此時不在 windows 裡多記一筆，否則每次調整 rubric 都會污染收集紀錄。
    """
    inst = cfg["instrument"]
    existing = store.load(inst, day) or {}
    fields, changed = store.merge_fields(existing.get("fields", {}), collected)

    inputs = {name: f.get("value") for name, f in fields.items()
              if f.get("status") in ("ok", "stale")}

    # 大盤的 F1/F2/F4 不是抓得到的欄位，要由歷史序列推導。
    # 必須在計分前做，而且要把當日快照一起納入 —— 只讀已存檔的歷史會少一天。
    market_rows: list[dict[str, Any]] | None = None
    snapshots: list[dict[str, Any]] | None = None
    lookback = int(cfg.get("lookback_days", marketflow.DEFAULT_LOOKBACK))
    if cfg.get("kind") == "market":
        history = [store.load(inst, d) for d in sorted(store.recent_days(inst, 9999))]
        history = [h for h in history if h]
        merged = {"trade_date": day.isoformat(), "fields": fields}
        history = [h for h in history if h["trade_date"] != day.isoformat()] + [merged]
        rows = marketflow.rows_from_snapshots(history)
        market_rows = rows
        snapshots = history
        derived = marketflow.rubric_inputs(rows, day, lookback=lookback)
        inputs.update({k: v for k, v in derived.items() if v is not None})

        # 推導值也要存成欄位：否則它們永遠不在 fields 裡，
        # 缺值盤點會把每個推導輸入都報成「仍缺」，而且前端看不到來源。
        note = f"由最近 {derived.get('window_days', lookback)} 個交易日的序列推導"
        for name, value in derived.items():
            if value is None:
                fields.setdefault(name, Field.missing(
                    name, source="marketflow", url="", note="歷史序列不足").to_dict())
                continue
            fields[name] = Field(name=name, value=value, source="marketflow",
                                 url="", as_of=day.isoformat(),
                                 status=Status.OK, note=note).to_dict()

    result = engine.compute(rubric, inputs)

    # 大盤同時產出「明日展望」：同一份 rubric，只把 F6/F7 換成最新已收完的
    # 美股時段。兩者差距本身就是資訊 —— 差很多代表隔夜美股帶來重大變化。
    outlook = None
    if cfg.get("kind") == "market":
        swap = {"sox_prev_session_ret": fields.get("sox_latest_session_ret"),
                "us10y": fields.get("us10y_latest")}
        overrides = {k: f.get("value") for k, f in swap.items()
                     if f and f.get("status") in ("ok", "stale")}
        if overrides:
            o = engine.compute(rubric, {**inputs, **overrides})
            outlook = o.to_dict()
            src = fields.get("sox_latest_session_ret") or {}
            outlook["us_session"] = src.get("as_of")
            outlook["same_as_today"] = (o.eos == result.eos)

    # 與前一個「有發布分數」的交易日比較，不是單純的前一天 ——
    # 前一天可能因覆蓋率不足而未出分，拿它比會得到假的變化
    prev_result = prev_date = None
    for d in store.days_before(inst, day, 10):
        snap = store.load(inst, d) or {}
        pf = snap.get("fields") or {}
        pin = {n: f.get("value") for n, f in pf.items()
               if f.get("status") in ("ok", "stale")}
        pr = engine.compute(rubric, pin)
        if pr.published:
            prev_result, prev_date = pr, d.isoformat()
            break

    meta_path = store.write_instrument_meta(cfg)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    payload = result.to_dict()
    payload["summary"] = summary.build(rubric, result, prev_result, fields,
                                       meta=meta, prev_date=prev_date)
    if outlook is not None:
        payload["outlook"] = outlook

    # 壓力／支撐點位。放在 eos payload 裡而不是 fields：它是一張有順序的表，
    # 拆成十幾個扁平欄位會失去「由高到低排成一把尺」這件事。
    if market_rows is not None:
        payload["levels"] = marketflow.levels(market_rows, day, lookback=lookback)

    # 洗盤假說：同一份快照、第二份 rubric。推導輸入另外算（看的是三日累計、
    # 均線、收盤位置這些序列衍生值，跟燈號的波段輸入沒有交集）。
    wr = washout_rubric_for(cfg)
    if wr is not None and snapshots is not None:
        wrows = washout.rows_from_snapshots(snapshots)
        winputs = dict(inputs)
        derived_w = washout.rubric_inputs(wrows, day)
        winputs.update({k: v for k, v in derived_w.items() if v is not None})
        wres = engine.compute(wr, winputs)
        wpayload = wres.to_dict()
        wpayload["summary"] = summary.build(wr, wres, None, fields, meta=meta)
        # 存「實際餵進 rubric 的所有輸入」，不只推導值 —— 融資、廣度、P/C 比
        # 是快照欄位，只存推導值的話網頁上那三個構面會看不到自己的輸入。
        # 均線水準本身不是 rubric 輸入（rubric 讀的是布林的 taiex_gt_maN），
        # 但要讓人看得到「守的是哪一條線」，所以一併帶上。
        shown = set(wr.required_inputs()) | {"taiex_ma5", "taiex_ma10", "taiex_ma20"}
        wpayload["inputs"] = {k: v for k, v in winputs.items()
                              if k in shown and v is not None}
        payload["washout"] = wpayload
        print(f"  洗盤 {wres.eos if wres.published else '--'}"
              f"（可得 {wres.available:.0f}）{wres.rating if wres.published else '資料不足'}")

    store.save(inst, day, fields=fields, eos=payload,
               windows=[window] if window else [])
    print(f"  更新 {len(changed)} 個欄位" + (f"：{', '.join(changed[:6])}" if changed else ""))
    print(result.explain())

    still_missing = store.missing_fields({"fields": fields}, rubric.required_inputs())
    if still_missing:
        print(f"  仍缺：{', '.join(still_missing)}")
    return result.to_dict()


def write_index(cfg: dict) -> None:
    """產生前端用的精簡時間序列。判斷交易日的欄位與摘要欄位依標的而異。"""
    if cfg.get("kind") != "market":
        store.write_series_index(cfg["instrument"])
        _export()
        return

    store.write_series_index(
        cfg["instrument"], presence_field="taiex",
        extra_fields=("taiex", "taiex_change_pct", "market_foreign_net_100m",
                      "foreign_futures_net_oi", "margin_balance_100m"))

    # 連續買賣 Top5 每次都整份重算，不做增量更新：
    # 增量的滾動狀態一旦漏掉一天就會安靜地算錯，而且無法從檔案看出來。
    days = stockflow.available_days()
    if not days:
        return
    st = cfg.get("streaks") or {}
    lookback = int(st.get("lookback_days", stockflow.DEFAULT_WINDOW))
    path = stockflow.write_report(
        days[-1], lookback=lookback,
        params=stockflow.ScoreParams.from_config(st))
    # 候選標的的逐日明細要用上面那份報表決定名單，所以讀回來而不是重算一次
    report = json.loads(path.read_text(encoding="utf-8"))
    stockflow.write_detail(days[-1], report, lookback=lookback,
                           detail_days=int(st.get("detail_days",
                                                  stockflow.DEFAULT_DETAIL_DAYS)))
    _sector_report(st)
    _us_map_report(cfg)
    _day_report()
    _export()


def _day_report() -> None:
    """早報明細的彙整檔。失敗不影響其他報表與當天資料。"""
    try:
        path = dayreport.write_report()
    except Exception as exc:                      # noqa: BLE001
        print(f"  早報明細彙整失敗：{type(exc).__name__}: {exc}")
        return
    if path is not None:
        rep = json.loads(path.read_text(encoding="utf-8"))
        print(f"  早報明細 {rep['trade_date']}　{'已定版' if rep['final'] else '尚未定版'}"
              f"　法人排行 {rep['rankings']['status']}")


def _us_map_report(cfg: dict) -> None:
    """美股映射。美股指標存在 00881 的快照裡（D 構面用），
    台股結果在大盤快照裡，這裡把兩邊依台股交易日接起來。"""
    def loader(day):
        us = store.load("00881", day)
        tw = store.load(cfg["instrument"], day)
        return (us, tw) if (us or tw) else None

    try:
        rep = usmap.build_report(store.all_days(cfg["instrument"]), loader,
                                 limit=int((cfg.get("streaks") or {}).get("usmap_days", 30)))
    except Exception as exc:                      # noqa: BLE001
        print(f"  美股映射計算失敗：{type(exc).__name__}: {exc}")
        return
    out = ROOT / "data" / "us_map.json"
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  美股映射 {rep['days']} 天")


def _sector_report(st: dict) -> None:
    """產業資金輪動。缺產業對照或價格就不出報表，不以張數混充金額。"""
    industries = stockflow.load_industries()
    if not industries:
        print("  尚無產業別對照，略過產業資金輪動")
        return
    names = stockflow.load_names()

    def loader(day):
        nets = stockflow.load_day(day)
        prices = stockflow.load_price_day(day)
        if not nets or not prices:
            return None
        return nets, prices, industries, names

    try:
        rep = sectorflow.build_report(
            stockflow.available_days(), loader,
            limit=int(st.get("sector_days", 20)))
    except Exception as exc:                      # noqa: BLE001
        print(f"  產業資金輪動計算失敗：{type(exc).__name__}: {exc}")
        return
    out = ROOT / "data" / "sector_flow.json"
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  產業資金輪動 {rep['days']} 天")


def _export() -> None:
    """輸出 CSV 備份。失敗不影響收集 —— 少一份可讀副本，不該讓當天資料不進 repo。"""
    try:
        made = export.export_all()
        print(f"  匯出 {len(made)} 份 CSV：{', '.join(p.name for p in made)}")
    except Exception as exc:                      # noqa: BLE001
        print(f"  CSV 匯出失敗（不影響資料）：{type(exc).__name__}: {exc}")


def backfill(cfg: dict, rubric: Rubric, days: int, *, force: bool) -> None:
    """回補過去 N 天仍有缺值的快照。

    這是「當天留白、隔天補回」的執行者。NAV 晚發布、美股休市、
    來源暫時掛掉，都靠這個窗把歷史補完整，而不是永久留白。
    """
    inst = cfg["instrument"]
    targets = store.recent_days(inst, days)
    if not targets:
        print("  沒有既有快照可回補")
        return
    # 逐檔法人明細不在 rubric 的輸入裡，缺值盤點看不到它 ——
    # 不在這裡單獨補，漏掉的那天會永遠是個洞，連續天數就會被硬生生切斷
    if cfg.get("kind") == "market":
        for day in sorted(stockflow.missing_days(targets)):
            print(f"\n回補 {day} 的逐檔法人明細")
            collected = run_parts(cfg, day, ("market_stocks",), force=force)
            if collected:
                score_and_save(cfg, day, rubric, collected, "w4")
        # 早報明細同理。成交金額要一起重抓：定版與否是兩邊互比出來的，
        # 只更新一邊的話，卡在盤後初值的那天永遠對不上
        for day in dayreport.pending_days(targets):
            print(f"\n回補 {day} 的早報明細")
            collected = run_parts(cfg, day, ("market_index", "market_report"), force=force)
            if collected:
                score_and_save(cfg, day, rubric, collected, "w4")

    # **回補閘門必須涵蓋洗盤模型多要的欄位。** 原本只看燈號 rubric 的九個輸入，
    # 只缺洗盤欄位的日子會被判成「不缺」而跳過，永遠補不回來 ——
    # 融資就是這樣連續四週留白的。
    required = set(rubric.required_inputs())
    if washout_rubric_for(cfg) is not None:
        required |= set(WASHOUT_FETCHED_INPUTS)
    for day in targets:
        snap = store.load(inst, day) or {}
        missing = store.missing_fields(snap, required)
        if not missing:
            continue
        print(f"\n回補 {day}（缺 {len(missing)} 欄：{', '.join(missing[:5])}）")
        wins = windows_for(cfg)
        parts = tuple(dict.fromkeys(p for w in ("w1", "w2", "w3") for p in wins[w]))
        collected = run_parts(cfg, day, parts, force=force)
        score_and_save(cfg, day, rubric, collected, "w4")


def nav_catchup(cfg: dict, rubric: Rubric, day: date, *, force: bool,
                window: str) -> list[date]:
    """收 NAV 的窗順手補前幾個交易日還缺的 NAV，回傳補到的日子。

    國泰投信 cwapi 擋 GitHub 之後，NAV 只能靠證交所 MIS：它只揭露「前一營業日」
    一筆，所以週五的 NAV 要到下週一的檔案才有。W4 回補只在週二到週六跑，
    週二那時 MIS 已換成週一的值 —— 週五 NAV 就永遠補不回來（2026-12-18 實例）。
    W2 每個交易日晚上都會抓一次 MIS，讓它把「前一營業日」也歸位，這個洞就補上了。
    日期推不出來的照樣留白（見 sources/twse_mis.py），不會寫錯天。

    往回數的是「交易日」不是快照份數：休市日也會留下空快照，2027 年春節連續
    七個平日沒有交易，用份數算的話節前最後一天剛好被擠出範圍，NAV 就補不到了。
    """
    inst = cfg["instrument"]
    filled: list[date] = []
    trading = (d for d in store.days_before(inst, day, 9999) if _is_trading_day(d) is True)
    for d in itertools.islice(trading, int(cfg.get("backfill_days", 7))):
        if not store.missing_fields(store.load(inst, d) or {}, ("nav",)):
            continue
        print(f"\n補 {d} 的 NAV")
        collected = run_parts(cfg, d, ("nav",), force=force)
        if any(f.usable for f in collected.values()):
            score_and_save(cfg, d, rubric, collected, window)
            filled.append(d)
    return filled


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="00881 EOS 每日收集")
    ap.add_argument("--instrument", default="00881")
    ap.add_argument("--window", required=True, choices=["w1", "w2", "w3", "w4", "all"])
    ap.add_argument("--date", help="目標交易日 YYYY-MM-DD，預設為今天")
    ap.add_argument("--schedule",
                    help="觸發這一跑的 cron 字串（排程執行時由 workflow 傳入）；"
                         "目標日改為這個 cron 原本該觸發的那天，不受排程延遲影響")
    ap.add_argument("--force-refetch", action="store_true",
                    help="即使已有月檔快取也重抓")
    args = ap.parse_args(argv)

    cfg = load_config(args.instrument)
    rubric = rubric_for(cfg)
    if args.date:
        day = date.fromisoformat(args.date)
    elif args.schedule:
        now = datetime.now(schedule.TAIPEI)
        day = schedule.scheduled_day(args.schedule, now)
        late = schedule.delay_hours(args.schedule, now)
        if day != now.date():
            print(f"排程延遲 {late:.1f} 小時，目標日取原定的 {day}（不是今天 {now.date()}）")
    else:
        day = date.today()
    force = args.force_refetch or args.window in ("w1", "all")

    print(f"標的 {cfg['instrument']}  目標日 {day}  窗 {args.window}  "
          f"rubric {rubric.version}")

    if args.window == "w4":
        backfill(cfg, rubric, int(cfg.get("backfill_days", 7)), force=force)
        write_index(cfg)
        return 0

    windows = ("w1", "w2", "w3") if args.window == "all" else (args.window,)
    wins = windows_for(cfg)
    parts = tuple(dict.fromkeys(p for w in windows for p in wins[w]))
    collected = run_parts(cfg, day, parts, force=force)
    if not collected:
        print("  沒有取得任何欄位，不寫入快照")
        return 1
    score_and_save(cfg, day, rubric, collected, args.window)
    if "nav" in parts:
        nav_catchup(cfg, rubric, day, force=force, window=args.window)
    write_index(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
