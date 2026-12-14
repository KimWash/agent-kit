# Ref Vault

A Chrome/Chromium extension (Manifest V3) that lets an agent such as Claude log in by **reference**.
The agent types `{{vault:<entry>.<field>}}` into a form field, and the extension replaces it inside the page
with the real value. The real value never passes through the agent's context.

## Install
1. Open `chrome://extensions` and turn on **Developer mode**.
2. Click **Load unpacked** and pick this folder (`~/ref-vault`).
3. Click the toolbar icon, create a master password, and add entries.

## Entries
| Part | Example | Notes |
|---|---|---|
| Reference name | `github` | a-z, 0-9, `_`, `-` |
| Allowed origins | `https://github.com`, `https://*.google.com` | A reference resolves **only** on these origins. Scheme and port must match. |
| Fields | `username`, `password`, `otp_secret`, … | Each field can be marked 🔒 secret |

Reference format: `{{vault:github.username}}`, `{{vault:github.password}}`

**Copy ref list** copies every reference with its allowed origins, but no values, so you can paste it to Claude.

## Security model
- The vault is encrypted with AES-256-GCM. The key comes from your master password via PBKDF2-SHA256 with 600k iterations.
- The unlocked key is held only in `chrome.storage.session`. That storage is in memory, readable only by the extension's own trusted contexts, and wiped when the browser closes. The vault auto-locks after N minutes idle (default 15).
- Only the background worker ever decrypts. The popup never receives secret values back. To keep a secret when editing, leave it blank.
- **Origin binding.** A reference typed on any origin not in the entry's list is refused. This means a prompt-injected page can't trick the agent into handing it your bank password.
- **Secret fields fill only `type=password` inputs**, unless "Any" is ticked. This keeps secrets out of visible text fields and the accessibility tree that agents read.
- **Trusted input only.** Substitution happens only on real keystrokes or CDP-typed input (`isTrusted`). A page's own scripts can't trigger it.
- The reference text is removed from the field immediately, whether or not the fill works, so it's never submitted.
- A green or red toast reports the outcome without showing the value. The popup's "Recent fill attempts" logs every try.

## For agents
Click the field, then **type** the reference with keyboard typing (Claude in Chrome: `computer` → `type`).
Script-based setters (e.g. `form_input`) fire untrusted events and are ignored by design.
Check the toast or the masked dots to confirm the fill. Never ask the user for the raw value.
