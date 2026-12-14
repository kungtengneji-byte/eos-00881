"""排程延遲時的目標日推算。

案例取自 2026-12 的實際 Actions 紀錄：排程延遲 12–17 小時，
原本用 date.today() 的收集器因此把週五的 W1、W2 跑成「收週六」。
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from eos import schedule

W3 = "35 21 * * 0-4"
W1 = "15 7 * * 1-5"
W2 = "35 11 * * 1-5"
W2_RETRY = "35 13 * * 1-5"
W4 = "5 1 * * 2-6"


def utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


@pytest.mark.parametrize("cron, ran_at, expected", [
    # 準時：當天就是當天
    (W1, utc(2026, 12, 11, 7, 25), date(2026, 12, 11)),
    (W2, utc(2026, 12, 11, 11, 46), date(2026, 12, 11)),
    # 週五 15:15 的 W1 拖到週六 08:33（台北）才跑 —— 該收週五，不是週六
    (W1, utc(2026, 12, 12, 0, 33), date(2026, 12, 11)),
    # 週五 19:35／21:35 的 W2 拖到週六 12:27／14:41（台北）
    (W2, utc(2026, 12, 12, 4, 26), date(2026, 12, 11)),
    (W2_RETRY, utc(2026, 12, 12, 6, 41), date(2026, 12, 11)),
    # 週四 15:15 的 W1 拖到週五 08:15（台北），還沒開盤 —— 該收週四
    (W1, utc(2026, 12, 11, 0, 14), date(2026, 12, 10)),
    # W3 原定台北週五 05:35（UTC 週四 21:35），延遲到台北週五 19:06 仍是週五
    (W3, utc(2026, 12, 11, 11, 5), date(2026, 12, 11)),
    # W3 週日 UTC 21:35 = 台北週一 05:35
    (W3, utc(2026, 12, 13, 21, 40), date(2026, 12, 14)),
    # W4 原定台北週六 09:05，延遲到週六 23:30 —— 仍是週六
    (W4, utc(2026, 12, 12, 15, 29), date(2026, 12, 12)),
])
def test_scheduled_day_survives_delay(cron, ran_at, expected):
    assert schedule.scheduled_day(cron, ran_at) == expected


def test_weekend_run_maps_back_to_friday():
    """週一到五的 cron 在週日被觸發（延遲極端時）仍對回週五那一次。"""
    assert schedule.scheduled_day(W1, utc(2026, 12, 13, 3, 0)) == date(2026, 12, 11)


def test_exact_fire_time_counts_as_that_fire():
    assert schedule.last_fire_utc(W1, utc(2026, 12, 14, 7, 15)) == utc(2026, 12, 14, 7, 15)


def test_delay_hours():
    assert schedule.delay_hours(W1, utc(2026, 12, 12, 0, 33)) == pytest.approx(17.3, abs=0.01)


def test_dow_list_and_sunday_seven():
    assert schedule._dow_set("1,3,5") == {1, 3, 5}
    assert schedule._dow_set("7") == {0}
    assert schedule._dow_set("*") == set(range(7))


@pytest.mark.parametrize("bad", ["*/5 * * * *", "15 7 1 * *", "15 7 * 12 *", "15 7 * *", "15 7 * * 5-1"])
def test_unsupported_cron_is_refused_not_guessed(bad):
    with pytest.raises(ValueError):
        schedule.last_fire_utc(bad, utc(2026, 12, 14, 8, 0))


def test_workflow_crons_are_all_supported():
    """collect.yml 裡每一條 cron 都要解析得了，否則排程那一跑會直接失敗。"""
    import re
    from pathlib import Path
    wf = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "collect.yml").read_text(encoding="utf-8")
    crons = re.findall(r'- cron: "([^"]+)"', wf)
    assert len(crons) == 5
    for c in crons:
        schedule.last_fire_utc(c, utc(2026, 12, 14, 8, 0))


def test_collect_uses_scheduled_day_not_today(monkeypatch):
    """collect.py --schedule：目標日跟著 cron 原定時間走，不是跟著執行當下。"""
    import collect

    seen = {}
    monkeypatch.setattr(collect, "run_parts",
                        lambda cfg, day, parts, force: seen.setdefault("day", day) and {"x": 1})
    monkeypatch.setattr(collect, "score_and_save", lambda *a, **k: None)
    monkeypatch.setattr(collect, "write_index", lambda cfg: None)

    class FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return utc(2026, 12, 12, 0, 33).astimezone(tz)   # 台北週六 08:33

    monkeypatch.setattr(collect, "datetime", FrozenDT)
    collect.main(["--instrument", "00881", "--window", "w1", "--schedule", W1])
    assert seen["day"] == date(2026, 12, 11)
