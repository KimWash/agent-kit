"""거래 1건이 들어올 때 보여줄 소비 인사이트.

규칙 기반 후보를 우선순위와 함께 만들고 상위 2개를 고른다.
API 키가 있으면 LLM이 후보 + 통계를 보고 한 줄 코멘트를 다듬는다 (실패 시 규칙 결과 그대로).
"""
import calendar, json, logging, os, statistics
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger("ledger.insights")
BASE = Path(__file__).resolve().parent
COUNTED = "dup_of IS NULL AND canceled_by IS NULL"

# 선택 소비(줄일 여지가 있는) 카테고리
DISCRETIONARY = {"카페", "편의점", "쇼핑", "문화/여가", "식비"}
DELIVERY = ("배달의민족", "배민", "쿠팡이츠", "요기요")


def won(n):
    n = int(n)
    if abs(n) >= 100_000:
        man = n / 10_000
        return f"{man:,.0f}만원" if abs(man) >= 10 else f"{man:,.1f}만원"
    return f"{n:,}원"


def budgets():
    f = BASE / "budgets.json"
    try:
        b = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return {"month_total": 0, "categories": {}}
    return {"month_total": int(b.get("month_total") or 0),
            "categories": {k: int(v) for k, v in (b.get("categories") or {}).items() if v}}


def _q(c, sql, args=()):
    return c.execute(sql, args).fetchone()[0] or 0


def context(c, tx):
    """거래 시점 기준 통계."""
    ts = datetime.fromisoformat(tx["ts"])
    m0 = ts.replace(day=1, hour=0, minute=0, second=0)
    m1 = (m0 + timedelta(days=32)).replace(day=1)
    pm0 = (m0 - timedelta(days=1)).replace(day=1)
    d0 = ts.replace(hour=0, minute=0, second=0)
    w0 = d0 - timedelta(days=d0.weekday())
    iso = lambda d: d.isoformat()
    exp = f"kind='expense' AND {COUNTED}"
    cat, mer = tx.get("category") or "기타", tx.get("merchant") or ""
    days_in = calendar.monthrange(ts.year, ts.month)[1]
    same_day_prev = pm0 + timedelta(days=min(ts.day, calendar.monthrange(pm0.year, pm0.month)[1]))

    ctx = {
        "day": ts.day, "days_in_month": days_in, "hour": ts.hour,
        "today": _q(c, f"SELECT SUM(amount) FROM tx WHERE {exp} AND ts>=? AND ts<?", (iso(d0), iso(d0 + timedelta(days=1)))),
        "month": _q(c, f"SELECT SUM(amount) FROM tx WHERE {exp} AND ts>=? AND ts<?", (iso(m0), iso(m1))),
        "prev_month_same_day": _q(c, f"SELECT SUM(amount) FROM tx WHERE {exp} AND ts>=? AND ts<?", (iso(pm0), iso(same_day_prev))),
        "prev_month": _q(c, f"SELECT SUM(amount) FROM tx WHERE {exp} AND ts>=? AND ts<?", (iso(pm0), iso(m0))),
        "cat_month": _q(c, f"SELECT SUM(amount) FROM tx WHERE {exp} AND category=? AND ts>=? AND ts<?", (cat, iso(m0), iso(m1))),
        "cat_month_n": _q(c, f"SELECT COUNT(*) FROM tx WHERE {exp} AND category=? AND ts>=? AND ts<?", (cat, iso(m0), iso(m1))),
        "cat_prev_month": _q(c, f"SELECT SUM(amount) FROM tx WHERE {exp} AND category=? AND ts>=? AND ts<?", (cat, iso(pm0), iso(m0))),
        "cat_week_n": _q(c, f"SELECT COUNT(*) FROM tx WHERE {exp} AND category=? AND ts>=?", (cat, iso(w0))),
        "cat_today_n": _q(c, f"SELECT COUNT(*) FROM tx WHERE {exp} AND category=? AND ts>=? AND ts<?", (cat, iso(d0), iso(d0 + timedelta(days=1)))),
        "mer_month_n": _q(c, f"SELECT COUNT(*) FROM tx WHERE {exp} AND merchant=? AND ts>=? AND ts<?", (mer, iso(m0), iso(m1))) if mer else 0,
        "mer_month": _q(c, f"SELECT SUM(amount) FROM tx WHERE {exp} AND merchant=? AND ts>=? AND ts<?", (mer, iso(m0), iso(m1))) if mer else 0,
        "small_week_n": _q(c, f"SELECT COUNT(*) FROM tx WHERE {exp} AND amount<10000 AND ts>=?", (iso(w0),)),
        "small_week": _q(c, f"SELECT SUM(amount) FROM tx WHERE {exp} AND amount<10000 AND ts>=?", (iso(w0),)),
        "late_month_n": _q(c, f"SELECT COUNT(*) FROM tx WHERE {exp} AND CAST(substr(ts,12,2) AS INT) BETWEEN 0 AND 4 "
                              f"AND ts>=? AND ts<?", (iso(m0), iso(m1))),
        "delivery_month_n": sum(_q(c, f"SELECT COUNT(*) FROM tx WHERE {exp} AND merchant LIKE ? AND ts>=? AND ts<?",
                                   (f"%{d}%", iso(m0), iso(m1))) for d in DELIVERY),
    }
    hist = [r[0] for r in c.execute(f"SELECT amount FROM tx WHERE {exp} AND category=? AND ts>=? AND id<>?",
                                     (cat, iso(ts - timedelta(days=90)), tx["id"]))]
    ctx["cat_median_90d"] = statistics.median(hist) if len(hist) >= 5 else None
    # 정기결제 추정: 지난 2개월 각각 같은 가맹점, 금액 ±10%
    ctx["recurring"] = False
    if mer and tx["amount"]:
        hits = 0
        for k in (1, 2):
            a = (m0 - timedelta(days=1)).replace(day=1) if k == 1 else ((m0 - timedelta(days=1)).replace(day=1) - timedelta(days=1)).replace(day=1)
            b = (a + timedelta(days=32)).replace(day=1)
            if _q(c, f"SELECT COUNT(*) FROM tx WHERE {exp} AND merchant=? AND amount BETWEEN ? AND ? AND ts>=? AND ts<?",
                  (mer, tx["amount"] * 0.9, tx["amount"] * 1.1, iso(a), iso(b))):
                hits += 1
        ctx["recurring"] = hits == 2
    ctx["pace"] = round(ctx["month"] / max(ts.day, 1) * days_in) if ctx["month"] else 0
    return ctx


def rule_insights(tx, ctx):
    """(우선순위, 문장) 후보. 숫자가 클수록 중요."""
    out = []
    cat, mer, amt = tx.get("category") or "기타", tx.get("merchant") or "", tx["amount"]
    n = int(tx.get("installments") or 0)
    if n > 1:
        # 보통 다음 달 청구부터 n회 → 마지막 청구월
        ts = datetime.fromisoformat(tx["ts"])
        y, mo = divmod(ts.month - 1 + n, 12)
        out.append((88, f"💳 할부 {n}개월 · 월 약 {won(round(amt / n))} ({ts.year + y}-{mo + 1:02d}까지)"))
    b = budgets()
    if b["categories"].get(cat):
        ratio = ctx["cat_month"] / b["categories"][cat]
        if ratio >= 1:
            out.append((95, f"🚨 {cat} 예산 초과 ({won(ctx['cat_month'])} / {won(b['categories'][cat])})"))
        elif ratio >= 0.8:
            out.append((85, f"⚠️ {cat} 예산 {ratio:.0%} 사용 · 남은 {won(b['categories'][cat] - ctx['cat_month'])}"))
    if b["month_total"]:
        ratio = ctx["month"] / b["month_total"]
        day_ratio = ctx["day"] / ctx["days_in_month"]
        if ratio >= 1:
            out.append((94, f"🚨 이번 달 예산 초과 ({won(ctx['month'])})"))
        elif ratio > day_ratio + 0.15:
            out.append((80, f"⚠️ 예산 {ratio:.0%} 사용했는데 달은 {day_ratio:.0%} 지남"))
    if ctx["cat_median_90d"] and amt >= max(ctx["cat_median_90d"] * 3, 20000):
        out.append((75, f"📈 평소 {cat} 결제의 {amt / ctx['cat_median_90d']:.0f}배"))
    if ctx["hour"] <= 4 and cat in DISCRETIONARY:
        out.append((70, f"🌙 새벽 {cat} 결제 · 이번 달 새벽 결제 {ctx['late_month_n']}번째"))
    if ctx["recurring"]:
        out.append((65, f"🔁 매달 나가는 결제로 보여요 · 아직 쓰는 서비스인지 확인"))
    if cat in ("카페", "편의점") and ctx["cat_today_n"] >= 2:
        out.append((62, f"☕ 오늘 {cat} {ctx['cat_today_n']}번째"))
    elif cat in DISCRETIONARY and ctx["cat_week_n"] >= 4:
        out.append((55, f"🔂 이번 주 {cat} {ctx['cat_week_n']}번째 · 이번 달 {cat} {won(ctx['cat_month'])}"))
    if any(d in mer for d in DELIVERY) and ctx["delivery_month_n"] >= 4:
        out.append((60, f"🛵 이번 달 배달 {ctx['delivery_month_n']}번째"))
    if ctx["small_week_n"] >= 7 and amt < 10000:
        out.append((50, f"🪙 이번 주 1만원 미만 결제 {ctx['small_week_n']}번 · 합계 {won(ctx['small_week'])}"))
    if ctx["mer_month_n"] >= 3 and cat in DISCRETIONARY:
        out.append((48, f"🏪 {mer} 이번 달 {ctx['mer_month_n']}번째 · {won(ctx['mer_month'])}"))
    # 이번 결제로 지난달 카테고리 전체를 '처음' 넘었을 때만
    if (ctx["cat_prev_month"] and ctx["cat_month"] > ctx["cat_prev_month"] >= ctx["cat_month"] - amt
            and ctx["day"] < ctx["days_in_month"]):
        out.append((58, f"📊 {cat} 벌써 지난달 전체({won(ctx['cat_prev_month'])}) 넘음"))
    # 과거 기록이 적어도 잡히는 큰 선택소비
    if amt >= 100_000 and cat in DISCRETIONARY and not any(s.startswith("📈") for _, s in out):
        share = amt / ctx["cat_month"] if ctx["cat_month"] else 1
        out.append((72, f"💳 큰 결제 · 이번 달 {cat}의 {share:.0%}가 이 한 건"))
    # 항상 들어가는 요약 줄 (우선순위 낮음)
    if ctx["prev_month_same_day"]:
        diff = ctx["month"] - ctx["prev_month_same_day"]
        arrow = "▲" if diff > 0 else "▼"
        out.append((20, f"📅 이번 달 {won(ctx['month'])} (지난달 같은 날보다 {arrow}{won(abs(diff))})"))
    else:
        out.append((20, f"📅 오늘 {won(ctx['today'])} · 이번 달 {won(ctx['month'])}"
                         + (f" · 이 속도면 월 {won(ctx['pace'])}" if ctx["day"] >= 5 else "")))
    return sorted(out, key=lambda x: -x[0])


SYSTEM = """너는 대학생 사용자의 소비 코치다. 방금 결제 1건과 이번 달 통계, 규칙으로 찾은 신호를 받는다.
알림 한 줄(45자 이내, 이모지 1개로 시작)로 가장 쓸모 있는 인사이트를 한국어로 말해라.
- 숫자 근거를 포함. 훈계·잔소리 금지, 담백하게. 필요한 지출(교통·통신·의료·교육·주거)은 굳이 지적하지 말 것.
- 특별한 신호가 없으면 이번 달 흐름을 짧게.
문장만 출력."""


def llm_line(tx, ctx, rules):
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return None
    if os.environ.get("LEDGER_LLM_INSIGHTS", "1") == "0":
        return None
    import anthropic
    from parse import _get_client
    payload = {"거래": {k: tx.get(k) for k in ("ts", "amount", "merchant", "category")},
               "통계": ctx, "규칙신호": [s for _, s in rules[:4]], "예산": budgets()}
    try:
        resp = _get_client().beta.messages.create(
            model=os.environ.get("LEDGER_MODEL", "claude-opus-5-5"),
            max_tokens=1024,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM,
            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)}],
            output_config={"effort": "low"},
        )
    except anthropic.APIStatusError as e:
        log.warning("insight LLM %s: %s", e.status_code, e.message)
        return None
    except anthropic.APIConnectionError as e:
        log.warning("insight LLM 연결 실패: %s", e)
        return None
    if resp.stop_reason in ("refusal", "max_tokens"):
        return None
    text = next((b.text for b in resp.content if b.type == "text"), "").strip().splitlines()
    return text[0][:80] if text else None


def build(c, tx):
    """지출이면 인사이트 줄 목록(최대 2줄) 반환."""
    ctx = context(c, tx)
    rules = rule_insights(tx, ctx)
    lines = [s for p, s in rules if p >= 45][:1]
    ai = llm_line(tx, ctx, rules)
    if ai:
        lines = [ai]
    summary = next(s for p, s in rules if p == 20)
    if summary not in lines:
        lines.append(summary)
    return lines[:2], ctx
