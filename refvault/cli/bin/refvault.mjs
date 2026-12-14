#!/usr/bin/env node
// refvault CLI. Commands that need the master password or a secret value
// only work in an interactive terminal (so automated agents can't run them).
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  DIR, SOCK, LOG, NAME_RE, ensureDir, vaultExists, createVault, openVault, writeVault, normalizePattern, request,
} from '../lib/common.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));

const HELP = `refvault: fill browser fields by reference, never by value

Human only (needs an interactive terminal):
  refvault init                                   create the vault (sets master password)
  refvault add <name> --origin <url> [--origin <url>...] [--field <f>[:secret|:any]...]
                                                  add/update an entry (default fields: username, password:secret)
  refvault rm <name>                              delete an entry
  refvault unlock [--minutes 30]                  start the agent (auto-locks after N idle minutes)

Anyone (agent-safe, never prints values):
  refvault status | lock | list | log [-n 20]
  refvault fill --selector <css> --ref <entry.field> (--ws <ws://...> | --cdp <http://host:port>)
                [--target <targetId> | --url-contains <text>]

Origins: https://github.com  https://*.google.com  http://localhost:3000
Field flags: :secret = only fills type=password inputs; :any = secret but may fill any input type`;

function parseArgs(argv) {
  const pos = [], opt = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith('--')) {
      const k = a.slice(2), v = argv[i + 1] && !argv[i + 1].startsWith('--') ? argv[++i] : true;
      (opt[k] ??= []).push(v);
    } else if (a === '-n') opt.n = [argv[++i]];
    else pos.push(a);
  }
  return { pos, opt, one: (k, d) => opt[k]?.[0] ?? d };
}

function prompt(q, { hidden = false } = {}) {
  return new Promise((resolve) => {
    const stdin = process.stdin;
    if (!stdin.isTTY) {
      console.error('refvault: this command needs an interactive terminal (run it yourself over SSH).');
      process.exit(2);
    }
    process.stderr.write(q);
    stdin.setRawMode(true);
    stdin.resume();
    stdin.setEncoding('utf8');
    let buf = '';
    const onData = (chunk) => {
      for (const c of chunk) {
        if (c === '\r' || c === '\n') {
          stdin.setRawMode(false); stdin.pause(); stdin.off('data', onData);
          process.stderr.write('\n');
          return resolve(buf);
        }
        if (c === '\u0003') { process.stderr.write('\n'); process.exit(130); }
        if (c === '\u007f' || c === '\b') {
          if (buf) { buf = buf.slice(0, -1); if (!hidden) process.stderr.write('\b \b'); }
          continue;
        }
        if (c < ' ') continue;
        buf += c;
        if (!hidden) process.stderr.write(c);
      }
    };
    stdin.on('data', onData);
  });
}

const die = (msg) => { console.error(`refvault: ${msg}`); process.exit(1); };
function requireVault() { if (!vaultExists()) die('no vault yet: run `refvault init`'); }
async function unlockFile() {
  requireVault();
  try { return openVault(await prompt('Master password: ', { hidden: true })); } catch (e) { die(e.message); }
}
async function agentUp() {
  try { return (await request({ type: 'status' }, 3000)).ok; } catch { return false; }
}

const { pos: [cmd, ...rest], opt, one } = parseArgs(process.argv.slice(2));

switch (cmd) {
  case 'init': {
    if (vaultExists()) die(`vault already exists at ${DIR}`);
    const a = await prompt('New master password (8+ chars): ', { hidden: true });
    if (a.length < 8) die('too short');
    if (a !== (await prompt('Confirm: ', { hidden: true }))) die("passwords don't match");
    createVault(a);
    console.log(`Vault created at ${DIR}. Next: refvault add <name> --origin https://...`);
    break;
  }

  case 'add': {
    const name = (rest[0] || '').toLowerCase();
    if (!NAME_RE.test(name)) die('name must be a-z, 0-9, _ or - (max 64)');
    const origins = (opt.origin || []).map((o) => normalizePattern(o) || die(`bad origin: ${o}`));
    const specs = opt.field || ['username', 'password:secret'];
    const fields = specs.map((s) => {
      const [fname, flag = ''] = String(s).toLowerCase().split(':');
      if (!NAME_RE.test(fname)) die(`bad field name: ${fname}`);
      return { fname, secret: flag === 'secret' || flag === 'any', anyInput: flag === 'any' };
    });
    const { key, data } = await unlockFile();
    const prev = data.entries[name];
    if (!origins.length && !prev) die('need at least one --origin');
    if (prev) console.error(`Updating "${name}". Leave a value blank to keep the current one.`);
    const out = {};
    for (const { fname, secret, anyInput } of fields) {
      let v = await prompt(`${fname}${secret ? ' (hidden)' : ''}: `, { hidden: secret });
      if (v === '' && prev?.fields[fname]) v = prev.fields[fname].value;
      out[fname] = { value: v, secret, anyInput };
    }
    data.entries[name] = { origins: origins.length ? [...new Set(origins)] : prev.origins, fields: out };
    writeVault(key, data);
    console.log(`Saved "${name}" → ${Object.keys(out).map((f) => `{{vault:${name}.${f}}}`).join(' ')}`);
    break;
  }

  case 'rm': {
    const name = (rest[0] || '').toLowerCase();
    const { key, data } = await unlockFile();
    if (!data.entries[name]) die(`no entry "${name}"`);
    delete data.entries[name];
    writeVault(key, data);
    console.log(`Deleted "${name}"`);
    break;
  }

  case 'unlock': {
    const minutes = Number(one('minutes', 30));
    if (await agentUp()) { await request({ type: 'lock' }); await new Promise((r) => setTimeout(r, 200)); }
    const { key } = await unlockFile();
    ensureDir();
    const errLog = fs.openSync(path.join(DIR, 'agent.err'), 'a', 0o600);
    const child = spawn(process.execPath, [path.join(HERE, '../lib/agent.mjs'), String(minutes)], {
      detached: true, stdio: ['pipe', 'ignore', errLog],
    });
    child.stdin.end(key.toString('base64') + '\n');
    key.fill(0);
    child.unref();
    for (let i = 0; i < 50 && !(await agentUp()); i++) await new Promise((r) => setTimeout(r, 100));
    if (!(await agentUp())) die(`agent failed to start, see ${path.join(DIR, 'agent.err')}`);
    console.log(`Unlocked. Auto-locks after ${minutes} idle minutes. (refvault lock to lock now)`);
    process.exit(0);
  }

  case 'lock':
    if (await agentUp()) await request({ type: 'lock' });
    console.log('Locked.');
    break;

  case 'status': {
    if (!vaultExists()) { console.log('No vault (run `refvault init`).'); break; }
    try {
      const s = await request({ type: 'status' }, 3000);
      console.log(`Unlocked (auto-lock at ${s.expiresAt} if idle, ${s.idleMinutes} min window).`);
    } catch { console.log('Locked.'); }
    break;
  }

  case 'list': {
    let r;
    try { r = await request({ type: 'list' }); } catch (e) { die(e.message); }
    if (!r.ok) die(r.error);
    if (!r.entries.length) console.log('(no entries)');
    for (const e of r.entries) {
      console.log(`${e.name}  [${e.origins.join(', ')}]`);
      for (const f of e.fields)
        console.log(`  {{vault:${e.name}.${f.name}}}${f.secret ? (f.anyInput ? '  (secret, any input)' : '  (secret)') : ''}`);
    }
    break;
  }

  case 'log': {
    const n = Number(one('n', 20));
    if (!fs.existsSync(LOG)) { console.log('(empty)'); break; }
    const lines = fs.readFileSync(LOG, 'utf8').trim().split('\n').slice(-n);
    for (const l of lines) {
      const x = JSON.parse(l);
      console.log(`${x.t}  ${x.ok ? 'OK  ' : 'FAIL'}  ${x.ref}  ${x.origin || '-'}  ${x.selector || ''}${x.error ? '  ' + x.error : ''}`);
    }
    break;
  }

  case 'fill': {
    let r;
    try {
      r = await request({
        type: 'fill', ref: one('ref'), selector: one('selector'),
        ws: one('ws'), cdp: one('cdp'), targetId: one('target'), urlContains: one('url-contains'),
      });
    } catch (e) { die(e.message); }
    if (!r.ok) die(r.error);
    console.log(`filled ${r.filled} on ${r.origin}`);
    break;
  }

  default:
    console.log(HELP);
    if (cmd && cmd !== 'help' && cmd !== '--help') process.exit(1);
}
