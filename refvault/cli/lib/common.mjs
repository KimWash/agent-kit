// Shared helpers: paths, crypto, vault file I/O, agent socket client, origin matching.
import crypto from 'node:crypto';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';

export const DIR = process.env.REFVAULT_DIR || path.join(os.homedir(), '.refvault');
export const VAULT = path.join(DIR, 'vault.enc.json');
export const SOCK = path.join(DIR, 'agent.sock');
export const LOG = path.join(DIR, 'fill.log');
export const NAME_RE = /^[a-z0-9_-]{1,64}$/;
const PATTERN_RE = /^(https?):\/\/(\*\.)?([a-z0-9.-]+)(?::(\d+))?\/?$/i;
const SCRYPT = { N: 2 ** 17, r: 8, p: 1, maxmem: 512 * 1024 * 1024 };

export function ensureDir() {
  fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
  fs.chmodSync(DIR, 0o700);
}

// ---------- crypto ----------
export function deriveKey(password, saltB64, params = SCRYPT) {
  return crypto.scryptSync(password, Buffer.from(saltB64, 'base64'), 32, params);
}
export function encrypt(key, obj) {
  const iv = crypto.randomBytes(12);
  const c = crypto.createCipheriv('aes-256-gcm', key, iv);
  const ct = Buffer.concat([c.update(JSON.stringify(obj), 'utf8'), c.final()]);
  return { iv: iv.toString('base64'), tag: c.getAuthTag().toString('base64'), ct: ct.toString('base64') };
}
export function decrypt(key, { iv, tag, ct }) {
  const d = crypto.createDecipheriv('aes-256-gcm', key, Buffer.from(iv, 'base64'));
  d.setAuthTag(Buffer.from(tag, 'base64'));
  return JSON.parse(Buffer.concat([d.update(Buffer.from(ct, 'base64')), d.final()]).toString('utf8'));
}

// ---------- vault file ----------
export const vaultExists = () => fs.existsSync(VAULT);
export function readFile() {
  return JSON.parse(fs.readFileSync(VAULT, 'utf8'));
}
export function createVault(password) {
  ensureDir();
  const salt = crypto.randomBytes(16).toString('base64');
  const kdf = { salt, N: SCRYPT.N, r: SCRYPT.r, p: SCRYPT.p };
  const key = deriveKey(password, salt);
  writeVault(key, { entries: {} }, kdf);
  return key;
}
export function writeVault(key, data, kdf = readFile().kdf) {
  const tmp = VAULT + '.tmp';
  fs.writeFileSync(tmp, JSON.stringify({ v: 1, kdf, ...encrypt(key, data) }), { mode: 0o600 });
  fs.renameSync(tmp, VAULT);
}
// Returns {key, data} or throws 'Wrong master password'.
export function openVault(password) {
  const file = readFile();
  const { salt, N, r, p } = file.kdf;
  const key = deriveKey(password, salt, { N, r, p, maxmem: SCRYPT.maxmem });
  try {
    return { key, data: decrypt(key, file) };
  } catch {
    throw new Error('Wrong master password');
  }
}

// ---------- origin binding ----------
export function normalizePattern(p) {
  const m = String(p).trim().match(PATTERN_RE);
  if (!m) return null;
  return `${m[1].toLowerCase()}://${m[2] || ''}${m[3].toLowerCase()}${m[4] ? ':' + m[4] : ''}`;
}
export function originMatches(url, pattern) {
  const m = pattern.match(PATTERN_RE);
  if (!m) return false;
  let u;
  try { u = new URL(url); } catch { return false; }
  if (u.protocol !== m[1] + ':') return false;
  if ((u.port || '') !== (m[4] || '')) return false;
  return m[2] ? u.hostname === m[3] || u.hostname.endsWith('.' + m[3]) : u.hostname === m[3];
}

// ---------- agent client ----------
export function request(msg, timeoutMs = 60000) {
  return new Promise((resolve, reject) => {
    const sock = net.createConnection(SOCK);
    let buf = '';
    const t = setTimeout(() => { sock.destroy(); reject(new Error('refvault agent timed out')); }, timeoutMs);
    sock.on('connect', () => sock.write(JSON.stringify(msg) + '\n'));
    sock.on('data', (d) => {
      buf += d;
      const i = buf.indexOf('\n');
      if (i >= 0) { clearTimeout(t); sock.end(); resolve(JSON.parse(buf.slice(0, i))); }
    });
    sock.on('error', (e) => {
      clearTimeout(t);
      reject(e.code === 'ENOENT' || e.code === 'ECONNREFUSED'
        ? new Error('Vault is locked. Ask the user to run `refvault unlock` in their terminal.')
        : e);
    });
  });
}
