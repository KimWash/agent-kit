// refvault agent: holds the vault key in memory and fills browser fields over CDP.
// Started by `refvault unlock`; the key arrives on stdin (never argv/env).
// Its socket API deliberately has NO way to read a value back.
import fs from 'node:fs';
import net from 'node:net';
import { SOCK, LOG, readFile, decrypt, originMatches } from './common.mjs';

const idleMin = Math.max(1, Number(process.argv[2]) || 30);
let key;
let idleTimer;
let expiresAt;

function bump() {
  clearTimeout(idleTimer);
  expiresAt = Date.now() + idleMin * 60000;
  idleTimer = setTimeout(shutdown, idleMin * 60000);
}
function shutdown() {
  if (key) key.fill(0);
  try { fs.unlinkSync(SOCK); } catch {}
  process.exit(0);
}
const load = () => decrypt(key, readFile());
const log = (item) => fs.appendFileSync(LOG, JSON.stringify({ t: new Date().toISOString(), ...item }) + '\n', { mode: 0o600 });

function parseRef(ref) {
  const m = String(ref || '').trim().match(/^(?:\{\{vault:)?([a-z0-9_-]+)\.([a-z0-9_-]+)(?:\}\})?$/i);
  if (!m) throw new Error(`Bad reference "${ref}" (expected entry.field or {{vault:entry.field}})`);
  return [m[1].toLowerCase(), m[2].toLowerCase()];
}

async function resolveWs({ ws, cdp }) {
  if (ws) return ws;
  if (!cdp) throw new Error('Need ws (browser.wsEndpoint()) or cdp (http://127.0.0.1:9222)');
  const r = await fetch(new URL('/json/version', cdp));
  return (await r.json()).webSocketDebuggerUrl;
}

async function fill(msg) {
  const [name, field] = parseRef(msg.ref);
  const ctx = { ref: `${name}.${field}`, selector: msg.selector };
  try {
    const entry = load().entries[name];
    if (!entry) throw new Error(`No entry "${name}"`);
    const f = entry.fields[field];
    if (!f) throw new Error(`Entry "${name}" has no field "${field}"`);
    if (!msg.selector) throw new Error('selector is required');

    const { default: puppeteer } = await import('puppeteer-core');
    const browser = await puppeteer.connect({ browserWSEndpoint: await resolveWs(msg), defaultViewport: null });
    try {
      const pages = (await Promise.all(browser.targets().filter((t) => t.type() === 'page').map(async (t) => [t, await t.page()])));
      let page;
      if (msg.targetId) page = pages.find(([t]) => t._targetId === msg.targetId)?.[1];
      else if (msg.urlContains) page = pages.find(([, p]) => p.url().includes(msg.urlContains))?.[1];
      else if (pages.length === 1) page = pages[0][1];
      if (!page) throw new Error('Could not identify the page (pass targetId, or urlContains when several tabs are open)');

      let el, frame;
      for (const fr of page.frames()) {
        el = await fr.$(msg.selector).catch(() => null);
        if (el) { frame = fr; break; }
      }
      if (!el) throw new Error(`No element matches ${msg.selector}`);

      // Origin is taken from the browser itself, not from the caller.
      const url = frame.url();
      ctx.origin = (() => { try { return new URL(url).origin; } catch { return url; } })();
      if (!entry.origins.some((p) => originMatches(url, p))) throw new Error(`"${name}" is not allowed on ${ctx.origin}`);

      const info = await el.evaluate((e) => ({
        tag: e.tagName.toLowerCase(),
        type: (e.getAttribute('type') || 'text').toLowerCase(),
        editable: (e.tagName === 'INPUT' || e.tagName === 'TEXTAREA') && !e.disabled && !e.readOnly,
      }));
      if (!info.editable) throw new Error(`${msg.selector} is not an editable input/textarea`);
      if (f.secret && !f.anyInput && info.type !== 'password')
        throw new Error(`"${name}.${field}" is secret and can only be filled into type=password inputs (found type=${info.type})`);

      // Clear, then type with real key events so frameworks (React/Vue) see the change.
      await el.focus();
      await el.evaluate((e) => e.select?.());
      await page.keyboard.press('Backspace');
      await el.type(f.value);
    } finally {
      await browser.disconnect();
    }
    log({ ...ctx, ok: true });
    return { ok: true, filled: ctx.ref, origin: ctx.origin };
  } catch (e) {
    log({ ...ctx, ok: false, error: e.message });
    throw e;
  }
}

async function handle(msg) {
  switch (msg?.type) {
    case 'status':
      return { ok: true, unlocked: true, expiresAt: new Date(expiresAt).toISOString(), idleMinutes: idleMin };
    case 'lock':
      setTimeout(shutdown, 10);
      return { ok: true };
    case 'list':
      bump();
      return {
        ok: true,
        entries: Object.entries(load().entries).sort(([a], [b]) => a.localeCompare(b)).map(([name, e]) => ({
          name,
          origins: e.origins,
          fields: Object.entries(e.fields).map(([n, f]) => ({ name: n, secret: !!f.secret, anyInput: !!f.anyInput })),
        })),
      };
    case 'fill':
      bump();
      return fill(msg);
    case 'redact': {
      // Output filter: replaces any secret value found in `text` with its reference. Never returns a value.
      let text = String(msg.text ?? '');
      for (const [name, e] of Object.entries(load().entries))
        for (const [fname, f] of Object.entries(e.fields))
          if (f.secret && f.value && f.value.length >= 4) {
            const v = f.value;
            const forms = new Set([
              v,
              encodeURIComponent(v),
              encodeURIComponent(v).toLowerCase(), // %2f vs %2F
              new URLSearchParams({ v }).toString().slice(2), // form encoding (space → +)
              JSON.stringify(v).slice(1, -1),
            ]);
            // Longest first so an encoded form isn't partially replaced by a shorter one.
            for (const form of [...forms].sort((a, b) => b.length - a.length))
              text = text.split(form).join(`[vault:${name}.${fname}]`);
          }
      return { ok: true, text };
    }
    default:
      throw new Error('Unknown request');
  }
}

// ---------- start ----------
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (d) => (input += d));
process.stdin.on('end', () => {
  key = Buffer.from(input.trim(), 'base64');
  input = '';
  load(); // fail fast on a bad key
  try { fs.unlinkSync(SOCK); } catch {}
  const old = process.umask(0o177);
  const server = net.createServer((sock) => {
    let buf = '';
    sock.on('error', () => {});
    sock.on('data', (d) => {
      buf += d;
      let i;
      while ((i = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, i);
        buf = buf.slice(i + 1);
        let msg;
        try { msg = JSON.parse(line); } catch { sock.write('{"ok":false,"error":"bad json"}\n'); continue; }
        handle(msg).then(
          (r) => sock.write(JSON.stringify(r) + '\n'),
          (e) => sock.write(JSON.stringify({ ok: false, error: e.message }) + '\n')
        );
      }
    });
  });
  server.listen(SOCK, () => {
    process.umask(old);
    fs.chmodSync(SOCK, 0o600);
    bump();
  });
  for (const s of ['SIGTERM', 'SIGINT', 'SIGHUP']) process.on(s, shutdown);
});
