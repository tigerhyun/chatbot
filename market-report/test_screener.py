"""규칙 계산 확인용 테스트.  python -m pytest test_screener.py  또는  python test_screener.py"""
import math

import pandas as pd

import screener as sc


def frame(closes, start="2025-01-01", highs=None):
    idx = pd.bdate_range(start=start, periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    h = pd.Series(highs if highs is not None else closes, index=idx, dtype=float)
    return pd.DataFrame({"Open": c, "High": h, "Low": c, "Close": c, "Volume": 1000}, index=idx)


def test_market_up_and_down():
    up = frame([100 + i * 0.5 for i in range(300)])
    s = sc.market_status(up)
    assert s["above"] and s["rising"] and s["ok"]
    down = frame([300 - i * 0.5 for i in range(300)])
    s = sc.market_status(down)
    assert not s["above"] and not s["rising"] and not s["ok"]


def test_prior_months_high_excludes_current_month():
    df = frame([100.0] * 300, start="2025-01-01")
    cur = df.index[-1].to_period("M")
    # 이번 달에 넣은 큰 고가는 제외돼야 함
    df.loc[df.index.to_period("M") == cur, "High"] = 999
    assert sc.prior_months_high(df, 12) == 100


def test_prior_months_high_needs_history():
    assert math.isnan(sc.prior_months_high(frame([100.0] * 120), 12))


def test_breakout_new_and_old():
    closes = [100.0] * 300 + [105, 106]
    b = sc.breakout(frame(closes), 12, 5)
    assert b["level"] == 100 and b["broken"] and b["new"]
    # 시작일이 고정이라 마지막 날은 이번 달 중순: 이미 며칠째 고점 위
    closes = [100.0] * 300 + [101 + i for i in range(20)]
    df = frame(closes)
    assert df.index[-1].day > 10
    b = sc.breakout(df, 12, 5)
    assert b["broken"] and not b["new"]
    b = sc.breakout(frame([100.0] * 300 + [97]), 12, 5)
    assert not b["broken"] and round(b["dist_pct"], 2) == round((100 / 97 - 1) * 100, 2)


def test_weekly_ma_and_disparity():
    df = frame([100.0] * 100)
    assert sc.weekly_ma(df, 10) == 100
    assert round(sc.disparity(df, 20)) == 100


def test_rank_sectors_and_leaders():
    stats = pd.DataFrame({
        "ret": [0.5, 0.4, 0.3, 0.1, 0.0, -0.1, 0.9],
        "sector": ["A", "A", "A", "B", "B", "B", "C"],
        "amount": [1e10, 1e9, 1e10, 1e10, 1e10, 1e10, 1e10],
    }, index=list("1234567"))
    top = sc.rank_sectors(stats, top=5, min_members=3)
    assert list(top.index) == ["A", "B"]          # C는 종목 1개라 제외
    lead = sc.pick_leaders(stats, ["A"], per_sector=2, min_amount=5e9)
    assert list(lead.index) == ["1", "3"]          # 거래대금 작은 2번 제외


def _rising(days):
    # 앞은 평평하다가 마지막 20일 급등 → 이격도 큼
    return [100.0] * (days - 20) + [100 * (1.03 ** i) for i in range(1, 21)]


def test_trim_starts_after_two_months_with_high_disparity():
    df = frame(_rising(200))
    buy = df.index[-1] - pd.Timedelta(days=70)
    h = sc.Holding("000001", "x", buy, 100, 100.0)
    r = sc.check_holding(df, h, trim_started=False)
    assert r.disparity20 >= 120
    assert r.trim_signal and r.trim_new and r.trim_qty == 10
    assert not r.exit_signal


def test_trim_not_before_two_months():
    df = frame(_rising(200))
    h = sc.Holding("000001", "x", df.index[-1] - pd.Timedelta(days=30), 100, 100.0)
    assert not sc.check_holding(df, h, trim_started=False).trim_signal


def test_trim_continues_on_remaining_qty_min_one():
    df = frame([100.0] * 200)
    h = sc.Holding("000001", "x", df.index[-1] - pd.Timedelta(days=90), 7, 90.0)
    r = sc.check_holding(df, h, trim_started=True)
    assert r.trim_signal and not r.trim_new and r.trim_qty == 1


def test_trim_started_before_remembers_past_signal():
    # 70일 전 매수, 급등 후 횡보 → 오늘 이격도는 낮아도 이미 시작된 것으로 봄
    closes = _rising(200) + [_rising(200)[-1]] * 25
    df = frame(closes)
    h = sc.Holding("000001", "x", df.index[-1] - pd.Timedelta(days=110), 50, 100.0)
    assert sc.disparity(df, 20) < 120
    assert sc.trim_started_before(df, h)
    r = sc.check_holding(df, h, trim_started=True)
    assert r.trim_signal and r.trim_qty == 5
    # 매수가 최근이면(60일 안 지남) 시작 전
    h2 = sc.Holding("000001", "x", df.index[-1] - pd.Timedelta(days=30), 50, 100.0)
    assert not sc.trim_started_before(df, h2)


def test_exit_below_10_week_line():
    df = frame([100.0] * 150 + [80.0])
    h = sc.Holding("000001", "x", df.index[0], 10, 100.0)
    r = sc.check_holding(df, h, trim_started=False)
    assert r.exit_signal
    assert r.exit_confirmed == (df.index[-1].weekday() == 4)


if __name__ == "__main__":
    n = 0
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); n += 1
    print(f"{n}개 테스트 통과")
