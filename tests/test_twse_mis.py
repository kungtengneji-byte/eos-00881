"""證交所 MIS ETF 淨值揭露（00881 NAV 備援來源）的測試。

fixture 是 2026-12-14 15:53 實抓的 all_etf.txt（只留 00881 與 0050）。
當時國泰投信對 runner 回 403，瀏覽器看到的 12/11 官方 NAV 為 37.58，
與這份揭露檔的 h 欄一致。

重點在「推不出日期就留白」：MIS 只寫「前一營業日」，寫到錯的日子比缺值更糟。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from eos.models import Status
from sources import twse_mis
from sources.base import UnexpectedPayload

FIX = Path(__file__).resolve().parent / "fixtures" / "twse_mis_all_etf_20261214.json"
FRI, SAT, SUN, MON = date(2026, 12, 11), date(2026, 12, 12), date(2026, 12, 13), date(2026, 12, 14)


@pytest.fixture
def payload() -> dict:
    return json.loads(FIX.read_text(encoding="utf-8"))


def calendar(trading=(), closed=()):
    """trading／closed 以外的日子一律「不知道」。"""
    def is_trading(d):
        if d in trading:
            return True
        if d in closed:
            return False
        return None
    return is_trading


WEEKEND = calendar(trading={FRI}, closed={SAT, SUN})


def test_parses_real_capture(payload):
    rec = twse_mis.find_record(payload, "00881")
    assert rec["h"] == "37.58"
    assert twse_mis.file_date(rec) == MON


def test_friday_nav_over_weekend_matches_issuer(payload):
    got = twse_mis.nav_fields(payload, "00881", FRI, is_trading=WEEKEND, close=37.53)
    assert got["nav"].status is Status.OK
    assert got["nav"].value == 37.58
    assert got["nav"].as_of == "2026-12-11"
    # 國泰投信公布的折溢價為 -0.13%
    assert got["premium"].value == pytest.approx(37.53 / 37.58 - 1)
    assert round(got["premium"].value * 100, 2) == -0.13


def test_missing_close_keeps_nav_but_not_premium(payload):
    got = twse_mis.nav_fields(payload, "00881", FRI, is_trading=WEEKEND, close=None)
    assert got["nav"].usable
    assert not got["premium"].usable


@pytest.mark.parametrize("cal, day, reason", [
    # 中間有一天其實也是交易日 —— h 屬於那一天，不是目標日
    (calendar(trading={FRI, SAT}, closed={SUN}), FRI, "也是交易日"),
    # 中間有一天無從判斷（平日沒有快照）
    (calendar(trading={FRI}, closed={SAT}), FRI, "無法確認"),
    # 目標日本身不確定是交易日
    (calendar(closed={SAT, SUN}), FRI, "不確定是交易日"),
    # 目標日就是揭露檔資料日：h 是前一天的，不能給今天
    (calendar(trading={MON}), MON, "不可能是"),
])
def test_ambiguous_date_is_left_blank(payload, cal, day, reason):
    got = twse_mis.nav_fields(payload, "00881", day, is_trading=cal, close=37.53)
    assert not got["nav"].usable and not got["premium"].usable
    assert reason in got["nav"].note


def test_older_day_is_refused(payload):
    """12/10 的 NAV 不在這份檔裡 —— 12/11 是交易日擋在中間。"""
    cal = calendar(trading={date(2026, 12, 10), FRI}, closed={SAT, SUN})
    got = twse_mis.nav_fields(payload, "00881", date(2026, 12, 10), is_trading=cal, close=40.1)
    assert not got["nav"].usable


@pytest.mark.parametrize("h", ["未結出", "", None, "0"])
def test_unsettled_nav_is_blank(payload, h):
    payload["a1"][0]["msgArray"][1]["h"] = h
    got = twse_mis.nav_fields(payload, "00881", FRI, is_trading=WEEKEND, close=37.53)
    assert not got["nav"].usable


def test_unknown_code_and_bad_date(payload):
    assert not twse_mis.nav_fields(payload, "00999", FRI, is_trading=WEEKEND,
                                   close=1.0)["nav"].usable
    payload["a1"][0]["msgArray"][1]["i"] = "1141214"
    assert "無法解析" in twse_mis.nav_fields(payload, "00881", FRI, is_trading=WEEKEND,
                                         close=1.0)["nav"].note


def test_structure_change_is_an_error_not_a_blank():
    with pytest.raises(UnexpectedPayload):
        twse_mis.find_record({"msgArray": []}, "00881")


# ---------------------------------------------------------------- 接進收集器

def test_part_nav_prefers_cathay_then_falls_back(monkeypatch, payload, tmp_path):
    import collect
    from sources.base import SourceError

    monkeypatch.setattr(collect, "RAW", tmp_path)
    monkeypatch.setattr(collect, "_is_trading_day", WEEKEND)
    monkeypatch.setattr(collect, "_close_on", lambda inst, d: 37.53)
    monkeypatch.setattr(collect, "fetch_json", lambda url, **kw: payload)

    def blocked(inst):
        raise SourceError("HTTP Error 403: Forbidden")
    monkeypatch.setattr(collect.cathay, "fetch_nav_history", blocked)

    got = collect.part_nav({"instrument": "00881"}, FRI)
    assert got["nav"].value == 37.58
    assert got["nav"].source == twse_mis.SOURCE
    assert (tmp_path / "twse_mis" / "00881" / "etf_20261214.json").exists()


def test_part_nav_keeps_cathay_when_it_has_the_day(monkeypatch, tmp_path):
    import collect

    monkeypatch.setattr(collect, "RAW", tmp_path)
    monkeypatch.setattr(collect.cathay, "fetch_nav_history",
                        lambda inst: ({FRI: {"close": 37.53, "nav": 37.58, "premium": -0.0013}}, "u"))

    def must_not_call(url, **kw):
        raise AssertionError("國泰投信有當天就不該打 MIS")
    monkeypatch.setattr(collect, "fetch_json", must_not_call)

    got = collect.part_nav({"instrument": "00881"}, FRI)
    assert got["premium"].value == -0.0013
    assert got["nav"].source.startswith("國泰投信")


def test_part_nav_notes_both_reasons_when_both_fail(monkeypatch, payload, tmp_path):
    import collect

    monkeypatch.setattr(collect, "RAW", tmp_path)
    monkeypatch.setattr(collect, "_is_trading_day", calendar())     # 什麼都不知道
    monkeypatch.setattr(collect, "_close_on", lambda inst, d: None)
    monkeypatch.setattr(collect, "fetch_json", lambda url, **kw: payload)
    monkeypatch.setattr(collect.cathay, "fetch_nav_history", lambda inst: ({}, "u"))

    got = collect.part_nav({"instrument": "00881"}, FRI)
    assert not got["nav"].usable
    assert "國泰投信尚無當日 NAV" in got["nav"].note and "不採用" in got["nav"].note


def test_is_trading_day_uses_market_snapshots(monkeypatch):
    import collect

    snaps = {FRI: {"fields": {"taiex": {"status": "ok"}}},
             SAT: {"fields": {"taiex": {"status": "missing"}}}}
    monkeypatch.setattr(collect.store, "load", lambda inst, d: snaps.get(d))
    assert collect._is_trading_day(FRI) is True
    assert collect._is_trading_day(SAT) is False
    assert collect._is_trading_day(SUN) is False          # 週末沒快照 = 休市
    assert collect._is_trading_day(MON) is None           # 平日沒快照 = 不知道
