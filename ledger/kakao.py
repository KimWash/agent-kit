"""카카오 로컬(키워드 장소 검색)으로 가맹점 업종 추정.

보내는 정보: 가맹점 이름(+ 집 근처 좌표 힌트)만. 키: .env 의 KAKAO_REST_KEY
"""
import json, logging, os, re, urllib.parse, urllib.request

log = logging.getLogger("ledger.kakao")
API = "https://dapi.kakao.com/v2/local/search/keyword.json"
# 검색 우선 지역 (기본: 서울 시청). LEDGER_HOME_XY="경도,위도"
HOME_XY = os.environ.get("LEDGER_HOME_XY", "126.9780,37.5665")

# 카카오 category_name(예: "음식점 > 카페 > 커피전문점") → 가계부 카테고리. 위에서부터 먼저 맞는 것.
RULES = [
    (r"카페|커피|디저트|베이커리|제과", "카페"),
    (r"편의점", "편의점"),
    (r"음식점|식당|분식|패스트푸드|치킨|피자|한식|중식|일식|양식|술집|호프|주점", "식비"),
    (r"대형마트|슈퍼마켓|마트|식료품", "생활"),
    (r"약국|병원|의원|치과|한의원|의료", "의료"),
    (r"학원|교육|서점|도서|문구", "교육"),
    (r"영화|공연|노래|PC방|오락|게임|스포츠|레저|헬스|피트니스|볼링|당구|체육|전시|관광|숙박", "문화/여가"),
    (r"주유|충전소|주차|택시|지하철|버스|교통|렌터카|자전거", "교통"),
    (r"미용|헤어|네일|피부|세탁|생활|철물|인테리어|가구|가전", "생활"),
    (r"백화점|쇼핑|패션|의류|잡화|화장품|아울렛|스포츠용품", "쇼핑"),
    (r"통신|휴대폰", "통신"),
]


def enabled():
    return bool(os.environ.get("KAKAO_REST_KEY"))


def clean_query(merchant):
    q = str(merchant or "")
    q = re.sub(r"\(주\)|㈜|주식회사", "", q)
    q = re.sub(r"\([A-Za-z0-9 .&_-]*\)?$", "", q)   # 틸로그(TILOG) / 은행이 잘라낸 "맥도날드(" 정리
    # PG사 이름 섞인 경우: "토스페이_무신사_TOSS" → 무신사, "Apple_KCP" → Apple
    if re.search(r"[_*]", q):
        parts = [p.strip() for p in re.split(r"[_*]", q) if p.strip()]
        pg = re.compile(r"^(토스페이|TOSS|KCP|이니시스|KG이니시스|나이스|NICE|카카오페이|네이버페이|PAYCO|페이코|다날|KICC|"
                        r"통신판매\(ARS\)|통신판매)$", re.I)
        rest = [p for p in parts if not pg.match(p)]
        q = rest[0] if rest else parts[0]
    return q.strip()


def _search(query, xy=None, radius=None):
    params = {"query": query, "size": 5}
    if xy:
        x, y = xy.split(",")
        params.update({"x": x, "y": y})
        if radius:
            params["radius"] = radius
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": "KakaoAK " + os.environ["KAKAO_REST_KEY"]})
    with urllib.request.urlopen(req, timeout=4) as r:
        return json.load(r).get("documents", [])


def map_category(category_name):
    for pat, cat in RULES:
        if re.search(pat, category_name or ""):
            return cat
    return None


def _norm(s):
    return re.sub(r"[\s()·\-_]", "", str(s)).upper()


# 온라인 결제/기업명: 장소 검색하면 엉뚱한 매장이 걸림 (예: 카카오 → "베니키아호텔카카오")
ONLINE = re.compile(r"^(카카오|KAKAO|네이버|NAVER|쿠팡|COUPANG|토스|TOSS|구글|GOOGLE|애플|APPLE|아마존|AMAZON|"
                    r"넷플릭스|NETFLIX|유튜브|YOUTUBE|ANTHROPIC|OPENAI|PATREON|스팀|STEAM|배달의민족|요기요|11번가|G마켓|"
                    r"지마켓|옥션|SSG|무신사|올리브영온라인|비바리퍼블리카|우아한형제들|카카오페이|네이버페이)", re.I)


def lookup(merchant):
    """→ {'category', 'kakao_category', 'place', 'confidence'} 또는 None"""
    if not enabled():
        return None
    q = clean_query(merchant)
    if len(q) < 2 or ONLINE.match(q.replace(" ", "")):
        return None
    try:
        docs = _search(q, HOME_XY, 20000) or _search(q)   # 집 근처 20km 우선, 없으면 전국
    except Exception as e:
        log.warning("kakao 조회 실패 %r: %s", q, e)
        return None
    for d in docs:
        cat = map_category(d.get("category_name", ""))
        if not cat:
            continue
        pn, nq = _norm(d.get("place_name", "")), _norm(q)
        # 이름이 서로 포함되면 같은 가게로 보고 신뢰도 높게
        # 매장명이 가맹점명으로 '시작'하거나 그 반대일 때만 (지점명 붙는 경우: "원스타임오프 인천시청점")
        close = pn.startswith(nq) or nq.startswith(pn) or (len(nq) >= 4 and nq[:4] == pn[:4])
        return {"category": cat, "kakao_category": d.get("category_name", ""), "place": d.get("place_name", ""),
                "confidence": 0.85 if close else 0.6}
    return None
