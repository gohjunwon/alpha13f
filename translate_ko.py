"""사이트에 보이는 영어 문장을 구글 번역기(무료 웹 번역 주소)로 한국어로 바꿔 ko.json에 저장합니다.

- AI(Claude·GPT 등)는 쓰지 않습니다. 구글 번역기에 그대로 보내고 받은 결과만 씁니다.
- 한 번 번역한 문장은 ko.json에 남겨 두고 다시 번역하지 않습니다(새 문장만 번역).
- 사이트에서 사라진 문장의 번역은 지워서 파일이 커지지 않게 합니다.
- 구글이 잠시 막아도 실패로 끝내지 않고, 번역된 만큼만 저장한 뒤 다음 실행 때 이어서 합니다.

대상: 경제뉴스 제목(economy.json), 투자자 발언·기사 제목(social/*.json),
      뉴스 급증 종목 기사 제목(newsflash.json), 린치 탭·재무 검색의 업종 이름(lynch.json, fin/*.json)
회사 이름·티커·출처 이름은 번역하지 않습니다.
"""
import glob
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

OUT = 'ko.json'
URL = 'https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ko&dt=t'
MAX_NEW = int(os.environ.get('KO_MAX_NEW', '4000'))   # 한 번 실행에 새로 번역할 최대 문장 수
BATCH_CHARS = 3500                                   # 한 번 요청에 묶어 보낼 글자 수
HANGUL = re.compile(r'[가-힣]')
LETTERS = re.compile(r'[A-Za-z]')


def is_english(s):
    if not isinstance(s, str):
        return False
    s = s.strip()
    if len(s) < 4 or HANGUL.search(s) or s.startswith('http'):
        return False
    return len(LETTERS.findall(s)) >= 3


def load(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def collect():
    out = set()

    def add(s):
        if is_english(s):
            out.add(s.strip())

    d = load('economy.json') or {}
    for it in d.get('en') or []:
        add(it.get('title'))
    for para in d.get('report') or []:          # 브리핑 문단 안 “기사 제목”
        for q in re.findall(r'“([^”]+)”', para or ''):
            add(q)

    for p in glob.glob('social/*.json'):
        for it in load(p) or []:
            if isinstance(it, dict):
                add(it.get('title'))

    d = load('newsflash.json') or {}
    for lst in (d.get('subs') or {}).values():
        for h in lst or []:
            for n in (h.get('news') or []):
                add(n.get('title'))

    d = load('lynch.json') or {}
    for k, v in d.items():
        if isinstance(v, list):
            for x in v:
                if isinstance(x, dict):
                    add(x.get('sub'))

    for p in glob.glob('fin/*.json'):
        d = load(p)
        if isinstance(d, dict):
            for x in d.values():
                if isinstance(x, dict):
                    add(x.get('sub'))
    return out


def google(text):
    body = urllib.parse.urlencode({'q': text}).encode()
    req = urllib.request.Request(URL, data=body, headers={
        'User-Agent': 'Mozilla/5.0',
        'Content-Type': 'application/x-www-form-urlencoded;charset=utf-8',
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode('utf-8'))
    return ''.join(seg[0] for seg in (data[0] or []) if seg and seg[0])


def translate_batch(items):
    """여러 문장을 줄바꿈으로 묶어 한 번에 보내고, 줄 수가 안 맞으면 한 문장씩 다시 보냅니다."""
    joined = '\n'.join(items)
    res = google(joined).split('\n')
    if len(res) == len(items):
        return [r.strip() for r in res]
    out = []
    for s in items:
        out.append(google(s).strip())
        time.sleep(0.4)
    return out


def main():
    old = (load(OUT) or {}).get('t') or {}
    want = collect()
    # 한글이 하나도 없는 번역(영어 외 언어가 그대로 남은 것 등)은 다시 번역
    keep = {k: v for k, v in old.items() if k in want and v and HANGUL.search(v)}
    todo = sorted(s for s in want if s not in keep)[:MAX_NEW]
    print(f'대상 {len(want)}개 · 기존 번역 {len(keep)}개 · 새로 번역 {len(todo)}개')

    done, fails = 0, 0
    batch, size = [], 0

    def flush():
        nonlocal batch, size, done, fails
        if not batch:
            return True
        for attempt in range(3):
            try:
                for src, ko in zip(batch, translate_batch(batch)):
                    if ko and ko != src:
                        keep[src] = ko
                done += len(batch)
                batch, size = [], 0
                time.sleep(0.6)
                return True
            except Exception as e:
                print('  번역 요청 실패:', type(e).__name__, e)
                time.sleep(5 * (attempt + 1))
        fails += 1
        batch, size = [], 0
        return fails < 3      # 연속으로 막히면 이번 실행은 여기까지

    for s in todo:
        if batch and size + len(s) + 1 > BATCH_CHARS:
            if not flush():
                break
        batch.append(s)
        size += len(s) + 1
    flush()

    payload = {
        'updated': time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime()),
        'engine': 'Google Translate',
        't': dict(sorted(keep.items())),
    }
    new_text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    old_t = (load(OUT) or {}).get('t')
    if old_t == payload['t']:
        print('바뀐 번역 없음')
        return
    with open(OUT, 'w', encoding='utf-8') as f:
        f.write(new_text)
    print(f'저장: 번역 {len(keep)}개 (이번에 {done}개 처리)')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:      # 번역이 실패해도 사이트 갱신은 계속되게
        print('번역 단계 건너뜀:', e)
    sys.exit(0)
