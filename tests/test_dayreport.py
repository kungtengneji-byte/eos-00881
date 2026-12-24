"""早報明細：解析、定版判斷、彙整與回補。

fixture 節錄自 2026-12-21 的真實回應；成交統計是完整的 17 列，
總計 753,652,950,258 元與同一天 FMTQIK 的 7,536.52950258 億逐元相符。
"""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path

import pytest

import collect
from eos import dayreport, stockflow, store
from eos.models import Status
from scripts import check_report_source as crs
from sources import twse
from sources.base import UnexpectedPayload

FIXTURE = Path(__file__).parent / "fixtures" / "twse_mi_index_20261221_excerpt.json"
FRI, SAT, MON, TUE = (date(2026, 12, 18), date(2026, 12, 19),
                      date(2026, 12, 21), date(2026, 12, 22))
FMTQIK_MON = 7536.52950258


@pytest.fixture(scope="module")
def payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def parsed(payload):
    return twse.parse_market_report(payload, MON)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """data/ 指到暫存目錄，並放好週五、週六、週一三份快照。"""
    monkeypatch.setattr(store, "DAILY", tmp_path / "daily")
    monkeypatch.setattr(dayreport, "REPORTS", tmp_path / "report")
    monkeypatch.setattr(dayreport, "LATEST", tmp_path / "market_report.json")
    monkeypatch.setattr(stockflow, "STOCKS", tmp_path / "stocks")
    monkeypatch.setattr(stockflow, "PRICES", tmp_path / "stocks" / "px")
    monkeypatch.setattr(stockflow, "NAMES_PATH", tmp_path / "stocks" / "names.json")
    _snapshot(FRI, 38437.38, 10597.04025774)
    _snapshot(SAT, None, None)
    _snapshot(MON, 39520.69, FMTQIK_MON)
    return tmp_path


def _snapshot(day, taiex, turnover):
    def f(v):
        return {"value": v, "status": "missing" if v is None else "ok"}
    store.save("TWMARKET", day, eos=None, windows=[],
               fields={"taiex": f(taiex), "market_turnover_100m": f(turnover)})


# ---------------------------------------------------------------- 解析

def test_turnover_rows_match_the_official_table(parsed):
    amount = lambda n: twse.turnover_amount(parsed["turnover"], n)  # noqa: E731
    assert amount("一般股票") == 689_426_269_220
    assert amount("ETF") == 60_752_037_541
    assert amount("總計") == 753_652_950_258
    assert len(parsed["turnover"]) == 17


def test_turnover_lookup_ignores_the_row_number():
    """編號會隨項目增減而變；ETN 不能被 ETF 的查詢撈到。"""
    rows = [{"item": "13.ETN", "amount": 1}, {"item": "5.ETF", "amount": 2},
            {"item": "總計(1~16)", "amount": 3}]
    assert twse.turnover_amount(rows, "ETF") == 2
    assert twse.turnover_amount(rows, "總計") == 3
    assert twse.turnover_amount(rows, "一般股票") is None


def test_index_change_takes_its_sign_from_the_html_column(parsed):
    glass = next(r for r in parsed["indices"] if r["name"] == "玻璃陶瓷類指數")
    assert (glass["change"], glass["change_pct"]) == (-0.25, -0.20)


def test_index_without_a_change_is_null_not_zero(parsed):
    sport = next(r for r in parsed["indices"] if r["name"] == "運動休閒類指數")
    assert sport["close"] == 51.27
    assert sport["change"] is None and sport["change_pct"] is None


def test_only_listed_etfs_are_kept(parsed):
    """REITs（01 開頭）、ETN（02 開頭）與個股都不在證交所的 ETF 表裡。"""
    assert set(parsed["etfs"]) == {"0050", "0052", "0056", "00631L", "00632R", "00636K"}
    assert parsed["etfs"]["00632R"]["change_pct"] == pytest.approx(-3.61, abs=0.01)


def test_a_stale_copy_is_refused(payload):
    """讀到別天的副本是早報長期缺資料的原因，絕不能存成當天。"""
    with pytest.raises(UnexpectedPayload):
        twse.parse_market_report(payload, TUE)


def test_unpublished_tables_are_not_zero_turnover(payload):
    """收盤前查當天：stat=OK、標題正確、data 是空的（12-22 13:42 實測）。"""
    empty = copy.deepcopy(payload)
    for t in empty["tables"]:
        if "data" in t:
            t["data"] = []
    assert twse.parse_market_report(empty, MON) is None


def test_holiday_returns_none():
    assert twse.parse_market_report({"stat": "很抱歉，沒有符合條件的資料!"}, SAT) is None


# ---------------------------------------------------------------- 定版

def _at(parsed, when):
    return {**parsed, "collected_at": when}


def test_final_needs_both_totals_to_agree(env, parsed):
    raw = _at(parsed, "2026-12-21T21:57:09")
    assert dayreport.is_final(MON, raw)
    _snapshot(MON, 39520.69, FMTQIK_MON - 0.02)          # 差 200 萬元
    assert not dayreport.is_final(MON, raw)


def test_afternoon_agreement_is_not_final(env, parsed):
    """下午兩支端點都是盤後初值，也會互相一致（2026-12-23 16:54 實例）。"""
    assert not dayreport.is_final(MON, _at(parsed, "2026-12-21T16:54:03"))
    assert not dayreport.is_final(MON, _at(parsed, "2026-12-21T20:59:59"))
    assert dayreport.is_final(MON, _at(parsed, "2026-12-22T02:11:00"))      # W2 跨日
    assert not dayreport.is_final(MON, parsed)                             # 不知道何時收的


def test_final_is_false_when_either_side_is_missing(env, parsed):
    assert not dayreport.is_final(MON, None)
    _snapshot(MON, 39520.69, None)
    assert not dayreport.is_final(MON, _at(parsed, "2026-12-21T21:57:09"))


def test_pending_days_are_trading_days_without_a_final_file(env, parsed):
    assert dayreport.pending_days([MON, SAT, FRI]) == [FRI, MON]     # 週六不列
    dayreport.save_day(MON, parsed, url="u")
    assert dayreport.pending_days([MON, SAT, FRI]) == [FRI]


# ---------------------------------------------------------------- 彙整

@pytest.fixture
def report(env, parsed):
    before = copy.deepcopy(parsed)
    before["etfs"]["0050"]["amount"] = 10_000_000_000
    del before["etfs"]["0052"]
    dayreport.save_day(FRI, before, url="u")
    dayreport.save_day(MON, parsed, url="u")
    # 取自 2026-12-21 的真實 T86：外資、外資自營商、投信、自營商（股）
    stockflow.save_day(MON, {
        "2880": [121207380, 0, -145481763, 0], "2303": [-15728680, 0, 27728678, 0],
        "00685L": [0, 0, 0, 131575922], "00406A": [-8602322, 0, 0, -134704411],
    }, {"2880": "華南金", "2303": "聯電", "00685L": "群益臺灣加權正2"})
    stockflow.save_prices(MON, {"2880": (30.0, 0.0123), "2303": (100.0, None)})
    return dayreport.build_report(MON)


def test_report_is_dated_and_final(report):
    assert report["trade_date"] == "2026-12-21"
    assert report["prev_trade_date"] == "2026-12-18"        # 跳過週末
    assert report["final"] is True
    assert report["sectors"]["as_of"] == report["rankings"]["as_of"] == "2026-12-21"


def test_eight_sectors_are_ranked_by_change(report):
    eight = report["sectors"]["eight"]
    assert [r["label"] for r in eight] == ["機電", "塑化", "營建", "金融",
                                           "造紙", "食品", "紡織", "泥窯"]
    names = {r["name"] for r in report["sectors"]["all"]}
    assert "半導體類指數" in names
    assert "未含金融指數" not in names and "電子類反向指數" not in names


def test_etfs_rank_by_amount_with_the_previous_day(report):
    rows = report["etf_top"]["rows"]
    assert [r["code"] for r in rows][:2] == ["0050", "00631L"]
    assert (rows[0]["amount_100m"], rows[0]["prev_100m"]) == (127.43, 100.0)
    fresh = next(r for r in rows if r["code"] == "0052")
    assert fresh["prev_100m"] is None                      # 前一日沒有，不當成 0


def test_rankings_use_lots_and_keep_institutions_apart(report):
    rank = report["rankings"]
    assert rank["foreign"]["buy"][0] == {
        "rank": 1, "code": "2880", "name": "華南金", "etf": False, "lots": 121207,
        "est_100m": 36.36, "close": 30.0, "change_pct": 1.23}
    assert [r["code"] for r in rank["foreign"]["sell"]] == ["2303", "00406A"]
    assert [r["code"] for r in rank["trust"]["buy"]] == ["2303"]
    assert rank["dealer"]["buy"][0]["etf"] is True
    assert rank["dealer"]["sell"][0]["est_100m"] is None   # 沒有收盤就不估金額


def test_missing_t86_is_reported_not_borrowed(env, parsed):
    """當天沒有 T86 就標 missing，不拿前一天的排行頂替。"""
    dayreport.save_day(MON, parsed, url="u")
    stockflow.save_day(FRI, {"2330": [1000, 0, 0, 0]}, {"2330": "台積電"})
    assert dayreport.build_report(MON)["rankings"] == {"status": "missing", "as_of": None}


def test_history_shows_gaps_instead_of_skipping_them(env, parsed):
    dayreport.save_day(MON, parsed, url="u")
    rows = dayreport.build_report(MON)["turnover"]["history"]
    assert [r["date"] for r in rows] == ["2026-12-21", "2026-12-18"]
    assert rows[1]["stock_100m"] is None and rows[1]["final"] is False


def test_checks_compare_independent_sources(report):
    by = {c["name"]: c for c in report["checks"]}
    assert by["成交統計總計 vs FMTQIK 成交金額（億）"]["ok"]
    assert by["成交統計各項加總 vs 總計（億）"]["diff"] == 0
    assert by["加權指數 MI_INDEX vs FMTQIK（點）"]["ok"]
    # fixture 只節錄 6 檔 ETF，加總本來就不會等於總額 —— 這一項必須看得出來
    assert not by["ETF 逐檔加總 vs 成交統計 ETF（億）"]["ok"]


def test_full_size_report_stays_under_the_reader_limit(env, parsed):
    """報表讀取端約 3.9 萬字就截斷。用滿編的檔數與長名稱估最壞情況。"""
    big = copy.deepcopy(parsed)
    big["indices"] = [dict(r, name=f"測試電腦及週邊設備{i}類指數")
                      for i in range(5) for r in parsed["indices"]][:45] + big["indices"]
    big["etfs"] = {f"00{i:03d}A": {"name": "主動群益全球優選非投等債", "amount": 10**10 + i,
                                   "shares": 1, "close": 123.45, "change_pct": -12.34}
                   for i in range(260)}
    dayreport.save_day(MON, big, url="u")
    codes = {f"{i:04d}9B": [(-1) ** i * (10**8 + i)] * 4 for i in range(200)}
    stockflow.save_day(MON, codes, {c: "群益優選非投等債券基金" for c in codes})
    stockflow.save_prices(MON, {c: (1234.5, -0.0987) for c in codes})
    path = dayreport.write_report()
    assert len(path.read_text(encoding="utf-8")) < dayreport.MAX_CHARS


def test_latest_file_follows_the_newest_day(env, parsed):
    assert dayreport.write_report() is None                # 還沒有逐日檔就不寫
    dayreport.save_day(MON, parsed, url="u")
    dayreport.save_day(FRI, parsed, url="u")               # 後寫入的舊日子不會蓋過去
    path = dayreport.write_report()
    assert json.loads(path.read_text(encoding="utf-8"))["trade_date"] == "2026-12-21"


# ---------------------------------------------------------------- 收集器

def test_part_saves_the_day_and_returns_totals(env, monkeypatch, payload):
    monkeypatch.setattr(collect, "_throttle_twse", lambda: None)
    monkeypatch.setattr(twse, "fetch_json", lambda url, **kw: payload)
    out = collect.part_market_report({}, MON)
    assert out["ms_total_turnover_100m"].value == pytest.approx(FMTQIK_MON)
    assert out["ms_etf_turnover_100m"].value == pytest.approx(607.52037541)
    assert dayreport.load_day(MON)["trade_date"] == "2026-12-21"


def test_part_keeps_the_old_file_when_nothing_is_published(env, monkeypatch, parsed):
    dayreport.save_day(MON, parsed, url="u")
    monkeypatch.setattr(collect, "_throttle_twse", lambda: None)
    monkeypatch.setattr(twse, "fetch_json", lambda url, **kw: {"stat": "查無資料"})
    out = collect.part_market_report({}, MON)
    assert all(f.status is Status.MISSING for f in out.values())
    assert dayreport.load_day(MON)["indices"] == parsed["indices"]


def test_evening_window_refreshes_turnover_before_judging_final():
    """W2 要重收 T86 與成交金額，而且明細排在它們後面。"""
    w2 = collect.PARTS_BY_WINDOW_MARKET["w2"]
    assert w2[-1] == "market_report"
    assert {"market_index", "market_stocks"} <= set(w2)


def test_backfill_refetches_days_that_are_not_final(env, monkeypatch, parsed):
    dayreport.save_day(MON, parsed, url="u")               # 週一已定版，只剩週五
    monkeypatch.setattr(stockflow, "missing_days", lambda days: [])
    monkeypatch.setattr(collect.store, "missing_fields", lambda snap, names: [])
    calls = []
    monkeypatch.setattr(collect, "run_parts",
                        lambda cfg, d, parts, *, force: calls.append((d, parts)) or {})
    cfg = collect.load_config("TWMARKET")
    collect.backfill(cfg, collect.rubric_for(cfg), 7, force=False)
    assert calls == [(FRI, ("market_index", "market_report"))]


# ---------------------------------------------------------------- 與官方排行核對

def test_official_tables_use_the_same_definition_as_t86():
    """2026-12-18 的 TWT43U 真實列：第三組＝自行買賣＋避險，等於 T86 的自營商欄。"""
    payload = {"stat": "OK", "date": "20261218", "data": [
        ["00631L ", "元大台灣50正2", "0", "499,000", "-499,000", "143,565,350",
         "36,631,248", "106,934,102", "143,565,350", "37,130,248", "106,435,102"],
        ["030626", "聯電永豐65購07", "0", "0", "0", "4,453,000", "207,000",
         "4,246,000", "4,453,000", "207,000", "4,246,000"]]}
    official = crs.parse_official(payload, FRI, "TWT43U")
    r = crs.compare(official, {"00631L": [0, 0, 0, 106435102]}, "dealer")
    assert (r["compared"], r["diff"], r["lost"], r["only_official"]) == (1, {}, [], 1)
    assert crs.parse_official(payload, MON, "TWT43U") == {}      # 舊副本不算數


def test_compare_flags_differences():
    r = crs.compare({"2330": 5}, {"2330": [6, 0, 0, 0], "2317": [7, 0, 0, 0]}, "foreign")
    assert r["diff"] == {"2330": (5, 6)} and r["lost"] == ["2317"]
