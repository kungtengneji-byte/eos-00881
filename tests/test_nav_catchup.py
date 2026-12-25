"""W2 順手補前一營業日的 NAV。

國泰投信 cwapi 擋 GitHub 後只剩證交所 MIS，它只揭露「前一營業日淨值」：
週五的 NAV 要到週一的揭露檔才有，而 W4 回補週一不跑、週二時 MIS 已換成
週一的值，週五就永遠缺（2026-12-18 實例）。W2 每個交易日都會抓 MIS，
讓它把前幾個交易日缺的 NAV 一起補上。
"""

from __future__ import annotations

from datetime import date

import pytest

from eos.models import Field, Status

FRI, SAT, SUN, MON = (date(2026, 12, 18), date(2026, 12, 19),
                      date(2026, 12, 20), date(2026, 12, 21))
THU = date(2026, 12, 17)


def _snap(nav):
    st = "ok" if nav is not None else "missing"
    return {"fields": {"nav": {"value": nav, "status": st}}}


@pytest.fixture
def env(monkeypatch):
    import collect

    snaps = {THU: _snap(37.9), FRI: _snap(None), SAT: _snap(None), SUN: _snap(None)}
    calls: dict[str, list] = {"run": [], "save": []}

    monkeypatch.setattr(collect.store, "days_before",
                        lambda inst, day, limit: sorted((d for d in snaps if d < day),
                                                        reverse=True)[:limit])
    monkeypatch.setattr(collect.store, "load", lambda inst, d: snaps.get(d))
    monkeypatch.setattr(collect, "_is_trading_day", lambda d: d.weekday() < 5)
    monkeypatch.setattr(collect, "score_and_save",
                        lambda cfg, d, rubric, collected, window:
                        calls["save"].append((d, window)))
    return collect, calls, monkeypatch


def _nav(value):
    if value is None:
        return {"nav": Field.missing("nav", source="MIS", url="u", note="未揭露")}
    return {"nav": Field(name="nav", value=value, source="MIS", url="u",
                         as_of=FRI.isoformat(), status=Status.OK)}


def test_monday_w2_fills_friday_nav(env):
    collect, calls, mp = env

    def run_parts(cfg, d, parts, *, force):
        calls["run"].append((d, parts))
        return _nav(37.95)
    mp.setattr(collect, "run_parts", run_parts)

    got = collect.nav_catchup({"instrument": "00881"}, None, MON, force=False, window="w2")
    assert got == [FRI]
    # 週末不是交易日、週四已有 NAV，都不該去抓
    assert calls["run"] == [(FRI, ("nav",))]
    assert calls["save"] == [(FRI, "w2")]


def test_nothing_saved_when_mis_cannot_place_the_value(env):
    """MIS 日期推不出來（留白）時不寫快照，免得只多一筆空的收集紀錄。"""
    collect, calls, mp = env
    mp.setattr(collect, "run_parts", lambda cfg, d, parts, *, force: _nav(None))
    assert collect.nav_catchup({"instrument": "00881"}, None, MON,
                               force=False, window="w2") == []
    assert calls["save"] == []


def test_a_long_holiday_does_not_use_up_the_lookback(env):
    """2027 年春節：2/2–2/10 七個平日都留下空快照，節前最後一天（2/1）的 NAV
    要到 2/11 的揭露檔才有。往回數的是交易日，休市日不佔額度。"""
    collect, calls, mp = env
    last, reopen = date(2027, 2, 1), date(2027, 2, 11)
    closed = [date(2027, 2, d) for d in (2, 3, 4, 5, 8, 9, 10)]
    snaps = {d: _snap(None) for d in [last, *closed]}
    mp.setattr(collect.store, "days_before",
               lambda inst, day, limit: sorted((d for d in snaps if d < day),
                                               reverse=True)[:limit])
    mp.setattr(collect.store, "load", lambda inst, d: snaps.get(d))
    mp.setattr(collect, "_is_trading_day", lambda d: d == last)
    mp.setattr(collect, "run_parts", lambda cfg, d, parts, *, force: _nav(37.5))
    assert collect.nav_catchup({"instrument": "00881", "backfill_days": 7}, None, reopen,
                               force=False, window="w2") == [last]
