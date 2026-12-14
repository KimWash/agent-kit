# refvault

A headless credential vault for a server you reach over SSH. An agent like Claude fills browser fields by
**reference** (`github.password`), and the real value never comes back to the caller.

## Setup (once, in your own SSH terminal)
```bash
refvault init                                           # set the master password
refvault add github --origin https://github.com         # prompts: username, password (hidden)
refvault add aws --origin https://*.aws.amazon.com --field email --field password:secret --field otp:any
refvault unlock --minutes 60                            # start the agent; it auto-locks after 60 idle minutes
```
`init`, `add`, `rm` and `unlock` need an interactive terminal and the master password, so an agent can't run them.

## Using it (agent side)
```js
import { fill } from '/home/YOU/ref-vault-cli/index.mjs';
await fill(page, '#login_field', 'github.username');
await fill(page, '#password', 'github.password');   // returns {ok, filled, origin}; never the value
```
CLI equivalent, for a browser started with `--remote-debugging-port`:
`refvault fill --cdp http://127.0.0.1:9222 --url-contains github.com --selector '#password' --ref github.password`

Other commands, none of which print values: `refvault status | list | log | lock`

## How it protects values
- The vault file is `~/.refvault/vault.enc.json` (mode 0600), encrypted with AES-256-GCM. The key comes from the master password via scrypt (N=2^17).
- `unlock` hands the key to a background agent over stdin, not argv or env. The agent listens on `~/.refvault/agent.sock` (mode 0600) and exits after the idle timeout or on `lock`.
- **The agent's socket has no "get value" command.** For `fill`, the agent connects to the browser itself over CDP and types the value.
- **Origin binding:** the agent reads the frame's URL from the browser, not from the caller. An entry fills only on its `--origin` list.
- **Secret fields fill only `type=password` inputs** (unless the field uses the `:any` flag), so they don't show up in page text or screenshots.
- Every attempt is logged to `~/.refvault/fill.log`, without values.

**Limit:** this isn't a hard wall against a process running as your user. Such a process could still read a
filled password field through the DOM. The design keeps values out of the agent's context and transcript, and it
stops prompt-injected pages from collecting credentials.
