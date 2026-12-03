"""
대시보드 해석 문장 생성 (Gemini API) + 검증
------------------------------------------------------------
역할 분담
  - 계산·판정 : build_dashboard.py (지표, 평소 범위, 정상/주의, 주별 현황)
  - 문장 작성 : Gemini (판정 결과를 읽고 결론 1줄 + 상세 해석 작성)
  - 검증     : 이 파일 (숫자, 표현, 판정과의 일치 여부)
검증을 통과하지 못하거나 API 키가 없으면 규칙 기반 요약을 그대로 사용한다.

API 키는 환경 변수 GEMINI_API_KEY에서 읽는다 (GitHub Actions에서는 저장소 Secrets).
"""
import json
import os
import re
import time
import urllib.request

MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
FALLBACK_MODEL = "gemini-3.1-flash-lite"                            # 가볍고 빠른 무료 모델 (기본 모델이 느리거나 혼잡할 때)
TIMEOUT = 120                                                       # 응답 대기 최대 시간(초)
# 시도 계획: (모델, 시도 전 대기 초). 503(서버 혼잡)·시간 초과는 시간을 두고 다시 시도하거나 가벼운 모델로 바꾸면 대부분 해결됨
# 대기 시간을 점점 늘림 (최대 약 4분)
ATTEMPTS = [(MODEL, 0), (FALLBACK_MODEL, 20), (MODEL, 60), (FALLBACK_MODEL, 120)]
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
BANNED = ["때문", "원인", "탓", "인해", "덕분", "초래", "야기"]      # 인과 단정 표현
BANNED_TERMS = ["GMV", "gmv", "AOV", "aov"]                          # 한눈에 안 들어오는 약어 (거래액, 객단가로 표기)
ALWAYS_OK = {1, 2, 3, 4, 6, 12, 30}                                # 지표 정의에 쓰이는 숫자 (1~2점, 30일, 6개월 등)

DEFINITIONS = """\
- 첫 구매 고객 재구매율: 첫 구매 배송 완료 후 30일 이내에 처음 다시 구매한 고객 비율 (첫 구매와 같은 날 주문 제외).
  30일을 지켜봐야 알 수 있어서 기준월(month)이 아니라 repurchase_detail.cohort 달에 배송받은 고객의 값임
- 예상일 초과 도착 비율: 해당 월 배송 완료 주문 중 예상 도착일보다 늦게 도착한 비율
- 1~2점 리뷰 비율: 해당 월 배송 완료 주문 중 리뷰가 1~2점인 비율
- 평소 범위: 최근 6개월 평균 ± 2 × 표준편차. 나쁜 쪽으로 벗어나면 '주의', 그 외는 '정상'
- repurchase_detail.southeast: 남동부 첫 구매 고객 재구매율 (전국 재구매율과 같은 cohort 달 기준, change_pp는 전월 대비 변화)
- late_orders: 예상일 초과 도착 건수 = 예상 도착일보다 늦게 도착한 주문 수 (prev 전월, value 이번 달, change 증감 건수), deliveries는 배송 완료 주문 수
- late_orders_by_state: 이번 달 예상일 초과 도착 건수가 많은 주 상위 5개 (건수, 지연 비율, 전월 값, late_rate_change_pp는 지연 비율의 전월 대비 변화).
  '건수가 많은 주'와 '지연 비율이 크게 오른 주'는 다르다. 지연 비율이 크게 오른 주는 late_rate_change_pp가 큰 순서로만 고른다
- 주문 수: 해당 월 주문 건수 / 거래액: 해당 월 상품 가격 합계 (배송비 제외, 단위 만 헤알). change는 전월 대비 증감, change_pct는 증감률"""

PAST_FINDINGS = """\
- 예상 도착일보다 늦게 도착하면 1~2점 리뷰 비율이 크게 높아졌다
- 첫 구매 배송 기간이 길수록 재구매율이 낮았다
- 1~2점 리뷰를 준 고객은 재구매율이 낮았다
- 위 결과는 관측 데이터 분석이라 인과관계로 단정할 수 없다"""


def build_prompt(payload):
    return f"""당신은 이커머스 회사의 데이터 분석가다. 아래 월간 지표 판정 결과를 읽고,
경영진과 협업 부서가 볼 대시보드의 해석 문장을 작성하라.

[지표 정의]
{DEFINITIONS}

[과거 분석에서 확인된 관련성]
{PAST_FINDINGS}

[이번 달 판정 결과 (JSON)]
{json.dumps(payload, ensure_ascii=False, indent=2)}

[작성 규칙]
1. headline: 이번 달 상태를 개조식 한 줄(60자 이내)로 쓴다. 숫자 없이 무엇이 어떤 상태인지만 쓴다. status가 '주의'인 지표가 있으면 '주의: 예상일 초과 도착 비율과 1~2점 리뷰 비율이 평소 범위를 벗어남'처럼 '주의:'로 시작하고 그 뒤에는 '주의'를 다시 쓰지 않으며, 없으면 '주의'라는 단어를 쓰지 않고 '주요 지표 모두 평소 범위 안에서 정상 유지됨'으로 쓴다.
2. details: 개조식 2~4개. 항목 끝에 마침표를 찍지 않는다.
   - 순서: status가 '주의'인 지표 먼저, 그다음 첫 구매 고객 재구매율 → 예상일 초과 도착 비율 → 1~2점 리뷰 비율 순서
   - 비교는 항상 '전월 대비'라고 쓴다 ('전월보다'라고 쓰지 않는다)
   - 퍼센트와 %p는 소수 둘째 자리까지 쓴다 (예: 10.30%, 0.30%p)
   - '주의'인 지표: '지표 값으로 전월 대비 ○%p 오름(내림) → 의미' 형식으로만 쓴다.
     의미는 어디서 변했나(late_orders_by_state에서 late_rate_change_pp가 가장 큰 주, 큰 순서대로) 또는 무엇과 함께 나타났나를 쓴다.
     예상일 초과 도착 건수가 많은 주를 '지연 비율이 크게 오른 주'로 쓰지 않는다.
     1~2점 리뷰 비율이 예상일 초과 도착 비율과 함께 '주의'이면 의미는 '배송 지연 증가와 함께 나타남'으로 쓴다.
     예: 예상일 초과 도착 비율 17.07%로 전월 대비 3.91%p 오름 → RJ·MG·BA에서 지연 비율이 크게 오름
     예: 1~2점 리뷰 비율 20.48%로 전월 대비 2.53%p 오름 → 배송 지연 증가와 함께 나타남
   - '정상'인 지표: '지표 값으로 전월 대비 ○%p 올랐지만(내렸지만) 평소 범위 안' 형식으로만 쓴다. 해석을 붙이거나 다른 지표와 엮지 않는다.
     예: 첫 구매 고객 재구매율(2월 배송 고객) 0.39%로 전월 대비 0.05%p 내렸지만 평소 범위 안
     position이 '범위보다 낮음'이거나 '범위보다 높음'인 정상 지표는 '평소 범위 안' 대신 '정상 (범위보다 높음)'처럼 쓴다.
   - '다음 달 확정', '확인 가능'처럼 지표 계산 방식을 설명하는 문장은 쓰지 않는다.
   - 평소 범위 경계값, 리뷰 건수처럼 지표 카드에 있는 세부 값은 나열하지 않는다.
3. 숫자는 JSON에 있는 값만 그대로 쓴다. 차이·증감도 직접 계산하지 말고 JSON의 change, change_pp, change_pct 값을 쓴다. 반올림을 바꾸지 않는다. 퍼센트는 % 또는 %p를 붙인다.
4. 원인을 단정하지 않는다. '때문', '원인', '탓', '인해' 같은 표현 대신 '관련', '함께 나타남'을 쓴다.
5. 문장은 '~오름', '~내림', '~평소 범위 안', '~나타남', '~필요' 같은 개조식으로 끝내고, 끝에 '~임'을 붙이지 않는다. 담당 부서나 담당자는 지정하지 않는다.
6. '첫 구매 고객 재구매율'을 말할 때는 '첫 구매 고객 재구매율(12월 배송 고객)'처럼 repurchase_detail.cohort 달을 'N월 배송 고객' 형태로 괄호 안에 밝힌다. '2017-12 배송 고객'처럼 연도를 붙이지 않는다. 기준월의 재구매율처럼 쓰지 않는다.
7. 지표는 JSON의 name에 적힌 한국어 이름 그대로 부르고, 숫자 뒤에는 단위(%, %p, 건, 명, 만 헤알)를 붙인다 (예: 거래액 98.1만 헤알, 주문 수 7,211건). GMV, AOV처럼 한눈에 이해하기 어려운 약어는 쓰지 않는다.
8. 건수 증감은 '120건 증가', '15건 감소'처럼 쓴다. '+120건'처럼 부호를 붙이지 않는다.

[출력 형식]
JSON 하나만 출력한다: {{"headline": "...", "details": ["...", "..."]}}"""


def call_gemini(prompt, api_key, model=MODEL, timeout=TIMEOUT):
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }).encode("utf-8")
    req = urllib.request.Request(
        ENDPOINT.format(model=model), data=body, method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        data = json.loads(res.read().decode("utf-8"))
    text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    return json.loads(text)


# ------------------------------------------------------------------ 검증
def _numbers_in(obj):
    """JSON 안의 모든 숫자 (문자열 속 숫자 포함, 예: '2018-08' → 2018, 8)"""
    if isinstance(obj, bool):
        return []
    if isinstance(obj, (int, float)):
        return [float(obj)]
    if isinstance(obj, str):
        return [float(x) for x in re.findall(r"\d+(?:\.\d+)?", obj)]
    if isinstance(obj, dict):
        return [n for v in obj.values() for n in _numbers_in(v)]
    if isinstance(obj, list):
        return [n for v in obj for n in _numbers_in(v)]
    return []


def _data_numbers(payload):
    """입력 JSON에 실제로 있는 값 (소수 둘째·첫째 자리 반올림까지만 허용, 정수 반올림과 정의용 고정 숫자는 제외)"""
    out = set()
    for n in _numbers_in(payload):
        out.update({round(abs(n), 2), round(abs(n), 1)})
    return out


def allowed_numbers(payload):
    allowed = set(ALWAYS_OK)
    for n in _numbers_in(payload):
        allowed.add(round(abs(n), 2))
        allowed.add(round(abs(n), 1))
        allowed.add(round(abs(n)))
    return allowed


UNITS = ("%p", "%", "건", "명", "만 헤알", "만헤알", "년", "월", "일", "개월", "점", "개", "주", "회", "배")


def _number_without_unit(text):
    """날짜·범위(1~2점)·주 이름이 아닌데 단위 없이 쓴 숫자 (예: '재구매율 0.57(', '주문 수 4331(')"""
    for mt in re.finditer(r"\d[\d,]*(?:\.\d+)?", text):
        before, after = text[:mt.start()], text[mt.end():]
        if before.endswith(("-", ".", "/", "~")) or after.startswith(("-", "~", ".", "/")):
            continue                                       # 2018-03, 2017.12, 1~2점 같은 날짜·범위
        if after.lstrip().startswith(UNITS):
            continue
        return mt.group()
    return None


def mentions_month(text, ym):
    """'2017-12'를 2017년 12월, 2017.12, 2017-12, 12월 배송 고객 등 어떤 형태로든 언급했는지"""
    y, m = ym.split("-")
    m1 = str(int(m))
    pats = [rf"{y}\s*년\s*0?{m1}\s*월", rf"{y}[.\-/]\s*0?{m1}(?!\d)", rf"{y[2:]}\s*년\s*0?{m1}\s*월",
            rf"(?<!\d)0?{m1}\s*월\s*배송\s*고객"]
    return any(re.search(p, text) for p in pats)


METRIC_KEYS = ("repurchase", "late", "low_review")


def _metric_of(detail, payload):
    """해석 항목이 어떤 지표를 말하는지 (항목 앞부분의 지표 이름으로 판단)"""
    head = detail.split("→")[0].strip()
    for k in METRIC_KEYS:
        if head.startswith(payload["metrics"][k]["name"]):
            return k
    return None


def check_claims(details, payload):
    """숫자 없이 쓴 주장 검사: 주 이름, 방향, 판정, 누락. 통과하면 None, 아니면 실패 이유"""
    metrics = payload["metrics"]
    states = {s["state"]: s for s in payload.get("late_orders_by_state", [])}
    ranked = sorted((s for s in states.values() if s.get("late_rate_change_pp") is not None),
                    key=lambda s: -s["late_rate_change_pp"])

    for d in details:
        k = _metric_of(d, payload)
        head = d.split("→")[0]

        # ① 주 이름: '지연 비율이 크게 오름'에 쓴 주는 지연 비율 상승폭 상위 주여야 함
        if "→" in d and "지연 비율" in d.split("→", 1)[1] and ("오름" in d or "오른" in d):
            named = re.findall(r"(?<![A-Za-z])[A-Z]{2}(?![A-Za-z])", d.split("→", 1)[1])   # "BA·MG·RS에서"처럼 한글이 바로 붙어도 찾음
            unknown = [st for st in named if st not in states]
            if unknown:
                return f"표에 없는 주를 씀: {', '.join(unknown)} (late_orders_by_state에 있는 주만 쓸 수 있음)"
            if named:
                cut = ranked[len(named) - 1]["late_rate_change_pp"] - 0.05 if len(ranked) >= len(named) else -999
                wrong = [st for st in named if (states[st]["late_rate_change_pp"] or 0) < max(cut, 0.05)]
                if wrong:
                    top = ", ".join(f"{s['state']}({s['late_rate_change_pp']:+.1f}%p)" for s in ranked[:len(named)])
                    return (f"지연 비율이 크게 오른 주가 아님: {', '.join(wrong)} "
                            f"(late_rate_change_pp 상위는 {top}. 건수가 많은 주와 구분해야 함)")

        if k is None:
            continue
        x = metrics[k]
        chg = x.get("change_pp") or 0
        # ② 방향: 오름/내림이 실제 변화와 같아야 함
        up = ("오름" in head) or ("올랐" in head)
        down = ("내림" in head) or ("내렸" in head)
        if chg > 0 and down and not up:
            return f"{x['name']}은 전월 대비 올랐는데 '내림'으로 씀"
        if chg < 0 and up and not down:
            return f"{x['name']}은 전월 대비 내렸는데 '오름'으로 씀"
        # ③ 판정: 주의 지표는 '→ 의미', 정상 지표는 '평소 범위 안' 또는 '정상 (…)'
        if x["status"] == "주의" and ("→" not in d or "평소 범위 안" in d):
            return f"{x['name']}은 '주의'인데 정상처럼 씀 ('숫자 → 의미' 형식이어야 함)"
        if x["status"] != "주의" and ("→" in d or not ("평소 범위 안" in d or "정상 (" in d)):
            return f"{x['name']}은 '정상'인데 의미를 붙이거나 '평소 범위 안'을 쓰지 않음"

    # ④ 누락: '주의' 지표는 해석 상세에 반드시 있어야 함
    covered = {_metric_of(d, payload) for d in details}
    missing = [metrics[k]["name"] for k in METRIC_KEYS if metrics[k]["status"] == "주의" and k not in covered]
    if missing:
        return f"'주의' 지표가 해석에서 빠짐: {', '.join(missing)}"
    return None


def validate(result, payload):
    """(통과 여부, 실패 이유)"""
    if not isinstance(result, dict) or not isinstance(result.get("headline"), str) \
            or not isinstance(result.get("details"), list) or not result["details"]:
        return False, "출력 형식이 맞지 않음"
    headline, details = result["headline"].strip(), [str(d).strip() for d in result["details"]]
    if len(headline) > 80 or not 1 <= len(details) <= 4:
        return False, "길이 또는 항목 수 초과"

    text = headline + " " + " ".join(details)
    for w in BANNED:
        if w in text:
            return False, f"인과 단정 표현 사용: '{w}'"

    for w in BANNED_TERMS:
        if re.search(rf"(?<![A-Za-z]){w}(?![A-Za-z])", text):
            return False, f"대시보드에 없는 용어 사용: '{w}'"

    if "첫 구매 고객 재구매율" in text and not mentions_month(text, payload["repurchase_detail"]["cohort"]):
        return False, f"재구매율의 배송 완료월({payload['repurchase_detail']['cohort']})을 밝히지 않음"

    if re.search(r"\d{4}\s*(?:[-./]|년)\s*\d{1,2}\s*월?\s*배송\s*고객", text):
        return False, "배송 고객 달을 연도와 함께 씀 ('12월 배송 고객'처럼 'N월 배송 고객' 형태로 써야 함)"
    if any(d.rstrip(". ").endswith("임") for d in details):
        return False, "항목 끝에 '~임'을 붙임 ('평소 범위 안', '오름'처럼 끝내야 함)"

    if "전월보다" in text:
        return False, "'전월보다' 대신 '전월 대비'로 써야 함"
    loose = [n for n in re.findall(r"(\d+(?:\.\d+)?)\s*%", text) if not re.fullmatch(r"\d+\.\d\d", n)]
    if loose:
        return False, f"퍼센트는 소수 둘째 자리까지 써야 함: {loose[0]}% (예: 10.30%)"

    claim = check_claims(details, payload)
    if claim:
        return False, claim

    missing = _number_without_unit(text)
    if missing:
        return False, f"숫자 뒤에 단위가 없음: '{missing}' (%, %p, 건, 명, 만 헤알 중 하나를 붙여야 함)"

    if re.search(r"[+\-−]\s?\d[\d,]*\s*건", text):
        return False, "건수 증감에 부호 사용 ('120건 증가'처럼 써야 함)"

    has_warn = any(m["status"] == "주의" for m in payload["metrics"].values())
    if has_warn != ("주의" in headline):
        return False, "결론 줄의 '주의' 표시가 판정 결과와 다름"
    if has_warn and (not headline.startswith("주의:") or headline.count("주의") > 1):
        return False, "결론 줄은 '주의:'로 시작하고 뒤에서 '주의'를 반복하지 않아야 함"

    allowed = allowed_numbers(payload)
    data_only = _data_numbers(payload)
    for n, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(%p|%)?", text.replace(",", "")):
        v = float(n)
        pool = data_only if unit else allowed     # %·%p가 붙은 숫자는 데이터 값과만 맞춰 봄 (예: '12%p'는 12개월의 12로 통과시키지 않음)
        if not any(abs(v - a) < 0.005 for a in pool):
            return False, f"입력에 없는 숫자 사용: {n}{unit}"
    return True, ""


def generate(payload):
    """(headline, details, 표시 문구) 또는 None (키 없음·모든 시도 실패)
    - 호출 실패(서버 혼잡 등): 잠시 기다렸다가 다시 시도, 마지막에는 다른 모델로 시도
    - 검증 실패: 실패 이유를 알려주고 다시 작성하게 함"""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("[AI 해석] GEMINI_API_KEY 없음 → 규칙 기반 요약 사용")
        return None
    prompt = build_prompt(payload)
    for i, (model, wait) in enumerate(ATTEMPTS, start=1):
        if wait:
            time.sleep(wait)
        try:
            result = call_gemini(prompt, api_key, model)
        except Exception as e:                  # 어떤 오류든 대시보드 생성은 계속
            print(f"[AI 해석] 호출 실패 ({i}회차, {model}): {e}")
            continue
        ok, reason = validate(result, payload)
        if ok:
            print(f"[AI 해석] 검증 통과 ({i}회차, {model})")
            return (result["headline"].strip().rstrip("."), [str(d).strip().rstrip(".") for d in result["details"]],
                    f"AI 해석 ({model}) · 코드 자동 검증 완료")
        print(f"[AI 해석] 검증 실패 ({i}회차, {model}): {reason}")
        print(json.dumps(result, ensure_ascii=False))
        prompt = (build_prompt(payload)
                  + f"\n\n[재작성 요청]\n이전 답변이 검증에 실패했다: {reason}\n작성 규칙을 지켜 다시 작성하라.")
    print("[AI 해석] 모든 시도 실패 → 규칙 기반 요약 사용")
    return None
