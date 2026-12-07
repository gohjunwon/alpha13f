"""최근 48시간 해외(영어) 경제뉴스와 주요 시장 지표를 AI 없이 모아 economy.json에 저장합니다.

- 뉴스: 구글 뉴스 RSS(주제별 검색, 최근 2일) + 빙 뉴스 RSS
- 같은 소식을 여러 언론이 보도하면 하나로 묶고 '외 n곳'으로 표시(dedup.py)
- 주제 태그(금리·관세·AI 등), TOP 10 투자자 언급, 투자자 보유 종목 언급 표시
- 시장 지표: 야후 파이낸스 공개 차트 주소에서 S&P500·나스닥·10년물·달러·유가·금·비트코인 등 48시간 변화
"""
import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import dedup
from fetch_social import (BULL_RE, BEAR_RE, NAME_RX, GENERIC_NAME_WORDS, clean_text, econ_tags, http_get, load_json, parse_date,
                          rss_items)

HOURS = 48
MAX_ITEMS = 220

EN_QUERIES = ["economy", '"Federal Reserve" OR Fed rates', "inflation OR CPI", '"stock market" OR "Wall Street"',
              '"Treasury yields" OR bonds', "tariffs OR trade", '"jobs report" OR unemployment OR payrolls',
              '"oil prices" OR OPEC', "earnings results", "recession OR slowdown", "dollar OR currency",
              '"AI stocks" OR semiconductors']
KO_QUERIES = ["경제 전망 성장률", "증시 코스피", "금리 한국은행", "환율", "물가", "미국 증시", "연준", "반도체 수출", "부동산 시장", "관세"]

KO_TAGS = [
    (r"금리|기준금리|한은|한국은행|연준|FOMC|파월", "금리·연준"), (r"물가|인플레|CPI|소비자물가", "인플레이션"),
    (r"환율|달러|원화|엔화|위안", "달러·환율"), (r"관세|무역|수출|수입", "관세·무역"),
    (r"반도체|AI|인공지능|엔비디아|삼성전자|SK하이닉스|HBM", "AI·반도체"),
    (r"코스피|코스닥|증시|주가|나스닥|S&P|다우", "주식시장"), (r"부동산|아파트|집값|전세|주택", "부동산"),
    (r"국채|채권|재정|적자|국가부채", "국채·재정"), (r"고용|실업|일자리|취업", "고용"),
    (r"유가|원유|OPEC|에너지|가스", "에너지"), (r"금값|금 가격|비트코인|가상자산|코인", "금·코인"),
    (r"경기침체|침체|경기 둔화|성장 둔화|불황", "경기침체"), (r"실적|영업이익|매출|배당", "실적·배당"),
    (r"중국|일본|유럽|신흥국", "해외경제"), (r"(?<!한국)(?<!중앙)은행|대출|신용|가계부채", "은행·신용"), (r"성장률|GDP|경기(?=\s?(침체|둔화|회복|부양|전망|지표|하강|반등|활성))|경기가|경기는", "경기"),
]
# 광고·스포츠 베팅·쿠폰 등 경제뉴스가 아닌 것
JUNK_RE = re.compile(r"promo code|bonus code|coupon|sportsbook|betting odds|\bodds\b|\bvs\.|\bpicks?\b|"
                     r"horoscope|lottery|powerball|giveaway|deal of the day|black friday deals?|"
                     r"쿠폰|할인 ?코드|경품|이벤트 당첨|운세|로또", re.I)
# 번역 기사 사이트·경제와 거리가 먼 업계지
JUNK_SOURCE_RE = re.compile(r"vietnam|\.vn\b|영농|농업|축산|수산|반려|뷰티|패션", re.I)
KO_TAG_RE = [(re.compile(p, re.I), t) for p, t in KO_TAGS]

# 시장 지표(야후 파이낸스 기호, 표시 이름, 단위)
MARKETS = [("^GSPC", "S&P 500", ""), ("^IXIC", "나스닥", ""), ("^DJI", "다우", ""), ("^KS11", "코스피", ""),
           ("^TNX", "미 10년물 금리", "%"), ("DX-Y.NYB", "달러 인덱스", ""), ("KRW=X", "원/달러", "원"),
           ("CL=F", "WTI 유가", "$"), ("GC=F", "금", "$"), ("BTC-USD", "비트코인", "$"), ("^VIX", "공포지수 VIX", "")]


def ko_tags(text):
    return [t for rx, t in KO_TAG_RE if rx.search(text)]


def build_matchers(invs):
    name_rx = {i["id"]: re.compile(NAME_RX[i["id"]], re.I) for i in invs if i["id"] in NAME_RX}
    holders = {}     # 티커 → 보유 투자자 이름 목록
    pats = []
    for inv in invs:
        for h in inv.get("holdings", [])[:25]:            # 투자자별 상위 25종목
            t = (h.get("ticker") or "").upper()
            if not t:
                continue
            holders.setdefault(t, [])
            if inv["name"] not in holders[t]:
                holders[t].append(inv["name"])
            p = []
            if re.fullmatch(r"[A-Z]{3,5}", t):
                p.append(r"(?<![A-Za-z])" + t + r"(?![A-Za-z])")
            w = re.findall(r"[A-Za-z]+", h.get("name") or "")
            if w and len(w[0]) >= 4 and w[0].lower() not in GENERIC_NAME_WORDS:
                p.append(r"(?i:\b" + re.escape(w[0]) + r"\b)")
            if p and t not in {x for x, _ in pats}:          # 같은 종목은 한 번만
                pats.append((t, re.compile("|".join(p))))
    return name_rx, holders, pats


def fetch_news(lang, queries, invs_m, now):
    name_rx, holders, pats = invs_m
    hl, gl, ceid = ("en-US", "US", "US:en") if lang == "en" else ("ko", "KR", "KR:ko")
    items = []
    for q in queries:
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": f"{q} when:2d", "hl": hl, "gl": gl, "ceid": ceid})
        try:
            for it in rss_items(http_get(url)):
                title, src = it["title"], it["source"]
                if src and title.endswith(" - " + src):
                    title = title[: -len(src) - 3].strip()
                items.append({"title": title, "url": it["link"], "source": src or "뉴스", "dt": it["date"]})
        except Exception as e:
            print(f"  구글 뉴스 실패({lang} {q}): {e}")
        time.sleep(2.5)
    if lang == "en":
        for q in ("economy", "stock market"):
            try:
                url = "https://www.bing.com/news/search?" + urllib.parse.urlencode({"q": q, "format": "rss", "count": "100"})
                raw = http_get(url)
                if b"<rss" in raw[:2000]:
                    for it in rss_items(raw):
                        link = it["link"]
                        m = re.search(r"[?&]url=([^&]+)", link)
                        link = urllib.parse.unquote(m.group(1)) if m else link
                        items.append({"title": it["title"], "url": link, "dt": it["date"],
                                      "source": urllib.parse.urlparse(link).netloc.replace("www.", "") or "Bing"})
            except Exception as e:
                print(f"  빙 뉴스 실패: {e}")
            time.sleep(2)

    out = []
    cutoff = now - timedelta(hours=HOURS)
    for it in items:
        dt = it.pop("dt")
        if not dt or dt < cutoff or dt > now + timedelta(hours=1) or not it["title"] or JUNK_RE.search(it["title"]):
            continue
        it["source"] = re.sub(r"^www\.", "", it["source"] or "")
        if JUNK_SOURCE_RE.search(it["source"]):
            continue
        t = it["title"]
        tags = econ_tags(t) if lang == "en" else ko_tags(t)
        tags = [x for x in tags if x not in ("주식·투자", "매매·포지션")]
        if not tags:
            continue              # 경제 주제가 하나도 안 잡히는 기사(사건·사고·스포츠 등)는 제외
        investors = [iid for iid, rx in name_rx.items() if rx.search(t)]
        tick = [tk for tk, rx in pats if rx.search(t)][:5]
        out.append({**it, "ts": int(dt.timestamp()), "date": dt.strftime("%Y-%m-%d %H:%M"), "kind": "news",
                    "tags": tags[:4], "tickers": tick, "investors": investors})
    print(f"  {lang}: 받은 기사 {len(items)}건 → 48시간 내 {len(out)}건")
    return out


def fetch_markets():
    res = []
    for sym, name, unit in MARKETS:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=5d&interval=1h"
            data = json.loads(http_get(url))["chart"]["result"][0]
            ts, closes = data["timestamp"], data["indicators"]["quote"][0]["close"]
            pts = [(t, c) for t, c in zip(ts, closes) if c is not None]
            last_t, last = pts[-1]
            base = next((c for t, c in pts if t >= last_t - HOURS * 3600), pts[0][1])
            res.append({"sym": sym, "name": name, "unit": unit, "price": round(last, 4),
                        "chg": round((last / base - 1) * 100, 2), "spark": [round(c, 4) for _, c in pts[-60:]],
                        "asOf": datetime.fromtimestamp(last_t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")})
        except Exception as e:
            print(f"  지표 실패 {sym}: {e}")
        time.sleep(1)
    print(f"  시장 지표 {len(res)}/{len(MARKETS)}개")
    return res


# ---------- 48시간 경제 브리핑(규칙 기반 문장, AI 미사용) ----------
def _dir(c, flat=0.1):
    return "보합" if abs(c) < flat else ("상승" if c > 0 else "하락")


def _num(v):
    return f"{v:,.0f}" if abs(v) >= 1000 else f"{v:,.2f}"


def build_report(items, markets, invs):
    paras = []
    mk = {m["sym"]: m for m in markets}
    g = lambda s: mk.get(s)

    # 1) 시장 개관
    sp, nq, dj, tnx, vix, dxy, oil, gold, btc, krw, ks = (g(x) for x in ("^GSPC", "^IXIC", "^DJI", "^TNX", "^VIX", "DX-Y.NYB", "CL=F", "GC=F", "BTC-USD", "KRW=X", "^KS11"))
    if sp and nq:
        t = f"[시장 개관] 최근 48시간 동안 S&P 500은 {_num(sp['price'])}로 {abs(sp['chg'])}% {_dir(sp['chg'])}했고, 나스닥은 {_num(nq['price'])}로 {abs(nq['chg'])}% {_dir(nq['chg'])}했습니다"
        t += f"(다우 {dj['chg']:+.2f}%)." if dj else "."
        if sp["chg"] < 0 and nq["chg"] < sp["chg"] - 0.3:
            t += " 나스닥 낙폭이 더 커 기술주 중심의 약세였습니다."
        elif sp["chg"] > 0 and nq["chg"] > sp["chg"] + 0.3:
            t += " 나스닥이 더 크게 올라 기술주가 상승을 이끌었습니다."
        if tnx:
            t += f" 미국 10년물 국채 금리는 {tnx['price']:.2f}%로 {_dir(tnx['chg'], 0.3)}"
            t += ("해, 금리 부담이 주식에 압력으로 작용했습니다." if tnx["chg"] > 0.3 and sp["chg"] < 0
                  else "했습니다.")
        if vix:
            t += f" 공포지수(VIX)는 {vix['price']:.1f}"
            t += (f"로 {vix['chg']:.0f}% 뛰어 불안 심리가 커졌습니다." if vix["chg"] >= 10
                  else f"로 {abs(vix['chg']):.0f}% 내려 시장이 안정을 찾았습니다." if vix["chg"] <= -10
                  else f"({vix['chg']:+.1f}%) 수준입니다.")
        sub = []
        if dxy: sub.append(f"달러 인덱스 {dxy['chg']:+.2f}%")
        if krw: sub.append(f"원/달러 {_num(krw['price'])}원({krw['chg']:+.2f}%)")
        if oil: sub.append(f"WTI 유가 ${oil['price']:.1f}({oil['chg']:+.2f}%)")
        if gold: sub.append(f"금 ${_num(gold['price'])}({gold['chg']:+.2f}%)")
        if btc: sub.append(f"비트코인 ${_num(btc['price'])}({btc['chg']:+.2f}%)")
        if ks: sub.append(f"코스피 {_num(ks['price'])}({ks['chg']:+.2f}%)")
        if sub:
            t += " 그 밖에 " + ", ".join(sub) + "를 기록했습니다."
        sp_t = datetime.strptime(sp["asOf"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - sp_t > timedelta(hours=20):
            kst = sp_t + timedelta(hours=9)
            t += f" (미국 증시는 아직 열리지 않아 한국시간 {kst.month}월 {kst.day}일 마감 기준입니다.)"
        paras.append(t)

    # 2) 주요 이슈 — 주제별 기사 수(보도 언론 수 가중)와 대표 헤드라인
    n = len(items)
    weight = {}
    for it in items:
        for tg in it.get("tags", []):
            weight[tg] = weight.get(tg, 0) + it.get("hot", 1)
    cnt = {k: sum(1 for i in items if k in i.get("tags", [])) for k in weight}
    tops = sorted(weight.items(), key=lambda x: (-cnt[x[0]], -x[1]))[:4]
    if tops:
        t = f"[주요 이슈] 같은 소식을 하나로 묶은 기사 {n}건을 주제별로 보면 "
        t += ", ".join(f"{k}({sum(1 for i in items if k in i.get('tags', []))}건)" for k, _ in tops)
        t += " 순으로 많이 다뤄졌습니다."
        for k, _ in tops[:3]:
            hs = sorted([i for i in items if k in i.get("tags", [])], key=lambda x: (-x.get("hot", 1), -x["ts"]))[:2]
            if hs:
                t += f" {k} 분야에서는 " + ", ".join(
                    f"“{h['title']}”" + (f"({h['source']} 외 {h['alsoCount']}곳)" if h.get("alsoCount") else f"({h['source']})") for h in hs) + " 등이 눈에 띕니다."
        paras.append(t)

    # 3) 가장 많이 보도된 소식
    hot = sorted(items, key=lambda x: (-x.get("hot", 1), -x["ts"]))[:3]
    if hot and hot[0].get("hot", 1) > 1:
        t = "[가장 많이 보도된 소식] " + " ".join(
            f"{k + 1}) “{h['title']}” — {h['source']} 등 {h.get('hot', 1)}곳." for k, h in enumerate(hot))
        paras.append(t)

    # 4) 뉴스 분위기 — 헤드라인의 낙관·경계 단어
    bull = sum(1 for i in items if len(BULL_RE.findall(i["title"])) > len(BEAR_RE.findall(i["title"])))
    bear = sum(1 for i in items if len(BEAR_RE.findall(i["title"])) > len(BULL_RE.findall(i["title"])))
    if n:
        mood = "경계" if bear > bull * 1.2 else ("낙관" if bull > bear * 1.2 else "엇갈림")
        t = f"[뉴스 분위기] 헤드라인 표현을 세어 보면 낙관적인 기사 {bull}건, 경계하는 기사 {bear}건으로 전반적인 분위기는 '{mood}'입니다."
        risk = [k for k, _ in tops if k in ("거품·하락 경고", "경기침체", "관세·무역", "국채·재정")]
        if risk:
            t += f" 특히 {', '.join(risk)} 관련 우려가 주요 이슈에 올라 있습니다."
        paras.append(t)

    # 5) TOP 10 투자자·보유 종목
    names = {i["id"]: i["name"] for i in invs}
    inv_cnt, tk_cnt = {}, {}
    for it in items:
        for x in it.get("investors", []):
            inv_cnt[x] = inv_cnt.get(x, 0) + 1
        for x in it.get("tickers", []):
            tk_cnt[x] = tk_cnt.get(x, 0) + 1
    t = "[TOP 10 투자자 관련] "
    if inv_cnt:
        t += "투자자 중에는 " + ", ".join(f"{names.get(k, k)}({v}건)" for k, v in sorted(inv_cnt.items(), key=lambda x: -x[1])) + "가 뉴스에 등장했습니다. "
    else:
        t += "이 기간 TOP 10 투자자 본인을 다룬 경제뉴스는 없었습니다. "
    if tk_cnt:
        top_t = sorted(tk_cnt.items(), key=lambda x: -x[1])[:5]
        t += "투자자들의 보유 종목 중에서는 " + ", ".join(f"{k}({v}건)" for k, v in top_t) + "이 많이 언급됐습니다."
    paras.append(t)

    # 6) 종합
    lead = tops[0][0] if tops else "경제 전반"
    mkt = ""
    if sp:
        mkt = f"주가는 {_dir(sp['chg'])}"
        if vix and vix["chg"] >= 10:
            mkt += "하며 변동성이 커진"
        else:
            mkt += "한"
    t = f"[종합] 지난 48시간은 {lead} 이슈가 뉴스를 주도한 가운데 {mkt} 흐름이었고, 헤드라인 분위기는 '{mood if n else '-'}'였습니다."
    paras.append(t)
    return paras


def main():
    now = datetime.now(timezone.utc)
    data = load_json("data.json", {})
    invs = data.get("investors", [])
    old = load_json("economy.json", {})
    m = build_matchers(invs)
    holders = m[1]
    ents = frozenset(t.lower() for t in holders if len(t) >= 3) - dedup.STOP
    result = {"lastUpdated": now.strftime("%Y-%m-%d %H:%M UTC"), "hours": HOURS,
              "holders": {t: v for t, v in holders.items()}}
    cutoff = (now - timedelta(hours=HOURS)).timestamp()
    # 국내 기사는 해외 보도를 옮겨 쓰는 경우가 많아 늦으므로 해외(영어) 뉴스만 모읍니다.
    for lang, qs in (("en", EN_QUERIES),):
        new = fetch_news(lang, qs, m, now)
        # 이전 실행분(48시간 안) + 새로 받은 것 → 같은 소식 묶기
        prev = []
        for i in old.get(lang, []):
            if i.get("ts", 0) < cutoff or JUNK_RE.search(i.get("title", "")) or JUNK_SOURCE_RE.search(i.get("source", "")):
                continue
            i["source"] = re.sub(r"^www\.", "", i.get("source") or "")
            # 바뀐 기준으로 주제 다시 판정
            i["tags"] = [x for x in (ko_tags(i["title"]) if lang == "ko" else econ_tags(i["title"]))
                         if x not in ("주식·투자", "매매·포지션")][:4]
            if not i["tags"]:
                continue
            prev.append(i)
        merged = dedup.cluster(prev + new, window_days=2, entities=ents)
        # 보도한 곳이 많을수록 중요 → 'hot' 점수
        for i in merged:
            i["hot"] = 1 + (i.get("alsoCount") or 0)
        result[lang] = merged[:MAX_ITEMS] if new or prev else old.get(lang, [])
        print(f"  {lang}: 묶은 뒤 {len(merged)}건 (여러 곳 보도 {sum(1 for i in merged if i.get('alsoCount'))}건)")
    mk = fetch_markets()
    result["markets"] = mk or old.get("markets", [])
    try:
        result["report"] = build_report(result.get("en", []), result["markets"], invs)
    except Exception as e:
        print("  브리핑 작성 실패:", e)
        result["report"] = old.get("report", [])
    with open("economy.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    print("economy.json 저장 완료")


if __name__ == "__main__":
    main()
