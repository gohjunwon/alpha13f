"""투자자별 '공시 전·후 경제 발언'과 '본인 SNS 게시물'을 AI 없이 모아 social.json에 저장합니다.

수집 경로(모두 무료·키 없음, 실패해도 다른 경로는 계속 진행)
  1) 구글 뉴스 RSS  : 투자자 이름으로 검색 → 발언형 제목(says, warns, 인용부호 등)만 남김
                      13F 분기 시작~공시일(공시 전), 공시일~오늘(공시 후) 두 구간을 따로 검색
  2) X(트위터)       : 계정을 아는 투자자만, nitter 계열 공개 RSS 미러를 차례로 시도
  3) Substack       : 마이클 버리(Cassandra Unchained) 등 본인 뉴스레터 RSS
  4) Instagram      : 공개 프로필 정보(로그인 없이) 시도 — 막히면 건너뜀

경제 관련 판별은 키워드 사전(금리·인플레이션·관세·AI 등)과 보유 종목 티커/회사명으로만 합니다.
X는 최근 게시물만 보이므로, 이전 실행분을 계속 쌓아 두어 공시 전 구간도 채워지게 합니다.
"""
import hashlib
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

KEEP_DAYS = 400        # 이보다 오래된 항목은 버림
MAX_PER_INVESTOR = 220
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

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

# 본인 SNS 채널 (확실한 계정만). 필요하면 여기에 추가하세요.
SOCIAL = {
    "ackman": {"x": "BillAckman"},
    "wood": {"x": "CathieDWood"},
    "dalio": {"x": "RayDalio", "instagram": "raydalio"},
    "burry": {"x": "michaeljburry", "substack": "https://michaeljburry.substack.com/feed"},
    "icahn": {"x": "Carl_C_Icahn"},
    "loeb": {"x": "DanielSLoeb1"},
}

NITTER_MIRRORS = [
    "https://xcancel.com",
    "https://nitter.poast.org",
    "https://nitter.privacyredirect.com",
    "https://lightbrd.com",
    "https://nitter.tiekoetter.com",
    "https://nitter.net",
]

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
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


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
def google_news(inv, after, before, matchers):
    q = NEWS_QUERY.get(inv["id"], f'"{inv["enName"]}"')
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
        if not (SPEECH_RE.search(title) or is_sns):
            continue
        item = make_item(inv["id"], "news", "SNS 언급 기사" if is_sns else "발언 기사",
                         title, it.findtext("link"), source, dt, matchers)
        if not item["tags"] and not item["tickers"]:
            continue                            # 경제와 무관한 기사(사생활·정치 등)는 제외
        items.append(item)
    return items


# ---------- 2) X ----------
def fetch_x(handle):
    """nitter 계열 미러를 차례로 시도. (게시물 목록, 성공한 미러) 반환"""
    for base in NITTER_MIRRORS:
        try:
            raw = http_get(f"{base}/{handle}/rss", timeout=15)
            if b"<rss" not in raw[:600]:
                continue
            root = ET.fromstring(raw)
            posts = []
            for it in root.iter("item"):
                title = clean_text(it.findtext("title"))
                if not title or "whitelist" in title.lower():
                    continue
                if title.startswith("RT by") or title.startswith("RT @"):
                    continue                    # 남의 글 리트윗은 '본인이 올린 정보'가 아니므로 제외
                desc = clean_text(it.findtext("description"))
                dt = parse_date(it.findtext("pubDate") or "")
                link = it.findtext("link") or ""
                link = re.sub(r"^https?://[^/]+", "https://x.com", link).split("#")[0]
                if dt:
                    posts.append((dt, title, desc, link))
            if posts:
                return posts, base
        except Exception as e:
            print(f"    X {handle} @ {base}: {e}")
        time.sleep(1)
    return [], None


# ---------- 3) Substack ----------
def fetch_rss(url):
    root = ET.fromstring(http_get(url))
    out = []
    for it in root.iter("item"):
        dt = parse_date(it.findtext("pubDate") or "")
        if dt:
            out.append((dt, clean_text(it.findtext("title")), clean_text(it.findtext("description"))[:400],
                        it.findtext("link")))
    return out


# ---------- 4) Instagram ----------
def fetch_instagram(user):
    raw = http_get(f"https://i.instagram.com/api/v1/users/web_profile_info/?username={user}",
                   headers={"x-ig-app-id": "936619743392459", "Accept": "application/json"}, timeout=15)
    data = json.loads(raw)
    edges = data["data"]["user"]["edge_owner_to_timeline_media"]["edges"]
    out = []
    for e in edges:
        n = e["node"]
        cap = n.get("edge_media_to_caption", {}).get("edges", [])
        text = clean_text(cap[0]["node"]["text"]) if cap else ""
        dt = datetime.fromtimestamp(n["taken_at_timestamp"], tz=timezone.utc)
        out.append((dt, text[:300] or "(사진/영상 게시물)", text, f"https://www.instagram.com/p/{n['shortcode']}/"))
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
            time.sleep(1.5)
        chan.append({"kind": "news", "label": "구글 뉴스", "ok": news_ok})

        soc = SOCIAL.get(iid, {})
        if soc.get("x"):
            h = soc["x"]
            posts, mirror = fetch_x(h)
            kept = 0
            for dt, title, desc, link in posts:
                it = make_item(iid, "x", "X 게시물", title, link, f"X @{h}", dt, matchers, desc)
                if it["tags"] or it["tickers"]:
                    new.append(it)
                    kept += 1
            print(f"  X @{h}: {len(posts)}건 중 경제 관련 {kept}건 ({mirror or '수집 실패'})")
            chan.append({"kind": "x", "label": f"X @{h}", "url": f"https://x.com/{h}", "ok": bool(posts)})
        if soc.get("substack"):
            try:
                posts = fetch_rss(soc["substack"])
                for dt, title, desc, link in posts:
                    new.append(make_item(iid, "substack", "뉴스레터", title, link, "Substack", dt, matchers, desc))
                ok = True
                print(f"  Substack: {len(posts)}건")
            except Exception as e:
                ok = False
                print(f"  Substack 실패: {e}")
            chan.append({"kind": "substack", "label": "Substack", "url": soc["substack"].replace("/feed", ""), "ok": ok})
        if soc.get("instagram"):
            u = soc["instagram"]
            try:
                posts = fetch_instagram(u)
                kept = 0
                for dt, title, desc, link in posts:
                    it = make_item(iid, "instagram", "인스타그램", title, link, f"Instagram @{u}", dt, matchers, desc)
                    if it["tags"] or it["tickers"]:
                        new.append(it)
                        kept += 1
                ok = True
                print(f"  Instagram @{u}: {len(posts)}건 중 경제 관련 {kept}건")
            except Exception as e:
                ok = False
                print(f"  Instagram 실패: {e}")
            chan.append({"kind": "instagram", "label": f"Instagram @{u}", "url": f"https://www.instagram.com/{u}/", "ok": ok})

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
    if not any(c["ok"] for cs in channels.values() for c in cs) and old_items:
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
