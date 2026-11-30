"""매매 규칙 계산 (데이터를 받아 판정만 함. 인터넷 접속 없음)

가격 표(DataFrame)는 날짜 인덱스와 Open/High/Low/Close/Volume 열을 가진다고 가정합니다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import pandas as pd


# ---------------------------------------------------------------- 시장 필터
def market_status(index_df: pd.DataFrame, ma_days: int = 120, slope_days: int = 20) -> dict:
    """코스피가 120일선 위에 있고, 120일선이 오르는 중인지."""
    c = index_df["Close"].dropna()
    ma = c.rolling(ma_days).mean()
    if len(c) < ma_days + slope_days + 1:
        raise ValueError("지수 데이터가 너무 짧습니다")
    last, ma_now, ma_prev = float(c.iloc[-1]), float(ma.iloc[-1]), float(ma.iloc[-1 - slope_days])
    above = last > ma_now
    rising = ma_now > ma_prev
    return {
        "date": c.index[-1],
        "close": last,
        "ma": ma_now,
        "ma_prev": ma_prev,
        "gap_pct": (last / ma_now - 1) * 100,
        "above": above,
        "rising": rising,
        "ok": above and rising,
    }


# ---------------------------------------------------------------- 지표
def period_return(close: pd.Series, days: int) -> float:
    close = close.dropna()
    if len(close) <= days:
        return math.nan
    return float(close.iloc[-1] / close.iloc[-1 - days] - 1)


def prior_months_high(df: pd.DataFrame, months: int = 12) -> float:
    """이번 달을 뺀, 직전 완성된 N개 월봉의 최고가. 상장 기간이 짧으면 NaN."""
    last = df.index[-1]
    this_month_start = pd.Timestamp(year=last.year, month=last.month, day=1)
    past = df[df.index < this_month_start]
    if past.empty:
        return math.nan
    monthly_high = past["High"].resample("ME").max().dropna()
    if len(monthly_high) < months:
        return math.nan
    return float(monthly_high.iloc[-months:].max())


def weekly_ma(df: pd.DataFrame, weeks: int = 10) -> float:
    """주봉(금요일 기준) 종가의 N주 이동평균. 이번 주는 최신 종가로 계산."""
    w = df["Close"].resample("W-FRI").last().dropna()
    if len(w) < weeks:
        return math.nan
    return float(w.iloc[-weeks:].mean())


def disparity(df: pd.DataFrame, days: int = 20) -> float:
    """이격도 = 종가 ÷ N일 이동평균 × 100"""
    c = df["Close"].dropna()
    if len(c) < days:
        return math.nan
    return float(c.iloc[-1] / c.iloc[-days:].mean() * 100)


def avg_amount(df: pd.DataFrame, days: int = 20) -> float:
    """최근 N일 평균 거래대금(원). 종가×거래량으로 근사."""
    d = df.dropna(subset=["Close", "Volume"]).iloc[-days:]
    if d.empty:
        return math.nan
    return float((d["Close"] * d["Volume"]).mean())


# ---------------------------------------------------------------- 주도 섹터·주도주
def rank_sectors(stats: pd.DataFrame, top: int = 5, min_members: int = 3) -> pd.DataFrame:
    """stats: index=종목코드, 열 ret(기간 수익률), sector.  업종별 수익률 중앙값 상위."""
    d = stats.dropna(subset=["ret", "sector"])
    g = d.groupby("sector")["ret"].agg(median="median", count="count")
    g = g[g["count"] >= min_members].sort_values("median", ascending=False)
    return g.head(top)


def pick_leaders(stats: pd.DataFrame, sectors: list[str], per_sector: int = 3,
                 min_amount: float = 0.0) -> pd.DataFrame:
    """주도 섹터 안에서 거래대금 기준을 넘는 종목 중 수익률 상위 N개."""
    d = stats[stats["sector"].isin(sectors)].dropna(subset=["ret"])
    d = d[d["amount"] >= min_amount]
    d = d.sort_values("ret", ascending=False)
    return d.groupby("sector", group_keys=False).head(per_sector)


def breakout(df: pd.DataFrame, months: int = 12, recent_days: int = 5) -> dict:
    """직전 12개월 월봉 최고가 돌파 여부. recent_days 안에 처음 넘었으면 '신규'."""
    level = prior_months_high(df, months)
    c = df["Close"].dropna()
    close = float(c.iloc[-1])
    if math.isnan(level):
        return {"level": level, "close": close, "broken": False, "new": False, "dist_pct": math.nan}
    broken = close > level
    new = broken and bool((c.iloc[-1 - recent_days:-1] <= level).any())
    return {
        "level": level,
        "close": close,
        "broken": broken,
        "new": new,
        "dist_pct": (level / close - 1) * 100,  # 고점까지 남은 %(음수면 이미 돌파)
    }


# ---------------------------------------------------------------- 보유 종목 점검
@dataclass
class Holding:
    code: str
    name: str
    buy_date: pd.Timestamp
    qty: int
    avg_price: float = math.nan


@dataclass
class HoldingCheck:
    holding: Holding
    close: float
    ma10w: float
    disparity20: float
    held_days: int
    exit_signal: bool = False        # 10주선 이탈
    exit_confirmed: bool = False     # 금요일 종가 기준 이탈(주봉 확정)
    trim_signal: bool = False        # 분할매도 진행
    trim_new: bool = False           # 오늘 새로 시작
    trim_qty: int = 0
    notes: list[str] = field(default_factory=list)


def trim_started_before(df: pd.DataFrame, h: Holding, *, trim_after_days: int = 60,
                        trim_disparity: float = 120.0) -> bool:
    """어제까지 분할매도 시작 조건을 한 번이라도 만족한 적이 있는지 (가격 기록만으로 판단, 따로 저장 불필요)."""
    c = df["Close"]
    disp = c / c.rolling(20).mean() * 100
    mask = ((df.index >= h.buy_date + pd.Timedelta(days=trim_after_days))
            & (df.index < df.index[-1]) & (disp >= trim_disparity).to_numpy())
    if not math.isnan(h.avg_price):
        mask &= (c > h.avg_price).to_numpy()
    return bool(mask.any())


def check_holding(df: pd.DataFrame, h: Holding, trim_started: bool, *,
                  ma_weeks: int = 10, trim_after_days: int = 60,
                  trim_disparity: float = 120.0, trim_ratio: float = 0.10) -> HoldingCheck:
    last = df.index[-1]
    close = float(df["Close"].iloc[-1])
    r = HoldingCheck(
        holding=h,
        close=close,
        ma10w=weekly_ma(df, ma_weeks),
        disparity20=disparity(df, 20),
        held_days=int((last - h.buy_date).days),
    )
    if not math.isnan(r.ma10w) and close < r.ma10w:
        r.exit_signal = True
        r.exit_confirmed = last.weekday() == 4
    in_profit = math.isnan(h.avg_price) or close > h.avg_price
    start_now = (r.held_days >= trim_after_days and r.disparity20 >= trim_disparity and in_profit)
    if trim_started or start_now:
        r.trim_signal = h.qty > 0
        r.trim_new = start_now and not trim_started
        r.trim_qty = max(1, math.floor(h.qty * trim_ratio)) if h.qty > 0 else 0
    if not in_profit:
        r.notes.append("평균 매수가 아래")
    return r
