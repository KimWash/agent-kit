#!/usr/bin/env python3
"""아침 종합 브리핑.

수집(병렬): 채용공고 에이전트 · 코드리뷰/PR 에이전트 · 가계부 · 볼트 변경 · 날씨 · GeekNews · 리뷰 요청
→ compose 에이전트가 브리핑 작성 → 09:00에 볼트 노트 + 텔레그램 전달.

  python3 brief.py            # 전체 실행 (09:00까지 기다렸다 전달)
  python3 brief.py --now      # 기다리지 않고 바로 전달
  python3 brief.py --skip jobs,code   # 일부 섹션 건너뛰기 (테스트용)
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

HOME = Path.home()
BASE = HOME / "daily-brief"
PROMPTS = BASE / "prompts"
WORK = BASE / "work"
VAULT = HOME / "second-brain"
BRIEF_DIR = VAULT / "00 Inbox/브리핑"
JOBS_DIR = VAULT / "10 Projects/인턴지원/채용 브리핑"
SEEN = BASE / "seen.json"
KST = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime.now(KST)
TODAY = NOW.date()
YESTERDAY = TODAY - dt.timedelta(days=1)
WD = "월화수목금토일"
GH_USER = os.environ.get("GH_USER", "")
# 날씨 볼 장소: BRIEF_PLACES='{"집": [37.56, 126.97], "회사": [37.50, 127.03]}'
PLACES = {k: tuple(v) for k, v in json.loads(os.environ.get("BRIEF_PLACES", '{"서울": [37.5665, 126.978]}')).items()}
OWNER_BIO = os.environ.get("OWNER_BIO", "사용자 소개(학년·지향 직무·관심사)를 .env 의 OWNER_BIO 에 적는다.")
# 서브에이전트 모델: 우선순위 높은 코드 작업은 opus, 나머지는 sonnet (.env 로 덮어쓰기 가능)
MODELS = {"code": os.environ.get("MODEL_CODE", "opus"), "jobs": os.environ.get("MODEL_JOBS", "sonnet"),
          "compose": os.environ.get("MODEL_COMPOSE", "sonnet")}
PATH_ENV = f"{HOME}/.npm-global/bin:{HOME}/.local/bin:/usr/local/bin:" + os.environ.get("PATH", "")


def log(*a):
    print(f"[brief] {dt.datetime.now(KST):%F %T}", *a, flush=True)


def sh(*cmd, cwd=VAULT, check=True, timeout=300):
    return subprocess.run(cmd, cwd=cwd, check=check, text=True, capture_output=True, timeout=timeout)


def load_env():
    f = BASE / ".env"
    if f.exists():
        for line in f.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def http_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 daily-brief"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def claude(prompt, cwd, model, tools=None, disallowed=None, timeout=1800):
    cmd = ["claude", "-p", prompt, "--output-format", "json", "--model", model]
    if tools:
        cmd += ["--allowedTools", *tools]
    if disallowed:
        cmd += ["--disallowedTools", *disallowed]
    p = subprocess.run(cmd, cwd=cwd, env=dict(os.environ, PATH=PATH_ENV), text=True, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"claude exit {p.returncode}: {(p.stderr or p.stdout)[-400:]}")
    return json.loads(p.stdout).get("result", "")


def extract_json(text, name):
    (BASE / f"last_{name}.txt").write_text(text)
    m = re.search(r"```json\s*(\{.*\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    if not m:
        raise RuntimeError(f"{name}: JSON 출력 없음 (last_{name}.txt)")
    return json.loads(m.group(1))


def frontmatter(text):
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    fm = {}
    if m:
        for line in m.group(1).splitlines():
            if ":" in line and not line.startswith(" "):
                k, v = line.split(":", 1)
                fm[k.strip()] = v.strip().strip('"')
    return fm


def dday(s):
    try:
        n = (dt.date.fromisoformat(str(s)) - TODAY).days
        return f"D-{n}" if n > 0 else ("D-DAY" if n == 0 else "마감")
    except ValueError:
        return s or "?"


# ───────────────────────── 채용 ─────────────────────────
def build_profile():
    me = VAULT / "20 Areas/나"
    prof = (me / "나 (프로필).md").read_text()
    prof = "\n".join(l for l in prof.splitlines() if not re.match(r"\|\s*(전화|이메일)\s*\|", l))
    prof = prof.split("## 원본 자료 위치")[0]
    parts = [prof, (me / "기술 스택.md").read_text().split("## 어디서 썼나")[0]]
    exps = []
    for f in sorted((VAULT / "20 Areas/커리어/경험").glob("*.md")):
        fm = frontmatter(f.read_text())
        if fm.get("resume") != "제외":
            exps.append(f"- [[{f.stem}]] ({fm.get('period','')}) {fm.get('role','')} | 스킬: {fm.get('skills','')} | 결과: {fm.get('result','')}")
    parts.append("## 경험 노트 요약\n" + "\n".join(exps))
    return "\n\n".join(parts)


def tracked_applications():
    rows = []
    for f in (VAULT / "10 Projects/인턴지원/지원현황").glob("*.md"):
        if f.name.startswith("(예시)"):
            continue
        fm = frontmatter(f.read_text())
        if fm.get("status") in ("탈락", "최종합격", "지원완료"):
            continue
        try:
            d = dt.date.fromisoformat(fm.get("deadline", ""))
        except ValueError:
            continue
        if d >= TODAY:
            rows.append({"note": f.stem, "deadline": d.isoformat(), "dday": dday(d.isoformat()), "status": fm.get("status", "")})
    return sorted(rows, key=lambda r: r["deadline"])


def render_jobs(data, jobs, tracked):
    cat_order = {"AX": 0, "풀스택": 1, "프론트": 2}
    jobs = sorted(jobs, key=lambda j: (-int(j.get("fit", 0)), cat_order.get(j.get("category"), 9)))
    L = ["---", "type: 채용브리핑", f"date: {TODAY}", f"count: {len(jobs)}", "---",
         f"# 💼 채용 브리핑 {TODAY} ({WD[TODAY.weekday()]})",
         f"> 🤖 아침 브리핑 에이전트가 자동 생성 → [[{TODAY} 브리핑]]. 관심 가는 건 [[인턴지원 대시보드]] 지원현황에 노트로 옮기기.",
         "", f"**오늘 요약** — {data.get('summary', '')}", ""]
    if tracked:
        L += ["## ⏰ 내 지원 마감", *[f"- **{t['dday']}** [[{t['note']}]] ({t['status']})" for t in tracked], ""]
    soon = [j for j in jobs if re.match(r"\d{4}-\d\d-\d\d$", str(j.get("deadline", ""))) and 0 <= (dt.date.fromisoformat(j["deadline"]) - TODAY).days <= 7]
    if soon:
        L += ["## 🔥 이번 주 마감", *[f"- {dday(j['deadline'])} {j['company']} — {j['title']}" for j in soon], ""]
    if not jobs:
        L.append("오늘은 새로 찾은 적합 공고가 없어요.")
    for cat in ("AX", "풀스택", "프론트"):
        group = [j for j in jobs if (j.get("category") == cat if cat != "프론트" else j.get("category") not in ("AX", "풀스택"))]
        if not group:
            continue
        L.append(f"## {cat}")
        for j in group:
            fit = int(j.get("fit", 0))
            L += [f"### {j['company']} — {j['title']}",
                  f"{'★' * fit}{'☆' * (5 - fit)} · {j.get('type','')} · {j.get('location','')} · 마감 {j.get('deadline','?')} ({dday(j.get('deadline'))}){'' if j.get('verified') else ' ⚠️미확인'}",
                  f"- 스택: {', '.join(j.get('stack', []))}",
                  f"- 왜 나: {j.get('fit_reason','')}",
                  f"- 팁: {j.get('tip','')}",
                  f"- [{j.get('source','공고')} 바로가기]({j['url']})", ""]
    return "\n".join(L) + "\n"


def collect_jobs():
    try:
        seen = json.loads(SEEN.read_text())
    except Exception:
        seen = {}
    recent = sorted(seen.items(), key=lambda kv: kv[1]["date"], reverse=True)[:150]
    seen_txt = "\n".join(f"- {v['company']} / {v['title']} — {u}" for u, v in recent) or "(없음)"
    prompt = (PROMPTS / "jobs.md").read_text().replace("{TODAY}", TODAY.isoformat()) \
        .replace("{PROFILE}", build_profile()).replace("{SEEN}", seen_txt)
    data = extract_json(claude(prompt, BASE, MODELS["jobs"], tools=["WebSearch", "WebFetch"], timeout=1800), "jobs")
    jobs = [j for j in data.get("jobs", []) if j.get("url") and j["url"] not in seen and int(j.get("fit", 0)) >= 3]
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    note = JOBS_DIR / f"{TODAY} 채용 브리핑.md"
    note.write_text(render_jobs(data, jobs, tracked_applications()))
    for j in jobs:
        seen[j["url"]] = {"company": j["company"], "title": j["title"], "date": TODAY.isoformat()}
    SEEN.write_text(json.dumps(seen, ensure_ascii=False, indent=1))
    return {"summary": data.get("summary", ""), "note": note.stem,
            "jobs": [{k: j.get(k) for k in ("company", "title", "category", "type", "fit", "deadline", "url")} for j in jobs]}


# ───────────────────────── 코드 ─────────────────────────
def pick_repo():
    if os.environ.get("PROJECT_REPO"):
        return os.environ["PROJECT_REPO"]
    events = json.loads(sh("gh", "api", f"users/{GH_USER}/events?per_page=100", cwd=BASE).stdout)
    for e in events:  # 최신순
        if e["type"] in ("PushEvent", "PullRequestEvent", "PullRequestReviewEvent", "CreateEvent"):
            return e["repo"]["name"]
    raise RuntimeError("최근 활동 저장소 없음")


def prepare_clone(repo):
    path = WORK / repo.replace("/", "__")
    if not path.exists():
        sh("gh", "repo", "clone", repo, str(path), cwd=WORK, timeout=900)
    default = json.loads(sh("gh", "repo", "view", repo, "--json", "defaultBranchRef", cwd=path).stdout)["defaultBranchRef"]["name"]
    sh("git", "fetch", "origin", "--prune", cwd=path, timeout=600)
    sh("git", "checkout", "-f", default, cwd=path)
    sh("git", "reset", "--hard", f"origin/{default}", cwd=path)
    sh("git", "clean", "-fd", "-e", "node_modules", cwd=path)
    return path, default


def collect_code():
    repo = pick_repo()
    path, default = prepare_clone(repo)
    prs = json.loads(sh("gh", "pr", "list", "--repo", repo, "--author", "@me", "--state", "open",
                        "--json", "number,title,url,headRefName", cwd=path).stdout)
    bot_prs = [p for p in prs if p["headRefName"].startswith("claude/daily-")]
    prompt = (PROMPTS / "code.md").read_text()
    for k, v in {"{TODAY}": TODAY.isoformat(), "{REPO}": repo, "{DEFAULT_BRANCH}": default,
                 "{DATE_COMPACT}": TODAY.strftime("%Y%m%d"), "{GH_USER}": GH_USER,
                 "{OPEN_BOT_PRS}": json.dumps(bot_prs, ensure_ascii=False) if bot_prs else "없음"}.items():
        prompt = prompt.replace(k, v)
    tools = ["Read", "Edit", "Write", "Glob", "Grep", "Bash(git:*)", "Bash(gh:*)", "Bash(npm:*)", "Bash(npx:*)",
             "Bash(pnpm:*)", "Bash(yarn:*)", "Bash(node:*)", "Bash(./gradlew:*)", "Bash(ls:*)", "Bash(cat:*)",
             "Bash(find:*)", "Bash(grep:*)", "Bash(head:*)", "Bash(tail:*)", "Bash(wc:*)", "Bash(diff:*)"]
    deny = ["Bash(gh pr merge:*)", "Bash(gh pr close:*)", "Bash(gh pr review:*)", "Bash(gh pr comment:*)",
            "Bash(gh issue close:*)", "Bash(gh issue comment:*)", "Bash(gh repo delete:*)", "Bash(gh repo edit:*)",
            "Bash(gh release:*)", "Bash(gh secret:*)", "Bash(git push --force:*)", "Bash(git push -f:*)",
            f"Bash(git push origin {default}:*)", f"Bash(git push origin HEAD:{default}:*)", "Read(**/.env*)"]
    out = extract_json(claude(prompt, path, MODELS["code"], tools=tools, disallowed=deny, timeout=2700), "code")
    out["repo"] = repo
    return out


def collect_review_requests():
    r = sh("gh", "search", "prs", "--review-requested=@me", "--state=open",
           "--json", "title,url,repository,createdAt,author", "--limit", "10", cwd=BASE)
    return [{"repo": p["repository"]["nameWithOwner"], "title": p["title"], "url": p["url"],
             "author": p["author"]["login"], "opened": p["createdAt"][:10]} for p in json.loads(r.stdout)
            if p["createdAt"][:10] >= (TODAY - dt.timedelta(days=30)).isoformat()]  # 오래 방치된 건 제외


# ───────────────────────── 가계부 ─────────────────────────
def collect_money():
    def tx(month):
        return http_json(f"http://127.0.0.1:8150/api/tx?month={month}")
    rows = tx(YESTERDAY.strftime("%Y-%m"))
    y = [t for t in rows if t["ts"].startswith(YESTERDAY.isoformat()) and t["kind"] == "expense"
         and not t.get("dup_of") and not t.get("canceled_by")]
    summ = http_json(f"http://127.0.0.1:8150/api/summary?month={TODAY:%Y-%m}")
    fixed = []
    for f in (VAULT / "20 Areas/돈관리/고정지출").glob("*.md"):
        fm = frontmatter(f.read_text())
        if fm.get("payday", "").isdigit() and 0 <= int(fm["payday"]) - TODAY.day <= 3:
            fixed.append({"note": f.stem, "amount": fm.get("amount"), "payday": int(fm["payday"])})
    return {"date": YESTERDAY.isoformat(), "total": sum(t["amount"] for t in y),
            "items": [{"time": t["ts"][11:16], "merchant": t["merchant"], "amount": t["amount"], "category": t["category"]} for t in y],
            "month_to_date": {"spent": summ.get("spent"), "income": summ.get("income"), "by_category": summ.get("expense_by_category")},
            "fixed_due_3days": fixed}


# ───────────────────────── 볼트 ─────────────────────────
def collect_vault():
    excl = [":(exclude).obsidian", ":(exclude)**/자동집계/**", ":(exclude)00 Inbox/브리핑/**", ":(exclude)10 Projects/인턴지원/채용 브리핑/**"]
    base = sh("git", "rev-list", "-1", "--before=36 hours ago", "HEAD", check=False).stdout.strip()
    diff = sh("git", "-c", "core.quotepath=off", "diff", "--stat", f"{base}..HEAD", "--", ".", *excl).stdout if base else ""
    patch = sh("git", "-c", "core.quotepath=off", "diff", "-U1", f"{base}..HEAD", "--", ".", *excl).stdout if base else \
        sh("git", "-c", "core.quotepath=off", "log", "-p", "--since=36 hours ago", "--", ".", *excl).stdout
    todos = []
    for f in VAULT.rglob("*.md"):
        rel = f.relative_to(VAULT)
        if rel.parts[0] in (".obsidian", "90 Templates") or "브리핑" in str(rel):
            continue
        for line in f.read_text(errors="ignore").splitlines():
            m = re.match(r"\s*- \[ \]\s+(\S.*)", line)
            if m:
                todos.append(f"[[{f.stem}]] {m.group(1)}")
    dailies = sorted((VAULT / "00 Inbox/Daily").glob("*.md"))[-3:]
    return {"changed_files": diff[-3000:], "diff": patch[:18000], "open_checkboxes": todos[:80],
            "recent_daily_notes": {d.stem: d.read_text()[:2500] for d in dailies},
            "application_deadlines": tracked_applications()}


# ───────────────────────── 날씨 · 뉴스 ─────────────────────────
WMO = {0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "안개", 51: "이슬비", 53: "이슬비", 55: "이슬비",
       61: "비", 63: "비", 65: "강한 비", 66: "어는 비", 67: "어는 비", 71: "눈", 73: "눈", 75: "많은 눈", 77: "싸락눈",
       80: "소나기", 81: "소나기", 82: "강한 소나기", 85: "눈 소나기", 86: "눈 소나기", 95: "뇌우", 96: "뇌우", 99: "뇌우"}


def collect_weather():
    out = {}
    for name, (lat, lon) in PLACES.items():
        w = http_json(f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&timezone=Asia%2FSeoul&forecast_days=1"
                      "&daily=temperature_2m_max,temperature_2m_min,apparent_temperature_min,precipitation_probability_max,weather_code"
                      "&hourly=temperature_2m,precipitation_probability")
        a = http_json(f"https://air-quality-api.open-meteo.com/v1/air-quality?latitude={lat}&longitude={lon}"
                      "&timezone=Asia%2FSeoul&forecast_days=1&hourly=pm10,pm2_5")
        d, h = w["daily"], w["hourly"]
        day_idx = [i for i, t in enumerate(a["hourly"]["time"]) if 8 <= int(t[11:13]) <= 20]
        pm10 = [a["hourly"]["pm10"][i] for i in day_idx if a["hourly"]["pm10"][i] is not None]
        pm25 = [a["hourly"]["pm2_5"][i] for i in day_idx if a["hourly"]["pm2_5"][i] is not None]
        out[name] = {"sky": WMO.get(d["weather_code"][0], str(d["weather_code"][0])),
                     "min": d["temperature_2m_min"][0], "max": d["temperature_2m_max"][0],
                     "feels_min": d["apparent_temperature_min"][0], "rain_prob_max": d["precipitation_probability_max"][0],
                     "hourly": {f"{hh}시": f"{h['temperature_2m'][hh]}°C/강수 {h['precipitation_probability'][hh]}%" for hh in (8, 12, 18, 22)},
                     "pm10_max": max(pm10) if pm10 else None, "pm25_max": max(pm25) if pm25 else None}
    out["_미세먼지기준"] = "PM10 좋음≤30 보통≤80 나쁨≤150 / PM2.5 좋음≤15 보통≤35 나쁨≤75 (μg/m³)"
    return out


def collect_news():
    req = urllib.request.Request("https://news.hada.io/rss/news", headers={"User-Agent": "Mozilla/5.0 daily-brief"})
    root = ET.fromstring(urllib.request.urlopen(req, timeout=20).read())
    ns = {"a": "http://www.w3.org/2005/Atom"}
    items = []
    for e in root.findall("a:entry", ns)[:40]:
        link = e.find("a:link", ns)
        summary = re.sub(r"<[^>]+>", " ", e.findtext("a:content", "", ns) or e.findtext("a:summary", "", ns))
        items.append({"title": e.findtext("a:title", "", ns), "url": link.get("href") if link is not None else "",
                      "published": e.findtext("a:published", "", ns)[:10], "summary": re.sub(r"\s+", " ", summary)[:200]})
    return items


# ───────────────────────── 조립 · 전달 ─────────────────────────
def compose(data, jobs_note):
    prompt = (PROMPTS / "compose.md").read_text().replace("{TODAY}", TODAY.isoformat()) \
        .replace("{OWNER_BIO}", OWNER_BIO).replace("{WEEKDAY}", WD[TODAY.weekday()] + "요일").replace("{JOBS_NOTE}", jobs_note) \
        .replace("{DATA}", json.dumps(data, ensure_ascii=False, indent=1, default=str))
    text = claude(prompt, BASE, MODELS["compose"], timeout=900)
    (BASE / "last_compose.txt").write_text(text)
    md, _, tg = text.partition("===TELEGRAM===")
    return md.strip(), tg.strip()


def git_sync():
    sh("git", "add", "00 Inbox/브리핑", "10 Projects/인턴지원/채용 브리핑")
    if sh("git", "diff", "--cached", "--quiet", check=False).returncode == 0:
        return
    sh("git", "commit", "-m", f"claude: 아침 브리핑 {TODAY}")
    for _ in range(3):
        sh("git", "pull", "--rebase", "--autostash", check=False)
        if sh("git", "push", check=False).returncode == 0:
            return
        time.sleep(10)
    raise RuntimeError("git push 실패")


def telegram(text):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        return
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)] or [""]
    for c in chunks:
        data = urllib.parse.urlencode({"chat_id": chat, "text": c, "disable_web_page_preview": "true"}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=20)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--skip", default="")
    ap.add_argument("--deliver-at", default=os.environ.get("DELIVER_AT", "08:00"))
    args = ap.parse_args()
    skip = set(filter(None, args.skip.split(",")))
    load_env()
    sh("git", "pull", "--ff-only", check=False)

    tasks = {"jobs": collect_jobs, "code": collect_code, "review_requests": collect_review_requests,
             "money": collect_money, "vault": collect_vault, "weather": collect_weather, "news": collect_news}
    data = {}
    with cf.ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        futs = {ex.submit(fn): k for k, fn in tasks.items() if k not in skip}
        for f in cf.as_completed(futs):
            k = futs[f]
            try:
                data[k] = f.result()
                log(f"{k} ok")
            except Exception as e:
                data[k] = {"error": str(e)[:300]}
                log(f"{k} 실패: {e}")
                traceback.print_exc()
    jobs_note = data.get("jobs", {}).get("note") or f"{TODAY} 채용 브리핑"

    md, tg = compose(data, jobs_note)
    if not args.now:
        h, m = map(int, args.deliver_at.split(":"))
        wait = (dt.datetime.combine(TODAY, dt.time(h, m), KST) - dt.datetime.now(KST)).total_seconds()
        if wait > 0:
            log(f"{args.deliver_at}까지 {int(wait)}초 대기")
            time.sleep(wait)

    BRIEF_DIR.mkdir(parents=True, exist_ok=True)
    note = BRIEF_DIR / f"{TODAY} 브리핑.md"
    note.write_text(f"---\ntype: 브리핑\ndate: {TODAY}\n---\n# 🌅 {TODAY:%m월 %d일} ({WD[TODAY.weekday()]}) 아침 브리핑\n\n{md}\n")
    sh("git", "pull", "--rebase", "--autostash", check=False)
    git_sync()
    try:
        telegram(tg or md)
    except Exception as e:
        log("telegram 실패:", e)
    log(f"완료 → {note}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("실패:", e)
        traceback.print_exc()
        sys.exit(1)
