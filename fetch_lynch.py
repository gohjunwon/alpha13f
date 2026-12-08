"""피터 린치 고성장주 검색 (AI 미사용) → lynch.json

대상: S&P 1500(대형 500 + 중형 400 + 소형 600), 금융 섹터 제외(재무제표 구조가 달라 비교 불가)
자료: 재무 = SEC XBRL(기업이 SEC에 낸 연간 보고서 숫자), 주가·배당 = 야후 차트, 기관 보유율 = 야후(yfinance)

7가지 기준(모두 통과해야 '통과', 1개만 못 넘으면 '근접'으로 따로 보여 줌)
  1. EPS 성장률   : 최근 5년 연평균(희석 EPS) 15% 이상 30% 이하, 5년 중 적자 연도 없음
  2. PEG(배당 포함): PER ÷ (EPS 성장률 + 배당수익률) < 1.0
  3. 부채비율     : 총차입금 ÷ 자기자본 < 25%
  4. 기관 보유율  : 90% 미만 (원래 린치 기준 50%를 느슨하게)
  5. PER         : 같은 업종(GICS 세부업종, 5곳 미만이면 섹터) 중앙값보다 낮음
  6. 재고         : 재고 증가율 ≤ 매출 증가율 (재고가 없는 회사는 통과)
  7. ROE         : 15% 이상 (순이익 ÷ 평균 자기자본)
"""
import io
import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

from fetch_social import http_get

SEC_UA = os.environ.get("SEC_UA", "").strip() or "Alpha13F_Tracker admin@alpha13f-tracker.io"
OUT = "lynch.json"

EPS_MIN, EPS_MAX = 15.0, 30.0
PEG_MAX = 1.0
DE_MAX = 25.0
INST_MAX = 90.0       # 원래 린치 기준 50%는 S&P 1500에서 통과 종목이 없어 느슨하게(2026-12)
ROE_MIN = 15.0
MIN_GROUP = 5          # 업종 중앙값을 낼 최소 회사 수(모자라면 섹터 중앙값)
INST_LOOKUPS = 150     # 기관 보유율은 후보에게만 조회(야후 부담 줄이기)
INST_ON = True         # 기관 보유율 조회가 되면 True

WIKI = {
    "S&P 500": "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
    "S&P 400": "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies",
    "S&P 600": "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies",
}
SECTOR_KO = {
    "Information Technology": "정보기술", "Health Care": "헬스케어", "Consumer Discretionary": "임의소비재",
    "Consumer Staples": "필수소비재", "Industrials": "산업재", "Energy": "에너지", "Materials": "소재",
    "Utilities": "유틸리티", "Real Estate": "부동산", "Communication Services": "커뮤니케이션",
    "Financials": "금융",
}


YF_SECTOR = {"Technology": "Information Technology", "Healthcare": "Health Care",
             "Consumer Cyclical": "Consumer Discretionary", "Consumer Defensive": "Consumer Staples",
             "Industrials": "Industrials", "Energy": "Energy", "Basic Materials": "Materials",
             "Utilities": "Utilities", "Real Estate": "Real Estate", "Communication Services": "Communication Services",
             "Financial Services": "Financials"}


def watch_list():
    """lynch_watch.txt에 적힌 종목(S&P 1500 밖)도 함께 검사. 한 줄에 하나, # 뒤는 메모"""
    try:
        with open("lynch_watch.txt", encoding="utf-8") as fp:
            return [l.split("#")[0].strip().upper().replace(".", "-") for l in fp if l.split("#")[0].strip()]
    except FileNotFoundError:
        return []


def yf_profile(sym):
    try:
        import yfinance as yf
        i = yf.Ticker(sym).info
        return {"ticker": sym, "name": i.get("longName") or i.get("shortName") or sym,
                "sector": YF_SECTOR.get(i.get("sector", ""), i.get("sector", "") or "기타"),
                "sub": "", "index": "추가 검사"}
    except Exception:
        return {"ticker": sym, "name": sym, "sector": "기타", "sub": "", "index": "추가 검사"}


def log(*a):
    print(*a, flush=True)


# ---------------- 1) 대상 종목: S&P 1500 ----------------
def universe():
    import pandas as pd
    rows = {}
    for idx, url in WIKI.items():
        try:
            html = http_get(url, headers={"User-Agent": "Mozilla/5.0 (Alpha13F screener)"}).decode("utf-8", "ignore")
            for t in pd.read_html(io.StringIO(html)):
                cols = [str(c) for c in t.columns]
                if "Symbol" in cols and "GICS Sector" in cols:
                    name_col = "Security" if "Security" in cols else ("Company" if "Company" in cols else None)
                    sub_col = "GICS Sub-Industry" if "GICS Sub-Industry" in cols else None
                    for _, r in t.iterrows():
                        sym = str(r["Symbol"]).strip().replace(".", "-")
                        if not sym or sym == "nan" or sym in rows:
                            continue
                        rows[sym] = {"ticker": sym, "name": str(r[name_col]) if name_col else sym,
                                     "sector": str(r["GICS Sector"]), "sub": str(r[sub_col]) if sub_col else "",
                                     "index": idx}
                    break
            log(f"{idx}: 누적 {len(rows)}종목")
        except Exception as e:
            log(f"{idx} 목록 실패: {e}")
    return rows


# ---------------- 2) SEC 재무(XBRL frames: 회사 전체를 한 번에) ----------------
def sec_json(url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": SEC_UA, "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(2 + attempt * 3)
        except Exception:
            time.sleep(2 + attempt * 3)
    return None


def frame(concept, unit, period, with_accn=False):
    d = sec_json(f"https://data.sec.gov/api/xbrl/frames/us-gaap/{concept}/{unit}/{period}.json")
    time.sleep(0.15)
    if with_accn:
        return {int(x["cik"]): (float(x["val"]), x.get("accn", "")) for x in (d or {}).get("data", [])}
    return {int(x["cik"]): float(x["val"]) for x in (d or {}).get("data", [])}


def filing_dates(cik):
    """회사의 공시번호 → 제출일 (주식 분할 전후 판단용)"""
    d = sec_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json") or {}
    r = d.get("filings", {}).get("recent", {})
    out = dict(zip(r.get("accessionNumber", []), r.get("filingDate", [])))
    for fl in d.get("filings", {}).get("files", [])[:2]:
        more = sec_json(f"https://data.sec.gov/submissions/{fl['name']}") or {}
        out.update(dict(zip(more.get("accessionNumber", []), more.get("filingDate", []))))
    time.sleep(0.12)
    return out


def fundamentals(Y):
    years = list(range(Y - 5, Y + 1))
    eps = {}
    for y in years:
        dil = frame("EarningsPerShareDiluted", "USD-per-shares", f"CY{y}", with_accn=True)
        bas = frame("EarningsPerShareBasic", "USD-per-shares", f"CY{y}", with_accn=True)
        for cik in set(dil) | set(bas):
            eps.setdefault(cik, {})[y] = dil.get(cik, bas.get(cik))   # (값, 공시번호)
    log(f"EPS 자료: {len(eps)}개 회사")

    def inst(concepts, y):
        out = {}
        for c in concepts:
            for cik, v in frame(c, "USD", f"CY{y}Q4I").items():
                out.setdefault(cik, v)
        return out

    eq_now = inst(["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"], Y)
    eq_prev = inst(["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"], Y - 1)
    q = f"CY{Y}Q4I"
    combined = frame("DebtLongtermAndShorttermCombinedAmount", "USD", q)
    ltd = frame("LongTermDebt", "USD", q)
    ltd_lease = frame("LongTermDebtAndCapitalLeaseObligations", "USD", q)
    ltd_lease_c = frame("LongTermDebtAndCapitalLeaseObligationsCurrent", "USD", q)
    ltd_nc = frame("LongTermDebtNoncurrent", "USD", q)
    ltd_c = frame("LongTermDebtCurrent", "USD", q)
    debt_c = frame("DebtCurrent", "USD", q)
    stb = frame("ShortTermBorrowings", "USD", q)
    cp = frame("CommercialPaper", "USD", q)
    interest = frame("InterestExpense", "USD", f"CY{Y}")
    if not interest:
        interest = frame("InterestExpenseNonoperating", "USD", f"CY{Y}")
    inv_now = frame("InventoryNet", "USD", f"CY{Y}Q4I")
    inv_prev = frame("InventoryNet", "USD", f"CY{Y - 1}Q4I")
    ni = frame("NetIncomeLoss", "USD", f"CY{Y}")

    rev = {}
    for c in ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
              "RevenueFromContractWithCustomerIncludingAssessedTax"]:
        a, b = frame(c, "USD", f"CY{Y}"), frame(c, "USD", f"CY{Y - 1}")
        for cik in set(a) & set(b):
            rev.setdefault(cik, (a[cik], b[cik]))

    out = {}
    for cik in eps:
        # 회사마다 차입금 항목 이름이 달라 여러 이름을 차례로 확인
        short = stb.get(cik, 0.0) + cp.get(cik, 0.0)
        if cik in combined:
            debt = combined[cik]
        elif cik in ltd:
            debt = ltd[cik] + short
        elif cik in ltd_lease:
            debt = ltd_lease[cik] + ltd_lease_c.get(cik, 0.0) + short
        else:
            debt = ltd_nc.get(cik, 0.0) + ltd_c.get(cik, debt_c.get(cik, 0.0)) + short
        debt_reported = any(cik in d for d in (combined, ltd, ltd_lease, ltd_lease_c, ltd_nc, ltd_c, debt_c, stb, cp))
        # 차입금 보고가 없는데 이자비용이 자기자본의 0.5%를 넘으면 빚이 있다는 뜻 → '확인 불가'로 처리
        eqv = eq_now.get(cik)
        debt_unknown = (not debt_reported and eqv and eqv > 0 and interest.get(cik, 0.0) > eqv * 0.005)
        out[cik] = {"eps": eps[cik], "eq": eq_now.get(cik), "eq_prev": eq_prev.get(cik),
                    "debt": None if debt_unknown else debt, "debt_reported": debt_reported, "ni": ni.get(cik),
                    "inv": (inv_now.get(cik), inv_prev.get(cik)), "rev": rev.get(cik)}
    return out


def cik_map():
    d = sec_json("https://www.sec.gov/files/company_tickers.json") or {}
    return {v["ticker"].upper().replace(".", "-"): int(v["cik_str"]) for v in d.values()}


# ---------------- 3) 주가·배당(야후 차트) ----------------
def price_div(sym):
    """현재가, 최근 1년 배당 합계, 최근 6년 주식 분할 [(날짜, 배수)]"""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
           "?range=6y&interval=1mo&events=div%2Csplits")
    for attempt in range(2):
        try:
            r = json.loads(http_get(url))["chart"]["result"][0]
            closes = [c for c in r["indicators"]["quote"][0]["close"] if c is not None]
            price = r.get("meta", {}).get("regularMarketPrice") or (closes[-1] if closes else None)
            ev = r.get("events", {}) or {}
            cut = time.time() - 365 * 86400
            divs = sum(float(x["amount"]) for x in (ev.get("dividends", {}) or {}).values() if x.get("date", 0) >= cut)
            splits = []
            for x in (ev.get("splits", {}) or {}).values():
                num, den = float(x.get("numerator") or 0), float(x.get("denominator") or 0)
                if num > 0 and den > 0 and abs(num / den - 1) > 0.01:
                    splits.append((datetime.fromtimestamp(x["date"], tz=timezone.utc).strftime("%Y-%m-%d"), num / den))
            return sym, price, (divs, splits)
        except Exception:
            time.sleep(1.5)
    return sym, None, (0.0, [])


def inst_pct(sym):
    try:
        import yfinance as yf
        v = yf.Ticker(sym).info.get("heldPercentInstitutions")
        return sym, (float(v) * 100 if v is not None else None)
    except Exception:
        return sym, None


# ---------------- 4) 계산 ----------------
def main():
    now = datetime.now(timezone.utc)
    Y = now.year - 1 if now.month >= 4 else now.year - 2     # 연간 보고서가 거의 다 나온 최근 회계연도
    uni = universe()
    if not uni:
        log("대상 종목을 못 가져와 종료(기존 lynch.json 유지)")
        return
    extra = [t for t in watch_list() if t not in uni]
    for t in extra:
        uni[t] = yf_profile(t)
    if extra:
        log(f"추가 검사 종목: {', '.join(extra)}")
    cmap = cik_map()
    fund = fundamentals(Y)

    stocks = []
    for sym, info in uni.items():
        if info["sector"] == "Financials" and info["index"] != "추가 검사":
            continue
        cik = cmap.get(sym)
        f = fund.get(cik) if cik else None
        if not f:
            continue
        stocks.append({**info, "cik": cik, "f": f})
    log(f"재무 자료가 있는 대상(금융 제외): {len(stocks)}종목")

    with ThreadPoolExecutor(6) as ex:
        px = {s: (p, d) for s, p, d in ex.map(price_div, [s["ticker"] for s in stocks])}

    # 주식 분할: SEC 자료는 분할 전에 낸 보고서 숫자를 그대로 두므로, 분할 전 제출된 EPS는 분할 배수로 나눠 맞춤
    n_adj = 0
    for s in stocks:
        splits = px.get(s["ticker"], (None, (0.0, [])))[1][1]
        raw = s["f"]["eps"]
        s["f"] = dict(s["f"])          # 같은 회사의 두 종목(FOX·FOXA 등)이 자료를 공유하므로 복사해서 고침
        if not splits:
            s["f"]["eps"] = {y: v[0] for y, v in raw.items()}
            continue
        fd = filing_dates(s["cik"])
        adj = {}
        for y, (v, accn) in raw.items():
            filed = fd.get(accn)
            if not filed:          # 제출일을 모르면 회계연도 끝 + 75일로 추정
                filed = f"{y + 1}-03-15"
            factor = 1.0
            for sd, ratio in splits:
                if filed < sd:
                    factor *= ratio
            adj[y] = v / factor
            if factor != 1.0:
                n_adj += 1
        s["f"]["eps"] = adj
    log(f"주식 분할로 EPS를 맞춘 값: {n_adj}개")

    rows = []
    for s in stocks:
        f, (price, (divs, _)) = s["f"], px.get(s["ticker"], (None, (0.0, [])))
        e = f["eps"]
        e_now, e_base = e.get(Y), e.get(Y - 5)
        have = [v for v in e.values() if v is not None]
        r = {k: s[k] for k in ("ticker", "name", "sector", "sub", "index")}
        r["sector_ko"] = SECTOR_KO.get(s["sector"], s["sector"])
        r["price"] = round(price, 2) if price else None
        r["eps_hist"] = [[y, round(e[y], 2)] for y in sorted(e) if e[y] is not None]
        # 1) EPS 5년 연평균 성장률
        g = None
        no_loss = bool(have) and min(have) > 0 and len(have) >= 4
        if e_now and e_base and e_now > 0 and e_base > 0:
            g = ((e_now / e_base) ** (1 / 5) - 1) * 100
        r["eps_g"] = round(g, 1) if g is not None else None
        r["no_loss"] = no_loss
        # PER·배당
        r["per"] = round(price / e_now, 1) if price and e_now and e_now > 0 else None
        r["div_y"] = round(divs / price * 100, 2) if price else 0.0
        r["peg"] = (round(r["per"] / (g + r["div_y"]), 2)
                    if r["per"] and g is not None and (g + r["div_y"]) > 0 else None)
        # 부채비율·ROE
        eq = f["eq"]
        r["de"] = round(f["debt"] / eq * 100, 1) if (eq and eq > 0 and f["debt"] is not None) else None
        r["debt_reported"] = f["debt_reported"]
        if f["ni"] is not None and eq and eq > 0:
            avg_eq = (eq + f["eq_prev"]) / 2 if f["eq_prev"] and f["eq_prev"] > 0 else eq
            r["roe"] = round(f["ni"] / avg_eq * 100, 1)
        else:
            r["roe"] = None
        # 재고·매출
        inv_n, inv_p = f["inv"]
        r["inv_g"] = round((inv_n / inv_p - 1) * 100, 1) if inv_n and inv_p and inv_p > 0 else None
        r["rev_g"] = round((f["rev"][0] / f["rev"][1] - 1) * 100, 1) if f["rev"] and f["rev"][1] > 0 else None
        r["has_inv"] = bool(inv_n)
        rows.append(r)

    # 5) 업종 중앙값 PER (세부업종 5곳 이상이면 세부업종, 아니면 섹터)
    def med_of(key, val):
        xs = [x["per"] for x in rows if x[key] == val and x["per"] and 0 < x["per"] <= 200]
        return (statistics.median(xs), len(xs)) if xs else (None, 0)
    for r in rows:
        m, n = med_of("sub", r["sub"]) if r["sub"] else (None, 0)
        if n >= MIN_GROUP:
            r["ind_per"], r["ind_name"] = round(m, 1), r["sub"]
        else:
            m, n = med_of("sector", r["sector"])
            r["ind_per"], r["ind_name"] = (round(m, 1) if m else None), r["sector_ko"] + " 섹터"

    def checks(r):
        c = {}
        c["eps"] = (r["eps_g"] is not None and r["no_loss"] and EPS_MIN <= r["eps_g"] <= EPS_MAX)
        c["peg"] = None if r["peg"] is None else 0 < r["peg"] < PEG_MAX
        c["de"] = None if r["de"] is None else r["de"] < DE_MAX
        c["per"] = None if (r["per"] is None or r["ind_per"] is None) else r["per"] < r["ind_per"]
        if not r["has_inv"]:
            c["inv"] = True
        else:
            c["inv"] = None if (r["inv_g"] is None or r["rev_g"] is None) else r["inv_g"] <= r["rev_g"]
        c["roe"] = None if r["roe"] is None else r["roe"] >= ROE_MIN
        if INST_ON:
            c["inst"] = None if r.get("inst") is None else r["inst"] < INST_MAX
        return c

    def misses(c):
        return sum(1 for v in c.values() if v is False) + sum(1 for v in c.values() if v is None)

    # 기관 보유율: 기관 기준을 뺀 6개 중 1개 이하 미달인 후보만 조회
    for r in rows:
        r["chk"] = checks(r)
    cand = sorted([r for r in rows if r["chk"]["eps"] and misses({k: v for k, v in r["chk"].items() if k != "inst"}) <= 1],
                  key=lambda r: (misses({k: v for k, v in r["chk"].items() if k != "inst"}), r["peg"] or 9))
    cand = cand[:INST_LOOKUPS]
    cand += [r for r in rows if r["index"] == "추가 검사" and r not in cand]
    log(f"기관 보유율 조회 후보: {len(cand)}종목")
    with ThreadPoolExecutor(4) as ex:
        inst = dict(ex.map(inst_pct, [r["ticker"] for r in cand]))
    # 야후가 기관 보유율을 전혀 못 주면(차단 등) 그 기준은 빼고 계산하고 화면에 알림
    global INST_ON
    INST_ON = any(v is not None for v in inst.values())
    if not INST_ON:
        log("기관 보유율 조회 실패 — 이번엔 그 기준을 빼고 계산")
    for r in rows:
        r["inst"] = round(inst[r["ticker"]], 1) if inst.get(r["ticker"]) is not None else None
        r["chk"] = checks(r)
        r["miss"] = misses(r["chk"])
        r["miss_keys"] = [k for k, v in r["chk"].items() if v is not True]

    keep = ("ticker", "name", "sector_ko", "sub", "index", "price", "eps_g", "no_loss", "eps_hist", "per", "ind_per",
            "ind_name", "div_y", "peg", "de", "debt_reported", "inst", "inv_g", "rev_g", "has_inv", "roe",
            "chk", "miss", "miss_keys")
    slim = lambda r: {k: r[k] for k in keep}
    passed = sorted([r for r in rows if r["miss"] == 0], key=lambda r: r["peg"] or 9)
    near = sorted([r for r in rows if r["miss"] == 1 and r["chk"]["eps"]], key=lambda r: r["peg"] or 9)
    eps_ok = sum(1 for r in rows if r["chk"]["eps"])

    data = {
        "updated": now.isoformat(timespec="minutes"),
        "fiscal_year": Y,
        "universe": len(rows),
        "eps_ok": eps_ok,
        "inst_on": INST_ON,
        "criteria": {"eps": [EPS_MIN, EPS_MAX], "peg": PEG_MAX, "de": DE_MAX, "inst": INST_MAX, "roe": ROE_MIN},
        "passed": [slim(r) for r in passed],
        "near": [slim(r) for r in near[:60]],
    }
    if not rows or (not passed and not near and eps_ok == 0):
        log("결과가 비정상적으로 비어 기존 lynch.json 유지")
        return
    with open(OUT, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, separators=(",", ":"))
    # 검사한 모든 종목(종목 코드 입력 검사용). 기관 보유율은 후보·추가 검사 종목만 조회됨
    allrows = [dict(slim(r), inst_looked=(r["ticker"] in inst)) for r in rows]
    for r in allrows:
        if r["sector_ko"] == "금융":
            r["note"] = "금융주는 재무제표 구조가 달라 린치 기준 비교가 맞지 않습니다(참고용)"
    with open("lynch_all.json", "w", encoding="utf-8") as fp:
        json.dump({"updated": data["updated"], "fiscal_year": Y, "inst_on": INST_ON, "criteria": data["criteria"],
                   "rows": allrows}, fp, ensure_ascii=False, separators=(",", ":"))
    log(f"완료: 대상 {len(rows)} · EPS 기준 통과 {eps_ok} · 전부 통과 {len(passed)} · 1개 미달 {len(near)}")


if __name__ == "__main__":
    sys.exit(main())
