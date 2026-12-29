# Autonomous Computer-Using Agent (DeepSeek web UI, no AI API)

A visual computer-use agent that runs on Debian + Sway (Wayland). It accepts a natural-language task, screenshots the **target** browser/desktop, asks **DeepSeek's normal web chat** (in a real Firefox window) for the next action, validates the returned JSON with Pydantic, executes the action, takes a new screenshot, and repeats until the task is done, an error occurs, a limit is reached, or the user stops it.

> **No AI API is used anywhere.** There is no API key, no SDK, no model endpoint, no fallback provider. DeepSeek is driven exclusively through `https://chat.deepseek.com/` in a visible browser with a persistent profile. If the website is unreachable or blocked, the agent reports it and stops.

> **Target options:** `--target browser` (default: a dedicated Playwright-controlled Firefox window) or `--target extension` (your **normal Firefox** with your existing cookies, local storage and signed-in accounts, driven by a local WebExtension bridge — see “Extension target mode” in §5).

---

## Desktop app (Windows, no terminal needed)

Double-click the **AI Controller** desktop shortcut or `run_gui.vbs` in the project folder, or run `.\run.ps1 --gui`. It opens a normal window with:

* a **Mode** box (Desktop by default on Windows = real mouse/keyboard; Browser = agent Firefox window),
* a task box + **Run** button (Enter also runs), **Stop task**, **Setup / Sign in** (opens real Chrome for DeepSeek sign-in), and **Clear log**,
* live log output and Approve/Reject dialogs for risky actions.

The agent environment stays open between tasks, like the terminal version. The GUI uses built-in Tkinter, so it needs no extra packages (`computer_agent/gui.py`).

---

## 1. Environment findings (inspected before implementation)

| Item | Result on this machine |
|---|---|
| OS | Debian GNU/Linux 13 (trixie), kernel 6.12 |
| Session | Sway 1.10.1, Wayland (`WAYLAND_DISPLAY=wayland-1`, `SWAYSOCK` set), output 1366×768 |
| X11 | **No XWayland** (`DISPLAY` unset, no `/tmp/.X11-unix`) → X11 tools are not usable; Firefox must use native Wayland (`MOZ_ENABLE_WAYLAND=1`) |
| Browsers | Firefox 153.5 ESR system build; **Playwright Firefox 162** (installed into `.venv`) runs natively on Wayland and is used for both browsers |
| Screenshots | `grim` (Wayland) works at 1366×768; Playwright `page.screenshot()` works at the exact viewport size |
| Input injection | `/dev/uinput` is root-only, no `ydotool`, no `wtype`, no passwordless `sudo` → **OS-level synthetic clicks/keys are not available** |
| Sway IPC | `swaymsg` works (window list, focus, pointer move) |
| DeepSeek login | No Firefox profile existed → no pre-existing DeepSeek session. A fresh Playwright profile is served a **human-verification (CAPTCHA) page** by `chat.deepseek.com` |
| Python | 3.13.5, venv available, PyPI reachable |

### Key decisions driven by these findings

1. **Browser target mode is the default and fully supported mode.** A dedicated Playwright Firefox window is the target environment. Screenshots come from `page.screenshot()` (page content at CSS-pixel resolution, `devicePixelRatio=1`), and clicks/typing/scrolling/dragging are performed by Playwright inside that page. This needs **zero OS-level input injection**, so it works on pure Wayland under Sway and maps 1:1 to screenshot coordinates.
2. **Two separate persistent browser profiles**: `profiles/deepseek` (the AI chat) and `profiles/target` (the environment being controlled). The target screenshot can never contain the DeepSeek conversation.
3. **CAPTCHA and login are human-in-the-loop, never bypassed.** When DeepSeek shows a verification page or sign-in wall, the agent prints `[ACTION NEEDED]`, brings the DeepSeek window to front, and waits (default 15 min) for the human to complete it in that window; it then continues automatically. The session is stored only in the local persistent profile.
4. **Desktop target mode is observe + move only** (see §9) because this environment has no way to inject clicks/keys at OS level. Browser mode is what the acceptance criteria require.
5. **`navigate`, `back`, `new_tab` are schema extensions.** Playwright page screenshots do not show browser chrome, so the agent cannot click an address bar or tab strip. Extending the validated action schema is explicitly allowed by the brief.
6. **Extension target mode uses your real Firefox session.** Because the user wants existing logins/cookies rather than a fresh target profile, `--target extension` drives the user's normal Firefox through a local WebExtension (WebSocket to `127.0.0.1`). It opens its own tab in that browser, so it never hijacks the user's current tab, and it works without OS-level input injection. DeepSeek still runs in its own Playwright window/profile and is never screenshotted.

---

## 2. Architecture

```
                    ┌──────────────────────── computer_agent/ ────────────────────────┐
  user in terminal  │  cli.py / main.py  ──►  core/orchestrator.py                   │
  ───────────────►  │      │                   │  loop: observe → ask → validate →    │
                    │      │                   │        safety gate → execute →       │
                    │      │                   │        observe/verify → repeat       │
                    │      │                   ▼                                     │
                    │      │        ai/deepseek_browser.py  ◄── prompt_builder.py    │
                    │      │        (Playwright Firefox,        response_parser.py   │
                    │      │         chat.deepseek.com,         (JSON extraction)    │
                    │      │         persistent profile)                             │
                    │      │                   ▲ screenshot PNG                     │
                    │      ▼                   │                                     │
                    │  models/action.py   vision/screenshot.py ◄── automation/target  │
                    │  (Pydantic schema)  vision/image_processor  (target_browser.py  │
                    │  models/task.py                                or desktop_target.py)
                    │  safety/risk_guard.py ◄── automation/executor.py                │
                    │  safety/approval.py        target_browser.py   ─┐               │
                    │                            desktop_target.py   ├─ targets      │
                    │                            extension_target.py ─┘  (WebSocket)    │
                    └────────────────────────────────────┬─────────────────────────────┘
                                                         │ ws://127.0.0.1:8766 (token)
                                              extension/ (Firefox WebExtension)
                                              in the user's normal Firefox profile
```

* **AI environment**: `profiles/deepseek` Firefox window → `chat.deepseek.com`. Never screenshotted.
* **Target environment**: `profiles/target` Firefox window (default browser mode), your normal Firefox via the extension bridge (`--target extension`), or a selected Sway window (`--target desktop`). This is the only source of screenshots.

### Project layout

```
computer_agent/
├── main.py / __main__.py / cli.py    entry point, interactive CLI, --doctor, --setup, --probe-deepseek
├── config.py                         Config dataclass, CUA_* env overrides
├── core/
│   ├── orchestrator.py               execution loop, gates, limits, verification, logging
│   ├── exceptions.py                 BrainUnavailable / TaskCancelled / TaskStopped
│   └── logging_setup.py              logs/agent.log + console
├── ai/
│   ├── brain.py                      Brain protocol + ScriptedBrain/CallableBrain (tests)
│   ├── deepseek_browser.py           DeepSeek website automation (the core module)
│   ├── real_browser_brain.py         Windows: real installed Chrome/Edge/Brave driven by real mouse/keyboard
│   ├── prompt_builder.py             system prompt, turn prompt, repair prompt
│   └── response_parser.py            strict JSON extraction from chat responses
├── models/
│   ├── action.py                     Pydantic action schema + key normalisation + bounds
│   └── task.py                       TaskState, StepRecord, Shot, ExecutionResult
├── vision/
│   ├── screenshot.py                 ScreenshotStore (target screenshots only)
│   └── image_processor.py            lossless PNG handling, coordinate scaling, screen-diff
├── automation/
│   ├── browser_launcher.py           Playwright Firefox persistent-profile launcher (Wayland env)
│   ├── target_browser.py             target browser adapter (click/type/key/scroll/drag/...)
│   ├── extension_target.py           normal-Firefox adapter: localhost WebSocket bridge + target interface
│   ├── extension_install.py          auto-detect Firefox profile, build XPI, append user.js prefs (backup)
│   ├── desktop_target.py             Sway/Wayland desktop adapter (grim + swaymsg, limited input)
│   ├── windows_desktop.py            Windows desktop adapter (real mouse/keyboard, labelled screen capture)
│   ├── win_clipboard.py              Windows clipboard helpers (text + PNG/DIB image paste)
│   └── executor.py                   Action → target method, coordinate mapping, timeouts
├── extension/                        Firefox WebExtension: manifest.json, background.js, content.js, config.json
├── scripts/
│   ├── build_extension.py            package extension/ → dist/computer_agent_extension.xpi
│   └── verify_extension_live.py      live check in a temp-profile system Firefox (never touches your profile)
├── safety/
│   ├── risk_guard.py                 deterministic risky-element detection
│   └── approval.py                   [APPROVAL REQUIRED] 1. Approve / 2. Reject prompt
├── logs/  screenshots/  profiles/     runtime output (git-ignored)
tests/                                171 automated tests (see §8)
run.sh                                 launcher (creates .venv on first run)
run.ps1                                Windows launcher (uses .venv-win, python -m computer_agent.main)
requirements.txt                       includes websockets for the local extension bridge
```

---

## 3. Installation

```bash
cd "/media/h/New Volume1/Development/ai_controller"
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install firefox      # Playwright's own Firefox build (native Wayland)
.venv/bin/python -m computer_agent.main --doctor
```

`./run.sh` does the same automatically on first run.

Dependencies are: `playwright`, `pydantic`, `pillow`, `websockets`, `pytest`, `pytest-asyncio`. `websockets` is used only for the localhost extension bridge; there is no AI SDK and no AI/HTTP client library.

---

## 4. First-time setup: DeepSeek sign-in (manual, once)

`chat.deepseek.com` requires a signed-in account, and in this environment a fresh browser profile first receives a **human-verification challenge**. Because the agent respects that challenge, do this once:

```bash
./run.sh --setup
```

1. A Firefox window opens on `chat.deepseek.com` using the persistent profile `profiles/deepseek`.
2. Complete the verification challenge yourself.
3. Sign in to DeepSeek yourself (the agent never asks for or stores credentials; only the browser profile keeps the session).
4. The agent waits, detects the chat input, sends the system instruction, and reports `DeepSeek chat is ready and responded`. That session is reused on later runs.

If the challenge/sign-in is not completed in time, the command exits with guidance; just run `--setup` again.

**Using “Continue with Google”:** Google may refuse the automated browser with “This browser or app may not be secure”. That is a security check and the agent never tries to bypass it. Do the Google sign-in once in a normal system Firefox on the *same* profile, then rerun setup:

```bash
# make sure no agent browser is running, then:
/usr/bin/firefox -no-remote -profile "$PWD/profiles/deepseek" https://chat.deepseek.com/
# sign in with Google, wait for the DeepSeek chat page, close that window, then:
./run.sh --setup
```

The session is stored in `profiles/deepseek`, so the agent's Firefox opens already signed in. Alternatively, use DeepSeek's email/phone login directly in the agent window.

Verify what the agent sees at any time (live, read-only diagnostic):

```bash
./run.sh --probe-deepseek     # prints page state, DOM summary, and saves logs/probe_deepseek.png
```

### Windows: real installed browser + real mouse/keyboard (`ai/real_browser_brain.py`)

On Windows the DeepSeek chat opens in the **real installed browser** (Chrome by default; Edge/Brave are found automatically, or pick one with `CUA_DEEPSEEK_BROWSER=chrome|edge|brave`, or force the old Playwright Firefox brain with `CUA_DEEPSEEK_BROWSER=playwright`). By default the agent **copies your normal browser profile** (Chrome: `%LocalAppData%\Google\Chrome\User Data\Default` + `Local State`; cookies, saved logins, bookmarks, extensions — caches are skipped) into `profiles/deepseek-<browser>` the first time, so the browser it drives carries your everyday logins (DeepSeek, Google, etc.). Chrome 136+ ignores `--remote-debugging-port` (the read-only sensor) when `--user-data-dir` is Chrome's default folder, so the agent launches its own copy of the profile instead of opening your normal folder in place. Your own browser windows/files are never modified, and you can close the agent browser at any time.

* Close all normal Chrome windows once before the first run so the copy can read the locked cookie database; the agent tells you if Chrome is still open.
* Set `CUA_DEEPSEEK_REAL_PROFILE=0` to use a clean, empty agent profile instead (sign-in required, `--setup`), or run `--reset-account` to discard the copied profile and copy your normal one again.

* The agent **drives it with the real mouse and keyboard**: the cursor glides to DeepSeek's message box and clicks it, screenshots are pasted with a real `Ctrl+V` from the Windows clipboard (a PNG + DIB pair for images), prompts are pasted with real `Ctrl+V` in balanced chunks of at most 1800 characters (DeepSeek turns one long paste above ~2000 chars into attachment cards), `Enter` sends, and new chats / address-bar navigation use real `Ctrl+T`, `Ctrl+L` and typing.
* A loopback DevTools connection (local port only, started by that browser) is used **read-only** to read the page state, the assistant's reply text and the on-screen position of the message box. Nothing is clicked or typed through automation inside the page.
* The DeepSeek window is brought to the front for the conversation and minimised again afterwards, so it never covers the controlled desktop or appears in task screenshots.
* `--setup` and `--probe-deepseek` use the same brain selection as normal runs.

**Switching DeepSeek account (or starting from a clean sign-in on Windows):**

```powershell
.\run.ps1 --reset-account                  # closes agent-owned DeepSeek browsers, archives profiles\deepseek* -> *.backup-<timestamp>
.\run.ps1 --target desktop --setup         # real Chrome opens on chat.deepseek.com/sign_in — sign in manually as the account you want
```

`--reset-account` (alias `--switch-account`) never deletes anything and only touches browser processes whose command line uses an agent DeepSeek profile. Sign-in/CAPTCHA is always manual; if an account is suspended by DeepSeek, sign in with another account you own rather than trying to get around the restriction.

> **Live status (verified on this machine):** after a one-time manual sign-in, a real authenticated DeepSeek session was used end-to-end: `--setup` received a system-instruction acknowledgement from the live chat, `--probe-deepseek` reported `ready`, and the real task “Open https://example.com and tell me the main heading text” completed in 3 steps through chat.deepseek.com, including one malformed-JSON repair. The site is a closed-source SPA, so the selector registry remains the maintenance point if its UI changes (see §11).

---

## 5. Usage

```bash
./run.sh
```

```
========================================
       AUTONOMOUS COMPUTER AGENT
========================================

Status: Ready

What would you like me to do?

> Open Facebook and prepare a post about my new AI project.
```

Other ways to start:

```bash
./run.sh --task "Open a new tab, go to example.com and tell me the page heading."   # single run, exit code 0 if completed
./run.sh --target desktop          # Sway desktop target (see §9)
.\run.ps1 --target desktop         # Windows: real mouse/keyboard + labelled screenshots (see §9)
.\run.ps1 --target desktop --setup # Windows: open real Chrome to sign in to (another) DeepSeek account
.\run.ps1 --reset-account          # archive saved DeepSeek profile(s) so you can switch accounts (§4)
./run.sh --doctor                  # environment diagnostics
./run.sh --probe-deepseek          # live view of the DeepSeek page state
./run.sh --max-actions 20 --max-duration 600
```

Stopping a task:

* Press **Ctrl+C** in the terminal (the agent cancels at the next await point, writes a summary and keeps the browsers open).
* Or create the stop file from another terminal: `touch STOP` (checked between steps and before every execution).
* Type `exit` at the prompt to quit. Every prompt accepts `doctor` / `probe` / `help`.

Approval prompt:

```
[APPROVAL REQUIRED]
The next action will publish a public post.
Pending action: Publish the post

1. Approve
2. Reject

>
```

If you reject, the pending action is **not** executed and the task stops.

### Extension target mode (`--target extension`) — your normal Firefox session

Use this when the task must run inside your **existing browser session** (logged-in sites, cookies, local storage). In this mode the agent does not create a new target profile: it drives your normal Firefox through the **Computer Agent Bridge** extension and opens its own dedicated tab in the focused Firefox window. DeepSeek still runs in its separate Playwright window/profile.

**One-time install (per Firefox profile):**

```bash
./run.sh --install-extension
# or choose a profile explicitly:
./run.sh --install-extension --firefox-profile "/path/to/profile"
```

The installer:

* builds `dist/computer_agent_extension.xpi`,
* copies it to `<profile>/extensions/computer-agent@local.xpi`,
* appends `xpinstall.signatures.required=false`, `extensions.autoDisableScopes=0`, `extensions.enabledScopes=15`, `extensions.startupScanScopes=15` to `<profile>/user.js` — required because the add-on is local/unsigned. A timestamped `user.js.bak.*` backup is made, and re-running is idempotent,
* detects a running Firefox through the profile `lock` symlink and **never kills it**. Restart Firefox normally so the extension loads; your tabs are restored.

Profile detection reads `installs.ini` / `profiles.ini` from `~/.config/mozilla/firefox` and `~/.mozilla/firefox`. On this machine the active default is under the XDG path: `~/.config/mozilla/firefox/if9rzkqp.default-esr`.

After restarting Firefox:

```bash
./run.sh --target extension --task "Open the site I'm already logged into and ..."
```

Temporary alternative (no `user.js` changes, but must be repeated after every Firefox restart): open `about:debugging#/runtime/this-firefox` → **Load Temporary Add-on…** → select `extension/manifest.json`. The add-on is listed in `about:addons` as *Computer Agent Bridge*.

**How it works**

* The agent listens on `ws://127.0.0.1:8766` (port/token in `extension/config.json`; bind is localhost-only). The extension connects back with the shared token; browser/web-page origins are rejected, and the extension retries every 2 s if the agent is not running yet.
* `extension/background.js` handles tab lifecycle (`tabs.create/update/goBack`), window focus, `tabs.captureVisibleTab` screenshots, and forwards page commands to the content script.
* `extension/content.js` executes `click`, `type`, `key`, `scroll`, `drag`, `move`, returns viewport size and DOM probes (used by the deterministic risk guard), and powers `ensure_started` recovery (re-opens a tab if the agent's tab was closed; after a disconnect the agent waits for the extension to reconnect). It never closes Firefox.
* Coordinate mapping uses screenshot pixels → CSS viewport pixels via `viewport_size()` (1:1 at `devicePixelRatio=1`; verified live with a 1362×244 viewport).
* Before screenshots/actions the agent activates its own tab and focuses the Firefox window; your current tab and other tabs are not repurposed.
* `--setup` and `--probe-deepseek` only use the DeepSeek browser and do not require the extension.

**Honest limits**

* Page actions are synthetic DOM events, not trusted OS-level input. Click, focus/type, Enter, scroll, navigate, back and new tab were verified live, but sites that require `isTrusted` events, passkeys/WebAuthn, CAPTCHA, some canvas/Web Components widgets, or browser chrome may ignore them or fail. CAPTCHAs are never bypassed.
* Only the top frame is controlled (`all_frames: false`); clicking inside iframes is not supported.
* Screenshots are the visible content of the active tab only (no address bar, tab strip or devtools). The agent's tab must be frontmost, so it briefly takes focus while working.
* HTML5 drag-and-drop, file upload, clipboard (Ctrl+C/V), native JS alert/confirm dialogs and download handling are not implemented in extension mode.
* `Ctrl+A` selects the focused field's text; other shortcuts are dispatched to the page and may not trigger browser-level behavior.
* Verified live on this machine with system Firefox ESR 153 in a throwaway temp profile using the real installer and extension; the remaining step is loading it in your existing profile by restarting Firefox (see above). Not yet tested at `devicePixelRatio > 1`.

---

## 6. How the loop works

```
observe(target screenshot + URL/title) ─► build turn prompt ─► DeepSeek web chat (screenshot attached)
      ▲                                                              │
      │                                                    extract JSON + Pydantic validate
      │                                                              │  (invalid → repair prompt, max 2)
      │                                                              ▼
      └── diff screenshot, status, URL/title ◄── execute ◄── safety gate (approval if risky)
```

* **System prompt** (`ai/prompt_builder.py`): the exact instruction from the brief plus the JSON schema and action list. Sent once at the start of each DeepSeek chat; re-sent automatically when a new chat is started (session reset / recovery).
* **Turn prompt**: `TASK GOAL`, `CURRENT STATUS` (last result, URL/title, warnings), `CURRENT SCREEN: Attached screenshot.`, `SCREEN RESOLUTION: WxH`, recent history, instructions.
* **Screenshot upload**: through the site's `<input type="file">`; if the DOM has none, a bubbling `drop` event with a `DataTransfer` file is dispatched on the composer. Upload confirmation is detected via a preview appearing near the composer.
* **Submit**: Enter in the chat input, with a send-button fallback.
* **Completion detection**: polls the page; new assistant text is extracted from the last Markdown response node (never equal to the submitted prompt). Finished when the text is stable for `stability_ms` (2.5 s), or `2×` that if a "Stop generating" control remains visible. Error banners ("server is busy", …) raise immediately after 4 s.
* **Validation**: strict JSON extraction (string-aware brace scanning; no regex "repairs", no `eval`), Pydantic validation (`extra="forbid"`), per-action requirements, key allow-list + normalisation (`ctrl+a` → `Control+a`, `esc` → `Escape`), wait bounds (0.05–30 s), scroll bounds, text length limit, coordinate bounds against the analysed screenshot. Invalid replies get up to 2 repair prompts; persistent invalid replies count as consecutive failures.
* **Execution & verification**: coordinates are scaled from the analysed screenshot to the current viewport (factor 1 with default settings), then executed. After `settle_ms` a new screenshot is captured and compared (changed-pixel ratio); the next prompt says e.g. `screen_changed=yes (1.2% of pixels); url=…; title=…`. The agent never assumes success from "no exception".
* **No-progress detection**: if the exact same action is executed repeatedly and the screen does not change, a warning is appended to `CURRENT STATUS` telling the model to change approach.
* **Limits**: `max_actions` (40), `max_duration_s` (900), `max_consecutive_errors` (3), `max_repairs_per_step` (2), `max_brain_recoveries` (2), per-action timeout (30 s), response timeout (240 s).
* **Recovery**: a failed DeepSeek turn triggers reload → wait for human if needed → new chat → resend system prompt → retry the same turn. If recovery fails, the task stops with a clear message (never an API fallback). If a target screenshot fails (target tab/window closed), the agent asks the target to recover once — reopening a tab, or relaunching the target browser with the same profile if the browser is gone (browser mode); extension mode opens a new tab in your Firefox or waits for the extension to reconnect, and never closes Firefox — then captures again; if the retry fails too, the task stops with an error.
* **Logs**: `logs/<run_id>.jsonl` (one record per step), `logs/<run_id>_summary.json`, `logs/agent.log`; screenshots `screenshots/<run_id>/0001_initial.png`, `0002_after.png`, …

### Action schema

Core actions: `click` (`x`,`y`, optional `button` left/right/middle, `clicks` 1–3), `type` (`text`), `key` (`key` shortcut), `scroll` (`direction`, `amount` px), `drag` (`from_x`,`from_y`,`to_x`,`to_y`), `move` (`x`,`y`), `wait` (`seconds`), `done`, `error` (`reason`), `approval_required` (`approval_reason`).
Extensions: `navigate` (`url`, absolute http/https only), `back`, `new_tab`.
Every response also has `summary` and may carry `reason`. Unknown fields are rejected. Nothing from the model is ever executed as code or passed to a shell.

---

## 7. Safety model

Two independent layers:

1. **AI-declared**: the system prompt requires `approval_required` before publishing, sending, paying, deleting, submitting important forms, changing account settings, etc. After the user approves, the screen is left unchanged and the next turn performs the approved action.
2. **Deterministic risk guard** (`safety/risk_guard.py`): even if the AI skips `approval_required`, before a `click` the executor inspects the real DOM element under the pointer (and its interactive ancestor's text / `aria-label` / `title`) in the target browser. If it matches risky vocabulary (`publish`, `post`, `send`, `delete`, `buy`, `pay`, `place order`, `confirm`, `save`, `log out`, Chinese equivalents, …) the user is asked **at that moment**, with that element's label. Pressing `Enter` while focus is in a message/comment-like field is also gated. This is verified on a real DOM "Publish" button in the E2E tests.

Approval is bound to the specific pending action and the exact screenshot where it was requested: if the AI does something else first, or the screen changes, a new approval is required. Rejection stops the task without executing the action.

The agent never attempts to bypass authentication, CAPTCHA, or access controls: it stops for the human instead.

---

## 8. Testing

```bash
.venv/bin/python -m pytest            # whole suite (~4 min, real headless Firefox launches)
.venv/bin/python -m pytest tests/test_action_schema.py tests/test_response_parser.py tests/test_safety.py tests/test_orchestrator.py   # fast unit layer
```

| Phase (from the brief) | Test file | Coverage |
|---|---|---|
| 1 — DeepSeek communication | `tests/test_deepseek_fixture.py` | Real Playwright Firefox against a local page reproducing the chat DOM: system prompt sent once, screenshot upload via file input and drag-drop fallback, prompt entry, Enter submit, streaming completion, complete-text extraction, timeout on endless stream, error banner, login/CAPTCHA detection + wait-for-human, offline detection, reload recovery, `recover()` new chat, `new_chat`, probe diagnostics |
| 2 — JSON processing | `test_action_schema.py`, `test_response_parser.py`, `test_prompt_builder.py` | Valid/invalid responses, missing/extra keys, wrong types, unknown actions, coordinate bounds, key allow-list/normalisation, wait/scroll limits, malformed JSON, fenced JSON, braces in strings, multiple objects, repair messages |
| 3 — Desktop interaction | `test_browser_target.py`, `test_image_processor.py` | Real Firefox (headless): click, double click, right click, move, type, shortcuts, Enter, scroll, drag, navigate, back, new tab, JS dialog dismissal, DOM probing, screenshot diff, recovery after the last tab is closed (new tab) and after the browser context is gone (relaunch with the same profile); coordinate scaling; small screen diff robustness |
| 4 — Autonomous loop | `test_orchestrator.py`, `test_e2e_browser.py` | Full loop with fake target (fast) and real target browser: new tab → navigate → done, multi-step form fill (`type` + `click` → DOM verified "Hello Ada Lovelace"), full pipeline with real `DeepSeekBrowser` ↔ real `BrowserTarget` |
| 5 — Safety | `test_safety.py`, `test_orchestrator.py`, `test_e2e_browser.py` | `approval_required` approve/reject, risk guard on real "Publish" button with and without AI approval, Enter-in-message-field, approval not reused for other actions, reject → nothing executed, risky-word false-positive checks, approval prompt retries |
| 6 — Reliability | `test_orchestrator.py` | max actions, max duration, consecutive failures, consecutive invalid responses, brain failure → recovery → success, brain unavailable → stop (no API), CAPTCHA → no auto-recovery, duplicate/unchanged-action warning, target capture failure → automatic target recovery (before first step and after an action) or stop with error if unrecoverable, cancellation during brain wait, stop file, stale stop file, downscaled screenshot coordinate mapping, logging/JSONL/summary files |
| Architecture guards | `test_architecture_guards.py` | Static scan: no AI endpoints/SDKs/API keys/HTTP clients anywhere in the package, no `eval`/`exec`/`shell=True`, only DeepSeek website URLs, separate profiles |
| Extension target bridge | `test_extension_target.py` (12) | Real localhost WebSocket server + scripted extension client: hello/token and origin checks, wait/timeout, command mapping (`ensure`, `state`, `viewport`, `screenshot`, `probe_*`, click/type/key/scroll/drag/move/navigate/back/new_tab), screenshot base64 decoding, command errors, timeouts, disconnect/reconnect and `ensure_started` |
| Extension installer | `test_extension_install.py` (10) | XPI contents, Firefox profile discovery (`installs.ini`, `profiles.ini` Default=1, fallback, missing), XPI copy into profile, `user.js` append/backup/idempotency/conflict override, running-PID detection, CLI `--install-extension` output/errors, parser options |
| Windows desktop target | `test_windows_desktop_target.py` | Shortcut parsing (modifiers, named keys, extended keys), wheel deltas, desktop prompt, labelled full-screen capture boxes/labels, chat-window exclusion |
| Windows real-browser brain | `test_real_browser_brain.py` | Browser discovery/preference, CSS→physical screen mapping (incl. DPR and browser chrome offset), brain selection/fallback, DIB byte layout, real clipboard text + PNG/DIB roundtrip; opt-in live test (`CUA_LIVE_BROWSER_TESTS=1`) drives real Chrome with real mouse clicks and `Ctrl+V`/`Enter` against a local fake DeepSeek page and asserts the screenshot arrived as a pasted image |

**What was verified live on this machine**

* `--doctor` against the real Debian/Sway environment; headed Wayland Playwright Firefox (both windows).
* A headed CLI run (`--task`) on the real Sway display: two visible Firefox windows (target + DeepSeek), 4 autonomous steps, screenshots 1280×720 from the target browser only, target page DOM changed to `Hello Wayland CLI test`, exit code 0. (The DeepSeek side in that run was the local fake chat page reached via `CUA_DEEPSEEK_URL`; no internet account was involved.)
* Live `--probe-deepseek` against the real `https://chat.deepseek.com/`: correctly reported `state: challenge` ("Let's confirm you are human", `amzn-captcha-verify-button`) and saved `logs/probe_deepseek.png`.
* Live `--setup` challenge path: prints `[ACTION NEEDED]`, waits, then exits with guidance if not completed.
* **Real authenticated DeepSeek session** (after manual Google sign-in in system Firefox on the `profiles/deepseek` profile): `./run.sh --setup` printed `DeepSeek chat is ready and responded` (real system-instruction acknowledgement); `--probe-deepseek` reported `ready` (screenshot showed the logged-in DeepSeek UI); `./run.sh --task "Open https://example.com and tell me the main heading text on the page, then finish."` completed **3 real steps** through chat.deepseek.com (navigate → scroll → done, with one malformed-JSON repair), exit 0. Run log `logs/20261217_233236_106.jsonl`, screenshots `screenshots/20261217_233236_106/`.

* **Extension target live in real system Firefox ESR 153** (`scripts/verify_extension_live.py`): the tester built the XPI, installed it into a throwaway profile using the real `install_extension()` (never touching the user's profile), launched system Firefox on a local test page, and the extension connected to the bridge. Probe of the “Publish” button, click (title → `CLICKED`, 0.38 % pixels changed in the screenshot diff), focus + type (`TYPED:hello`), Enter (`ENTER:hello`), scroll (`SCROLLED:400`), navigate (`PAGE2`), back, and new tab all passed; screenshot = viewport = 1362×244. The test Firefox was then closed and the temp profile deleted.
* **Extension target through the full CLI loop**: `./run.sh --target extension --headless --task ...` against the temp-profile Firefox drove 4 steps (click → click → type → done), exit code 0, and the page ended with title `TYPED:Ext E2E` (DeepSeek side on the local scripted chat page, no internet account involved).
* **Real authenticated DeepSeek + extension target**: with the extension installed in a throwaway system-Firefox profile, the live task “Open https://example.com and tell me the main heading text on the page, then finish.” completed through `chat.deepseek.com` and the extension target in 10 steps, exit 0, final target URL `https://example.com/` (`Example Domain`), run log `logs/20261221_143311_684.jsonl`. The run included one DeepSeek submit-failure session recovery and two JSON repairs (an unsupported `Page_Up` key and unescaped quotes), all handled automatically.
* **What could NOT be verified here**

* Long-term stability of DeepSeek's DOM: the live automation worked against today's UI; because the site is a closed-source SPA, selectors may need updating later (`--probe-deepseek` output + the constants at the top of `ai/deepseek_browser.py`).
* Desktop-mode clicking/typing (no OS input injection available here, see §9).
* Extension-mode synthetic input on arbitrary third-party sites that require trusted events, iframes, file upload, clipboard, or HTML5 drag-and-drop; only the local test page was exercised live. Extension mode also has not yet run in the user's existing profile before Firefox is restarted with the installed add-on.

---

## 9. Desktop target mode (`--target desktop`) — scope and limits

Implemented: capturing the chosen target window with `grim -g "x,y WxH" -` (pure Wayland, cropped to the window and never including the DeepSeek window), focusing the window and moving the pointer with `swaymsg`, tracking window geometry, and mapping screenshot coordinates to the desktop. The target window is auto-selected among non-terminal, non-DeepSeek windows, or set explicitly:

```bash
CUA_DESKTOP_WINDOW_ID=<sway con_id> ./run.sh --target desktop
```

Not possible in this environment: synthetic clicks, typing, scrolling, dragging. Sway has no IPC command for pointer buttons or keyboard events, `/dev/uinput` is `root:root` with no passwordless sudo, and `ydotool`/`wtype` are not installed. Those actions fail fast with an explicit explanation instead of pretending to work. If you later install `ydotool` and grant `/dev/uinput` access, only `automation/desktop_target.py` needs new methods; the rest of the pipeline is target-agnostic.

### Windows desktop target (`automation/windows_desktop.py`)

On Windows 11, `desktop` mode uses a different adapter that drives the real desktop the user is looking at:

* **Screenshots**: full primary screen via Pillow `ImageGrab` (DPI-aware). Visible top-level windows are outlined in colour and tagged `L1`, `L2`, … with the application name and window title (e.g. `L1 Telegram: ...`). The pointer position is marked with a crosshair. The DeepSeek browser window is minimised while controlling the desktop and never appears in screenshots.
* **Input**: real OS input via Win32 `SetCursorPos` / `SendInput` — the cursor glides visibly to each target before clicking, supports left/right/middle click, drag, wheel scrolling, Unicode typing (including emoji/accents) and key shortcuts such as `Control+a`, `Alt+Tab`, `Meta` (Windows key), `F5`.
* **Actions**: `click`, `move`, `drag`, `scroll`, `type`, `key`, `wait` work; browser-only actions (`navigate`, `back`, `new_tab`) return a clear unsupported-action message and the AI is told to use the taskbar/Start menu instead.
* **Prompting**: the per-turn prompt lists the labelled windows with their names and boxes so the AI can refer to them (e.g. "click inside L1 Telegram").
* **Housekeeping**: before each capture the agent's own DeepSeek browser window (real Chrome/Edge/Brave or Playwright Firefox) and the terminal window hosting the agent are minimised, and the terminal is restored when the task finishes or the runtime exits. Only windows with a visible area on screen are labelled (covered windows are skipped; partially covered ones get the visible bounding box).
* **Limits**: the desktop must be unlocked and visible; elevated windows/UAC prompts need the agent to run elevated; one task runs at a time. Tune the glide speed with `CUA_MOUSE_GLIDE_MS` (default `550`) and disable window labels with `CUA_DESKTOP_LABELS=0`.

```powershell
.\run.ps1 --target desktop            # interactive, real mouse/keyboard + labels
.\run.ps1 --target desktop --task "Open Telegram"
```

---

## 10. Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `CUA_DEEPSEEK_URL` | `https://chat.deepseek.com/` | DeepSeek chat URL |
| `CUA_DEEPSEEK_BROWSER` | `auto` | Windows brain: `auto` (real installed Chrome, then Edge, then Brave, driven by real mouse/keyboard), `chrome` / `edge` / `brave`, or `playwright` for the old Playwright Firefox brain |
| `CUA_DEEPSEEK_REAL_PROFILE` | `1` | Windows real-browser brain: copy your normal browser profile (logins/cookies/extensions) into `profiles/deepseek-<browser>` so you stay signed in; `0` = clean profile |
| `CUA_TARGET_MODE` / `--target` | `browser` | `browser`, `extension` (normal Firefox via bridge) or `desktop` |
| `CUA_TARGET_START_URL` | `about:blank` | initial page of the target browser (for extension mode, the URL of the agent's new tab) |
| `CUA_EXTENSION_CONNECT_TIMEOUT_S` | `120` | how long extension mode waits for the add-on to connect (port/token live in `extension/config.json`) |
| `CUA_MAX_ACTIONS` / `--max-actions` | `40` | max AI decisions per task |
| `CUA_MAX_DURATION_S` / `--max-duration` | `900` | max seconds per task |
| `CUA_RESPONSE_TIMEOUT_S` | `240` | max wait for one DeepSeek answer |
| `CUA_STABILITY_MS` | `2500` | text-stability window for completion detection |
| `CUA_SETTLE_MS` | `500` | wait before the verification screenshot |
| `CUA_HUMAN_WAIT_S` | `900` | how long to wait for manual sign-in/CAPTCHA |
| `CUA_MAX_CONSECUTIVE_ERRORS` | `3` | stop after this many failed steps in a row |
| `CUA_MAX_REPAIRS_PER_STEP` | `2` | JSON repair attempts per step |
| `CUA_MAX_BRAIN_RECOVERIES` | `2` | DeepSeek recovery attempts per turn |
| `CUA_RISK_GUARD` | `1` | deterministic approval guard on/off |
| `CUA_MAX_SCREENSHOT_DIM` | `1600` | downscale screenshots above this (coordinates are scaled back) |
| `CUA_PROFILES_DIR`, `CUA_SCREENSHOTS_DIR`, `CUA_LOGS_DIR`, `CUA_DOWNLOADS_DIR`, `CUA_STOP_FILE` | under project dir | paths |
| `CUA_HEADLESS` / `--headless` | `0` | headless browsers (automation only; cannot sign in) |
| `CUA_DESKTOP_WINDOW_ID` | — | Sway con_id for desktop mode |
| `CUA_MOUSE_GLIDE_MS` | `550` | Windows desktop target: base cursor glide duration |
| `CUA_DESKTOP_LABELS` | `1` | Windows desktop target: draw window label boxes (`0` disables) |

---

## 11. DeepSeek automation details & maintenance

All selectors/heuristics live in `computer_agent/ai/deepseek_browser.py`:

* **Input**: `textarea#chat-input`, `textarea[placeholder*="Message DeepSeek"]`, `textarea[placeholder*="Ask"|"Send"]`, `div[contenteditable="true"]`, `[role="textbox"]`, `textarea` (first visible, enabled).
* **Send**: `Enter` on the input, fallback to a labelled send control (`aria-label`/text `send|submit|发送|提交`) or the last icon-only `[role=button]` in the composer.
* **Upload**: first image-accepting `input[type=file]`; fallback bubbling drop event.
* **Responses**: `.ds-markdown`, `[class*="ds-markdown"]`, `[class*="markdown"]` (outermost visible nodes), excluding text equal to the prompt.
* **State classification**: challenge (`#amzn-captcha-verify-button`, captcha iframes/classes, verification text), login (visible password field or Log in/Sign in control), ready (visible input), offline (error page or failed navigation), unknown.

If DeepSeek changes its UI, run `./run.sh --probe-deepseek` and adjust these constants. Because the site is a closed-source SPA, this registry is the most likely maintenance point.

**Windows real-browser brain (`ai/real_browser_brain.py`)** reuses those same DOM constants for read-only sensing, but every interaction goes through real OS input: clicks are mapped from the DOM element's viewport rect to physical screen pixels (`screenX + (outerWidth - innerWidth)/2 + x`, `screenY + (outerHeight - innerHeight) + y`, scaled by `devicePixelRatio`), screenshots are put on the clipboard as `CF_DIB` + `PNG` and pasted with `Ctrl+V`, prompts are pasted with real `Ctrl+V` in balanced chunks of at most 1800 characters because DeepSeek turns one long `Ctrl+V` paste above ~2000 chars into pasted-text attachment cards, and `Enter`/send-button click submit. `_attach_image` falls back to the page file input only if the clipboard paste shows no attachment preview. `_attach_image` falls back to the page file input only if the clipboard paste shows no attachment preview. The dedicated profile lives in `profiles/deepseek-<browser>`; on the first run it is populated by copying the user's normal browser profile (`Default` + `Local State`, caches excluded) so the agent browser carries the user's own logins (marker `.cua-profile-source` records the source). With `CUA_DEEPSEEK_REAL_PROFILE=0` the next setup shows a fresh sign-in page, otherwise the normal profile is copied again on the next run after `--reset-account` renames `profiles/deepseek` and `profiles/deepseek-*` to `*.backup-<timestamp>`.

---

## 12. Troubleshooting

| Symptom | Meaning / fix |
|---|---|
| `[ACTION NEEDED] … human-verification / CAPTCHA` | Complete the challenge manually in the DeepSeek window (or run `--setup`). The agent waits by default 15 min. |
| `DeepSeek requires you to sign in` | Sign in manually in the DeepSeek window; the profile keeps the session. |
| “This browser or app may not be secure” (Google sign-in) | Google rejects automated browsers. Do the Google login once in system Firefox on the same profile (see §4), or use DeepSeek's email/phone login. The agent never bypasses this check. |
| `prompt text did not appear in the DeepSeek chat input` after 3 attempts | The composer kept re-rendering; the agent retries automatically. If it persists, run `--probe-deepseek` and check the input selector registry. |
| `DeepSeek website is unreachable … does not fall back to any API` | Network/DNS problem or site down. Fix connectivity; no API fallback by design. |
| `DeepSeek chat input could not be located after reloading the page` | The site's DOM changed, or the chat is not accessible yet. Run `--probe-deepseek`. |
| `no completed DeepSeek response within …` | Streaming never settled or the site stalled; the loop runs a bounded recovery (fresh tab/new chat) then stops. |
| Windows: DeepSeek account suspended / want another account | Run `.\run.ps1 --reset-account` then `.\run.ps1 --target desktop --setup` and sign in manually as the account you want. Suspensions are never bypassed. |
| Windows: `could not move …profiles\deepseek…` during `--reset-account` | An agent browser is still using that profile. Close the Chrome/Edge/Brave or AI Controller window shown in the message, then run `--reset-account` again. |
| Windows: `no real Chromium browser (Chrome, Edge or Brave) was found` | Install Chrome/Edge/Brave, or set `CUA_DEEPSEEK_BROWSER=playwright` to use the Playwright Firefox brain. `.\run.ps1 --doctor` shows which brain is selected. |
| Windows: `Your normal Chrome browser is open. Close all Chrome windows…` | The first run copies your normal Chrome profile (cookies/logins) into the agent profile; close all Chrome windows (including background/tray) and rerun. |
| Windows: still asked to sign in even with copied profile | DeepSeek wasn't signed in inside your normal Chrome profile (or `CUA_DEEPSEEK_REAL_PROFILE=0`). Sign in to DeepSeek once in Chrome/`--setup`; future runs reuse it. |
| Windows: `chrome did not expose its local DevTools port in time` | Usually a leftover agent Chrome still holds the profile. Close all Chrome windows, then run `.\run.ps1 --reset-account` and try again. |
| Windows: prompt/screenshot did not appear in the real browser composer | The browser window lost focus or another window took focus during typing. The brain retries up to 3 times; avoid using the mouse/keyboard while a task runs. Long prompts are pasted in balanced chunks of at most 1800 chars so DeepSeek does not turn them into attachment cards. |
| `Desktop input injection is unavailable …` | You are in desktop mode; use the default browser target mode. |
| `extension did not connect within …s` (extension mode) | The normal Firefox with the add-on is not running, or the port is blocked. Install with `./run.sh --install-extension`, restart Firefox, check `about:addons` for *Computer Agent Bridge*, and make sure nothing else uses port 8766. Temporary add-ons are removed when Firefox restarts — load again via `about:debugging`. |
| `content script not available on this page` (extension mode) | The agent's tab is on a privileged page (`about:`, PDF viewer, `addons.mozilla.org`) where WebExtensions cannot run. Navigate to an `http(s)` page (or set `CUA_TARGET_START_URL`). |
| `no focused element to type into` (extension mode) | The agent must click/focus a text field before typing, as in the prompt. |
| Extension mode clicks/keys do nothing on a site | The site likely discards synthetic DOM events (`isTrusted` checks), uses an iframe, or is browser chrome. This is a known extension-mode limit; use the default browser target mode for such sites. |
| Extension missing after Firefox restart | Check that `<profile>/user.js` has the four prefs added by the installer (restore the `user.js.bak.*` backup to revert), that `<profile>/extensions/computer-agent@local.xpi` exists, and that you are using Firefox ESR where `xpinstall.signatures.required=false` is honoured. |
| Browsers appear on another Sway workspace | Use Sway shortcuts to switch; target and DeepSeek windows are both ordinary Firefox windows. |
| `Validation failed` loops | The model kept returning invalid JSON; check `logs/<run_id>.jsonl` for the raw response and validation error. |

---

## 13. Security notes

* No credentials are requested, read, or stored by the application; authentication happens only in the browser, in `profiles/deepseek` (Playwright Firefox brain) or `profiles/deepseek-<browser>` (Windows real-browser brain). Old profiles archived by `--reset-account` (`*.backup-*`) and the copied agent profile `profiles/deepseek-<browser>` still contain cookies/logins until you delete them (the `profiles/` directory is git-ignored and not uploaded). On Windows the agent opens the real installed browser with its own profile and only attaches a local loopback DevTools connection to the browser instance it launched itself; personal browser windows/profiles are never touched or killed.
* Extension mode deliberately runs inside the user's **normal Firefox profile**, so the agent can act in sites where the user is already signed in. Existing approval gates (AI-declared and deterministic risk guard) still apply, but imported/logged-in sessions raise the impact of a mistaken action — review approval prompts. The bridge listens only on `127.0.0.1`, requires the shared token, rejects non-extension origins, and the add-on only connects to `ws://127.0.0.1` (no remote server).
* The installer's `xpinstall.signatures.required=false` pref lowers protection against unsigned add-ons for that Firefox profile; it is required to load this local XPI. The temporary-add-on route avoids it. The installer backs up `user.js` and prints exactly what to remove to revert.
* AI output is untrusted input: it is parsed as JSON, schema-validated, bounds-checked, allow-listed, and never evaluated or passed to a shell.
* Target screenshots stay local (`screenshots/<run_id>/`) and are only sent to the DeepSeek chat the user is signed into.
* `navigate` accepts only absolute `http(s)` URLs; `file:`, `javascript:`, `data:` and other schemes are rejected.
