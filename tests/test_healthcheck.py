"""健康檢查的測試。

重點只有一件事：**哪些情況該警告、哪些不該**。

這支腳本的價值全在「不要吵」—— 覆蓋率不足不出分、非交易日有空快照，
都是設計好的行為，報成異常的話人就會開始忽略它的輸出。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from scripts import healthcheck as hc


def _snap(day: date, *, taiex=1.0, eos=50, published=True, available=100.0,
          dims=None, washout=True, nav=1.0):
    def fld(v):
        return ({"value": v, "status": "ok"} if v is not None
                else {"value": None, "status": "missing"})
    block = {"eos": eos, "published": published, "available": available,
             "rating": "中性", "dimensions": dims or {"W1": {"earned": 1.0}}}
    payload = {"trade_date": day.isoformat(),
               "fields": {"taiex": fld(taiex), "nav": fld(nav)},
               "eos": dict(block)}
    if washout:
        payload["eos"]["washout"] = dict(block)
    return payload


class _FrozenDate(date):
    """健康檢查眼中的今天：固定為假資料最後一天（12/11）的隔天。"""

    @classmethod
    def today(cls):
        return cls(2026, 12, 12)


@pytest.fixture
def fake_store(monkeypatch):
    """用一份記憶體裡的假快照集合取代 store。"""
    data: dict[tuple[str, date], dict] = {}

    monkeypatch.setattr(hc.store, "all_days",
                        lambda inst: sorted(d for (i, d) in data if i == inst))
    monkeypatch.setattr(hc.store, "load", lambda inst, day: data.get((inst, day)))
    # 「距今幾天」要以固定的今天計算，否則假資料（12/7 起）過幾天就被判成
    # 「收集器可能停了」，測試會隨真實日期失效。
    monkeypatch.setattr(hc, "date", _FrozenDate)
    return data


D0 = date(2026, 12, 7)


def _fill(data, n=5, **kw):
    for i in range(n):
        d = D0 + timedelta(days=i)
        data[(hc.MARKET, d)] = _snap(d, **kw)
        data[(hc.ETF, d)] = _snap(d, **kw)
    return D0 + timedelta(days=n - 1)


def test_a_clean_run_warns_about_nothing(fake_store):
    _fill(fake_store)
    _report, warn = hc.check(15)
    assert warn == []


def test_a_non_trading_day_is_not_an_anomaly(fake_store):
    """非交易日也會有空快照 —— 那是排程的正常產物，不是異常。"""
    last = _fill(fake_store)
    sat = last + timedelta(days=1)
    fake_store[(hc.MARKET, sat)] = _snap(sat, taiex=None, published=False,
                                         available=0.0, eos=None)
    _report, warn = hc.check(15)
    assert warn == []


def test_a_trading_day_without_a_score_is_an_anomaly(fake_store):
    """交易日卻沒出分才是該喊的 —— 收集器不會為此報錯。"""
    _fill(fake_store, n=4)
    bad = D0 + timedelta(days=4)
    fake_store[(hc.MARKET, bad)] = _snap(bad, published=False, available=59.0)
    fake_store[(hc.ETF, bad)] = _snap(bad)
    _report, warn = hc.check(15)
    assert any("沒有燈號分數" in w for w in warn)


def test_a_partial_washout_coverage_is_an_anomaly(fake_store):
    """可得滿分不到 100 代表有構面安靜消失了，要指名是哪一個。"""
    _fill(fake_store, n=4)
    bad = D0 + timedelta(days=4)
    s = _snap(bad)
    s["eos"]["washout"].update(available=80.0,
                               dimensions={"W1": {"earned": None},
                                           "W2": {"earned": 5.0}})
    fake_store[(hc.MARKET, bad)] = s
    fake_store[(hc.ETF, bad)] = _snap(bad)
    _report, warn = hc.check(15)
    assert any("W1" in w and "80" in w for w in warn)


def test_a_missing_nav_is_called_out(fake_store):
    """NAV 是最常延遲的一欄，單獨點名才知道 00881 為什麼不出分。"""
    _fill(fake_store, n=4)
    d = D0 + timedelta(days=4)
    fake_store[(hc.MARKET, d)] = _snap(d)
    fake_store[(hc.ETF, d)] = _snap(d, nav=None)
    # d 是週五：它的 NAV 下週一才會揭露，所以截止日取週二（下週二的 W4）
    _report, warn = hc.check(15, before=date(2026, 12, 15))
    assert any("NAV 缺值" in w for w in warn)


def test_a_stale_latest_day_is_an_anomaly(fake_store):
    """最新交易日落後太多天 = 收集器停了，這是最嚴重的一種安靜失敗。"""
    old = hc.date.today() - timedelta(days=30)
    fake_store[(hc.MARKET, old)] = _snap(old)
    fake_store[(hc.ETF, old)] = _snap(old)
    _report, warn = hc.check(15)
    assert any("收集器可能停了" in w for w in warn)


def test_is_trading_day_follows_the_taiex_field():
    assert hc.is_trading_day(_snap(D0)) is True
    assert hc.is_trading_day(_snap(D0, taiex=None)) is False
    assert hc.is_trading_day({}) is False


def test_no_snapshots_at_all_is_reported_not_crashed(fake_store):
    _report, warn = hc.check(15)
    assert warn and "沒有任何快照" in warn[0]


def test_today_still_being_collected_is_not_an_anomaly(fake_store):
    """W4 延遲到晚上才跑時，當天快照已由 W1 寫出，但 NAV 與洗盤 W4 本來就還沒到。

    2026-12-16 20:12 的 W4（原定 09:05）就是這樣被判成「12/16 NAV 缺值」。
    截止日當天的資料只報告、不列入異常。
    """
    last = _fill(fake_store)            # 12/7–12/11 齊全
    today = last + timedelta(days=1)    # 12/12：W1 已寫出，NAV 與洗盤 W4 未到
    s = _snap(today)
    s["eos"]["washout"].update(available=85.0,
                               dimensions={"W4": {"earned": None}})
    fake_store[(hc.MARKET, today)] = s
    fake_store[(hc.ETF, today)] = _snap(today, nav=None)

    report, warn = hc.check(15, before=today)
    assert warn == []
    assert any("尚在收集中" in r for r in report)


def test_a_gap_before_the_cutoff_is_still_reported(fake_store):
    """截止日之前的交易日照樣檢查：前一交易日缺 NAV 仍要喊。"""
    last = _fill(fake_store, n=4)
    bad = last + timedelta(days=1)
    fake_store[(hc.MARKET, bad)] = _snap(bad)
    fake_store[(hc.ETF, bad)] = _snap(bad, nav=None)
    # bad 是週五，下一個營業日（週一）之後的截止日才該到齊
    _report, warn = hc.check(15, before=bad + timedelta(days=4))
    assert any(str(bad) in w and "NAV 缺值" in w for w in warn)


def test_the_cutoff_defaults_to_today(fake_store):
    """不給截止日時以「今天」為準（測試中固定為 12/12）。"""
    last = _fill(fake_store)
    today = hc.date.today()
    fake_store[(hc.MARKET, today)] = _snap(today)
    fake_store[(hc.ETF, today)] = _snap(today, nav=None)
    assert last < today
    _report, warn = hc.check(15)
    assert warn == []


def test_schedule_cutoff_uses_the_planned_fire_day(fake_store, monkeypatch, capsys):
    """排程執行時截止日取 cron 原定觸發日：延遲 11 小時仍以當天為截止日。"""
    seen = {}

    def fake_check(days, before=None):
        seen["before"] = before
        return [], []

    monkeypatch.setattr(hc, "check", fake_check)

    class _Late(hc.datetime):
        @classmethod
        def now(cls, tz=None):
            # 2026-12-16 20:12 台北 = W4（01:05 UTC，週三）延遲約 11 小時
            return hc.datetime(2026, 12, 16, 12, 12, tzinfo=hc.schedule.timezone.utc
                               ).astimezone(tz)

    monkeypatch.setattr(hc, "datetime", _Late)
    assert hc.main(["--schedule", "5 1 * * 2-6"]) == 0
    assert seen["before"] == date(2026, 12, 16)


def test_explicit_before_argument(monkeypatch):
    seen = {}
    monkeypatch.setattr(hc, "check",
                        lambda days, before=None: (seen.update(before=before), ([], []))[1])
    assert hc.main(["--before", "2026-12-15"]) == 0
    assert seen["before"] == date(2026, 12, 15)


def test_friday_nav_is_not_due_on_saturday(fake_store):
    """週五 NAV 只能從週一的 MIS 揭露檔取得：週六的 W4 不該判它缺值。

    2026-12-19（週六）的 W4 就是這樣把 12/18 判成 NAV 缺值而失敗。
    """
    last = _fill(fake_store, n=4)                 # 12/7–12/10
    fri = last + timedelta(days=1)                # 12/11（週五）
    fake_store[(hc.MARKET, fri)] = _snap(fri)
    fake_store[(hc.ETF, fri)] = _snap(fri, nav=None)
    report, warn = hc.check(15, before=fri + timedelta(days=1))   # 週六
    assert warn == []
    assert any("暫不列入" in r and str(fri) in r for r in report)


def test_midweek_nav_is_due_the_next_day(fake_store):
    """週二到週五的 W4 檢查前一天：MIS 當天就有，缺了就是真的缺。"""
    _fill(fake_store, n=3)                        # 12/7–12/9
    wed = date(2026, 12, 9)
    fake_store[(hc.ETF, wed)] = _snap(wed, nav=None)
    _report, warn = hc.check(15, before=date(2026, 12, 10))
    assert any(str(wed) in w and "NAV 缺值" in w for w in warn)


def test_nav_due_rule():
    fri, sat, mon, tue = (date(2026, 12, 18), date(2026, 12, 19),
                          date(2026, 12, 21), date(2026, 12, 22))
    assert hc.next_weekday(fri) == mon
    assert hc.nav_due(fri, sat) is False
    assert hc.nav_due(fri, mon) is True
    assert hc.nav_due(mon, tue) is True
