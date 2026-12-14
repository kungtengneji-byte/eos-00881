"""由排程的 cron 字串反推「這一跑原本要收哪一天」。

GitHub Actions 的排程會延遲，嚴重時晚上十幾個小時（2026-12 實測：
週五 15:15 的 W1 拖到週六 08:33 才跑）。原本收集器用 date.today()
決定目標日，延遲一跨日就會：

  * W1／W2 跑去收隔天（常常是週六，非交易日），當天反而沒人收
  * W2 在隔天中午跑，當天 NAV 照理已公布卻被當成「隔天」去找

所以目標日改成「這個 cron 最近一次『應該』觸發的時間」落在台北的哪一天。
只要延遲不超過同一個 cron 兩次觸發的間隔（每日窗為 24 小時），就一定對到
原本那一次；超過的話前一次已經被下一次蓋過，缺口由 W4 回補。

只支援本 repo 用到的 cron 形式：分、時為單一數字，日、月為 *，
星期為 *、單一數字、a-b 範圍或逗號清單。其餘一律拒絕，不猜。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

TAIPEI = timezone(timedelta(hours=8))


def _dow_set(field: str) -> set[int]:
    """cron 星期欄位（0=週日 … 6=週六，7 也當週日）轉成集合。"""
    if field == "*":
        return set(range(7))
    out: set[int] = set()
    for part in field.split(","):
        if "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
            if a > b:
                raise ValueError(f"不支援的星期範圍：{part}")
            out.update(range(a, b + 1))
        else:
            out.add(int(part))
    return {d % 7 for d in out}


def last_fire_utc(cron: str, now: datetime) -> datetime:
    """cron（UTC）在 now 之前（含）最近一次應觸發的 UTC 時間。"""
    parts = cron.split()
    if len(parts) != 5:
        raise ValueError(f"cron 必須是五個欄位：{cron!r}")
    minute, hour, dom, month, dow = parts
    if dom != "*" or month != "*":
        raise ValueError(f"不支援指定日或月的 cron：{cron!r}")
    m, h = int(minute), int(hour)
    days = _dow_set(dow)

    now = now.astimezone(timezone.utc)
    for back in range(8):
        d = (now - timedelta(days=back)).date()
        fire = datetime(d.year, d.month, d.day, h, m, tzinfo=timezone.utc)
        # Python weekday 週一=0；cron 週日=0
        if fire <= now and (fire.weekday() + 1) % 7 in days:
            return fire
    raise ValueError(f"一週內找不到 {cron!r} 的觸發時間")


def scheduled_day(cron: str, now: datetime) -> date:
    """這一跑原本服務的台北日期。"""
    return last_fire_utc(cron, now).astimezone(TAIPEI).date()


def delay_hours(cron: str, now: datetime) -> float:
    return (now.astimezone(timezone.utc) - last_fire_utc(cron, now)).total_seconds() / 3600
