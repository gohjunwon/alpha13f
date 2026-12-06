"""투자자별 '공시 전·후 경제 발언'과 '본인 SNS 게시물'을 AI 없이 모아 social.json에 저장합니다.

수집 경로(모두 무료·키 없음, 정식 공개 경로만 사용, 실패해도 다른 경로는 계속 진행)
  1) 구글 뉴스 RSS  : 투자자 이름으로 검색 → 발언형 제목(says, warns, 인용부호 등)만 남김
                      13F 분기 시작~공시일(공시 전), 공시일~오늘(공시 후) 두 구간을 따로 검색
  2) SNS 게시 보도  : '본인이 X·인스타그램 등에 올린 글'을 다룬 기사를 따로 검색
                      (X·인스타그램은 로그인 없는 자동 수집을 막고 있어 직접 긁어 오지 않습니다)
  3) 본인 뉴스레터   : 공개 RSS가 있는 경우(예: 마이클 버리 Substack) 그대로 읽음

경제 관련 판별은 키워드 사전(금리·인플레이션·관세·AI 등)과 보유 종목 티커/회사명으로만 합니다.
이전 실행분을 계속 쌓아 두므로 시간이 지날수록 공시 전·후 기록이 촘촘해집니다.
"""
import hashlib
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

KEEP_DAYS = 400        # 이보다 오래된 항목은 버림
MAX_PER_INVESTOR = 220
UA = "Alpha13F-feed-reader/1.0 (+https://github.com/gohjunwon/alpha13f)"

# 이름만으로는 다른 사람과 헷갈리는 투자자는 검색어를 보강합니다.
NEWS_QUERY = {
    "li_lu": '"Li Lu" Himalaya',
    "simons": '"Jim Simons" Renaissance',
    "griffin": '"Ken Griffin"',
    "singer": '"Paul Singer" Elliott',
    "coleman": '"Chase Coleman"',
    "laffont": '"Philippe Laffont"',
    "wood": '"Cathie Wood"',
}

# 본인 SNS 채널(확실한 계정만) — 화면에 바로가기 링크로 보여 주고, 공개 RSS가 있으면 읽습니다.
SOCIAL = {
    "ackman": {"x": "BillAckman"},
    "wood": {"x": "CathieDWood"},
    "dalio": {"x": "RayDalio", "instagram": "raydalio"},
    "burry": {"x": "michaeljburry", "substack": "https://michaeljburry.substack.com/feed"},
    "icahn": {"x": "Carl_C_Icahn"},
    "loeb": {"x": "DanielSLoeb1"},
}

# 영어 키워드 → 한국어 태그 (경제 관련 판별 + 화면 표시용)
ECON_TAGS = [
    (r"inflation|cpi|prices?\b", "인플레이션"),
    (r"\bfed\b|federal reserve|powell|rate cuts?|rate hikes?|interest rates?|\brates\b", "금리·연준"),
    (r"recession|slowdown|downturn|hard landing|soft landing", "경기침체"),
    (r"econom(y|ic|ics)|\bgdp\b|growth", "경기"),
    (r"tariffs?|trade war|trade deal|protectionis", "관세·무역"),
    (r"\bdebt\b|deficits?|treasur(y|ies)|\bbonds?\b|yields?|fiscal", "국채·재정"),
    (r"\bdollar\b|currenc(y|ies)|\byen\b|\byuan\b", "달러·환율"),
    (r"\bai\b|artificial intelligence|nvidia|chips?|semiconductor|data cent", "AI·반도체"),
    (r"bubble|crash|correction|sell-?off|overvalued|valuations?|froth", "거품·하락 경고"),
    (r"undervalued|cheap|bargain|discount", "저평가"),
    (r"stocks?|equit(y|ies)|s&p|nasdaq|\bdow\b|market", "주식시장"),
    (r"\bbuy(s|ing)?\b|bought|stake|position|\bsells?\b|sold|selling|portfolio|bet(s|ting)?\b|short(s|ing)?\b", "매매·포지션"),
    (r"\boil\b|crude|energy|\bgas\b", "에너지"),
    (r"\bgold\b|bitcoin|crypto", "금·코인"),
    (r"housing|mortgage|real estate", "부동산"),
    (r"\bbanks?\b|credit|lending|private credit", "은행·신용"),
    (r"china|chinese|japan|europe|emerging", "해외경제"),
    (r"\bjobs?\b|unemployment|labor|payroll|layoffs?", "고용"),
    (r"earnings|profits?|revenue|buybacks?|dividends?", "실적·배당"),
]
ECON_RE = [(re.compile(p, re.I), t) for p, t in ECON_TAGS]

SPEECH_RE = re.compile(
    r"\b(says?|said|warns?|warned|warning|sees|saw|thinks?|predicts?|predicted|believes?|calls?|called|urges?|"
    r"slams?|argues?|blasts?|praises?|touts?|explains?|reveals?|told|tells|interview|letter|memo|op-ed|podcast|"
    r"speech|remarks?|comments?|weighs in|on x|tweets?|tweeted|posts?|posted|according to|bets?|expects?|"
    r"fears?|worries|worried|cautions?|forecasts?|outlook|views?|thoughts|advice|lesson|explains)\b"
    r"|[“”\"‘]|^[^:]{3,40}:", re.I)
SNS_MENTION_RE = re.compile(r"\b(on x|tweet(s|ed)?|x post|posted|instagram|linkedin|substack|social media|on twitter)\b", re.I)

GENERIC_NAME_WORDS = {"bank", "class", "inc", "corp", "american", "general", "united", "first", "capital", "group",
                      "holdings", "global", "energy", "international", "national", "the", "new", "financial",
                      "technologies", "systems", "company", "trust", "fund", "ishares", "spdr", "invesco", "vanguard",
                      "select", "series", "health", "street", "communications", "industries", "partners", "royalty"}


def http_get(url, headers=None, timeout=20):
    """요청이 너무 잦다(429)는 답이 오면 잠시 쉬었다가 한 번만 다시 요청합니다."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                time.sleep(30)
                continue
            raise


def parse_date(s):
    try:
        d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc)
    except Exception:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
        except Exception:
            return None


def clean_text(s):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def econ_tags(text):
    return [t for rx, t in ECON_RE if rx.search(text)]


def ticker_matchers(inv):
    out = []
    for h in inv.get("holdings", []):
        t = (h.get("ticker") or "").upper()
        pats = []
        if t and re.fullmatch(r"[A-Z.]{2,6}", t):
            pats.append(r"\$" + re.escape(t) + r"\b")
            if len(t) >= 3:
                pats.append(r"(?<![A-Za-z])" + re.escape(t) + r"(?![A-Za-z])")
        words = re.findall(r"[A-Za-z][A-Za-z&'-]+", h.get("name") or "")
        if words and len(words[0]) >= 4 and words[0].lower() not in GENERIC_NAME_WORDS:
            pats.append(r"(?i:\b" + re.escape(words[0]) + r"\b)")
        if pats:
            out.append((t, re.compile("|".join(pats))))
    return out


def match_tickers(text, matchers):
    found = []
    for t, rx in matchers:
        try:
            if rx.search(text):
                found.append(t)
        except Exception:
            pass
    return found[:6]


def make_item(inv_id, kind, kind_label, title, url, source, dt, matchers, extra_text=""):
    text = f"{title} {extra_text}"
    return {
        "id": hashlib.md5((inv_id + "|" + (url or title)).encode()).hexdigest()[:14],
        "date": dt.strftime("%Y-%m-%d"),
        "ts": int(dt.timestamp()),
        "kind": kind,              # news | x | substack | instagram
        "kindLabel": kind_label,
        "title": title[:400],
        "url": url,
        "source": source,
        "tags": econ_tags(text),
        "tickers": match_tickers(text, matchers),
    }


# ---------- 1) 구글 뉴스 ----------
SNS_QUERY = '(tweet OR tweeted OR "on X" OR "X post" OR "posted on" OR Instagram OR LinkedIn OR Substack)'


def google_news(inv, after, before, matchers, sns=False):
    q = NEWS_QUERY.get(inv["id"], f'"{inv["enName"]}"')
    if sns:
        q = f"{q} {SNS_QUERY}"
    q = f"{q} after:{after:%Y-%m-%d} before:{before:%Y-%m-%d}"
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    root = ET.fromstring(http_get(url))
    last = inv["enName"].split()[-1].lower()
    items = []
    for it in root.iter("item"):
        title = clean_text(it.findtext("title"))
        src_el = it.find("source")
        source = clean_text(src_el.text) if src_el is not None and src_el.text else ""
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].strip()
        dt = parse_date(it.findtext("pubDate") or "")
        if not title or not dt:
            continue
        if last not in title.lower():          # 제목에 본인 이름(성)이 있어야 '본인 발언' 가능성이 높음
            continue
        is_sns = bool(SNS_MENTION_RE.search(title))
        if sns and not is_sns:
            continue
        if not (SPEECH_RE.search(title) or is_sns):
            continue
        item = make_item(inv["id"], "news", "SNS 언급 기사" if is_sns else "발언 기사",
                         title, it.findtext("link"), source, dt, matchers)
        if not item["tags"] and not item["tickers"]:
            continue                            # 경제와 무관한 기사(사생활·정치 등)는 제외
        items.append(item)
    return items


# ---------- 2) 본인 뉴스레터(공개 RSS) ----------
def fetch_rss(url):
    root = ET.fromstring(http_get(url))
    out = []
    for it in root.iter("item"):
        dt = parse_date(it.findtext("pubDate") or "")
        if dt:
            out.append((dt, clean_text(it.findtext("title")), clean_text(it.findtext("description"))[:400],
                        it.findtext("link")))
    return out


def main():
    data = json.load(open("data.json", encoding="utf-8"))
    try:
        old = json.load(open("social.json", encoding="utf-8"))
    except Exception:
        old = {}
    old_items = old.get("items", {})
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=KEEP_DAYS)
    out_items, channels = {}, {}

    for inv in data.get("investors", []):
        iid = inv["id"]
        matchers = ticker_matchers(inv)
        new = []
        chan = []
        print(f"[{inv['enName']}]")

        # 공시 전 = 보고 분기 시작(보고 기준일-92일) ~ 공시일, 공시 후 = 공시일 ~ 오늘
        try:
            period = datetime.strptime(inv["reportPeriod"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            filed = datetime.strptime(inv["filingDate"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except Exception:
            filed = now - timedelta(days=45)
            period = filed - timedelta(days=45)
        windows = [(period - timedelta(days=92), filed + timedelta(days=1)), (filed, now + timedelta(days=1))]
        news_ok = False
        for a, b in windows:
            try:
                got = google_news(inv, a, b, matchers)
                new += got
                news_ok = True
                print(f"  뉴스 {a:%m-%d}~{b:%m-%d}: {len(got)}건")
            except Exception as e:
                print(f"  뉴스 실패: {e}")
            time.sleep(3)
        try:
            got = google_news(inv, windows[0][0], windows[1][1], matchers, sns=True)
            new += got
            print(f"  SNS 게시 보도: {len(got)}건")
        except Exception as e:
            print(f"  SNS 게시 보도 실패: {e}")
        time.sleep(3)
        chan.append({"kind": "news", "label": "구글 뉴스", "ok": news_ok})

        soc = SOCIAL.get(iid, {})
        if soc.get("x"):
            chan.append({"kind": "x", "label": f"X @{soc['x']}", "url": f"https://x.com/{soc['x']}", "ok": None})
        if soc.get("instagram"):
            u = soc["instagram"]
            chan.append({"kind": "instagram", "label": f"Instagram @{u}", "url": f"https://www.instagram.com/{u}/", "ok": None})
        if soc.get("substack"):
            try:
                posts = fetch_rss(soc["substack"])
                for dt, title, desc, link in posts:
                    new.append(make_item(iid, "substack", "본인 뉴스레터", title, link, "Substack", dt, matchers, desc))
                ok = True
                print(f"  Substack: {len(posts)}건")
            except Exception as e:
                ok = False
                print(f"  Substack 실패: {e}")
            chan.append({"kind": "substack", "label": "Substack 뉴스레터", "url": soc["substack"].replace("/feed", ""), "ok": ok})

        # 이전 실행분과 합치기(같은 항목은 새 것으로), 오래된 것 제거
        merged = {i["id"]: i for i in old_items.get(iid, [])}
        for i in new:
            merged[i["id"]] = i
        # 같은 제목(여러 언론사 중복 보도)은 하나만
        seen, final = set(), []
        for i in sorted(merged.values(), key=lambda x: -x["ts"]):
            key = re.sub(r"\W+", "", i["title"].lower())[:80]
            if i["ts"] < cutoff.timestamp() or key in seen:
                continue
            seen.add(key)
            final.append(i)
        out_items[iid] = final[:MAX_PER_INVESTOR]
        channels[iid] = chan

    # 이번에 하나도 못 받은 경우(네트워크 장애 등) 기존 파일을 보존
    if not any(c["ok"] is True for cs in channels.values() for c in cs) and old_items:
        print("모든 경로가 실패해 기존 social.json을 그대로 둡니다.")
        return

    result = {
        "lastUpdated": now.strftime("%Y-%m-%d %H:%M UTC"),
        "items": out_items,
        "channels": channels,
    }
    with open("social.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    print("저장 완료:", sum(len(v) for v in out_items.values()), "건")


if __name__ == "__main__":
    sys.exit(main())
