// Ref Vault — content script.
// Watches for {{vault:name.field}} typed into an input and swaps it for the real value.
// Only reacts to trusted (real keyboard / CDP-typed) input, never to page-script changes.
(() => {
  const TOKEN = /\{\{vault:([a-z0-9_-]+)\.([a-z0-9_-]+)\}\}/i;

  function setValue(el, v) {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
    // Untrusted events: frameworks (React/Vue) pick up the change, our own listener ignores them.
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  }

  let toastHost, toastRoot;
  function toast(text, ok) {
    if (!toastHost) {
      toastHost = document.createElement('div');
      toastRoot = toastHost.attachShadow({ mode: 'closed' });
      toastHost.style.cssText = 'position:fixed;z-index:2147483647;right:16px;bottom:16px;pointer-events:none';
    }
    const box = document.createElement('div');
    box.textContent = `🔐 Ref Vault: ${text}`;
    box.style.cssText =
      `font:13px/1.4 system-ui,sans-serif;padding:8px 12px;border-radius:8px;color:#fff;max-width:360px;` +
      `box-shadow:0 4px 16px rgba(0,0,0,.25);background:${ok ? '#1f7a4d' : '#b3261e'}`;
    toastRoot.replaceChildren(box);
    if (!toastHost.isConnected) document.documentElement.append(toastHost);
    clearTimeout(toast.t);
    toast.t = setTimeout(() => toastHost.remove(), 4000);
  }

  document.addEventListener(
    'input',
    async (e) => {
      if (!e.isTrusted) return;
      const el = e.target;
      if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) return;
      const m = el.value.match(TOKEN);
      if (!m) return;

      const token = m[0];
      const idx = el.value.indexOf(token);
      // Remove the reference right away so it is never submitted, even if resolution fails.
      setValue(el, el.value.slice(0, idx) + el.value.slice(idx + token.length));

      let res;
      try {
        res = await chrome.runtime.sendMessage({
          type: 'resolve',
          ref: m[1],
          field: m[2],
          inputType: (el.getAttribute('type') || 'text').toLowerCase(),
        });
      } catch {
        res = { ok: false, error: 'extension unavailable (reload the page)' };
      }

      const label = `${m[1]}.${m[2]}`.toLowerCase();
      if (res?.ok) {
        const cur = el.value;
        const at = Math.min(idx, cur.length);
        setValue(el, cur.slice(0, at) + res.value + cur.slice(at));
        toast(`filled ${label}`, true);
      } else {
        toast(`could not fill ${label}: ${res?.error || 'unknown error'}`, false);
      }
    },
    true
  );
})();
