"""TOP 10 투자자의 투자 견해(발언·인터뷰·유튜브·팟캐스트·본인 SNS/뉴스레터)를 AI 없이 최대한 모읍니다.

저장: social.json(요약·상태) + social/<투자자id>.json(항목 목록). 화면은 고른 투자자 파일만 받습니다.

수집 경로 — 모두 무료·공개 경로, 실패해도 다른 경로는 계속 진행
  1) 구글 뉴스 RSS   : ① 이름 ② 이름+인터뷰/팟캐스트/서한 ③ 이름+SNS 게시 — 세 가지 검색
  2) 빙 뉴스 RSS     : 같은 이름 검색으로 구글이 놓친 기사 보충(최근분)
  4) 애플 팟캐스트   : 공개 검색 API로 투자자가 나온 팟캐스트 에피소드
  5) 유튜브          : 주요 경제 채널의 공개 RSS에서 투자자 이름이 든 영상
                       + (선택) GitHub 비밀값 YOUTUBE_API_KEY가 있으면 YouTube 공식 검색으로 과거 인터뷰까지
  6) 본인 뉴스레터   : 공개 RSS(마이클 버리 Substack 등)

실행 방식
  - 매번(매시간): 최근 5주 뉴스·빙·유튜브 채널 RSS
  - 깊은 수집(약 6시간마다, 5명씩 차례로): 최근 8개 분기 구간별 과거 뉴스, 팟캐스트, 유튜브 검색
  - python fetch_social.py --deep-all : 전체 투자자 깊은 수집(처음 채우기용)
경제 관련 판별은 키워드 사전과 보유 종목 티커/회사명으로만 합니다. 이전 실행분은 계속 쌓입니다.
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import dedup

KEEP_DAYS = 800          # 약 2년(13F 8개 분기) 보관
MAX_PER_INVESTOR = 700
DEEP_BATCH = 5           # 깊은 수집 1회에 처리할 투자자 수
DEEP_EVERY_H = 5.5
UA = "Alpha13F-feed-reader/1.0 (+https://github.com/gohjunwon/alpha13f)"
YT_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()

# 투자자 이름 판별(제목·설명에 이 이름이 있어야 본인 견해로 인정). 흔한 성은 성+이름으로만.
NAME_RX = {
    "buffett": r"\bBuffett", "dalio": r"\bDalio\b", "ackman": r"\bAckman\b", "burry": r"\bBurry\b",
    "druckenmiller": r"\bDruckenmiller\b", "wood": r"\bCathie\s+Wood\b|\bCathie\b",
    "griffin": r"\bKen(neth)?\s+Griffin\b", "simons": r"\bJim\s+Simons\b|\bJames\s+Simons\b",
    "tepper": r"\bTepper\b", "coleman": r"\bChase\s+Coleman\b", "loeb": r"\bDan(iel)?\s+Loeb\b",
    "icahn": r"\bIcahn\b", "klarman": r"\bKlarman\b", "marks": r"\bHoward\s+Marks\b",
    "li_lu": r"\bLi\s+Lu\b", "pabrai": r"\bPabrai\b", "greenblatt": r"\bGreenblatt\b",
    "singer": r"\bPaul\s+Singer\b", "einhorn": r"\bEinhorn\b", "laffont": r"\bLaffont\b",
}
# 검색어(따옴표 이름). 동명이인이 많은 경우 회사명을 덧붙임
NEWS_QUERY = {
    "li_lu": '"Li Lu" Himalaya', "simons": '"Jim Simons"', "griffin": '"Ken Griffin"',
    "singer": '"Paul Singer"', "coleman": '"Chase Coleman"', "wood": '"Cathie Wood"',
    "loeb": '"Dan Loeb"', "marks": '"Howard Marks"',
}

# 본인 SNS 채널(확실한 계정만) — 화면 바로가기 + 공개 RSS가 있으면 읽음
SOCIAL = {
    "ackman": {"x": "BillAckman"},
    "wood": {"x": "CathieDWood"},
    "dalio": {"x": "RayDalio", "instagram": "raydalio"},
    "burry": {"x": "michaeljburry", "substack": "https://michaeljburry.substack.com/feed"},
    "icahn": {"x": "Carl_C_Icahn"},
    "loeb": {"x": "DanielSLoeb1"},
}

# 인터뷰가 자주 올라오는 유튜브 채널(공개 RSS). 실행 기록에 채널 이름이 찍히니 틀린 ID는 거기서 확인
YT_CHANNELS = {
    "UCrp_UI8XtuYfpiqluWLD7Lw": "CNBC Television",
    "UCvJJ_dzjViJCoLf5uKUTwoA": "CNBC",
    "UCIALMKvObZNtJ6AmdCLP7Lg": "Bloomberg Television",
    "UCUMZ7gohGI9HcU9VNsr2FJQ": "Bloomberg Originals",
    "UCEAZeUIeJs0IjQiqTCdVSIg": "Yahoo Finance",
    "UCCXoCcu9Rp7NPbTzIvogpZg": "Fox Business",
    "UCK7tptUDHh-RYDsdxO1-5QQ": "Wall Street Journal",
    "UCoUxsWakJucWg46KW5RsvPw": "Financial Times",
    "UCqvaXJ1K3HheTPNjH-KpwXQ": "Principles by Ray Dalio",
    "UCK-zlnUfoDHzUwXcbddtnkg": "ARK Invest",
}

ECON_TAGS = [
    (r"inflation|\bcpi\b|prices?\b", "인플레이션"),
    (r"\bfed\b|federal reserve|powell|warsh|rate cuts?|rate hikes?|interest rates?|\brates\b", "금리·연준"),
    (r"recession|slowdown|downturn|hard landing|soft landing", "경기침체"),
    (r"econom(y|ic|ics)|\bgdp\b|growth", "경기"),
    (r"tariffs?|trade war|trade deal|protectionis", "관세·무역"),
    (r"\bdebt\b|deficits?|treasur(y|ies)|\bbonds?\b|yields?|fiscal", "국채·재정"),
    (r"\bdollar\b|currenc(y|ies)|\byen\b|\byuan\b", "달러·환율"),
    (r"\bai\b|artificial intelligence|nvidia|chips?|semiconductor|data cent", "AI·반도체"),
    (r"bubble|crash|correction|sell-?off|overvalued|valuations?|froth", "거품·하락 경고"),
    (r"undervalued|cheap|bargain|discount", "저평가"),
    (r"stocks?|equit(y|ies)|s&p|nasdaq|\bdow\b|market|invest", "주식·투자"),
    (r"\bbuy(s|ing)?\b|bought|stake|position|\bsells?\b|sold|selling|portfolio|bet(s|ting)?\b|short(s|ing)?\b|13f|holdings?", "매매·포지션"),
    (r"\boil\b|crude|energy|\bgas\b", "에너지"),
    (r"\bgold\b|bitcoin|crypto|stablecoins?|ethereum", "금·코인"),
    (r"housing|mortgage|real estate", "부동산"),
    (r"\bbanks?\b|credit|lending", "은행·신용"),
    (r"china|chinese|japan|europe|emerging", "해외경제"),
    (r"\bjobs?\b|unemployment|labor|payroll|layoffs?", "고용"),
    (r"earnings|profits?|revenue|buybacks?|dividends?", "실적·배당"),
]
ECON_RE = [(re.compile(p, re.I), t) for p, t in ECON_TAGS]

SPEECH_RE = re.compile(
    r"\b(says?|said|warns?|warned|warning|sees|saw|thinks?|predicts?|predicted|believes?|calls?|called|urges?|"
    r"slams?|argues?|blasts?|praises?|touts?|explains?|reveals?|told|tells|interview|letter|memo|op-ed|podcast|"
    r"speech|remarks?|comments?|weighs in|on x|tweets?|tweeted|posts?|posted|according to|bets?|expects?|"
    r"fears?|worries|worried|cautions?|forecasts?|outlook|views?|thoughts|advice|lessons?|wisdom|rules?|"
    r"strategy|playbook|favorite|prefers?|likes?|loves?|hates?|bullish|bearish|optimistic|pessimistic)\b"
    r"|[“”\"‘]", re.I)
# 본인 말을 옮긴 기사로 볼 수 있는 강한 표현
STRONG_SPEECH_RE = re.compile(
    r"\b(says?|said|warns?|warned|warning|predicts?|predicted|believes?|told|tells|calls?|called|urges?|argues?|"
    r"explains?|reveals?|sees|thinks?|expects?|cautions?|forecasts?|slams?|blasts?|praises?|recalls?|admits?|"
    r"remarks?|comments?|weighs in|quips?|insists?|according to)\b|[“”\"‘]", re.I)
TRADE_RE = re.compile(
    r"\b(just bought|bought|buys|buying|sold|sells|selling|dumps?|dumped|adds?|added|trims?|trimmed|stakes?|"
    r"portfolio|13f|holdings?|owns|betting|bets? big|exits?|slashes|loads up|piles? into)\b", re.I)
NON_EN_RE = re.compile(r"\b(het|deze|voor|aandelen|dumpt|und|mit|der|das|aktien|pour|avec|sur|les|para|con|los|las|della|nel|og|och)\b", re.I)
SUMMARY_RE = re.compile(r"\b(summary|audiobook|book review|animated|explained in \d+|documentary)\b", re.I)
INTERVIEW_RE = re.compile(
    r"\b(interview|interviewed|podcast|conversation|sits? down|sat down|in his own words|in her own words|"
    r"keynote|conference|summit|forum|fireside|panel|q&a|speaks|speaking|annual meeting|"
    r"shareholder letter|annual letter|investor letter|memo|testimony|lecture|commencement)\b", re.I)
SNS_MENTION_RE = re.compile(r"\b(post(?!-)|on x|tweet(s|ed)?|x post|posted|instagram|linkedin|substack|social media|on twitter)\b", re.I)
SNS_QUERY = '(tweet OR tweeted OR "on X" OR "X post" OR "posted on" OR Instagram OR LinkedIn OR Substack)'
INTERVIEW_QUERY = '(interview OR podcast OR "sat down" OR conversation OR conference OR letter OR memo OR CNBC OR Bloomberg)'

GENERIC_NAME_WORDS = {"bank", "class", "inc", "corp", "american", "general", "united", "first", "capital", "group",
                      "holdings", "global", "energy", "international", "national", "the", "new", "financial",
                      "technologies", "systems", "company", "trust", "fund", "ishares", "spdr", "invesco", "vanguard",
                      "select", "series", "health", "street", "communications", "industries", "partners", "royalty"}

STATS = {}
LABEL_PRIO = {"인터뷰": 5, "SNS 언급 기사": 4, "본인 뉴스레터": 4, "유튜브 영상": 3, "팟캐스트": 3, "발언 기사": 2, "매매 분석 기사": 1}


def stat(src, n=0, fail=False):
    s = STATS.setdefault(src, {"req": 0, "ok": 0, "fail": 0, "items": 0})
    s["req"] += 1
    s["fail" if fail else "ok"] += 1
    s["items"] += n


def http_get(url, headers=None, timeout=25):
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
    s = (s or "").strip()
    try:
        d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc)
    except Exception:
        pass
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except Exception:
            pass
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


def orig_year(title, dt):
    """'(2016)', 'Vintage 1994'처럼 제목에 옛 연도가 있으면 재공개된 과거 발언으로 표시"""
    ys = [int(y) for y in re.findall(r"(?<!\d)(19[7-9]\d|20[0-2]\d)(?!\d)", title)]
    ys = [y for y in ys if y < dt.year - 1]
    return {"origYear": min(ys)} if ys else {}


class Ctx:
    def __init__(self, inv):
        self.inv = inv
        self.id = inv["id"]
        self.name_rx = re.compile(NAME_RX.get(inv["id"], re.escape(inv["enName"].split()[-1])), re.I)
        self.matchers = ticker_matchers(inv)
        self.query = NEWS_QUERY.get(inv["id"], f'"{inv["enName"]}"')
        m = re.match(r'"[^"]+"', self.query)
        self.phrase = m.group(0) if m else f'"{inv["enName"]}"'      # 따옴표 이름만
        self.items = []

    def tickers(self, text):
        return [t for t, rx in self.matchers if rx.search(text)][:6]

    def add(self, kind, label, title, url, source, dt, extra=""):
        if not title or not dt:
            return False
        text = f"{title} {extra}"
        if kind in ("youtube", "podcast") and SUMMARY_RE.search(title):
            return False
        self.items.append({
            "id": hashlib.md5((self.id + "|" + (url or title)).encode()).hexdigest()[:14],
            "date": dt.strftime("%Y-%m-%d"),
            "ts": int(dt.timestamp()),
            "kind": kind,              # news | youtube | podcast | substack
            "kindLabel": label,
            "title": title[:300],
            "url": url,
            "source": (source or "")[:60],
            "tags": econ_tags(text),
            "tickers": self.tickers(text),
            **orig_year(title, dt),
        })
        return True

    def judge_news(self, title, sns_mode=False):
        """기사 제목 → (넣을지, 표시 라벨)"""
        if not self.name_rx.search(title):
            return False, ""
        is_sns = bool(SNS_MENTION_RE.search(title))
        is_iv = bool(INTERVIEW_RE.search(title))
        m = re.match(r"^([^:]{3,60}):", title)
        # 'Billionaire Stanley Druckenmiller: ...'처럼 콜론 앞이 (수식어+)이름뿐일 때만 본인 말로 봄
        name_colon = bool(m and self.name_rx.search(m.group(1))
                          and len(self.name_rx.sub(" ", m.group(1)).split()) <= 3)
        strong = bool(STRONG_SPEECH_RE.search(title)) or name_colon
        if sns_mode and not is_sns:
            return False, ""
        if not (econ_tags(title) or self.tickers(title) or is_iv):
            return False, ""          # 경제와 무관(사생활·정치 등)
        if is_iv:
            return True, "인터뷰"
        if is_sns:
            return True, "SNS 언급 기사"
        if strong:
            return True, "발언 기사"
        if TRADE_RE.search(title):
            return True, "매매 분석 기사"   # 본인 발언이 아니라 13F 매매를 분석한 기사
        if SPEECH_RE.search(title):
            return True, "발언 기사"
        return False, ""


def rss_items(raw):
    root = ET.fromstring(raw)
    for it in root.iter("item"):
        src = it.find("source")
        yield {
            "title": clean_text(it.findtext("title")),
            "link": (it.findtext("link") or "").strip(),
            "date": parse_date(it.findtext("pubDate")),
            "source": clean_text(src.text) if src is not None and src.text else "",
            "desc": clean_text(it.findtext("description"))[:500],
        }


# ---------- 1) 구글 뉴스 ----------
def google_news(c, after, before, variant="plain"):
    q = c.query
    if variant == "interview":
        q = f"{q} {INTERVIEW_QUERY}"
    elif variant == "sns":
        q = f"{q} {SNS_QUERY}"
    q = f"{q} after:{after:%Y-%m-%d} before:{before:%Y-%m-%d}"
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    n = 0
    try:
        for it in rss_items(http_get(url)):
            title, source = it["title"], it["source"]
            if source and title.endswith(" - " + source):
                title = title[: -len(source) - 3].strip()
            ok, label = c.judge_news(title, sns_mode=(variant == "sns"))
            if ok and c.add("news", label, title, it["link"], source or "뉴스", it["date"]):
                n += 1
        stat("구글 뉴스", n)
    except Exception as e:
        stat("구글 뉴스", fail=True)
        print(f"    구글 뉴스 실패({variant} {after:%y-%m}): {e}")
    time.sleep(3)
    return n


# ---------- 2) 빙 뉴스 ----------
def bing_news(c, extra=""):
    url = "https://www.bing.com/news/search?" + urllib.parse.urlencode({"q": f"{c.query} {extra}".strip(), "format": "rss", "count": "100"})
    n = 0
    try:
        raw = http_get(url)
        if b"<rss" not in raw[:2000]:
            raise ValueError("RSS가 아닌 응답")
        for it in rss_items(raw):
            link = it["link"]
            m = re.search(r"[?&]url=([^&]+)", link)
            if m:
                link = urllib.parse.unquote(m.group(1))
            ok, label = c.judge_news(it["title"])
            src = urllib.parse.urlparse(link).netloc.replace("www.", "") or "Bing"
            if ok and c.add("news", label, it["title"], link, src, it["date"]):
                n += 1
        stat("빙 뉴스", n)
    except Exception as e:
        stat("빙 뉴스", fail=True)
        print(f"    빙 뉴스 실패: {e}")
    time.sleep(2)
    return n


# ---------- 3) GDELT ----------
def gdelt(c):
    url = "https://api.gdeltproject.org/api/v2/doc/doc?" + urllib.parse.urlencode({
        "query": f"{c.phrase} sourcelang:english", "mode": "artlist", "format": "json",
        "maxrecords": "250", "timespan": "3months", "sort": "datedesc"})
    n = 0
    try:
        raw = http_get(url).decode("utf-8", "ignore").strip()
        data = json.loads(raw) if raw.startswith("{") else {}
        if not raw.startswith("{"):
            raise ValueError(raw[:120])
        for a in data.get("articles", []):
            title = clean_text(a.get("title"))
            ok, label = c.judge_news(title)
            if ok and c.add("news", label, title, a.get("url"), a.get("domain", "GDELT"), parse_date(a.get("seendate"))):
                n += 1
        stat("GDELT", n)
    except Exception as e:
        stat("GDELT", fail=True)
        print(f"    GDELT 실패: {e}")
    time.sleep(6)       # GDELT는 5초에 1번 이하로 요청해 달라고 안내함
    return n


# ---------- 4) 애플 팟캐스트 ----------
def podcasts(c):
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": c.phrase.strip('"'), "media": "podcast", "entity": "podcastEpisode", "limit": "200", "country": "US"})
    n = 0
    try:
        data = json.loads(http_get(url))
        for r in data.get("results", []):
            title = clean_text(r.get("trackName"))
            desc = clean_text(r.get("description") or r.get("shortDescription") or "")[:600]
            if not c.name_rx.search(title) or SUMMARY_RE.search(title) or NON_EN_RE.search(title):
                continue                  # 본인이 제목에 없는 회차·책 요약·오디오북·영어 외 방송은 제외
            if c.add("podcast", "팟캐스트", title, r.get("trackViewUrl"), r.get("collectionName") or "Podcast",
                     parse_date(r.get("releaseDate")), desc):
                n += 1
        stat("애플 팟캐스트", n)
    except Exception as e:
        stat("애플 팟캐스트", fail=True)
        print(f"    팟캐스트 실패: {e}")
    time.sleep(3)
    return n


# ---------- 5) 유튜브 ----------
def youtube_channel_feeds():
    """채널 RSS(채널마다 최신 15개)를 한 번만 받아 둡니다."""
    vids = []
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
          "media": "http://search.yahoo.com/mrss/"}
    for cid, cname in YT_CHANNELS.items():
        try:
            root = ET.fromstring(http_get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"))
            real = root.findtext("a:title", default=cname, namespaces=ns)
            cnt = 0
            for e in root.findall("a:entry", ns):
                vid = e.findtext("yt:videoId", namespaces=ns)
                desc = e.findtext("media:group/media:description", default="", namespaces=ns) or ""
                vids.append({"title": clean_text(e.findtext("a:title", namespaces=ns)), "desc": clean_text(desc)[:600],
                             "date": parse_date(e.findtext("a:published", namespaces=ns)),
                             "url": f"https://www.youtube.com/watch?v={vid}", "channel": real})
                cnt += 1
            stat("유튜브 채널 RSS", cnt)
            print(f"  유튜브 채널 {cid} = '{real}' {cnt}개")
        except Exception as e:
            stat("유튜브 채널 RSS", fail=True)
            print(f"  유튜브 채널 {cid}({cname}) 실패: {e}")
        time.sleep(1)
    return vids


def youtube_from_feeds(c, vids):
    n = 0
    for v in vids:
        if c.name_rx.search(v["title"]) or c.name_rx.search(v["desc"][:250]):
            if c.add("youtube", "유튜브 영상", v["title"], v["url"], v["channel"], v["date"], v["desc"]):
                n += 1
    return n


def youtube_search(c, after):
    if not YT_KEY:
        return 0
    n = 0
    for q in (f"{c.phrase} interview", c.phrase):
        url = "https://www.googleapis.com/youtube/v3/search?" + urllib.parse.urlencode({
            "part": "snippet", "q": q, "type": "video", "maxResults": "50", "order": "relevance",
            "publishedAfter": after.strftime("%Y-%m-%dT%H:%M:%SZ"), "relevanceLanguage": "en", "key": YT_KEY})
        try:
            data = json.loads(http_get(url))
            for it in data.get("items", []):
                sn = it.get("snippet", {})
                title, desc = clean_text(sn.get("title")), clean_text(sn.get("description"))
                if not c.name_rx.search(title) and not c.name_rx.search(desc[:250]):
                    continue
                vid = it.get("id", {}).get("videoId")
                if c.add("youtube", "유튜브 영상", title, f"https://www.youtube.com/watch?v={vid}",
                         sn.get("channelTitle") or "YouTube", parse_date(sn.get("publishedAt")), desc):
                    n += 1
            stat("유튜브 검색 API", n)
        except Exception as e:
            stat("유튜브 검색 API", fail=True)
            print(f"    유튜브 검색 실패: {e}")
            break
    return n


# ---------- 6) 본인 뉴스레터 ----------
def newsletter(c, url):
    n = 0
    try:
        for it in rss_items(http_get(url)):
            if c.add("substack", "본인 뉴스레터", it["title"], it["link"], "Substack", it["date"], it["desc"]):
                n += 1
        stat("본인 뉴스레터", n)
        return True
    except Exception as e:
        stat("본인 뉴스레터", fail=True)
        print(f"    뉴스레터 실패: {e}")
        return False


def quarter_windows(now, n=8):
    """최근 n개 분기(달력 분기) 구간, 최신순"""
    out = []
    y, q = now.year, (now.month - 1) // 3
    for _ in range(n):
        start = datetime(y, q * 3 + 1, 1, tzinfo=timezone.utc)
        end = datetime(y + (q == 3), ((q + 1) % 4) * 3 + 1, 1, tzinfo=timezone.utc)
        out.append((start, min(end, now + timedelta(days=1))))
        q -= 1
        if q < 0:
            q, y = 3, y - 1
    return out


# ---------- 최근 투자 성향 자동 판정(AI 미사용, 규칙 기반) ----------
BULL_RE = re.compile(r"\b(bullish|optimis\w*|upside|opportunit\w*|cheap|undervalued|bargain|boom\w*|rally|soar\w*|"
                     r"record high|bets? on|betting on|loves?|favou?rite|best|confident|buy(s|ing)?|bought|piles? into|loads? up|"
                     r"adds?|added|long|strong|winners?|golden age|massive)\b", re.I)
BEAR_RE = re.compile(r"\b(bearish|pessimis\w*|warns?|warned|warning|bubble|crash\w*|recession|risks?|risky|danger\w*|"
                     r"overvalued|sells?|sold|selling|dumps?|dumped|shorts?|shorting|fears?|worr\w*|caution\w*|correction|"
                     r"collapse|crisis|trouble|worst|declin\w*|slump\w*|hedg\w*|exits?|trims?|slashes|cuts? stake|froth\w*|"
                     r"mania|reckoning|painful|doom\w*)\b", re.I)


def compute_stance(inv, items, now):
    """최근 90일 발언 키워드 + 최근 13F 매매 흐름으로 한 줄 성향을 만듭니다."""
    since = (now - timedelta(days=90)).timestamp()
    recent = [i for i in items if i["ts"] >= since and i.get("kindLabel") != "매매 분석 기사" and not i.get("origYear")]
    bull = bear = 0
    topic = {}
    for i in recent:
        b, r = len(BULL_RE.findall(i["title"])), len(BEAR_RE.findall(i["title"]))
        if b > r:
            bull += 1
        elif r > b:
            bear += 1
        for t in i.get("tags", []):
            if t not in ("주식·투자", "매매·포지션"):
                topic[t] = topic.get(t, 0) + 1
    n = len(recent)
    score = (bull - bear) / n if n else 0
    gap = abs(bull - bear)       # 근거가 적으면(차이 3건 미만) 낙관·경계로 판정하지 않음
    tone = "낙관" if score >= 0.12 and gap >= 3 else ("경계" if score <= -0.12 and gap >= 3 else "중립")
    if n < 5:
        tone = "판단 보류"
    topics = [t for t, _ in sorted(topic.items(), key=lambda x: -x[1])[:3]]

    # 최근 분기 13F 매매 흐름(비중 합)
    q = None
    for h in inv.get("holdings", []):
        tl = h.get("timeline") or []
        if tl and (q is None or tl[0]["quarter"] > q):
            q = tl[0]["quarter"]
    buys, adds, trims = [], [], []
    for h in inv.get("holdings", []):
        tl = h.get("timeline") or []
        if not tl or tl[0]["quarter"] != q:
            continue
        a, w = tl[0]["action"], h.get("weight") or 0
        (buys if a == "신규 매수" else adds if a == "추가 매수" else trims if a == "비중 축소" else []).append((w, h["ticker"]))
    buy_w = sum(w for w, _ in buys + adds)
    trim_w = sum(w for w, _ in trims)
    flow = "매수 우위" if buy_w > trim_w * 1.3 and buy_w >= 3 else ("축소 우위" if trim_w > buy_w * 1.3 and trim_w >= 3 else "균형")

    table = {
        ("낙관", "매수 우위"): ("🚀 공격적 매수", "emerald"),
        ("중립", "매수 우위"): ("📈 선별적 매수", "emerald"),
        ("판단 보류", "매수 우위"): ("📈 선별적 매수", "emerald"),
        ("경계", "매수 우위"): ("🎯 경계 속 저가 매수", "amber"),
        ("낙관", "균형"): ("🔄 낙관적 교체 매매", "sky"),
        ("중립", "균형"): ("⚖️ 관망·종목 교체", "slate"),
        ("판단 보류", "균형"): ("⚖️ 관망·종목 교체", "slate"),
        ("경계", "균형"): ("🛡️ 방어적 관망", "amber"),
        ("낙관", "축소 우위"): ("💰 낙관 속 차익 실현", "sky"),
        ("중립", "축소 우위"): ("📉 비중 축소", "rose"),
        ("판단 보류", "축소 우위"): ("📉 비중 축소", "rose"),
        ("경계", "축소 우위"): ("🛡️ 방어적 축소", "rose"),
    }
    label, color = table[(tone, flow)]
    top = lambda lst: [t for _, t in sorted(lst, reverse=True)[:3]]
    parts = []
    if topics:
        parts.append(f"최근 발언은 {', '.join(topics)}에 집중")
    if tone in ("낙관", "경계"):
        parts.append(f"톤은 {tone}({bull if tone == '낙관' else bear}/{n}건)")
    if buys or adds:
        parts.append(f"{q} 13F에서 " + ", ".join(filter(None, [
            ("신규 " + "·".join(top(buys))) if buys else "", ("추가 " + "·".join(top(adds))) if adds else ""])) + " 매수")
    if trims:
        parts.append("축소 " + "·".join(top(trims)))
    return {
        "label": label, "color": color, "tone": tone, "flow": flow, "quarter": q,
        "summary": " / ".join(parts) or "판단할 자료가 아직 부족합니다.",
        "evidence": {"items90": n, "bull": bull, "bear": bear, "buyW": round(buy_w, 1), "trimW": round(trim_w, 1)},
        "topics": topics,
    }


ENTITIES = frozenset()


def company_entities(invs):
    """보유 종목의 티커·회사 첫 단어(중복 판정 때 '어느 회사 이야기인지' 구분용)"""
    out = set()
    for inv in invs:
        for h in inv.get("holdings", []):
            t = (h.get("ticker") or "").lower()
            if len(t) >= 3:
                out.add(t)
            w = re.findall(r"[A-Za-z]+", h.get("name") or "")
            if w and len(w[0]) >= 4 and w[0].lower() not in GENERIC_NAME_WORDS:
                out.add(w[0].lower())
    return frozenset(out - dedup.STOP)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def main():
    data = load_json("data.json", {})
    meta = load_json("social.json", {})
    os.makedirs("social", exist_ok=True)
    now = datetime.now(timezone.utc)
    invs = data.get("investors", [])
    ids = [i["id"] for i in invs]

    # 깊은 수집 대상 고르기(약 6시간마다 5명씩 차례로)
    deep_ids = set()
    if "--deep-all" in sys.argv:
        deep_ids = set(ids)
    else:
        last = meta.get("lastDeep")
        due = not last or (now - datetime.strptime(last, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)) >= timedelta(hours=DEEP_EVERY_H)
        if due and ids:
            cur = meta.get("deepCursor", 0) % len(ids)
            deep_ids = set((ids * 2)[cur:cur + DEEP_BATCH])
            meta["deepCursor"] = (cur + DEEP_BATCH) % len(ids)
    if deep_ids:
        meta["lastDeep"] = now.strftime("%Y-%m-%d %H:%M UTC")
    print("깊은 수집 대상:", sorted(deep_ids) or "없음")
    global ENTITIES
    ENTITIES = company_entities(invs)

    vids = youtube_channel_feeds()
    # 명단에서 빠진 투자자의 기록은 정리(현재 명단만 유지)
    channels = {k: v for k, v in meta.get("channels", {}).items() if k in ids}
    counts = {k: v for k, v in meta.get("counts", {}).items() if k in ids}
    stances = {}
    for fn in os.listdir("social"):
        if fn.endswith(".json") and fn[:-5] not in ids:
            os.remove(os.path.join("social", fn))
            print("  명단에서 빠진 투자자 기록 삭제:", fn)

    for inv in invs:
        c = Ctx(inv)
        deep = c.id in deep_ids
        print(f"[{inv['enName']}]{' (깊은 수집)' if deep else ''}")

        recent = (now - timedelta(days=35), now + timedelta(days=1))
        for v in ("plain", "interview", "sns"):
            google_news(c, *recent, variant=v)
        bing_news(c)
        bing_news(c, "interview")
        youtube_from_feeds(c, vids)

        if deep:
            # 최근 8개 분기 + 13F 공시 전 구간(보고 분기 시작~공시일)
            wins = quarter_windows(now, 8)
            try:
                period = datetime.strptime(inv["reportPeriod"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                filed = datetime.strptime(inv["filingDate"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                wins.append((period - timedelta(days=92), filed + timedelta(days=1)))
            except Exception:
                pass
            for a, b in wins:
                google_news(c, a, b, "plain")
                google_news(c, a, b, "interview")
            google_news(c, now - timedelta(days=730), now + timedelta(days=1), "sns")
            podcasts(c)
            youtube_search(c, now - timedelta(days=730))

        chan = [{"kind": "news", "label": "뉴스(구글·빙)", "ok": True}]
        soc = SOCIAL.get(c.id, {})
        if soc.get("x"):
            chan.append({"kind": "x", "label": f"X @{soc['x']}", "url": f"https://x.com/{soc['x']}", "ok": None})
        if soc.get("instagram"):
            chan.append({"kind": "instagram", "label": f"Instagram @{soc['instagram']}",
                         "url": f"https://www.instagram.com/{soc['instagram']}/", "ok": None})
        if soc.get("substack"):
            ok = newsletter(c, soc["substack"])
            chan.append({"kind": "substack", "label": "Substack 뉴스레터", "url": soc["substack"].replace("/feed", ""), "ok": ok})
        channels[c.id] = chan

        # 이전 기록과 합치기 (예전 social.json 형식도 읽음)
        old = load_json(f"social/{c.id}.json", None)
        if old is None:
            old = (meta.get("items") or {}).get(c.id, [])
        merged = {}
        for i in old:
            if i.get("kind") == "news":
                ok, label = c.judge_news(i["title"])
                if not ok:
                    continue
                i["kindLabel"] = label
            elif i.get("kind") in ("podcast", "youtube"):
                if SUMMARY_RE.search(i["title"]) or (i["kind"] == "podcast" and (not c.name_rx.search(i["title"]) or NON_EN_RE.search(i["title"]))):
                    continue
                dt = datetime.fromtimestamp(i["ts"], tz=timezone.utc)
                i.pop("origYear", None)
                i.update(orig_year(i["title"], dt))
            merged[i["id"]] = i
        for i in c.items:
            merged[i["id"]] = i
        seen, final = set(), []
        cutoff = (now - timedelta(days=KEEP_DAYS)).timestamp()
        for i in sorted(merged.values(), key=lambda x: -x["ts"]):
            if i.get("kindLabel") == "X 게시물":
                continue
            key = re.sub(r"\W+", "", i["title"].lower())[:70]
            if i["ts"] < cutoff or i["ts"] > now.timestamp() + 86400 or key in seen:
                continue
            seen.add(key)
            final.append(i)
        # 같은 내용을 여러 곳이 보도한 것은 하나로 묶기(대표 1건 + 다른 보도 목록)
        name_words = {w.lower() for w in re.findall(r"[A-Za-z]+", inv["enName"])}
        final = dedup.cluster(final, window_days=3, priority=lambda x: LABEL_PRIO.get(x.get("kindLabel"), 1),
                              remove=name_words | {"billionaire", "investor", "hedge", "fund", "manager"},
                              entities=ENTITIES)[:MAX_PER_INVESTOR]
        with open(f"social/{c.id}.json", "w", encoding="utf-8") as f:
            json.dump(final, f, ensure_ascii=False, separators=(",", ":"))
        kinds = {}
        for i in final:
            kinds[i["kind"]] = kinds.get(i["kind"], 0) + 1
        counts[c.id] = {"total": len(final), **kinds}
        stances[c.id] = compute_stance(inv, final, now)
        print(f"  성향: {stances[c.id]['label']} — {stances[c.id]['summary']}")
        print(f"  이번 수집 {len(c.items)}건 → 누적 {len(final)}건 {kinds}")

    meta.pop("items", None)        # 예전 형식(한 파일에 전부) 정리
    meta.update({
        "lastUpdated": now.strftime("%Y-%m-%d %H:%M UTC"),
        "channels": channels,
        "counts": counts,
        "stance": stances,
        "sourceStats": STATS,
        "youtubeSearch": bool(YT_KEY),
    })
    with open("social.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print("출처별:", json.dumps(STATS, ensure_ascii=False))
    print("총 누적:", sum(v["total"] for v in counts.values()), "건")


if __name__ == "__main__":
    main()
