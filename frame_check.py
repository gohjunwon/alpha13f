"""뉴스 보기 창에 넣을 수 있는 언론사인지 미리 검사해 frame_ok.json에 적습니다(AI 미사용).

언론사마다 '다른 사이트 안에서 열리지 않게' 막는 설정(X-Frame-Options, CSP frame-ancestors)이 있습니다.
- 1: 사이트 안 창에서 열림
- 0: 막혀 있음 → 사이트는 구글 번역기 중계 화면(translate.goog)으로 띄우거나, 그것도 안 되면 새 탭으로 엽니다.
도메인마다 한 번만 검사하고 30일이 지나면 다시 검사합니다.
"""
import glob
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

OUT = 'frame_ok.json'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
RECHECK = 30 * 86400
TIME_BUDGET = 150     # 초


def load(p, default):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def host(u):
    try:
        h = urllib.parse.urlparse(u).hostname or ''
    except Exception:
        return ''
    return h[4:] if h.startswith('www.') else h


def collect_urls():
    """도메인별 대표 기사 주소 하나씩"""
    out = {}

    def add(u):
        h = host(u)
        if h and h != 'news.google.com' and h not in out:
            out[h] = u

    d = load('economy.json', {}) or {}
    for it in d.get('en') or []:
        add(it.get('ru') or it.get('url'))
    for p in glob.glob('social/*.json'):
        for it in load(p, []) or []:
            if isinstance(it, dict):
                add(it.get('ru') or it.get('url'))
                for a in it.get('also') or []:
                    if isinstance(a, dict):
                        add(a.get('r') or a.get('u'))
    d = load('newsflash.json', {}) or {}
    for lst in (d.get('subs') or {}).values():
        for h in lst or []:
            for n in h.get('news') or []:
                add(n.get('ru') or n.get('url'))
    return out


def frameable(url):
    """1 = 창 안에 넣을 수 있음, 0 = 막힘, None = 알 수 없음(봇 차단·오류)"""
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'text/html'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            hd = r.headers
    except urllib.error.HTTPError as e:
        if e.code >= 400:
            return None
        hd = e.headers
    except Exception:
        return None
    xfo = (hd.get('X-Frame-Options') or '').lower()
    csp = ' '.join(hd.get_all('Content-Security-Policy') or []).lower()
    if 'deny' in xfo or 'sameorigin' in xfo:
        return 0
    if 'frame-ancestors' in csp:
        fa = csp.split('frame-ancestors', 1)[1].split(';', 1)[0].split()
        if '*' not in fa and 'https:' not in fa:
            return 0
    return 1


def proxy_url(url):
    p = urllib.parse.urlparse(url)
    h = (p.hostname or '').replace('-', '--').replace('.', '-')
    q = (p.query + '&' if p.query else '') + '_x_tr_sl=auto&_x_tr_tl=ko&_x_tr_hl=ko'
    return f'https://{h}.translate.goog{p.path or "/"}?{q}'


def main():
    old = load(OUT, {}) or {}
    seen = old.get('seen') or {}
    d = old.get('d') or {}
    urls = collect_urls()
    now = time.time()
    todo = [h for h in urls if h not in d or now - seen.get(h, 0) > RECHECK]
    print(f'언론사 도메인 {len(urls)}개 · 새로 검사 {len(todo)}개')
    t0 = time.time()
    for h in todo:
        if time.time() - t0 > TIME_BUDGET:
            break
        v = frameable(urls[h])
        seen[h] = int(now)
        if v is None:
            d.pop(h, None)
        else:
            d[h] = v
        time.sleep(0.2)

    # 구글 번역기 중계 화면(translate.goog)은 창 안에 넣을 수 있는지 — 막힌 언론사 기사 하나로 확인
    proxy = old.get('proxy')
    if proxy is None or now - old.get('proxyAt', 0) > 7 * 86400:
        blocked = [urls[h] for h in urls if d.get(h) == 0][:3]
        res = [frameable(proxy_url(u)) for u in blocked]
        res = [r for r in res if r is not None]
        if res:
            proxy = bool(max(res))
            old['proxyAt'] = int(now)
    keep = set(urls) | {h for h in d if now - seen.get(h, 0) < RECHECK}
    out = {
        'updated': time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime()),
        'proxy': proxy, 'proxyAt': old.get('proxyAt', 0),
        'd': {h: v for h, v in sorted(d.items()) if h in keep},
        'seen': {h: v for h, v in sorted(seen.items()) if h in keep},
    }
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
    print(f"막힘 {sum(1 for v in out['d'].values() if v == 0)}개 · 열림 {sum(1 for v in out['d'].values() if v == 1)}개 · 번역기 중계 {proxy}")


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print('창 검사 단계 건너뜀:', e)
    sys.exit(0)
