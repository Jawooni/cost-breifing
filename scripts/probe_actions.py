"""GitHub Actions 실행기 IP에서 중고나라·당근이 응답하는지 1회씩만 확인한다.

- 비로그인 GET, 순차, 요청 간 2초, 재시도 없음. URL·헤더는 discover.py와 같다.
- 403/429가 나오면 즉시 전체 중단한다.
- 출력은 상태코드·바이트·매물 건수·소요 시간뿐이다. 매물 내용은 찍지 않는다.
- 매물 건수는 discover.py와 같은 방식(HTML에 박힌 JSON에서 가격·제목 키를 가진
  dict 배열을 찾아 가장 긴 배열의 길이)으로 센다.

사용: python scripts/probe_actions.py [--offline DIR]
  --offline DIR: 네트워크 없이 DIR/{platform}.html을 분석해 건수 계산만 검증한다.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

KEYWORD = "RTX 5070"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"}
PLATFORMS = {
    "joongna": f"https://web.joongna.com/search/{quote(KEYWORD)}",
    "daangn": f"https://www.daangn.com/kr/buy-sell/?search={quote(KEYWORD)}",
}
PRICE_KEYS = re.compile(r"price", re.I)
TITLE_KEYS = re.compile(r"(title|name|subject)", re.I)


def embedded_json(html):
    found = []
    for m in re.finditer(r'<script[^>]*type="application/(?:ld\+)?json"[^>]*>(.*?)</script>', html, re.S):
        try:
            found.append(json.loads(m.group(1)))
        except ValueError:
            pass
    m = re.search(r"window\.__remixContext\s*=\s*(\{.*?\});?\s*</script>", html, re.S)
    if m:
        try:
            found.append(json.loads(m.group(1)))
        except ValueError:
            pass
    rsc = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
    if rsc:
        text = "".join(json.loads(f'"{s}"') for s in rsc)
        for m in re.finditer(r'\[\{"[^"]{1,40}":', text):
            depth = 0
            for j in range(m.start(), min(len(text), m.start() + 2_000_000)):
                depth += text[j] == "["
                depth -= text[j] == "]"
                if depth == 0:
                    try:
                        found.append(json.loads(text[m.start():j + 1]))
                    except ValueError:
                        pass
                    break
    return found


def listing_arrays(obj):
    hits = []
    if isinstance(obj, list):
        dicts = [x for x in obj if isinstance(x, dict)]
        if len(dicts) >= 3:
            keys = set().union(*(d.keys() for d in dicts))
            if any(PRICE_KEYS.search(k) for k in keys) and any(TITLE_KEYS.search(k) for k in keys):
                hits.append(len(dicts))
        for x in obj[:50]:
            hits += listing_arrays(x)
    elif isinstance(obj, dict):
        for v in obj.values():
            hits += listing_arrays(v)
    return hits


def count_listings(html):
    return max((n for obj in embedded_json(html) for n in listing_arrays(obj)), default=0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", metavar="DIR")
    a = ap.parse_args()
    ok = True
    for i, (platform, url) in enumerate(PLATFORMS.items()):
        if a.offline:
            html = (Path(a.offline) / f"{platform}.html").read_text(encoding="utf-8")
            print(f"[{platform}] offline listings={count_listings(html)}")
            continue
        if i:
            time.sleep(2)
        t0 = time.monotonic()
        try:
            r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=20)
        except httpx.HTTPError as e:
            print(f"[{platform}] error={type(e).__name__} elapsed={time.monotonic() - t0:.2f}s")
            ok = False
            continue
        elapsed = time.monotonic() - t0
        if r.status_code in (403, 429):
            print(f"[{platform}] status={r.status_code} bytes={len(r.content)} elapsed={elapsed:.2f}s "
                  f"-> 차단 징후, 전체 중단")
            sys.exit(1)
        n = count_listings(r.text)
        print(f"[{platform}] status={r.status_code} bytes={len(r.content)} listings={n} elapsed={elapsed:.2f}s")
        ok = ok and r.status_code == 200 and n > 0
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
