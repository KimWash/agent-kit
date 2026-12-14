// Human hand-off for vault-browsing: stream one tab to the user's phone so they can solve a CAPTCHA
// (or any step that needs a human), forwarding their taps / drags / text back into the tab.
//
//   import { handoff, captcha } from '.../harness.mjs';
//   if (await captcha(p)) {
//     const r = await handoff(p, { reason: '로그인 캡차' });      // waits until solved / 완료 / timeout
//     if (r.status !== 'done') throw new Error(`handoff ${r.status}`);
//   }
//
// Security model:
//   - Listens only on the Tailscale IP, or on 127.0.0.1 when tailscaled runs in userspace mode (it forwards
//     tailnet connections to loopback). Never 0.0.0.0 or the LAN address.
//   - A random token is required on every request. The server and token die when handoff() returns.
//   - Only screencast JPEG frames go out and only pointer/keyboard input comes in. The CDP port (9222)
//     is never exposed. Password inputs render masked in the frames.
//   - Text the user types through the relay goes through this process (p.keyboard). It's never logged.
//     The page tells the user not to type passwords there; credentials still go only through fill().
import http from 'node:http';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function tailscaleIp() {
  if (process.env.VAULT_RELAY_HOST) return process.env.VAULT_RELAY_HOST;
  try {
    const ip = execFileSync('tailscale', ['ip', '-4'], { encoding: 'utf8', timeout: 3000 }).trim().split('\n')[0];
    if (/^100\.\d+\.\d+\.\d+$/.test(ip)) return ip;
  } catch {}
  return null;
}

// Bind to the Tailscale IP if the kernel has it (tun mode). With tailscaled --tun=userspace-networking
// (this server) the IP isn't on any interface; tailscaled forwards inbound tailnet TCP to 127.0.0.1:<port>,
// so listen on loopback and still hand out the Tailscale address. Never binds a LAN/public interface.
async function listen(server, port) {
  const ts = tailscaleIp();
  const tryListen = (h) => new Promise((r, j) => { server.once('error', j); server.listen(port, h, () => { server.off('error', j); r(h); }); });
  if (ts) {
    try { await tryListen(ts); return { linkHost: ts, bound: ts }; }
    catch (e) { if (e.code !== 'EADDRNOTAVAIL') throw e; }
  }
  await tryListen('127.0.0.1');
  return { linkHost: ts || '127.0.0.1', bound: '127.0.0.1' };
}

function telegramConfig() {
  const file = process.env.VAULT_RELAY_TELEGRAM_ENV || path.join(os.homedir(), 'daily-brief/.env');
  try {
    const env = Object.fromEntries(
      fs.readFileSync(file, 'utf8').split('\n')
        .map((l) => l.match(/^\s*([A-Z_]+)\s*=\s*"?([^"\n]*)"?\s*$/)).filter(Boolean).map((m) => [m[1], m[2]]));
    if (env.TELEGRAM_BOT_TOKEN && env.TELEGRAM_CHAT_ID) return { token: env.TELEGRAM_BOT_TOKEN, chat: env.TELEGRAM_CHAT_ID };
  } catch {}
  return null;
}

async function notify(text) {
  if (process.env.VAULT_RELAY_TELEGRAM === '0') return false;
  const tg = telegramConfig();
  if (!tg) return false;
  try {
    const r = await fetch(`https://api.telegram.org/bot${tg.token}/sendMessage`, {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ chat_id: tg.chat, text, disable_web_page_preview: true }),
    });
    return r.ok;
  } catch { return false; }
}

/**
 * Detect a common CAPTCHA on the page (main frame + iframes).
 * Returns null, or { type: 'recaptcha'|'hcaptcha'|'turnstile'|'unknown', solved: boolean }.
 * "solved" means the widget's response field has a value. Its content is never returned.
 */
export async function captcha(p) {
  const frames = p.frames().map((f) => f.url());
  const type =
    frames.some((u) => /google\.com\/recaptcha|recaptcha\.net\/recaptcha/.test(u)) ? 'recaptcha' :
    frames.some((u) => /hcaptcha\.com/.test(u)) ? 'hcaptcha' :
    frames.some((u) => /challenges\.cloudflare\.com/.test(u)) ? 'turnstile' : null;
  const dom = await p.evaluate(() => {
    const filled = (sel) => [...document.querySelectorAll(sel)].some((e) => (e.value || '').length > 0);
    const present = !!document.querySelector('.g-recaptcha, .h-captcha, .cf-turnstile, [name="g-recaptcha-response"], [name="h-captcha-response"], [name="cf-turnstile-response"]');
    const solved = filled('[name="g-recaptcha-response"], [name="h-captcha-response"], [name="cf-turnstile-response"]');
    const text = /captcha|자동입력\s*방지|보안\s*문자|로봇이\s*아닙니다|I'm not a robot|verify you are human/i.test(document.body?.innerText || '');
    return { present, solved, text };
  }).catch(() => ({ present: false, solved: false, text: false }));
  if (!type && !dom.present && !dom.text) return null;
  return { type: type || 'unknown', solved: dom.solved };
}

/** Normalized (0..1) viewport rect around the visible CAPTCHA widget(s)/challenge, or null. */
async function focusRect(p) {
  return p.evaluate(() => {
    const vw = innerWidth, vh = innerHeight;
    const rs = [...document.querySelectorAll('iframe')]
      .filter((f) => /recaptcha|hcaptcha|challenges\.cloudflare/.test(f.src || ''))
      .filter((f) => (f.checkVisibility ? f.checkVisibility({ visibilityProperty: true, opacityProperty: true }) : f.offsetParent))
      .map((f) => f.getBoundingClientRect())
      .filter((r) => r.width > 30 && r.height > 30 && r.bottom > 0 && r.right > 0 && r.top < vh && r.left < vw);
    if (!rs.length) return null;
    const pad = 24;
    let x0 = Math.min(...rs.map((r) => r.left)) - pad, y0 = Math.min(...rs.map((r) => r.top)) - pad;
    let x1 = Math.max(...rs.map((r) => r.right)) + pad, y1 = Math.max(...rs.map((r) => r.bottom)) + pad;
    if (x1 - x0 < 360) { const c = (x0 + x1) / 2; x0 = c - 180; x1 = c + 180; }
    x0 = Math.max(0, x0); y0 = Math.max(0, y0); x1 = Math.min(vw, x1); y1 = Math.min(vh, y1);
    const q = (n) => Math.round(n * 1000) / 1000;
    return { x: q(x0 / vw), y: q(y0 / vh), w: q((x1 - x0) / vw), h: q((y1 - y0) / vh) };
  }).catch(() => null);
}

/**
 * Hand the tab to the user. Resolves { status: 'done'|'cancelled'|'timeout', by } when they press 완료,
 * when `until` is satisfied, when they cancel, or on timeout.
 *   reason   short Korean text shown in the notification and on the page
 *   until    'captcha' (default: CAPTCHA solved or gone), 'manual' (only the 완료 button),
 *            { url: 'substring' }, { gone: 'css selector' }, or async (page) => boolean
 *   timeout  ms (default 5 min)
 */
export async function handoff(p, { reason = '사용자 확인이 필요해요', until = 'captcha', timeout = 5 * 60_000, notifyUser = true } = {}) {
  const token = crypto.randomBytes(18).toString('base64url');
  const port = Number(process.env.VAULT_RELAY_PORT || 0);
  const origin0 = (() => { try { return new URL(p.url()).host; } catch { return p.url(); } })();

  await p.bringToFront().catch(() => {});
  const cdp = await p.createCDPSession();
  let frame = null, meta = { deviceWidth: 1280, deviceHeight: 900, offsetTop: 0 };
  const clients = new Set();
  let focus = null;
  const pushFocus = async () => {
    const f = await focusRect(p);
    if (JSON.stringify(f) === JSON.stringify(focus)) return;
    focus = f;
    for (const res of clients) res.write(`event: focus\ndata: ${JSON.stringify(focus)}\n\n`);
  };
  cdp.on('Page.screencastFrame', ({ data, metadata, sessionId }) => {
    frame = data; meta = metadata;
    cdp.send('Page.screencastFrameAck', { sessionId }).catch(() => {});
    for (const res of clients) res.write(`data: ${data}\n\n`);
  });
  await cdp.send('Page.startScreencast', { format: 'jpeg', quality: 70, maxWidth: 1280, maxHeight: 1600, everyNthFrame: 1 });

  let finish;
  const finished = new Promise((r) => { finish = r; });
  let queue = Promise.resolve();
  const at = (nx, ny) => ({ x: Math.max(0, Math.min(1, nx)) * meta.deviceWidth, y: Math.max(0, Math.min(1, ny)) * meta.deviceHeight + (meta.offsetTop || 0) });
  const KEYS = new Set(['Enter', 'Backspace', 'Tab', 'Escape', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Space']);

  async function apply(ev) {
    switch (ev.t) {
      case 'down': { const { x, y } = at(ev.x, ev.y); await p.mouse.move(x, y, { steps: 3 }); await p.mouse.down(); break; }
      case 'move': { const { x, y } = at(ev.x, ev.y); await p.mouse.move(x, y); break; }
      case 'up': { const { x, y } = at(ev.x, ev.y); await p.mouse.move(x, y); await p.mouse.up(); break; }
      case 'wheel': await p.mouse.wheel({ deltaY: Math.max(-2000, Math.min(2000, Number(ev.dy) || 0)) }); break;
      case 'text': if (typeof ev.s === 'string') await p.keyboard.type(ev.s.slice(0, 500), { delay: 40 }); break;
      case 'key': if (KEYS.has(ev.k)) await p.keyboard.press(ev.k === 'Space' ? ' ' : ev.k); break;
      case 'done': finish({ status: 'done', by: 'user' }); break;
      case 'cancel': finish({ status: 'cancelled', by: 'user' }); break;
    }
  }

  const server = http.createServer((req, res) => {
    const u = new URL(req.url, 'http://x');
    if (u.searchParams.get('t') !== token) { res.writeHead(403).end(); return; }
    res.setHeader('cache-control', 'no-store');
    res.setHeader('x-frame-options', 'DENY');
    res.setHeader('referrer-policy', 'no-referrer');
    if (req.method === 'GET' && u.pathname === '/') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' }).end(PAGE(reason, origin0, token));
    } else if (req.method === 'GET' && u.pathname === '/frames') {
      res.writeHead(200, { 'content-type': 'text/event-stream', connection: 'keep-alive' });
      res.write('retry: 1000\n\n');
      if (frame) res.write(`data: ${frame}\n\n`);
      res.write(`event: focus\ndata: ${JSON.stringify(focus)}\n\n`);
      clients.add(res);
      req.on('close', () => clients.delete(res));
    } else if (req.method === 'POST' && u.pathname === '/input') {
      let body = '';
      req.on('data', (c) => { body += c; if (body.length > 1e5) req.destroy(); });
      req.on('end', () => {
        let evs; try { evs = [].concat(JSON.parse(body)); } catch { res.writeHead(400).end(); return; }
        queue = queue.then(async () => { for (const ev of evs) await apply(ev).catch(() => {}); });
        res.writeHead(204).end();
      });
    } else res.writeHead(404).end();
  });
  const { linkHost: host } = await listen(server, port);
  await pushFocus();
  const link = `http://${host}:${server.address().port}/?t=${token}`;

  // Print the link right away so a background-run caller (Claude) can relay it in chat.
  console.log(`[handoff] ${reason} (${origin0})\n[handoff] open on phone (Tailscale): ${link}`);
  if (host === '127.0.0.1') console.log('[handoff] warning: Tailscale IP not found; link only works on this server');
  if (notifyUser) {
    const sent = await notify(`🧩 ${reason}\n사이트: ${origin0}\n아래 링크를 열어서 직접 풀어주세요 (${Math.round(timeout / 60000)}분 안에):\n${link}`);
    console.log(`[handoff] telegram: ${sent ? 'sent' : 'not sent'}`);
  }

  // Auto-completion watcher.
  let sawCaptcha = false;
  const watcher = (async () => {
    const t0 = Date.now();
    while (Date.now() - t0 < timeout) {
      await sleep(1000);
      await pushFocus();
      try {
        if (until === 'manual') continue;
        if (until === 'captcha') {
          const c = await captcha(p);
          if (c) sawCaptcha = true;
          if (c?.solved || (sawCaptcha && !c)) { await sleep(800); return finish({ status: 'done', by: 'auto' }); }
        } else if (typeof until === 'function') {
          if (await until(p)) return finish({ status: 'done', by: 'auto' });
        } else if (until?.url) {
          if (p.url().includes(until.url)) return finish({ status: 'done', by: 'auto' });
        } else if (until?.gone) {
          if (!(await p.$(until.gone))) return finish({ status: 'done', by: 'auto' });
        }
      } catch { /* page navigating; try again */ }
    }
    finish({ status: 'timeout', by: 'timer' });
  })();

  const result = await finished;
  await queue.catch(() => {});
  for (const res of clients) { res.write('event: end\ndata: x\n\n'); res.end(); }
  server.close(); server.closeAllConnections?.();
  await cdp.send('Page.stopScreencast').catch(() => {});
  await cdp.detach().catch(() => {});
  void watcher;
  console.log(`[handoff] ${result.status} (${result.by})`);
  return result;
}

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const PAGE = (reason, origin, token) => `<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>브라우저 넘겨받기</title>
<style>
:root{--bg:#f6f6f4;--fg:#1d1d1b;--muted:#6b6b66;--card:#fff;--line:#deded8;--accent:#2f6fde;--ok:#1f8a4c;--bad:#c2412d}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--fg:#ecebe6;--muted:#9a9a93;--card:#1f1f1d;--line:#34342f;--accent:#6c9cff;--ok:#4cc27e;--bad:#ff7b66}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo",sans-serif;padding:12px 12px calc(12px + env(safe-area-inset-bottom))}
header{display:flex;justify-content:space-between;gap:8px;align-items:baseline;margin-bottom:8px}
h1{font-size:16px;margin:0}.muted{color:var(--muted);font-size:12px}
#wrap{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;position:relative}
#screen{display:block;width:100%;max-width:none;height:auto;touch-action:pinch-zoom;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none;min-height:200px}
.row{display:flex;gap:6px;margin-top:8px;flex-wrap:wrap}
button,input{font:inherit;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg);padding:9px 12px}
input{flex:1;min-width:0}button{cursor:pointer}
.primary{background:var(--ok);border-color:var(--ok);color:#fff;font-weight:600;flex:1}
.danger{color:var(--bad)}
#st{font-size:12px}.end{position:fixed;inset:0;background:var(--bg);display:none;place-items:center;font-size:17px;text-align:center;padding:24px}
</style></head><body>
<header><h1>${esc(reason)}</h1><span id="st" class="muted">연결 중…</span></header>
<div class="muted" style="margin-bottom:8px">${esc(origin)} · 화면을 탭하면 그 위치가 클릭되고, 끌면 드래그돼요. 두 손가락으로 확대할 수 있어요.</div>
<div id="wrap"><img id="screen" alt="원격 브라우저 화면" draggable="false"></div>
<div class="row"><button id="zoom" style="display:none">전체 보기</button><button data-wheel="-500">▲ 위로</button><button data-wheel="500">▼ 아래로</button><button data-key="Tab">Tab</button><button data-key="Backspace">⌫</button><button data-key="Enter">Enter</button></div>
<form class="row" id="tf"><input id="ti" placeholder="입력할 글자 (비밀번호는 입력하지 마세요)" autocomplete="off" autocapitalize="off" spellcheck="false"><button>보내기</button></form>
<div class="row"><button class="primary" id="done">완료</button><button class="danger" id="cancel">취소</button></div>
<div class="end" id="end"></div>
<script>
const T=${JSON.stringify(token)},img=document.getElementById('screen'),st=document.getElementById('st'),wrap=document.getElementById('wrap'),zb=document.getElementById('zoom');
let focus=null,zoom=true;
function layout(){
  const W=wrap.clientWidth,nw=img.naturalWidth||1280,nh=img.naturalHeight||900;
  if(zoom&&focus){const Wi=W/focus.w,Hi=Wi*nh/nw;img.style.width=Wi+'px';img.style.marginLeft=(-focus.x*Wi)+'px';img.style.marginTop=(-focus.y*Hi)+'px';wrap.style.height=(focus.h*Hi)+'px';}
  else{img.style.width='100%';img.style.marginLeft=img.style.marginTop='0';wrap.style.height='';}
  zb.style.display=focus?'':'none';zb.textContent=zoom?'전체 보기':'캡차 확대';
}
zb.onclick=()=>{zoom=!zoom;layout();};
addEventListener('resize',layout);
let q=Promise.resolve();
const send=(ev)=>{q=q.then(()=>fetch('/input?t='+T,{method:'POST',body:JSON.stringify(ev)}).catch(()=>{}));};
const es=new EventSource('/frames?t='+T);
es.onmessage=(e)=>{img.src='data:image/jpeg;base64,'+e.data;st.textContent='연결됨';};
img.onload=layout;
es.addEventListener('focus',(e)=>{focus=JSON.parse(e.data);layout();});
es.onerror=()=>{st.textContent='재연결 중…';};
es.addEventListener('end',()=>{es.close();showEnd('끝났어요. 이 창은 닫아도 돼요.');});
function showEnd(m){const d=document.getElementById('end');d.textContent=m;d.style.display='grid';}
const pos=(e)=>{const r=img.getBoundingClientRect();return{x:(e.clientX-r.left)/r.width,y:(e.clientY-r.top)/r.height};};
let down=false,last=0,pid=null;
img.addEventListener('pointerdown',(e)=>{if(!e.isPrimary)return;e.preventDefault();down=true;pid=e.pointerId;img.setPointerCapture(pid);send({t:'down',...pos(e)});});
img.addEventListener('pointermove',(e)=>{if(!down||e.pointerId!==pid)return;const n=Date.now();if(n-last<40)return;last=n;send({t:'move',...pos(e)});});
const up=(e)=>{if(!down||e.pointerId!==pid)return;down=false;send({t:'up',...pos(e)});};
img.addEventListener('pointerup',up);img.addEventListener('pointercancel',up);
img.addEventListener('wheel',(e)=>{e.preventDefault();send({t:'wheel',dy:e.deltaY});},{passive:false});
document.querySelectorAll('[data-wheel]').forEach(b=>b.onclick=()=>send({t:'wheel',dy:+b.dataset.wheel}));
document.querySelectorAll('[data-key]').forEach(b=>b.onclick=()=>send({t:'key',k:b.dataset.key}));
document.getElementById('tf').onsubmit=(e)=>{e.preventDefault();const i=document.getElementById('ti');if(i.value){send({t:'text',s:i.value});i.value='';}};
document.getElementById('done').onclick=()=>{send({t:'done'});};
document.getElementById('cancel').onclick=()=>{send({t:'cancel'});};
</script></body></html>`;
