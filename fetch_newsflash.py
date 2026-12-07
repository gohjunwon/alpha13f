"""'2달 넘게 조용하다가 최근 3일 안에 갑자기 뉴스가 나온 종목' 찾기 — AI 미사용.

대상: 섹터 관심도 상위 3개 섹터(sectors.json)의 세부섹터별 대표 종목(sector_members.py)
방법: 종목마다 구글 뉴스를 '2달 구간'과 '최근 3일'로 나눠 검색해 제목에 회사명·티커가 든 기사만 셉니다.
  - 최근 3일(한국 날짜 기준 오늘~3일 전) 기사 1건 이상
  - 그 전 약 2달(3일 전 이전 ~ 65일 전) 기사 1건 이하  →  '조용하다 갑자기 뉴스'
결과: newsflash.json. 하루 한 번(20시간 지나면) 또는 상위 섹터가 바뀌면 다시 검사합니다.
"""
import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

from fetch_social import clean_text, http_get, load_json, rss_items
from sector_members import MEMBERS

KST = timezone(timedelta(hours=9))
RECENT_DAYS = 3        # 최근 며칠
QUIET_DAYS = 62        # 그 전 조용했어야 하는 기간(약 2달)
QUIET_MAX = 1          # 조용한 기간에 허용하는 기사 수
RESCAN_H = 20
LOOSE_MAX = 6          # '뉴스가 뜸했던' 기준(2달 6건 이하 ≈ 10일에 1건 미만)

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


def real_news(title, src):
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
    hit = lambda t: name_rx.search(t) or (len(tk) >= 2 and tk_rx.search(t))
    today = now.astimezone(KST).date()
    q_start = now - timedelta(days=RECENT_DAYS + QUIET_DAYS + 1)
    q_end = now - timedelta(days=RECENT_DAYS)
    items = _search(name, q_start, q_end)
    quiet = 0
    for title, it, src in items:
        if not it["date"] or not hit(title) or not real_news(title, src):
            continue
        days = (today - it["date"].astimezone(KST).date()).days
        if RECENT_DAYS < days <= RECENT_DAYS + QUIET_DAYS:
            quiet += 1
    if quiet > LOOSE_MAX:
        return [], quiet, len(items)
    time.sleep(2.5)
    recent = []
    for title, it, src in _search(name, now - timedelta(days=RECENT_DAYS + 1)):
        if not it["date"] or not hit(title) or not real_news(title, src):
            continue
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
    if fresh and old.get("sectors") == sectors and old.get("v") == 3:
        print("최근 검사 결과가 있어 건너뜁니다(하루 한 번).")
        return

    subs = [(s["sym"], s["name"], x["sym"], x["name"]) for s in top for x in s["subs"]]
    cache, out, fails = {}, {}, 0
    for ssym, sname, xsym, xname in subs:
        hits = []
        for tk, name in MEMBERS.get(xsym, []):
            if tk not in cache:
                try:
                    cache[tk] = scan_ticker(tk, name, now)
                except Exception as e:
                    fails += 1
                    cache[tk] = None
                    print(f"  {tk} 실패: {e}")
                time.sleep(2.5)
            r = cache[tk]
            if not r:
                continue
            recent, quiet, total = r
            # 조용(2달 0~1건) 또는 뜸했음(2~6건)인데 최근 3일 기사 → 뜸했음은 최근 2건 이상일 때만
            if recent and (quiet <= QUIET_MAX or (quiet <= LOOSE_MAX and len(recent) >= 2)):
                first = max(x["days"] for x in recent)              # 가장 먼저 나온 날(며칠 전)
                hits.append({"t": tk, "name": name, "days": first, "quiet": quiet, "strict": quiet <= QUIET_MAX,
                             "news": sorted(recent, key=lambda x: x["days"])[:3]})
        hits.sort(key=lambda h: (not h["strict"], h["days"], h["t"]))
        out[xsym] = hits
        found = ", ".join("%s(%d일 전)" % (h["t"], h["days"]) for h in hits) or "없음"
        print(f"  {sname} › {xname}({xsym}): {found}")

    if fails > len(cache) * 0.5 and old:
        print("절반 넘게 실패해 기존 결과를 유지합니다.")
        return
    with open("newsflash.json", "w", encoding="utf-8") as f:
        stats = {tk: ([len(r[0]), r[1], r[2]] if r else None) for tk, r in cache.items()}   # [최근3일, 그전2달, 전체] 진단용
        json.dump({"scannedAt": now.strftime("%Y-%m-%d %H:%M UTC"), "sectors": sectors, "stats": stats, "v": 3,
                   "rule": {"recentDays": RECENT_DAYS, "quietDays": QUIET_DAYS, "quietMax": QUIET_MAX, "looseMax": LOOSE_MAX},
                   "subs": out}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"검사 종목 {len(cache)}개, 해당 {sum(len(v) for v in out.values())}건 — newsflash.json 저장")


if __name__ == "__main__":
    main()
