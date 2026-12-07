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
from fetch_social import (NAME_RX, GENERIC_NAME_WORDS, clean_text, econ_tags, http_get, load_json, parse_date,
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
    with open("economy.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    print("economy.json 저장 완료")


if __name__ == "__main__":
    main()
