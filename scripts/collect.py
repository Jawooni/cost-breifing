"""중고나라·당근에서 GPU 계열별 매물을 받아 모델별 집계 JSON을 만든다 (하루 1회 실행용).

- 비로그인 GET, 순차, 요청 간 2초, 재시도 없음. URL·헤더는 discover.py·probe_actions.py와 같다.
- 403/429가 나오면 그 사이트의 남은 계열 요청을 멈추고 blocked로 기록한다. 다른 사이트는 계속한다.
- 저장은 집계 수치뿐이다. 매물 제목·본문·판매자·좌표는 파일에 쓰지 않는다.
- 어느 사이트도 ok가 아니면 파일을 쓰지 않고 exit 1 (워크플로 실패 = 알림 대용).
- 오늘(KST) history 파일이 이미 있으면 요청 없이 exit 0 (하루 여러 번 예약해 둔 실행 중 첫 성공만 수집).

출력 (data/latest.json 덮어쓰기, data/history/YYYY-MM-DD.json 같은 내용):
{
  "date": "2026-12-12",                       # KST 수집일
  "collected_at": "2026-12-12T07:00:31+09:00",
  "sources": {
    "<joongna|daangn>": {
      "status": "ok|blocked|broken|error",    # 계열 중 가장 나쁜 상태. 결과 0건은 실패 아님, 계열 전부 0건이면 broken
      "families": {"RTX 5070": {"status": ..., "http_status": 200|null, "n_raw": 50}, ...},
      "n_raw": 0, "n_invalid": 0,             # n_invalid: 가격 없음·0원 이하. 50% 초과면 broken
      "excluded": {"not_selling": 0, "duplicate": 0, ..., "price_outlier": 0}
    },
    "bunjang": {"status": "skipped"}
  },
  "models": {
    "RTX 5070": {
      "<all|joongna|daangn>": {
        "n": 0,                               # 집계에 들어간 중고 매물 수 (미개봉 제외)
        "min": null, "p25": null, "median": null, "p75": null, "max": null,   # n < 3이면 null, 원
        "unopened_n": 0, "unopened_median": null,
        "direct_buy_ratio": null              # all·daangn만. 당근 n 중 바로구매 비율
      }
    }
  }
}
사용: python scripts/collect.py [--offline DIR] [--out DIR]
  --offline DIR: 네트워크 없이 DIR/{site}.html을 모든 계열의 응답으로 쓴다(검증용).
"""
import argparse
import json
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

from classify import classify, is_unopened, norm

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
FAMILIES = ["RTX 5070", "RTX 5080", "RX 9070", "RTX 4070", "RTX 4080"]
MODELS = ["RX 9070 XT", "RTX 5070", "RTX 5070 Ti", "RTX 5080",  # 브리핑 파트 1 중고 대상 7종
          "RTX 4070 SUPER", "RTX 4070 Ti SUPER", "RTX 4080 SUPER"]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"}
SITES = {  # 사이트: (검색 URL, 매물 배열 식별 키, 판매중 값). 번개장터는 Phase 0 미통과라 skipped
    "joongna": ("https://web.joongna.com/search/{}", {"seq", "price", "title", "state"}, 0),
    "daangn": ("https://www.daangn.com/kr/buy-sell/?search={}", {"id", "price", "title", "status"}, "Ongoing"),
}
SKIPPED = ["bunjang"]
PRICE_FLOOR = 100_000  # 이상치 1차: 가격 없음·0원 이하는 n_invalid, 10만 원 미만은 price_out_of_band(모델별 범위는 PLANNING 6.4 미정), 2차는 6.4의 중앙값 0.5~1.8배
EXCLUDE_ORDER = ["not_selling", "duplicate", "buy_post", "system_or_laptop", "accessory_or_broken",
                 "multi_model", "unclassified", "non_target", "price_out_of_band", "price_outlier"]
RANK = {"ok": 0, "broken": 1, "error": 2, "blocked": 3}


def embedded_json(html):
    """discover.py와 같은 방식으로 HTML에 박힌 JSON(ld+json, Remix 컨텍스트, Next RSC 조각)을 꺼낸다."""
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


def find_items(obj, keys):
    """keys를 모두 가진 dict 배열 중 가장 긴 것. 없으면 []."""
    best = []
    if isinstance(obj, list):
        dicts = [x for x in obj if isinstance(x, dict)]
        if dicts and len(dicts) == len(obj) and all(keys <= d.keys() for d in dicts):
            best = dicts
        for x in obj:
            sub = find_items(x, keys)
            best = sub if len(sub) > len(best) else best
    elif isinstance(obj, dict):
        for v in obj.values():
            sub = find_items(v, keys)
            best = sub if len(sub) > len(best) else best
    return best


def to_price(v):
    try:
        p = int(v)
    except (TypeError, ValueError):
        return None
    return p if p > 0 else None


def fetch_site(site, get):
    """사이트 하나의 계열 5개를 받아 (상태 dict, 매물 목록)을 돌려준다."""
    url_t, keys, selling = SITES[site]
    fams, items = {}, []
    for fam in FAMILIES:
        try:
            status, html = get(site, url_t.format(quote(fam)))
        except httpx.HTTPError as e:
            fams[fam] = {"status": "error", "http_status": None, "n_raw": 0, "error": type(e).__name__}
            continue
        if status in (403, 429):
            fams[fam] = {"status": "blocked", "http_status": status, "n_raw": 0}
            break  # 차단 징후: 이 사이트의 남은 계열은 부르지 않는다
        if status != 200:
            fams[fam] = {"status": "error", "http_status": status, "n_raw": 0}
            continue
        raw = max((find_items(o, keys) for o in embedded_json(html)), key=len, default=[])
        fams[fam] = {"status": "ok", "http_status": status, "n_raw": len(raw)}
        for d in raw:
            items.append({"site": site, "id": str(d.get("seq", d.get("id"))), "title": str(d["title"]),
                          "price": to_price(d["price"]), "selling": d.get("state", d.get("status")) == selling,
                          "direct_buy": d.get("isInstantBuyAvailable") if site == "daangn" else None})
    n_raw = sum(f["n_raw"] for f in fams.values())
    n_invalid = sum(1 for it in items if it["price"] is None)
    status = max((f["status"] for f in fams.values()), key=RANK.get)
    if status == "ok" and (n_raw == 0 or n_invalid > n_raw / 2):
        status = "broken"
    return {"status": status, "families": fams, "n_raw": n_raw, "n_invalid": n_invalid}, items


def stats(prices):
    if len(prices) < 3:
        return {"min": None, "p25": None, "median": None, "p75": None, "max": None}
    q = statistics.quantiles(prices, n=4, method="inclusive")
    return {"min": min(prices), "p25": round(q[0]), "median": round(statistics.median(prices)),
            "p75": round(q[2]), "max": max(prices)}


def build(sources, items):
    """5장 우선순위로 제외 사유를 하나씩 붙이고 모델·사이트별로 집계한다."""
    seen_id, seen_cross = set(), {}
    for it in items:
        if it["price"] is None:
            it["reason"] = "invalid"
            continue
        it["model"], it["reason"] = None, None
        key = (norm(it["title"]), it["price"])
        if not it["selling"]:
            it["reason"] = "not_selling"
        elif (it["site"], it["id"]) in seen_id or seen_cross.get(key, it["site"]) != it["site"]:
            it["reason"] = "duplicate"  # 같은 사이트 같은 ID(계열 검색 간 겹침), 또는 다른 사이트 같은 제목·가격
        else:
            seen_id.add((it["site"], it["id"]))
            seen_cross.setdefault(key, it["site"])
            it["model"], it["reason"] = classify(it["title"])
            if it["reason"] is None and it["model"] not in MODELS:
                it["reason"] = "non_target"  # RX 9070 비XT·RTX 4070 등: 분류는 하되 집계 대상 아님
            elif it["reason"] is None and it["price"] < PRICE_FLOOR:
                it["reason"] = "price_out_of_band"
        it["unopened"] = is_unopened(it["title"])
    for model in MODELS:
        used = [it for it in items if it.get("model") == model and not it["reason"] and not it["unopened"]]
        if len(used) >= 5:
            med = statistics.median(it["price"] for it in used)
            for it in used:
                if not 0.5 * med <= it["price"] <= 1.8 * med:
                    it["reason"] = "price_outlier"
    for site, src in sources.items():
        if site in SITES:
            src["excluded"] = {r: sum(1 for it in items if it["site"] == site and it["reason"] == r)
                               for r in EXCLUDE_ORDER}
    models = {}
    for model in MODELS:
        rows = {}
        for scope in ["all"] + list(SITES):
            sel = [it for it in items if it.get("model") == model and not it["reason"]
                   and scope in ("all", it["site"])]
            used = [it for it in sel if not it["unopened"]]
            unop = [it["price"] for it in sel if it["unopened"]]
            row = {"n": len(used), **stats([it["price"] for it in used]), "unopened_n": len(unop),
                   "unopened_median": round(statistics.median(unop)) if len(unop) >= 3 else None}
            if scope in ("all", "daangn"):
                dg = [it for it in used if it["site"] == "daangn"]
                row["direct_buy_ratio"] = round(sum(bool(it["direct_buy"]) for it in dg) / len(dg), 3) if dg else None
            rows[scope] = row
        models[model] = rows
    return models


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", metavar="DIR")
    ap.add_argument("--out", default=str(ROOT / "data"))
    a = ap.parse_args()
    calls = [0]

    def get(site, url):
        if a.offline:
            return 200, (Path(a.offline) / f"{site}.html").read_text(encoding="utf-8")
        if calls[0]:
            time.sleep(2)
        calls[0] += 1
        r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=20)
        return r.status_code, r.text

    now = datetime.now(KST)
    done = Path(a.out) / "history" / f"{now:%Y-%m-%d}.json"
    if done.exists():
        print(f"{done.name} 이미 있음: 오늘은 수집을 건너뛴다")
        return
    sources, items = {}, []
    for site in SITES:
        sources[site], got = fetch_site(site, get)
        items += got if sources[site]["status"] != "broken" else []  # 구조가 깨진 사이트는 집계에서 뺀다 (3.2)
        f =sources[site]["families"]
        print(f"[{site}] status={sources[site]['status']} n_raw={sources[site]['n_raw']} "
              f"n_invalid={sources[site]['n_invalid']} families="
              + ",".join(f"{k}:{v['status']}/{v['http_status']}/{v['n_raw']}" for k, v in f.items()))
    for site in SKIPPED:
        sources[site] = {"status": "skipped"}
    if not any(s["status"] == "ok" for s in sources.values()):
        print("모든 사이트 수집 실패: 파일을 쓰지 않는다")
        sys.exit(1)
    out = {"date": now.strftime("%Y-%m-%d"), "collected_at": now.isoformat(timespec="seconds"),
           "sources": sources, "models": build(sources, items)}
    text = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
    out_dir = Path(a.out)
    (out_dir / "history").mkdir(parents=True, exist_ok=True)
    (out_dir / "latest.json").write_text(text, encoding="utf-8")
    (out_dir / "history" / f"{out['date']}.json").write_text(text, encoding="utf-8")
    for site in SITES:
        print(f"[{site}] excluded=" + json.dumps(sources[site].get("excluded"), ensure_ascii=False))
    print("models n(all): " + ", ".join(f"{m}={r['all']['n']}" for m, r in out["models"].items()))


if __name__ == "__main__":
    main()
