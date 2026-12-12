"""'최근 뉴스 급증 + 수급(거래대금) 급증 + 아직 덜 오른' 종목 찾기 — AI 미사용.

대상: 11개 섹터 전체의 세부섹터별 대표 종목(sector_members.py) — 화면은 상위 3개 섹터와 그 밖을 나눠 보여 줌
속도: 거래대금(수급)을 먼저 보고 1.2배 미만이면 뉴스 검색을 건너뜁니다.
종목마다
  ① 뉴스 급증: 최근 3일 하루 평균 '진짜 뉴스' 수 ÷ 그 전 약 2달 하루 평균 (자동 생성 기사는 제외)
  ② 수급 급증: 최근 3거래일 거래대금 중앙값 ÷ 평소(그 전 60거래일 중앙값), S&P 500의 같은 값으로 나눔
  ③ 주가 반영: 최근 5거래일 S&P 500 대비 초과 수익률
점수(100점) = 뉴스 40 + 수급 40 + 덜 반영 20. 뉴스 1.5배↑·수급 1.2배↑인 종목만 후보로 올립니다.
매시간(45분 지나면) 또는 상위 섹터가 바뀌면 다시 검사합니다. 결과: newsflash.json
"""
import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

from fetch_social import clean_text, http_get, load_json, rss_items
from sector_members import MEMBERS
from fetch_sectors import SECTORS, history, med

KST = timezone(timedelta(hours=9))
RECENT_DAYS = 3        # 최근 며칠
QUIET_DAYS = 62        # 그 전 조용했어야 하는 기간(약 2달)
QUIET_MAX = 1          # 조용한 기간에 허용하는 기사 수
RESCAN_H = 0.75   # 시간 — 매시간 갱신 때마다 다시 검사
NEWS_MIN_X = 2.0       # 후보: 뉴스 급증 최소 배수
FLOW_MIN_X = 1.3       # 후보: 수급(거래대금) 급증 최소 배수
RECENT_MIN = 2         # 후보: 최근 3일 진짜 뉴스 최소 건수
CAP = 90               # 검색 결과가 이만큼 차면 '늘 뉴스가 많은 종목'(평소 대비 계산 불가)

# 시세·차트·옵션·공시 양식 같은 정보 페이지(뉴스 아님)
PAGE_RE = re.compile(r"stock price, news|news, quote|quote & history|stock chart|interactive stock chart|options chain|"
                     r"seasonal returns|\bform (144|4|3|8-k|10-q|13g|13d)\b|\d{6}[cp]\d{8}|\b(put|call)\b \(|dividend history|"
                     r"stock forum|advanced charts|earnings call transcript|tokenized|live chart|price today|quotes & news|"
                     r"stock quote|historical prices|market cap|financials|\bcdr\b|\.[a-z]{1,2}\)|"
                     r"proposes selling|insider trades|(officer|director|executive|ceo|cfo) sells|sells \$[\d,.]+[mk]? in|"
                     r"latest stock price|unusual options|most active (call|put)|since last earnings report|"
                     r"withheld for taxes|form 8-?k|voting rights|proxy|annual meeting notice|agm|dividend equivalent|"
                     r"deferred stock units|wphg|stock awards vested|sec filing", re.I)
# 회사 이야기로 볼 수 있는 표현(이름이 사람·지명·행사와 겹치는 경우 거르기)
BIZ_RE = re.compile(r"stock|shares|\binc\b|corp|company|\bco\b|earnings|revenue|profit|sales|guidance|outlook|ceo|cfo|"
                    r"deal|acqui|merger|contract|investor|analyst|quarter|\bq[1-4]\b|nyse|nasdaq|dividend|ipo|launch|"
                    r"announc|partner|lawsuit|fda|approv|trial|billion|million|\$\d|layoff|plant|factory|order|"
                    r"expan|invest|chip|ai\b|data center|customer|product|recall|probe|price|tariff|buyback|spin|"
                    r"adds|unveil|introduc|releas|rolls? out|\bnew\b|wins|selected|award|platform|tools?\b|software|"
                    r"service|patent|license|supply|deliver|hires|appoints|names", re.I)

# '별다른 뉴스'가 아닌 자동 생성 기사(기관 보유 변경·목표가·평범한 주가 등락·거래량 등)
NOISE_RE = re.compile(
    r"\b(acquires?|sells?|buys?|raises?|lowers?|trims?|boosts?|increases?|decreases?|reduces?|grows?|cuts?|lifts?|"
    r"takes?|adds?|purchases?|invests?|initiates?)\b.{0,30}\b(stake|position|holdings?|shares)\b"
    r"|\b(position|stake|holdings?) in\b|shares (sold|bought|purchased|acquired) by|\bsells? \$?[\d,.]+[mk]? (in|of) stock"
    r"|price target|\btarget price\b|\brating\b|upgraded|downgraded|upgrade|downgrade|reiterat|coverage|consensus"
    r"|outperform|underperform|overweight|underweight|\bbuy rating|hold rating|sell rating"
    r"|shares? (gap|up|down|rise|fall|trading|jump|drop|slip|climb)|stock (price )?(up|down|rises|falls|jumps|drops|trading)"
    r"|short interest|unusual options|options (volume|activity)|trading volume|crosses (above|below)|moving average"
    r"|insider (selling|buying|sells|buys)|director .{0,20}(sells|buys)|ex-dividend|dividend (declared|announced)"
    r"|should you (buy|sell)|is it time to|stock forecast|price prediction|top \d+ stocks|\d+ stocks to|best stocks",
    re.I)
NOISE_SOURCES = re.compile(r"marketbeat|defense world|etf daily news|ticker report|american banking news|zolmax|"
                           r"the enterprise leader|modern readers|thelincolnianonline|watchlist news|stocktitan|"
                           r"sharewise|investing\.com india|simply wall|zacks|insider monkey|gurufocus", re.I)


# 이유가 분명한 소식(실적·계약·인수합병·승인·출시·제휴 등)은 주가 등락 기사라도 뉴스로 인정
CATALYST_RE = re.compile(r"earnings|results|guidance|revenue|profit|contract|deal|award|acqui|merger|buyout|takeover|"
                         r"fda|approv|trial|data|partnership|agreement|launch|unveil|announce|order|ceo|resign|"
                         r"lawsuit|probe|investigation|recall|bankrupt|spin.?off|ipo|offering|tariff|ban|sanction", re.I)


# 악재·호재 판별(제목 표현)
BAD_RE = re.compile(
    r"layoff|lay off|job cuts?|workforce reduction|cuts? \d+%? (of )?(jobs|staff|workforce)|restructur|"
    r"lawsuit|class action|sued|sues|investigat|probe|subpoena|sec charges|fraud|indict|settle(ment)?|"
    r"data breach|breach|hack|cyberattack|outage|recall|warning letter|fda rejects|complete response letter|crl\b|"
    r"fails?|failed|halt|suspend|delay|postpone|terminat|cancel|withdraw|"
    r"miss(es|ed)?\b|below (estimates|expectations)|disappoint|weak|slump|plunge|tumble|sink|slide|falls?\b|drops?\b|"
    r"cuts? (its |full-year )?(guidance|outlook|forecast|dividend)|lowers? (guidance|outlook|forecast)|dividend cut|"
    r"suspends? dividend|loss widens|wider loss|impairment|write-?down|going concern|bankrupt|chapter 11|default|"
    r"downgrad|short seller|short report|delist|dilut|at-the-market|atm offering|share offering|stock offering|"
    r"secondary offering|convertible notes|notes offering|resigns|steps down|ousted|exits? as ceo|tariff hit|ban on|"
    r"cuts? (q\d |its )?(output|production|capacity|shipments)|idles?|closes? (plant|mill|facility|stores)",
    re.I)
GOOD_RE = re.compile(
    r"wins?\b|won\b|award|contract|deal\b|order|partner|collaborat|agreement|approv|clearance|cleared|"
    r"beats?\b|tops?\b|above (estimates|expectations)|record|raises? (guidance|outlook|forecast|dividend)|"
    r"boosts? (guidance|outlook)|upgrad|launch|unveil|introduc|expands?|expansion|growth|surges?|jumps?|soars?|"
    r"rall(y|ies)|buyback|repurchase|acquires|to acquire|breakthrough|positive (data|results)|meets primary endpoint|"
    r"strong|accelerat|milestone|selected|adopt|first\b",
    re.I)


def news_tone(titles):
    bad = sum(1 for t in titles if BAD_RE.search(t) and not GOOD_RE.search(t))
    good = sum(1 for t in titles if GOOD_RE.search(t) and not BAD_RE.search(t))
    mixed = sum(1 for t in titles if GOOD_RE.search(t) and BAD_RE.search(t))
    return good, bad, mixed


def real_news(title, src):
    if NOISE_SOURCES.search(src or "") or PAGE_RE.search(title):
        return False
    if NOISE_SOURCES.search(src or ""):
        return False
    if NOISE_RE.search(title):
        return bool(CATALYST_RE.search(title)) and not re.search(r"stake|position|holdings|price target|rating", title, re.I)
    return True


def _search(name, after, before=None):
    q = f'"{name}" after:{after:%Y-%m-%d}' + (f" before:{before:%Y-%m-%d}" if before else "")
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    out = []
    for it in rss_items(http_get(url)):
        title, src = it["title"], it["source"]
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3].strip()
        out.append((title, it, src))
    return out


def scan_ticker(tk, name, now):
    """구글 뉴스는 한 번에 약 100건만 주므로 두 번 나눠 검색합니다.
    ① 조용했어야 할 2달 구간을 먼저 보고, 기사가 많으면 바로 제외 ② 조용했던 종목만 최근 3일 검색"""
    name_rx = re.compile(r"\b" + re.escape(name) + r"\b", re.I)
    tk_rx = re.compile(r"(?<![A-Za-z])\$?" + re.escape(tk) + r"(?![A-Za-z])")
    paren_rx = re.compile(r"[($:]\s*" + re.escape(tk) + r"\b")
    # 제목에 '(티커)'·'$티커'가 있거나, 회사명 + 회사 이야기 표현이 함께 있어야 인정
    hit = lambda t: bool(paren_rx.search(t)) or (bool(name_rx.search(t)) and bool(BIZ_RE.search(name_rx.sub(" ", t))))
    norm = lambda t: re.sub(r"[^a-z0-9]+", "", t.lower())[:60]
    today = now.astimezone(KST).date()
    q_start = now - timedelta(days=RECENT_DAYS + QUIET_DAYS + 1)
    q_end = now - timedelta(days=RECENT_DAYS)
    items = _search(name, q_start, q_end)
    quiet, seen_q = 0, set()
    for title, it, src in items:
        if not it["date"] or not hit(title) or not real_news(title, src) or norm(title) in seen_q:
            continue
        seen_q.add(norm(title))
        days = (today - it["date"].astimezone(KST).date()).days
        if RECENT_DAYS < days <= RECENT_DAYS + QUIET_DAYS:
            quiet += 1
    if len(items) >= CAP:
        return [], quiet, len(items)          # 늘 뉴스가 많은 종목: 평소 대비 급증을 잴 수 없어 제외
    time.sleep(2.5)
    recent, seen_r = [], set()
    for title, it, src in _search(name, now - timedelta(days=RECENT_DAYS + 1)):
        if not it["date"] or not hit(title) or not real_news(title, src) or norm(title) in seen_r:
            continue
        seen_r.add(norm(title))
        days = (today - it["date"].astimezone(KST).date()).days
        if 0 <= days <= RECENT_DAYS:
            recent.append({"title": title[:200], "url": it["link"], "source": src or "뉴스", "days": days,
                           "date": it["date"].astimezone(KST).strftime("%m-%d %H:%M")})
    return recent, quiet, len(items)


def main():
    now = datetime.now(timezone.utc)
    sec = load_json("sectors.json", {})
    old = load_json("newsflash.json", {})
    top = sec.get("top", [])
    sectors = [s["sym"] for s in top]
    last = old.get("scannedAt")
    fresh = last and (now - datetime.strptime(last, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)) < timedelta(hours=RESCAN_H)
    if fresh and old.get("sectors") == sectors and old.get("v") == 8:
        print("최근 검사 결과가 있어 건너뜁니다(1시간마다).")
        return

    # 상위 3개 섹터 먼저, 나머지 섹터 뒤에(같은 종목은 한 번만 검사)
    order = sectors + [sym for sym, _, _ in SECTORS if sym not in sectors]
    by = {sym: (name, subs_) for sym, name, subs_ in SECTORS}
    subs = [(sym, by[sym][0], x, xn) for sym in order if sym in by for x, xn in by[sym][1]]
    sub_names = {x: f"{sn} › {xn}" for _, sn, x, xn in subs}
    try:
        spy = history("SPY")
    except Exception as e:
        print("S&P 500 시세 실패:", e)
        spy = None
    spy_d = {d: (c, v) for d, c, v in spy} if spy else {}
    if not spy_d and old.get("subs"):
        print("S&P 500 시세를 못 받아 기존 결과를 유지합니다.")
        return

    def flow(tk):
        """(수급 배수, 5일 S&P 대비 초과수익%)"""
        rows = [r for r in history(tk) if r[0] in spy_d]
        if len(rows) < 70:
            return None
        dv = [c * v for _, c, v in rows]
        sdv = [spy_d[d][0] * spy_d[d][1] for d, _, _ in rows]
        x = (med(dv[-3:]) / med(dv[-63:-3])) / (med(sdv[-3:]) / med(sdv[-63:-3]))
        ret = rows[-1][1] / rows[-6][1] - 1
        sret = spy_d[rows[-1][0]][0] / spy_d[rows[-6][0]][0] - 1
        return round(x, 2), round((ret - sret) * 100, 2)

    def score(nx, fx, ex):
        s_news = 40 * min(max(nx - 1, 0) / 3, 1)          # 평소의 4배면 만점
        s_flow = 40 * min(max(fx - 1, 0) / 1.5, 1)        # 시장 대비 2.5배면 만점
        s_room = 20 * (1 - min(max(ex, 0) / 10, 1))       # 5일 초과수익 0% 이하 만점, +10% 이상 0점
        if ex < -10:
            s_room = 5                                     # 크게 빠지는 중이면(매도세) 낮게
        return round(s_news + s_flow + s_room, 1)

    cache, fcache, out, fails, pfails = {}, {}, {}, 0, 0
    skipped_bad = []
    for ssym, sname, xsym, xname in subs:
        hits = []
        for tk, name in MEMBERS.get(xsym, []):
            if tk not in fcache:
                fcache[tk] = None
                for attempt in range(2):                  # 일시적 오류면 한 번 더
                    try:
                        fcache[tk] = flow(tk) if spy else None
                        break
                    except Exception as e:
                        if attempt:
                            pfails += 1
                            print(f"  {tk} 시세 실패: {e}")
                        time.sleep(3)
                time.sleep(0.4)
                f0 = fcache[tk]
                if f0 and f0[0] >= FLOW_MIN_X:               # 돈이 몰린 종목만 뉴스 검색
                    try:
                        cache[tk] = scan_ticker(tk, name, now)
                    except Exception as e:
                        fails += 1
                        cache[tk] = None
                        print(f"  {tk} 뉴스 실패: {e}")
                    time.sleep(2.5)
                else:
                    cache[tk] = ([], 0, 0) if f0 else None
            r, f = cache[tk], fcache.get(tk)
            if not r or not f or not r[0]:
                continue
            recent, quiet, _ = r
            news_x = (len(recent) / RECENT_DAYS) / (max(quiet, 1) / QUIET_DAYS)
            flow_x, ex5 = f
            if news_x < NEWS_MIN_X or flow_x < FLOW_MIN_X or len(recent) < RECENT_MIN:
                continue
            # 악재로 뉴스·거래가 몰린 종목은 제외
            good, bad, mixed = news_tone([x["title"] for x in recent])
            if (bad and bad >= good) or (bad and ex5 < 0) or ex5 < -8:     # 악재가 호재 이상이면 제외
                skipped_bad.append((tk, good, bad, ex5, recent[0]["title"][:70]))
                continue
            by_day = [sum(1 for x in recent if x["days"] == k) for k in range(RECENT_DAYS + 1)]
            first = min(k for k in range(RECENT_DAYS + 1) if by_day[k] == max(by_day))   # 기사가 가장 많이 나온 날(같으면 최근)
            hits.append({"t": tk, "name": name, "days": first, "byDay": by_day, "quiet": quiet, "recentN": len(recent),
                         "good": good, "bad": bad,
                         "newsX": round(news_x, 1), "flowX": flow_x, "ex5": ex5,
                         "score": score(news_x, flow_x, ex5),
                         "news": sorted(recent, key=lambda x: x["days"])[:3]})
        hits.sort(key=lambda h: -h["score"])
        out[xsym] = hits
        found = ", ".join("%s(%s점, %d일 전)" % (h["t"], h["score"], h["days"]) for h in hits) or "없음"
        print(f"  {sname} › {xname}({xsym}): {found}")

    # 시세를 절반 넘게 못 받았으면(야후 차단 등) 빈 결과로 덮어쓰지 않음
    if fcache and pfails > len(fcache) * 0.5 and old.get("subs"):
        print(f"시세 실패 {pfails}/{len(fcache)}개 — 기존 결과를 유지합니다.")
        return
    searched = sum(1 for tk in cache if fcache.get(tk) and fcache[tk][0] >= FLOW_MIN_X)
    if searched and fails > searched * 0.5 and old:
        print("절반 넘게 실패해 기존 결과를 유지합니다.")
        return
    for x in skipped_bad:
        print("  악재로 제외:", x)
    with open("newsflash.json", "w", encoding="utf-8") as f:
        stats = {tk: ([len(r[0]), r[1], r[2]] + list(fcache.get(tk) or []) if r else None) for tk, r in cache.items()}   # [최근3일, 그전2달, 전체, 수급배수, 5일초과] 진단용
        json.dump({"scannedAt": now.strftime("%Y-%m-%d %H:%M UTC"), "sectors": sectors, "stats": stats, "subNames": sub_names,
                   "skippedBad": [{"t": t, "good": g, "bad": b, "ex5": e, "title": ti} for t, g, b, e, ti in skipped_bad], "v": 8,
                   "rule": {"recentDays": RECENT_DAYS, "quietDays": QUIET_DAYS, "newsMinX": NEWS_MIN_X, "flowMinX": FLOW_MIN_X, "recentMin": RECENT_MIN},
                   "subs": out}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"검사 종목 {len(cache)}개, 해당 {sum(len(v) for v in out.values())}건 — newsflash.json 저장")


if __name__ == "__main__":
    main()
