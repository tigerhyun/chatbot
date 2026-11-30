"""매일 장 마감 후 시장 점검 리포트를 만듭니다.

    python report.py           # 실제 데이터로 리포트 생성 후 브라우저로 열기
    python report.py --demo    # 인터넷 없이 가짜 데이터로 화면만 확인
    python report.py --no-open # 브라우저를 열지 않음

리포트는 reports/ 폴더에 날짜 이름의 HTML 파일로 저장됩니다.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import smtplib
from email.mime.text import MIMEText
import sys
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import screener as sc

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
REPORTS = HERE / "reports"
CACHE_URL = "https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/refs/heads/master/data/listing/desc/{d}.csv"


# ================================================================ 설정
def load_config() -> dict:
    with open(HERE / "config.json", encoding="utf-8") as f:
        cfg = json.load(f)
    return {k: v for k, v in cfg.items() if not k.startswith("_")}


# ================================================================ 데이터 가져오기
def fetch_listing(cfg: dict) -> pd.DataFrame:
    import FinanceDataReader as fdr
    try:
        df = fdr.StockListing("KRX")
    except Exception as err:   # 거래소 사이트 접속이 막히면 공개 캐시 파일에서 직접 읽기
        print(f"  기본 경로 실패({err}), 예비 경로로 시도")
        df = None
        for back in range(0, 10):
            d = (date.today() - timedelta(days=back)).isoformat()
            try:
                df = pd.read_csv(CACHE_URL.replace("/desc/", "/krx/").format(d=d), dtype={"Code": str})
                break
            except Exception:
                continue
        if df is None:
            raise RuntimeError("종목 목록을 받지 못했습니다") from err
    df = df[df["Market"].isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"])]
    df = df[df["Code"].str.endswith("0")]                      # 우선주 제외
    df = df[~df["Name"].str.contains("스팩|리츠", regex=True)]
    df = df[pd.to_numeric(df["Marcap"], errors="coerce") >= cfg["min_marcap_eok"] * 1e8]
    return df[["Code", "Name", "Market", "Marcap"]].reset_index(drop=True)


def fetch_sector_map() -> pd.Series:
    """종목코드 → 업종. 최신 목록에 업종이 비어 있으면 과거 날짜에서 찾고, 그래도 없으면 동봉 파일."""
    DATA.mkdir(exist_ok=True)
    saved = DATA / "sectors.csv"
    if saved.exists() and time.time() - saved.stat().st_mtime < 30 * 86400:
        m = pd.read_csv(saved, dtype=str).set_index("Code")["Sector"]
    else:
        m = None
        today = date.today()
        for back in range(0, 400, 1):
            d = today - timedelta(days=back)
            if back > 14 and d.day > 5:          # 2주 이후로는 매달 1~5일만 시도
                continue
            try:
                df = pd.read_csv(CACHE_URL.format(d=d.isoformat()), dtype=str)
            except Exception:
                continue
            if "Industry" in df and df["Industry"].notna().sum() > 1000:
                m = df.dropna(subset=["Industry"]).set_index("Code")["Industry"]
                break
        if m is None:
            m = pd.read_csv(HERE / "sectors_base.csv", dtype=str).set_index("Code")["Sector"]
        m.rename("Sector").rename_axis("Code").reset_index().to_csv(saved, index=False, encoding="utf-8-sig")
    base = pd.read_csv(HERE / "sectors_base.csv", dtype=str).set_index("Code")["Sector"]
    m = m.combine_first(base)
    override = HERE / "sector_overrides.csv"
    if override.exists():
        o = pd.read_csv(override, dtype=str, comment="#").dropna()
        m = o.set_index("Code")["Sector"].combine_first(m)
    return m


def fetch_prices(codes: list[str], start: str) -> tuple[dict[str, pd.DataFrame], list[str]]:
    import FinanceDataReader as fdr

    def one(code):
        for attempt in range(3):
            try:
                df = fdr.DataReader(code, start)
                if df is not None and len(df):
                    return code, df
            except Exception:
                time.sleep(1 + attempt)
        return code, None

    out, failed = {}, []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, (code, df) in enumerate(ex.map(one, codes), 1):
            if df is None:
                failed.append(code)
            else:
                out[code] = df
            if i % 100 == 0:
                print(f"  주가 {i}/{len(codes)}")
    return out, failed


def fetch_index(start: str) -> pd.DataFrame:
    import FinanceDataReader as fdr
    return fdr.DataReader("KS11", start)


# ================================================================ 보유 종목
def load_holdings() -> list[sc.Holding]:
    """holdings.csv 파일, 없으면 환경 변수 HOLDINGS_CSV(GitHub 비밀 설정)에서 읽음."""
    import io
    p = HERE / "holdings.csv"
    if p.exists():
        text = p.read_text(encoding="utf-8-sig")
    else:
        text = os.environ.get("HOLDINGS_CSV", "").strip()
    if not text:
        return []
    if not text.lower().lstrip().startswith(("code", "#")):
        text = "code,name,buy_date,qty,avg_price\n" + text
    df = pd.read_csv(io.StringIO(text), dtype=str, comment="#", skipinitialspace=True)
    df = df.dropna(subset=["code", "buy_date", "qty"])
    out = []
    for _, r in df.iterrows():
        avg = str(r.get("avg_price") or "").strip()
        out.append(sc.Holding(
            code=r["code"].strip().zfill(6),
            name=str(r.get("name") or "").strip() if str(r.get("name")) != "nan" else "",
            buy_date=pd.Timestamp(r["buy_date"].strip()),
            qty=int(float(r["qty"])),
            avg_price=float(avg) if avg not in ("", "nan") else math.nan,
        ))
    return out


# ================================================================ 분석
def analyze(cfg, listing, sectors, prices, index_df, holdings, failed):
    mkt = sc.market_status(index_df, cfg["market_ma_days"], cfg["market_slope_days"])

    rows = []
    for _, r in listing.iterrows():
        df = prices.get(r["Code"])
        if df is None or len(df) < 30:
            continue
        rows.append({
            "code": r["Code"], "name": r["Name"], "market": r["Market"],
            "sector": sectors.get(r["Code"]),
            "ret": sc.period_return(df["Close"], cfg["sector_return_days"]),
            "amount": sc.avg_amount(df, 20),
            "close": float(df["Close"].iloc[-1]),
            "chg": sc.period_return(df["Close"], 1),
        })
    stats = pd.DataFrame(rows).set_index("code")

    top = sc.rank_sectors(stats, cfg["top_sectors"], cfg["min_sector_members"])
    leaders = sc.pick_leaders(stats, list(top.index), cfg["leaders_per_sector"],
                              cfg["min_avg_amount_eok"] * 1e8)
    lead_rows = []
    for code, r in leaders.iterrows():
        b = sc.breakout(prices[code], cfg["breakout_months"], cfg["new_breakout_days"])
        lead_rows.append({**r.to_dict(), "code": code, **b})
    lead = pd.DataFrame(lead_rows)

    # 보유 종목
    checks = []
    for h in holdings:
        df = prices.get(h.code)
        if df is None:
            continue
        if not h.name:
            h.name = listing.set_index("Code")["Name"].get(h.code, h.code)
        started = sc.trim_started_before(df, h, trim_after_days=cfg["trim_after_days"],
                                         trim_disparity=cfg["trim_disparity"])
        c = sc.check_holding(df, h, started, ma_weeks=cfg["exit_ma_weeks"],
                             trim_after_days=cfg["trim_after_days"],
                             trim_disparity=cfg["trim_disparity"], trim_ratio=cfg["trim_ratio"])
        checks.append(c)

    return {
        "market": mkt, "stats": stats, "sectors": top, "leaders": lead,
        "checks": checks, "failed": failed,
        "universe": len(listing), "loaded": len(prices),
    }


# ================================================================ HTML
def won(x):
    return "-" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:,.0f}"


def pct(x, sign=True):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "-"
    cls = "up" if x > 0 else "down" if x < 0 else ""
    return f'<span class="{cls}">{x:+.1f}%</span>' if sign else f"{x:.1f}%"


def e(s):
    return html.escape(str(s))


def render(res: dict, cfg: dict, demo: bool = False) -> str:
    m = res["market"]
    d = m["date"].date()
    badge = '<span class="badge ok">통과</span>' if m["ok"] else '<span class="badge no">미통과</span>'
    reason = []
    reason.append(("위" if m["above"] else "아래") + f" (120일선과 {m['gap_pct']:+.1f}%)")
    reason.append("120일선 " + ("상승 중" if m["rising"] else "하락 중") +
                  f" ({cfg['market_slope_days']}거래일 전 {won(m['ma_prev'])} → 지금 {won(m['ma'])})")

    # 보유 종목
    hold_html = ""
    if res["checks"]:
        trs = []
        for c in res["checks"]:
            h = c.holding
            acts = []
            if c.exit_signal:
                acts.append('<b class="down">10주선 이탈 → 매도</b>' +
                            ("" if c.exit_confirmed else ' <small>(금요일 종가로 확정)</small>'))
            if c.trim_signal:
                acts.append(f'<b class="warn">분할매도 {c.trim_qty}주</b>' +
                            (" <small>(오늘 시작)</small>" if c.trim_new else ""))
            if not acts:
                acts.append('<span class="muted">유지</span>')
            pl = (c.close / h.avg_price - 1) * 100 if not math.isnan(h.avg_price) else math.nan
            trs.append(f"<tr><td>{e(h.name)}<br><small class='muted'>{h.code}</small></td>"
                       f"<td class='r'>{won(c.close)}</td><td class='r'>{pct(pl)}</td>"
                       f"<td class='r'>{won(c.ma10w)}</td><td class='r'>{c.disparity20:.0f}</td>"
                       f"<td class='r'>{c.held_days}일</td><td>{'<br>'.join(acts)}</td></tr>")
        hold_html = f"""
<section><h2>보유 종목 점검</h2>
<div class="scroll"><table><thead><tr><th>종목</th><th class="r">종가</th><th class="r">수익률</th>
<th class="r">10주선</th><th class="r">이격도(20일)</th><th class="r">보유</th><th>오늘 할 일</th></tr></thead>
<tbody>{''.join(trs)}</tbody></table></div>
<p class="note">분할매도: 보유 {cfg['trim_after_days']}일 이상 + 이익 중 + 이격도 {cfg['trim_disparity']:.0f} 이상이면 시작하고,
시작한 뒤에는 매일 <b>남은 수량의 {cfg['trim_ratio']*100:.0f}%</b>(최소 1주). 판 뒤에는 <code>holdings.csv</code>의 수량을 고쳐 주세요.</p>
</section>"""
    else:
        hold_html = """<section><h2>보유 종목 점검</h2><p class="muted">
<code>holdings.csv</code>가 없어서 건너뜀. 보유 종목을 적으면 매도 신호도 같이 봅니다.</p></section>"""

    # 섹터
    sec_rows = "".join(
        f"<tr><td>{i}</td><td>{e(s)}</td><td class='r'>{pct(r['median']*100)}</td><td class='r'>{int(r['count'])}</td></tr>"
        for i, (s, r) in enumerate(res["sectors"].iterrows(), 1))

    lead = res["leaders"]
    def lead_table(df, empty_msg):
        if df.empty:
            return f'<p class="muted">{empty_msg}</p>'
        trs = []
        for _, r in df.iterrows():
            tag = ' <span class="badge new">신규</span>' if r.get("new") else ""
            trs.append(f"<tr><td>{e(r['name'])}{tag}<br><small class='muted'>{r['code']} · {e(r['sector'])}</small></td>"
                       f"<td class='r'>{won(r['close'])}<br><small>{pct(r['chg']*100)}</small></td>"
                       f"<td class='r'>{pct(r['ret']*100)}</td>"
                       f"<td class='r'>{won(r['level'])}</td>"
                       f"<td class='r'>{pct((r['close']/r['level']-1)*100)}</td>"
                       f"<td class='r'>{r['amount']/1e8:,.0f}억</td></tr>")
        return ("<div class='scroll'><table><thead><tr><th>종목</th><th class='r'>종가</th>"
                f"<th class='r'>{cfg['sector_return_days']}일 수익률</th><th class='r'>12개월 고점</th>"
                "<th class='r'>고점 대비</th><th class='r'>평균 거래대금</th></tr></thead>"
                f"<tbody>{''.join(trs)}</tbody></table></div>")

    if not lead.empty:
        buys = lead[lead["broken"]].sort_values(["new", "ret"], ascending=[False, False])
        watch = lead[~lead["broken"] & (lead["dist_pct"] <= cfg["watch_within_pct"])].sort_values("dist_pct")
    else:
        buys = watch = lead
    market_warn = "" if m["ok"] else (
        '<p class="alert">시장 조건 미통과: 규칙상 신규 매수 대상이 아닙니다. 아래 목록은 참고용입니다.</p>')

    failed = res["failed"]
    fail_txt = f"조회 실패 {len(failed)}개" + (f" ({', '.join(failed[:10])}{' 외' if len(failed) > 10 else ''})" if failed else "")

    return f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>시장 점검 {d}</title>
<style>
:root{{--bg:#fafafa;--card:#fff;--fg:#1d1d1f;--muted:#6e6e73;--line:#e3e3e6;--up:#d7263d;--down:#1f5fd6;--ok:#1a7f37;--warn:#b26a00;--alert-bg:#fff4e5}}
@media (prefers-color-scheme:dark){{:root{{--bg:#151517;--card:#1f1f22;--fg:#eee;--muted:#9a9aa0;--line:#333338;--up:#ff6b7a;--down:#6ea2ff;--ok:#4cc26b;--warn:#f0a43a;--alert-bg:#3a2a10}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 -apple-system,"Malgun Gothic","Apple SD Gothic Neo",sans-serif}}
main{{max-width:960px;margin:0 auto;padding:16px}}h1{{font-size:22px;margin:8px 0 4px}}h2{{font-size:17px;margin:0 0 10px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:12px 0}}
table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}}th,td{{padding:7px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}}
th{{font-size:13px;color:var(--muted);font-weight:600;white-space:nowrap}}.r{{text-align:right;white-space:nowrap}}.scroll{{overflow-x:auto}}
.up{{color:var(--up)}}.down{{color:var(--down)}}.warn{{color:var(--warn)}}.muted{{color:var(--muted)}}small{{font-size:12px}}
.badge{{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;font-weight:700;color:#fff}}.ok{{background:var(--ok)}}.no{{background:var(--down)}}.new{{background:var(--up)}}
.note{{font-size:13px;color:var(--muted);margin:10px 0 0}}.alert{{background:var(--alert-bg);padding:8px 12px;border-radius:8px;margin:0 0 10px}}
code{{font-size:13px}}ul{{margin:6px 0;padding-left:20px}}
</style></head><body><main>
<h1>시장 점검 리포트</h1>
<div class="muted">기준일 {d} 종가 · 만든 시각 {datetime.now():%Y-%m-%d %H:%M}{' · <b>예시 데이터</b>' if demo else ''}</div>

<section><h2>1. 시장 조건 {badge}</h2>
<ul><li>코스피 {won(m['close'])} — 120일선 {reason[0]}</li><li>{reason[1]}</li></ul></section>

{hold_html}

<section><h2>2. 주도 섹터 (최근 {cfg['sector_return_days']}거래일 수익률 중앙값 상위)</h2>
<div class="scroll"><table><thead><tr><th>#</th><th>업종</th><th class="r">수익률 중앙값</th><th class="r">종목 수</th></tr></thead>
<tbody>{sec_rows}</tbody></table></div></section>

<section><h2>3. 매수 후보 — 주도주 중 12개월 고점 돌파</h2>{market_warn}
{lead_table(buys, '오늘 조건을 만족하는 종목이 없습니다.')}
<p class="note"><span class="badge new">신규</span> = 최근 {cfg['new_breakout_days']}거래일 안에 처음 넘은 종목. 그 외는 이미 넘어 있는 상태입니다.</p></section>

<section><h2>4. 관찰 목록 — 고점까지 {cfg['watch_within_pct']}% 이내</h2>
{lead_table(watch, '해당 종목이 없습니다.')}</section>

<section><h2>규칙과 데이터</h2><ul>
<li>시장: 코스피 종가 &gt; 120일선, 그리고 120일선이 {cfg['market_slope_days']}거래일 전보다 높음</li>
<li>주도 섹터: 업종별 {cfg['sector_return_days']}거래일 수익률 중앙값 상위 {cfg['top_sectors']}개 (종목 {cfg['min_sector_members']}개 이상 업종만)</li>
<li>주도주: 그 업종에서 20일 평균 거래대금 {cfg['min_avg_amount_eok']}억 이상 중 수익률 상위 {cfg['leaders_per_sector']}개</li>
<li>매수: 종가가 직전 {cfg['breakout_months']}개월 월봉 최고가 위</li>
<li>매도: 종가가 10주 이동평균(주봉) 아래. 주봉 확정은 금요일 종가</li>
<li>대상: 코스피·코스닥 시가총액 {cfg['min_market_cap_note']} 이상 {res['universe']}개 중 {res['loaded']}개 조회 · {fail_txt}</li>
<li>업종 분류는 한국거래소 표준산업분류라 '반도체', '2차전지'처럼 시장에서 부르는 테마와 다를 수 있습니다.</li>
<li>무료 공개 데이터(네이버 금융 등)를 씁니다. 수정주가·오류 가능성이 있으니 주문 전 증권사 화면으로 확인하세요.</li>
</ul></section>
</main></body></html>"""


# ================================================================ 예시 데이터
def demo_inputs(cfg):
    rng = np.random.default_rng(7)
    days = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=520)

    def series(drift, vol=0.02, start=10000):
        r = rng.normal(drift, vol, len(days))
        c = start * np.exp(np.cumsum(r))
        hi = c * (1 + np.abs(rng.normal(0, 0.01, len(days))))
        return pd.DataFrame({"Open": c, "High": hi, "Low": c * 0.99, "Close": c,
                             "Volume": rng.integers(2e5, 2e6, len(days))}, index=days)

    index_df = series(0.0006, 0.009, 2500)
    sectors_names = ["반도체 제조업", "전자부품 제조업", "의약품 제조업", "자동차 신품 부품 제조업",
                     "소프트웨어 개발 및 공급업", "1차 철강 제조업", "기초 화학물질 제조업"]
    listing, prices, smap = [], {}, {}
    for i in range(70):
        code = f"{100000 + i * 10:06d}"
        sec = sectors_names[i % len(sectors_names)]
        drift = 0.0025 if i % 7 in (0, 1) else rng.normal(0.0003, 0.0006)
        df = series(drift)
        if i in (0, 7):   # 최근 막 돌파한 종목 만들기
            df.iloc[-3:, df.columns.get_loc("Close")] *= 1.25
        prices[code] = df
        smap[code] = sec
        listing.append({"Code": code, "Name": f"예시종목{i + 1}", "Market": "KOSPI", "Marcap": 1e12})
    holdings = [
        sc.Holding("100000", "", pd.Timestamp(date.today() - timedelta(days=75)), 100, 9000),
        sc.Holding("100030", "", pd.Timestamp(date.today() - timedelta(days=20)), 37, 11000),
    ]
    return pd.DataFrame(listing), pd.Series(smap), prices, index_df, holdings


# ================================================================ 메일
def send_mail(subject: str, page: str, filename: str) -> None:
    """Gmail로 보냄. 환경 변수 GMAIL_USER, GMAIL_APP_PASSWORD, (선택) MAIL_TO 필요."""
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    user = os.environ["GMAIL_USER"].strip()
    pw = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "").strip()
    to = os.environ.get("MAIL_TO", "").strip() or user
    msg = MIMEMultipart("mixed")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.attach(MIMEText(page, "html", "utf-8"))
    att = MIMEApplication(page.encode("utf-8"), Name=filename)
    att["Content-Disposition"] = f'attachment; filename="{filename}"'
    msg.attach(att)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
        s.login(user, pw)
        s.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())


def subject_line(res: dict) -> str:
    m, lead = res["market"], res["leaders"]
    buys = int(lead["broken"].sum()) if not lead.empty else 0
    new = int((lead["broken"] & lead["new"]).sum()) if not lead.empty else 0
    sells = sum(1 for c in res["checks"] if c.exit_signal or c.trim_signal)
    parts = [f"[시장 점검] {m['date'].date()}", "시장 " + ("통과" if m["ok"] else "미통과"),
             f"돌파 {buys}(신규 {new})"]
    if res["checks"]:
        parts.append(f"보유 매도신호 {sells}")
    return " · ".join(parts)


# ================================================================ 실행
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--email", action="store_true", help="리포트를 메일로 보냄 (GitHub Actions용)")
    ap.add_argument("--force", action="store_true", help="휴장일에도 보냄")
    args = ap.parse_args()

    cfg = load_config()
    cfg["min_market_cap_note"] = f"{cfg['min_marcap_eok']:,}억"
    REPORTS.mkdir(exist_ok=True)

    if args.demo:
        listing, sectors, prices, index_df, holdings = demo_inputs(cfg)
        failed = []
    else:
        start = (date.today() - timedelta(days=760)).isoformat()
        print("1/4 종목 목록 받는 중...")
        listing = fetch_listing(cfg)
        print("2/4 업종 분류 받는 중...")
        sectors = fetch_sector_map()
        holdings = load_holdings()
        codes = list(dict.fromkeys(list(listing["Code"]) + [h.code for h in holdings]))
        print(f"3/4 주가 받는 중... ({len(codes)}개, 몇 분 걸립니다)")
        prices, failed = fetch_prices(codes, start)
        print("4/4 코스피 지수 받는 중...")
        index_df = fetch_index(start)

    res = analyze(cfg, listing, sectors, prices, index_df, holdings, failed)

    page = render(res, cfg, demo=args.demo)
    name = "demo.html" if args.demo else f"{res['market']['date'].date()}.html"
    out = REPORTS / name
    out.write_text(page, encoding="utf-8")
    (REPORTS / "latest.html").write_text(page, encoding="utf-8")
    print(f"완료: {out}")
    ci = os.environ.get("GITHUB_ACTIONS") == "true"
    if ci:   # 공개 저장소라 실행 기록은 누구나 볼 수 있음: 보유 종목 정보는 남기지 않음
        lead = res["leaders"]
        print(f"::notice::기준일 {res['market']['date'].date()} · 시장 {'통과' if res['market']['ok'] else '미통과'} · "
              f"주가 조회 {res['loaded']}/{res['universe'] + len(holdings)} (실패 {len(res['failed'])}) · "
              f"주도주 {len(lead)} · 돌파 {int(lead['broken'].sum()) if not lead.empty else 0}")
    if args.email:
        from zoneinfo import ZoneInfo
        today_kr = datetime.now(ZoneInfo("Asia/Seoul")).date()
        if res["market"]["date"].date() != today_kr and not args.force:
            print(f"오늘({today_kr})은 장이 열리지 않아 메일을 보내지 않습니다.")
        elif not os.environ.get("GMAIL_USER") or not os.environ.get("GMAIL_APP_PASSWORD"):
            print("메일 설정(GMAIL_USER, GMAIL_APP_PASSWORD)이 없어 보내지 않았습니다.")
        else:
            send_mail(subject_line(res), page, name)
            print("메일 보냄")
    if not args.no_open and not ci:
        webbrowser.open(out.as_uri())


if __name__ == "__main__":
    sys.exit(main())
