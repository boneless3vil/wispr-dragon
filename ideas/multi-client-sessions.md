# Multi-client recognition server — design (docket #2)

**Status:** proposed 2026-11-30 (architect), grounded in `test` @ `baa0d9f`. Forward-compatible
with #3 (server settings app + live reload) and #4 (per-device keys + TLS). Extends
`protocol-and-client-commands.md`, which listed multi-client as a non-goal.

**Decisions recorded (Owner, 2026-11-30):** build multi-client now; settings fall into three
tiers — live / model reload / restart-only. Assumed for now (unconfirmed): one user on several
devices → one shared vocabulary.

## 0. Findings (verified in code)
- **Single slot.** `handler` rejects a 2nd connection with 4000 `already_connected`
  (`websocket_server.py:113`). `server.max_connections` is validated (`config.py:135`) but never
  read. All per-connection state lives on `WebSocketServer` (`:60-77`).
- **All VAD calls already run on the engine thread** (`process`→`process_chunk`,
  `process_utterance`→`trim`, disconnect→`executor.submit(vad.reset)`), so no thread race. But
  the **single VAD instance** is wrong for >1 session: (a) two legacy streams interleave into one
  `_speech_buffer` (cross-talk); (b) `trim()` calls `reset_states()` on the shared Silero RNN
  (`vad.py:151,160`), wiping a concurrent legacy stream's hidden state; (c) any disconnect's
  `vad.reset()` drops another session's in-progress speech.
- **FIFO executor ≈ round-robin already:** each connection's process task awaits its engine job
  before taking its next event → ≤1 transcription queued per session. Exception:
  `learn_correction` is awaited **inside the receive loop** (`:209`, `:269`) — with several
  sessions a client's pong/audio intake would stall behind another session's GPU work.
- **Clients react only to the close code:** 4000 → status `busy`, backoff 2/4/8/8 s
  (`_reconnect_count` resets only on `ready`); 4001 → stop for good. Clients send audio only
  while the hotkey is active, so an idle session costs nothing.
- **`Config.save()` writes every field**, so changing a default doesn't reach existing installs:
  the WSL dev config pins `max_connections: 1`; the production server (192.168.1.10) has `2`.

## 1. Session abstraction
**Recommend:** new `server/session.py` with a `Session` owning all per-connection state; the
per-connection methods move into it unchanged (`_process_events`, `_finalize_utterance`,
`_process_legacy_frame`, `_queue_audio`, `_handle_control_message`, `_begin/_reset_utterance`).
`WebSocketServer` keeps listener(s), TLS, auth, admission, the session registry and the engine
executor.

| Per-session | Shared (server-scoped) |
|---|---|
| ws, `sid`, peer, `identity`, log adapter, `events` queue, `queued_audio`, `paused`, utterance mode/buf/samples/id, `legacy_vad` (lazy), process task, opened_at + counters; P2's `ConnState` (`hello`, `client_features`, `negotiated`) lives here too | settings snapshot, `PipelineRunner` (engine, dictionary, hotwords, post-processor, **trim-only** VAD), engine executor, registry, authenticator |

**Threading rule:** session state only on the event loop; shared pipeline state only on the
engine thread. No locks.

```python
class Session:
    def __init__(self, sid: str, ws, identity: "Identity", server: "WebSocketServer"): ...
    async def run(self) -> None   # send ready, receive loop, process task; returns on close
    async def notify(self, msg: dict, *, requires: str | None = None) -> bool  # #3 hook
    async def close(self, code: int, reason: str) -> None                      # #4 hook
```

**Rejected:** dicts keyed by websocket inside the server (keeps a 400-line god-class; P2's
`ConnState` would land there too).

**Per-user vocabulary (later, not designed):** `Identity` gains `user`;
`recognize(..., vocab=handle)` selects a per-user `UserDictionary`/`HotwordManager`/
`PostProcessor`; the engine stays shared; `learn_correction` writes to `session.vocab`.

## 2. `max_connections`
- **Semantics:** concurrent authenticated sessions across all listeners (P4's plaintext + TLS
  listeners share one registry).
- **Admission:** auth → capacity check → register, with no `await` between check and register
  (atomic on the loop). Auth first so an unauthenticated peer can't probe occupancy, 4001 keeps
  priority, and #4 knows the role before the capacity decision.
- **Default 8, validated 1–64.** Idle sessions are free; a Wi-Fi blip leaves a half-open
  connection holding a slot ~20–40 s (websockets ping 20 s + 20 s timeout) while the same device
  reconnects, so one device can briefly need 2 slots. Worst case ~5.5 MB/session (2000-frame
  queue ≈ 3.8 MB + 25 s buffer 1.6 MB).
- **When full:** close **4000, reason `server_full`** (same code). Old clients behave exactly as
  today (`busy`, 8 s cap, no storm; each refusal = one handshake + hmac + close). New clients
  read `close_reason` and say "connection limit reached" instead of "another client is
  connected".
- **Rejected:** HTTP 503 from `process_request` (old clients treat it as `connect_failed`, back
  off to 32 s, wrong UI); evict-oldest (with a shared key two live clients evict each other every
  8 s — a slow storm).
- **Migration:** release note + startup INFO when the value is 1 ("max_connections=1: a second
  device will be refused (4000)"). **Open for Owner:** put `max_connections` in the **live** tier
  (affects new connections only; lowering never kicks anyone)?

## 3. GPU-queue fairness
**Recommend:** keep the single FIFO engine thread and make "≤1 engine job in flight per session"
an explicit invariant by routing `learn_correction` through the session's ordered event queue
(like pause/resume). FIFO then equals round-robin; worst wait = (N−1) × longest job (≈1–2 s
behind a 25 s utterance on medium.en fp16; ≈0.4 s typical). Ping is answered directly in the
receive loop, never behind the engine. Backpressure stays per session (`MAX_QUEUED_FRAMES=2000`
≈ 60 s); rate-limit the queue-full warning to once per episode (today ~33 lines/s). Add
queue-wait timing to `_run_engine` (DEBUG; WARNING if > 2 s; tagged with `sid`). Side effect:
`correction_learned` arrives in wire order (clients ignore it today).

**Rejected:** an explicit per-session scheduler (no gain with ≤1 in flight); CTranslate2
`num_workers>1` (concurrent decode needs dictionary locking + VRAM; revisit for real multi-user).

## 4. Legacy VAD-segmentation mode
**Recommend: one VAD per session, created lazily** on the session's first legacy frame, on the
engine thread. `VoiceActivityDetector.clone()` = `copy.deepcopy` of the loaded TorchScript model
+ `reset()` (~2 MB, ms; no second `torch.hub.load`); fallback = fresh `load()` from the hub cache.
Utterance-mode sessions never create one. The shared VAD becomes trim-only (stateless across
calls: resets before and after; engine thread only). Disconnect just drops the session's VAD —
the shared `vad.reset()` goes away. API: `PipelineRunner.new_stream_vad()`,
`process(audio, vad=None)` (`None` → `self.vad`, desktop path unchanged).

**Rejected:** allow only one legacy session — a legacy client looks like an idle new client
until its first frame, so enforcing means closing an already-`ready` session mid-dictation; it
shows `busy`, reconnects, `ready` resets its backoff, and it's kicked again next time it speaks
→ flapping + lost dictation. Also rejected: saving/restoring Silero's hidden state around each
call (couples to Silero internals).

## 5. Per-session pause, max-utterance, ping, logging
pause/resume: per-session flag, wire-ordered, semantics unchanged. Max-utterance: per-session
buffer; the limit is read from the live settings snapshot at check time (not cached in
`__init__`) — needed by #3. A pipeline exception closes only that session (1011). Logging: `sid`
= per-process counter (`s1`, `s2`…); a `LoggerAdapter` prefixes `[s3 10.0.0.5:51234]` (+ device
name after #4); INFO on open/close with occupancy `(2/8)`; close line adds duration, mode,
utterance count, close code. Transcript text stays DEBUG-only.

## 6. Hooks (interfaces only)
**#3 live settings / model reload.** `WebSocketServer.apply_settings(new: Config) ->
SettingsReport` is the single entry point (SIGHUP, local admin socket, … — #3 decides); it
classifies changes into the three tiers.
- *Live:* swap a new frozen settings snapshot and submit `pipeline.apply_live(cfg)` as an
  engine-thread job (lands between transcriptions): trim VAD, each session's legacy VAD,
  post-processor thresholds, hotword cap.
- *Model reload:* submit `pipeline.reload_engine(engine_cfg)` to the same executor — the FIFO
  queue drains naturally (in-flight jobs finish, later ones wait); sessions aren't paused and
  keep buffering (60 s cap). Prefetch/download the model *off* the executor first so the blocked
  window is only the load (seconds). Load new before freeing old; roll back on failure (16 GB
  VRAM allows it).
- *Restart-only:* reported as "pending restart", never applied live.
- *Client notice:* `registry.broadcast(msg, requires="server_status")` → `Session.notify` sends
  only if `server_status` was negotiated via P2 `hello`. Reserved message:
  `server_status {state: "reloading"|"ready"|"reload_failed", detail?}`. Old clients just see one
  slow transcript.

**#4 per-device keys.** New `server/auth.py`: `Identity(device_id, name, role)` (frozen) and an
`Authenticator` protocol `async authenticate(ws) -> Identity | None`. #2 ships
`SharedKeyAuthenticator` (today's hmac; maps the shared key to
`Identity("shared", "shared key", "dictate")` — no admin ops exist yet, so nothing changes).
Identity attaches to the Session at creation and is immutable; the capacity check receives it
(#4 can reserve an admin slot). Revocation: `registry.close_where(lambda s:
s.identity.device_id == d, 4001, "revoked")` (4001 already stops retries). bcrypt (~100–300 ms)
must run in a small dedicated auth pool, never on the loop or engine executor; use a key-id
prefix token so each attempt costs one verify. Open for #4: keys are restart-only per Owner, but
per-device revocation likely needs to be live. Voiceprint's `active_profile` can later key off
`identity`.

## 7. Protocol-visible changes
No version bump (additive). `ready` and its features unchanged.
1. Close 4000 now carries reason `server_full` (code unchanged; old clients read only the code).
   Add `CLOSE_REASON_SERVER_FULL` to `protocol.py` when P1 lands.
2. A 2nd+ connection is admitted (behaviour change, not schema).
3. `correction_learned` follows wire order.

Reserved, not built: `server_status` message/feature (#3); 4001 reason `revoked` (#4). Update
`protocol-and-client-commands.md`: message table, and the threat-table row "takes the 4000 slot"
→ "takes up to `max_connections` slots".

## File-by-file
- **NEW** `server/session.py` — `Session` + log adapter.
- **NEW** `server/auth.py` — `Identity`, `Authenticator`, `SharedKeyAuthenticator` (`_authorized`
  moves here).
- **EDIT** `server/websocket_server.py` — registry, admission, 4000 `server_full`, queue-wait
  timing in `_run_engine`, remove the shared-VAD reset, small `close_where` / `broadcast`.
- **EDIT** `server/pipeline_runner.py` — `new_stream_vad()`, `process(audio, vad=None)`.
- **EDIT** `audio/vad.py` — `clone()`.
- **EDIT** `config.py` — default 8, range 1–64; `tests/test_config_validation.py`.
- **EDIT** `client/websocket_client.py` — pass `close_reason` into `_handle_close_code`; status
  stays `busy`. **EDIT** `client/app.py` — reason-specific busy text. (Pure Python, all 3 OSes.)
- **EDIT** `docs/USER_MANUAL.md` (server config, ~line 417), `ideas/protocol-and-client-commands.md`.
- `engine/base.py` untouched (stays sync). No macro changes.

## Test plan
Doubles: `FakeConfig.server.max_connections`; `FakePipeline` gains `process(audio, vad=None)` and
`new_stream_vad()` (counting fake VAD) and records each call as `(marker, len)` — each client
streams a constant PCM value (A = 1000, B = 2000), so routing and mixing are checked from the
audio content itself.

**Unit** (`tests/test_server_session.py`, `tests/test_utterance.py`): `clone()` independence
(speech fed to clone A leaves B's and the source's buffer + RNN state untouched);
`process(audio, vad=X)` uses X, `vad=None` uses `self.vad`; admission N+1 simultaneous → exactly
N; `SharedKeyAuthenticator` right key → Identity, wrong/junk header → None (no exception);
config default 8, 0 and 65 rejected.

**E2E** (`tests/test_server_client_e2e.py`):
1. `two_clients_routed_no_cross_talk` — interleaved start/frames/end on raw sockets; each gets
   only its own ids; every transcribed buffer is pure-A or pure-B with the exact sample count.
2. `cap_refuses_4000_server_full` — cap 2: 3rd gets 4000/`server_full`, first two still
   dictate; after one leaves, a 3rd `WebSocketClient` gets in within ~12 s.
3. `full_server_old_client_backs_off` — ≤4 attempts in 10 s, status `busy`, client still running.
4. `legacy_sessions_get_independent_vads` — two legacy clients → two distinct VADs; an
   utterance-mode client creates none.
5. `legacy_and_utterance_coexist` — A uses only `process()`, B only `process_utterance()`.
6. `disconnect_mid_utterance_isolated` — A drops mid-utterance; B still gets exactly one
   transcript with its full sample count; A's audio is never transcribed; no other session's VAD
   is reset (spy).
7. `pause_and_valve_are_per_session` — A pauses / hits the max-length valve; B unaffected.
8. `engine_interleaves_sessions` — 0.3 s pipeline; A sends 3 utterances back-to-back, B sends one
   during A1 → call order A1, B1, A2, A3.
9. `ping_not_blocked_by_other_sessions` — 1 s pipeline, A finalizing; B sends `learn_correction`
   then `ping` → pong < 0.2 s, `correction_learned` after.
10. `session_logs_carry_sid` (caplog).

All existing e2e tests and the `test_client_websocket.py` busy/auth tests must pass unchanged; at
cap 1 behaviour equals today's apart from the reason string.

## Risks
- **Config pins:** existing installs keep their saved `max_connections` (dev WSL: 1; production:
  2) — needs a one-line edit (or #3's app). Production at 2 is tight given the half-open-slot
  effect; suggest 4–8.
- **Shared vocabulary:** right for one user; leaks corrections/names between people the day a
  second person connects — per-user vocab must precede multi-user use.
- **Leaked shared key** can now hold N slots instead of 1 — TLS (P4) + #4 revocation mitigate.
- **Silero clone:** confirm TorchScript `deepcopy` on the pinned torch (fallback: second `load()`).
- **Head-of-line:** a 25 s utterance delays others ~1–2 s — acceptable for one user; measured by
  the queue-wait log.
- **#3 reload:** a model download on the executor would overflow every session's 60 s buffer —
  prefetch off the executor.
