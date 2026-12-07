"""같은 내용을 여러 언론이 보도한 항목을 하나로 묶습니다(AI 미사용, 제목 단어 겹침으로 판정).

대표 항목 하나만 남기고, 나머지는 대표의 also(다른 보도 목록)로 들어갑니다.
"""
import re

STOP = set("""
the a an and or but of to in on at for from by with as is are was were be been being this that these those it its
his her their our your my he she they we you i not no yes new says said say will would could should may might can
just more most less than then over under into out up down about after before amid amid as via vs per how why what
who when where which while also still now today year years week weeks day days time first last next big top
report reports reported according news update updates live latest here there one two three
other others big funds fund quarter last bought sold buys sells buying selling stock stocks shares share stake
billionaire billionaires investor investors legendary famous hedge manager smart money portfolio holdings
""".split())

KO_STOP = set("오늘 내일 어제 속보 단독 종합 상보 기자 뉴스 관련 이번 지난 위해 대한 등 및 것 수 더 또".split())


def tokens(title, remove=()):
    t = title.lower().replace("’", "'")
    t = re.sub(r"'s\b", "", t)
    words = re.findall(r"[a-z0-9$%.]+|[가-힣]+", t)
    out = set()
    for w in words:
        w = w.strip(".")
        if not w or w in remove or re.fullmatch(r"\d{1,3}", w):
            continue                       # 서식 숫자('16 Other Funds')는 내용 구분에 쓰지 않음
        if re.fullmatch(r"[가-힣]+", w):
            if len(w) >= 2 and w not in KO_STOP:
                out.add(w[:4])           # 한국어는 조사 차이를 줄이려 앞 4글자만
        elif len(w) >= 3 and w not in STOP:
            out.add(w)
    return out


def similar(a, b, entities=frozenset()):
    if not a or not b:
        return False
    ea, eb = a & entities, b & entities
    if ea and eb and not (ea & eb):
        return False                   # 서로 다른 회사를 다룬 기사(서식만 같은 제목)는 다른 소식
    inter = len(a & b)
    small = min(len(a), len(b))
    if small < 3:
        return a == b
    return inter / len(a | b) >= 0.45 or (inter >= 3 and inter / small >= 0.6)


def cluster(items, window_days=3, priority=None, remove=(), entities=frozenset()):
    """items: title·ts·url·source가 있는 dict 목록 → 묶인 대표 목록(최신순)"""
    priority = priority or (lambda it: 0)
    win = window_days * 86400
    groups = []   # [tokens, ts, members]
    for it in sorted(items, key=lambda x: -x["ts"]):
        tk = tokens(it["title"], remove)
        hit = None
        for g in groups:
            if abs(g[1] - it["ts"]) <= win and it.get("kind", "news") == g[2][0].get("kind", "news") and similar(tk, g[0], entities):
                hit = g
                break
        if hit:
            hit[2].append(it)
            pass                       # 대표 단어 묶음은 첫 항목 기준으로 유지(번져 나가며 엉뚱하게 묶이는 것 방지)
        else:
            groups.append([tk, it["ts"], [it]])

    out = []
    for _, _, members in groups:
        # 대표: 중요도가 높은 것, 같으면 가장 먼저 보도된 것
        best = max(members, key=lambda x: (priority(x), -x["ts"]))
        rep = dict(best)
        also, seen = [], {rep.get("url")}
        for m in members:
            for a in ([{"s": m.get("source", ""), "u": m.get("url", "")}] if m is not best else []) + (m.get("also") or []):
                if a.get("u") and a["u"] not in seen:
                    seen.add(a["u"])
                    also.append(a)
        tags, tick = list(rep.get("tags") or []), list(rep.get("tickers") or [])
        for m in members:
            tags += [t for t in (m.get("tags") or []) if t not in tags]
            tick += [t for t in (m.get("tickers") or []) if t not in tick]
        rep["tags"], rep["tickers"] = tags[:6], tick[:6]
        if also:
            rep["also"] = also[:15]
            rep["alsoCount"] = max(len(also), max((m.get("alsoCount") or 0) for m in members))
        else:
            rep.pop("also", None)
            rep.pop("alsoCount", None)
        out.append(rep)
    return sorted(out, key=lambda x: -x["ts"])
