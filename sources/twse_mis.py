"""證交所 MIS「ETF 即時淨值揭露」—— 00881 NAV 的備援來源。

國泰投信 cwapi 自 2026-12-12 起對 GitHub runner 一律回 403（台灣一般網路
仍正常，判斷是擋雲端 IP）。依規矩不繞過封鎖，改用這個官方來源補位：

  * 依證交所《ETF 申贖資訊及即時淨值揭露專區介接格式說明》，投信每日把
    「前一營業日淨值」報送證交所，由證交所在 MIS 公開。是官方資料，
    不是第三方網站。
  * all_etf.txt 每檔一筆：a 代號、h 前一營業日淨值、i 資料日（YYYYMMDD）。
    2026-12-14 實測 00881 的 h = 37.58，與國泰投信公布的 12/11 NAV 一致。

與 cwapi 相比的兩個限制，也是這裡寫得保守的原因：

  1. **只有一天。** cwapi 一次回 30 天；這裡只有「i 的前一營業日」一筆，
     錯過就補不回來。所以只當備援，國泰投信恢復就以它為準。
  2. **NAV 是哪一天要自己推。** 檔案只寫「前一營業日」。推錯會把 NAV
     寫到錯的日子，比留白更糟 —— 所以只在完全確定時才採用：
     目標日本身是交易日，且目標日與 i 之間的每一天都確定不是交易日。
     任何一天不確定（沒有快照可判斷），一律留白。

折溢價這裡沒有發行商算好的值，以 TWSE 當日收盤自算（close / nav − 1）。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Callable

from eos.models import Field, Status
from sources.base import UnexpectedPayload, to_float

URL = "https://mis.twse.com.tw/stock/data/all_etf.txt"
SOURCE = "證交所 MIS ETF 淨值揭露"


def find_record(payload: dict[str, Any], code: str) -> dict[str, Any] | None:
    """在 all_etf.txt 裡找某檔 ETF 的那一筆。"""
    blocks = payload.get("a1") if isinstance(payload, dict) else None
    if not isinstance(blocks, list):
        raise UnexpectedPayload(f"{URL} 結構改變：找不到 a1 陣列")
    for blk in blocks:
        for rec in (blk or {}).get("msgArray") or []:
            if isinstance(rec, dict) and rec.get("a") == code:
                return rec
    return None


def file_date(rec: dict[str, Any]) -> date | None:
    raw = str(rec.get("i") or "").strip()
    if len(raw) != 8 or not raw.isdigit():
        return None
    return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))


def nav_date(day: date, as_of_file: date,
             is_trading: Callable[[date], bool | None]) -> str | None:
    """確認檔案裡的「前一營業日」就是 day。是則回傳 None，否則回傳不採用的理由。

    is_trading(d)：True 交易日、False 確定休市、None 無從判斷。
    """
    if day >= as_of_file:
        return f"揭露檔資料日 {as_of_file}，其前一營業日不可能是 {day}"
    if is_trading(day) is not True:
        return f"{day} 不確定是交易日"
    d = day + timedelta(days=1)
    while d < as_of_file:
        t = is_trading(d)
        if t is True:
            return f"{d} 也是交易日，揭露檔的前一營業日不是 {day}"
        if t is None:
            return f"無法確認 {d} 是否休市，前一營業日推不出來"
        d += timedelta(days=1)
    return None


def nav_fields(payload: dict[str, Any], code: str, day: date, *,
               is_trading: Callable[[date], bool | None],
               close: float | None) -> dict[str, Field]:
    """把揭露檔包成 day 的 nav／premium。推不出日期或缺值即為 MISSING。"""

    def missing(note: str) -> dict[str, Field]:
        return {n: Field.missing(n, source=SOURCE, url=URL, note=note)
                for n in ("nav", "premium")}

    rec = find_record(payload, code)
    if rec is None:
        return missing(f"揭露檔沒有 {code}")
    as_of_file = file_date(rec)
    if as_of_file is None:
        return missing(f"揭露檔資料日無法解析：{rec.get('i')!r}")
    why = nav_date(day, as_of_file, is_trading)
    if why:
        return missing(f"不採用：{why}")
    nav = to_float(rec.get("h"))          # 淨值結出前投信報「未結出」-> None
    if nav is None or nav <= 0:
        return missing(f"前一營業日淨值尚未結出（h={rec.get('h')!r}）")

    as_of = day.isoformat()
    out = {"nav": Field(name="nav", value=nav, source=SOURCE, url=URL, as_of=as_of,
                        status=Status.OK,
                        note=f"資料日 {as_of_file} 的前一營業日淨值（投信報送證交所）")}
    if close is None:
        out["premium"] = Field.missing("premium", source=SOURCE, url=URL,
                                       note="缺當日 TWSE 收盤，無法計算折溢價")
    else:
        out["premium"] = Field(name="premium", value=close / nav - 1, source=SOURCE,
                               url=URL, as_of=as_of, status=Status.OK,
                               note="以 TWSE 當日收盤自算（close / nav − 1）")
    return out
