"""근거 `quote`가 조건의 기준값(숫자·날짜)을 실제로 담고 있는지 확인한다 (로컬 계산).

모델이 올바른 문장을 quote로 대고도 다른 값을 적으면 (예: quote "평점 3.5점 이상" + `min: 0.5`) 근거 대조만으로는
통과해 버린다. 학생에게 잘못된 "지원 가능"을 보여 주는 가장 나쁜 실패라서, 기준값이 quote 안에 숫자로 나타나는지
검사하고 어긋나면 그 항목을 `unparsed`로 보낸다 (모르면 unparsed).

허용하는 표기 차이: 정수·소수(3.5 ↔ "3.5"), 쉼표("1,000,000"), 한국어 금액 단위(만·천·백·억: "100만원",
"1억 2천만원"), 비율(0.8 ↔ "80%", 1 ↔ "전액", 0.5 ↔ "절반"), 학년 범위("2~4학년" → 2·3·4), 평점 조건의 학점 등급("B0"·"B학점"
→ 3.0, 4.5 만점 환산), 날짜의 월·일(연도 유무, "2월 1일"·"2027.2.1"·"2027-02-01", "2월 1일(월) ~ 10일",
"1월 12(금)", 마감일의 "N월말" → 그 해 N월 말일).
"""

from __future__ import annotations

import calendar
import math
import re

MIN_QUOTE_CHARS = 6  # 공백 제외 최소 길이

# 쉼표는 천 단위 구분자일 때만 숫자의 일부다 ("1,000,000"). "1,2,3학년"은 1·2·3으로 따로 읽는다.
_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_UNIT_TOKEN = re.compile(rf"({_NUM})\s*([백천]?)\s*([만억]?)")
_PERCENT = re.compile(rf"({_NUM})\s*(?:%|퍼센트|프로)")
_RANGE = re.compile(r"(\d+)\s*(?:~|∼|～|-|–|—|부터)\s*(\d+)")

_SMALL = {"": 1, "백": 100, "천": 1000}
_BIG = {"": 1, "만": 10_000, "억": 100_000_000}
_RATIO_WORDS = {"전액": 1.0, "전부": 1.0, "전체": 1.0, "절반": 0.5, "반액": 0.5, "반값": 0.5}

# 조건 타입별 기준값 필드 (여기 없는 필드는 값 검증 대상이 아니다)
_VALUE_KEYS = {
    "grade_level": ("values",),
    "completed_semesters": ("min", "max"),
    "gpa": ("min",),
    "percentile_score": ("min",),
    "credits": ("min",),
    "income": ("max",),
    "age": ("min", "max"),
    "residence": ("min_years",),
    "exclude_if_other_coverage": ("min_ratio",),
    "living_cap": ("max_krw",),
}


def significant_len(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _to_float(s: str) -> float:
    return float(s.replace(",", ""))


def number_candidates(quote: str) -> list[float]:
    """quote가 나타낼 수 있는 수치들 (넉넉하게: 모자라면 정상 항목이 unparsed로 가고, 넘치면 오류가 샌다)."""
    out: list[float] = []
    for m in re.finditer(_NUM, quote):
        out.append(_to_float(m[0]))
    for m in _PERCENT.finditer(quote):
        out.append(_to_float(m[1]) / 100)
    for m in _RANGE.finditer(quote):  # "2~4학년" → 3도 포함
        a, b = int(m[1]), int(m[2])
        if 0 < b - a <= 10:
            out.extend(float(i) for i in range(a, b + 1))
    # 한국어 금액 단위: 연속한 `숫자+단위` 토큰을 합산 ("1억 2천만" = 1억 + 2천만, "1만5천" = 1만 + 5천)
    tokens = list(_UNIT_TOKEN.finditer(quote))
    i = 0
    while i < len(tokens):
        j = i
        total = 0.0
        has_unit = False
        while j < len(tokens) and (j == i or not quote[tokens[j - 1].end():tokens[j].start()].strip()):
            t = tokens[j]
            has_unit |= bool(t[2] or t[3])
            total += _to_float(t[1]) * _SMALL[t[2]] * _BIG[t[3]]
            j += 1
        if has_unit:
            out.append(total)
        i = j
    for word, ratio in _RATIO_WORDS.items():
        if word in quote:
            out.append(ratio)
    return out


def _has_value(value, candidates: list[float]) -> bool:
    return any(math.isclose(value, c, rel_tol=1e-9, abs_tol=1e-9) for c in candidates)


def _numbers(v) -> list[float]:
    if isinstance(v, bool):
        return []
    if isinstance(v, int | float):
        return [float(v)]
    if isinstance(v, list):
        return [n for x in v for n in _numbers(x)]
    if isinstance(v, dict):
        return [n for x in v.values() for n in _numbers(x)]
    return []


def claimed_values(item: dict) -> list[tuple[str, float]]:
    """항목 자신이 주장하는 기준값 `(필드, 값)`. 안쪽 항목(any_of 그룹·중복 규칙)은 각자의 quote로 본다."""
    claims: list[tuple[str, float]] = []
    kind = item.get("type")
    for key in _VALUE_KEYS.get(kind, ()):
        claims += [(key, n) for n in _numbers(item.get(key))]
    if kind in _VALUE_KEYS and isinstance(item.get("overrides"), dict):
        claims += [(f"overrides.{k}", n) for k, v in item["overrides"].items() for n in _numbers(v)]
    amount = item.get("amount")
    if isinstance(amount, dict) and amount.get("kind") in ("fixed_krw", "tuition_ratio"):
        claims += [("amount.value", n) for n in _numbers(amount.get("value"))]
    return claims


_SEMESTER_HINT = re.compile(r"학기|신입생|진학생|\d\s*학년|\d\s*-\s*\d")
_GRADE_RANGE_WORDS = ("이상", "이하")


def _computed_ok(kind, key: str, value: float, quote: str, cands: list[float]) -> bool:
    """quote에 숫자로 안 나오지만 quote에서 계산되는 값 (대학N학기 = N-1 이수, 신입생 = 0 이수,
    "N학년 이상" = 범위 확장). 좁게만 허용한다."""
    if kind == "completed_semesters":
        if not _SEMESTER_HINT.search(quote):
            return False
        if "신입생" in quote and value <= 1:
            return True
        if re.search(r"진학생|\d\s*학년|\d\s*-\s*\d", quote) and 0 <= value <= 12:
            return True  # 학년·학기 표기("2-1 진학생")에서 이수 학기를 계산
        return "학기" in quote and any(abs(value - c) <= 1 for c in cands)  # 대학N학기 → N-1
    return False


# 학점 등급 → 4.5 만점 평점 ("B0"·"B학점"·"‘B’학점"·"평균B+"). 등급 뒤에 "학점·이상·취득" 같은 성적 낱말이나
# 문장 끝·괄호가 와야 한다 ("A유형", "A4 용지", "B형"은 등급이 아니다).
_LETTER_GRADE = re.compile(
    r"(?<![A-Za-z0-9])([A-D])\s*(\+|＋|0|⁰)?\s*['’‘\"“”」』]?\s*(?=학점|이상|취득|$|[)）,/])")
_LETTER_BASE = {"A": 4.0, "B": 3.0, "C": 2.0, "D": 1.0}
# 4.3·4.0 만점 표기나 "B-" 같은 마이너스 등급이 있으면 등급이 어느 만점 기준인지 모른다 → 등급을 읽지 않는다.
_OTHER_SCALE = re.compile(r"4\s*\.\s*[03]\s*(?:점\s*)?(?:만점|기준|/)|/\s*4\s*\.\s*[03](?!\d)"
                          r"|(?<![A-Za-z])[A-D]\s*[-−–]")


def letter_grade_candidates(quote: str) -> list[float]:
    if _OTHER_SCALE.search(quote):
        return []
    return [_LETTER_BASE[m[1]] + (0.5 if m[2] in ("+", "＋") else 0.0)
            for m in _LETTER_GRADE.finditer(quote)]


def value_problems(item: dict, quote: str) -> list[str]:
    """quote에 나타나지 않는 기준값 목록 (비어 있으면 통과)."""
    cands = number_candidates(quote)
    kind = item.get("type")
    if kind == "gpa":
        cands += letter_grade_candidates(quote)
    claims = claimed_values(item)
    if kind == "grade_level" and any(k == "values" for k, _ in claims):
        vals = [v for k, v in claims if k == "values"]
        rest = [(k, v) for k, v in claims if k != "values"]
        # 값 하나 이상이 quote에 있거나 "신입생"이면, 나머지는 "이상·이하" 범위 확장으로 본다
        if "신입생" in quote or (any(_has_value(v, cands) for v in vals)
                               and any(w in quote for w in _GRADE_RANGE_WORDS)):
            claims = rest
    return [f"{k}={v:g}" for k, v in claims
            if not _has_value(v, cands) and not _computed_ok(kind, k, v, quote, cands)]


# --- 날짜 ---

_WEEKDAY = r"\(\s*[월화수목금토일]\s*\)"
# "2월 1일", "1월 12(금)"처럼 "일"이 빠지고 요일 괄호가 붙은 것도
_MD_KO = re.compile(rf"(\d{{1,2}})\s*월\s*(\d{{1,2}})\s*(?:일|(?={_WEEKDAY}))")
_MD_KO_TAIL = re.compile(  # "2월 1일(월) ~ 10일" — 뒤쪽 날짜는 월을 앞에서 물려받는다
    rf"(\d{{1,2}})\s*월\s*\d{{1,2}}\s*일(?:{_WEEKDAY}|[^\d월]){{0,12}}?[~∼～\-–—]\s*(\d{{1,2}})\s*일")
_MONTH_END = re.compile(r"(?<!\d)(\d{1,2})\s*월\s*말")  # "N월말까지" → 그 달 말일 (마감 `end`에만)
_YMD_SEP = re.compile(r"\d{4}\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})")
_MD_SEP = re.compile(r"(?<![\d.])(\d{1,2})\s*[./]\s*(\d{1,2})(?![\d.])")


def date_candidates(quote: str) -> set[tuple[int, int]]:
    out = {(int(m[1]), int(m[2])) for m in _MD_KO.finditer(quote)}
    out |= {(int(m[1]), int(m[2])) for m in _YMD_SEP.finditer(quote)}
    out |= {(int(m[1]), int(m[2])) for m in _MD_SEP.finditer(quote)}
    out |= {(int(m[1]), int(m[2])) for m in _MD_KO_TAIL.finditer(quote)}
    return out


def _month_end_ok(year: int, month: int, day: int, quote: str) -> bool:
    """마감일 `N월말(까지)` = 그 해 N월의 말일만 (윤년 반영). 시작일에는 쓰지 않는다."""
    if not 1 <= month <= 12:
        return False
    return (day == calendar.monthrange(year, month)[1]
            and any(int(m[1]) == month for m in _MONTH_END.finditer(quote)))


def schedule_problems(step: dict, quote: str) -> list[str]:
    cands = date_candidates(quote)
    bad = []
    for key in ("start", "end"):
        value = step.get(key)
        if not isinstance(value, str) or not value:
            continue
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", value)
        if m is None or ((int(m[2]), int(m[3])) not in cands
                         and not (key == "end" and _month_end_ok(int(m[1]), int(m[2]), int(m[3]), quote))):
            bad.append(f"{key}={value[:10]}")
    return bad
