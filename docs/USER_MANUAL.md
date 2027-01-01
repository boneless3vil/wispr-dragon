# Wispr Dragon — User Manual

Voice‑to‑text dictation with a Dragon‑style feel. This manual covers everything
you can *do* with Wispr Dragon: how to run it, the microphone and hotkey, how to
dictate (including spoken punctuation), voice commands, correction and
vocabulary, macros, every keyboard shortcut, and a full command‑line and
configuration reference.

For a first‑time install see the [README](../README.md). This document assumes
it's installed.

---

## 1. Two ways to run it

Wispr Dragon is really **two programs**, and which one you use decides which
features are available. This is the single most important thing to understand.

### A. Local desktop app — full feature set

Runs entirely on one machine (**Linux / WSLg**). Transcribes locally and injects
text into your focused window. **All** features work here: modes, voice
commands, spelling/numbers, macros, correction.

Run it **inside the Linux/WSL environment with the project venv activated** — not
from a Windows PowerShell prompt (a Windows `python` won't have the
dependencies, and this mode needs a Linux display):

```bash
cd ~/wispr_dragon && source venv/bin/activate
python -m wispr_dragon --ui      # floating dictation box (opens via WSLg)
python -m wispr_dragon           # headless (no window)
```

> This mode captures audio **locally in WSL**, which needs a working
> PulseAudio/PortAudio setup. If you're on the server + Windows‑client setup
> below, you don't need this mode at all — the Windows client captures on the
> Windows side and avoids that.

### B. Server + Windows client — the streaming setup

A **server** runs on Linux/WSL2 (does the GPU transcription); a lightweight
**Windows client** captures your microphone, streams audio over WebSocket, and
pastes the returned text into whatever Windows app is focused. This is the
recommended setup for dictating into Windows apps.

```bash
# On the Linux/WSL server:
python -m wispr_dragon --server

# On Windows (separate terminal):
python -m wispr_dragon.client
```

> **What the Windows client supports:** dictation (with spoken punctuation,
> auto‑capitalization, and your custom vocabulary — all applied on the server),
> the push‑to‑talk / toggle hotkey, text injection, the system‑tray indicator,
> and **"correct that."**
>
> **What it does _not_ support (yet):** voice commands and mode switches
> ("scratch that", "switch to command mode", spelling/numbers modes) and macros.
> Those run only in the **local desktop app** (A). In the client, saying them
> just dictates the words. Sections marked **(Local desktop app only)** below do
> not apply to the Windows client.

---

## 2. Getting started (server + client)

### Start the server (Linux / WSL2)

```bash
cd ~/wispr_dragon && source venv/bin/activate
python -m wispr_dragon --server
```

Wait for `WebSocket server listening`. Leave the terminal open — the server runs
until you press `Ctrl+C`.

To see the connection details a client needs (API key, LAN IP, port), run:

```bash
python -m wispr_dragon --server --print-key
```

### Encrypt the connection

Without this, others on the network can read your dictation and the API key. On
the server, once:

```bash
python -m wispr_dragon --server --enable-tls
```

Restart the server, then enter the `wss://` address and the fingerprint it
printed in each client's Settings > Connection. Clients using the old `ws://`
address can't connect any more.

### Start the client (Windows)

```powershell
python -m wispr_dragon.client
```

The client reads its settings from
`%LOCALAPPDATA%\WisprDragon\config.json` (see §10); change them from the tray:
right‑click → **Settings…** (§3). On first run, if no server URL / API key is
set, the Settings window opens on its **Connection** tab.

Only **one** client runs per computer — a second instance on the same machine is
refused on purpose (two would fight over the hotkey and the microphone).
**Several computers** can use the same server at once, up to the server's
`max_connections` (§10).

### Confirm it's connected

The client log shows `Connected to server` and `Server ready`. If the server is
new enough to support whole‑utterance transcription, you'll also see, when you
first speak, `Client uses utterance framing — VAD will trim, not split`.

---

## 3. The microphone & hotkey

### Push‑to‑talk vs toggle

| Mode | How it works | Set with |
|---|---|---|
| **PTT** (push‑to‑talk) | Records only while you **hold** the hotkey. | Settings → Hotkey, `"mode": "ptt"` (default) or `--mode ptt` |
| **Toggle** | **Tap** once to start, tap again to stop. | Settings → Hotkey, `"mode": "toggle"` or `--mode toggle` |

The default hotkey is **Right‑Ctrl** (`ctrl_r`). One press‑to‑release (PTT) or
one on/off cycle (toggle) is treated as **one utterance** and transcribed as a
single block — so a sentence with natural pauses stays whole instead of being
split into fragments.

### The Settings window

Right‑click the tray icon → **Settings…** to change everything without editing
files. Changes apply when you click **Save** — no restart needed.

| Tab | What's there |
|---|---|
| **Connection** | Server URL and API key, plus **Test connection** |
| **Microphone** | Your microphones by name, each listed once |
| **Hotkey** | The dictation key — pick from the list (Right‑Ctrl, Scroll Lock, Pause, Numpad +, F13–F24…) or click **Press a key…** and press it; PTT vs toggle; whether other software (VoiceAttack, Stream Deck…) may trigger the hotkey |
| **Text output** | Paste vs type, and how long to wait before your clipboard is restored |
| **About** | The client version and a link to the GitHub page |

If a new microphone or hotkey can't be used, Save says why and the client keeps
the previous one. If your microphone is unplugged, the client says so and picks
it up again when you plug it back in — on Windows a USB microphone is
recognised by its hardware ID, so any USB port will do. A microphone that has never been seen
since the client started may not be in the Settings list until the client
restarts.

On Windows, a hotkey that isn't a modifier (Numpad +, Scroll Lock, Pause, F13–F24…)
is kept from reaching other apps — holding Numpad + won't type "+++". Modifier
hotkeys (Right‑Ctrl) still work normally in shortcuts. Right‑Alt isn't in the
list because tapping it alone opens many apps' menu bar; you can still choose
it with **Press a key…**.

Hotkey names, for hand‑edited configs: any
[pynput key name](https://pynput.readthedocs.io/) (`ctrl_r`, `alt_r`, `f9`,
`scroll_lock`…); `numpad_plus` / `numpad_minus` / `numpad_multiply` /
`numpad_divide` for the numpad key only (Windows and macOS); or `<N>` for a raw
key code — what **Press a key…** saves for keys without a name, e.g. `<97>` for
Numpad 1. On Windows use the side‑specific names (`ctrl_r`, not `ctrl`). You can
also flip PTT↔toggle from the tray menu.

### The tray icon

The Windows client is a **headless tray app** — there is no main window by
design (a window would steal focus from the app you're dictating into). Its UI
is the system‑tray icon plus a right‑click menu:

- **A microphone icon** — white on a dark taskbar, black on a light one; it turns
  **red** while recording.
- **Right‑click menu:** recording state, Toggle/PTT mode, Settings…, Quit.

New tray icons are often hidden behind the taskbar's **`^` (show hidden icons)**
chevron — click it and drag the mic icon out to pin it.

---

## 4. Dictating

Speak naturally. Text is inserted into whatever window has focus when the
utterance completes (on release, in PTT; on the second tap, in toggle).

### Spoken punctuation & formatting

Say these words and they become symbols (works in the client too — applied on
the server):

| Say | You get | | Say | You get |
|---|---|---|---|---|
| "period" / "full stop" | `.` | | "open paren" | `(` |
| "comma" | `,` | | "close paren" | `)` |
| "question mark" | `?` | | "quote" / "open quote" | `"` |
| "exclamation point/mark" | `!` | | "end quote" / "close quote" / "unquote" | `"` |
| "colon" | `:` | | "hyphen" | `-` |
| "semicolon" | `;` | | "dash" | ` -- ` |
| "new line" | line break | | "ellipsis" | `…` (`...`) |
| "new paragraph" | blank line | | "tab" | tab |

"open/close parenthesis", "open/close parentheses" and "left/right paren" also
work. Automatic tidy‑up: spaces before `.,!?;:` are removed, doubled marks (your
spoken "comma" plus the engine's own) collapse to one, and the first word of a
new sentence (after `.`, `!`, `?`) is capitalized. Words in your custom
vocabulary are re‑cased to their proper spelling (see §6).

### Spoken capitalization

| Say | Effect | Example → result |
|---|---|---|
| "cap ‹word›" | Capitalize the next word | "cap police" → `Police` |
| "all caps ‹word›" | UPPERCASE the next word | "all caps urgent" → `URGENT` |
| "no caps ‹word›" | lowercase the next word | "no caps Monday" → `monday` |
| "caps on … caps off" | Capitalize Each Word in between | "caps on the quick fox caps off" → `The Quick Fox` |
| "all caps on … all caps off" | UPPERCASE the span | |
| "no caps on … no caps off" | lowercase the span | |

A span with no "off" runs to the end of the utterance; a stray "caps off" on its
own is simply dropped. Mid‑sentence, Whisper occasionally hears "cap" as another
word — a short pause before it helps.

### How text is injected (Windows client)

Two methods, chosen by the `inject_method` config key:

| `inject_method` | How | When to use |
|---|---|---|
| `paste` (default) | Copies the text to the clipboard and sends one **Ctrl+V**, then restores your previous clipboard. | Almost always. Robust and fast. |
| `sendinput` | Types the text character by character. | Only if an app refuses paste (rare — some terminals). |

`paste` is the default because on some systems a keyboard hook or peripheral
driver corrupts long bursts of synthesized keystrokes; a single Ctrl+V is
unaffected. If pasted text ever fails to appear, the app logs an error rather
than silently typing corrupted text — see Troubleshooting (§11).

---

### Text that fits the cursor

Before pasting, the client looks at a few characters on either side of the
cursor and fits the text to them: it adds or leaves out a space, starts with a
small letter in the middle of a sentence, and drops the full stop when the
sentence goes on. "I", days, months, and what looks like a full name or an
abbreviation keep their capitals; a single name at the start of a phrase
spoken mid-sentence may lose its capital.

The nearby text is used for that one paste. It isn't stored, logged or sent to
the server. Apps that don't share their text, and password boxes, get a plain
paste. Turn it off in Settings > Text output.

### Only where you started speaking

If you switch to another window before the text arrives, it isn't pasted there.
It waits, and is pasted when you go back to the first window within two minutes.
The tray menu's **Copy waiting dictation** puts it on the clipboard instead. Two
browser tabs in one window count as the same window.

### Terminals

Line breaks are replaced by spaces when pasting into a terminal (Windows
Terminal, PuTTY, VS Code's terminal and others), because a line break can run a
command. Press Enter yourself.

## 5. Voice commands & modes — **(Local desktop app only)**

These work in the local desktop app (`--ui` or headless). They do **not** work
in the Windows client.

### Always‑on commands (any mode)

Say each one as its own utterance — "scratch that" alone runs the command, but
"scratch that itch" is just dictated. While asleep, only "wake up" is heard.

| Say | Does |
|---|---|
| "scratch that" | Undo the last phrase / drop the last segment |
| "correct that" | Open the correction window on the last utterance (see §6) |
| "go to sleep" | Enter **Sleep** — ignores everything except "wake up" |
| "wake up" | Leave Sleep, back to Dictation |
| "switch to command mode" | Enter **Command** mode |
| "switch to dictation mode" | Back to **Dictation** |
| "start spelling" / "spelling mode" | Enter **Spelling** mode |
| "stop spelling" | Back to Dictation |
| "start numbers" / "numbers mode" | Enter **Numbers** mode |
| "stop numbers" | Back to Dictation |

### The modes

| Mode | What it does |
|---|---|
| **Dictation** | Default. Speech becomes formatted text. |
| **Command** | Speech is matched against editing commands and your macros; nothing is dictated. |
| **Sleep** | The mic stays open but everything except "wake up" is ignored. The indicator shows **Standby** (amber). |
| **Spelling** | Speak letters to build a word. NATO words work ("alpha bravo charlie" → `abc`); "cap"/"capital" capitalizes the next letter; digits and spoken punctuation (period, dash, underscore, slash, at…) are supported. |
| **Numbers** | Number words become digits: "twenty three" → `23`, "three point one four" → `3.14`; a trailing "dollars" adds a `$`. |

### Command‑mode editing commands

After saying **"switch to command mode"**, these spoken phrases send keystrokes
to the focused app:

| Say | Key | | Say | Key |
|---|---|---|---|---|
| "select all" | Ctrl+A | | "go home" | Home |
| "copy that" | Ctrl+C | | "go end" | End |
| "paste that" | Ctrl+V | | "page up" | Page Up |
| "cut that" | Ctrl+X | | "page down" | Page Down |
| "undo that" | Ctrl+Z | | "press enter" | Enter |
| "redo that" | Ctrl+Shift+Z | | "press escape" | Esc |
| "save file" | Ctrl+S | | "press tab" | Tab |
| "find" | Ctrl+F | | | |

Say **"switch to dictation mode"** to return. (These are command‑mode only, not
always‑on.)

---

## 6. Correction & vocabulary

### "Correct that"

Say **"correct that"** (or "correct this") right after a phrase to fix it.

- **Windows client:** a dialog shows what was heard plus alternates and a
  freehand field. Choose or type the fix and click **Apply** — the client
  backspaces the previously injected text and retypes the correction, then
  teaches the fix to the server. Names and terms you corrected (not
  whole sentences) join your vocabulary right away, biasing recognition toward them; the *rewrite* itself applies
  automatically once you've made the same correction
  `correction.auto_apply_threshold` times (default 3). Tick **Always apply** to
  make it automatic immediately.
- **Local desktop app:** the correction window shows the original with fuzzy
  suggestions from your dictionary, an editable field, and **Always apply**.

> In the **Windows client**, speech goes to the open correction window instead of
> being typed: say "choose 2" to pick an alternate, "cancel" to close it, or just
> say the right words to fill the correction field. In the desktop app, select by
> click or typing.

### Commands & Vocabulary browser — (Local desktop app)

Open it from the desktop tray → **Commands & Vocabulary…**. Two tabs:

- **Commands** — create/edit/delete macros (see §7).
- **Vocabulary** — manage **Custom Words** (proper nouns, jargon; these get
  re‑cased correctly in dictation) and **Corrections** (wrong → right
  substitutions applied automatically).

Your dictionary lives at `~/.wispr_dragon/user_dictionary.json`.

---

## 7. Macros — **(Local desktop app only)**

A macro maps a spoken trigger to an action. Full details in
[docs/macros.md](macros.md); the essentials:

- **Where they live:** `~/.wispr_dragon/macros/*.yaml` — each file holds a
  `macros:` list (the Commands tab writes one macro per file). Sample macros are
  in `wispr_dragon/data/default_macros.yaml` (not loaded automatically).
- **Trigger:** a phrase, optionally with a `{placeholder}` that captures a word
  (substituted into a launch macro's `program:`). Matching ignores case and
  trailing punctuation, and the trigger must be the whole utterance.
- **Action types:**
  | Action | Field | Does |
  |---|---|---|
  | `launch` | `program:` (+ `args:`) | Launch a program on your PATH |
  | `text` | `content:` | Type a canned block of text |
  | `keystroke` | `keys:` | Send a key chord, e.g. `ctrl+s` |
  | `python_script` | `script:` | Run a **signed** script from `~/.wispr_dragon/scripts/` |

### Running a macro & the trust prompt

- In **Command** mode, a matched macro runs immediately.
- In **Dictation** mode, speaking a macro trigger pops a confirmation:
  **Yes, run it** / **No, type it** / **Trust always** (adds it to
  `~/.wispr_dragon/trusted.json` so it won't ask again).

### Macro security

Three layers protect you from a misheard phrase running something dangerous:

1. **Config switches** — `allow_program_launch`, `allow_python_scripts`,
   `allow_yaml_macros` (all on by default); `dictation_only` disables **all**
   macro execution.
2. **Admin lock** — password‑protect the policy so it can't be changed:
   `--admin-lock` / `--admin-unlock`, inspect with `--security-status`.
3. **Script signing** — `python_script` macros must be signed with
   `--sign-script <path>` (SHA‑256), run sandboxed in a subprocess with a 30 s
   timeout. Clear trusted programs/scripts with `--clear-trust`.

---

## 8. Keyboard shortcuts

### Dictation box window (local desktop app)

| Shortcut | Action |
|---|---|
| **Enter** (or Numpad Enter) | Post text to the active window |
| **Esc** | Cancel — close without posting |
| **Ctrl+L** | Clear the current text |

Buttons in the box: **Pause Mic / Resume Mic**, **Post**, **Clear**, **Cancel**.
(Pause freezes the elapsed timer; Clear resets it.)

### Windows client

The client's only "shortcut" is the **dictation hotkey** (Right‑Ctrl by
default, §3). Everything else is on the tray menu.

---

## 9. Command‑line reference

### Server / desktop — `python -m wispr_dragon [flags]`

| Flag | Values | Meaning |
|---|---|---|
| `-v`, `--verbose` | | Debug logging |
| `--config PATH` | | Use a specific config file |
| `--model` | e.g. `small.en`, `medium.en`, `large-v3` | Override model size |
| `--device` | `cuda`, `cpu` | Override compute device |
| `--compute-type` | `auto`, `float16`, `int8`, `int8_float16`, `bfloat16`, `float32` | Precision (`int8_float16` halves VRAM vs float16) |
| `--beam-size` | int | Higher = more accurate, slower (default 10) |
| `--no-vad` | | Disable voice‑activity detection |
| `--dictation-only` | | Disable all macros/commands |
| `--server` | | Run as the WebSocket server |
| `--print-key` | | Print the client connection details and exit |
| `--enable-tls` | | Create a certificate, switch the server to encrypted connections from its next start, print the client connection details and exit |
| `--ui` | | Launch the floating dictation box |
| `--inject-method` | `auto`, `xdotool`, `clipboard`, `wl-clipboard`, `clip.exe`, `print` | Injection backend (local desktop; auto‑detected) |
| `--sign-script PATH` | | Sign a Python macro script |
| `--admin-lock` / `--admin-unlock` | | Enable/disable the password admin lock |
| `--security-status` | | Show the current security policy |
| `--clear-trust` | | Clear trusted programs/scripts |

### Windows client — `python -m wispr_dragon.client [flags]`

| Flag | Values | Meaning |
|---|---|---|
| `--config PATH` | | Use a specific client config file |
| `--list-devices` | | List audio input devices and exit |
| `--no-inject` | | Print transcripts instead of typing them (safe test mode) |
| `--mode` | `ptt`, `toggle` | Override hotkey mode (else config, else `ptt`) |
| `--no-tray` | | Run headless, without the tray icon |

**Tip:** `--list-devices` prints your microphones the way the Settings window
lists them (stored by name), followed by every raw PortAudio device with its
index and host API. The easy way to pick a mic is Settings → Microphone.

---

## 10. Configuration reference

### Server / desktop — `~/.wispr_dragon/config.yaml`

**audio**
| Key | Default | Meaning |
|---|---|---|
| `sample_rate` | 16000 | Capture rate (Hz) |
| `vad_threshold` | 0.5 | Speech‑detection sensitivity (0–1) |
| `silence_duration_ms` | 900 | Trailing silence that ends a segment (VAD mode) |
| `min_speech_duration_ms` | 250 | Shortest sound treated as speech |
| `max_utterance_seconds` | 25 | Safety cap: force‑finalize a held hotkey after this long |
| `source` | `pulseaudio` | `pulseaudio` or `network` |

**engine**
| Key | Default | Meaning |
|---|---|---|
| `backend` | `auto` | `auto`, `faster-whisper`, `openai-whisper`, `openai-api` |
| `model_size` | `small.en` | Whisper model |
| `device` | `auto` | `auto`, `cuda`, `cpu` |
| `compute_type` | `auto` | Precision |
| `language` | `en` | Language code |
| `beam_size` | 10 | Accuracy vs speed |
| `initial_prompt` | "" | Context to bias recognition |
| `hotwords` | "" | Comma‑separated terms to favor |

**correction:** `auto_apply_threshold` 3 · `fuzzy_match_score` 85 ·
`max_hotwords` 100 (learned words sent to Whisper as hints; only the newest 10 are
ever sent) · `save_audio_segments` false.
**security:** `allow_python_scripts`, `allow_yaml_macros`, `allow_program_launch`
(all true) · `dictation_only` false.
**server:** `host` 0.0.0.0 · `port` 8765 · `api_key` "" · `max_connections` 8.
(When `api_key` is empty the server accepts unauthenticated local connections and
warns; set one with `--print-key` for anything beyond localhost.)

`max_connections` (1–64) is how many clients may be connected at once — e.g.
your laptop and desktop dictating to the same server. They share one GPU model,
taking turns per utterance, and one vocabulary. A client beyond the limit is
refused and keeps retrying quietly. Leave headroom: after a Wi‑Fi drop a
device's old connection can hold its slot for up to ~40 s while it reconnects.
A config file saved by an older version keeps the value it was saved with
(often `1`) — the server logs a startup note when it's 1; edit it to allow more
devices.

### Windows client — `%LOCALAPPDATA%\WisprDragon\config.json`

```json
{
  "server_url": "wss://192.168.1.10:8765",
  "tls_fingerprint": "SHA256:AB:CD:…",
  "api_key": "",
  "sample_rate": 16000,
  "device": null,
  "mode": "ptt",
  "hotkey": "ctrl_r",
  "inject_method": "paste"
}
```

| Key | Meaning |
|---|---|
| `server_url` | WebSocket URL of the server: `wss://host:8765` (encrypted) or `ws://host:8765` |
| `tls_fingerprint` | The server certificate to trust with `wss://`, as printed by `--print-key`. The client refuses any other |
| `api_key_protected` | Windows: the API key, encrypted for your Windows account. To set a key by hand, add a plain `api_key`; the client encrypts it at the next start |
| `fit_to_cursor` | Default `true`: fit spacing, capitals and full stops to the cursor |
| `stay_in_window` | Default `true`: paste only into the window where you started speaking |
| `api_key` | Must match the server's key (blank if the server has none) |
| `device` | Microphone **name** as shown in Settings / `--list-devices` (survives USB devices being plugged in and out), or `null` for the system default. A numeric index from older configs still works and is converted to the name the next time you Save |
| `mode` | `ptt` or `toggle` |
| `hotkey` | Key name — see §3 (`ctrl_r`, `numpad_plus`, `<97>`…) |
| `allow_injected_hotkey` | Optional, default `false`: software-generated presses of the hotkey (VoiceAttack, Stream Deck, AutoHotkey, foot-pedal software) are ignored so the client's own Ctrl+V can't toggle the mic. Set `true` if you trigger the hotkey from such a tool |
| `inject_method` | `paste` (default) or `sendinput` |
| `paste_settle_ms` | Optional, default `1500` (max `2000`): how long after Ctrl+V your previous clipboard is restored. Raise it if a slow app (Word, Teams, VS Code) pastes your *old* clipboard instead of the dictation. Dictation is kept out of Win+V history and cloud clipboard sync |

Everything here except `sample_rate` (which must match the server) can be
changed from **Settings…**; editing the file by hand still works, and keys the
window doesn't know about are kept when it saves.

The client logs to `client.log` in the same folder (rotated at 1 MB), which is
the place to look when the packaged client — which has no console — misbehaves.

---

## 11. Troubleshooting

**Pasted text is garbled — repeated letters, dropped words**
Something on your system corrupts synthesized keystrokes. Make sure
`inject_method` is `paste` (the default). If it says an error about not being
able to take the clipboard, another app is holding it — close clipboard managers.

**Dictation comes back as fragments** ("a result." / "is due to.")
The server is too old to support whole‑utterance transcription, so it's falling
back to splitting on pauses. Restart the server from current code; when the
client connects you should see `Client uses utterance framing`.

**Nothing types / it won't record**
- Wrong microphone: tray → **Settings…** → **Microphone** and pick the right
  one.
- A second client is running on the same computer: only one is allowed per
  machine — the second is refused. Quit the extra one.
- Focus: text is injected into whatever window is focused. Click into your target
  app first.

**"Server full" / "another client is connected"**
The server already has `max_connections` clients connected (an older server
allows only one). The client keeps retrying on its own and connects when a slot
frees up. To allow more devices, raise `max_connections` in the server's
`config.yaml` and restart the server.

**No tray icon**
You launched with `--no-tray`, or the icon is behind the taskbar's `^` chevron.
Drop `--no-tray` and check the hidden‑icons flyout.

**Server error `Library libcublas.so.12 is not found` on first speech**
The CUDA‑12 runtime libs aren't installed. Install the GPU extra:
`pip install -e ".[server,cuda]"` (NVIDIA). The engine preloads them at startup.

**`ModuleNotFoundError: No module named 'wispr_dragon'` on Windows**
Install the package into the client's environment (`pip install -e .` from the
repo), or ensure the repo is on `PYTHONPATH`.

---

## 12. Where your data lives

| Path | What |
|---|---|
| `~/.wispr_dragon/config.yaml` | Server/desktop settings |
| `~/.wispr_dragon/user_dictionary.json` | Custom words + corrections |
| `~/.wispr_dragon/commands.yaml` | Saved commands |
| `~/.wispr_dragon/macros/*.yaml` | Your macros |
| `~/.wispr_dragon/scripts/` | Signed macro scripts (+ `.manifest.json`) |
| `~/.wispr_dragon/trusted.json` | Programs/scripts you chose to trust |
| `~/.wispr_dragon/logs/` | Logs |
| `%LOCALAPPDATA%\WisprDragon\config.json` | Windows client settings (holds the API key) |
| `%LOCALAPPDATA%\WisprDragon\client.log` | Windows client log |

---

*Some advanced items are intentionally omitted here because they are not yet
wired up for end users (voice selection in the desktop app's correction window
and the config settings GUI). They may appear in a future release.*
