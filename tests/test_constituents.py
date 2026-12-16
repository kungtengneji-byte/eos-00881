"""C 構面（成分股權重 × 個股報酬）的兩個備援。

1. 國泰投信權重抓不到（2026-12-11 起對 runner 常回 403）時，沿用最近一次
   存下的權重並標 STALE，而不是整個 C 構面缺值。
2. 個股報酬優先用全市場 MI_INDEX 一次取得，不靠逐檔月日線
   （月檔快取沒更新曾讓 11/30、12/10、12/11 整天缺收盤）。
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from eos import stockflow
from eos.models import Holding, Status
from sources.base import SourceError

MON, FRI = date(2026, 12, 14), date(2026, 12, 11)
CODES = ["2330", "2454", "2317"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    import collect

    monkeypatch.setattr(collect, "RAW", tmp_path / "raw")
    monkeypatch.setattr(stockflow, "STOCKS", tmp_path / "stocks")
    monkeypatch.setattr(stockflow, "PRICES", tmp_path / "stocks" / "px")
    monkeypatch.setattr(collect, "_throttle_twse", lambda: None)

    def no_month(code, day, *, force):
        raise AssertionError("全市場收盤已有這一檔，不該逐檔抓月日線")
    monkeypatch.setattr(collect, "ensure_month", no_month)
    return collect, tmp_path


def save_weights(tmp_path, day, as_of, weights):
    p = tmp_path / "raw" / "cathay" / "00881" / f"weights_{day.isoformat()}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"as_of": as_of.isoformat(), "holdings": [
        {"code": c, "name": c, "weight": w} for c, w in zip(CODES, weights)]}), encoding="utf-8")


def blocked(inst):
    raise SourceError("HTTP Error 403: Forbidden")


def test_cathay_blocked_falls_back_to_cached_weights_as_stale(env, monkeypatch):
    collect, tmp = env
    save_weights(tmp, date(2026, 12, 10), date(2026, 12, 10), [0.5, 0.1, 0.05])
    save_weights(tmp, FRI, date(2026, 12, 11), [0.45, 0.1, 0.05])
    stockflow.save_prices(MON, {"2330": (2050.0, 0.02), "2454": (3450.0, -0.01),
                                "2317": (250.0, 0.0)})
    monkeypatch.setattr(collect.cathay, "fetch_weights", blocked)

    got = collect.part_constituents({"instrument": "00881", "top_n": 10}, MON, force=False)

    assert got["wcr"].status == Status.STALE
    assert got["wcr"].value == pytest.approx(0.45 * 0.02 + 0.1 * -0.01)
    assert got["breadth_count"].value == 1
    assert "沿用 2026-12-11" in got["wcr"].note and "403" in got["wcr"].note
    # 沿用的權重不另存成當天的快取，免得之後被當成當日權重
    assert not (tmp / "raw" / "cathay" / "00881" / "weights_2026-12-14.json").exists()


def test_cached_weights_within_30_days_are_still_used(env, monkeypatch):
    collect, tmp = env
    save_weights(tmp, date(2026, 11, 20), date(2026, 11, 20), [0.5, 0.1, 0.05])  # 24 天前
    stockflow.save_prices(MON, {"2330": (2050.0, 0.02), "2454": (3450.0, -0.01),
                                "2317": (250.0, 0.0)})
    monkeypatch.setattr(collect.cathay, "fetch_weights", blocked)

    got = collect.part_constituents({"instrument": "00881"}, MON, force=False)
    assert got["wcr"].status == Status.STALE and "沿用 2026-11-20" in got["wcr"].note


def test_cached_weights_too_old_or_from_the_future_are_not_used(env, monkeypatch):
    collect, tmp = env
    save_weights(tmp, date(2026, 11, 10), date(2026, 11, 10), [0.5, 0.1, 0.05])  # 34 天前
    save_weights(tmp, date(2026, 12, 15), date(2026, 12, 15), [0.5, 0.1, 0.05])  # 未來
    monkeypatch.setattr(collect.cathay, "fetch_weights", blocked)

    got = collect.part_constituents({"instrument": "00881"}, MON, force=False)
    assert not got["wcr"].usable
    assert "403" in got["wcr"].note


def test_returns_come_from_market_wide_prices_fetched_once(env, monkeypatch):
    collect, tmp = env
    calls = []

    def fetch_prices(day):
        calls.append(day)
        return {"2330": (2010.0, -0.0474), "2454": (3485.0, -0.0817),
                "2317": (240.0, 0.01), "9999": (1.0, 0.0)}, "u"
    monkeypatch.setattr(collect.twse, "fetch_stock_prices", fetch_prices)
    monkeypatch.setattr(collect.cathay, "fetch_weights", lambda inst: (
        FRI, [Holding(c, c, w) for c, w in zip(CODES, [0.45, 0.1, 0.05])], "u"))

    got = collect.part_constituents({"instrument": "00881"}, FRI, force=False)

    assert calls == [FRI]
    assert got["wcr"].status == Status.OK
    assert got["breadth_count"].value == 1
    rows = {r["code"]: r for r in got["top_holdings"].value}
    assert rows["2330"]["prev_close"] == pytest.approx(2010.0 / (1 - 0.0474), abs=0.01)
    # 存下來給產業資金輪動共用
    assert stockflow.load_price_day(FRI)["2317"] == [240.0, 0.01]


def test_missing_market_row_falls_back_to_the_monthly_file(env, monkeypatch):
    collect, tmp = env
    stockflow.save_prices(FRI, {"2330": (2010.0, -0.05), "2454": (3485.0, -0.08)})
    asked = []
    monkeypatch.setattr(collect, "ensure_month", lambda code, day, *, force: asked.append(code))
    monkeypatch.setattr(collect, "load_all_bars", lambda code: [])
    monkeypatch.setattr(collect.cathay, "fetch_weights", lambda inst: (
        FRI, [Holding(c, c, w) for c, w in zip(CODES, [0.45, 0.1, 0.05])], "u"))

    got = collect.part_constituents({"instrument": "00881"}, FRI, force=False)
    assert asked == ["2317"]
    assert not got["wcr"].usable and "2/3" in got["wcr"].note


def test_weekend_does_not_hit_the_network(env, monkeypatch):
    collect, _ = env

    def boom(day):
        raise AssertionError("週末不該抓全市場收盤")
    monkeypatch.setattr(collect.twse, "fetch_stock_prices", boom)
    assert collect.market_prices(date(2026, 12, 12), force=False) == {}
