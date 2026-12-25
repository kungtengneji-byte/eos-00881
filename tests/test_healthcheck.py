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
def mis_file(monkeypatch, tmp_path):
    """假的 MIS 揭露檔目錄。呼叫 mis_file(某天) 代表那天的揭露檔已經出現。"""
    monkeypatch.setattr(hc, "MIS_CACHE", tmp_path)

    def add(day: date) -> None:
        d = tmp_path / hc.ETF
        d.mkdir(exist_ok=True)
        (d / f"etf_{day:%Y%m%d}.json").write_text("{}", encoding="utf-8")
    return add


@pytest.fixture
def fake_store(monkeypatch, mis_file):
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


def _trading(data, d, **kw):
    """一般交易日：兩個標的都有快照。"""
    data[(hc.MARKET, d)] = _snap(d)
    data[(hc.ETF, d)] = _snap(d, **kw)


def _closed(data, d):
    """休市日：收集器照跑，大盤來源答覆了但沒有當天的資料。

    燈號那格刻意給有發布的分數 —— 它由歷史序列推導，假日照樣算得出來
    （2026-12-25 的快照就寫著 49 分），不能拿它當交易日的證據。
    """
    data[(hc.MARKET, d)] = _snap(d, taiex=None, washout=False)
    data[(hc.ETF, d)] = _snap(d, nav=None, eos=None, published=False, available=0.0)


def _today_is(monkeypatch, y, m, d):
    monkeypatch.setattr(_FrozenDate, "today", classmethod(lambda cls: cls(y, m, d)))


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
    _trading(fake_store, date(2026, 12, 14))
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
    _trading(fake_store, bad + timedelta(days=3))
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


def test_midweek_nav_is_due_once_the_next_disclosure_is_out(fake_store, mis_file):
    """週二到週五的 W4 檢查前一天：當天的 MIS 檔已經出來還是缺，就是真的缺。"""
    _fill(fake_store, n=3)                        # 12/7–12/9
    wed, thu = date(2026, 12, 9), date(2026, 12, 10)
    fake_store[(hc.ETF, wed)] = _snap(wed, nav=None)
    mis_file(thu)
    _report, warn = hc.check(15, before=thu)
    assert any(str(wed) in w and "NAV 缺值" in w for w in warn)


def test_midweek_gap_is_reported_a_day_later_when_mis_was_down(fake_store):
    """W4 那一跑 MIS 抓不到：當天看不出是不是營業日，先不報；
    隔天有了大盤收盤就一定報，不會漏。"""
    _fill(fake_store, n=3)
    wed, thu, fri = (date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11))
    fake_store[(hc.ETF, wed)] = _snap(wed, nav=None)
    assert hc.check(15, before=thu)[1] == []
    _trading(fake_store, thu)
    _report, warn = hc.check(15, before=fri)
    assert any(str(wed) in w and "NAV 缺值" in w for w in warn)


# ---------------------------------------------------------------- 國定假日

THU, FRI = date(2026, 12, 24), date(2026, 12, 25)          # 12/25 行憲紀念日休市
SAT, MON, TUE = date(2026, 12, 26), date(2026, 12, 28), date(2026, 12, 29)


@pytest.fixture
def christmas(fake_store, mis_file, monkeypatch):
    """12/21–12/24 正常交易，12/24 的 NAV 還沒揭露，12/25（週五）休市。"""
    for i in range(3):
        _trading(fake_store, date(2026, 12, 21) + timedelta(days=i))
    _trading(fake_store, THU, nav=None)
    mis_file(THU)
    _closed(fake_store, FRI)
    _today_is(monkeypatch, 2026, 12, 29)
    return fake_store


@pytest.mark.parametrize("cutoff", [FRI, SAT])
def test_friday_holiday_does_not_make_thursday_nav_overdue(christmas, cutoff):
    """2026-12-25 15:34 的失敗信：12/24 的 NAV 要到 12/28 才揭露，
    假日當天與隔天週六的 W4 都不該判它缺值。"""
    report, warn = hc.check(15, before=cutoff)
    assert warn == []
    assert any("暫不列入" in r and str(THU) in r for r in report)


def test_nav_still_missing_after_the_holiday_is_an_anomaly(christmas):
    """假日過後的營業日已經收完，12/24 還缺就是真的缺。"""
    _trading(christmas, MON)
    _report, warn = hc.check(15, before=TUE)
    assert [w for w in warn if "NAV 缺值" in w and str(THU) in w]


def test_nav_filled_after_the_holiday_is_clean(christmas):
    _trading(christmas, MON)
    christmas[(hc.ETF, THU)] = _snap(THU)
    assert hc.check(15, before=TUE)[1] == []


def test_midweek_holiday(fake_store, monkeypatch):
    """端午 2027-06-09（週三）：週二的 NAV 要到週四才揭露。"""
    tue, wed, thu, fri = (date(2027, 6, d) for d in (8, 9, 10, 11))
    _today_is(monkeypatch, 2027, 6, 11)
    _trading(fake_store, date(2027, 6, 7))
    _trading(fake_store, tue, nav=None)
    _closed(fake_store, wed)
    assert hc.check(15, before=wed)[1] == []
    assert hc.check(15, before=thu)[1] == []       # 週四的 MIS 還沒換檔
    _trading(fake_store, thu)
    assert any("NAV 缺值" in w for w in hc.check(15, before=fri)[1])


LUNAR_LAST = date(2027, 2, 1)                       # 節前最後交易日（週一）
LUNAR_CLOSED = [date(2027, 2, d) for d in (2, 3, 4, 5, 8, 9, 10)]


@pytest.fixture
def lunar(fake_store):
    _trading(fake_store, date(2027, 1, 29))
    _trading(fake_store, LUNAR_LAST, nav=None)
    return fake_store


@pytest.mark.parametrize("day", [2, 3, 4, 5, 6, 9, 10, 11])
def test_lunar_new_year_stays_quiet(lunar, monkeypatch, day):
    """連假裡的每一次 W4 都不該報：NAV 還沒到期，收集器也沒有停。"""
    today = date(2027, 2, day)
    for d in LUNAR_CLOSED:
        if d <= today:
            _closed(lunar, d)
    _today_is(monkeypatch, 2027, 2, day)
    assert hc.check(15, before=today)[1] == []


def test_lunar_new_year_with_settlement_days_in_the_mis_file(lunar, mis_file, monkeypatch):
    """2/2、2/3 只辦結算交割，MIS 可能照常換檔：不該因此說收集器停了，
    但節前最後一天的 NAV 這時已經揭露，還缺就要報。"""
    for d in LUNAR_CLOSED:
        _closed(lunar, d)
    mis_file(date(2027, 2, 2))
    mis_file(date(2027, 2, 3))
    _today_is(monkeypatch, 2027, 2, 11)
    _report, warn = hc.check(15, before=date(2027, 2, 11))
    assert len(warn) == 1 and str(LUNAR_LAST) in warn[0] and "NAV 缺值" in warn[0]


def test_nav_missing_after_lunar_new_year_is_an_anomaly(lunar, monkeypatch):
    for d in LUNAR_CLOSED:
        _closed(lunar, d)
    _trading(lunar, date(2027, 2, 11))
    _today_is(monkeypatch, 2027, 2, 12)
    _report, warn = hc.check(15, before=date(2027, 2, 12))
    assert any(str(LUNAR_LAST) in w and "NAV 缺值" in w for w in warn)


# ---------------------------------------------------------------- 收集器真的停了

def test_missing_snapshots_are_not_mistaken_for_holidays(fake_store, monkeypatch):
    """沒有快照不等於休市：連續三個平日什麼都沒收到，就要說收集器可能停了。"""
    _fill(fake_store)                              # 12/7–12/11
    _today_is(monkeypatch, 2026, 12, 16)           # 週三：只有週一、週二不明
    assert hc.check(15)[1] == []
    _today_is(monkeypatch, 2026, 12, 17)
    assert any("收集器可能停了" in w for w in hc.check(15)[1])


def test_empty_answers_on_real_trading_days_are_still_caught(fake_store, mis_file, monkeypatch):
    """證交所被打太快會回空資料，快照長得像休市；MIS 照常換檔就拆穿它。"""
    _fill(fake_store)
    for i in range(3):
        d = date(2026, 12, 14) + timedelta(days=i)
        _closed(fake_store, d)
        mis_file(d)
    _today_is(monkeypatch, 2026, 12, 17)
    assert any("收集器可能停了" in w for w in hc.check(15)[1])


def test_business_day_evidence(fake_store):
    d = date(2026, 12, 25)
    assert hc.business_day(d, set()) is None                       # 沒有快照：不知道
    fake_store[(hc.MARKET, d)] = {"fields": {}}
    assert hc.business_day(d, set()) is None                       # 來源失敗：不知道
    _closed(fake_store, d)
    assert hc.business_day(d, set()) is False                      # 答覆了但沒有當天
    assert hc.business_day(d, {d}) is True                         # MIS 出過當天的檔
    _trading(fake_store, d)
    assert hc.business_day(d, set()) is True
    assert hc.business_day(date(2026, 12, 26), set()) is False     # 週末


def test_mis_file_days_ignores_unrelated_files(mis_file, tmp_path):
    mis_file(THU)
    (tmp_path / hc.ETF / "etf_None.json").write_text("{}", encoding="utf-8")
    assert hc.mis_file_days(hc.ETF) == {THU}
    assert hc.mis_file_days("0050") == set()
