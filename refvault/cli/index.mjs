// Puppeteer helper: fill a field from the vault without the value ever entering this process.
//
//   import { fill } from '/home/YOU/ref-vault-cli/index.mjs';
//   await fill(page, '#password', 'github.password');   // or '{{vault:github.password}}'
//
// The refvault agent connects to the same browser itself, checks the real origin of the
// frame containing the selector, and types the value. Only {ok, filled, origin} comes back.
import { request } from './lib/common.mjs';

export async function fill(page, selector, ref) {
  const ws = page.browser().wsEndpoint();
  if (!ws) throw new Error('refvault: browser has no wsEndpoint (launch without pipe:true)');
  const r = await request({ type: 'fill', ws, targetId: page.target()._targetId, selector, ref });
  if (!r.ok) throw new Error(`refvault: ${r.error}`);
  return r;
}

export async function list() {
  const r = await request({ type: 'list' });
  if (!r.ok) throw new Error(`refvault: ${r.error}`);
  return r.entries;
}
