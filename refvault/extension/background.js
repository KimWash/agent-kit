// Ref Vault — background service worker.
// Holds the only code path that ever sees decrypted secrets.
//
// Storage layout
//   chrome.storage.local   { vault: {v, salt, iterations, iv, ct}, settings: {autoLockMin}, log: [...] }
//   chrome.storage.session { session: {key, expires} }   (in-memory, trusted contexts only, wiped on browser exit)

const ITERATIONS = 600000;
const NAME_RE = /^[a-z0-9_-]{1,64}$/;
const PATTERN_RE = /^(https?):\/\/(\*\.)?([a-z0-9.-]+)(?::(\d+))?\/?$/i;
const LOG_MAX = 50;
const enc = new TextEncoder();
const dec = new TextDecoder();

chrome.storage.session.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' });
chrome.alarms.create('autolock', { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener(async (a) => {
  if (a.name !== 'autolock') return;
  const { session } = await chrome.storage.session.get('session');
  if (session && Date.now() > session.expires) await lock();
});

// ---------- crypto helpers ----------
function toB64(buf) {
  const a = new Uint8Array(buf);
  let s = '';
  for (let i = 0; i < a.length; i++) s += String.fromCharCode(a[i]);
  return btoa(s);
}
const fromB64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));

async function deriveKey(password, salt, iterations) {
  const base = await crypto.subtle.importKey('raw', enc.encode(password), 'PBKDF2', false, ['deriveKey']);
  return crypto.subtle.deriveKey(
    { name: 'PBKDF2', salt, iterations, hash: 'SHA-256' },
    base,
    { name: 'AES-GCM', length: 256 },
    true,
    ['encrypt', 'decrypt']
  );
}
async function encryptJSON(key, obj) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, enc.encode(JSON.stringify(obj)));
  return { iv: toB64(iv), ct: toB64(ct) };
}
async function decryptJSON(key, { iv, ct }) {
  const pt = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: fromB64(iv) }, key, fromB64(ct));
  return JSON.parse(dec.decode(pt));
}

// ---------- state ----------
async function getSettings() {
  const { settings } = await chrome.storage.local.get('settings');
  return { autoLockMin: 15, ...settings };
}
async function getStored() {
  const { vault } = await chrome.storage.local.get('vault');
  return vault || null;
}
async function startSession(key) {
  const raw = await crypto.subtle.exportKey('raw', key);
  const { autoLockMin } = await getSettings();
  await chrome.storage.session.set({ session: { key: toB64(raw), expires: Date.now() + autoLockMin * 60000 } });
}
async function lock() {
  await chrome.storage.session.remove('session');
}
// Returns the vault key (sliding the auto-lock timer) or null if locked.
async function getKey() {
  const { session } = await chrome.storage.session.get('session');
  if (!session) return null;
  if (Date.now() > session.expires) {
    await lock();
    return null;
  }
  const { autoLockMin } = await getSettings();
  session.expires = Date.now() + autoLockMin * 60000;
  await chrome.storage.session.set({ session });
  return crypto.subtle.importKey('raw', fromB64(session.key), 'AES-GCM', false, ['encrypt', 'decrypt']);
}
async function requireKey() {
  const key = await getKey();
  if (!key) throw Object.assign(new Error('Vault is locked'), { locked: true });
  return key;
}
const loadVault = async (key) => decryptJSON(key, await getStored());
async function saveVault(key, data) {
  const stored = await getStored();
  await chrome.storage.local.set({ vault: { ...stored, ...(await encryptJSON(key, data)) } });
}
async function addLog(item) {
  const { log = [] } = await chrome.storage.local.get('log');
  log.unshift({ t: Date.now(), ...item });
  await chrome.storage.local.set({ log: log.slice(0, LOG_MAX) });
}

// ---------- origin binding ----------
function normalizePattern(p) {
  const m = p.trim().match(PATTERN_RE);
  if (!m) return null;
  return `${m[1].toLowerCase()}://${m[2] || ''}${m[3].toLowerCase()}${m[4] ? ':' + m[4] : ''}`;
}
function originMatches(origin, pattern) {
  const m = pattern.match(PATTERN_RE);
  if (!m) return false;
  let u;
  try { u = new URL(origin); } catch { return false; }
  if (u.protocol !== m[1] + ':') return false;
  if ((u.port || '') !== (m[4] || '')) return false;
  const host = u.hostname;
  return m[2] ? host === m[3] || host.endsWith('.' + m[3]) : host === m[3];
}

// ---------- resolve (called by content scripts) ----------
async function resolve({ ref, field, inputType }, sender) {
  if (!sender.tab) return { ok: false, error: 'Not from a tab' };
  const origin = sender.origin || new URL(sender.url).origin;
  ref = String(ref || '').toLowerCase();
  field = String(field || '').toLowerCase();
  const fail = async (error) => {
    await addLog({ ref, field, origin, ok: false, error });
    return { ok: false, error };
  };

  const key = await getKey();
  if (!key) return fail('Vault is locked: unlock it from the toolbar icon');
  const data = await loadVault(key);
  const entry = data.entries[ref];
  if (!entry) return fail(`No entry "${ref}"`);
  if (!entry.origins.some((p) => originMatches(origin, p))) return fail(`"${ref}" is not allowed on ${origin}`);
  const f = entry.fields[field];
  if (!f) return fail(`Entry "${ref}" has no field "${field}"`);
  if (f.secret && !f.anyInput && inputType !== 'password')
    return fail(`"${ref}.${field}" is secret and can only be filled into password fields`);

  await addLog({ ref, field, origin, ok: true });
  return { ok: true, value: f.value };
}

// ---------- admin API (popup only) ----------
async function admin(msg) {
  switch (msg.type) {
    case 'status': {
      const stored = await getStored();
      return { ok: true, exists: !!stored, unlocked: !!(stored && (await getKey())), settings: await getSettings() };
    }
    case 'create': {
      if (await getStored()) throw new Error('Vault already exists');
      if (!msg.password || msg.password.length < 8) throw new Error('Master password must be at least 8 characters');
      const salt = crypto.getRandomValues(new Uint8Array(16));
      const key = await deriveKey(msg.password, salt, ITERATIONS);
      await chrome.storage.local.set({ vault: { v: 1, salt: toB64(salt), iterations: ITERATIONS } });
      await saveVault(key, { entries: {} });
      await startSession(key);
      return { ok: true };
    }
    case 'unlock': {
      const stored = await getStored();
      if (!stored) throw new Error('No vault yet');
      const key = await deriveKey(msg.password || '', fromB64(stored.salt), stored.iterations);
      try { await decryptJSON(key, stored); } catch { throw new Error('Wrong master password'); }
      await startSession(key);
      return { ok: true };
    }
    case 'lock':
      await lock();
      return { ok: true };
    case 'list': {
      const data = await loadVault(await requireKey());
      const { log = [] } = await chrome.storage.local.get('log');
      const entries = Object.entries(data.entries)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([name, e]) => ({
          name,
          origins: e.origins,
          fields: Object.entries(e.fields).map(([fname, f]) => ({
            name: fname,
            secret: !!f.secret,
            anyInput: !!f.anyInput,
            value: f.secret ? undefined : f.value, // secret values never leave the worker
          })),
        }));
      return { ok: true, entries, log };
    }
    case 'upsert': {
      const key = await requireKey();
      const data = await loadVault(key);
      const name = String(msg.name || '').trim().toLowerCase();
      if (!NAME_RE.test(name)) throw new Error('Name: use a-z, 0-9, _ or - (max 64)');
      const oldName = msg.oldName || null;
      if (name !== oldName && data.entries[name]) throw new Error(`"${name}" already exists`);
      const origins = (msg.origins || []).map((o) => o.trim()).filter(Boolean);
      const normalized = origins.map(normalizePattern);
      const bad = origins.filter((_, i) => !normalized[i]);
      if (bad.length) throw new Error(`Bad origin: ${bad[0]} (use e.g. https://github.com or https://*.example.com)`);
      if (!normalized.length) throw new Error('Add at least one allowed origin');

      const prev = oldName ? data.entries[oldName] : null;
      const fields = {};
      for (const f of msg.fields || []) {
        const fname = String(f.name || '').trim().toLowerCase();
        if (!NAME_RE.test(fname)) throw new Error(`Field name "${f.name}": use a-z, 0-9, _ or -`);
        if (fields[fname]) throw new Error(`Duplicate field "${fname}"`);
        const old = prev && f.origName ? prev.fields[f.origName] : null;
        fields[fname] = {
          value: f.keep && old ? old.value : String(f.value ?? ''),
          secret: !!f.secret,
          anyInput: !!f.anyInput,
        };
      }
      if (!Object.keys(fields).length) throw new Error('Add at least one field');
      if (oldName && oldName !== name) delete data.entries[oldName];
      data.entries[name] = { origins: [...new Set(normalized)], fields };
      await saveVault(key, data);
      return { ok: true };
    }
    case 'delete': {
      const key = await requireKey();
      const data = await loadVault(key);
      delete data.entries[msg.name];
      await saveVault(key, data);
      return { ok: true };
    }
    case 'setSettings': {
      const autoLockMin = Math.min(1440, Math.max(1, Number(msg.autoLockMin) || 15));
      await chrome.storage.local.set({ settings: { ...(await getSettings()), autoLockMin } });
      return { ok: true };
    }
    case 'clearLog':
      await chrome.storage.local.set({ log: [] });
      return { ok: true };
    default:
      throw new Error('Unknown request');
  }
}

// Content scripts report the *web page* URL, so only our own extension pages pass this.
const isExtensionPage = (s) => s.id === chrome.runtime.id && typeof s.url === 'string' && s.url.startsWith(chrome.runtime.getURL(''));

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const p = msg?.type === 'resolve'
    ? resolve(msg, sender)
    : isExtensionPage(sender)
      ? admin(msg)
      : Promise.resolve({ ok: false, error: 'Forbidden' });
  p.then(sendResponse, (err) => sendResponse({ ok: false, error: String(err?.message || err), locked: !!err?.locked }));
  return true;
});
