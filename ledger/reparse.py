"""저장된 원문으로 거래를 다시 분류: python reparse.py <id> [<id> ...]   (--show 는 원문만 출력)"""
import os, sqlite3, sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
for line in (BASE / ".env").read_text().splitlines():
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())
sys.path.insert(0, str(BASE))
import parse as P  # noqa: E402

show = "--show" in sys.argv
ids = [int(x) for x in sys.argv[1:] if x.isdigit()]
c = sqlite3.connect(BASE / "ledger.db")
c.row_factory = sqlite3.Row
for tid in ids:
    r = c.execute("SELECT t.id, r.title, r.body FROM tx t JOIN raw r ON r.id=t.raw_id WHERE t.id=?", (tid,)).fetchone()
    if not r:
        print(f"#{tid} 없음")
        continue
    if show:
        print(f"#{tid} 원문: title={r['title']!r} body={r['body'][:80]!r}")
        continue
    p = P.parse("", r["title"], r["body"])
    c.execute("UPDATE tx SET kind=?, amount=?, merchant=?, category=?, account=?, review=?, note=?, insight='', "
              "source='rule+reparse' WHERE id=?",
              (p["kind"], p["amount"], p["merchant"], p["category"], p["account"], p["review"], p.get("note", ""), tid))
    print(f"#{tid} → {p['kind']} {p['amount']:,}원 {p['merchant']} · {p['category']}" + (" ⚠️" if p["review"] else ""))
c.commit()
