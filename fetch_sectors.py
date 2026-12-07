"""월가 섹터 관심도 지수(최근 1달) — AI 미사용, 섹터·세부섹터 ETF의 시장 자료로 계산해 sectors.json에 저장.

관심도 지수 = 거래대금 쏠림 50% + 상대강도 50%
  - 거래대금 쏠림 : (최근 5거래일 거래대금 중앙값 ÷ 1달 전 이전 60거래일 중앙값)을
                    S&P 500의 같은 값으로 나눈 것 × 100
                    시장 전체보다 이 섹터에 돈이 얼마나 더 몰리는지 (100 = 시장과 같은 비율)
  - 상대강도      : (ETF ÷ S&P 500)을 1달 전 = 100으로 맞춘 값
                    시장보다 얼마나 더 오르는지 (100 = 시장과 같음)
순위(관심 점수) = (최근 가중 돈 쏠림 − 100) × 주가 반영 할인
  - 최근일수록 무겁게(5거래일마다 무게 절반) 본 거래대금 쏠림에서 100을 뺀 값
  - S&P 대비 +2% 넘게 이미 올랐거나 -5%보다 더 빠졌으면(매도세) 점수를 할인(오른 쪽은 넘친 15%p마다, 매도세는 8%p마다 100%)
즉 '최근 돈이 몰리기 시작했는데 아직 주가는 덜 오른' 섹터·세부섹터가 위로 옵니다.
(평소 거래대금은 일시적 급증에 덜 흔들리도록 중앙값으로 잡습니다.)
"""
import json
import time
import urllib.parse
from datetime import datetime, timezone

from fetch_social import http_get

WINDOW = 21        # 약 1달(거래일)
HALF_LIFE = 5      # 최근 가중: 5거래일마다 무게 절반(최근일수록 크게 반영)
SWEET = (-5.0, 2.0)  # S&P 대비 수익률이 이 범위면 '아직 주가에 덜 반영'으로 보고 감점 없음
BASE = 60          # 비교 기준 기간(거래일)

# 섹터(SPDR 섹터 ETF)와 세부섹터(테마·업종 ETF)
SECTORS = [
    ("XLK", "기술", [("SMH", "반도체"), ("IGV", "소프트웨어"), ("CIBR", "사이버보안"), ("SKYY", "클라우드"),
                    ("AIQ", "인공지능"), ("BOTZ", "로봇·자동화"), ("QTUM", "양자컴퓨팅"), ("DTCR", "데이터센터·디지털 인프라"),
                    ("SNSR", "사물인터넷")]),
    ("XLC", "커뮤니케이션", [("FDN", "인터넷"), ("SOCL", "소셜미디어"), ("IYZ", "통신"), ("ESPO", "게임·e스포츠")]),
    ("XLY", "임의소비재", [("XRT", "소매"), ("ITB", "주택건설"), ("DRIV", "전기차·자율주행"), ("PEJ", "레저·엔터테인먼트"),
                        ("IBUY", "온라인 쇼핑"), ("BJK", "카지노·게임")]),
    ("XLF", "금융", [("KRE", "지역은행"), ("KBE", "은행"), ("KIE", "보험"), ("IAI", "증권·거래소"), ("KCE", "자본시장"),
                    ("FINX", "핀테크"), ("BLOK", "블록체인"), ("WGMI", "비트코인 채굴")]),
    ("XLV", "헬스케어", [("XBI", "바이오(중소형)"), ("IBB", "바이오(대형)"), ("PPH", "제약"), ("IHI", "의료기기"),
                      ("IHF", "헬스케어 서비스"), ("ARKG", "유전체")]),
    ("XLI", "산업재", [("ITA", "방산·항공우주"), ("XAR", "항공우주·방산(동일가중)"), ("SHLD", "방산 기술"), ("UFO", "우주"),
                     ("IYT", "운송"), ("JETS", "항공사"), ("PAVE", "인프라 건설"), ("GRID", "전력망·스마트그리드"),
                     ("AIRR", "미국 제조업 부흥")]),
    ("XLE", "에너지", [("XOP", "석유·가스 생산"), ("OIH", "원유 서비스"), ("CRAK", "정유"), ("AMLP", "파이프라인(MLP)"),
                     ("URA", "우라늄"), ("NLR", "원자력"), ("TAN", "태양광"), ("FAN", "풍력"), ("ICLN", "청정에너지")]),
    ("XLB", "소재", [("GDX", "금광"), ("SIL", "은광"), ("COPX", "구리"), ("LIT", "리튬·배터리"), ("REMX", "희토류·전략금속"),
                    ("SLX", "철강"), ("PICK", "금속·광업"), ("MOO", "농업"), ("WOOD", "목재")]),
    ("XLP", "필수소비재", [("PBJ", "식음료"), ("MOO", "농업"), ("KXI", "글로벌 필수소비재")]),
    ("XLU", "유틸리티", [("NLR", "원자력"), ("GRID", "전력망·스마트그리드"), ("FIW", "수도·물"), ("PHO", "물 인프라"),
                       ("ICLN", "청정에너지")]),
    ("XLRE", "부동산", [("SRVR", "데이터센터·통신탑 리츠"), ("INDS", "물류 리츠"), ("REZ", "주거 리츠"), ("REM", "모기지 리츠")]),
]


def history(sym):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=6mo&interval=1d"
    r = json.loads(http_get(url))["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    rows = []
    for t, c, v in zip(r["timestamp"], q["close"], q["volume"]):
        if c is not None and v:
            rows.append((datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"), c, v))
    return rows


def med(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2]


def vol_index(rows, start):
    """날짜 → 거래대금 지수(5거래일 중앙값 ÷ 1달 전 이전 60거래일 중앙값 × 100)"""
    dv = [c * v for _, c, v in rows]
    base_dv = med(dv[start - BASE:start])
    return {rows[i][0]: med(dv[i - 4:i + 1]) / base_dv * 100 for i in range(start, len(rows))}


def attention(rows, spy):
    """날짜별 관심도 지수 시계열(최근 WINDOW+1 거래일)"""
    spy_map = dict((d, c) for d, c, _ in spy)
    spy_vol = vol_index(spy, len(spy) - WINDOW - 1)
    rows = [r for r in rows if r[0] in spy_map]
    if len(rows) < WINDOW + BASE + 5:
        return None
    start = len(rows) - WINDOW - 1                      # 1달 전 지점
    own_vol = vol_index(rows, start)
    rs0 = rows[start][1] / spy_map[rows[start][0]]
    series = []
    for i in range(start, len(rows)):
        d, c, _ = rows[i]
        # 시장 전체 거래가 늘어난 효과는 빼고(S&P 500 거래대금 지수로 나눔), 이 섹터로 돈이 쏠린 정도만
        vol_idx = min(own_vol[d] / spy_vol.get(d, 100) * 100, 400)
        rs_idx = (c / spy_map[d]) / rs0 * 100
        series.append({"d": d, "v": round(0.5 * vol_idx + 0.5 * rs_idx, 1),
                       "vol": round(vol_idx, 1), "rs": round(rs_idx, 2)})
    last, first = series[-1], series[0]
    ret = (rows[-1][1] / rows[start][1] - 1) * 100
    avg = sum(p["v"] for p in series) / len(series)
    # ① 최근 가중 돈 쏠림(최근 날일수록 무겁게)
    n = len(series)
    w = [0.5 ** ((n - 1 - i) / HALF_LIFE) for i in range(n)]
    flow = sum(wi * p["vol"] for wi, p in zip(w, series)) / sum(w)
    # ② 주가 반영 할인: S&P 대비 +2%를 넘게 이미 올랐거나 -5%보다 더 빠졌으면(매도세) 점수를 깎음
    #    넘친 만큼 15%p마다 점수 100%를 깎되 최소 20%는 남김(예: +9.5%면 절반)
    rel = last["rs"] - 100
    lo, hi = SWEET
    if rel > hi:                                        # 이미 오름: 넘친 15%p마다 100% 할인(최소 20%)
        over = rel - hi
        factor = max(0.2, 1 - over / 15)
    elif rel < lo:                                      # 거래 많으면서 빠짐 = 매도세: 더 세게(8%p마다 100%, 최소 10%)
        over = lo - rel
        factor = max(0.1, 1 - over / 8)
    else:
        over, factor = 0.0, 1.0
    dev = flow - 100
    score = dev * factor if dev > 0 else dev - over      # 돈이 빠지는 곳은 반영 여부와 관계없이 낮게
    penalty = round(1 - factor, 2)
    return {"series": series, "now": last["v"], "start": first["v"], "chg": round(last["v"] - first["v"], 1),
            "avg": round(avg, 1), "flow": round(flow, 1), "factor": round(factor, 2), "score": round(score, 1),
            "priced": "덜 반영" if lo <= rel <= hi else ("이미 반영" if rel > hi else "매도세"),
            "volX": round(last["vol"] / 100, 2), "rel": round(last["rs"] - 100, 2), "ret": round(ret, 2),
            "price": round(rows[-1][1], 2), "asOf": rows[-1][0]}


def main():
    syms = {"SPY"}
    for s, _, subs in SECTORS:
        syms.add(s)
        syms.update(x for x, _ in subs)
    hist = {}
    for sym in sorted(syms):
        try:
            hist[sym] = history(sym)
        except Exception as e:
            print(f"  {sym} 실패: {e}")
        time.sleep(0.8)
    print(f"받은 ETF {len(hist)}/{len(syms)}개")
    spy = hist.get("SPY")
    if not spy:
        print("S&P 500 자료가 없어 계산하지 않습니다.")
        return

    out = []
    for sym, name, subs in SECTORS:
        a = attention(hist.get(sym, []), spy)
        if not a:
            print(f"  {name}({sym}) 계산 불가")
            continue
        sub_out = []
        for ssym, sname in subs:
            sa = attention(hist.get(ssym, []), spy)
            if sa:
                sub_out.append({"sym": ssym, "name": sname, **sa})
        sub_out.sort(key=lambda x: -x["score"])
        out.append({"sym": sym, "name": name, **a, "subs": sub_out})
    out.sort(key=lambda x: -x["score"])                # 관심 점수 = (최근 가중 돈 쏠림 − 100) × 주가 반영 할인
    for k, s in enumerate(out, 1):
        print(f"  {k}. {s['name']}({s['sym']}) 점수 {s['score']} (쏠림 {s['flow']}, S&P 대비 {s['rel']:+}%, {s['priced']})")

    result = {
        "lastUpdated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "window": WINDOW,
        "top": out[:3],
        "others": [{k: s[k] for k in ("sym", "name", "score", "priced")} for s in out[3:]],
    }
    with open("sectors.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    print("sectors.json 저장 완료")


if __name__ == "__main__":
    main()
