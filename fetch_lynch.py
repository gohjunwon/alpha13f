"""피터 린치 고성장주 검사 + 미국 상장 전 종목 재무 저장 (AI 미사용)

매일 미국 장이 끝난 뒤 실행:
  - SEC에 연간 보고서(10-K)를 내는 미국 상장 종목 전체의 재무(최근 7년)와 현재가를 받아
    fin/index.json(검색용 목록) + fin/<첫 글자>.json(종목별 재무)로 저장 → 사이트에서 종목 검색 즉시 표시
  - 미국 상장 전 종목(금융 제외)을 7가지 기준으로 거른 목록(lynch.json)도 만듦

자료: 재무 = SEC XBRL frames, 주가·배당·분할 = 야후 차트, 기관 보유율 = 야후(yfinance, 회전 갱신 캐시)
업종: S&P 1500은 GICS 세부업종, 그 밖은 SEC 산업분류(SIC) 코드

7가지 기준
  1. EPS 성장률   : 최근 5년 연평균(희석 EPS, 주식 분할 반영) 15% 이상 30% 이하, 적자 연도 없음
  2. PEG(배당 포함): PER ÷ (EPS 성장률 + 배당수익률) < 1.0
  3. 부채비율     : 총차입금 ÷ 자기자본 < 25%
  4. 기관 보유율  : 90% 미만 (원래 린치 기준 50%를 느슨하게)
  5. PER         : 같은 업종 중앙값보다 낮음
  6. 재고         : 재고 증가율 ≤ 매출 증가율 (재고가 없는 회사는 통과)
  7. ROE         : 15% 이상 (순이익 ÷ 평균 자기자본)
"""
import io
import json
import os
import re
import statistics
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from fetch_social import http_get

SEC_UA = os.environ.get("SEC_UA", "").strip() or "Alpha13F_Tracker admin@alpha13f-tracker.io"
OUT = "lynch.json"
FIN_DIR = "fin"
SIC_CACHE = "sic_cache.json"
INST_CACHE = "inst_cache.json"

EPS_MIN, EPS_MAX = 15.0, 30.0
PEG_MAX = 1.0
DE_MAX = 25.0
INST_MAX = 90.0       # 원래 린치 기준 50%는 S&P 1500에서 통과 종목이 없어 느슨하게(2026-12)
ROE_MIN = 15.0
MIN_GROUP = 5          # 업종 중앙값을 낼 최소 회사 수
INST_LOOKUPS = 400     # 목록 후보는 매번 기관 보유율 새로 조회
INST_ROTATE = 500      # 그 밖의 종목은 하루 500개씩 돌아가며 갱신(기관 보유율은 분기마다 바뀜)
SIC_PER_RUN = 2500     # SEC 산업분류는 거의 안 바뀌므로 없는 것만 하루 최대 2,500개 받아 저장
INST_ON = True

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
# SEC 산업분류(SIC) 앞 두 자리 → 대분류
SIC2_KO = [
    (1, 9, "농림어업"), (10, 14, "광업·에너지"), (15, 17, "건설"), (20, 39, "제조"),
    (40, 49, "운송·통신·유틸리티"), (50, 51, "도매"), (52, 59, "소매"), (60, 67, "금융"),
    (70, 89, "서비스"), (90, 99, "공공·기타"),
]


def log(*a):
    print(*a, flush=True)


def sic_major(sic):
    try:
        d = int(str(sic)[:2])
    except Exception:
        return "기타"
    for lo, hi, name in SIC2_KO:
        if lo <= d <= hi:
            return name
    return "기타"


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, separators=(",", ":"))


# ---------------- 대상 목록 ----------------
def sp1500():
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
                        rows[sym] = {"name": str(r[name_col]) if name_col else sym,
                                     "sector": str(r["GICS Sector"]), "sub": str(r[sub_col]) if sub_col else "",
                                     "index": idx}
                    break
            log(f"{idx}: 누적 {len(rows)}종목")
        except Exception as e:
            log(f"{idx} 목록 실패: {e}")
    return rows


def watch_list():
    """lynch_watch.txt에 적힌 종목도 린치 목록 검사에 포함. 한 줄에 하나, # 뒤는 메모"""
    try:
        with open("lynch_watch.txt", encoding="utf-8") as fp:
            return [l.split("#")[0].strip().upper().replace(".", "-") for l in fp if l.split("#")[0].strip()]
    except FileNotFoundError:
        return []


# ---------------- SEC ----------------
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
    time.sleep(0.12)
    if with_accn:
        return {int(x["cik"]): (float(x["val"]), x.get("accn", "")) for x in (d or {}).get("data", [])}
    return {int(x["cik"]): float(x["val"]) for x in (d or {}).get("data", [])}


def submissions(cik):
    """SEC 회사 정보: (산업분류 코드, 산업분류 이름, 공시번호→제출일, 옛 공시 파일 목록)"""
    d = sec_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json") or {}
    r = d.get("filings", {}).get("recent", {})
    dates = dict(zip(r.get("accessionNumber", []), r.get("filingDate", [])))
    time.sleep(0.11)
    return d.get("sic", ""), d.get("sicDescription", ""), dates, d.get("filings", {}).get("files", [])


def filing_dates(cik):
    sic, desc, dates, files = submissions(cik)
    for fl in files[:2]:
        more = sec_json(f"https://data.sec.gov/submissions/{fl['name']}") or {}
        dates.update(dict(zip(more.get("accessionNumber", []), more.get("filingDate", []))))
        time.sleep(0.11)
    return sic, desc, dates


def cik_tickers():
    """SEC 종목 목록: 티커 → (CIK, 회사 이름, 거래소)"""
    d = sec_json("https://www.sec.gov/files/company_tickers_exchange.json") or {}
    fields = d.get("fields", [])
    out = {}
    for row in d.get("data", []):
        v = dict(zip(fields, row))
        if not v.get("ticker"):
            continue
        t = str(v["ticker"]).upper().replace(".", "-")
        out[t] = (int(v["cik"]), v.get("name", t), v.get("exchange") or "")
    return out


REV_CONCEPTS = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax"]
EQ_CONCEPTS = ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]
DEBT_CONCEPTS = ["DebtLongtermAndShorttermCombinedAmount", "LongTermDebt", "LongTermDebtAndCapitalLeaseObligations",
                 "LongTermDebtAndCapitalLeaseObligationsCurrent", "LongTermDebtNoncurrent", "LongTermDebtCurrent",
                 "DebtCurrent", "ShortTermBorrowings", "CommercialPaper"]


def fundamentals(Y):
    """회사(CIK)별 재무: 연도별 EPS·매출·순이익·영업이익·영업현금흐름, 연말 자기자본·차입금·재고·현금·자산·부채"""
    F = {}

    def put(cik, key, y, v):
        F.setdefault(cik, {}).setdefault(key, {})[y] = v

    for y in range(Y - 6, Y + 1):
        dil = frame("EarningsPerShareDiluted", "USD-per-shares", f"CY{y}", with_accn=True)
        bas = frame("EarningsPerShareBasic", "USD-per-shares", f"CY{y}", with_accn=True)
        for cik in set(dil) | set(bas):
            put(cik, "eps", y, dil.get(cik, bas.get(cik)))           # (값, 공시번호)
        for key, concept in (("ni", "NetIncomeLoss"), ("op", "OperatingIncomeLoss"),
                             ("ocf", "NetCashProvidedByUsedInOperatingActivities")):
            for cik, v in frame(concept, "USD", f"CY{y}").items():
                put(cik, key, y, v)
        for ci, concept in enumerate(REV_CONCEPTS):
            for cik, v in frame(concept, "USD", f"CY{y}").items():
                put(cik, f"rev{ci}", y, v)
    log(f"연간 자료: EPS가 있는 회사 {sum(1 for f in F.values() if 'eps' in f)}개")

    for y in (Y - 2, Y - 1, Y):
        q = f"CY{y}Q4I"
        for concept in EQ_CONCEPTS:
            for cik, v in frame(concept, "USD", q).items():
                F.setdefault(cik, {}).setdefault("eq", {}).setdefault(y, v)
        for cik, v in frame("InventoryNet", "USD", q).items():
            put(cik, "inv", y, v)
        if y >= Y - 1:
            for concept in DEBT_CONCEPTS:
                for cik, v in frame(concept, "USD", q).items():
                    F.setdefault(cik, {}).setdefault("debt", {}).setdefault(y, {})[concept] = v
            for key, concept in (("cash", "CashAndCashEquivalentsAtCarryingValue"), ("assets", "Assets"),
                                 ("liab", "Liabilities")):
                for cik, v in frame(concept, "USD", q).items():
                    put(cik, key, y, v)
            ie = frame("InterestExpense", "USD", f"CY{y}") or frame("InterestExpenseNonoperating", "USD", f"CY{y}")
            for cik, v in ie.items():
                put(cik, "int", y, v)

    # 매출: 회사마다 쓰는 항목 이름이 달라 연도가 가장 많이 채워진 이름을 사용
    for f in F.values():
        best = max((f.get(f"rev{ci}", {}) for ci in range(len(REV_CONCEPTS))), key=len, default={})
        for ci in range(len(REV_CONCEPTS)):
            f.pop(f"rev{ci}", None)
        f["rev"] = best
    return F


def total_debt(d):
    """여러 이름으로 보고된 차입금을 하나로 (보고가 없으면 None)"""
    if not d:
        return None
    short = d.get("ShortTermBorrowings", 0.0) + d.get("CommercialPaper", 0.0)
    if "DebtLongtermAndShorttermCombinedAmount" in d:
        return d["DebtLongtermAndShorttermCombinedAmount"]
    if "LongTermDebt" in d:
        return d["LongTermDebt"] + short
    if "LongTermDebtAndCapitalLeaseObligations" in d:
        return d["LongTermDebtAndCapitalLeaseObligations"] + d.get("LongTermDebtAndCapitalLeaseObligationsCurrent", 0.0) + short
    return d.get("LongTermDebtNoncurrent", 0.0) + d.get("LongTermDebtCurrent", d.get("DebtCurrent", 0.0)) + short


# ---------------- 야후 ----------------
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
            return sym, price, divs, splits
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return sym, None, 0.0, []
            time.sleep(2)
        except Exception:
            time.sleep(1.5)
    return sym, None, 0.0, []


def inst_pct(sym):
    try:
        import yfinance as yf
        v = yf.Ticker(sym).info.get("heldPercentInstitutions")
        return sym, (float(v) * 100 if v is not None else None)
    except Exception:
        return sym, None


# ---------------- 계산 ----------------
def build_row(sym, title, f, Y, price, divs, info):
    """한 종목의 재무 요약 + 린치 기준 숫자"""
    eps = f.get("eps", {})
    L = Y if Y in eps else (Y - 1 if (Y - 1) in eps else None)     # 가장 최근 회계연도
    if L is None:
        return None
    r = {"ticker": sym, "name": info.get("name") or title, "index": info.get("index", ""),
         "sector_ko": SECTOR_KO.get(info.get("sector", ""), info.get("sector", "")),
         "sub": info.get("sub", ""), "fy": L, "price": round(price, 2) if price else None}

    def hist(key):
        d = f.get(key, {})
        return [[y, d[y]] for y in range(L - 5, L + 1) if y in d and d[y] is not None]
    r["eps_hist"] = [[y, round(v, 2)] for y, v in hist("eps")]
    r["rev_hist"] = [[y, round(v)] for y, v in hist("rev")]
    r["ni_hist"] = [[y, round(v)] for y, v in hist("ni")]
    e_now, e_base = eps.get(L), eps.get(L - 5)
    have = [v for y, v in eps.items() if L - 5 <= y <= L and v is not None]
    r["no_loss"] = bool(have) and min(have) > 0 and len(have) >= 4
    g = ((e_now / e_base) ** (1 / 5) - 1) * 100 if (e_now and e_base and e_now > 0 and e_base > 0) else None
    r["eps_g"] = round(g, 1) if g is not None else None
    r["per"] = round(price / e_now, 1) if price and e_now and e_now > 0 else None
    r["div_y"] = round(divs / price * 100, 2) if price else 0.0
    r["peg"] = round(r["per"] / (g + r["div_y"]), 2) if (r["per"] and g is not None and g + r["div_y"] > 0) else None
    ni = f.get("ni", {}).get(L)
    r["mcap"] = round(price * ni / e_now) if (price and ni and e_now and ni / e_now > 0) else None   # 주가 × (순이익 ÷ EPS)
    eq = f.get("eq", {}).get(L)
    eq_prev = f.get("eq", {}).get(L - 1)
    debt = total_debt(f.get("debt", {}).get(L))
    r["debt_reported"] = debt is not None
    interest = f.get("int", {}).get(L, 0.0) or 0.0
    if debt is None:
        debt = None if (eq and eq > 0 and interest > eq * 0.005) else 0.0   # 차입금 보고는 없는데 이자비용이 크면 '확인 불가'
    r["debt"] = round(debt) if debt is not None else None
    r["eq"] = round(eq) if eq else None
    r["de"] = round(debt / eq * 100, 1) if (eq and eq > 0 and debt is not None) else None
    if ni is not None and eq and eq > 0:
        avg = (eq + eq_prev) / 2 if eq_prev and eq_prev > 0 else eq
        r["roe"] = round(ni / avg * 100, 1)
    else:
        r["roe"] = None
    inv_n, inv_p = f.get("inv", {}).get(L), f.get("inv", {}).get(L - 1)
    rev = f.get("rev", {})
    r["has_inv"] = bool(inv_n)
    r["inv_g"] = round((inv_n / inv_p - 1) * 100, 1) if inv_n and inv_p and inv_p > 0 else None
    r["rev_g"] = round((rev[L] / rev[L - 1] - 1) * 100, 1) if rev.get(L) and rev.get(L - 1) and rev[L - 1] > 0 else None
    op = f.get("op", {}).get(L)
    r["opm"] = round(op / rev[L] * 100, 1) if op is not None and rev.get(L) and rev[L] > 0 else None
    r["npm"] = round(ni / rev[L] * 100, 1) if ni is not None and rev.get(L) and rev[L] > 0 else None
    for key in ("ocf", "cash", "assets", "liab"):
        v = f.get(key, {}).get(L)
        r[key] = round(v) if v is not None else None
    return r


# ---- 강화 조건(백테스트에서 성과 차이가 컸던 3가지, 2026-12 추가) ----
X_DE_MAX = 5.0         # 부채비율 5% 미만
X_MCAP_MIN = 1e9       # 시가총액 10억 달러 이상
# 경기순환 업종: 이익이 정점일 때 PER·PEG가 가장 싸 보이는 '가치 함정'이 많은 업종
CYC_GICS_SECTORS = {"Energy", "Materials"}
CYC_GICS_SUBS = {
    "Automobile Manufacturers", "Automotive Parts & Equipment", "Motorcycle Manufacturers", "Tires & Rubber",
    "Homebuilding", "Building Products", "Construction Materials", "Construction Machinery & Heavy Transportation Equipment",
    "Construction Machinery & Heavy Trucks", "Agricultural & Farm Machinery", "Passenger Airlines", "Airlines",
    "Marine Transportation", "Marine", "Cargo Ground Transportation", "Trucking", "Air Freight & Logistics",
    "Semiconductors", "Semiconductor Materials & Equipment", "Semiconductor Equipment",
    "Human Resource & Employment Services", "Hotels, Resorts & Cruise Lines", "Home Furnishings", "Household Appliances",
}
CYC_SIC = [  # SEC 산업분류 코드 범위
    (1000, 1499, "광업·석유가스"), (1520, 1531, "주택건설"), (2400, 2499, "목재"), (2600, 2699, "제지"),
    (2800, 2829, "화학"), (2860, 2899, "화학"), (2900, 2999, "정유"), (3240, 3299, "시멘트·건자재"),
    (3300, 3399, "철강·금속"), (3523, 3523, "농기계"), (3531, 3533, "건설·광산·유전 기계"), (3559, 3559, "반도체 장비"),
    (3674, 3674, "반도체"), (3711, 3716, "자동차·부품"), (4213, 4213, "트럭 운송"), (4400, 4499, "해운"),
    (4512, 4522, "항공"), (5051, 5051, "금속 도매"), (7361, 7363, "인력 파견"),
]


def cyclical(r, sic):
    """경기순환 업종이면 업종 이름, 아니면 '' """
    if r["index"].startswith("S&P"):
        if r.get("sector_en") in CYC_GICS_SECTORS:
            return r["sector_ko"]
        return r["sub"] if r["sub"] in CYC_GICS_SUBS else ""
    try:
        code = int(sic)
    except Exception:
        return ""
    for lo, hi, name in CYC_SIC:
        if lo <= code <= hi:
            return name
    return ""


def checks(r):
    c = {}
    c["eps"] = (r["eps_g"] is not None and r["no_loss"] and EPS_MIN <= r["eps_g"] <= EPS_MAX)
    c["peg"] = None if r["peg"] is None else 0 < r["peg"] < PEG_MAX
    c["de"] = None if r["de"] is None else r["de"] < DE_MAX
    c["per"] = None if (r["per"] is None or r.get("ind_per") is None) else r["per"] < r["ind_per"]
    c["inv"] = True if not r["has_inv"] else (None if (r["inv_g"] is None or r["rev_g"] is None) else r["inv_g"] <= r["rev_g"])
    c["roe"] = None if r["roe"] is None else r["roe"] >= ROE_MIN
    if INST_ON:
        c["inst"] = None if r.get("inst") is None else r["inst"] < INST_MAX
    return c


def misses(c, skip=()):
    return sum(1 for k, v in c.items() if k not in skip and v is not True)


def main():
    global INST_ON
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    Y = now.year - 1 if now.month >= 4 else now.year - 2     # 연간 보고서가 거의 다 나온 최근 회계연도

    sp = sp1500()
    if not sp:
        log("S&P 1500 목록을 못 가져와 종료(기존 파일 유지)")
        return
    watch = set(watch_list())
    ctk = cik_tickers()
    F = fundamentals(Y)

    # 대상: SEC 종목 목록 중 최근 2년 안에 연간 EPS가 있는 회사 (우선주·워런트 등 하이픈 종목은 S&P 종목만)
    targets = []
    for sym, (cik, title, exch) in ctk.items():
        # 뉴욕증권거래소·나스닥 상장만 (장외시장 OTC의 해외 원주 등은 주가 단위가 달라 PER이 틀어짐)
        if exch not in ("NYSE", "Nasdaq") and sym not in sp and sym not in watch:
            continue
        f = F.get(cik)
        if not f or not (Y in f.get("eps", {}) or (Y - 1) in f.get("eps", {})):
            continue
        if "-" in sym and sym not in sp and sym not in watch:
            continue
        if not re.fullmatch(r"[A-Z0-9]{1,6}(-[A-Z])?", sym):
            continue
        targets.append((sym, cik, title))
    log(f"재무가 있는 미국 상장 종목: {len(targets)}개")

    with ThreadPoolExecutor(8) as ex:
        PX = {s: (p, d, spl) for s, p, d, spl in ex.map(price_div, [t[0] for t in targets])}
    got = sum(1 for v in PX.values() if v[0])
    log(f"주가 받음: {got}개")
    if got < len(targets) * 0.3:
        log("주가를 너무 적게 받아(야후 차단 추정) 기존 파일 유지")
        return

    # 산업분류 캐시 + 주식 분할 보정
    sic = load_json(SIC_CACHE, {})
    eps_adj = {}
    n_adj, n_sic = 0, 0
    for sym, cik, _ in targets:
        splits = PX[sym][2]
        raw = F[cik]["eps"]
        if splits:
            s_code, s_desc, fd = filing_dates(cik)
            if s_code:
                sic[str(cik)] = [s_code, s_desc]
            adj = {}
            for y, (v, accn) in raw.items():
                filed = fd.get(accn) or f"{y + 1}-03-15"     # 제출일을 모르면 회계연도 다음 해 3월로 추정
                factor = 1.0
                for sd, ratio in splits:
                    if filed < sd:
                        factor *= ratio
                adj[y] = v / factor
                n_adj += factor != 1.0
            eps_adj[sym] = adj
        else:
            eps_adj[sym] = {y: v[0] for y, v in raw.items()}
    for sym, cik, _ in targets:
        if str(cik) not in sic and n_sic < SIC_PER_RUN:
            s_code, s_desc, _, _ = submissions(cik)
            sic[str(cik)] = [s_code, s_desc]
            n_sic += 1
    save_json(SIC_CACHE, sic)
    log(f"주식 분할로 EPS를 맞춘 값: {n_adj}개 · 산업분류 새로 받음: {n_sic}개 (저장 {len(sic)}개)")

    rows = []
    for sym, cik, title in targets:
        info = dict(sp.get(sym, {}))
        if not info:
            info["index"] = "추가 검사" if sym in watch else "미국 상장"
        s_code, s_desc = sic.get(str(cik), ["", ""])
        if not info.get("sector"):
            info["sector"] = sic_major(s_code) if s_code else ""
            info["sub"] = (s_desc or "").title()
        p, d, _ = PX[sym]
        r = build_row(sym, title, dict(F[cik], eps=eps_adj[sym]), Y, p, d, info)
        if not r:
            continue
        r["sic"] = s_code
        # 금융주 판정: S&P 종목은 GICS 섹터, 그 밖은 SEC 산업분류(SIC 60~67)
        r["sector_en"] = info.get("sector", "")
        r["cyc"] = cyclical(r, s_code)
        r["fin"] = (info.get("sector") == "Financials") if r["index"].startswith("S&P") else (bool(s_code) and sic_major(s_code) == "금융")
        rows.append(r)
    log(f"재무 요약을 만든 종목: {len(rows)}개")

    # 업종 중앙값 PER: S&P 1500은 GICS(세부업종 → 섹터), 나머지는 SIC(4자리 → 2자리)
    def med(xs):
        xs = [x for x in xs if x and 0 < x <= 200]
        return (statistics.median(xs), len(xs)) if xs else (None, 0)
    by = {}
    for r in rows:
        if r["index"].startswith("S&P"):
            by.setdefault(("g", r["sub"]), []).append(r["per"])
            by.setdefault(("s", r["sector_ko"]), []).append(r["per"])
        if r["sic"]:
            by.setdefault(("c4", r["sic"]), []).append(r["per"])
            by.setdefault(("c2", str(r["sic"])[:2]), []).append(r["per"])
    meds = {k: med(v) for k, v in by.items()}
    for r in rows:
        tries = ([(("g", r["sub"]), r["sub"]), (("s", r["sector_ko"]), r["sector_ko"] + " 섹터")]
                 if r["index"].startswith("S&P") else [])
        if r["sic"]:
            tries += [(("c4", r["sic"]), r["sub"] or f"SIC {r['sic']}"),
                      (("c2", str(r["sic"])[:2]), f"{sic_major(r['sic'])} 대분류(SIC {str(r['sic'])[:2]})")]
        r["ind_per"], r["ind_name"] = None, ""
        for key, name in tries:
            m, n = meds.get(key, (None, 0))
            if n >= MIN_GROUP:
                r["ind_per"], r["ind_name"] = round(m, 1), name
                break

    # 기관 보유율: 목록 후보는 매번, 나머지는 캐시를 돌아가며 갱신
    cache = load_json(INST_CACHE, {})
    for r in rows:
        r["inst"] = None
        r["chk"] = checks(r)
    is_listed = lambda r: not r["fin"]          # 린치 검사 대상: 미국 상장 전 종목(금융 제외)
    listed = [r for r in rows if is_listed(r)]
    cand = sorted([r for r in listed if r["chk"]["eps"] and misses(r["chk"], skip=("inst",)) <= 1],
                  key=lambda r: (misses(r["chk"], skip=("inst",)), r["peg"] or 9))[:INST_LOOKUPS]
    want = [r["ticker"] for r in cand] + [r["ticker"] for r in listed if r["index"] == "추가 검사"]
    wset = set(want)
    rest = sorted((r for r in rows if r["ticker"] not in wset),
                  key=lambda r: (cache.get(r["ticker"], [None, ""])[1], -(r["mcap"] or 0)))
    want += [r["ticker"] for r in rest[:INST_ROTATE]]
    with ThreadPoolExecutor(4) as ex:
        fresh = dict(ex.map(inst_pct, want))
    ok = sum(1 for v in fresh.values() if v is not None)
    log(f"기관 보유율 조회 {len(want)}개 중 {ok}개 받음")
    for t, v in fresh.items():
        if v is not None:
            cache[t] = [round(v, 1), today]
    save_json(INST_CACHE, cache)
    INST_ON = ok > 0 or bool(cache)
    for r in rows:
        c = cache.get(r["ticker"])
        r["inst"], r["inst_date"] = (c[0], c[1]) if c else (None, None)
        r["chk"] = checks(r)
        r["miss"] = misses(r["chk"])
        r["miss_keys"] = [k for k, v in r["chk"].items() if v is not True]
        r["ext"] = {"de5": None if r["de"] is None else r["de"] < X_DE_MAX,
                    "cap": None if r["mcap"] is None else r["mcap"] >= X_MCAP_MIN,
                    "cyc": not r["cyc"]}

    # 1) 린치 목록(미국 상장 전 종목, 금융 제외)
    keep = ("ticker", "name", "sector_ko", "sub", "index", "price", "eps_g", "no_loss", "eps_hist", "per", "ind_per",
            "ind_name", "div_y", "peg", "de", "debt_reported", "inst", "inv_g", "rev_g", "has_inv", "roe",
            "chk", "miss", "miss_keys", "mcap", "ext", "cyc")
    slim = lambda r: {k: r[k] for k in keep}
    passed = sorted([r for r in listed if r["miss"] == 0], key=lambda r: r["peg"] or 9)
    near = sorted([r for r in listed if r["miss"] == 1 and r["chk"]["eps"]], key=lambda r: r["peg"] or 9)
    eps_ok = sum(1 for r in listed if r["chk"]["eps"])
    if not listed or eps_ok == 0:
        log("결과가 비정상적으로 비어 기존 파일 유지")
        return
    crit = {"eps": [EPS_MIN, EPS_MAX], "peg": PEG_MAX, "de": DE_MAX, "inst": INST_MAX, "roe": ROE_MIN}
    save_json(OUT, {"updated": now.isoformat(timespec="minutes"), "fiscal_year": Y, "universe": len(listed),
                    "eps_ok": eps_ok, "inst_on": INST_ON, "criteria": crit,
                    "passed": [slim(r) for r in passed], "near": [slim(r) for r in near[:200]],
                    "near_strict": [slim(r) for r in near if all(v is True for v in r["ext"].values())][:200],
                    "strict": {"de": X_DE_MAX, "mcap": X_MCAP_MIN}})

    # 2) 전 종목 재무(검색용): 목록 + 첫 글자별 파일
    os.makedirs(FIN_DIR, exist_ok=True)
    shards = {}
    for r in rows:
        r.pop("sic", None)
        r.pop("sector_en", None)
        if r["fin"]:
            r["note"] = "금융업은 재무제표 구조가 달라 린치 기준 비교가 맞지 않습니다(참고용)"
        key = r["ticker"][0] if r["ticker"][0].isalpha() else "0"
        shards.setdefault(key, {})[r["ticker"]] = r
    for name in os.listdir(FIN_DIR):
        if name.endswith(".json"):
            os.remove(os.path.join(FIN_DIR, name))
    for key, d in shards.items():
        save_json(os.path.join(FIN_DIR, f"{key}.json"), d)
    save_json(os.path.join(FIN_DIR, "index.json"), {
        "updated": now.isoformat(timespec="minutes"), "fiscal_year": Y, "inst_on": INST_ON, "criteria": crit,
        "rows": sorted([[r["ticker"], r["name"]] for r in rows])})
    log(f"완료: 전 종목 {len(rows)} · 린치 대상 {len(listed)} · EPS 기준 통과 {eps_ok} · "
        f"전부 통과 {len(passed)} · 1개 미달 {len(near)}")


if __name__ == "__main__":
    sys.exit(main())
