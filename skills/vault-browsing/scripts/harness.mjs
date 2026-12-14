// vault-browsing harness: drive the persistent headless browser without ever seeing credentials.
//
//   import { run, page, fill, out, text, fields, shot, vault } from '/home/YOU/.claude/skills/vault-browsing/scripts/harness.mjs';
//   await run(async (browser) => {
//     const p = await page(browser, { url: 'https://github.com/login' });
//     await fill(p, '#login_field', 'github.username');
//     await fill(p, '#password', 'github.password');
//     await Promise.all([p.waitForNavigation(), p.click('[type=submit]')]);
//     await out('now at', p.url(), await text(p, 1500));
//   });
//
// Rules this module enforces/encourages:
//   - Credentials go in only via fill() (refvault agent types them; the value never enters this process).
//   - Everything you print should go through out() / text() / fields(): output is passed through the
//     vault's redactor, and password inputs are reported as (filled)/(empty), never their value.
//
// Stealth: puppeteer-extra-plugin-stealth evasions are applied to every tab this process touches.
// Page-level injections (evaluateOnNewDocument, UA override) die with the CDP session, and run()
// disconnects after every script, so they are re-applied per connection: on each page() result
// and on every tab created while connected. Launch-level flags in browser.sh cover the gaps.
// Set VAULT_BROWSER_STEALTH=0 to disable.
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';

const RV = process.env.REFVAULT_HOME || path.join(os.homedir(), 'ref-vault-cli');
const require = createRequire(path.join(RV, 'package.json'));
const puppeteer = require('puppeteer-core');
const rv = await import(path.join(RV, 'index.mjs'));
const { request } = await import(path.join(RV, 'lib/common.mjs'));

// ---- stealth -------------------------------------------------------------------------------
const localRequire = createRequire(import.meta.url);
const STEALTH = process.env.VAULT_BROWSER_STEALTH !== '0';
const LOCALE = process.env.VAULT_BROWSER_LOCALE || 'ko-KR,ko,en-US,en';
// Launch-only evasions are handled by browser.sh flags instead.
const LAUNCH_ONLY = new Set(['defaultArgs']);
const EVASION_OPTS = {
  'user-agent-override': { locale: LOCALE },
  'navigator.languages': { languages: LOCALE.split(',') },
};
let evasions = [];
if (STEALTH) {
  const stealth = localRequire('puppeteer-extra-plugin-stealth')();
  evasions = [...stealth.enabledEvasions]
    .filter((e) => !LAUNCH_ONLY.has(e))
    .map((e) => localRequire(`puppeteer-extra-plugin-stealth/evasions/${e}`)(EVASION_OPTS[e] || {}))
    .filter((pl) => typeof pl.onPageCreated === 'function');
}
const hardened = new WeakMap(); // page -> Promise (per connection; sessions are new each run)

/** Apply stealth evasions to a page once per connection. Takes effect from its next navigation. */
export async function harden(p) {
  if (!STEALTH || p.isClosed()) return p;
  if (!hardened.has(p)) {
    hardened.set(p, (async () => {
      for (const ev of evasions) {
        try { await ev.onPageCreated(p); } catch (e) { if (process.env.VAULT_BROWSER_DEBUG) console.error(`stealth ${ev.name}: ${e.message}`); }
      }
    })());
  }
  await hardened.get(p);
  return p;
}

export const CDP = `http://127.0.0.1:${process.env.VAULT_BROWSER_PORT || 9222}`;
export { puppeteer };

/** Connect to the persistent browser (start it with scripts/browser.sh up). */
export async function connect() {
  let r;
  try { r = await fetch(`${CDP}/json/version`); } catch {
    throw new Error(`browser not running: run ~/.claude/skills/vault-browsing/scripts/browser.sh up`);
  }
  const { webSocketDebuggerUrl } = await r.json();
  const b = await puppeteer.connect({ browserWSEndpoint: webSocketDebuggerUrl, defaultViewport: { width: 1280, height: 900 } });
  if (STEALTH) {
    // Tabs created while connected (newPage(), popups, target=_blank) get hardened as soon as they appear.
    b.on('targetcreated', async (t) => {
      if (t.type() !== 'page') return;
      try { const p = await t.page(); if (p) await harden(p); } catch {}
    });
  }
  return b;
}

/** Connect, run fn(browser), always disconnect (the browser and its tabs keep running). */
export async function run(fn) {
  const b = await connect();
  try { return await fn(b); } finally { await b.disconnect(); }
}

/**
 * Get a tab. {url} → reuse a tab already on that origin+path or open a new one and navigate.
 * {match} → existing tab whose URL contains the text. Neither → most recent tab.
 */
export async function page(browser, { url, match, newTab = false, waitUntil = 'domcontentloaded' } = {}) {
  const pages = (await browser.pages()).filter((p) => !p.url().startsWith('devtools://'));
  if (match) {
    const p = pages.find((x) => x.url().includes(match));
    if (!p) throw new Error(`no open tab matches "${match}"`);
    return harden(p);
  }
  if (url) {
    let p = newTab ? null : pages.find((x) => x.url() === 'about:blank') || null;
    if (!p) p = await browser.newPage();
    await harden(p);
    await p.goto(url, { waitUntil });
    return p;
  }
  return harden(pages.at(-1) || (await browser.newPage()));
}

/** Fill a field from the vault by reference ("entry.field"). Returns {ok, filled, origin}. */
export const fill = rv.fill;

/** Vault metadata only: [{name, origins, fields:[{name, secret}]}]. */
export const vault = { list: rv.list, status: () => request({ type: 'status' }, 3000).catch(() => ({ ok: false, unlocked: false })) };

/** Replace any vault secret appearing in text with [vault:entry.field]. */
export async function redact(s) {
  try {
    const r = await request({ type: 'redact', text: String(s) }, 10000);
    return r.ok ? r.text : String(s);
  } catch {
    return String(s); // vault locked → no fills could have happened this session
  }
}

/** Safe print: stringifies, redacts, logs. Use this instead of console.log for page-derived data. */
export async function out(...parts) {
  const s = parts.map((p) => (typeof p === 'string' ? p : JSON.stringify(p, null, 2))).join(' ');
  console.log(await redact(s));
}

/** Visible page text (redacted), optionally truncated. */
export async function text(p, max = 4000) {
  const t = await p.evaluate(() => document.body?.innerText || '');
  return redact(t.length > max ? t.slice(0, max) + `\n…[${t.length - max} more chars]` : t);
}

/** Form controls with suggested selectors. Password values are never read, only (filled)/(empty). */
export async function fields(p) {
  const list = await p.evaluate(() => {
    const css = (e) => {
      if (e.id && document.querySelectorAll(`#${CSS.escape(e.id)}`).length === 1) return `#${CSS.escape(e.id)}`;
      if (e.name) return `${e.tagName.toLowerCase()}[name="${e.name}"]`;
      const all = [...document.querySelectorAll(e.tagName)];
      return `${e.tagName.toLowerCase()}:nth-of-type(${all.indexOf(e) + 1})`;
    };
    return [...document.querySelectorAll('input, textarea, select, button, [role=button]')]
      .filter((e) => e.type !== 'hidden' && e.offsetParent !== null)
      .slice(0, 80)
      .map((e) => {
        const type = (e.getAttribute('type') || e.tagName).toLowerCase();
        const label = e.labels?.[0]?.innerText || e.getAttribute('aria-label') || e.placeholder || e.innerText || '';
        const isPw = type === 'password';
        const value = isPw ? (e.value ? '(filled)' : '(empty)') : e.tagName === 'BUTTON' ? undefined : (e.value || '').slice(0, 80);
        return { selector: css(e), type, label: label.trim().slice(0, 60), value };
      });
  });
  return JSON.parse(await redact(JSON.stringify(list)));
}

/** Screenshot to a file (password inputs are masked by the browser). Read the PNG to look at it. */
export async function shot(p, file, opts = {}) {
  await p.screenshot({ path: file, ...opts });
  return file;
}

/** Human hand-off (CAPTCHA etc.): stream this tab to the user's phone over Tailscale. See relay.mjs. */
export { handoff, captcha } from './relay.mjs';
