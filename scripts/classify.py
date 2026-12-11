"""제목 → 세부 모델 분류와 제외 판정. 규칙은 docs/PLANNING.md 6.1~6.3, 6.5를 따른다.

classify(title) -> (model, reason): 대상 모델이면 (모델명, None), 제외면 (None, 사유).
사유: buy_post, system_or_laptop, accessory_or_broken, multi_model, unclassified (5장 우선순위 순).
"""
import re

MODELS = {  # (번호, 접미어) -> 모델명. 1장 표에 없는 조합(5070 SUPER 등)은 unclassified
    ("4070", ""): "RTX 4070", ("4070", "SUPER"): "RTX 4070 SUPER",
    ("4070", "Ti"): "RTX 4070 Ti", ("4070", "Ti SUPER"): "RTX 4070 Ti SUPER",
    ("4080", ""): "RTX 4080", ("4080", "SUPER"): "RTX 4080 SUPER",
    ("5070", ""): "RTX 5070", ("5070", "Ti"): "RTX 5070 Ti", ("5080", ""): "RTX 5080",
    ("9070", ""): "RX 9070", ("9070", "XT"): "RX 9070 XT", ("9070", "GRE"): "RX 9070 GRE",
}
TARGET = re.compile(r"(?<![0-9])(?:rtx|rx)?\s*(4070|4080|5070|5080|9070)(?![0-9])\s*"
                    r"(ti\s*super|ti\s*s(?![a-z가-힣])|ti|super|슈퍼|s(?![a-z가-힣])|xt|gre)?")
OTHER_GPU = re.compile(r"(?<![0-9a-z])(?:rtx|gtx|rx)?\s*([2-5]0[5-9]0|[67][6-9]00|90[67]0)(?![0-9])(?!\s*x3d)")

SYSTEM = ["완본체", "컴퓨터", "데스크탑", "조립pc", "고사양pc", "게이밍pc", "사무용pc"]
SYSTEM_WEAK = ["본체", "9800x3d", "7800x3d", "라이젠", "i5-", "i7-", "i9-", "울트라7"]  # 그래픽카드/VGA가 있으면 무시
LAPTOP = ["노트북", "랩탑", "게이밍노트북", "리전", "오멘", "프레데터", "헬리오스"]
BUY = ["삽니다", "구매합니다", "구합니다", "매입", "[구매]"]
ACCESSORY = ["박스만", "빈박스", "고장품", "고장난", "부품용", "백플레이트만", "쿨러만", "브라켓만"]
UNOPENED = ["미개봉", "새상품", "새제품"]


def norm(title):
    """6.1 모델 분류용: 소문자, 하이픈·밑줄·괄호·쉼표 → 공백, 연속 공백 1개."""
    return re.sub(r"\s+", " ", re.sub(r"[-_(),]", " ", title.lower())).strip()


def compact(title):
    # 키워드 비교용. 6.1과 달리 기호는 남기고 공백만 지운다("i5-", "[구매]"를 그대로 찾고 "ti 5개월"이 "i5"로 걸리지 않게)
    return re.sub(r"\s+", "", title.lower())


def _suffix(s):
    s = re.sub(r"\s+", "", s or "")
    if s.startswith("ti") and s != "ti":
        return "Ti SUPER"
    return {"": "", "ti": "Ti", "super": "SUPER", "슈퍼": "SUPER", "s": "SUPER", "xt": "XT", "gre": "GRE"}[s]


def is_unopened(title):
    c = compact(title)
    return any(k in c for k in UNOPENED)


def classify(title):
    c = compact(title)
    if any(k in c for k in BUY):
        return None, "buy_post"
    weak_ok = "그래픽카드" not in c and "vga" not in c
    weak_hit = any(k in c.replace("본체만", "") for k in SYSTEM_WEAK)
    if (any(k in c for k in SYSTEM + LAPTOP) or re.search(r"\d{4,5}hx", c)
            or (weak_ok and weak_hit)):
        return None, "system_or_laptop"
    if any(k in c for k in ACCESSORY):
        return None, "accessory_or_broken"
    t = norm(title)
    found = {MODELS.get((m.group(1), _suffix(m.group(2))), "?" + m.group(0)) for m in TARGET.finditer(t)}
    if not found:
        return None, "unclassified"
    rest = TARGET.sub(" ", t)  # 일치 구간을 지운 뒤 다른 GPU 번호를 찾는다 (6.2)
    if len(found) > 1 or OTHER_GPU.search(rest):
        return None, "multi_model"
    model = found.pop()
    return (None, "unclassified") if model.startswith("?") else (model, None)
