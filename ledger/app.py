#!/usr/bin/env python3
"""가계부 서버 — iOS 알림 → /ingest → 파싱 → SQLite → 웹 대시보드 / Obsidian 동기화.

Tailscale IP에만 바인딩 (tailnet 기기만 접근). /ingest 는 Bearer 토큰 추가 검증.
"""
import hashlib, hmac, json, logging, os, re, sqlite3, threading, time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

BASE = Path(__file__).resolve().parent


def load_env():
    f = BASE / ".env"
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()
import parse as P  # noqa: E402  (env 먼저 로드)
import insights as I  # noqa: E402
import kakao as K  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("ledger")

HOST = os.environ.get("LEDGER_HOST", "127.0.0.1")
PORT = int(os.environ.get("LEDGER_PORT", "8150"))
TOKEN = os.environ.get("LEDGER_TOKEN", "")
DB_PATH = BASE / "ledger.db"
DUP_WINDOW = 180          # 초: 다른 앱이 같은 금액을 알리면 중복
SAME_TEXT_WINDOW = 600    # 초: 완전히 같은 알림 재전송
db_lock = threading.Lock()

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS raw (
  id INTEGER PRIMARY KEY, received_at TEXT, app TEXT, title TEXT, body TEXT, hash TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS tx (
  id INTEGER PRIMARY KEY, raw_id INTEGER, ts TEXT, kind TEXT, amount INTEGER, merchant TEXT,
  category TEXT, account TEXT, memo TEXT DEFAULT '', note TEXT DEFAULT '', source TEXT,
  confidence REAL, review INTEGER DEFAULT 0, dup_of INTEGER, canceled_by INTEGER,
  created TEXT, updated TEXT);
CREATE INDEX IF NOT EXISTS tx_ts ON tx(ts);
CREATE INDEX IF NOT EXISTS raw_hash ON raw(hash);
"""

# 합계에 들어가는 거래 조건
COUNTED = "dup_of IS NULL AND canceled_by IS NULL"


def db():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def now():
    return datetime.now().isoformat(timespec="seconds")


def init_db():
    with db() as c:
        c.executescript(SCHEMA_SQL)
        cols = {r[1] for r in c.execute("PRAGMA table_info(tx)")}
        if "insight" not in cols:
            c.execute("ALTER TABLE tx ADD COLUMN insight TEXT DEFAULT ''")
        if "installments" not in cols:
            c.execute("ALTER TABLE tx ADD COLUMN installments INTEGER DEFAULT 0")
        # 가맹점 사전: 사용자가 고친 분류를 기억
        c.execute("CREATE TABLE IF NOT EXISTS merchant_map (key TEXT PRIMARY KEY, merchant TEXT, kind TEXT, "
                  "category TEXT, source TEXT, updated TEXT)")


def mkey(merchant):
    """가맹점 정규화 키: 공백·(주)·괄호 영문 병기 제거, 대문자."""
    m = re.sub(r"\(주\)|㈜|주식회사|\s+", "", str(merchant or ""))
    m = re.sub(r"\([A-Za-z0-9 .&_-]+\)$", "", m)  # 틸로그(TILOG) → 틸로그
    return m.upper()[:40]


def apply_merchant_map(c, r):
    """사전에 있는 가맹점이면 분류를 덮어씀. 반환: 적용 여부."""
    if r["kind"] not in ("expense", "income") or not r.get("merchant"):
        return False
    row = c.execute("SELECT kind, category FROM merchant_map WHERE key=?", (mkey(r["merchant"]),)).fetchone()
    if not row:
        return False
    r["kind"], r["category"] = row["kind"] or r["kind"], row["category"]
    r["confidence"], r["review"] = max(r.get("confidence", 0), 0.95), 0
    r["source"] = r.get("source", "rule") + "+map"
    return True


def kakao_classify(c, r):
    """키워드로 못 정한 지출을 카카오 로컬로 분류. 확실하면 사전에 캐시. 반환: 적용 여부."""
    if r["kind"] != "expense" or r.get("category") not in (None, "기타") or not r.get("merchant"):
        return False
    hit = K.lookup(r["merchant"])
    if not hit:
        return False
    r["category"] = hit["category"]
    r["confidence"] = hit["confidence"]
    r["review"] = int(hit["confidence"] < 0.7)
    r["source"] = r.get("source", "rule") + "+kakao"
    r["note"] = (r.get("note", "") + f" | 카카오: {hit['place']} ({hit['kakao_category']})").strip(" |")
    if hit["confidence"] >= 0.85:
        c.execute("INSERT OR IGNORE INTO merchant_map(key, merchant, kind, category, source, updated) "
                  "VALUES (?,?,?,?,?,?)", (mkey(r["merchant"]), r["merchant"], "expense", hit["category"], "kakao", now()))
    return True


def recategorize(only_review=False):
    """기존 '기타' 지출을 사전 → 카카오 순으로 다시 분류."""
    out = []
    with db_lock, db() as c:
        rows = c.execute("SELECT id, merchant, kind, category, note FROM tx WHERE kind='expense' AND "
                         + ("review=1" if only_review else "(category='기타' OR category IS NULL OR review=1)")).fetchall()
        for t in rows:
            r = {"kind": t["kind"], "merchant": t["merchant"], "category": "기타", "confidence": 0, "note": t["note"] or ""}
            kw = P._keyword_cat(t["merchant"] or "", "")
            if kw:
                r.update(category=kw, review=0)
            if kw or apply_merchant_map(c, r) or kakao_classify(c, r):
                c.execute("UPDATE tx SET category=?, review=?, note=?, updated=? WHERE id=?",
                          (r["category"], r.get("review", 0), r.get("note", ""), now(), t["id"]))
                out.append({"id": t["id"], "merchant": t["merchant"], "category": r["category"],
                            "review": r.get("review", 0), "note": r.get("note", "")[-80:]})
            else:
                out.append({"id": t["id"], "merchant": t["merchant"], "category": "기타", "review": 1, "note": "못 찾음"})
    return out


def learn_merchant(c, tid, source="user"):
    """거래 #tid 의 현재 분류를 사전에 저장하고, 같은 가맹점의 '확인 필요' 거래에도 적용."""
    t = c.execute("SELECT merchant, kind, category FROM tx WHERE id=?", (tid,)).fetchone()
    if not t or t["kind"] not in ("expense", "income") or not t["merchant"]:
        return 0
    k = mkey(t["merchant"])
    c.execute("INSERT INTO merchant_map(key, merchant, kind, category, source, updated) VALUES (?,?,?,?,?,?) "
              "ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, category=excluded.category, "
              "source=excluded.source, updated=excluded.updated",
              (k, t["merchant"], t["kind"], t["category"], source, now()))
    n = 0
    for o in c.execute("SELECT id, merchant FROM tx WHERE id<>? AND (review=1 OR category='기타') "
                       "AND kind IN ('expense','income')", (tid,)).fetchall():
        if mkey(o["merchant"]) == k:
            c.execute("UPDATE tx SET kind=?, category=?, review=0, updated=? WHERE id=?",
                      (t["kind"], t["category"], now(), o["id"]))
            n += 1
    return n


# ---------------- 볼트(Git) 직접 반영 ----------------
VAULT = Path(os.environ.get("LEDGER_VAULT", str(Path.home() / "second-brain")))
VAULT_SUBDIR = "20 Areas/돈관리/가계부/자동집계"
_vault_timer = None
_vault_months = set()
_vault_lock = threading.Lock()


def _git(*args):
    import subprocess
    return subprocess.run(["git", "-C", str(VAULT), *args], capture_output=True, text=True, timeout=60)


def _vault_flush():
    """모아둔 달들의 집계 파일을 볼트에 쓰고 commit + push (Mac Obsidian이 pull → iCloud → 아이폰)."""
    global _vault_months
    with _vault_lock:
        months, _vault_months = sorted(_vault_months), set()
    if not months or not (VAULT / ".git").exists():
        return
    try:
        _git("pull", "-q", "--rebase", "--autostash", "origin", "main")
        paths = []
        for m in months:
            p = VAULT / VAULT_SUBDIR / f"{m} 집계.md"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(obsidian_md(m), encoding="utf-8")
            paths.append(str(p.relative_to(VAULT)))
        _git("add", "--", *paths)
        r = _git("commit", "-q", "-m", f"ledger: 집계 갱신 {', '.join(months)}", "--", *paths)
        if r.returncode == 0:
            pr = _git("push", "-q", "origin", "main")
            log.info("vault 반영 %s (push rc=%s %s)", months, pr.returncode, pr.stderr.strip()[:120])
    except Exception:
        log.exception("vault 반영 실패")


def schedule_vault_sync(month, delay=20):
    """알림이 연달아 와도 20초 모아서 한 번만 커밋."""
    global _vault_timer
    with _vault_lock:
        _vault_months.add(month)
        if _vault_timer:
            _vault_timer.cancel()
        _vault_timer = threading.Timer(delay, _vault_flush)
        _vault_timer.daemon = True
        _vault_timer.start()


def with_extras(resp, ts):
    """단축어용: 알림 제목/본문 + Obsidian 집계 파일 내용을 응답에 싣는다."""
    month = (ts or now())[:7]
    resp.setdefault("notify_title", "가계부")
    resp.setdefault("notify_body", "")
    resp["obsidian_filename"] = f"{month} 집계.md"
    resp["obsidian_content"] = obsidian_md(month)
    return resp


def parse_ts(s):
    if not s:
        return now()
    try:
        s = str(s).replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        if d.tzinfo:
            d = d.astimezone().replace(tzinfo=None)
        return d.isoformat(timespec="seconds")
    except ValueError:
        return now()


def ingest(payload):
    app = str(payload.get("app") or "").strip()
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or payload.get("text") or "").strip()
    if not (title or body):
        return 400, {"ok": False, "message": "본문이 비어 있음"}
    # 단축어가 알림을 텍스트 하나로 넘긴 경우: 짧은 첫 줄을 제목으로 분리 ("입금\n1,000원 ...")
    if not title and "\n" in body:
        first, rest = body.split("\n", 1)
        if len(first.strip()) <= 12 and not re.search(r"\d", first):
            title, body = first.strip(), rest.strip()
    ts = parse_ts(payload.get("received_at"))
    h = hashlib.sha256(f"{app}|{title}|{body}".encode()).hexdigest()

    with db_lock, db() as c:
        since = (datetime.fromisoformat(ts) - timedelta(seconds=SAME_TEXT_WINDOW)).isoformat()
        prev = c.execute("SELECT r.id, t.id AS tid FROM raw r LEFT JOIN tx t ON t.raw_id=r.id "
                         "WHERE r.hash=? AND r.received_at>=?", (h, since)).fetchone()
        if prev:
            return 200, with_extras({"ok": True, "duplicate": True, "id": prev["tid"], "notify_title": "",
                                     "message": "이미 받은 알림 (무시)"}, ts)
        raw_id = c.execute("INSERT INTO raw(received_at,app,title,body,hash,created) VALUES (?,?,?,?,?,?)",
                           (ts, app, title, body, h, now())).lastrowid

    # LLM 호출은 락 밖에서 (느림)
    try:
        r = P.parse(app, title, body)
    except Exception:  # 파서 버그가 있어도 원문은 보존, 검토로 넘김
        log.exception("parse 실패")
        r = {"kind": "expense", "amount": 0, "merchant": "", "category": "기타", "account": app,
             "confidence": 0, "source": "error", "review": 1, "note": "파싱 오류"}

    # 알림 본문에 결제 시각이 있으면 그걸 거래 시각으로 (알림 지연 대비)
    if r.get("ts"):
        ts = r["ts"]
    with db() as c:
        if not apply_merchant_map(c, r):
            kakao_classify(c, r)

    with db_lock, db() as c:
        dup_of = canceled = None
        if r["kind"] in ("expense", "income") and r["amount"]:
            lo = (datetime.fromisoformat(ts) - timedelta(seconds=DUP_WINDOW)).isoformat()
            hi = (datetime.fromisoformat(ts) + timedelta(seconds=DUP_WINDOW)).isoformat()
            # 앱 이름은 단축어가 못 줄 수 있으므로 '다른 계좌/카드에서 온 같은 금액'으로 판단
            d = c.execute(f"SELECT t.id FROM tx t WHERE t.kind=? AND t.amount=? "
                          f"AND t.ts BETWEEN ? AND ? AND COALESCE(t.account,'')<>? AND t.dup_of IS NULL "
                          f"ORDER BY t.id LIMIT 1",
                          (r["kind"], r["amount"], lo, hi, r.get("account") or "")).fetchone()
            if d:
                dup_of = d["id"]
        tid = c.execute(
            "INSERT INTO tx(raw_id,ts,kind,amount,merchant,category,account,note,source,confidence,review,"
            "dup_of,installments,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (raw_id, ts, r["kind"], r["amount"], r.get("merchant", ""), r.get("category"), r.get("account", ""),
             r.get("note", ""), r["source"], r["confidence"], r["review"], dup_of, r.get("installments", 0),
             now(), now())).lastrowid
        if r["kind"] == "cancel" and r["amount"]:
            since = (datetime.fromisoformat(ts) - timedelta(days=60)).isoformat()
            orig = c.execute(f"SELECT id, merchant FROM tx WHERE kind='expense' AND amount=? AND ts>=? AND id<>? "
                             f"AND {COUNTED} ORDER BY (merchant=?) DESC, ts DESC LIMIT 1",
                             (r["amount"], since, tid, r.get("merchant", ""))).fetchone()
            if orig:
                c.execute("UPDATE tx SET canceled_by=?, updated=? WHERE id=?", (tid, now(), orig["id"]))
                canceled = orig["id"]
            else:
                c.execute("UPDATE tx SET review=1, note=note||' | 원거래 못 찾음' WHERE id=?", (tid,))
                r["review"] = 1

    msg = summary_line(r, dup_of, canceled)

    # 알림 내용 구성 (+ 지출이면 인사이트)
    lines = []
    if r["kind"] == "expense" and not dup_of and r["amount"]:
        try:
            with db() as c:
                lines, _ = I.build(c, {"id": tid, "ts": ts, "amount": r["amount"],
                                       "merchant": r.get("merchant", ""), "category": r.get("category"),
                                       "installments": r.get("installments", 0)})
                c.execute("UPDATE tx SET insight=? WHERE id=?", (" / ".join(lines), tid))
        except Exception:
            log.exception("insight 실패")
    elif r["kind"] in ("income", "cancel") and not dup_of:
        s = summary(ts[:7])
        lines = [f"📅 이번 달 수입 {I.won(s['income'])} · 지출 {I.won(s['spent'])}"]

    silent = r["kind"] == "ignore" or bool(dup_of)
    resp = {"ok": True, "id": tid, "kind": r["kind"], "amount": r["amount"],
            "merchant": r.get("merchant", ""), "category": r.get("category"),
            "review": bool(r["review"]), "duplicate_of": dup_of, "insights": lines,
            "message": "\n".join([msg, *lines]),
            "notify_title": "" if silent else msg,
            "notify_body": "" if silent else ("\n".join(lines) or " ")}
    log.info("ingest #%s %s %s", tid, msg, lines)
    schedule_vault_sync(ts[:7])
    return 200, with_extras(resp, ts)


def summary_line(r, dup_of, canceled):
    amt = f"{r['amount']:,}원"
    m = r.get("merchant") or "?"
    if r["kind"] == "ignore":
        return "거래 아님 (무시)"
    if dup_of:
        return f"중복 알림 (#{dup_of}과 같은 거래) {amt}"
    if r["kind"] == "cancel":
        return f"↩️ 취소 {m} {amt}" + (f" → #{canceled} 상쇄" if canceled else " (원거래 확인 필요)")
    icon = {"expense": "💸", "income": "💰", "transfer": "🔁"}.get(r["kind"], "")
    s = f"{icon} {m} {amt} · {r.get('category') or '-'}"
    if r.get("installments"):
        s += f" · 할부 {r['installments']}개월"
    return ("⚠️ 확인 필요: " + s) if r["review"] else s


# ---------------- 조회/수정 ----------------
EDITABLE = {"ts", "kind", "amount", "merchant", "category", "account", "memo", "review", "dup_of", "installments"}


def month_range(month):
    start = datetime.strptime(month, "%Y-%m")
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start.isoformat(), end.isoformat()


def list_tx(q):
    month = q.get("month", [datetime.now().strftime("%Y-%m")])[0]
    a, b = month_range(month)
    sql = ("SELECT t.*, r.app, r.title, r.body FROM tx t LEFT JOIN raw r ON r.id=t.raw_id "
           "WHERE t.ts>=? AND t.ts<?")
    args = [a, b]
    if q.get("review", ["0"])[0] == "1":
        sql += " AND t.review=1"
    if q.get("all", ["0"])[0] != "1":
        sql += " AND t.kind<>'ignore'"
    sql += " ORDER BY t.ts DESC, t.id DESC"
    with db() as c:
        return [dict(x) for x in c.execute(sql, args)]


def summary(month):
    a, b = month_range(month)
    with db() as c:
        rows = c.execute(f"SELECT kind, category, SUM(amount) s, COUNT(*) n FROM tx WHERE ts>=? AND ts<? "
                         f"AND {COUNTED} AND kind IN ('expense','income') GROUP BY kind, category", (a, b)).fetchall()
        review = c.execute("SELECT COUNT(*) FROM tx WHERE ts>=? AND ts<? AND review=1 AND kind<>'ignore'",
                           (a, b)).fetchone()[0]
    inc = sum(r["s"] for r in rows if r["kind"] == "income")
    exp = sum(r["s"] for r in rows if r["kind"] == "expense")
    cats = lambda k: sorted(({"category": r["category"] or "기타", "amount": r["s"], "count": r["n"]}
                             for r in rows if r["kind"] == k), key=lambda x: -x["amount"])
    return {"month": month, "income": inc, "spent": exp, "saved": inc - exp, "review": review,
            "expense_by_category": cats("expense"), "income_by_category": cats("income")}


PUBLIC_URL = os.environ.get("LEDGER_PUBLIC_URL", "http://127.0.0.1:8150")


def obsidian_md(month):
    """Obsidian 볼트에 그대로 저장할 월 집계 노트 (매번 통째로 덮어씀)."""
    s = summary(month)
    w = lambda n: f"{n:,}원"
    rows = lambda cs: [f"| {c['category']} | {w(c['amount'])} | {c['count']} |" for c in cs] or ["| - | 0원 | 0 |"]
    out = ["---", "type: 가계부집계", f"month: {month}", f"income: {s['income']}", f"spent: {s['spent']}",
           f"saved: {s['saved']}", f"review: {s['review']}", f"synced: {now()}", "---",
           f"> 🔄 자동 생성 {datetime.now():%m/%d %H:%M} · [대시보드 열기]({PUBLIC_URL}/)"
           + (f" · ⚠️ **확인 필요 {s['review']}건**" if s["review"] else "") + " · 이 파일은 직접 수정 X",
           "", "| 수입 | 지출 | 남은 돈 |", "|---:|---:|---:|",
           f"| {w(s['income'])} | {w(s['spent'])} | {w(s['saved'])} |",
           "", "#### 지출 카테고리", "| 카테고리 | 금액 | 건수 |", "|---|---:|---:|", *rows(s["expense_by_category"]),
           "", "#### 수입", "| 항목 | 금액 | 건수 |", "|---|---:|---:|", *rows(s["income_by_category"])]
    a, b = month_range(month)
    with db() as c:
        txs = c.execute(f"SELECT ts, kind, amount, merchant, category, review, insight, installments FROM tx "
                        f"WHERE ts>=? AND ts<? AND kind IN ('expense','income') AND {COUNTED} "
                        f"ORDER BY ts DESC", (a, b)).fetchall()
    cell = lambda x: str(x or "").replace("|", "/").replace("\n", " ")
    out += ["", "#### 이번 달 거래", "| 일시 | 내용 | 금액 | 카테고리 | 💡 |", "|---|---|---:|---|---|"]
    for t in txs:
        sign = "-" if t["kind"] == "expense" else "+"
        flag = "⚠️ " if t["review"] else ""
        tip = (t["insight"] or "").split(" / ")[0]
        tip = "" if tip.startswith("📅") else tip   # 월 요약 줄은 표에서 생략
        inst = f" (할부 {t['installments']})" if t["installments"] else ""
        out.append(f"| {t['ts'][5:16].replace('T', ' ')} | {flag}{cell(t['merchant'])}{inst} | {sign}{w(t['amount'])} "
                   f"| {cell(t['category'])} | {cell(tip)} |")
    if not txs:
        out.append("| - | 아직 거래 없음 | | | |")
    out.append("")
    return "\n".join(out)


def months():
    with db() as c:
        ms = [r[0] for r in c.execute("SELECT DISTINCT substr(ts,1,7) FROM tx ORDER BY 1 DESC")]
    cur = datetime.now().strftime("%Y-%m")
    return ms if cur in ms else [cur] + ms


def update_tx(tid, data):
    fields = {k: v for k, v in data.items() if k in EDITABLE}
    if not fields:
        return 400, {"ok": False, "message": "수정할 필드 없음"}
    if "amount" in fields:
        fields["amount"] = int(fields["amount"])
    if "ts" in fields:
        fields["ts"] = parse_ts(fields["ts"])
    sets = ", ".join(f"{k}=?" for k in fields) + ", updated=?, source=CASE WHEN source='manual' THEN source ELSE source||'+edit' END"
    with db_lock, db() as c:
        n = c.execute(f"UPDATE tx SET {sets} WHERE id=?", (*fields.values(), now(), tid)).rowcount
        if fields.get("kind") and fields["kind"] != "cancel":
            # 취소였던 걸 바꾸면 상쇄 해제
            c.execute("UPDATE tx SET canceled_by=NULL WHERE canceled_by=?", (tid,))
        learned = learn_merchant(c, tid) if n and ("category" in fields or "kind" in fields) else 0
    return (200, {"ok": True, "learned_same_merchant": learned}) if n else (404, {"ok": False})


def add_tx(data):
    with db_lock, db() as c:
        tid = c.execute("INSERT INTO tx(ts,kind,amount,merchant,category,account,memo,source,confidence,review,"
                        "created,updated) VALUES (?,?,?,?,?,?,?,'manual',1,0,?,?)",
                        (parse_ts(data.get("ts")), data.get("kind", "expense"), int(data.get("amount", 0)),
                         data.get("merchant", ""), data.get("category", "기타"), data.get("account", ""),
                         data.get("memo", ""), now(), now())).lastrowid
    return 200, {"ok": True, "id": tid}


def delete_tx(tid):
    with db_lock, db() as c:
        c.execute("UPDATE tx SET canceled_by=NULL WHERE canceled_by=?", (tid,))
        c.execute("UPDATE tx SET dup_of=NULL WHERE dup_of=?", (tid,))
        n = c.execute("DELETE FROM tx WHERE id=?", (tid,)).rowcount
    return (200, {"ok": True}) if n else (404, {"ok": False})


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    server_version = "ledger/1"

    def log_message(self, fmt, *a):
        # 대시보드 GET 은 조용히, 나머지(특히 /ingest)는 모두 기록
        line = fmt % a
        if '"GET /' in line and "/obsidian/" not in line:
            log.debug("%s %s", self.client_address[0], line)
        else:
            log.info("access %s %s", self.client_address[0], line)

    def _send(self, code, obj, ctype="application/json; charset=utf-8"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 64_000:
            raise ValueError("too large")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            # 단축어가 form/텍스트로 보내는 경우: 본문 전체를 body 로
            return {"body": raw.decode("utf-8", "replace")}

    def _authed(self):
        auth = self.headers.get("Authorization", "")
        got = auth[7:] if auth.startswith("Bearer ") else self.headers.get("X-Ledger-Token", "")
        return bool(TOKEN) and hmac.compare_digest(got.encode(), TOKEN.encode())

    def _route(self, method):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path.rstrip("/") or "/"
        try:
            if method == "GET" and p == "/":
                return self._send(200, (BASE / "static/index.html").read_bytes(), "text/html; charset=utf-8")
            if method == "GET" and p == "/health":
                return self._send(200, {"ok": True, "llm": P.llm_enabled()})
            if p == "/ingest" and method == "POST":
                if not self._authed():
                    auth = self.headers.get("Authorization", "")
                    log.warning("ingest 401: Authorization=%r…", auth[:12])
                    return self._send(401, {"ok": False, "message": "토큰 오류"})
                payload = self._json()
                log.info("ingest 수신: ctype=%s keys=%s body=%r", self.headers.get("Content-Type"),
                         list(payload)[:6], str(payload.get("body") or payload.get("text") or "")[:160])
                return self._send(*ingest(payload))
            if method == "GET" and p == "/api/tx":
                return self._send(200, list_tx(q))
            if method == "GET" and p == "/api/summary":
                return self._send(200, summary(q.get("month", [datetime.now().strftime("%Y-%m")])[0]))
            if method == "GET" and p.startswith("/obsidian/") and p.endswith(".md"):
                month = p[len("/obsidian/"):-3]
                datetime.strptime(month, "%Y-%m")
                return self._send(200, obsidian_md(month).encode(), "text/markdown; charset=utf-8")
            if method == "GET" and p == "/api/months":
                return self._send(200, months())
            if method == "GET" and p == "/api/categories":
                return self._send(200, {"expense": P.EXPENSE_CATS, "income": P.INCOME_CATS, "other": P.OTHER_CATS,
                                        "kinds": P.KINDS})
            if method == "POST" and p == "/api/tx":
                schedule_vault_sync(datetime.now().strftime("%Y-%m"), delay=5)
                return self._send(*add_tx(self._json()))
            if method == "POST" and p == "/api/recategorize":
                res = recategorize(only_review=q.get("review", ["0"])[0] == "1")
                schedule_vault_sync(datetime.now().strftime("%Y-%m"), delay=3)
                return self._send(200, {"ok": True, "kakao": K.enabled(), "results": res})
            if method == "POST" and p == "/api/vault-sync":
                schedule_vault_sync(q.get("month", [datetime.now().strftime("%Y-%m")])[0], delay=1)
                return self._send(200, {"ok": True})
            if p.startswith("/api/tx/"):
                tid = int(p.rsplit("/", 1)[1])
                with db() as c:
                    row = c.execute("SELECT ts FROM tx WHERE id=?", (tid,)).fetchone()
                if row:
                    schedule_vault_sync(row["ts"][:7], delay=5)
                if method == "PATCH":
                    return self._send(*update_tx(tid, self._json()))
                if method == "DELETE":
                    return self._send(*delete_tx(tid))
            self._send(404, {"ok": False, "message": "not found"})
        except (ValueError, KeyError) as e:
            self._send(400, {"ok": False, "message": str(e)})
        except Exception as e:
            log.exception("handler error")
            self._send(500, {"ok": False, "message": str(e)})

    def do_GET(self): self._route("GET")
    def do_POST(self): self._route("POST")
    def do_PATCH(self): self._route("PATCH")
    def do_DELETE(self): self._route("DELETE")


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("LEDGER_TOKEN 이 .env 에 없음")
    init_db()
    schedule_vault_sync(datetime.now().strftime("%Y-%m"), delay=3)  # 시작 시 한 번 갱신
    srv = ThreadingHTTPServer((HOST, PORT), H)
    log.info("ledger on http://%s:%s  (llm=%s, model=%s)", HOST, PORT, P.llm_enabled(),
             os.environ.get("LEDGER_MODEL", "claude-opus-5-5"))
    srv.serve_forever()
