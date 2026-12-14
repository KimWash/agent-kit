const $ = (id) => document.getElementById(id);
const send = (msg) => chrome.runtime.sendMessage(msg);
const refOf = (n, f) => `{{vault:${n}.${f}}}`;
let editing = null; // name of the entry being edited, or null for a new one
let entries = [];

function el(tag, props = {}, ...kids) {
  const e = Object.assign(document.createElement(tag), props);
  for (const k of kids) if (k != null) e.append(k);
  return e;
}
function flash(text, isErr = false) {
  const m = $('msg');
  m.textContent = text;
  m.className = isErr ? 'err' : '';
  clearTimeout(flash.t);
  if (text) flash.t = setTimeout(() => (m.textContent = ''), 3500);
}
function show(id) {
  for (const s of ['setup', 'unlock', 'main']) $(s).hidden = s !== id;
  $('lockBtn').hidden = id !== 'main';
}
async function copy(text) {
  await navigator.clipboard.writeText(text);
  flash('Copied');
}

async function refresh() {
  const st = await send({ type: 'status' });
  if (!st.exists) { show('setup'); $('newPw').focus(); return; }
  if (!st.unlocked) { show('unlock'); $('pw').focus(); return; }
  show('main');
  $('autoLock').value = st.settings.autoLockMin;
  await renderList();
}

async function renderList() {
  const res = await send({ type: 'list' });
  if (!res.ok) return res.locked ? refresh() : flash(res.error, true);
  entries = res.entries;
  const box = $('entries');
  box.replaceChildren();
  if (!entries.length) box.append(el('p', { className: 'empty', textContent: 'No entries yet. Add one with "+ New entry".' }));
  for (const e of entries) {
    const card = el('div', { className: 'card' },
      el('div', { className: 'card-head' },
        el('strong', { textContent: e.name }),
        el('span', { className: 'spacer' }),
        el('button', { className: 'small', textContent: 'Edit', onclick: () => openEditor(e) }),
        el('button', { className: 'small danger', textContent: 'Delete', onclick: () => del(e.name) })),
      el('div', { className: 'origins', textContent: e.origins.join(', ') }));
    for (const f of e.fields) {
      const r = refOf(e.name, f.name);
      card.append(el('div', { className: 'ref' },
        el('code', { textContent: r }),
        f.secret ? el('span', { className: 'badge', textContent: f.anyInput ? 'secret · any input' : 'secret' }) : null,
        el('button', { className: 'small', textContent: 'Copy', onclick: () => copy(r) })));
    }
    box.append(card);
  }
  const log = $('log');
  log.replaceChildren(...res.log.map((l) =>
    el('li', { className: l.ok ? 'ok' : 'bad',
      textContent: `${new Date(l.t).toLocaleTimeString()} ${l.ref}.${l.field} @ ${l.origin}: ${l.ok ? 'filled' : l.error}` })));
  if (!res.log.length) log.append(el('li', { className: 'empty', textContent: 'none' }));
}

function fieldRow(f = { name: '', secret: false, anyInput: false }, existing = false) {
  const hadSecret = existing && f.secret;
  const name = el('input', { value: f.name, placeholder: 'name' });
  const value = el('input', {
    type: f.secret ? 'password' : 'text',
    value: f.secret ? '' : f.value ?? '',
    placeholder: hadSecret ? '(unchanged)' : 'value',
    autocomplete: 'off',
  });
  const secret = el('input', { type: 'checkbox', checked: f.secret, title: 'Secret: only fills password inputs' });
  const anyInput = el('input', { type: 'checkbox', checked: f.anyInput, title: 'Allow secret into any input type' });
  secret.onchange = () => (value.type = secret.checked ? 'password' : 'text');
  const row = el('div', { className: 'field-row' }, name, value, secret, anyInput,
    el('button', { type: 'button', textContent: '✕', title: 'Remove field', onclick: () => row.remove() }));
  row.read = () => ({
    name: name.value,
    origName: existing ? f.name : null,
    value: value.value,
    secret: secret.checked,
    anyInput: anyInput.checked,
    keep: hadSecret && value.value === '',
  });
  return row;
}

function openEditor(e = null) {
  editing = e ? e.name : null;
  $('editorTitle').textContent = e ? `Edit "${e.name}"` : 'New entry';
  $('eName').value = e?.name ?? '';
  $('eOrigins').value = e?.origins.join('\n') ?? '';
  $('eFields').replaceChildren(...(e
    ? e.fields.map((f) => fieldRow(f, true))
    : [fieldRow({ name: 'username', secret: false }), fieldRow({ name: 'password', secret: true })]));
  $('editor').hidden = false;
  $('eName').focus();
}

async function del(name) {
  if (!confirm(`Delete "${name}"? This can't be undone.`)) return;
  const res = await send({ type: 'delete', name });
  res.ok ? (flash('Deleted'), renderList()) : flash(res.error, true);
}

$('createBtn').onclick = async () => {
  if ($('newPw').value !== $('newPw2').value) return flash("Passwords don't match", true);
  const res = await send({ type: 'create', password: $('newPw').value });
  res.ok ? refresh() : flash(res.error, true);
};
const unlock = async () => {
  flash('Unlocking…');
  const res = await send({ type: 'unlock', password: $('pw').value });
  $('pw').value = '';
  res.ok ? (flash(''), refresh()) : flash(res.error, true);
};
$('unlockBtn').onclick = unlock;
$('pw').onkeydown = (e) => e.key === 'Enter' && unlock();
$('lockBtn').onclick = async () => { await send({ type: 'lock' }); refresh(); };
$('addBtn').onclick = () => openEditor();
$('addFieldBtn').onclick = () => $('eFields').append(fieldRow());
$('cancelBtn').onclick = () => ($('editor').hidden = true);
$('editor').onsubmit = async (ev) => {
  ev.preventDefault();
  const res = await send({
    type: 'upsert',
    oldName: editing,
    name: $('eName').value,
    origins: $('eOrigins').value.split(/\n|,/),
    fields: [...$('eFields').children].map((r) => r.read()),
  });
  if (!res.ok) return flash(res.error, true);
  $('editor').hidden = true;
  flash('Saved');
  renderList();
};
$('copyAllBtn').onclick = () => {
  const lines = entries.map((e) =>
    `- ${e.name} (${e.origins.join(', ')}): ${e.fields.map((f) => refOf(e.name, f.name)).join(', ')}`);
  copy(['Ref Vault references. Type the reference into the field and the extension fills in the real value:', ...lines].join('\n'));
};
$('autoLock').onchange = async () => {
  const res = await send({ type: 'setSettings', autoLockMin: $('autoLock').value });
  res.ok ? flash('Saved') : flash(res.error, true);
};
$('clearLogBtn').onclick = async () => { await send({ type: 'clearLog' }); renderList(); };

refresh();
