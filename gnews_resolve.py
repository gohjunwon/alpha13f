"""구글 뉴스 중계 주소(news.google.com/rss/articles/...)를 실제 언론사 기사 주소로 바꿉니다.

- 원래 url은 그대로 두고(중복 제거에 쓰임), 실제 주소를 'ru'(also 링크는 'r') 칸에 붙입니다.
- 한 번 알아낸 주소는 gnews_cache.json에 저장해 다시 묻지 않습니다.
- 구글이 막으면 알아낸 만큼만 저장하고 다음 실행 때 이어서 합니다. AI는 쓰지 않습니다.
"""
import base64
import glob
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

CACHE = 'gnews_cache.json'
MAX_NEW = int(os.environ.get('GNEWS_MAX_NEW', '400'))   # 한 번 실행에 새로 알아낼 최대 개수
TIME_BUDGET = int(os.environ.get('GNEWS_TIME_BUDGET', '600'))   # 초 — 워크플로 단계 제한(15분)보다 짧게
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
ID_RE = re.compile(r'news\.google\.com/(?:rss/)?articles/([A-Za-z0-9_\-]+)')


def gid(url):
    m = ID_RE.search(url or '')
    return m.group(1) if m else None


def decode_offline(i):
    """옛 형식 주소는 안에 실제 주소가 그대로 들어 있어 요청 없이 풀립니다."""
    try:
        raw = base64.urlsafe_b64decode(i + '=' * (-len(i) % 4))
    except Exception:
        return None
    m = re.search(rb'https?://[\x21-\x7e]+', raw)
    if m and b'AU_yqL' not in raw[:10]:
        u = m.group(0).decode('ascii', 'ignore')
        return u if '.' in u else None
    return None


def http(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={'User-Agent': UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read().decode('utf-8', 'ignore')


def decode_online(i):
    html = http(f'https://news.google.com/rss/articles/{i}')
    sig = re.search(r'data-n-a-sg="([^"]+)"', html)
    ts = re.search(r'data-n-a-ts="([^"]+)"', html)
    if not (sig and ts):
        html = http(f'https://news.google.com/articles/{i}')
        sig = re.search(r'data-n-a-sg="([^"]+)"', html)
        ts = re.search(r'data-n-a-ts="([^"]+)"', html)
    if not (sig and ts):
        return None
    inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
             '"X","X",1,[1,1,1],1,1,null,0,0,null,0],"%s",%s,"%s"]' % (i, ts.group(1), sig.group(1)))
    body = urllib.parse.urlencode({'f.req': json.dumps([[['Fbv4je', inner, None, 'generic']]])}).encode()
    txt = http('https://news.google.com/_/DotsSplashUi/data/batchexecute', data=body,
               headers={'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8'})
    part = txt.split('\n\n', 1)[1]
    arr = json.loads(part)[:-2]
    u = json.loads(arr[0][2])[1]
    return u if isinstance(u, str) and u.startswith('http') else None


def load(p, default):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def items_with_urls():
    """(파일, 저장할 객체, [(항목, url칸, 결과칸)]) 목록"""
    out = []
    d = load('economy.json', None)
    if isinstance(d, dict):
        out.append(('economy.json', d, [(it, 'url', 'ru') for it in d.get('en') or []]))
    for p in sorted(glob.glob('social/*.json')):
        d = load(p, None)
        if isinstance(d, list):
            refs = []
            for it in d:
                if isinstance(it, dict):
                    refs.append((it, 'url', 'ru'))
                    for a in it.get('also') or []:
                        if isinstance(a, dict):
                            refs.append((a, 'u', 'r'))
            out.append((p, d, refs))
    d = load('newsflash.json', None)
    if isinstance(d, dict):
        refs = [(n, 'url', 'ru') for lst in (d.get('subs') or {}).values() for h in lst or [] for n in h.get('news') or []]
        out.append(('newsflash.json', d, refs))
    return out


def main():
    cache = load(CACHE, {})
    files = items_with_urls()
    ids = []
    for _, _, refs in files:
        for obj, k, _r in refs:
            i = gid(obj.get(k))
            if i:
                ids.append(i)
    want = set(ids)

    todo = []
    for i in dict.fromkeys(ids):
        if i in cache:
            continue
        u = decode_offline(i)
        if u:
            cache[i] = u
        else:
            todo.append(i)
    todo = todo[:MAX_NEW]
    print(f'구글 뉴스 주소 {len(want)}개 · 이미 아는 주소 {len(want) - len(todo)}개 · 이번에 알아낼 주소 {len(todo)}개')

    def save():
        with open(CACHE, 'w', encoding='utf-8') as f:
            json.dump({k: v for k, v in cache.items() if k in want}, f, ensure_ascii=False, separators=(',', ':'))

    save()                                   # 파일이 늘 있도록 먼저 한 번 저장
    t0 = time.time()
    fails = 0
    for n, i in enumerate(todo):
        if time.time() - t0 > TIME_BUDGET:   # 단계 시간 제한 전에 스스로 멈춤(남은 건 다음 실행)
            print(f'  시간 예산 {TIME_BUDGET // 60}분을 다 써서 {n}개에서 멈춤')
            break
        if n and n % 25 == 0:
            save()                           # 중간에 끊겨도 알아낸 주소는 남도록
        try:
            u = decode_online(i)
            if u:
                cache[i] = u
                fails = 0
            time.sleep(0.8)
        except Exception as e:
            fails += 1
            print('  실패:', type(e).__name__, str(e)[:80])
            if fails >= 5:          # 연속으로 막히면 다음 실행으로 미룸
                print('  구글이 막아서 이번엔 여기까지')
                break
            time.sleep(10 * fails)

    cache = {k: v for k, v in cache.items() if k in want}   # 사라진 기사 주소는 지움
    save()

    hit = 0
    for path, data, refs in files:
        changed = False
        for obj, k, r in refs:
            u = cache.get(gid(obj.get(k)) or '')
            if u and obj.get(r) != u:
                obj[r] = u
                changed = True
            if u:
                hit += 1
        if changed:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
    print(f'실제 주소로 연결된 링크 {hit}개')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print('주소 변환 단계 건너뜀:', e)
    sys.exit(0)
