"""카드/은행 푸시 알림 → 거래 정보 추출.

1단계: 정규식(rules) — 금액/종류는 여기서 거의 확정.
2단계: LLM(선택) — 가맹점·카테고리·애매한 종류 판단. 실패하면 규칙 결과만 사용.
"""
import json, os, re, logging

log = logging.getLogger("ledger.parse")

EXPENSE_CATS = ["식비", "카페", "편의점", "교통", "쇼핑", "생활", "통신", "주거", "구독", "대출이자",
                "의료", "교육", "문화/여가", "경조사", "기타"]
INCOME_CATS = ["급여/알바", "장학금", "용돈", "외주", "이자", "환급", "기타수입"]
OTHER_CATS = ["이체", "카드대금", "취소", "무시"]
CATEGORIES = EXPENSE_CATS + INCOME_CATS + OTHER_CATS
KINDS = ["expense", "income", "transfer", "cancel", "ignore"]

AMOUNT_RE = re.compile(r"(?<![\d,])(\d{1,3}(?:,\d{3})+|\d+)\s*원")
NOT_TX_AMOUNT = re.compile(r"(누적|잔액|한도|잔고|사용가능|이용가능|합계)\s*[:：]?\s*$")
CARD_WORDS = re.compile(r"(신한|KB|국민|현대|삼성|롯데|하나|우리|NH|농협|BC|비씨|씨티|카카오뱅크|토스|케이뱅크)\s*(체크)?카드")

KEYWORD_CATS = [
    (r"생협|소비자생활협동|대학교소비|학생식당|학식", "식비"),
    (r"스타벅스|투썸|이디야|메가|컴포즈|빽다방|폴바셋|커피|카페|coffee", "카페"),
    (r"GS25|CU|씨유|세븐일레븐|이마트24|편의점", "편의점"),
    (r"택시|카카오T|티머니|버스|지하철|코레일|KTX|SRT|주유|쏘카|따릉이", "교통"),
    (r"배달의민족|배민|쿠팡이츠|요기요|맥도날드|버거킹|롯데리아|맘스터치|식당|김밥|분식|치킨|피자", "식비"),
    (r"쿠팡|네이버페이|11번가|G마켓|지마켓|무신사|올리브영|다이소|이마트|홈플러스|롯데마트", "쇼핑"),
    (r"넷플릭스|유튜브|YouTube|스포티파이|Spotify|멜론|Apple|애플|구글|Google|Claude|Anthropic|OpenAI|ChatGPT|노션|Notion", "구독"),
    (r"SKT|KT|LG\s*U\+|LGU|알뜰폰|통신", "통신"),
    (r"병원|의원|약국|치과|한의원", "의료"),
    (r"CGV|메가박스|롯데시네마|노래|PC방|피시방|공연|티켓", "문화/여가"),
    (r"서점|교보|yes24|예스24|알라딘|인프런|학원|토익", "교육"),
]


def own_names():
    return [n.strip() for n in os.environ.get("LEDGER_OWN_NAMES", "").split(",") if n.strip()]


def _amounts(text):
    out = []
    for m in AMOUNT_RE.finditer(text):
        before = text[max(0, m.start() - 8):m.start()]
        if NOT_TX_AMOUNT.search(before):
            continue
        out.append(int(m.group(1).replace(",", "")))
    return out


def _guess_merchant(text):
    t = AMOUNT_RE.sub(" ", text)
    t = re.sub(r"\d{1,2}/\d{1,2}|\d{1,2}:\d{2}|\(\d{3,4}\)|\d{4}\*+|\*+\d+", " ", t)
    t = CARD_WORDS.sub(" ", t)
    t = re.sub(r"\[.*?\]|승인취소|승인|결제|일시불|할부\s*\d*개?월?|(잔여)?한도.*|누적.*|잔액.*|체크|신용|사용|"
               r"입금|출금|님에게|에게|보냈어요|받았어요|완료|님|원|→|->", " ", t)
    for n in own_names():
        t = t.replace(n, " ")
    t = re.sub(r"[A-Za-z가-힣]\*[A-Za-z가-힣]", " ", t)  # 홍*동 같은 마스킹 이름
    t = re.sub(r"\(\s*\)", " ", t)
    toks = [re.sub(r"\s{2,}", " ", x).strip(" |,:·-()") for x in re.split(r"[\n|]|\s{3,}", t)]
    toks = [x for x in toks if len(x) >= 2 and not re.fullmatch(r"[\d\s\W]+", x)]
    return max(toks, key=len)[:40] if toks else ""


def _keyword_cat(merchant, text):
    s = f"{merchant} {text}"
    for pat, cat in KEYWORD_CATS:
        if re.search(pat, s, re.I):
            return cat
    return None


# ---------------- 형식별 전용 파서 (실제 알림 샘플 기반) ----------------
def _ts(md, hm, sep):
    """'11/15','23:20' → 올해 기준 ISO. 미래 월이면 작년으로."""
    from datetime import datetime, timedelta
    try:
        mo, d = (int(x) for x in md.split(sep))
        h, mi = (int(x) for x in hm.split(":"))
        now = datetime.now()
        dt = datetime(now.year, mo, d, h, mi)
        if dt > now + timedelta(days=1):   # 1/1에 받은 12/31 결제 등
            dt = dt.replace(year=now.year - 1)
        return dt.isoformat(timespec="seconds")
    except ValueError:
        return None


# 하나카드: 제목 "정상승인" / 본문 "(1*2*)홍*동님 11/15 23:20/일시불/승인/12,300원/네이버페이/누적이용금액 345,678원"
HANA_RE = re.compile(
    r"\((?P<card>[\d*]+)\)\s*(?P<name>\S+?)님\s+(?P<md>\d{1,2}/\d{1,2})\s+(?P<hm>\d{1,2}:\d{2})\s*/"
    r"\s*(?P<plan>[^/]+?)\s*/\s*(?P<status>[^/]+?)\s*/\s*(?P<amt>[\d,]+)원\s*/\s*(?P<merchant>.+?)\s*(?:/\s*누적|$)")

# 신한은행(SOL): 제목 "입금"/"출금" / 본문 "1,000원 홍길동 메인통장(1234)\n11.16 13:46"
SHINHAN_RE = re.compile(
    r"(?:^|\n)\s*(?P<amt>[\d,]+)원[ \t]+(?P<party>[^\n]+?)[ \t]+(?P<acct>\S+)\((?P<last4>\d{4})\)\s*\n?\s*"
    r"(?P<md>\d{1,2}\.\d{1,2})\s+(?P<hm>\d{1,2}:\d{2})")


# 카카오페이 (제목 / 본문)
#  송금: "송금이 완료되었어요" / "신한 1234 (홍*동)계좌로 1,000원을 송금했어요.\n수수료 : 무료"
#  충전: "13,000원 충전이 완료되었어요" / "- 충전계좌 : 저축 5678"
#  결제: "결제가 완료되었어요" / "주식회사 카카오에서 700원을 결제했어요."
KP_SEND_RE = re.compile(r"(?P<bank>\S+)\s+(?P<acct>\d{3,4})\s*\((?P<name>[^)]+)\)\s*계좌로\s*(?P<amt>[\d,]+)원을\s*송금")
KP_CHARGE_RE = re.compile(r"(?P<amt>[\d,]+)원\s*충전이\s*완료")
KP_PAY_RE = re.compile(r"(?P<merchant>.+?)에서\s*(?P<amt>[\d,]+)원(?:을|이)?\s*(?P<what>결제|취소)")


def _mask_is_me(masked):
    """'최*민' 같은 마스킹 이름이 본인 이름과 맞는지 (첫 글자·끝 글자·길이)."""
    m = masked.strip()
    for n in own_names():
        if len(n) == len(m) and n[0] == m[0] and n[-1] == m[-1]:
            return True
    return False


def _clean_merchant(s):
    return re.sub(r"^\s*(주식회사|\(주\)|㈜)\s*|\s*(주식회사|\(주\)|㈜)\s*$", "", s).strip()


def format_parse(app, title, body):
    text = f"{title}\n{body}"
    m = KP_SEND_RE.search(text)
    if m:
        amt = int(m["amt"].replace(",", ""))
        me = _mask_is_me(m["name"])
        r = {"amount": amt, "merchant": f"{m['name']} ({m['bank']} {m['acct']})", "account": "카카오페이",
             "format": "kakaopay"}
        if me:
            r.update(kind="transfer", category="이체", confidence=0.9, note="카카오페이 → 본인 계좌 송금")
        else:
            r.update(kind="expense", category="기타", confidence=0.55, note="카카오페이 송금 (지출/이체 확인)")
        return r
    m = KP_CHARGE_RE.search(text)
    if m:
        src = re.search(r"충전계좌\s*:\s*(.+)", text)
        return {"kind": "transfer", "amount": int(m["amt"].replace(",", "")), "category": "이체",
                "merchant": f"카카오페이머니 충전 ({src.group(1).strip() if src else '?'})",
                "account": "카카오페이", "confidence": 0.95, "format": "kakaopay", "note": "충전 = 내 돈 이동"}
    m = KP_PAY_RE.search(body)
    if m and re.search(r"결제|취소", title):
        merchant = _clean_merchant(m["merchant"])
        cancel = m["what"] == "취소" or "취소" in title
        r = {"kind": "cancel" if cancel else "expense", "amount": int(m["amt"].replace(",", "")),
             "merchant": merchant, "account": "카카오페이", "format": "kakaopay", "confidence": 0.9}
        r["category"] = "취소" if cancel else (_keyword_cat(merchant, "") or "기타")
        if r["category"] == "기타":
            r["confidence"] = 0.75
        return r

    m = HANA_RE.search(body)
    if m:
        cancel = re.search(r"취소", m["status"] + title)
        merchant = m["merchant"].strip()
        im = re.search(r"(\d+)\s*개월", m["plan"])
        r = {"kind": "cancel" if cancel else "expense", "amount": int(m["amt"].replace(",", "")),
             "merchant": merchant, "account": f"하나카드({m['card']})",
             "ts": _ts(m["md"], m["hm"], "/"), "confidence": 0.95, "format": "hana",
             "installments": int(im.group(1)) if im else 0,
             "note": f"하나카드 {m['plan']}"}
        r["category"] = "취소" if cancel else (_keyword_cat(merchant, "") or "기타")
        if r["category"] == "기타":
            r["confidence"] = 0.75   # 금액은 확실, 카테고리만 모름 → LLM이 있으면 보정
        return r

    m = SHINHAN_RE.search(body)
    if m and re.search(r"입금|출금", title):
        party, amt = m["party"].strip(), int(m["amt"].replace(",", ""))
        r = {"amount": amt, "merchant": party, "account": f"신한 {m['acct']}({m['last4']})",
             "ts": _ts(m["md"], m["hm"], "."), "format": "shinhan"}
        mine = any(n and n == party.replace(" ", "") for n in own_names())
        if "입금" in title:
            if mine:
                r.update(kind="transfer", category="이체", confidence=0.9, note="본인 명의 입금 → 이체")
            else:
                cat = ("장학금" if re.search(r"장학", party) else "이자" if re.search(r"이자|결산", party) else
                       "급여/알바" if re.search(r"급여|월급|근로", party) else "기타수입")
                r.update(kind="income", category=cat, confidence=0.9 if cat != "기타수입" else 0.75)
        else:
            if mine:
                r.update(kind="transfer", category="이체", confidence=0.9, note="본인 계좌로 출금 → 이체")
            elif CARD_WORDS.search(party) or re.search(r"카드$|카드\s|대금", party):
                r.update(kind="transfer", category="카드대금", confidence=0.9, note="카드사로 출금 → 카드대금")
            elif re.fullmatch(r"[A-Za-z]?\d{9,}", party.replace(" ", "")):
                # 숫자만 = 대출계좌 이자 자동출금 (LEDGER_LOANS="1111=전세대출 이자,2222=..." 로 이름 지정)
                last4 = re.sub(r"\D", "", party)[-4:]
                loans = dict(x.split("=", 1) for x in os.environ.get("LEDGER_LOANS", "").split(",") if "=" in x)
                name = loans.get(last4, f"대출이자 (…{last4})")
                cat = "주거" if "전세" in name else "대출이자"
                r.update(kind="expense", merchant=name, category=cat, confidence=0.9, note="대출계좌 자동출금")
            elif re.search(r"체크", party):
                r.update(kind="expense", category="기타", confidence=0.6)
            else:
                # 사람/가게로 송금: 지출인지 이체인지 사람이 판단
                r.update(kind="expense", category=_keyword_cat(party, "") or "기타", confidence=0.55)
        return r
    return None


def rule_parse(app, title, body):
    fp = format_parse(app, title, body)
    if fp:
        return fp
    text = f"{title}\n{body}".strip()
    amts = _amounts(text)
    amount = amts[0] if amts else None
    r = {"kind": None, "amount": amount, "merchant": "", "category": None,
         "account": (CARD_WORDS.search(text).group(0) if CARD_WORDS.search(text) else app or ""),
         "confidence": 0.0}

    if re.search(r"광고|이벤트|혜택|쿠폰|포인트\s*적립|당첨|\(광고\)", text) and not re.search(r"승인|입금|출금", text):
        r.update(kind="ignore", category="무시", confidence=0.8)
        return r
    if amount is None:
        r.update(kind="ignore", category="무시", confidence=0.5)
        return r

    if re.search(r"승인\s*취소|취소\s*승인|결제\s*취소|취소", text):
        r.update(kind="cancel", category="취소", confidence=0.85)
    elif re.search(r"입금|받았|들어왔", text):
        r.update(kind="income", confidence=0.8)
        for n in own_names():
            if n and n in text.replace(" ", "") and re.search(r"이체|송금|입금", text):
                r.update(kind="transfer", category="이체", confidence=0.6)
    elif re.search(r"출금|이체|송금|보냈", text):
        if re.search(r"카드\s*(결제)?대금|결제대금|카드값|청구", text):
            r.update(kind="transfer", category="카드대금", confidence=0.85)
        elif re.search(r"체크카드|체크\s*결제", text):
            r.update(kind="expense", confidence=0.8)   # 체크카드 사용 → 카드앱 알림과 중복 처리됨
        elif any(n and n in text for n in own_names()):
            r.update(kind="transfer", category="이체", confidence=0.7)
        else:
            r.update(kind="expense", confidence=0.5)   # 사람에게 보낸 돈: 지출일 수도, 이체일 수도
    elif re.search(r"승인|결제|사용|일시불|할부", text):
        r.update(kind="expense", confidence=0.85)
    else:
        r.update(kind="expense", confidence=0.3)

    if r["kind"] in ("expense", "income", "cancel"):
        r["merchant"] = _guess_merchant(text)
    if r["kind"] == "expense":
        r["category"] = _keyword_cat(r["merchant"], text) or "기타"
        if r["category"] == "기타":
            r["confidence"] = min(r["confidence"], 0.6)
    elif r["kind"] == "income":
        r["category"] = ("장학금" if re.search(r"장학", text) else
                         "이자" if re.search(r"이자", text) else
                         "급여/알바" if re.search(r"급여|월급|근로", text) else "기타수입")
    return r


# ---------------- LLM ----------------
SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": KINDS},
        "amount": {"type": "integer"},
        "merchant": {"type": "string"},
        "category": {"type": "string", "enum": CATEGORIES},
        "account": {"type": "string"},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["kind", "amount", "merchant", "category", "account", "confidence", "reason"],
    "additionalProperties": False,
}

SYSTEM = """너는 한국 카드사/은행 앱 푸시 알림을 가계부 거래 1건으로 분류한다.
- kind: expense(결제·지출), income(입금·수입), transfer(본인 계좌 간 이체, 카드대금 출금, 저축/투자 이동), cancel(결제 취소·환불), ignore(광고·공지·잔액안내 등 거래 아님)
- amount: 이번 거래 금액(원, 정수). 누적/잔액/한도 금액은 절대 쓰지 마라. 거래가 아니면 0.
- merchant: 가맹점 또는 상대방 이름. 카드사명·마스킹된 본인 이름(예: 최*민)은 가맹점이 아니다.
- category: 목록 중 하나. 지출이면 지출 카테고리, 수입이면 수입 카테고리, transfer는 이체/카드대금, cancel은 취소, ignore는 무시.
- account: 카드/계좌 이름(예: 신한카드 1234).
- confidence: 0~1. 애매하면 낮게.
- reason: 판단 근거 한 줄.
힌트로 주어지는 정규식 결과는 틀릴 수 있다. 원문을 우선하라."""

_client = None


def _get_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic(timeout=float(os.environ.get("LEDGER_LLM_TIMEOUT", "20")), max_retries=1)
    return _client


def llm_enabled():
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def llm_parse(app, title, body, hint):
    import anthropic
    names = ", ".join(own_names()) or "(미설정)"
    user = (f"앱: {app}\n제목: {title}\n본문:\n{body}\n\n"
            f"사용자 본인 이름: {names}\n정규식 힌트: {json.dumps(hint, ensure_ascii=False)}")
    try:
        resp = _get_client().beta.messages.create(
            model=os.environ.get("LEDGER_MODEL", "claude-opus-5-5"),
            max_tokens=2048,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        )
    except anthropic.AuthenticationError:
        log.error("LLM: API 키가 잘못됨")
        return None
    except anthropic.RateLimitError:
        log.warning("LLM: rate limited")
        return None
    except anthropic.APIStatusError as e:
        log.warning("LLM API error %s: %s", e.status_code, e.message)
        return None
    except anthropic.APIConnectionError as e:
        log.warning("LLM 연결 실패: %s", e)
        return None
    if resp.stop_reason in ("refusal", "max_tokens"):
        log.warning("LLM stop_reason=%s", resp.stop_reason)
        return None
    text = next((b.text for b in resp.content if b.type == "text"), None)
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        log.warning("LLM JSON parse 실패: %r", text[:200])
        return None


def parse(app, title, body):
    """최종 결과 + review 여부 반환."""
    rule = rule_parse(app, title, body)
    result, source = dict(rule), "rule"
    # 금액조차 없는 알림(공지 등), 전용 파서로 확실히 읽힌 알림은 LLM 호출 생략
    if llm_enabled() and rule["amount"] and rule["confidence"] < 0.9:
        llm = llm_parse(app, title, body, rule)
        if llm:
            source = "llm"
            disagree = rule["amount"] is not None and llm["amount"] != rule["amount"]
            result = {k: llm[k] for k in ("kind", "amount", "merchant", "category", "account", "confidence")}
            result["note"] = llm.get("reason", "")
            for k in ("ts", "installments"):
                if rule.get(k):
                    result[k] = rule[k]
            if disagree:
                result["confidence"] = min(result["confidence"], 0.4)
                result["note"] += f" | 정규식 금액 {rule['amount']}과 불일치"
    if result.get("amount") is None:
        result["amount"] = 0
    review = (result["kind"] != "ignore" and result["confidence"] < 0.7) or \
             (result["kind"] == "expense" and not result.get("merchant"))
    result["source"] = source
    result["review"] = int(bool(review))
    return result
