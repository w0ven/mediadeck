# Progress Ledger

Newest entries first. Every working session appends one entry.

## 2026-12-13 — optional periodic streaming ceiling

- `--periodic-cap MIN_BPS MAX_BPS SECONDS` adds a per-account ceiling in bytes per second across both pools. Each time window has its own sample, including for ongoing transfers. Reconnects do not reroll it. A stricter signed rate still wins. Omit the option for the original behavior.
- Validate rollover, reconnection, isolation and lower limits with the relay tests. Next: verify node configuration at rollout.

## 2026-12-13 — reversible group bulletin and request intake controls

- Set `MEDIADECK_PAUSE_GROUP_POSTS=1` to silence proactive group bulletins while keeping private and in-chat replies. Set `MEDIADECK_PAUSE_REQUESTS=1` for history and cancellation only; stale submission buttons do not post a reply. Unset either switch and restart to restore that feature.
- Tested transport filters, scheduled posts, stale drafts, request quotas, Mini App history and cancellation. No schema migration. Next: verify the selected flags after deployment.

## 2026-11-20 — raise TCP listen backlog on streaming gateway and loopback agent HTTP servers

- Python's standard `ThreadingHTTPServer` defaults to `request_queue_size = 5` (`listen(fd, 5)`),
  which dropped SYN packets under concurrent multi-Range player startup bursts (SenPlayer, Hills,
  Infuse) on `:8339` (`deploy/gateway/gateway.py`) and `:9820` (`agent/stream_rate_proxy.py`),
  surfacing in nginx as `upstream timed out (110: Connection timed out) while reading upstream`.
- Raised `request_queue_size = 256` with `daemon_threads = True` and `allow_reuse_address = True`
  across `RateServer`, `GatewayServer`, `ProbeServer` (`agent/loadprobe.py`), and `MeterServer`
  (`agent/meterd.py`).

## 2026-11-20 — stop infinite request-outbox retries on deleted Telegram cards and bound operational SQLite tables

- `RequestBotMixin._rq_refresh` previously left deleted or blocked Telegram card rows in
  `request_cards` / `request_notices` and returned `ok=False`, while `RequestService.delivery_result`
  requeued failed outbox rows every 60 seconds with no retry ceiling—causing resolved tickets with a
  user-deleted message to re-edit surviving cards and hit Telegram every minute indefinitely (~40,000
  attempts on production).
- `_rq_refresh` now retires dead `request_cards` and `request_notices` entries when Telegram reports
  a permanent target error (`message to edit not found`, `message_id_invalid`, `chat not found`,
  `bot was blocked`, `user is deactivated`), while preserving retries on transient transport/5xx/429
  errors; `RequestService` adds exponential backoff (`60s` up to `3600s`) and caps automatic outbox
  retries at `MAX_OUTBOX_ATTEMPTS = 20` (`state='failed'`), with manual `retry_notifications`
  resetting both `pending` and `failed` jobs.
- `StatsService.prune` and `GroupMembership.prune_cache` now bound operational SQLite tables on the
  daily retention cycle: closed and abandoned inactive `watch_playbacks` older than 14 days,
  `plugin_runs` older than 14 days beyond the newest 100 runs per plugin, `meta`
  `telegram.membership:%:event:%` deduplication markers older than 14 days, settled
  `activity_watch_intervals` older than 90 days, expired `request_inputs`, and `PRAGMA optimize`.

## 2026-11-20 — accept minimal player progress reports without IsPaused and handle truncated Emby runtime probes

- Minimal Emby clients (such as Flow Android TV) post `/Sessions/Playing/Progress` with
  `ItemId`, `PlayMethod`, `PlaySessionId`, `MediaSourceId`, and `PositionTicks` while omitting
  both `PlaybackRate` and `IsPaused`. Previously `UsageSampler._progress` treated an omitted
  `IsPaused` key identically to an invalid pause state (`pause_unknown`), suppressing viewing
  credit continuously while overriding polling snapshots.
- `UsageSampler._progress` now treats an omitted `IsPaused` key on an authenticated, upstream-
  accepted progress report as unpaused unless `EventName` is `pause`/`paused`, while still
  rejecting explicit `IsPaused: true`, `IsPaused: null`, non-boolean values, and stalled
  positions (`stalled_or_rewound`), and keeping `/Sessions` polling strict.
- When Emby stores a truncated probe duration (e.g. `15s` for a full episode) and the player
  reports the real container `RunTimeTicks` in progress payloads, `_progress` now uses the
  larger positive runtime for the `position <= runtime` bound so normal playback is not rejected
  as `progress_invalid` while never shrinking valid server durations or accepting positions
  beyond the reported runtime.
- Updated and expanded unit tests in `backend/tests/test_progress_watch.py` covering minimal
  payloads without `IsPaused`, pause-event and stall blocking, invalid `IsPaused` rejection,
  and truncated-probe `RunTimeTicks` handling.

## 2026-11-14 — return 503 on upstream Emby timeouts and 5xx during playback admission

- `LiveEmby.verify_token`, `LiveEmby.verify_session_token`, and `LiveEmby.verify_item_access`
  previously caught `httpx.TimeoutException` and `httpx.RequestError` (or treated `>= 500`
  responses as non-200) and returned `None`/`False`, causing `/api/playback/admit`,
  `/api/playback/info`, and `/api/playback/manifest` to emit `401`/`403` during Emby SQLite queue
  stalls instead of signaling transient upstream unavailability.
- Updated `LiveEmby` verification helpers to raise `UpstreamError` with scrubbed static messages on
  transport timeouts, request errors, invalid JSON, and `>= 500` responses so FastAPI's global
  `UpstreamError` handler returns `503`, while preserving fail-closed `401`/`403` for invalid
  credentials, missing item access, and `4xx` responses.
- Wrapped `emby.verify_token` inside `_resolve_playback_auth` so fallback token verification errors
  surface as `503` rather than uncaught `500`, and aligned `deploy/gateway/gateway.py` `PlaybackInfo`
  verification to map `401 -> 401`, `403/404 -> 403`, and upstream timeouts/`5xx` to `503`.

## 2026-11-14 — preserve redeem-card and explicit expiry terms under activity levels

- Legacy databases whose `standard` group retained `billing_mode="traffic"` had explicit
  registration/edit `expires_at` values cleared to `None` inside `MemberService.upsert`, after
  which `LevelService.enroll_new` overwrote the empty term with `now + 30d` (turning 999-day cards
  into 30-day accounts and expanding <30-day trial/lottery credentials to 30 days).
- Added `LevelService.effective_group` / `MemberService.effective_group` so non-whitelist groups
  are treated consistently as timed (`billing_mode="time"`) across `MemberService.upsert`,
  `member_ops.group_preview`, and Telegram group-change confirmation when activity levels are
  enabled.
- Updated `LevelService.enroll_new` to insert `activity_members` before projecting effective member
  expiry and to preserve any positive future `expires_at_effective` (`> now`), falling back to
  `now + 30d` only when no future term was set.

## 2026-11-13 — metadata-only PlaybackInfo binding and over-limit notice stream

- Players with detail-page preloading (such as Rex and Hills) automatically call
  `POST /Items/{id}/PlaybackInfo?IsPlayback=true` when opening a title's details without starting
  video playback, previously occupying a pending concurrency seat or triggering concurrency
  refusals and notices while another device was watching.
- `StreamAdmission.issue_info` and `playback_admit` now treat `PlaybackInfo` as metadata-only
  identity binding (`watch_playbacks`) without creating or mutating `stream_leases` or evaluating
  concurrency caps, moving seat reservation and concurrency enforcement exclusively to actual
  video/audio stream entrances (`/Videos/...`, `/Audio/...`).
- Added optional over-limit notice media fallback (`MEDIADECK_CONCURRENCY_NOTICE_URL` for 302
  direct streams across MediaDeck and `deploy/gateway/gateway.py`, plus
  `MEDIADECK_CONCURRENCY_NOTICE_HLS_DIR` and `/api/playback/manifest` for HLS playlists) when
  concurrency enforcement uses the non-destructive `pause` action, while suppressing lifecycle
  reports (`Started`/`Progress`/`Stopped`) from notice-only plays so the active viewer's resume
  position and `NowPlayingItem` state are never overwritten.

## 2026-11-12 — merge same-(device name, player) active records per member

- Players such as SenPlayer, Infuse, Forward and Rex generate a fresh `ReportedDeviceId` per added
  server card (e.g. primary + backup line) or app reinstall without revoking the previous Emby
  token, producing duplicate active rows for the same physical device and player.
- `MemberDevices` now merges active entries sharing the same trimmed `(name, app)` within one
  account (excluding empty or generic unknown device names) into a single logical device for display
  and device-cap counting, while revoking all underlying `DeviceId` rows together on manual removal
  or over-cap auto-logout.
- Added unit tests in `test_device_caps.py` verifying merged listing, cap preservation for dual
  lines, grouped manual removal, grouped over-cap eviction and non-merging of unknown labels.

## 2026-11-12 — filter and prune inactive Emby ghost device records

- Emby's `GET /emby/Devices` keeps returning `Devices2` rows whose `Tokens_2` entries were marked
  `IsActive=0` on client sign-out or password reset, inflating member device counts and showing
  duplicate entries when a reinstalled player registers a fresh `ReportedDeviceId`.
- `LiveEmby.device_token_state` reads `users.db` and `authentication.db` (`Tokens_2`) read-only
  when `MEDIADECK_EMBY_IDENTITY_DATA_DIR` is configured, mapping active (`IsActive=1`) personal
  tokens to their exact user GUIDs and identifying fully inactive member device IDs while never
  marking API-key (`UserId IS NULL`) or shared-active devices as dead.
- `MemberDevices` now counts and lists only active token bindings when local auth state is
  configured, sweeps fully inactive member ghost rows within the per-cycle `enforce` budget without
  recording false `device.auto_logout` audits, and immediately invalidates and prunes inactive rows
  after member or admin password changes.

## 2026-11-05 — automatic default user avatar on Emby account creation

- Third-party Emby players display the signed-in user's Primary image (`/emby/Users/{id}/Images/Primary`)
  as the server icon on the library card when Emby has no server-wide icon endpoint.
- `LiveEmby.create_user` now uploads an optional default avatar (`MEDIADECK_DEFAULT_USER_AVATAR_PATH`,
  or `<data_dir>/default-user-avatar.png` when present) as the new user's Primary image immediately
  after `/emby/Users/New` succeeds. Avatar upload errors are non-fatal so account creation never fails
  if an image write is rejected.
- Added unit test in `test_audit_core_adapters.py` verifying base64 Primary image upload on user
  creation.

## 2026-11-05 — accept form-urlencoded, text/plain JSON and query login payloads

- Emby Web's `apiclient.js` posts `Username=...&Pw=...` with `Content-Type:
  application/x-www-form-urlencoded; charset=UTF-8` (or `text/plain` JSON when `reqformat=json` is
  set), and clients such as Yamby send credentials in query parameters with an empty body.
  `restricted_emby_login` previously called `request.json()` unconditionally, returning `400 invalid
  authentication body` before reaching Emby or the administrator exemption check.
- `parse_login_payload` now decodes JSON, `application/x-www-form-urlencoded`, `text/plain` JSON
  and query-string credentials into the canonical Emby login fields while still rejecting empty or
  malformed bodies with `400`.
- New tests in `test_restrictions.py` cover `application/x-www-form-urlencoded`, `text/plain` JSON,
  query-parameter login and malformed bodies.

## 2026-10-31 — accepted progress is judged by its recent run, slow intervals credit played content

- Measured against Emby's own history (PlayDuration minus PauseDuration; PlayDuration includes
  pauses), the panel credited 92% of 615 hours of comparable plays. About 13.6 hours were
  buffering and correctly uncredited; 34 hours were watching the proof rejected. Most of it came
  from judging each report interval alone against the reported rate with a 2-second tolerance:
  clients that report PlaybackRate=1 while playing 1.1x–2x or switching speeds, whole-second
  positions, report arrival jitter above 2 seconds, and stalling playback where an interval that
  advanced 5 of 10 seconds credited nothing.
- An accepted progress interval outside the single-interval tolerance is now judged with its
  run (the last up to three advancing intervals of the same play, device and rate):
  slower than the reported rate credits only the content actually played; faster credits the
  elapsed time once the run already holds an earlier interval (previously three mutually
  consistent intervals). A single interval beyond 4x stays a seek. Pause, explicit seek, stall,
  rewind, gaps over 60 seconds, rate changes and restarts still break the run. Credit never
  exceeds elapsed time and nothing is backfilled. Poll snapshots keep the strict rate check.
- New tests replay intervals captured from production (1x/2x switching, ~1.15x with whole-second
  positions, 1x with 3.5-second arrival jitter): the previous code credited 64%, 60% and 50% of
  the elapsed time; the new code credits 99.5%, 96% and 91%. Half-speed stalling credits the 50%
  that played instead of nothing. 891 focused tests pass; lint passes.

## 2026-10-31 — a same-id restart reopens its viewing binding

- A member watching a short drama in EplayerX was credited about one minute for a 33-minute
  play. The client reported Stopped and, five seconds later, Started again with the same
  PlaySessionId. A poll in between saw the session idle and replaced its cached state, so
  Started no longer matched it and the binding closed by Stop stayed closed. Every later
  progress report was rejected as `session_unresolved`; the poll fallback, which keeps its
  strict rate check, credited nothing at 1.25x because the client still reported rate 1.
- An accepted Started report now reopens the closed binding for the same user, device, item
  and PlaySessionId (and SessionId when given) without depending on the cached session.
  Superseded plays (a newer issuance on the session) and Stop-only placeholders
  (`issued_at=0`) stay closed. Credit still requires progress proofs; nothing is backfilled.
- New tests replay the incident (Stop, idle poll, same-id Started, 1.25x progress with rate 1)
  and cover the superseded and Stop-only cases; the replay fails on the previous code. 562
  focused tests pass; lint passes.

## 2026-10-30 — anonymous group admins act as themselves; request arrivals announced in the group

- An anonymous admin's message carries only their custom title (`author_signature`). The Bot
  now reads the group's administrator list (cached 10 seconds) and, when exactly one anonymous
  admin holds that title (or exactly one untitled anonymous admin when there is no title),
  handles the message as that admin's own account. Every group command and game therefore
  works as if sent from the real account. Ambiguous titles keep the existing refusal, which now
  says to set a distinct title. Replies to an anonymous admin are never unmasked, so nobody can
  expose an anonymous admin by replying to them; confirmation buttons still require the real
  account's click.
- `request_library_watch` gains a `group_chat_id` field. When set, each arrival stage
  (partial, then complete) also queues one durable `announce` outbox job: a TMDB poster with
  the title, request scope, the requester's Telegram nickname mention (never the Emby account
  name), the stage and a short overview. A missing poster falls back to text; the job key
  `announce:{rid}:{stage}` prevents repeats.
- New tests cover a unique-title admin, an untitled admin, ambiguous titles, channels and reply
  targets, an anonymous admin's `/转账` confirmed only by the real account, queueing per stage
  only when configured, the plugin field, the poster bulletin and the text fallback. 429
  focused tests pass; lint passes.

## 2026-10-30 — gentler concurrency enforcement for device switches

- Review of recent over-limit cases: continuing to the next episode on the same session is
  admitted as the same play, but switching devices often overlaps the old play by tens of
  seconds, and a seat reserved by PlaybackInfo (including details pages) blocked other
  devices for two minutes. Non-punished refusals left no record, so individual complaints
  could not be traced.
- Unstarted seats now expire after 45 seconds (PlaybackInfo to first media request is ~13s
  at p90). Each over-limit refusal logs one structured line with the live sessions and held
  seats (session, device, client, paused/observed, age), without credentials.
- Punishable over-limit attempts are still refused at once, but the sanction and notices
  wait a 75-second grace and use a fresh proof: if an original occupant stops or the
  refused session gets admitted meanwhile, nothing is recorded. One check per session.
- Group notices mention the member through their Telegram display name, and concurrency
  notices explain the cap and how to resume. Private notices are unchanged apart from the
  explanation.
- New tests cover a switch within the grace, a sustained overlap sanctioned once, and the
  mention; the immediate-sanction test runs with a zero grace. 755 focused tests pass; lint
  passes.

## 2026-10-30 — admission keeps a running play resolvable after another item's PlaybackInfo

- After v0.58.6, restriction 503s on duplicate-device sessions fell from 6.1% to 1.3% of
  issuances. The remainder were concurrency-admission `session-unresolved` bursts: while one
  item was playing, the same session requested PlaybackInfo for another item (details page
  or prefetch), which rebinds that session's lease to the newer PlaySessionId. Media requests
  for the running play then lost their lease binding and fell back to DeviceId, which is
  ambiguous when Emby keeps two logins for the device; playback stalled until the client
  re-requested PlaybackInfo. Emby itself kept the play on the bound session.
- When the lease no longer holds the play, admission now uses the same user's issuance record
  for that PlaySessionId and DeviceId. Device-less requests and other devices are unchanged.
- The new regression fails before the change and passes after it; a different-device request
  stays unresolved. 719 focused admission/restriction/playback/watch tests pass; lint passes.

## 2026-10-29 — bound play resolves same-device sessions in playback restrictions

- Production 503 "playback client identity unavailable" bursts (hundreds per day, about 88%
  from one app family) came from Emby keeping two logins for one DeviceId with different
  client names. PlaybackInfo carries the client profile and binds its PlaySessionId to one
  session, but media requests carry only DeviceId and PlaySessionId, so the web-play and
  session-client checks matched both sessions and refused; players then retried endlessly.
- When no SessionId is supplied, both checks now use Deck's own user-scoped issuance binding
  (current lease, then the watch-playback record) before falling back to DeviceId matching.
  Unbound ambiguous sessions still fail closed, and a binding to a web session is still
  refused and sanctioned as before. Concurrency admission is unchanged.
- New regressions reproduce the 503 before the change (with and without the client filter);
  7 new and 664 focused restriction/admission/playback tests pass; lint passes.

## 2026-10-29 — earlier, bounded playback prewarm with tail metadata

- Trigger on Emby PlaybackInfo HTTP request lines immediately, without same-thread
  IsPlayback pairing; ignore responses and tolerate zero-width characters. Keep local
  read-only library lookup, API fallback/backoff and the deduplicated 302 safety net.
  Document measured 62% start coverage, 1/2/5/13-second lead percentiles and 62% POST
  conversion rather than promising that speculative warming always beats the client.
- Make disk low water, per-worker expansion reservation and rolling admission budget
  configurable (defaults unchanged). Check the least-free configured cache filesystem,
  falling back to existing parents; disk blocking logs now report transitions and at
  most one summary per minute. Concurrent reservation follows the per-worker budget.
- Read up to 2 MiB at EOF after the 32 MiB head, without overlapping reads, and report
  tail timing. All media filesystem probes and reads remain in the killable worker.
- Add isolated synthetic-log, SQLite, disk-pressure and real child-worker tests:
  53 new tests pass; with adjacent dispatch/admission/URL regressions, 91 pass.
  `ruff check app tests` and `ruff check tools/prewarm_head.py` pass.
- Next: review and deploy with a low-water floor below rclone's normal free-space
  target and budgets calibrated to its read-ahead, including tail seeks. No open questions.
- Follow-up (v0.58.5): a production replay showed that Emby logs query-less requests as
  `…/PlaybackInfo. Source Ip: …`, which the request pattern missed (3 of 237 lines, all
  from clients that send no query string). Accept a trailing period; a regression case
  fails before the fix and the 54 prewarm tests pass after it.

## 2026-10-26 — v0.58.1: bigger 象棋 and 五子棋 boards

- Inside Telegram a phone leaves about 390×700, and v0.58.0 sized the board to the height
  left by four chrome rows, so it shrank to roughly 70–85% of the width. Board tables now
  keep one header row (back, title, stake/game number, connection, sound, rules, leave),
  slimmer player bars that also say whose turn it is and 被将军, and one row of actions. The
  frame and margins are thinner and pieces and stones slightly larger; the board takes at
  least 94% of the width at 390×700 and 90% at 360×640, which the browser tests now assert.

## 2026-10-26 — v0.58.0: 象棋 and 五子棋 in the game center

- Two-player board tables on the shared game-center layer: six tiers each (practice with
  robots and 100 beans; 10/50/200/500/2000-point stakes, winner takes both, draws and
  aborted openings refund, no rake), colours random then alternating, chess clocks with a
  per-move limit and loss on time, a 120-second step allowance while offline, resignation,
  draw offers with a three-move cooldown, and undo on practice tables. Specs in
  `GAME-CENTER.md` §9, contract in `GAME-CENTER-API.md` "棋类".
- 象棋 rules are a pure engine (`xiangqi_engine.py`) whose perft counts match Pikafish to
  depth 4 on ten positions; it decides checkmate, stalemate, perpetual check, repetition,
  the no-capture limit and insufficient material. 五子棋 is 15×15 freestyle.
- Practice robots call Pikafish and Rapfi as optional, privilege-dropped subprocesses; both
  engines share a global cap of two processes, and a 1.5-second table budget falls back to a
  local legal move. Releases, checksums and the Pikafish weights licence are recorded in
  `OPERATIONS-ENV.md`; binaries and weights stay out of the repository.
- Board UI: a rosewood 象棋 board and a kaya 五子棋 board in gold frames, sized to the
  height left between both player bars and the dock; the board flips for black; tap a piece
  for its legal targets, or preview a stone and confirm it; last move, check, and the
  winning five are marked; clocks run per side. The result sits above the dock so the final
  position stays visible. Board games use two-player start messages.
- End-to-end browser tests drive real 象棋, 五子棋 and practice tables through the shipped UI.

## 2026-10-26 — v0.57.1: version the game center's script and stylesheet

- The Mini App page now stamps `games.js` and `games.css` with the release commit like the
  other scripts and styles. `/app/assets` is cached at the edge for four hours, so after
  v0.57.0 members kept the v0.55.0 game UI. A test now covers every cached script/style.

## 2026-10-26 — v0.57.0: game center polish (VIP room, table effects, sound, offline seats)

- Game pages share a VIP-room scene in both themes: an AI-generated purple-and-gold lounge
  backdrop, tier-coloured felts (teal, emerald, sapphire, amethyst, crimson, rose) inside a
  gold-trimmed leather rail, gold avatar frames, glass toolbars, and purple-glass sheets.
- Actions are visible to everyone: bubbles for look, call, raise, all-in, fold, compare and
  check, derived from consecutive snapshots, with chips flying to the pot and cards dealt in.
  A finished hand stays on the felt for about three seconds (winner, crown, per-seat nets,
  shown cards) before the 炸金花 result sheet; reduced-motion users get the sheet at once.
  The previous hand's sheet no longer reopens on every update of the next hand.
- Optional sound: CC0 effects and a looping jazz track (`game-assets/audio`, see its
  `SOURCES.md`), music only at a table and paused in the background, both switchable.
- Seats show members' Telegram avatars through the existing signed avatar proxy.
- Waiting seats whose member has had no table connection for three minutes are released as
  if they had left, so abandoned tables close instead of lingering in the lobby; the waiting
  centre shows the idle-close countdown. Playing hands keep the auto-play rules.
- Members no longer receive revealed decks (they let anyone rebuild folded hands); the deck
  proof moved to the administrator endpoint `GET /api/game-center/hand`. The member UI has no
  verification entry.
- `start_status` gives each game an authoritative start/pause reason; waiting hints now say
  whether seats, readiness or the host are missing. Heads-up transitions no longer charge the
  same big blind twice; host succession happens as soon as a seated host asks to leave.
  Repeated snapshots no longer write bean rows, settled hands and unchanged recruitment cards
  are not rewritten, and frozen-point lookups use a partial index.

## 2026-10-26 — v0.55.0: Mini App game center (炸金花 and Texas hold'em)

- New 「游戏」 tab in the member Mini App: lobby, six tiers per game (practice with
  labelled robots and daily beans, then 新手/普通/高手/大师/至尊), tables, rules and
  deck verification (SHA256 commitment revealed after each hand). Specs in
  `GAME-CENTER.md`, member API and SSE contract in `GAME-CENTER-API.md`.
- 炸金花: 2–5 players, per-hand cap frozen at the start and refunded at settlement
  (至尊 freezes all available points), look at any time, private comparisons, all-in
  showdown, ten-round limit, optional 235 rule.
- Texas hold'em: pure no-limit engine (`holdem_engine.py`, exhaustive hand-rank and
  10,000-hand property tests), 6-max tables, buy-in 20–100 BB, top-ups, side pots,
  continuous dealing and sit-out. Hands settle as same-table escrow transfers; the
  member ledger only shows buy-in, top-up and cash-out.
- The host can start once the minimum players are ready; a full, all-ready table
  starts by itself. Auto-play (manual toggle, or entered on a turn timeout) plays a
  conservative, documented strategy and sits the member out after the configured
  number of hands so idle seats cannot keep losing points.
- Deadlines persist in SQLite and resume after restarts. Opponents' cards never
  reach other viewers over HTTP or SSE. Opening a table can post one recruitment card
  to a configured group, edited in place and deleted when play starts.
- Default-off Deck plugin `game_center` (switches, tiers, timeouts, auto-play limits,
  broadcast group, statistics, cash queries) and a 「🎮 游戏中心」 entry in `/玩法`.
  Members still seated cannot self-delete or be expiry-deleted; renewal shortfall
  reminders mention points frozen at a table.
- Artwork in `static/miniapp/game-assets/` is AI-generated (see `SOURCES.md`).
- Full suite: 5612 passed, 79 skipped. `test_audit_web_browser.py::test_member_override_raw_success_and_other_draft`
  is intermittently flaky on v0.53.3 as well (about 1 in 5 runs) and is unrelated.

## 2026-10-25 — v0.53.3: /kk profile section in groups too

- `/kk` is mostly read in groups, so the group card now carries the same profile
  section as private chats (TG, registration channel, inviter/invitees, request quota,
  last active, raw login IDs). Only the operator note stays private: groups show
  「📝 有备注，私聊 /kk 查看」 instead of its text.
- The 「📋 资料 · 私聊」 button is gone; `/start manage_<id>` links on older cards still
  resolve for current administrators only.

## 2026-10-25 — v0.53.2: sectioned member cards, one-layer /kk

- Group account card (`/me` in groups) heads with the member's Telegram nickname as a
  mention (fallback: account name) and groups rights, viewing, and points/growth/
  renewal into separate Telegram blockquote sections.
- `/kk` shows the whole account on one card: ban state, rights with device groups,
  viewing, points/growth/renewal/auto-renew; private chats add a profile section (TG,
  registration channel, inviter/invitees, request quota, last active, raw login IDs,
  note). In groups the profile section is left out, the nickname does not ping, and a
  「资料 · 私聊」 deep link replaces it.
- `/kk` buttons are one layer (renew, points, group; disable/enable, delete; refresh,
  close). 更多管理, 管理入口 and the usage/profile sub-pages are gone; their callbacks
  on older cards return to the card and cancel any hidden confirmation.
- Card rendering lives in `app/modules/bot_member_card.py`; `_account_card` now only
  renders the private member view. Tests' Telegram HTML checker accepts `blockquote`.

## 2026-10-25 — lottery operations and rule visibility (backend, unreleased)

- Anti-multi-account explanation moved out of public `rules` into the
  administrator-only `admin_rules`; public rules end with a generic fairness
  statement (also after the fee terms of paid launch notices). The unreleased
  device-trait experiment was removed; association stays same trusted IP /
  same browser id as in v0.50.0.
- New: winner DMs, live entry count on the launch notice, copy activity,
  delete draft / cancel with idempotent refunds, member-home ongoing list,
  participation thresholds (level / points balance / 30-day watch hours),
  reminder ~1h before the deadline, silent pin/unpin. All new Telegram writes
  keep the notice recovery semantics (no automatic resend of unknown results).
- Additive migration only: `lottery_dms`, `lottery_ops`, `lotteries.cancelled_at`.
- Next: frontend (separate branch) consumes the new endpoints/fields listed in
  docs/LOTTERY.md; real-group acceptance by an administrator.

## 2026-10-24 — v0.48.8: operations hardening (disconnects, login throttle, audit retention, restarts)

- A player that resets its HTTP/2 stream while a lifecycle report is still
  uploading no longer surfaces as "Exception in ASGI application": the body read
  raised `ClientDisconnect`, which now ends the request with one path-only log
  line. Nothing partial is forwarded to Emby or observed.
- Failed Emby password logins are throttled per address+account (6 failures in
  10 min → 10 min) and per address (30 in 10 min → 15 min). Only upstream
  401/403 counts; successful logins are never counted and clear their pair; no
  account-wide lock; state is in memory and expires by itself. The nginx login
  locations now pass the peer address, replacing any client-supplied value.
- `device.*` audit rows are kept 90 days and purged daily in small batches.
  Every other audit action is kept.
- `deploy/watchdog/`: a hang watchdog that restarts the Deck only after
  repeated unanswered health probes (skips maintenance, inactive units, pending
  jobs, startup grace; hourly limit), and a socket-activation example so the
  listening socket survives restarts and requests queue instead of being refused.

## 2026-10-23 — v0.48.7: PK names players by nickname

- PK cards mention both players by their Telegram nickname (tg://user link), like
  the other games, instead of `@username`.
- `/pkrank` and `/pkme` show nicknames as plain text, matching the points board;
  listing members still never pings them.

## 2026-10-23 — v0.48.6: /pk uses Telegram dice; PK records and streak board

- Accepting a duel now reserves the opponent's stake and moves to `rolling`; the Bot
  sends one Telegram 🎲 per player as replies to the card and the returned value
  decides. Equal faces roll again, up to 3 rounds, then a draw refunds both.
  Settlement still happens once in the ledger transaction that records the deciding die.
- A die Telegram certainly did not send is retried with backoff; an unconfirmed
  throw (lost ACK, restart mid-send) voids the duel and refunds both, never a public
  re-roll. Rolling duels stuck for 10 minutes are voided the same way.
- `/pkrank` (连胜中 + 胜场榜) and `/pkme` (wins/losses/draws, streak, best, net points);
  the result card shows 🔥 N 连胜. Board names show the current @username without
  pinging (word joiner after @); only the card mentions the two players.

## 2026-10-23 — v0.48.5: /pk dice duel between two members

- New points plugin `pk` (off by default). In an authorized group, reply to a member
  with `/pk` or `/pk 100`, or `/pk @someone 100` (a text mention also works); the
  number is the stake, no number is a friendly match. The card mentions both; only
  the challenged member can accept, either side can decline/withdraw.
- Accepting settles in one ledger transaction: re-check both members, reserve the
  opponent's stake, roll three dice each (server-side `secrets`, like 牛牛), pay the
  winner both stakes through a zero-sum pool, refund both on a tie. No fee, no stake
  cap beyond balance, no daily cap; one pending duel per member. Declines, withdrawals,
  timeouts (`wait_seconds`, default 120) and disabling refund the challenger.
- Card uses the shared durable publication (one card, edited in place to the result).
- Forum topic openers are not treated as reply targets.

## 2026-10-22 — v0.48.4: invite registrations name the inviter in the group

- The registration receipt posted to the group now adds "🤝 邀请人：@inviter" (a
  Telegram mention) when the account was created with a member's invite code.
  The inviter is resolved in the registration transaction and stored with the
  receipt, so delivery keeps its once-only and no-resend-after-restart rules.
  Falls back to the display name, then the TG id; no line when the inviter has no
  Telegram binding; admin and redeem registrations are unchanged.
- Full suite 4920 passed, 79 optional skips; ruff clean.

## 2026-10-22 — v0.48.3: Mini App returns to the glow look; full level identity on plaques

- The operator prefers the v0.48.0 look (background glows, blue-purple gradient
  buttons, glow shadows, frosted cards, shimmering titles); it is restored as the
  base, keeping the later fixes (growth meter, podium ranks, long-name tags,
  sticky rank bar, readable disabled buttons, poster placeholder).
- Plaques show the level identity "name + emblem + title" as the Bot does; the
  emblem sits outside the shimmer and text-default emoji get U+FE0F. Higher tiers
  add halo, glowing edge, sweep and breathing glow; Lv8 is the largest.
- Growth meter reads like the Bot (growth / next threshold) and also shows for
  whitelist members, whose level still follows growth. Light theme gets a deeper
  hero and dark gem bases for plaques and level tags.
- Title sync status no longer nests parentheses.

## 2026-10-22 — v0.48.2: Mini App polish from live-data review

- Rendering v0.48.1 against real accounts (whitelist member, long names, long
  leaderboard) surfaced leftovers; fixed with Gemini 4: solid growth bar, no bar
  for whitelist, no sheen band or gradient on high-tier plaques (only Lv7/Lv8 keep
  a small mark), solid podium avatars, inset list separators, a sticky "my rank"
  bar that no longer lets rows show through, level tags that survive long names,
  number/unit hierarchy in watch-time stats, and no duplicate whitelist card.

## 2026-10-22 — v0.48.1: Mini App visual redesign

- Redesigned with Gemini 4 (gemini-4-argon) as designer, over three rounds of
  screenshot review: native grouped surfaces following Telegram theme variables,
  no gradient buttons, glow, frosted cards, emoji icons or shimmer text.
- Lucide outline icon sprite replaces emoji (ICONS.md carries the ISC notice).
- Growth progress: the cramped ring becomes a shared `growthMeter()` bar used on
  the home and level pages (gap to next level, percent, stage).
- Name plaques keep four tiers without animation and gain a light-theme variant;
  podium shows rank numbers; disabled controls share one readable style; posters
  without art show a neutral placeholder; request detail drops the empty backdrop.
- Browser test now also checks a 360px light layout with a long name and captures
  settled frames (reduced motion).

## 2026-10-22 — v0.48.0: Mini App avatars, signed-in devices and caps, password change

- Mini App shows real Telegram avatars (own, rankings, invite tree) through a signed,
  cached thumbnail proxy; initials remain the fallback.
- Members see signed-in devices as Emby keeps them and can remove their own (revokes
  that client's login only; verified against an isolated Emby 4.9). Member-facing Bot
  views drop the confusing device-group statistic; operator views keep it.
- Per-level signed-in device caps (level config `max_devices`, default Lv1–Lv8 3–10,
  whitelist 10, operators uncapped); a 2-minute sweep under the enforcement switch signs
  out the least recently used devices beyond the cap (10-minute grace, 40 per sweep).
- Recommended players per platform are configurable in Deck and shown on the device page.
- Password change in the Mini App reuses the Bot's reset steps (unlock, panel session
  invalidation, audit); random passwords are generated client-side.
- Full suite 4911 passed, 79 optional skips; ruff clean.

## 2026-10-22 — v0.47.0: member Mini App, invite accountability, Deck/Bot UX, green suite

- Member Mini App (`/app`, `/api/app/*`, docs/MINIAPP.md): Telegram-signed identity;
  renewals, auto-renew, shop, cards, titles, requests and invite codes reuse the Bot's
  services, intents and idempotency keys. Bot entry button only in private chats and
  only when an HTTPS address is configured.
- Invite accountability: admin or rule deletions open a case for the direct inviter
  (group card and Deck); one level only; inviters see two levels of invitees.
- Deck interaction layer: grouped navigation, typed feedback, named/graded
  confirmations, route-backed list state, member drawer extension points, drafts.
- Bot copy and menus tidied (account card, levels, renewals, bag, help).
- Skip Emby policy writes when nothing changes (stalls under bulk enforcement).
- Operator tools read host layout from the environment (docs/OPERATIONS-ENV.md);
  fixtures and placeholders no longer carry real identifiers.
- Tests: 202 stale failures from the byte-accounting retirement resolved (118 removed
  as retired-only, 79 rewritten to post-retirement behaviour, 5 stale copy); no
  product defects found. Full suite 4906 passed, 79 optional skips; ruff clean.
- Open: bulk `reset-traffic` still answers 200 with per-member failures while the
  single-member endpoint answers 410; harmless (no writes) but inconsistent.

## 2026-10-21 — Preserve final deployed Bot UX in integration PR #159

- Include the final deployed independent check-in entry, account renewal controls,
  whitelist presentation and compact member/admin views. Runtime Bot sources match
  that final changeset exactly; playback admission repair sources remain unchanged.
- Resolve the check-in test overlap to the final deployed version. Format one new
  test import and align five legacy Telegram tests with the already deployed menu
  and ranking labels; retain exact action sets and all behavioral safety assertions.
- Final local full-suite coverage: 4862 passed, 79 optional-runtime skips,
  2 subtests, across disjoint batches and the corrected Telegram-file rerun
  (105 passed). Five stale display/menu assertions initially failed and were
  corrected without runtime changes; none are waived. Ruff/mock startup passed.
- Continue the existing PR #159 with final-head CI; publish under an unused tag.
  Existing tags and prior validation records remain intact. Live rollout follows
  backend -> gateway -> nginx, with all local deployment edits preserved.

## 2026-10-21 — Integrate deployed Bot copy with playback admission repair

- Preserve the deployed member Bot copy and its safety-contract tests alongside
  the playback admission repair from PR #158; no runtime source changes beyond
  these two existing changesets. Keep existing release tags immutable.
- Align three legacy check-in display assertions with the deployed icon labels:
  check exact streak-bonus and item-drop lines separately, retaining reward,
  balance, inventory and frozen-history checks. No business rule changes.
- New integration baseline: 4845 passed, 79 optional-runtime skips, 2 subtests
  across disjoint full-suite batches plus the updated test-file rerun. The first
  batch exposed 12 stale display assertions; all 22 cases in that file passed
  after the test-only correction. No failed test is waived.
- Next: new PR/CI and a unique release tag, followed by the documented staged
  rollout and bounded live validation. Preserve both existing features and local
  deployment edits; never replace the running Bot work with the repair alone.

## 2026-10-21 — Isolate playback admission latency and remove duplicate gates

- Serialize admission, metadata issuance, lifecycle binding and violation proof
  per authenticated user rather than across all users; retain same-user atomicity,
  failure/cancellation cleanup and progress network I/O outside the lock.
- Make each stream issuer own complete admission: forwarded streams use Deck;
  gateway-issued cloud/local streams call the same Deck gate before issuing.
  Preserve caller identity, raw URI, GET/HEAD/Range and strict whitelist URI checks.
- Coordinate only the direct-issuer nginx gates; preserve HLS, lifecycle and
  capability-specific boundaries. No trusted client bypass header or auth cache.
- Add deterministic concurrency and real loopback nginx/gateway/Deck regressions.
  Full local validation in three disjoint batches: 4832 passed, 79 skipped,
  2 subtests passed; Ruff, independent gateway tests (7 + 23), diff checks and
  isolated mock startup passed. Optional runtime skips remain explicit; required
  PR CI and authorized live validation are separate release gates.
- Document backend -> gateway -> nginx rollout and gate-first, worker-drained
  rollback. Next: PR/CI/release, then separately authorized staged deployment
  and bounded live validation. No unresolved implementation decision.

## 2026-10-21 — Correct member activity UX to Bot-only

- Remove the unshipped member Web pages, one-time codes/session module, member
  HTTP endpoints and token-table declaration. No database DROP is executed.
  Retain admin-only level configuration, migration, deletion preview and recovery.
- Add a compact private Bot account card and a clear level/renewal navigation
  button. Preserve existing functions, worn titles, whitelist display and
  detailed rights/history. Chinese commands use the same flows.
- Renewal always previews price, old/estimated new expiry and blockers first.
  Owner-bound five-minute intents are persisted; confirmation rechecks binding
  revision, configuration, funds and eligibility atomically. Repeat/lost-response
  confirmation uses the same result, including after service reconstruction.
- Auto-renew requires an explanatory opt-in confirmation; disable is explicit.
  Reject other actors and group callbacks. Expired members can still view/renew;
  manual suspension remains. Normal check-in replies offer a warned luck button,
  and terminal luck state hides both actions on newly opened bags.
- Validation: full suite 4712 passed, 79 skipped, 2 subtests passed; skips retain
  the same optional Caddy/FFmpeg/public-beacon reasons. Bot update/callback and
  admin browser/API regressions pass, including member-route 404/admin-auth 401.
  Related 138-test UTC run passed. Ruff and diff checks pass.
- Next: controller integration review; no unresolved product decisions. No
  production access/change, live TG calls, deletion, push, release or deployment.

## 2026-10-21 — Integrate watch activity levels and renewable membership

- Add verified-only silent rewards, independent growth ledgers, durable proof
  outbox/day watermarks and atomic retry-safe settlement. Apply the approved
  daily caps, seven natural levels and manually/migration-granted exclusive Lv8.
- Integrate level bases before personal/card overrides, monthly request quotas,
  one-time activation, qualified thirty-day renewal and opt-in auto-renewal.
  Preserve whitelist sales/exemptions, existing inventory, balances and manual blocks.
- Add normal/luck check-in final rewards with weighted positive outcomes,
  one-way replacement, spendable-balance recovery protection and single drops.
  Connect actual Bot commands/buttons; member access is Bot-only (corrected above),
  while the Web remains administrator-only.
- Replace the groups main view with levels/whitelist rights and an explicitly
  collapsed legacy maintenance area; use distinct icons, two-character identities,
  classical titles and explicit Beijing-time expiry/deletion displays.
- Implement compare-and-apply migration preview: dated legacy samples only before
  the verification cutover, strict classification thresholds, free uniform thirty-day
  initial terms, no historical rewards, no silent shortening of special terms.
- Add disabled-by-default expiry deletion using persistent renewal exclusion,
  unsettled-fund/proof guards, immediate remote administrator checks, retained
  ledgers and recoverable remote uncertainty. Exempt managed levels from old
  inactivity cleanup. Document migration, switch sequencing and rollback limits in
  `docs/ACTIVITY_LEVELS.md`; update `docs/ROADMAP.md` to final decisions.
- Initial validation: full suite 4679 passed, 79 skipped, 2 subtests passed. Skips
  are existing Caddy/FFmpeg requirements and the opt-in public beacon test.
  Superseded member-Web coverage is removed in the Bot-only correction above;
  administrator Chromium configuration/migration coverage is retained.
  New lifecycle tests also run under UTC with a non-Beijing browser timezone.
  Ruff, JavaScript syntax, diff checks and isolated uvicorn mock startup pass.
- Next: controller integration review, then separately authorized PR/CI/release
  and deployment. No open product decisions. No production reads/migration,
  real deductions/deletion/messages, pushes, release tags or service restarts.

## 2026-10-19 — Align daily check-in with verified viewing

- Count every existing verified viewing interval toward the Beijing-day
  check-in gate, including accepted progress without a reported playback rate.
  Keep unknown speed unknown and leave playback proof and traffic billing intact.
- Regress the 590/600-second admission boundary, duplicate check-ins, existing
  history and Beijing-midnight clipping for nullable rates. Assert that paused,
  stalled, seeking, rewound and disconnected reports retain the same exclusions.
- Focused regressions, full local tests, lint and isolated mock startup pass.
  Publish through the official PR/CI/tag flow before deployment; do not
  auto-check-in or alter balances.

## 2026-10-18 — Account-aggregate streaming speed (release candidate)

- Preserve decimal 15/35 MB/s standard/whitelist baselines and additive
  bandwidth-card or personal increases; signed effective rates share a single
  node-local budget across direct-video Ranges and reader pools.
- Relay verified direct-stream GET/HEAD and Range bytes through one loopback
  scheduler; retain signature checks, concurrent-play protection and billing.
- Isolate this change from unrelated local edits; focused and isolated nginx
  signature/metering tests pass. The combined CI crossed Beijing midnight,
  exposing a test fixture that expected 600 seconds of today's viewing before
  00:10. Pin only the isolated check-in fixtures to midday and rerun CI before
  a tagged live cutover.

## 2026-10-18 — Reconcile live playback admission hotfix

- Isolate the existing live admission optimization from the uncommitted deployment
  checkout: concurrent owner and item verification, preserving whitelist and
  fail-closed semantics. Test-only admin defaults are synthetic.
- Focused tests and lint pass in a separate worktree. Submit as a separate PR
  before reconciling the live node and publishing aggregate stream limits.

## 2026-10-18 — Playback-bound elapsed viewing without invented speed

- Count fresh, authenticated and accepted progress by elapsed time when the
  client omits playback speed; retain unknown speed as NULL rather than using
  the server's default. Frozen, paused, stopped, seeking and disconnected
  intervals do not backfill time, and explicit speeds keep their strict proof.
- Persist user/session/device/item/play bindings at PlaybackInfo issuance,
  independently of concurrency seats. Preserve fresh report identity over
  cached poll metadata, close superseded plays and persist Stop tombstones.
- Preserve every historical viewing row and total in a transactional nullable
  rate migration. Keep traffic accounting and speed-verified reward eligibility
  unchanged; do not reconstruct missing history.
- Add source-faithful missing-speed replay, all-view consistency, lease loss,
  identity rejection, stop/replacement races, frozen/delayed reports, restart,
  actual HTTP lifecycle and legacy-schema preservation regressions.
- Focused regression and lint pass. Publish through PR/CI and an official tag;
  production acceptance separately checks migration and natural live reports.

## 2026-10-12 — private account password change and self deletion

- Restore reachable password-change and account-deletion buttons on private
  account cards without changing group cards or their cleanup behavior.
- Reuse password choices and confirmation, remove private password inputs on a
  best-effort basis, and clear login lockout fields through a full-policy merge.
  Report password-change/unlock partial failures without retaining plaintext.
- Require an irreversible-loss warning and a short-lived, one-shot deletion
  confirmation bound to the actor, account, binding revision and card. Recheck
  ownership and non-admin policy before deleting through existing member logic.
- Preserve media files, inviter accounts, ledger, orders and game history; do
  not introduce balance transfers or destructive settlement cleanup.
- Cover the protected deletion operation in both live and mock adapters.
- Local full suite: 3,837 passed, 56 environment-dependent skips and two
  subtests passed; full lint and isolated mock startup health passed. Updated
  the prior compact-menu assertions to include the newly requested button.
- Integrate the newer dice release without rewriting its history. Refuse
  self-deletion while the member has unsettled dice bets; atomically record a
  deletion-in-progress marker with the same SQLite write boundary used by bet
  confirmation. New bets are refused during remote deletion I/O. Normal exit
  releases the marker; process interruption fails closed for operator review.
  Do not change settlement, refunds or historical balances.
- Integrated account/Bot/dice regressions: 483 passed, one optional live-beacon
  check skipped; full lint passed. The prior full local suite remains recorded
  above, and updated PR CI is the final integration gate.
- Formal CI and tagged deployment remain publication gates; no real account
  deletion or password change is used for acceptance.

## 2026-10-11 — preserve the retired online-short integration baseline

- Record the existing backend removal of the retired online-short catalogue,
  capability route and ancillary lease bindings so later tagged deployments do
  not restore the obsolete integration.
- Preserve ordinary PlaybackInfo forwarding and shared admission; replace tests
  of the removed feature with retirement and normal-playback regressions.
- Leave the separately operated gateway unchanged and outside this commit.
- Relevant retirement/admission/native-URL regressions: 48 passed; lint passed.
  Complete local suite: 3,732 passed, 56 environment-dependent skips and two
  subtests passed. The initial 300-second run was incomplete; the subsequent
  complete run finished with no failures. Isolated mock startup returned healthy.
  Formal CI remains the merge gate; no production deployment in this step.

## 2026-10-10 — red-packet result nickname labels

- Correct packet-only public result labels: use the captured Telegram display name,
  not a preferred @handle, as the stable Telegram-ID mention label in both the
  complete recipient list and the best-luck line. Reuse public-name cleaning,
  bounded 40-character ellipsis, HTML escaping and neutral missing-name fallback.
- Keep complete-list splitting, claim order, amounts, exact-envelope unpin,
  independent receipts, frozen snapshots and durable send acknowledgements unchanged.
  Do not touch niuniu, account logins, money, dispatch or historical messages.
- Direct and relevant regressions: 71 passed, including actual random-packet handlers,
  fifteen public nicknames/best luck, 200 long-name segments and frozen sent/unknown
  legacy handle payloads across restart without receipt or money replay.
- Exercise every one of 182 test files in bounded batches. An unchanged network-
  namespace timing check and browser socket/UI timing failures pass in isolated
  reruns; preserve those failures in local evidence rather than modifying tests.
  Formal full CI remains the publication gate. No production claims or group tests.

## 2026-10-10 — preserve relative direct URLs for next-episode playback

- Correct the previous credential-carrying patch's direct-URL shape regression:
  API-prefix consumers concatenate relative media paths, so turning them into
  absolute HTTPS text produces a nonexistent prefixed route. Keep relative direct
  paths relative while retaining only the authenticated caller's credential.
- Preserve existing absolute URL routing, HLS capabilities, mobile bypass, public
  artwork boundaries, personal admission, concurrency and metering policies.
- Reproduce the original failure with actual metadata handlers, a one-seat limit,
  two complete short Matroska streams, signed redirects and a native decoder:
  an already-issued first episode fully decodes 45 frames and stops; the next
  receives 404 and zero frames before correction. Both fully decode 45 frames
  after correction, with Stop/next binding and stale-Stop isolation unchanged.
- Relevant preserved-overlay regressions: 355 passed plus 29 verified-watch and
  metering tests. Full local collection in five bounded file-level shards:
  3,724 passed, 56 environment-dependent skips and two subtests passed; lint passes.
  Next: formal release and bounded isolated validation of real direct resources.

## 2026-10-10 — readable niuniu reports and exact old-card cleanup

- Use the captured public nickname, escaped and linked to a stable Telegram ID,
  in the result caption; keep the same bounded name in the picture. Split banker
  and player sections with clear signed net points, neutral draws and refunds.
- Make new result pictures compact dark-green/gold reports without redundant rule
  subtitles. Keep intermediate cards and all money/game probabilities unchanged.
- After a new result is confirmed sent, persist and perform deletion of only that
  round's original card. Remove its buttons while waiting, without an end-placeholder.
  Failed or unknown result sends keep the original card. Independent bounded delete
  retries never resend the result or repeat money; expired delete ACKs resume the
  same target. Empty migration defaults never enroll historical cards for deletion.
- Direct real-handler tests cover send-before-delete, exact target/one successful
  deletion, failures, lost delete ACK/restart, historical migration, nickname/HTML
  escaping, picture-name width, caption limits, net points, draws and refunds.
- Full local lint, all 180 test files (3,727 passed, 56 existing Caddy-dependent
  skips, two subtests) and mock startup health pass. No production game or real-person
  Telegram tests; no historical batch cleanup and no notification-sound guarantee.

## 2026-10-10 — public media artwork and native playback URL compatibility

- Preserve Emby's public artwork semantics only for exact read-only Items media
  image types after the trusted-entry gate. User portraits, metadata, downloads,
  subtitles and playback still require the existing personal admission.
- Carry only the already authenticated caller's existing credential in restricted
  PlaybackInfo media URLs for native URL-only fetches. Reject conflicting upstream
  credentials and operator keys; retain source routing, capabilities and policy.
- Verify public-artwork boundaries and actual PlaybackInfo-to-native admission;
  isolated HTTP redirects and signed-node media decode 45 frames after correction
  versus zero frames without the caller credential. This is a reproduced protocol
  compatibility defect, not a claim about a proprietary client's only root cause.
- Relevant regression passes on both repository and preserved deployment-overlay
  source (347 tests each). Full local validation in five bounded file-level shards:
  3,698 passed, 56 environment-dependent skips and two subtests passed; repository
  lint and actual isolated mock startup/health pass. Next: formal release and
  isolated production validation.

## 2026-10-10 — complete game mentions and independent final results

- Close the original niuniu card without action buttons or repeated final details;
  send one independent result picture with every participant linked by Telegram ID.
  Display a verified Telegram username when available, otherwise the public nickname.
- Red-packet receipts mention all recipients, not only the first ten; oversized
  lists use persisted per-part acknowledgements. Keep exact-envelope unpin and
  no public balances. Never backfill historical results or replay money operations.
- Register new niuniu result snapshots in the settlement/refund transaction. Preserve
  sent records, distinguish known retry from unknown, and never blindly resend unknown.
- Defer game-card transport and command-menu synchronization outside the chat lock;
  keep per-game ordering, revision gates, authorization and menu cache. Render only
  immutable pictures off-loop with two slots and thread-local cached fonts.
- Real-handler isolated tests cover delayed uploads, final-card ordering, complete
  identities, insufficient-funds alerts, bounded work, restart/ACK loss, unchanged
  ledgers and original-command cleanup. With a synthetic 400 ms upload, the second
  ACK changes from 511 ms in the serial-wait control to 1.54 ms after deferral;
  local picture rendering median is 207 ms with 16 ms maximum heartbeat gap.
- Full local test collection: 3,538 passed plus two subtests; 56 existing Caddy tests
  skip where Caddy is unavailable. Lint and mock startup health pass. These are
  isolated measurements, not production latency or real-person notification tests;
  a mention does not guarantee audible notification or bypass mute settings.

## 2026-10-10 — keep last playback focused on elapsed time

- Show only elapsed time since verified playback in the last-playback column.
  Keep no-record and unavailable values honest; remove the attached observation,
  score, candidate and formula block. Separate filters and backend policy stay intact.
- Reproduce the unwanted extra row content in real Chromium, then verify the
  time-only cell across all activity states, filtering, paging and live refresh.
- Keep the retired metering warning absent. Root lint, JS syntax and 25 focused
  member, activity, ordering and browser regression tests pass.

## 2026-10-10 — keep the retired collection warning out of member rows

- Remove the member-list copy of the collection/recovery warning already retired
  from Bot replies. Preserve unknown values, zero, measured bytes and no-records copy.
- Keep all backend coverage, collection, node switches, quota and sanction behavior
  unchanged. This patch changes one static UI renderer only.
- Reproduce the old warning in real Chromium first; verify eight coverage/value
  combinations and 27 focused member/activity/route browser regressions after removal.

## 2026-10-10 — playback-line ordering and verified member activity

- Add pointer/touch and keyboard ordering to the playback-line editor. Keep unsaved
  edits, notes, whitelist restrictions, explicit saves and the Bot's persisted order.
- Replace the member list's access-time display/sort with verified playback time.
  Compute a read-only score from recency, active days and watch hours over 30 days;
  incomplete observation and unavailable sources never become inactivity evidence.
- Add composable inactivity/observation filters before pagination. This is an
  operator reference only: no new disable/delete, billing or punishment behavior.
- Verify desktop/touch/keyboard browser interactions, API/Bot ordering, strict
  playback evidence, interval boundaries, failures and event-loop responsiveness.
  Full local regression found one outdated fixture, then its correction and all
  new behaviors passed the focused 65-test regression; root Ruff and syntax pass.
- Release through PR/CI/tag. No schema or dependency changes; panel/Bot restart only.

## 2026-10-10 — shared scratch card and fixed-collateral banker rooms

- Add one shared nine-cell activity with owner-bound fee confirmation, independent
  system reward ledger, immutable configuration, deadline and future-only slots.
  Keep probabilities in the operator configuration, not chat or buttons.
- New Niuniu creators freeze exactly four stakes; each of up to four guests
  compares only with the banker for one stake. Release unused collateral, reject
  voluntary leaving, keep system cancellation refunds and legacy rule snapshots.
- Start new Niuniu rooms as images and edit their original media/caption/buttons;
  retain old text cards without a second result image. Red packets keep their
  explicit independent result/unpin exception.
- Persist only trusted current recognized group-command IDs after responses;
  private/ordinary/forwarded/reply-target messages are not cleanup targets.
  Deletion failure never repeats or blocks financial business.
- Verify isolated handlers, native transport, concurrent SQLite writers, money,
  failure/recovery and renderers; local full lint/tests and CI gate every release.
  No production gambling or group test probes.

## 2026-10-07 — complete Bot interaction simplification and visible request outcomes

- Deliver all six interaction changes: minimal request cards with linked titles,
  select/confirm/result flows, collapsed list/search filters, six-entry home with
  merged account/usage, primary/more administrator actions, and compact navigation.
  Retire Bot conversation and low-frequency correction/refund/retry capabilities;
  keep Web tools, stored history and audit records unchanged.
- Put pending/processed status above the title, include authoritative processor
  and time, and remove terminal action buttons. Refresh other staff cards and
  open workbenches; edit legacy shared messages only when their IDs are persisted.
  No new claiming/downloading workflow, group broadcast or historical message scan.
- Make asynchronous result receipts equally visible while preserving each event's
  state/reason snapshot. Link existing outbox payloads to their existing event IDs;
  do not infer missing actors or change delivery deduplication/ledger semantics.
- Preserve explicit release for local-only or remote-only account disabling,
  unknown-state safety, remaining entitlement restrictions, actor/target/message/
  topic/nonce checks, destructive confirmations and existing group-query cleanup.
- Validation: final full backend 2540 passed, 56 environment-dependent skips,
  2 subtests passed; full Ruff and diff checks passed. Source-rendered fixtures
  cover 39 views, and real handler/SQLite tests cover staff visibility, stale cards,
  independent-connection races, retired inputs, formatting and account capability
  preservation. No live requests, messages or account actions used for testing.
- Panel/Bot-only rollout; no Web, ingress, gateway, download, measurement, billing
  or sanction policy changes. Unrecorded old Telegram messages cannot be repainted.

## 2026-10-07 — concise Bot replies and temporary group-message cleanup

- Reproduced the missing `/usage` trigger deletion before the fix. Successful
  temporary group queries now delete their command and expire their reply after
  60 seconds. Refresh renews that message's timer; topic/actor/message isolation
  and generation checks prevent stale timers from deleting newer cards.
- Preserve private-chat behavior, failed-send commands, administrator target and
  confirmation cards, scheduled broadcasts and sanction notices. Cleanup failures
  remain quiet and cannot overwrite business delivery/error state. No history sweep.
- Simplify account, usage, help, onboarding, password, rebinding, points, request,
  notification and ranking templates. Use short mobile-friendly sections; remove
  historical-verification and implementation explanations while retaining real
  uncertainty, actionable errors and explicit destructive confirmations.
- Format bandwidth and whole-hour durations for readability without changing
  measurements. Missing values remain unavailable, not zero or unlimited. Correct
  rules to describe simultaneous-play limits rather than a device-count cap.
- Validation: final full backend suite 2478 passed, 56 environment-dependent skips,
  2 subtests passed; Ruff and diff checks passed. Synthetic source-rendered reply
  fixtures cover HTML escaping, message length, narrow lines and key confirmations.
  Tests did not send or delete real Telegram messages. No Web, metering, enforcement,
  ingress or gateway behavior changed; rollout only updates the panel/Bot service.

## 2026-10-06 — today's verified rankings and separate Bot commands

- Add `/today` for user viewing time and `/today 影片` for independent movie/series
  charts, from Beijing midnight to a single request snapshot; retain `/rank` as
  yesterday and the legacy `/rank 7` weekly command. Help and chat command scopes
  describe both entry points. Remove period-switching buttons; keep the pager,
  close and existing non-period navigation.
- Today's poster, caption and pages reuse one verified interval snapshot, show
  its Beijing cutoff and omit full-day rank movement. Snapshot expiry asks for a
  fresh command; image-upload/text fallback retains the actual pager message id.
- Reuse the existing strict sampling ledger without changing collection, schema,
  historical data or scheduled completed-day defaults. Tests cover midnight and
  cutoff clipping, user/title agreement, pause/resume/seek, group/private command
  routing, invalid arguments, poster formatting, text/photo paging and failures.
- Validation: full Ruff and backend regression passed (2422 tests, 56
  environment-dependent skips, 2 subtests). No open design questions; publication
  and the bounded panel-only deployment require operator confirmation.

## 2026-10-06 — verified normal viewing time

- Replace wall-clock-only watch increments with fresh, advancing playback
  evidence; exclude pause/resume baselines, stale/zero/missing progress, seeking,
  buffering and restart/outage gaps. Playback rate converts content distance to
  elapsed viewing time. Byte accounting and concurrent-stream policy are unchanged.
- Give personal summaries, daily history, live/completed recent viewing, user
  rankings and movie/series charts one verified interval ledger with exact window
  clipping, replay deduplication and durable lifetime totals.
- Preserve old records without guessing repairs. Web/Bot show historical
  unverified totals separately; only post-upgrade verified time enters cumulative
  normal viewing and rankings. Describe conservative limitations in WATCH_TIME.md.
- Validation: full backend suite 2400 passed, 56 environment-dependent skips,
  2 subtests passed; full Ruff passed. Added 20 evidence/transition/migration
  regression cases and updated old fixtures for the intentional strict cutover.
- Next: standard PR/tag release and bounded panel deployment; no open decisions.

## 2026-10-05 — administrator manual account disable / release (local verification)

- Proved the old automatic-enforcement-off defect before editing: status became
  suspended locally while Emby stayed enabled and remote_ok was null. This is a
  code regression, not a claim that the deployed enforcement switch was off.
- Added visible, explicit disable/release buttons and confirmation in Web member
  overview and administrator /kk cards (group/private). Show local suspension,
  independent Emby disable state and remaining entitlement/policy restrictions.
  Bot keeps owner/reviewer/target/message/topic binding and one-use confirmations,
  with execution-time permission checks; Web retains stale-context/draft guards.
- Unified manual, legacy status/bulk and Emby disable/enable policy paths. Manual
  changes ignore the automatic switch, patch only IsDisabled, clear suspension
  without renewal/quota reset and serialize with sanctions/reconcile. Pending,
  expiry, measured exhaustion, original group/roles and other policy remain in
  force. Protect administrators/self and fail closed on unknown remote identity.
- Reused restriction events/notices with distinct administrator-manual receipts,
  durable request identity and per-recipient delivery results. Successful retries
  and no-ops do not repeat notifications; new real violations can sanction again
  after release. Unconfirmed manual intent cannot use generic reconcile retry.
- Validation: targeted 110 passed plus 2 Chromium subtests; full backend suite
  2380 passed, 56 environment-dependent skips and 2 subtests passed (194.21s).
  Full ruff and git diff --check passed. Updated older tests only for intentional
  protected-admin/new explicit-action contracts and fresh identity/readback.
- Updated docs/ACCESS_RESTRICTIONS.md with APIs, receipts and Emby transaction/
  transport limitations. Validation uses isolated accounts and notification
  transports, not real-user penalties or live broadcasts. This release needs
  only the panel/Bot service update; no nginx or gateway changes.

## 2026-10-03 — verified access restrictions and configurable sanctions

- Added independent concurrency, Web-login and Web-playback sanction settings
  with pause/refusal, disable and non-cascading delete actions. Emby and Deck
  administrators are protected; whitelist accounts retain their own limits.
- Web login is checked only after caller-password authentication and a matching
  server session. Browser UA, failed passwords and page visits cannot sanction
  accounts. Login metadata routes are included in the versioned nginx template.
- Fixed replacement-play observation, unique bound-play Stopped resolution,
  shared-key duplicate-device ambiguity and HEAD metadata compatibility.
  Unproven/pending overflow is refused without punishment; fresh proof cancels
  when the original play exits or account authority/limits change.
- Unified the ordered polling fallback with verified sanctions. Persisted
  incident/recipient receipts survive deletion and restart, with bounded retries
  and no blind replay after uncertain outcomes. The access page exposes config,
  real action results and separate group/private delivery status.
- Validation: full suite 2309 passed, 56 environment-dependent skips; ruff and
  diff checks passed, with real local nginx transport tests and desktop/mobile
  Chromium interactions. Existing rate/routing tests now carry explicit device
  evidence instead of relying on token-only seat inference; their rate and
  signature assertions remain unchanged. No real members were used for penalties.
- Operational limits and deployment instructions: `docs/ACCESS_RESTRICTIONS.md`.

## 2026-10-03 — current-inventory metering coverage

- Current measurement health follows the enabled node inventory on every read;
  retained reports from removed or disabled nodes no longer produce ghost
  missing-node warnings. Re-enabling or adding a node immediately restores
  freshness/never-reported checks without a process restart.
- An explicitly empty inventory no longer falls back to historical reporters.
  Standalone callers without an inventory provider retain reporter discovery.
- Historical measured bytes, credits, watermarks and per-node totals are retained;
  missing current measurements remain unavailable rather than becoming zero.
- Removed the generic incomplete-data line from Bot quota views while retaining
  unavailable/no-records distinctions and unchanged amount formatting.
- Added regression coverage for dynamic inventory changes, API wiring, retained
  ledger data, unknown values and private/public Bot quota rendering.

## 2026-10-03 — bounded per-recipient viewing-report delivery

- Viewing reports persist recipient snapshots, acknowledgements, safe failure
  reasons and retry schedules. Successful recipients never re-enter the same
  batch, including after restart, configuration edits or new registrations.
- Temporary failures use 5/15/60-minute backoff (four attempts maximum); Telegram
  retry-after pauses the batch. Blocked/deleted/unreachable accounts stop automatic
  retry, and uncertain network outcomes require operator review instead of a
  possibly duplicate photo-to-text fallback. Pending work closes after 24 hours.
- The automation card shows partial success and recipient receipts, supports an
  authenticated, batch-checked "retry failed only" action, and refreshes background
  results without saving or replacing form drafts. Existing legacy batches keep
  their success records and cannot be blindly retried against current members.
- Verification: full local suite passed (environment-dependent tests skipped),
  plus targeted transport, restart, cross-midnight, retry-limit and Chromium
  interaction checks. No live broadcast is needed for deployment verification.
- No playback, membership, registration, ranking or expiry-reminder policy changes.

## 2026-10-03 — movie and series charts ranked by watch time

- Movie/series daily and weekly Telegram charts now rank by exact accumulated
  watched seconds before applying each category's limit. Play counts remain
  auxiliary display data and no longer influence even equal-time ties.
- Previous-period movement uses the same duration ordering. Calendar windows,
  category isolation and deterministic title-name ties are unchanged.
- Posters and both text representations lead with recorded watch duration;
  exact seconds avoid rounded-hour drift and missing time is not fabricated.
  The existing visual theme, chart layout and ancillary counts remain intact.
- User watch-time rankings, generic popularity statistics, viewing records,
  collection logic, scheduler configuration and notification targets are unchanged.
- Validation: 2160 tests passed, 56 skipped; Ruff and diff checks passed.
  Regression cases cover frequent short starts versus sustained viewing, both
  categories and periods, exact-second ties, series aggregation, movement and
  real Bot text/poster agreement without sending notifications.
- Next / open questions: none for this change.

---

## 2026-10-02 — traceable linked-membership task results

- The existing Telegram progress card now identifies deleted accounts and the
  saved unmet-chat evidence. Failed, cancelled and detection-only outcomes are
  reported separately, with duration and explicit overflow/full-results guidance.
  Group cards do not add Telegram user identifiers or raw transport errors.
- The authenticated results page prioritizes deleted/failed/cancelled rows and
  supports outcome filters and account/Telegram-ID search. Saved legacy results
  gain derived explanations without rewriting history or repeating a scan.
- Membership requirements, administrator exemptions, final deletion rechecks,
  target scope and notification recipients are unchanged.
- Validation: 2149 tests passed, 56 skipped; Ruff and JavaScript syntax checks
  passed. Browser checks cover sorting, all result filters and search. New tests
  cover edited completion cards, failure retention, detection-only results,
  historical reports, HTML escaping, message limits and interrupted tasks.
- Next / open questions: none for this change.

---

## 2026-10-01 — compact playback lines and separate routing help

- Playback lines keep their short operator note, live playback count and node
  watermarks. A configured routing example adds a separate button; opening the
  rules and returning edits the same private card instead of sending more messages.
- Routing help uses an escaped, copyable YAML code block and reminds members to
  adapt the example to their proxy application, core and policy-group names.
  Empty settings hide the button; stale callbacks still offer a return path.
- The Bot settings form stores the example separately from the short line note.
  Partial saves retain it; validation bounds message size and rejects control
  characters. Member checks and group-chat privacy match the playback-line page.
- Validation: 2140 tests passed, 56 skipped; Ruff and JavaScript syntax checks
  passed. New cases cover navigation, escaping, access boundaries, settings
  round trips, empty rules and message limits.
- Next / open questions: none for this change.

---

## 2026-09-23 — v0.38.0 COLA EMBY charts and complete category rankings

- Movie/series daily and weekly charts, member watch-time charts and private
  viewing reports share the approved dark/gold COLA EMBY design. Headers use
  real title artwork, leaders receive larger cards, and short personal reports
  shrink to their actual lineup. Telegram names, whitelist badges, paging and
  private report delivery remain intact. Interactive menu buttons use the
  same poster paths as scheduled messages; period switches replace the card.
- The old title query selected a global Top 40 before splitting categories.
  A read-only production audit found 13 movie titles on September 22 but only
  four daily rows, and 57 movie titles during September 16–22 but only three
  weekly rows. Each category now has its own aggregation and Top 10 limit.
  Equal movie/series names stay separate; non-series types are not classified
  as series. Actual short charts are displayed without invented entries.
- Sorting remains by play count, with unique viewers displayed separately.
  Movement compares the preceding equal-length calendar chart, uses stable
  ties and one frozen clock, and remains unknown when no previous chart exists.
  Failed statistics and unavailable traffic are not rendered as empty/zero.
- Artwork has bounded concurrency and an overall deadline; missing art falls
  back locally. Rendering runs off the event loop, and the footer is bundled
  rather than fetched from an external service at delivery time.
- Validation: **2128 passed, 56 skipped, 1 deselected** in the final backend
  batch; a separate 12-case API/lifecycle batch passed and includes the omitted
  shutdown case (11 cases overlap). Ruff passed. A temporary-DB Bot canary
  validated nine images across four scheduled paths, four actual menu paths
  and a private weekly report, without real Telegram sends or production writes.

---

## 2026-09-23 — v0.37.1 Telegram card generation format choice

- The Bot's Generate Cards menu now offers visible choices for codes alone or
  codes with registration links, before the existing group/days/count input.
  `/code group days count links` uses the same output path; the three-argument
  command keeps its original plain-code behavior.
- Link requests require a ready Bot identity before minting. Format callbacks
  are tied to the current prompt, recheck administrator authority, and cannot
  mint cards. Successful generation consumes the pending input state; group
  chats remain excluded from credential generation.
- Large batches return one complete text attachment instead of oversized
  Telegram messages. Small batches include each usable link alongside its
  card. Audit entries contain counts and mode, without codes or links.
- Validation: **306** related menu, command, admin, group, card and receipt
  regressions passed; Ruff passed. An isolated Bot canary reproduced the menu
  sequence, command links, plain compatibility, stale callbacks, unavailable
  identity and a large complete attachment with a temporary DB and no network
  sends or production card writes.

---

## 2026-09-22 — v0.37.0 registration announcements and card links

- Operators can select an existing interaction group, with an optional forum
  topic, for successful registrations through admin grants, invites and cards.
  Receipts are staged in the account transaction and sent after it commits;
  failed registrations never announce success. Existing delivery deduplication,
  restart recovery and origin-group gift receipts remain supported. Public
  notices contain the account name, group and expiry, with no password or card.
- Card generation has an optional registration-link output. The same links
  can be copied separately or included in CSV exports. Each uses the existing
  Telegram start entrypoint and resolves to the issued card. An unavailable
  bot identity rejects link generation before minting any cards.
- Validation: Ruff and JavaScript syntax checks clean; backend regression
  **2096 passed, 56 skipped, 1 deselected**. A separate 12-case API/lifecycle
  batch passed, including the deselected shutdown case. Two Chromium tests
  verified settings saves, link display, copying and CSV selection, for
  **2099 distinct tests passed** across these runs.

---

## 2026-09-22 — v0.36.5 unknown activity and atomic device registration

### Done

- A missing, malformed, pre-epoch or implausibly future `LastActivityDate`
  previously fell back to the polling clock. It now produces zero (unknown):
  a newly observed identity can be registered without inventing activity, and
  invalid sessions cannot replace an existing device's trusted time or metadata.
  Registration without an explicit activity timestamp still records a real
  request at `now`.
- Device registration uses a conditional SQLite upsert and reads the blocked
  flag in the same write transaction. An older writer cannot overwrite a newer
  observation, concurrent first registrations do not conflict, and blocking
  and `first_seen_at` remain intact. The current sampler already serializes its
  own ticks; this also protects the registration method's write boundary.
- Added regressions for all invalid activity shapes, repeated polling,
  authenticated request refresh, blocked devices, and controlled interleavings
  of new/existing registration. These reproduced 14 failures before the fix.
- Validation: Ruff over `app` and `tests` passed; focused device/Telegram/admin
  suite **282 passed**, admission suite **28 passed**. Backend main batch
  **2084 passed, 56 skipped, 1 deselected**; its shutdown lifecycle case passed
  separately (**1 passed**). These were separate test invocations.

### Next

- Publish the new release without rewriting v0.36.4, then verify two completed
  production sampler rounds and the installed unknown-activity helper.
- Preserve the existing timestamp correction and device identities during
  deployment; observe real new registrations independently of the stopped
  deployment snapshot.
---

## 2026-09-22 — v0.36.4 truthful device activity and identity display

- The device registry was unique by `(user, DeviceId)`, but its sampler wrote
  polling time into every Emby Session, including idle historical logins. This
  made unrelated technical identities all appear active at the current minute
  and made valid multiple DeviceIds look like a duplicated count.
- Device activity now follows Emby's `LastActivityDate`; malformed/future data
  falls back safely, older duplicate sessions cannot move time or client
  metadata backward, and `first_seen_at` remains the panel observation time.
- Telegram now labels the count as device identities and renders client,
  version and a non-reversible six-character id marker. Raw DeviceId and IP are
  not exposed. A note explains that reinstall/reset may create a new identity;
  no unsafe merge by generic names such as AndroidTV or iPhone is attempted.
- Production dry-run found 351 current identities needing timestamp repair
  (336 lowered from false polling time, 15 raised to newer Emby activity, one
  invalid upstream timestamp skipped, no missing rows). The repair is
  transactional with a mode-600 rollback manifest.
- Validation: Ruff clean; focused membership/Telegram/admin suite **268
  passed**. Backend suite excluding its independently green shutdown-lifecycle
  case **2070 passed, 56 skipped, 1 deselected**; that lifecycle case passed
  separately, covering all **2071** tests.

---

## 2026-09-22 — v0.36.3 duplicate-device native session resolution

- A Hills Windows 1.5.3 playback incident exposed two idle Emby Sessions for
  one user and DeviceId (`Client=Hills Windows` and `Client=Hills`). Hills omits
  SessionId from PlaybackInfo, so device-only matching found two rows and
  correctly failed closed as `session-unresolved`; the media itself was valid.
- Playback requests now extract only non-secret client identity fields (client
  name, application version and device name). When DeviceId is duplicated and
  SessionId is absent, admission accepts only one exact profile match. No
  profile, no exact match, or multiple exact matches still fails closed.
- Explicit SessionId remains authoritative. Same-device sessions are never
  merged, active sessions still count independently, and stream limits,
  device blocking, PlaySessionId binding and delayed-stop protection remain in
  the existing admission path.
- Regression coverage includes both PlaybackInfo and direct-stream admission
  with the observed Hills query-carried authorization shape, unique profile
  resolution, ambiguous identical profiles, explicit SessionId precedence and
  credential exclusion. Validation: Ruff clean; targeted **35 passed**; full
  backend **2068 passed, 56 skipped**. A read-only production-snapshot canary
  changed the incident from two device candidates to exactly one
  `Hills Windows` candidate without mutating leases.

---

## 2026-09-17 — v0.36.2 isolated media readers and outage semantics

- FUSE open/stat can stall every nginx worker despite `aio threads`. Node
  provisioning now uses separate, read-only loopback HTTP readers for each
  existing pool. Signing, admission and per-user limits stay in nginx.
- Add asynchronous real-byte readiness with bounded HTTP reads and stale-sample
  rejection. New node units fail closed until representative probes are supplied;
  health and load requests never touch FUSE. Document existing-node migration.
- Return diagnostic 503 for no capable node after caller authorization, with
  no origin redirect. Export explicit no-origin-fallback proxy policy and keep
  existing authorized transcode fallback behavior where enabled.
- Validation: `ruff check app tests` passed; full pytest **2062 passed, 56 skipped**.
  Real nginx/network-namespace tests cover signed GET/HEAD/Range, both pools,
  encoded paths, tampering and health responsiveness while a reader is stopped.
  Mock-mode browser servers booted and their navigation/save tests passed.
- Repaired existing lint findings and outdated test harness assumptions about
  cookie login, asynchronous dialogs and snapshot fixtures so the full required
  validation runs cleanly. These changes do not alter authentication policy.
- Remaining operational limits: samples prove their own paths, not the entire
  library; unreachable hosts and external storage outages still need recovery.

---

## 2026-09-16 — v0.36.1 native lifecycle format compatibility

- Live acceptance caught a v0.36.0 lifecycle regression: a native client sends
  a JSON object with `Content-Type: text/plain`, which framework Body validation
  rejected before forwarding. Restored the original event path while correcting.
- Parse start/progress/stopped JSON independently of Content-Type and support
  empty query-only reports. Recognize query-carried native device/authorization
  fields without trusting caller-supplied UserId or replacing authentication.
- **113 integrated targeted tests passed**, including native-format and invalid
  token cases. No change to pending expiry, source registry caching, cloud URLs
  or actual concurrency limits. New formal patch tag; do not rewrite v0.36.0.

---

## 2026-09-16 — v0.36.0 playback lifecycle and registry reuse

- Fixed the unobserved-start lockout left by the earlier observed-idle repair:
  successful start/progress acknowledgements now mark only the matching bound
  play; ended observed plays release on a fresh idle snapshot.
- Operator-selected 120-second pending grace, persisted across restart. Legacy
  rows receive one migration grace. Actual playback/pause and unavailable
  snapshots are never expired merely by time. Cloud URLs already issued remain
  outside revocation guarantees; authentication and concurrency caps are retained.
- PlaybackInfo reserves once atomically with issuance; a failed new issuance
  releases its own claim, not an older play. Delayed old lifecycle events do not
  mark or release replacement plays. Nginx start/progress wiring is versioned.
- Preserved deployed grouped-edition media-path lookup in the formal source tree.
- Versioned the gateway registry reuse separately from its private configuration;
  no cloud URL cache or alternate authentication policy is introduced.
- Full suite before gateway integration: **1939 passed, 2 failed, 79 setup errors,
  56 skipped**. The two failures and representative shared browser fixture error
  also reproduce on unmodified v0.35.0 (entry UI helper, member-list latency test,
  browser `state` fixture). This is not a claim of green full-suite CI.
- Final integrated playback/gateway/adapter checks: **107 passed**, including real local nginx and
  anonymous/forbidden/paused/restart/late-event paths. Production protocol and
  deployed revision verification remain deployment acceptance, not test results.

---

## 2026-09-14 — device observability and shared session admission (local)

- Preserved the pre-topic commit. Initial inherited admission tests actually
  failed (5 failed, 8 passed); completion claims were not used as evidence.
- Removed the registered-device cap from panel/Bot configuration and enforcement;
  retained device counts/history, block and forget. Existing concurrency values
  and native policy mapping remain unchanged.
- Admission now counts Emby Sessions, not DeviceIds, with serialized fresh
  snapshots and persistent SQLite leases. Invalid identity/session observations
  fail closed. Retry/seek and double entrance checks do not double-reserve.
- Added shared nginx admission for stream/original and HLS, and a metadata-only
  PlaybackInfo proxy that binds PlaySessionId before returning URLs. Supports
  query-only empty POST. Subtitles and other auxiliary resources do not reserve.
  Gateway routing and source-capability handling remain unchanged; no video proxy.
- Pauses retain a seat (not billable time). Matching successful Stopped reports
  release seats; stale PlaySessionIds do not release replacements. Pending starts
  have no blind TTL. Clients that never report stop retain the seat until their
  Emby Session disappears; see PLAYBACK_ADMISSION.md for the exact contract.
- Advisory Stop no longer deletes sessions or retries every tick after HTTP
  acceptance. LastActivityDate is not used to guess who started first.
- Final full suite: **1921 passed, 2 failed, 79 errors, 56 skipped**. The two
  failures (entry browser helper and member-list latency) and the shared browser
  setup error were reproduced on the preserved pre-topic archive. Full lint:
  **51 pre-existing errors**, no additional lint debt. No CI-green claim.
- Targeted admission/entrance/smoke/member-browser collection: **171 passed**.
  Real temporary nginx plus the supplied gateway source passed local integration;
  caller edition verification and cloud resolution were mocked, not production.
  Mock uvicorn boot and authenticated Chromium device-cap UI checks passed.
- Delivered generic nginx template and protocol/rollout documentation. Private
  operator-specific candidate and detailed logs are outside the public repository.
  Next: controller-owned PR/release, Deck restart and nginx reload, then dedicated
  live-client acceptance. Gateway and Emby do not require a restart for this wiring.

---

## 2026-09-11 — notify requesters when accepted titles land in the library

- Accepted requests stay ``accepted``. A new ``request_library_watch`` row
  tracks pending/partial/done/expired; 10 days without a match expires it.
- Every 15 minutes the ``request_library_watch`` plugin reverse-matches one
  ``latest_items`` window (limit 100) against local watches, then
  ``request_lookup`` only the hits. A 6-hour full scan covers late scrapes.
- Movies notify once on arrival. Series notify on first demanded content and
  again when the demanded episodes are complete. Requester and followers each
  get an outbox ``library`` job; the same person/stage cannot repeat.
- ``latest_items(..., watch=True)`` is the poller path: ProviderIds, no
  artwork filter, limit 100. Dashboard callers are unchanged.

---

## 2026-09-10 — viewing report, group scan progress, login page, /rank

- Viewing reports always send, including members with no plays; poster uses the
  ranking collage wall and whitelist shield.
- Linked-chat membership scan and inactive cleanup post start/running/result in
  the interaction group via editMessage. Cleanup suspends immediately, no
  member notice; whitelist is exempt. Accounts are not deleted.
- Bot settings no longer mark unsaved on load; hidden JSON baselines are reset
  after the line/target editors rewrite them.
- Panel login is a FoamV2-style page with a session cookie. Browser Basic popup
  is gone; API tests still accept Authorization. Native confirm/prompt become
  deckConfirm/deckPrompt except beforeunload.
- /rank uses the podium card layout. Crossing sessions are clipped into the
  watch window instead of showing “无法拆分”.

---

## 2026-09-10 — collapse duplicate group gates; viewing-report poster

- Task-center hides `group_audit`; membership scan under 群组与频道 is the only
  group check. Registration no longer has a second require_group field.
- Viewing reports send a private summary poster, and a manual run returns
  immediately then finishes in the background so the page does not time out.

---

## 2026-09-10 — fetch Telegram nicknames for watch ranks

- Binding stored tg_user_id but left tg_username empty for most members, so the
  board printed “Telegram用户”. Sending now calls getChat/getChatMember, shows
  nickname first then @username, and writes the handle back when missing.
- Heat posters list 10 movies and 10 shows; the watch poster lists ten people
  on a taller 1080×1920 card without shrinking type.

---

## 2026-09-10 — watch rank shows Telegram names, poster-wall background

- Watch-time board and podium use Telegram `@handle`, never the Emby username.
  Bound accounts without a handle show a clickable “Telegram用户”; unbound show “未绑定”.
- Ranking posters drop the stretched glass plate. Background is a darkened collage
  of the day’s Emby covers; cards stay hard-glass. Whitelist members get the panel
  crystal-shield badge on the watch poster and caption.
- Heat posters keep movie/TV covers in a 5-column gallery over the same wall.

---

## 2026-09-10 — replace stretched ranking JPEGs with a dark glass plate

- Heat and watch posters no longer stretch the old random background JPEGs.
  Both use a generated dark-glass gradient plus a thin frame; heat posters
  still overlay the EmbyBoss mask for cover slots.

---

## 2026-09-10 — accept Telegram avatar downloads without image Content-Type

- Watch-rank podium dropped every profile photo because file downloads come
  back as `application/octet-stream`. Accept JPEG/PNG/GIF magic bytes, and
  fall back to `getChat` big photo when profile photos are empty.

---

## 2026-09-10 — watch-rank podium, numbered pager and weekly task cards

- Watch-time bulletin now sends a podium JPEG. Top three use Telegram profile
  photos when available, otherwise a letter avatar. Caption still lists the
  current page of every member with time.
- Pager buttons are numbered pages like EmbyBoss, with ±5 when there are more
  than five pages. Photo captions are edited in place when flipping pages.
- Daily and weekly heat/watch plugins remain separate Web automation cards.
  Local suite: **1903 passed, 56 skipped**.

---

## 2026-09-10 — separate watch-time board, paging and EmbyBoss poster assets

- Watch-time ranking is no longer mixed into the heat poster. It is its own
  scheduled bulletin, listing every member with sampled seconds, ten names per
  page, with prev/next buttons. Bound Telegram names are clickable profile
  links. Heat posters stay movie/TV only.
- Poster layout now uses the EmbyBoss mask, random background and cover
  coordinates. PingFang and board assets are vendored. Missing covers still
  become named tiles.
- New plugins `watch_rank_post` / `watch_rank_weekly` default off except where
  an operator enables them. Local suite: **1902 passed, 56 skipped**.

---

## 2026-09-10 — ranking posters, line-page buttons and scheduled daily/weekly boards

- Bot 「播放线路」 no longer keeps the previous account-card buttons. The page
  now has refresh and home only, plus current online play count. Disabled or
  maintenance nodes are excluded from the total and still show their own stream
  count beside load.
- Scheduled ranking posts follow the embyboss bulletin, not an in-chat window
  switch. The existing daily plugin now posts watch time plus movie/TV heat.
  A new weekly plugin posts the same shape on Sunday and stays default off.
- Daily/weekly boards use complete local calendar days ending at midnight:
  days=1 is yesterday, not a rolling 24 hours. Manual “send yesterday” uses
  that same window.
- The bulletin is a JPEG poster (Pillow, local CJK fonts) with five movie and
  five series tiles. Covers are fetched best-effort from Emby; missing or
  broken images become named tiles. Telegram sendPhoto carries the first
  caption chunk; overflow is extra text. Poster failure falls back to text.
- Local suite: **1898 passed, 56 skipped**. Pillow is a new backend dependency.

---

## 2026-09-10 — group gift registration receipt and new-account traffic copy

- Group gifts now persist origin chat/message/topic on the qualification. After
  private registration commits, the original group/topic gets a new success
  notice: recipient mention, username, group and term. No password, claim code,
  link, card or poem. Private gifts and legacy grants without origin stay quiet.
- Delivery is a separate durable row from the grant. Restart recovers pending
  notices; an interrupted send is marked failed rather than auto-duplicated.
  Recipients get one private retry. Failed delivery never rolls back the account.
- Account cards distinguish healthy “no playback this period” from unavailable
  metering. A known quota can show as remaining when there are no usage records;
  unknown usage is not written as zero, and degraded coverage does not show a
  full remaining quota.
- Comparison against the embyboss reference is recorded locally. Red envelopes,
  inline search, check-in shops, mass broadcast and leave-deletion enablement
  stay out of this change. New membership gates remain default off.
- Added 31 receipt regressions. Combined with the playback-line editor for one
  panel/Bot release.

---

## 2026-09-10 — member-facing playback lines are operator-editable

- Bot 「播放线路」 previously only showed the Emby public URL plus internal node
  utilisation. Operators could not publish carrier-specific ingress names
  without changing code.
- Telegram settings now store `playback_lines` (label + HTTPS origin + hint),
  an optional footer note, and a toggle for node-load. Empty list keeps the
  previous fallback so existing deployments do not go blank. Operator copy is
  HTML-escaped. The panel Bot page has a dedicated editor with live preview.
- No production endpoints, tokens or media titles are in the change. Live line
  list is saved in the panel after deploy.

---

## 2026-09-10 — ordinary reply metadata must not change Bot administrator identity

- Reproduced the exact administrator-authority-changed callback rejection when
  a non-topic group command and its Bot callback carry different or missing
  `message_thread_id` values. Reply metadata incorrectly became part of the
  management session key although administrator role, binding and owner stayed
  unchanged. The original fixtures omitted this ordinary reply shape.
- Limit topic routing/session identity to messages marked `is_topic_message`.
  Only `_thread_id` changes in production; administrator/owner/binding checks,
  target selection, nonce expiry, one-use confirmation and topic isolation stay
  intact. No configuration, account, schema or entitlement change is required.
- Added 20 regressions. Three new reproduction cases fail before the correction;
  437 related tests pass afterward. Final full suite: **1854 passed, 56 skipped,
  no XFAIL**, 140.38s. No new lint findings. Updated topic fixtures to include
  the actual topic marker rather than weakening their isolation assertions.
- The real reported Telegram update payload was not retained. The code defect
  and matching symptom are reproduced, but recovery of that specific user's
  workflow still requires reopening `/kk` after the corrective rollout.
- This corrects a defect reported during the authorized panel/Bot delivery and
  acceptance cycle. Next: publish the scoped patch and verify runtime revision,
  polling and preserved state; new membership rules and schedules stay off.

---

## 2026-09-10 — linked chats, recipient-bound group gifts and responsive database work (local)

- Added verified Telegram group/channel associations, independent Bot-use gate
  and leave/kick deletion switches, and manual/scheduled membership checks. All
  enabled targets are required; new gate/deletion/scheduling remain default off.
  Existing required-group, interaction-group and review settings retain meaning.
- Explicitly enabled deletion rechecks current Telegram presence, Bot permissions,
  Deck/Emby administrator status, binding and configuration generation before
  deleting only the member's Emby/Deck account. Unknown queries retain accounts;
  administrators are exempt, whitelist members are not. Points, watch and audit
  history remain; no invitation cascade or startup migration sweep is added.
- HardGlass settings and membership results use the existing scoped-save, dirty
  state and plugin scheduler paths. Chromium exercised the formal desktop/mobile
  UI with temporary local APIs, including permission failures and scan results.
- Group administrators can gift through `/kk`, confirm the existing group/days,
  then edit the same message to recipient/issuer mentions and one private claim
  button. No public claim-code text, password, account appendix or poetry. Reuse
  the existing grant/deep-link service; foreign clicks cannot consume the gift.
  Group/channel rechecks resume only the recipient's registration intent.
- Offloaded heavy read, metering, usage and housekeeping SQLite work from the
  event loop while preserving policy ordering and committed watch snapshots.
  Membership workers retain ordered event persistence and fresh delete guards;
  cancellation waits for non-cancellable writes rather than closing DB early.
- Added 125 tests across membership/API/Chromium, group gifts and slow-IO paths;
  migrated one obsolete private-only gift parameter without weakening other
  sensitive callback checks. Final full suite: **1834 passed, 56 skipped, no
  XFAIL**, 159.45s. Gift/membership integration: 484 targeted tests passed.
- An earlier full-suite invocation timed out after 420 seconds near a legacy
  smoke test without an error stack. That file passed independently (53 tests),
  and the unchanged full suite then passed with test names and a 30-second
  faulthandler enabled; the initial timeout was not reproduced or root-caused.
  No source or assertions were changed to obtain that passing rerun.
- New/changed implementation and new tests pass scoped lint and JS syntax checks;
  existing unrelated Bot-module/test lint findings are retained, not swept away.
- This batch is local only: no push/release/deployment, live Telegram grant,
  production membership scan or automatic deletion was performed. Production
  latency improvement still requires separately authorized deployment and live
  acceptance. Next: owner review, then separately authorized panel/Bot release;
  enabling the new destructive rule remains an explicit UI decision.

---

## 2026-09-09 — approved compact Bot cards, announcement-only poetry and command cleanup

- Applied the operator-approved preview: account identity, monthly traffic,
  bandwidth, watch history and points are visually separate. Removed poetry,
  provenance/collection timestamps, repeated whitelist labels and explanatory
  footers from ordinary cards; missing/estimated/partial data remains explicit.
- Whitelist success is one concise poem and clickable recipient/issuer mention,
  with no account appendix, author/source line or management buttons. Repeated
  grants and local/remote failures do not produce misleading congratulations.
- Private administrator details remain accessible through the existing binding
  action; target/operator identity, group privacy and entitlement auditing stay
  intact. No member rights or grant behavior were changed by the presentation.
- `/kk` and `/me` now best-effort delete only the triggering command after a
  verified successful card send/edit, in groups and private chat. Failed displays,
  invalid inputs and missing IDs preserve the command. Deletion failures stay
  quiet and cannot overwrite another task's operational error. No new ACL or
  configuration is required; replied-to user messages are never cleanup targets.
- Added 45 presentation/cleanup regressions; targeted Bot/account suite: 497
  passed. Final full suite: **1710 passed, 56 skipped, no XFAIL**, 120.62s.
  Two legacy whitelist-style tests were updated to assert the retained badge,
  escaped custom group name and unchanged permissions instead of removed prose.
- The full implementation was exercised locally using real dispatch/services
  with FakeTelegram; no live grants or deletion of user messages were used for
  acceptance. Production source changes remain limited to the two Bot modules.
- Next: publish the corrective panel-only patch and verify the deployed revision,
  health, polling and preserved configuration/account state within the approved
  delivery cycle. No playback-node, Emby, schema or dependency changes.

---

## 2026-09-09 — Telegram target context, richer cards and direct whitelist (local)

- Fixed `/kk` navigation by binding each management card to its chat/message,
  operator identity, topic and target. Return/cancel stays on the target account;
  parallel cards never borrow the last selected account or revive old confirms.
- Expanded group `/me` with effective status/group/expiry, measured quota and
  remaining usage, bandwidth, points and sampled watch summaries. Unknown data
  stays unknown; private fields and sensitive actions remain private-chat only.
- Navigation and refresh edit the current message. Not-modified is successful;
  uneditable/deleted messages get one replacement with migrated ownership, while
  uncertain network failures do not resend results or repeat business actions.
- `/prouser` now directly grants the reserved whitelist to an existing account
  selected by reply, Telegram ID or account name, using existing administrator,
  chat, audit and entitlement checks. Repeat grants are no-ops; account status,
  roles, points and history are preserved. Remote-sync failures remain explicit.
- Added 15 attributed public-domain verses: stable per-account decoration and
  random whitelist congratulations. No external quotation API or dependency.
- Added 59 interaction regressions; Bot/account targeted suite: 442 passed.
  Final complete suite: **1665 passed, 56 skipped, no XFAIL**, 118.57s.
  Changed-code lint has no new findings; existing global findings are retained.
- Updated one group-billing test to obtain its confirmation through the group
  menu rather than the now-direct `/prouser`. Preserved stale-definition denial.
  Also corrected an existing browser test's `uncheck()` postcondition race with
  the intended failed-request rollback; it now verifies the click, exact request,
  failure notice and restored checkbox without changing Web production code.
- Telegram transport was replaced locally with FakeTelegram and temporary SQLite;
  real render/dispatch paths were exercised, but no live Telegram message was sent.
  No push, release, deployment, production data change or service restart occurred.
  Next: owner review and separately authorized release/live acceptance.

---

## 2026-09-09 — signature v2 security fix, coordinated release candidate

- Closed the audit signing blocker using domain-separated HMAC-SHA256 over a
  canonical JSON array. All v1 signatures are rejected; URL argument names,
  domains, media roots and transparent entry routing remain unchanged.
- Reused the existing standalone node probe for fail-closed verification before
  optional meterd registration. Signature failures never enter metering's existing
  failure-tolerant branch. No new daemon, port or third-party dependency is needed.
- Preserved ordinary proxy passthrough, Range/HEAD, canonical Unicode/encoded
  paths, rate-zero and existing user tags. Unresolved real callers return to Emby
  rather than receive anonymous uncapped direct links.
- Final full suite: **1606 passed, 56 skipped, no XFAIL**, 120.28s. Independent
  HMAC/v1 vectors and real isolated TLS/nginx/probe/meterd/nft tests verify both
  argument-name pairs, two media roots, transparent proxying, tampering, version
  rejection, optional collector failure and unavailable-verifier rejection.
- Only a remaining old smoke expectation required correction: keep both known
  users' attribution/rates, then assert origin fallback for the unresolved caller.
  No production behavior was weakened to satisfy the old anonymous-link assertion.
- Owner separately approved coordinated panel/node deployment, unchanged proxy
  entry points and old-link invalidation without a vulnerable grace period.
  `SIGNING-V2.md` documents the required sequence and no-v1-rollback boundary.
  This entry records a tested release candidate, not a completed live rollout.

---

## 2026-09-09 — full-source audit and local corrective delivery (release blocked)

- Reviewed all 69 production source files plus project configuration, not only
  recent diffs. Preserved the approved Hard Glass direction, reserved whitelist
  identity, business rules and production state. See `AUDIT-2026-09-09.md`.
- Corrected transactional registration/points/invites/shop flows, asynchronous
  authority/confirmation races, protected automatic Emby policy application,
  Web/TG password-cache invalidation and Bot entitlement/re-signing integration.
- Corrected atomic edge-log cursor/byte ingestion, kernel counter restart/reuse/
  final-ACK handling, real probe freshness and attribution, effective measured
  statistics, source selection, image cache cancellation and origin isolation.
- Hardened persistence, settings and generated shell/systemd/nginx output,
  notification schedules/retries, cancellation, blocking operator calls and
  shutdown cleanup. No live installer, updater or production action was executed.
- Corrected Web stale-response/dirty-draft races, duplicate submissions, plugin
  payloads, filters, permission precision, inline script parameters and focus/
  mobile behavior. Reviewed all 25 pages in isolated real Chromium; 18 demo
  screenshots and detailed source/behavior evidence are retained with the audit.
- Final integrated regression: **1562 passed, 56 skipped, 1 strict xfailed**
  in 108.45s. New+existing Web set: 89 passed; both existing real-browser runners
  report 25 pages and no browser errors. Six JavaScript syntax checks and diff
  checks pass. Ruff has 40 baseline findings and no new rule/message findings.
- **Unresolved security/release blocker:** v1 signature field concatenation can
  be repartitioned to change rate/identity without invalidating the MAC. The
  strict xfail is a demonstrated remaining vulnerability, not a passed fix.
  Coordinated versioned panel/node migration and old-link handling require an
  explicit owner decision. No evidence of actual exploitation was established.
- This is local delivery only: no push, release, deployment, production data
  mutation, key rotation or service restart. External live acceptance and the
  signing migration are not implied by the successful local tests.

---

## 2026-09-09 — approved Hard Glass UI and fixed whitelist identity (local)

- Implemented the operator-approved dark Hard Glass direction as a shared theme:
  crisp silver-blue edges, restrained translucent surfaces, line navigation icons,
  consistent buttons/forms/tables and responsive layouts. Existing 25 pages and
  their business capabilities remain reachable; theme assets are version-stamped.
- Rebuilt member interaction around contextual bulk actions, immediate debounced
  search, compact primary filters and expandable advanced filters. Kept all query,
  paging, selection, accounting/enforcement previews and deletion scopes intact.
- Member details are now a viewport-fixed right drawer (full screen on phones),
  not content appended below the table. Independent scrolling, background inertness,
  focus trapping, Escape/close and list-position restoration are verified. Unsaved
  changes warn on close, tab/navigation and refresh; SSE preserves draft fields,
  selection, scrolling and the opened detail panel. Nested business dialogs retain
  their own layer and controls. Common actions and dangerous actions are separated.
- Reused the sole reserved `whitelist` ID and blocked supported UI/API deletion.
  Existing display names, group limits, membership assignments and role checks are
  unchanged. Legacy missing groups still seed idempotently. Other groups named
  like a whitelist do not receive the special identity.
- Added a faceted silver/lavender shield badge to whitelist rows, details and a
  pinned system-group card. Telegram home, account/status, usage and admin lookup
  cards have matching diamond decoration. Decoration grants no administrator role.
- Validation: full suite 1215 passed, 56 skipped. Real local-mock Chromium verifies
  all 25 pages, reserved-ID distinction, desktop/mobile drawer coordinates, dirty
  close/tab cancellation, SSE editor/inert preservation, scroll restoration,
  immediate search focus and cancelled destructive actions. The prior complete
  workspace/bandwidth/artwork browser acceptance also passed unchanged.
- New targeted code checks and JavaScript syntax/diff checks pass. Existing global
  lint findings are not claimed resolved. No production writes, release, push or
  deployment were performed in this local implementation phase.

---

## 2026-09-09 — local live-bandwidth and playback-artwork acceptance fixes

- Confirmed that the playback card fell back to a constant media-bitrate estimate
  without a node measurement. Removed this fallback: unavailable/expired readings
  remain unknown, while genuine measured zero and account-wide scope are explicit.
- Node pool now subscribes to node SSE updates and patches stable cards without
  losing draft parameters. Egress views use MiB/s consistently, identify whole-NIC
  traffic, exclude disabled nodes from the enabled-fleet total and identify partial
  coverage instead of presenting missing/failed measurements as zero or old peaks.
- Concurrent probes update every three seconds. Source timestamps, collection
  validity and averaging windows survive the adapter; the oldest contributing
  sample controls account-rate freshness. Failed/expired known contributors do not
  produce an apparently complete sum. Dispatch selection and billing logic remain
  unchanged. Probe history capacity retains approximately three hours.
- Local loadprobe source adds NIC/socket observation metadata and distinguishes
  collection failure from a successful zero reading. Existing nodes without this
  metadata remain compatible, explicitly labelled by probe-read time rather than
  a fabricated collector timestamp. No remote node update was performed.
- Episode cards use the series Primary image when present, preserving the actual
  playback ItemId. Artwork has fixed proportions, contain fallback for landscape
  stills, explicit error placeholders and stable image DOM across SSE changes.
  Improved spacing, typography and mobile playback-card layout.
- Validation: 13 new targeted regressions; full suite 1209 passed, 56 skipped.
  Real Chromium additionally verifies poster identity, landscape contain, failed
  images, stable image nodes, rate expiry, unit/scope labels, live node-pool updates
  and preserved drafts, on desktop/mobile. JavaScript syntax/diff checks and lint
  on the new backend/collector test scope passed.
- Local acceptance only: no upstream push, deployment, remote configuration write,
  service restart, billing change or production test traffic.

---

## 2026-09-09 — local workspace and durable watch-time rebuild

- Six primary workspaces retain 25 working pages in secondary navigation.
  Dashboard contains key status, actionable follow-up and one live playback
  surface; recent arrivals live in the library rather than competing on home.
- System/Bot settings use category navigation, scoped saves, expandable advanced
  fields, validation, inline failures and unsaved-change guards. A save does not
  reload or discard other drafts; preview/export inputs are not dirty settings.
  Testing saved Bot credentials no longer implicitly saves or enables the Bot.
- Member and account menus expose Telegram reassignment. The old account may
  create a target-bound, hashed, 30-minute handoff; the new account verifies its
  Emby password before group review. Direct verification from a new Telegram
  remains available without access to the old Telegram. Failed group notices
  can be retried without duplicate cards. Web review is retired with HTTP 410.
- Sampled watch intervals, per-user totals and resumable checkpoints persist in
  SQLite. Checkpoints and samples commit together; restart gaps, pause transitions
  and oversized unobserved gaps are not backfilled. Finishing or pruning history
  does not count sampled time twice or reduce recorded cumulative totals.
- Rolling windows clip sampled intervals. Old whole-session records spanning a
  window boundary are explicitly incomplete, never prorated into invented time.
  Web member details, Bot usage and rankings share these statistics. Grouped
  queries keep leaderboard work independent of member count.
- Operational traffic display uses the measured monthly ledger and credits;
  unavailable daily traffic remains null. Independent direct-link logs and
  bitrate estimates no longer appear as member watch/usage totals.
- Validation: full suite 1196 passed, 56 skipped. Real local-mock Chromium covers
  all 25 pages, independent saves, failure retention, cancelled navigation and
  refresh, logo/group settings, retired review links, incomplete watch history,
  desktop/mobile layouts and mobile backdrop/Escape dismissal. Existing live,
  member and entry browser safety checks remain intact; final 8 relevant checks
  passed after mobile dismissal changes. JavaScript syntax and diff checks pass.
- Ruff 0.16.6 reports 39 existing findings (40 in the same HEAD baseline files),
  with no new findings. The repository is not claimed globally lint-clean.
- Delivery is local only: no upstream push, deployment, production configuration,
  Telegram messages, legacy import or production data modification this round.

---

## 2026-09-08 — local user-management rebuild integrated

- Integrated membership lifecycle/UI, non-destructive live DOM updates, node
  measured accounting, durable multi-node policies and runtime nginx deny-map
  publication. No live deployment, upstream push, or legacy-user migration.
- Full integrated suite: 1068 passed, 56 skipped (optional cases); this includes
  the actual Chromium member/live flows and isolated kernel/nginx regressions.
- Runtime deny validation starts nginx with an empty map, applies a new policy
  through the daemon publisher, verifies 403/200 after stopping meterd, then
  verifies dynamic unblock. A written file alone is not claimed loaded.
- Policy tracking separates sent from node-applied revisions. The stable socket
  identity includes the nginx worker pid and connection number.
- Final project-config lint and JavaScript syntax checks pass. Behaviour-neutral
  lint cleanup was followed by 35 metering/policy/probe regressions passing.
- Rollout still requires operator approval for node components/configuration and
  an explicit measured-baseline cutover. Unregistered origin/transcode paths
  must not be described as measured node traffic.

---

## 2026-09-08 — member browser integration and capability preservation

- Ran the actual index/script order in Chromium through Playwright, using only
  mock API/SSE data. Covered query entry, filters, sorting, paging/history,
  detail tabs, operation failures, live updates and editor/selection/scroll state.
- Fixed deletion confirmation: self-only and inviter-cascade are separate
  buttons; cancelling either performs no DELETE. Failed objects remain selected.
- Restored permission/role editing, password reset, playback stop, manual status,
  quota reset, Telegram unbind, device removal and points adjustment instead of
  replacing existing management capabilities with read-only JSON.
- Restored shared bandwidth presets and policy preview used by the group page.
  Explicit unlimited expiry overrides remain null when editing, not inheritance.
- Same-page detail/tab URL changes keep the live stream working; late detail
  responses cannot overwrite a newer selection. Focused editors no longer
  suppress unrelated member status updates.
- Added selectable sort/advanced filters and corrected sorting to use the same
  effective expiry and Emby activity timestamp shown to the operator.
- Validation: 45 relevant tests passed, including real browser flows and group
  regressions. Playwright is a dev-only dependency; no browser or service
  deployment is performed. Final measured-quota integration remains separate.
- Member rows and detail now distinguish measured quota, legacy estimates and
  unknown/zero readings. Metering preview shows node coverage and a paged ledger;
  activation requires an unchecked-by-default baseline acknowledgement plus
  explicit confirmation. Browser tests verify both cancellation gates.

---

## 2026-09-08 — live updates preserve the page (local development)

- Confirmed the original browser failure: every SSE event called a page loader,
  replacing the node form and losing unfocused edits. The new Chromium
  regression failed on that exact assertion before the change.
- Dashboard, nodes, intake, pipeline, tasks and mounts now paint from pushed
  snapshots using stable-key DOM patches, not their navigation loaders. Keep
  input/caret, selection, scroll, mounted selectors and enrollment previews.
- Added route-aware generation guards and reconnect-timer cleanup; old responses
  and closed EventSources cannot overwrite a newer live page. Query-only hash
  changes and browser navigation keep the full route.
- Added real overview/latest/dispatch SSE producers rather than repeatedly
  refetching unrelated dashboard and node REST endpoints from the browser.
- `registerLiveUpdater(page, topics, handler)` and `pageContext` are the contract
  for the separately developed member module. Unknown bandwidth is not shown as
  zero; paused playback no longer hides measured network activity; user-scoped
  figures are labelled when the source supplies that scope.
- Validation: 151 targeted tests passed, including real isolated Chromium and
  provider/REST parity, plus ruff and JavaScript syntax checks. The old intake
  source assertion now distinguishes navigation placeholders from push updates.
- Not deployed. Member lifecycle, final metering fields and node enforcement
  are separate development packages and are not claimed complete here.

---

## 2026-09-08 — member lifecycle + admin UI
**Done**
- Group switch default is `keep`: existing `expires_at` and personal overrides
  stay put; timed groups no longer silently rewrite 180 days into 30. Permanent
  accounts require an explicit `expiry_policy` (`keep` / `apply_group` / `clear`
  / `set`) via group-preview + POST `/group`.
- Renew extends from the effective expiry and writes `expires_at_override` when
  that layer is present; permanent accounts are refused rather than converted.
- Entitlement, Emby presence, and policy sync are separate observation fields.
  `enforce_now` returns an envelope; fingerprint hits compare every MANAGED_KEY.
  Remote failures are not reported as `ok`/`deleted:true`.
- Delete is self-only by default. `cascade=true` requires exact `confirm_ids`.
  Emby is deleted first; a confirmed remote failure keeps the local row and is
  retryable. Bot `/rm` has separate `rm_self` / `rm_cascade` buttons.
- `GET /api/members` paginates after decorating the full set; unmanaged is
  computed from all known ids. Compact SSE topic `members` feeds local UI
  updates.
- New `members.js` page: real pagination, split status columns, action
  envelopes, `registerLiveUpdater('members', ['members'], handler)` with
  `renderView` / `data-live-key` / `data-live-preserve`. Does not wrap `go()`
  or modify `app.js`.

**Tests**
- New `tests/test_member_lifecycle.py` and `tests/test_members_ui_contract.py`.
- Existing cascade / membership / admin-command tests updated for the new
  defaults. Targeted pytest + ruff run in this session.

**Next**
- Merge with the live-ui shell (`pageContext` / `renderView`) for browser
  verification of query routes and differential updates.

---

## 2026-09-08 — measured flow core + idempotent panel ledger
**Done**
- Node core `agent/flowmeter.py`: dedicated `inet mediadeck_meter` LOOKUP-only
  4-tuple counters (IPv4+IPv6), sync register→allow, mixed-identity refuse,
  `ss -K` on the full tuple, durable spool keyed by boot_id/seq/generation.
  Import and tests do not touch host nft; `enable()` is explicit.
- Panel `MeasuredMeteringService` + SQLite watermarks / monthly totals.
  Unit is `kernel_outbound_ip_bytes` (not HTTP length). Unknown is `null`.
  Old edge ledger and `traffic_used_bytes` are not imported as a baseline.
- Isolated `unshare -n` test drives the real API: two TCP flows, unregistered
  control, precise kill, close retain, IPv6, tuple reuse, restart pending.

**Next**
- nginx auth_request, deny-list / quota cutover, member snapshot injection, UI.

---

## 2026-09-08 — reconcile member rows against Emby accounts
**Done**
- Member rows never noticed when their Emby account disappeared: enrolment was
  a one-shot manual import, so deleting accounts in Emby left orphaned rows
  behind (139 Emby accounts vs 200 member rows in production).
- `MemberService.sync_emby()` now compares member rows with the live Emby user
  list: flags rows whose account is gone via a new `emby_missing_since`
  column, clears the flag when an account comes back, follows renames, and
  reports unmanaged accounts. Deletion is never automatic -- a member row
  carries the traffic ledger, plan, expiry and notes, so an accidental mass
  delete in Emby must not destroy billing history.
- An empty user list is treated as "Emby unreadable", not "Emby has no users":
  one failed poll cannot orphan the entire member base.
- `purge_orphans()` deletes only rows already flagged, so an operator acting on
  a stale page cannot remove a member whose account is present right now.
- Endpoints: `GET /api/members/emby-sync` (read-only preview),
  `POST /api/members/emby-sync` (apply, optional `enroll_new`),
  `POST /api/members/purge-orphans` (explicit ids only). The background loop
  runs the flag/unflag pass every 15 minutes; it never enrols or deletes.
- Chose a separate column over a new status value: the billing state machine
  describes what the operator owes a member, and overloading it would let an
  orphan silently clear itself on the next enforcement recompute.

**Tests**
- `ruff check app tests` clean; full backend suite 1023 passed, 31 skipped
  (baseline 1008 passed with the same skips).
- New `tests/test_member_emby_sync.py` (15 cases): preview writes nothing,
  flagging never deletes, first-seen timestamp is stable across syncs,
  returning accounts clear the flag, renames are followed, an empty user list
  is refused, enrolment only on request, purge refuses unflagged/unknown/
  returned ids, and all three endpoints require auth.

**Next**
- Reverse direction (deleting in the panel removes the Emby account) is the
  actual handover from embyboss and needs its own confirmation flow.

---

## 2026-09-08 — pinned external entries (stream host -> one node)
**Done**
- Added a second external-entry mode for a CDN that can rewrite headers but
  cannot route by path. Such an entry registers a `stream_origin` plus a
  pinned `node`; the redirect becomes `https://<stream>/s/...` with the signed
  path and query untouched, so the operator's friend needs only two hostnames,
  each with one fixed upstream. The existing `/_n/<node>/` path-routing mode is
  untouched and stays the default whenever those fields are empty.
- Scheduling for a pinned entry is restricted to its node, so a redirect can
  never name a node the friend's fixed upstream would 404 on. When that node
  cannot serve the item, the ordinary fail-open passthrough to Emby applies
  rather than a different node.
- Validation requires both fields together, requires the node to exist in the
  pool, and rejects a stream origin colliding with the entry origin, the
  official Emby origin or another entry. A pinned export emits two fixed
  hostnames and no `/_n/` route at all; only the pinned node appears in it.
- The settings page gained stream-domain and node inputs, and the entry list
  shows which mode each entry uses.

**Tests**
- `ruff check app tests` clean; full backend suite 1008 passed, 31 skipped.
  The pre-change baseline was 989 passed with the same 31 skips, so the
  path-routed mode is demonstrably unaffected.
- New `tests/test_entry_pinned.py` (19 cases): redirect shape and signature
  verification for GET/HEAD, percent-encoded paths, the pin winning over
  affinity across repeated requests, fallback when the pinned node disappears,
  refusal of half-configured or colliding pins, a read/edit/write round trip
  preserving both pin and credential, and export contents for both engines.

**Next**
- Register the friend's entry with its stream hostname, hand over the generated
  configuration, then verify a real client 302 -> node Range 206.

---

## 2026-09-07 — preserve entry proxy paths and prevent stale registry writes
**Done**
- Reproduced nine path-contract failures in the initial templates: nginx
  re-escaped encoded filenames, both engines collapsed double slashes, nginx
  refused a 12KB path, and bare/traversing reserved paths could reach Emby.
  Preserve the raw suffix with Caddy `path_regexp` and nginx `$request_uri`
  maps into fixed named upstreams. Four additional live failures exposed
  encoded namespace aliases; reject these, dot segments and reserved fallbacks
  before contacting an upstream. nginx now has an explicit 32KiB line budget.
- Scope nginx maps/upstreams per exact entry identity, including case and
  punctuation differences. Two original same-name Upgrade maps actually
  parsed successfully; the risk was shared definitions, not a guaranteed
  syntax error. Separate exported files now have independent names.
- Generate the registered listen port and active certificate paths, with
  explicit certificate/nginx-version/`nginx -t` prerequisites in config and UI.
- Add atomic registry revision checks (409 on conflict, including rotations).
  The UI preserves other row fields, prevents duplicate mutations, ignores
  obsolete exports, clears credentials during mutations, and supports legacy
  clipboard/manual selection. Escaping and credential storage/logging are
  exercised in Chromium using the actual JavaScript.
- Document both proxy engines and the settings workflow; the protected-file
  export helper now supports `--server nginx` as well as its Caddy default.

**Tests**
- `ruff check app tests`: passed. `python -m pytest tests/ -q`: **1020 passed,
  0 skipped**, four existing framework deprecation warnings (96.10s).
  Set `MEDIADECK_NGINX_DOCKER=nginx:1.27-alpine` for this run.
- Real nginx **1.27.5** (disposable host-network containers) and Caddy **2.6.2**:
  both friends loaded together, TLS-verified fixed upstreams, raw encoded paths
  and queries, signatures/Range/If-Range, credential stripping, WebSocket frames,
  non-GET methods/bodies, reserved/encoded traversal refusal and long-path limits.
- Chromium: **20 browser assertions**, covering injection, field preservation,
  stale pages, duplicate writes, obsolete exports and all clipboard fallbacks.
- Isolated mock uvicorn startup: `/healthz` 200 and anonymous `/api/settings`
  401. No production data, settings or services used.

**Next**
- Review and merge separately. No release, deployment, DNS or host configuration
  changes are part of this revision. Real friend deployment acceptance still
  requires the operator's TLS and origin-to-panel setup.

---

## 2026-09-07 — entry management UI and nginx friend templates
**Done**
- Added an "external reverse-proxy entries" card to the settings page:
  register an entry by ID and origin, generate its complete proxy
  configuration, copy it in one click, rotate the credential and remove the
  entry. Registration re-reads the stored list before writing, so an edit made
  from a stale page cannot silently drop another entry.
- Generated friend configuration is now available for nginx as well as Caddy.
  Both engines are produced from one validated plan, so they cannot drift:
  identical per-node prefix strip, identical refusal of unknown `/_n/` paths,
  the entry credential only on the Emby hop, viewer credentials stripped before
  a node hop, no response cache, and a 600s upstream read timeout so a long
  direct-play connection is not cut by nginx's 60s default.
- `GET /api/integration/frontend?...&entry=<id>` accepts `server=nginx`; it
  previously rejected everything except Caddy. Unknown engine names still 400.

**Tests**
- `ruff check app tests` clean; entry/export/origin-scope suites 103 passed.
- Real nginx 1.27 and real Caddy served the generated friend configuration
  against recording upstreams: a percent-encoded CJK media path with its signed
  query reached the node byte-identical, `Range` survived, entry key/viewer
  `Authorization`/`Cookie` never reached a node, unknown node names and bare
  `/_n/` returned 404 without contacting an upstream, and ordinary paths reached
  Emby carrying the entry assertion.

**Next**
- The official front door on the Emby host still needs the playback-interception
  rule installed; without it a friend proxying the main Emby domain never reaches
  the panel and no entry redirect can happen.

---

## 2026-09-07 — restrict origin interception to playback GET/HEAD (draft revision)
**Done**
- Fixed the origin templates capturing every video API and method. In the
  prior draft, subtitle POST/DELETE reached FastAPI's GET/HEAD-only video
  handler, returned 405 and never reached Emby. New real-proxy regressions
  reproduced that failure on both nginx and Caddy before changing the rules.
- Both templates now share an end-anchored stream/original endpoint pattern
  under the four exact supported video prefixes. Subtitle management,
  AdditionalParts, HLS/DASH, similar endpoint names and other prefix spellings
  go straight to Emby. Caddy combines the path matcher with GET/HEAD; nginx
  routes other methods to its named Emby location before contacting the panel,
  preserving method, body, query and authentication. No blanket 405 fallback.
- Added real nginx/Caddy tests against the actual FastAPI panel and a recording
  Emby origin: subtitle POST/DELETE, other methods even on playback paths,
  non-playback GET/HEAD, a large subtitle upload exceeding nginx's body buffer,
  official/registered entry playback on all four prefixes, ordinary transcode
  fallback and unchanged handling of an unexpected panel 405.

**Verification**
- `ruff check app tests` plus the export helper: clean.
- Full backend suite with **both proxy engines available: 966 passed**, zero
  skipped, three existing dependency/lifespan deprecation warnings. Fourteen
  new regressions execute real Caddy 2.6.2 and nginx 1.22.1; nginx is run from an
  extracted package with isolated config, pid, logs and all temp directories.
- No package installation or system service/config changes. Test proxies use
  loopback sockets and are terminated by fixture cleanup.

**Next**
- Re-review the updated draft; no merge, release or deployment in this task.
- Production and friend-side setup/real-client acceptance remain outstanding
  as described in `docs/EXTERNAL-ENTRIES.md`.

## 2026-09-07 — registered external playback entries (draft PR)
**Done**
- Added an optional HTTPS entry registry to the existing integration settings
  API. Each entry gets a generated proxy credential; ordinary settings return
  only its presence, and partial edits preserve it. Rotation/removal applies
  immediately. Entries and credentials stay in the runtime settings store.
- Authenticate the entry assertion separately from Emby's item authorization.
  Only a matching registered ID/key selects an entry-local
  `https://<entry>/_n/<node>/s/...` target; Host, forwarded hosts and source IPs
  cannot select destinations. Preserve the chosen node and original signed
  path/query, including user attribution, rate and expiry.
- Partition playback authorization, metadata and member-rate caches by entry;
  keep media-path scheduling affinity. Cover all four existing video prefixes
  with GET/HEAD and mark decisions private/no-store. Ordinary/unknown entry,
  access denials and non-direct playback keep their existing behaviour.
- Export per-entry Caddyfiles through the existing admin frontend-config API,
  with fixed HTTPS node upstreams, prefix stripping, explicit Host/TLS SNI,
  credential stripping on node requests and no shared response cache. Added
  a private-file export helper and a credential-free reference template.
- Updated the generated origin proxy rules: cover the actual video paths,
  forward entry assertions only to the panel, disable decision caching, and
  serve non-accelerated requests from Emby without redirect loops. nginx uses
  the opt-in 418 fallback mode; other front doors retain the 204 contract.
- Documented onboarding, transport trust, cache rules, rollback and operator
  acceptance in `docs/EXTERNAL-ENTRIES.md`. No frontend UI changes.

**Verification**
- `ruff check app tests` plus the export helper: clean.
- Full backend suite: **952 passed** (97 new tests), with three existing
  dependency/lifespan deprecation warnings.
- Real Caddy 2.6.2 against loopback TLS mock upstreams: entry-local 302 followed
  by signed Range 206, suffix ranges/HEAD, encoded filenames and unchanged
  query, upstream Host/SNI with certificate verification, tampered signatures,
  alternating entries, uncached 401s, unknown node rejection and WebSocket
  handshake/data frames. Both the reference and origin Caddyfiles also pass
  `caddy adapt`. Caddy tests skip when Caddy/OpenSSL are absent.
- Real Uvicorn mock-mode boot: loopback `/healthz` returned HTTP 200 with
  `{"status":"ok"}`; the test process was then shut down cleanly.

**Next / open verification**
- Review this draft; no merge, tag, production installation or DNS changes.
- Connect the operator's actual Emby front door to the panel over a protected
  hop, register entries at runtime and install each friend's private template.
- Verify real authorized 302 -> node Range 206 for each friend/node/pool,
  including warm-cache alternation and native clients. Local TLS mock tests
  do not prove that an existing production proxy chain or friend is configured.

## 2026-09-06 — every deployment reported itself as modified (v0.24.1)
**Done**
- `backend/mediadeck.egg-info/` was committed to the repository, but it is
  regenerated by every editable install. So the moment the package was
  installed on a deployment host, `git describe` reported `-dirty` — a
  correctly deployed release looked modified, and the genuine signal
  ("somebody edited production by hand") was lost in that noise. Observed on
  the live host immediately after the v0.24.0 deploy, and it explains the
  `-dirty` suffix seen on every deploy before this one.
- Untracked the directory, added `*.egg-info/` to `.gitignore`, and added
  repository-hygiene tests that also assert no virtualenv, database or real
  `.env` is ever tracked — the repository is public, so those matter more
  than the cosmetic version string.

**Verification**
- 855 tests (was 852). `ruff` clean.

## 2026-09-06 — node pool editable from the panel (v0.24.0)
**Done**
- **A new 节点池 page** under 资源: per node, an 参与调度 switch, weight,
  bandwidth ceiling and capacity, alongside the live numbers that say whether
  the change did anything — active streams, egress, utilisation and probe
  age. Pulling a node out of rotation is an incident action, so it takes
  effect immediately: saves go through the settings service, which
  reconfigures the **running** scheduler in place. No restart, no shell.
- **A narrow endpoint rather than the existing node update.** `update_node`
  rebuilds a node from its payload and therefore blanks anything the caller
  omitted — a four-field pool editor posting through it could wipe a node's
  media roots or signing key, which would 404 or 403 every stream that node
  serves. `update_node_pool` touches exactly the four fields and leaves the
  rest of the record untouched, with a test that pins it.
- **The audit entry records the change, not the submission.** A form that
  posts every field would otherwise log an edit that changed nothing, and an
  audit log full of no-ops is one nobody reads. No-op saves write no row.
- **Share is computed over enabled nodes only**, so a disabled node reads 0%
  instead of inflating the denominator and making every other node's share
  look too small.

**Decisions**
- *Weight is stored as capacity, not as a second number.* Capacity is what the
  scheduler actually divides by; a separate weight understood only by the UI
  would eventually disagree with it.
- *Config and live state in one payload.* The page shows what was set beside
  what the fleet is doing; fetching them separately makes them disagree for a
  moment on every refresh.
- *ca1 left disabled.* It was taken out of the pool by hand earlier and stays
  that way — this work only makes that state visible and editable.

**Verification**
- 852 tests (was 824): +28. `ruff` clean. Both directions covered: a disabled
  node is never picked across repeated dispatches (not merely deprioritised),
  and re-enabling puts it back; illegal values rejected and a refused edit
  changes nothing; probe history survives an edit.

**Next**
- Consider switching quota enforcement from the legacy sampled field to the
  measured ledger, once it has run long enough to be trusted.

## 2026-09-06 — traffic measured instead of guessed (v0.23.0)
**Done**
- **`members.traffic_used_bytes` was never a traffic figure.** It is derived
  from sampled playback sessions — playing time × bitrate — so it only sees
  what the media server observes. But playback is served by signed direct
  links straight from the edge nodes, which the media server never sees at
  all. On top of that it resets on a rolling period, so it answers "recently"
  rather than "ever". Read as lifetime usage it makes active accounts look
  idle, which is how a cleanup nearly removed 196 of them.
- **The ledger records bytes the edge actually sent**, per user × node × day,
  parsed from each node's nginx access log. Measured against the live fleet:
  **5.8 TB and 218 distinct users** that the old counter never saw.
- **Idempotent by construction.** Cursors are `(inode, offset)` per file and
  owned by the panel, not the node — the panel is the party that must not
  double count, and a node-side cursor would diverge after any restore.
  Rotation is detected by inode change, truncation by a file shorter than the
  cursor; neither replays counted data. Writes are additive upserts of only
  newly-seen bytes, so a retried batch adds nothing twice.
- **Unattributable bytes are kept, not dropped.** A line whose tag matches no
  member is recorded against the tag with an empty user id and surfaced in
  `/api/edge/status`. Traffic that cannot be attributed still left the
  building, and discarding it would make totals disagree with the nodes for
  reasons nobody could later reconstruct. `relink` backfills those rows once
  the member is known, so history becomes attributable retroactively.
- **Both log formats parse.** Nodes provisioned at different times write
  different shapes, and one began appending `s=$status $uri` mid-deployment.
  Fields are read by name with unknown trailing tokens ignored. Verified
  against every real log on all three nodes: **98.4–99.8% coverage**, and
  every rejected line was checked to be legitimately non-billable (unsigned
  request, zero-byte response, or a truncated final write).
- **Members page**: sortable 直链 7 天 / 30 天 / 累计 columns plus 最近活跃
  from Emby's own `LastActivityDate`. Member detail gets per-node and per-day
  breakdowns. The old field stays but is labelled 旧口径（不含直链）.
- **Node side is purely additive**: one new agent file and one systemd unit.
  Nothing in nginx is touched — in particular nothing near `secure_link` or
  rate limiting — so a mistake here cannot break playback.

**Decisions**
- *Push, not pull.* The nodes' existing probe route drops query arguments
  (verified live), so a pull design would have required editing the nginx
  site that also carries `secure_link` and `limit_rate`. The reporter posts
  outward instead: all three nodes already reach the panel over HTTPS, and
  the change set on a node is two new files.
- *A separate table, not an extension of `usage_daily`.* One holds an
  estimate, the other a measurement. Merging them destroys the ability to say
  which is which — and treating the estimate as a measurement is the entire
  bug being fixed.
- *A dedicated per-node credential*, distinct from the one-shot enrol token
  (rotating the installer's credential must not silently stop accounting) and
  scoped to its own node, so one node cannot post another's traffic. It is
  never included in the node list the settings page loads.
- *Client-side sorting.* A few hundred rows are already in the browser; a
  round trip per header click would make an instant interaction depend on the
  network.

**Verification**
- 824 tests (was 780): +44. `ruff` clean.
- Parser run over every real log on all three nodes before merge.

**Next**
- Node pool management in the UI (v0.24.0).

## 2026-09-06 — three things the intake page got wrong in production (v0.22.1)
**Done**
Deployed v0.22.0 and read it against the live system. It was wrong in three
ways that no amount of tmp-directory testing would have surfaced, because all
three only appear at production scale or during a routine operation.

- **A capped listing was being subtracted.** Outstanding cloud jobs are derived
  as claims minus receipts. Both directories hold ~8k entries against a 4000
  cap, so every claim whose receipt fell outside the window counted as
  unfinished: the page reported **2103 outstanding jobs when the true figure
  was five**. Counting now uses a separate cheap path (one syscall per entry,
  200k cap) and, when even that truncates, `outstanding` is `null` and the card
  shows 未知. A partial listing cannot support a subtraction, and a confident
  wrong number is worse than an admitted unknown — this is the same class of
  error as the traffic figure that nearly cost 196 accounts.
- **The probe-loop alarm fired during a normal library scan.** A full scan
  walks one directory at a time, so it concentrates probes *by construction* —
  observed at 100% on a completely healthy server. As written, the page would
  have been red for the entire duration of every scheduled scan. Concentration
  is now only evidence of a loop when nothing is scanning; during a scan it is
  reported as expected.
- **Queue-age amber fired while the drain switch was deliberately off.** With
  suppression on, a growing refresh queue is the switch working as intended.
  Both false positives train an operator to ignore the colour, which costs more
  than the alert was ever worth.
- Refresh queue depth is now exact regardless of how deep it gets: it is a
  headline number, while only the handful of rows actually rendered are parsed.

**Decisions**
- *Separate counting from listing.* They have different failure modes:
  truncating a display list drops rows nobody misses; truncating a set a count
  is derived from invents work that does not exist.
- *Suppress rather than downgrade.* Both false positives keep their row on the
  page at 灰 with the reason stated, instead of disappearing — the operator
  should still see that concentration or queue growth is happening, just not be
  told it is a fault.

**Verification**
- 780 tests (was 775); `ruff` clean. Each fix has a test pinning the exact
  production observation that motivated it.

**Next**
- Direct-link traffic accounting (v0.23.0).

## 2026-09-06 — intake pipeline on one screen (v0.22.0)
**Done**
- **A new 入库流水线 page answers "why has nothing arrived?" without a shell.**
  A file becomes watchable only after a chain of independent steps — download,
  staging, cloud upload, refresh queue, notification — each a separate process
  with its own state directory and no view of the others. When nothing shows
  up, the fault could be an idle download queue (fine), a stalled upload lane,
  a refresh queue suppressed hours ago, or a media server re-probing one
  directory in a loop. Answering that meant opening shells on three machines.
  Now it is one screen with a red/amber/green verdict at the top.
- **The verdict is conjunctive where a single signal would lie.** "No new item
  for 90 minutes" is a quiet night, not a fault; it only turns red when
  notifications are *also* waiting, because that combination is the one that
  means work is stuck rather than absent. A test pins this specific false
  positive, since a light that cries wolf overnight is a light nobody reads.
- **Probe concentration is the loop detector.** A healthy server probes many
  files across many directories; a wedged one probes the same handful forever.
  Only the grouped view separates those, so probe lines are aggregated by their
  first two directory levels and the top share is compared to a threshold.
- **"Unknown" and "zero" are never conflated.** Every section reports its own
  availability, and a missing directory, a truncated JSON file, an unrecognised
  log format and an unreachable media server each degrade alone. This page is
  read during incidents — exactly when parts of the system are broken — so a
  card that renders 0 for a directory it could not open would be worse than
  useless. Nine tests cover those paths specifically.
- **Collection runs on the plugin timer, not per request.** One snapshot walks
  several thousand files, tails a large log and makes three media-server calls.
  Once a minute that is fine; on every page load of an auto-refreshing page it
  would put that cost on a server already struggling. The API serves the last
  snapshot with its age attached, a failed collection keeps the previous one
  rather than erasing it, and 立即采集 forces a fresh pass.
- **Every path is configuration.** The repository carries no deployment layout:
  seventeen optional env keys, all empty by default, so an unconfigured install
  shows honest "未配置" cards instead of failing. Tests build a whole fake host
  under tmp_path.
- The nav guard in `test_plugins.py` now derives its script list from
  `index.html` instead of naming two files, so a page added in a new file
  cannot silently escape the check. It caught this page before the first
  commit — which is what it is for.

**Decisions**
- *Cached snapshot over live collection.* Freshness is bounded and labelled;
  the alternative charges an incident-time page against a sick media server.
- *Emby log tailed client-side.* The log endpoint ignores `Range` and returns
  the whole file (verified against the deployment), so the response is streamed
  and only the last 512 KB retained — bounded memory without server support.
- *Task matched on `Key`, not name.* Three tasks have "scan" in their display
  name and the name is localised; the key is stable. Tested against all three.
- *Downloader auth is lazy.* The API is commonly bound to loopback with auth
  off, so a login is attempted only after a 401/403 rather than unconditionally.
- *Zero-byte files excluded from lane sizing.* Lanes are pre-created with
  placeholder markers; counting them makes an idle lane look busy.

**Verification**
- 775 tests passing (was 722): +53 for this feature. `ruff` clean.
- Boots in mock mode; `/api/intake` returns a fully populated snapshot with no
  credentials configured.

**Next**
- Direct-link traffic accounting (v0.23.0): `members.traffic_used_bytes` covers
  only 7 days and misses direct-link bytes entirely, so it cannot be trusted
  for any decision about an account.

## 2026-09-05 — navigation grouped by task, and no more blank pages
**Done**
- Navigation regrouped by what the operator is doing rather than by which
  subsystem implements it. Invite quota and claim approvals used to sit under
  "Telegram" because the bot delivers them, and requests under "operations"
  because they are a business feature — so finding either one meant knowing the
  implementation first. Everything about *who may watch* is now under 成员,
  everything about *what there is to watch* under 内容.
- 自动化 no longer holds a single item: the plugin centre and the host task
  monitor are both scheduling, so they share a group. 审计日志 moved beside the
  other two forensic views under 安全 — all three answer "what happened".
- Every page now paints a placeholder before its first await. Nine pages in
  app.js had none, so a slow request left the previous page on screen and a
  click read as having done nothing. 23 of 24 pages covered; the last one
  renders synchronously and has nothing to wait for.

**Next**
- Split `PAGES.settings` (164 lines, seven cards in one function) so editing
  one field does not re-render the whole page.

## 2026-09-05 — media requests, uploader claiming and admin commands
**Done**
- **A request names a film, not a string.** Members send a TMDB link or id;
  free text is refused rather than guessed, because a wrong id is invisible
  until an uploader has spent an evening on the wrong title. The id is also
  what makes two people asking in different words one request: the partial
  unique index on `(tmdb_id, media_type) WHERE status IN ('open','claimed')`
  is the mechanism, and `create()` catches the IntegrityError to answer
  "somebody already asked, it is being handled".
- **TMDB is optional and stays optional.** The owner has no key. With none,
  `lookup()` returns None *without opening a socket* and the request is stored
  under a `#12345` placeholder. A request feature that refuses requests until
  a key is configured is a feature that is switched off. Lookups are cached
  for an hour and hand out copies, so a caller editing the dict it got back
  cannot poison later lookups.
- **One claimer, decided by the database.** `claim()` is
  `UPDATE ... WHERE status='open'` and trusts the rowcount. Read-then-write
  would let two uploaders who tapped at the same instant both believe they
  own the job — the same duplicated 40GB the deduplication above prevents.
  The loser is told who won.
- **The fan-out can be taken back.** Each uploader gets their own message and
  its id is stored in `request_notices`; on a claim, every other message is
  rewritten to "已由 X 接单" with the button removed. A live button on a job
  that is gone is how two people start the same download. This also forced a
  fix to the callback handler: the blanket `answerCallbackQuery` is now
  skipped for `req_*`, because a query may only be answered once and acking
  first swallowed the loser's alert entirely.
- **The quota counts refusals.** `request_used` is charged at creation in the
  same transaction as the insert, so a rejected request still spends the
  slot; deriving remaining allowance from open rows would refund every
  refusal and let a member ask for unavailable titles forever. The month key
  is compared on read, so a rolled-over month is correct the first time they
  ask rather than whenever a job next runs.
- **Only the claimer closes it** (or an admin). Otherwise the requester is
  told their title was handled by somebody who never touched it.
- **Thirteen admin commands, gated on the `admin` role**, re-read on every
  command *and* again when a confirmation is tapped — a dialog can sit on
  screen across a demotion. There is deliberately no separate list of
  privileged Telegram ids: a second source of truth would eventually disagree
  with the one the panel already uses to decide who may log in. `/rm`,
  `/renewall` and `/scoreall` show what they are about to do and do nothing
  until a button is pressed; `/rm`'s preview names the cascaded inviter,
  which is the account nobody typed.
- **`/gift` routes through a new `ShopService.grant()`** rather than
  reimplementing the four grants. An admin's "+50GB" and a purchased "+50GB"
  have to be the same write or the two paths drift.
- **The whitelist group is ensured on every boot**, unlike the starter groups
  which seed once. `/prouser` names a specific group, and that command must
  not fail on a database whose owner tidied their group list — but an edited
  whitelist group is left exactly as they left it.

**Verification**
- 722 tests passing (was 480): +42 TMDB, +49 requests, +97 admin commands,
  +27 bot request flow, +18 groups, +7 digest card, plus the existing plugin
  and telegram suites updated. Every new behaviour is asserted from both
  sides — including that a refused command wrote nothing.
- `ruff check app tests` clean; `node --check` clean on both bundles; all 24
  NAV ids resolve to a `PAGES` entry.
- Two gaps found by the tests and fixed in the code rather than the test:
  `lookup()` promised never to raise but only guarded inside `_fetch`, so a
  transport error escaped to the member's request; and the TMDB key was
  reachable through both browser-facing settings endpoints until
  `integration_public()` was split out.

**Next**
- No way to search TMDB by title from the bot; the member has to find the id
  themselves. A search step would need paging and disambiguation in chat.
- Requests are not linked to the import pipeline, so "done" is an uploader's
  word rather than an observed library change.

**Open questions**
- Should a rejected request refund the slot after all? It currently does not,
  which is right for "no source exists" and arguably harsh for "uploader was
  busy". Splitting the two would need a second refusal reason.

## 2026-09-05 — points: ledger, check-in, transfer, shop and the backpack
**Done**
- **The balance is the ledger, not a column.** `points_ledger` is append-only
  and `balance()` is a `SUM` over it. A stored balance and a ledger are two
  sources of truth that eventually disagree, and when they do there is no way
  to tell which one lied. Deriving it means a wrong balance is always a wrong
  row, and a row can be found and reversed. `balance_after` is written as a
  witness for audits; nothing reads it to answer "how much do they have".
- **Nobody goes into debt.** Spending more than the balance raises before
  anything is written. A negative balance is state the panel would then have
  to display, explain and collect.
- **Transfers and redemptions are one transaction.** Debit and effect are
  written under a single lock. A member charged for a reward that never
  arrived is the failure that ends trust in the whole feature, so it is made
  structurally impossible rather than unlikely — and it is tested by
  sabotaging the second half and asserting the first rolled back.
- **Check-in and transfer are plugins**, so the operator gets a switch and the
  bot keyboard follows it: a button for a disabled feature promises something
  and then explains why it cannot. Both act when a member taps, not on a
  timer — awarding a check-in on a schedule would mean the panel deciding that
  someone showed up — so `run()` only reports. The `checkins` primary key
  `(member, day)` is what makes a double tap impossible, rather than a check
  that has already passed by the time the second write lands.
- **The streak bonus is capped.** At +5/day an uninterrupted year is 1800
  points of pure consistency, and the top of the ledger runs away from
  everyone else. A missed day resets to 1, not 0: they did check in today.
- **Transfer fees are destroyed, not collected.** A treasury account would
  have to belong to someone, and "who may spend the fees" has no good answer
  on a server run by one person. The daily cap is the control that matters: it
  is what limits the damage when an account is taken over.
- **The shop is data.** Four `kind`s map to the four things the panel can
  already grant (traffic, days, bandwidth, invite slots); price, size, stock
  limit and visibility are rows an operator edits, so a promotion is a form
  submission rather than a release. Bandwidth boosts are refused on an
  already-unlimited account *before* charging — billing for a no-op is the
  thing a member notices first. Seeded items ship **disabled**; a live default
  catalogue would sell at prices nobody chose. Orders outlive their item, so
  "why does this member have 500GB extra" stays answerable.
- **Bot menu is two levels.** The flat menu grew a row per feature and a
  member looking for their expiry date had to read past invite codes.
  Now 我的信息 / 🎒 背包 are the entry points, with status, points, lines,
  devices, stats and password below the first, and invites, shop and
  redemption history below the second. The recipient of a transfer is told:
  a balance that silently changes is indistinguishable from a bug.

**Verification**
- 480 tests passing (was 379): +30 ledger, +28 shop, +23 plugins, +20 bot.
  Every refusal is asserted from both sides — that it was refused, and that
  nothing was written.
- `ruff check app tests` clean; `node --check` clean on both bundles; all 23
  NAV ids resolve to a `PAGES` entry. Migration verified against a simulated
  v0.19 database: new tables appear, existing rows survive, old accounts
  start at zero and can earn.
- Two bugs found while writing the tests and fixed in the code rather than
  the test: the points ranking was unreachable whenever the stats service was
  missing (the method returned early), and the recipient notification
  depended on a `MemberService.get` the bot's test double lacked.

**Next**
- No way yet to earn points from watching; check-in is the only faucet
  besides operator adjustment.
- The shop cannot express stock limits across all members, only per user.

**Open questions**
- Should redemptions be refundable by an operator? Currently no — the grant
  is already applied, and reversing traffic already spent is not meaningful.

## 2026-09-05 — registration channels, the invite tree and cascade delete
**Done**
- **Three registration channels replace one global switch.**
  `registration_enabled` could only be open to everyone who found the bot or
  closed to everyone including the people the operator wanted in. It is gone,
  replaced by `allow_admin_grant` / `allow_invite` / `allow_redeem`, each
  requiring something the operator issued: a pre-authorised Telegram id, an
  invite a member spent a slot on, or a card carrying its own group and
  duration. An old stored `registration_enabled=False` migrates to all three
  off, so an operator who had closed the door does not find it open after an
  upgrade.
- **resolve() decides, consume() spends, account creation happens in
  between.** This ordering is the whole design of `registration.py`. A
  credential burned before the Emby account exists is a credential the member
  loses when their chosen username turns out to be taken — they paid and got
  nothing. `consume()` is guarded in SQL (`WHERE uses_left > 0`,
  `WHERE status='unused'`) rather than by a read-then-write, so two chats
  racing for the last use of a code cannot both win.
- **The invite tree.** Members carry `inviter_id` / `register_via` /
  `register_at` / `invite_quota`. `register_via='legacy'` is the honest label
  for the several hundred accounts that predate the bot; inventing a channel
  for them would make the source breakdown a fiction.
- **Cascade delete, one level only.** Deleting a member also deletes whoever
  invited them — an invite is a warranty, not a favour — but the cascade stops
  there. Walking the chain would let one bad account take out an unbounded
  line of members above it, and nobody clicking delete on a single row is
  asking for that. The two removals are audited under *different* actions
  (`member.delete` vs `member.delete.cascade`, the latter naming who it came
  from), because the operator never asked for the second one. Bulk delete
  stays unavailable for exactly this reason.
- **The preview is the promise.** `delete_preview()` feeds the confirmation
  dialog and is asserted against the real deletion in tests: an operator told
  "this removes 1 account" who loses 2 will never trust the dialog again.
- **Redeem cards** get a management page — generate in batches, mask in the
  list, reveal on click, revoke, export CSV. A spent card cannot be rewritten
  as revoked: history is what the member was actually given. The audit trail
  records how many cards were minted, never their values, so a log reader
  cannot harvest unsold stock.
- **Member page reworked** into a product back-office: total / active /
  suspended / new-today, filters for channel, TG binding, expiry and inviter,
  and columns for provenance and downstream count. Invitee counts and inviter
  names are two queries for the whole page, not two per row. "Create Emby
  account" is gone (owner decision): accounts arrive through a channel, and a
  panel-made one has no inviter, no channel and no chat behind it.
- **A v0.13-shaped `redeem_codes` table is renamed aside, not dropped.**
  `CREATE TABLE IF NOT EXISTS` is a no-op against an existing table, so the
  old shape would have survived and broken every query written against the new
  columns. Renaming keeps cards an operator may have sold; dropping them
  cannot be undone. Re-running the migration archives nothing further.

**Verification**
- 379 tests passing (was 285): +34 registration, +30 cascade/migration,
  +19 redeem, +15 bot flow. Every new behaviour has a positive and a negative
  case — notably that a failed account creation spends nothing.
- `ruff check app tests` clean; `node --check` clean on both bundles; every
  NAV id resolves to a `PAGES` entry.

**Next**
- The bot does not yet echo a user's numeric Telegram id on `/start`, which is
  what the pre-authorisation page tells the operator to ask for.
- Invite quota is granted by hand; no rule yet that earns slots automatically.

**Open questions**
- Should a cascade-deleted inviter be notified, or is silent removal correct?
  Currently silent — the operator is the one who knows why.

## 2026-09-05 — every scheduled job becomes a plugin
**Done**
- Plugin framework. A plugin declares what it is, what it can be configured
  with, and how to run; the card, the form, the schedule and the run history
  all derive from that declaration. Adding a job is adding a file, not editing
  the front end. Config lives in the settings store under `plugins.<id>`, run
  history in SQLite (`plugin_runs`) because it is append-heavy and the settings
  document is rewritten in full on every save.
- A plugin that raises never takes the scheduler down. The failure is recorded
  on that plugin's card and the loop moves on — the alternative is one bad
  plugin silently stopping every other job.
- Five built-in tasks: group audit, inactive cleanup, viewing report, rankings
  post, expiry reminder. **None of them can delete an account.** The strongest
  action is suspension, which is reversible from the member page; deleting a
  member takes their history and, in a household, other people's access with
  it, and that is not a decision a timer should make.
- Escalation is gradual where it acts at all: group audit and inactive cleanup
  notify first, start a clock, and only suspend after a configurable grace
  period. Someone who comes back has their clock cleared, so leaving twice does
  not get them suspended off a stale note.
- `telegram_notify_loop` is deleted, not disabled. It kept its own day-key for
  the ranking post, so running it alongside the plugins would post the
  leaderboard twice. For the same reason `rankings_*` and `notify_expiring*`
  are gone from the Telegram settings: two switches for one post is how it goes
  out twice, or stops because the wrong one was flipped.
- Upgrades keep working: `migrate_legacy_telegram_jobs()` carries the old
  settings onto the new cards before the scheduler starts — same hour, same
  chat — then drops the legacy keys in the same write, which makes it
  idempotent. Config already set on a card always wins, so the migration cannot
  overwrite a deliberate edit.
- Two framework fixes found while writing the built-ins. A daily plugin that
  declares an `hour` field now schedules on the *configured* value, otherwise
  the field is decoration and the card lies about when the job runs.
  `Plugin.due_today()` lets a plugin add a calendar condition (weekly on
  Monday, monthly on the 1st) without teaching the scheduler about every
  calendar; it gates scheduled runs only, so the manual button can still test a
  weekly report on a Wednesday.

**Panel**
- New 自动化 → 任务中心 page, generated entirely from the plugin payload:
  switch, auto-rendered form per field kind, save / run now, last result with
  timing and a readable summary, and the last ten runs on demand. Category tabs
  are in place with 积分 showing an empty state, so PR-3 adds plugins rather
  than a page.
- 立即运行 saves first and ignores the enabled switch: the button exists to try
  a job *before* switching it on, and running last-saved values instead of
  what is on screen is not what "试一次" means.
- New 安全 group: 访问拦截 (rules, per-rule enable, block log with the reason
  and rule that matched) and 共享检测 (status plus findings, captioned to say it
  only records — a household on Wi-Fi and mobile data looks identical to a
  shared account, so acting on it would lock out paying members).
- A successful 测试连接 now switches the bot on if it was off, and says so. The
  owner tested the bot, read 连接成功 as "it is running", and walked away from
  a stopped bot. Verification proves the credential works, so there is nothing
  left to decide.
- Deleted the duplicate Telegram form on the settings page. Two forms writing
  the same settings meant whichever page was saved last silently reverted the
  other; settings now links to the bot page instead.

**Tests** — 214 → 285.
- `test_plugins.py` covers coercion per kind from both sides, duplicate ids,
  unknown categories and field kinds, unknown config keys being dropped, a
  refused save leaving the previous value intact, failures being recorded
  rather than raised, concurrent runs being refused, and the scheduling rules
  (disabled skipped, interval respected, daily once per day, configured hour
  winning, `due_today` vetoing and a raising `due_today` not breaking the tick).
  Each built-in has both an acting and a non-acting case.
- Two guards on the front end that had no coverage before: every NAV id must
  have a `PAGES` handler (a mismatch renders 页面不存在 and reads as a broken
  deployment), and only one form may own the bot credential field.

**Next**
- PR-2: media requests. `media_requests` is already in the schema, including
  the partial unique index that makes the same title requested twice while open
  one request rather than two.
- PR-3: points plugins into the tab that is already there.
- Account deletion still has no home. Inactive cleanup deliberately stops at
  suspend; if deletion is wanted it needs an operator-reviewed queue showing
  what else goes with the account, not a timer.

## 2026-09-05 — Telegram bot, and it knows who it is talking to
**Done**
- Menu-driven bot over long polling. A webhook would need a public HTTPS route
  into the panel; polling reaches out instead, so the panel stays reachable
  only from where it already was.
- Two audiences, one entry point. The keyboard is chosen from binding state on
  every render: a guest is offered only a way to link an account, a linked
  member lands on their own status. A fixed keyboard would give half of them
  dead ends.
- Binding uses a 6-character one-time code issued from the panel, valid ten
  minutes, single use, and re-issuing invalidates the previous one. The bot
  never asks for an Emby password: a chat transcript is not a safe place to
  type one.
- One chat speaks for one member, enforced by a partial unique index. Rebinding
  detaches the previous holder and says so in the audit trail — silently moving
  a link would leave the old member believing they still get notifications.
- `bot_token` is stored like the Emby API key: masked on read, `__KEEP__`
  sentinel on save so an unretyped field cannot wipe it, and the audit line
  records *that* it changed, never what to. It is a bearer credential; anyone
  holding it can read every message the bot receives and post as it.
- Daily expiry reminders to linked members, keyed by day rather than by an
  interval so a restart cannot fire the same reminder twice.
- `members` gained `tg_user_id` / `tg_username` / `tg_bound_at` via the
  idempotent column migration, plus `find_by_telegram`, `bind_telegram`,
  `unbind_telegram` and `expiring_within`.

**Also in this branch: member list gets selection and batch actions**
- Checkbox column plus a bulk bar that only appears once something is ticked:
  a row of buttons above an empty selection invites a click that cannot do
  anything.
- `POST /api/members/bulk` with renew / activate / suspend / reset-traffic.
  Each id is attempted independently and failures are named, because partial
  success is the normal case: a member can be deleted in another tab while the
  operator is ticking boxes, and failing the whole batch would make them redo
  work that already succeeded.
- Deletion is deliberately absent from the batch path. A mis-click on a
  checkbox column is easy, and bulk delete is the one action with no way back.
- Renew days are bounded 1–3650 server-side, so a typo of an extra zero cannot
  hand out a decade of access.
- One audit summary line per batch carrying `ok=`/`failed=`, so a 200-member
  action is traceable as one operator decision rather than only as 200 rows.
- Telegram column shows who can actually be reached, with per-member
  bind-code and unbind buttons.

**Also in this branch: shared-account detection**
- `SharingDetector` rides along with the usage sampler, which already holds the
  only live view of who is playing from where, so detection costs no extra
  Emby calls.
- The signal is *distinct networks playing simultaneously*, not session count.
  Finding concurrent sessions is easy; the value is in not crying wolf, because
  an operator who stops reading alerts is worse off than one with none:
  - sessions from one address are one place, however many devices
  - addresses inside a /24 (or /48 for v6) are one place too, so a household
    behind NAT or a dual-stack router is not split into several
  - a network must hold playback for 90s before it counts, so a wifi-to-mobile
    handover that briefly overlaps the old session does not register
  - a network that stops playing is forgotten, so moving house does not
    accumulate places forever
- One finding per account per hour. Repeating the same alert every 15s tick
  would bury the real ones.
- Findings are recorded for a person to judge. Nothing is suspended
  automatically: the cost of being wrong is locking out a paying member over a
  VPN reconnect. A test asserts the class exposes no suspend/block/kick path.
- Fixed while testing: `_last_reported` defaulted to `0.0`, which conflates
  "never reported" with "reported at the epoch". It only worked because a real
  clock is a large number.
- Also fixed: `usage.py` used `contextlib.suppress` without importing it. The
  module imported fine; it would only have raised the first time detection
  actually fired.

**Also in this branch: access rules on the playback edge**
- Two rule kinds, both evaluated against the request asking for media:
  `client` (regex against User-Agent) and `network` (single address or CIDR,
  v4 and v6).
- **Country-level rules are deliberately absent.** They need a GeoIP database
  this host does not carry, and a rule that silently matches nothing is worse
  than no rule at all.
- Fail-open throughout. An empty rule set, a stored pattern that no longer
  compiles, a malformed address, an exception inside evaluation — every
  uncertain outcome resolves to allow. The panel sits on the media path; if a
  rule bug can deny playback it is worse than not being there.
- Excluded users bypass every rule, so one bad regex typed at 3am cannot end
  access for the person who would have to fix it.
- An explicit `allow` wins over any `deny`, so one exception can be carved out
  without rewriting the deny around it.
- Patterns are validated at save time, where a person is present to read the
  error, never at match time on the playback path.
- Rules run *before* routing: a denied request never causes a node to be
  selected or a signature to be minted.
- Refusals are recorded with agent, address (port stripped) and matched rule.
  A block that leaves no trace is indistinguishable from a broken node, and
  the operator ends up debugging the wrong machine.

**Reworked before release: the bot registers, it does not hand out codes**
- Registration creates the Emby account from the chat directly. There is no
  code to copy, because the chat already proves who is asking: the Telegram id
  *is* the identity and is recorded as owner at creation time. Passwords are
  generated and shown once, never typed into a transcript.
- That leaves exactly two cases a requester cannot self-prove, and both go to
  an approval queue instead: claiming an account that predates the bot, and
  moving an account to a different Telegram id.
- Every gate is re-checked at creation, not only when the conversation began:
  a slot can fill or registration can close while someone is still typing a
  username. A test covers exactly that race.
- Group requirement for registration, with the lookup failing *open*: Telegram
  being unreachable, or the bot not being an admin of the group, must not
  silently close registration for everyone.
- Group audit reports who has left, and never acts. Leaving a chat is not the
  same as ceasing to pay.
- Daily rankings (top viewers by hours, top titles by plays) both in-bot and
  as a scheduled post to a group.
- Telegram now has its own nav section — bot settings, approval queue, group
  audit — because scattering them through "settings" and "members" made each
  one hard to find.

**Two bugs caught in the pre-release review**
- The scheduled ranking post had settings and an endpoint but was never wired
  into the background loop: turning it on did nothing. Expiry reminders and
  rankings now track their own send-day separately, so a restart between the
  two cannot cancel whichever has not gone out.
- `audit_group_membership` walked `members.list()`, which caps at 500 rows. A
  larger install would have skipped everyone past the cap and still reported
  "all present". Added `linked_telegram()`, unpaginated. An audit that
  under-reports is worse than none, because it is believed.

**Next**
- Country rules once a GeoIP source exists.
- Access-rule and sharing-finding UI pages.

## 2026-09-05 — dashboard shows the library, not just counters
**Done**
- Dashboard renders a poster wall of recent additions, plus playback cards
  carrying artwork, viewer and progress. The panel managed a media library
  while showing none of it; a row of counters gave no sense of what was
  actually arriving or being watched.
- New `GET /api/emby/latest`. Asks Emby for whole titles only (`Movie,Series`):
  a show that just gained twelve episodes would otherwise fill the wall with
  one series and bury everything else added that day. Limit is clamped to 24
  server-side and the result cached 60s, so the 30s auto-refresh does not
  re-query on every render.
- Sessions now carry `ItemId`, `ItemType`, `ProductionYear`, `Genres`,
  `Overview`, `RunTimeTicks`, `PositionTicks`, `ProgressPercent`. Without
  `ItemId` a card can only print a title where the poster belongs.
- `ProgressPercent` is `None` when runtime is unknown, never `0.0`. A live
  channel reports no runtime, and an empty bar is indistinguishable from a
  session that just started, so the UI omits the bar instead of lying.
- Artwork is addressed through the existing cached-image route, never Emby
  directly. A warm wall costs Emby one list query and nothing more; the
  metadata DB just moved off spinning disks and should not be hit per tile.
- Entries with no Primary image tag are dropped from the wall rather than
  rendered as grey holes in the grid.

**Next**
- User-management pages: the next feature focus.

## 2026-09-05 — dark console theme, and room for artwork
**Done**
- Panel is dark by default. It runs on a second monitor for hours next to a
  media player; a bright white sheet was the wrong default, and it made poster
  art read as a foreign object pasted onto a form.
- Palette is a deep indigo ramp, not neutral grey: at these luminances pure
  grey goes muddy, while a slight blue cast keeps large dark areas from
  looking flat. Cyan means "current/primary" and is used sparingly; green,
  amber and red are reserved for state, never decoration.
- Token set widened so pages stop hardcoding hex: `--panel-2/-3`, `--sidebar`,
  `--topbar`, `--control`, `--line-soft`, `--text-2`, and `*-soft` fills for
  each state colour.
- New media primitives, ready for the dashboard to use:
  `.poster-grid/.poster` (2:3 ratio preserved, bottom scrim, type badge),
  `.play-row` (compact "who is watching" list) and `.play-card` (poster,
  synopsis, viewer, elapsed/remaining).
- Fixes that only show up on a dark surface: native `select` dropdowns were
  rendering white, focus rings were invisible, and progress bars now carry a
  gradient so a nearly-empty track still shows direction.
- Styling only. No markup or JS touched: all 85 previously defined classes are
  still defined, 20 added, none dropped.

**Next**
- Wire the dashboard to `.poster-grid` and `.play-card` — done in the entry
  above; the existing image cache turned out to already cover the load
  concern that was blocking it.
- Then the user-management pages, which are the next feature focus.

## 2026-09-05 — dispatch follows the wire, and hot titles spread
**Done**
- `StreamNode.bandwidth_mbps`: a node's real link ceiling, headroom already
  deducted. `0` keeps the previous stream-count-only behaviour.
- `NodeState.utilisation()` now takes the worse of stream-count load and
  egress-against-ceiling. Ten streams on a 48-capacity node read as 21% while
  five direct-play 4K clients had already filled a 1 Gbit pipe; the wire now
  gets a vote.
- `Scheduler.SPREAD_MARGIN` (0.15): affinity still pins a title to a node for
  cache locality, but once the preferred node is measurably busier than the
  quietest peer the request goes to the quiet one. Without this a popular
  title collected every viewer on one machine while peers idled.
- New `reason` value `affinity-spread` so the dispatch log says why.
- `tests/test_dispatch_bandwidth.py`: saturated link reads busy, light streams
  are not talked down, nodes without a ceiling are unchanged, hot titles move,
  cold titles stay put under jitter, a fully saturated fleet still answers.

**Next**
- Expose `bandwidth_mbps` in the node editor UI (currently settings.json only).
- Consider deriving the ceiling from a periodic measurement instead of a
  hand-entered number.

## 2026-08-30 — per-user rate cap actually holds (panel MB/s + node nginx)
**Done**
- Panel bandwidth field is MB/s, matching the live speed column. Stored
  column stays kbps for Emby `RemoteClientBitrateLimit`.
- Saving a group/member cap drops the signed-URL cache and stops in-flight
  sessions so the next 302 carries the new `r=`.
- Node nginx template: HTTP/1.1 (no multiplexed Range streams), one live
  connection per member, no `limit_rate_after` burst.
- Already-302 viewers are labelled node speed (0 while the probe catches
  up) instead of the sampler `≈` bitrate guess.
- Probe user/egress window 3s -> 8s so a buffer burst does not read as a
  different movie every refresh.

**Next**
- ruff + pytest, PR, tag, deploy panel, apply nginx on the live node.

**Open questions**
- Uncapped (`r=0`) still means nginx `limit_rate 0` = unlimited. That is
  the operator choosing no cap, not a bug.

---

## 2026-08-29 (8) — 运营中枢 UI + membership backend gaps (v0.10)
**Done**
- Panel pages for members / plans / invites / stats / storage / audit. NAV
  entries no longer point at unimplemented views; `PAGES.users` is gone.
- Public invite redeem page at `/invite/{code}` (no admin auth).
- Dashboard cards for members, MRR, 即将到期, 超额.
- Settings page: membership sampling/enforcement + image-cache size/hit-rate.
- Node add flow is name (+ optional capacity) only; install command polls
  until the node reports home; enroll token can be rotated.
- Nodes pick global mounts instead of pasting rclone.conf; legacy inline
  config is labelled 旧式配置 with a migrate button.
- Backend gaps closed: HTTP 409 when deleting an in-use plan or remote;
  invite redeem rate limit; `max_devices` refused + mid-stream kick;
  enroll report + rotate; `delete_emby` is explicit; libraries expose `id`.
- Tests: membership suite gained §7 coverage (plan 409, remote 409, public
  redeem, rate limit, weekly rollover, device cap, enroll report). Baseline
  before this session was 88 passed.

**Next**
- Reviewer commit / tag / deploy. Notification center (v0.9 leftover).

**Open questions**
- Period-over-period stats delta uses `overview(days*2) - overview(days)` as
  an approximation of the previous window; exact previous-window queries
  were not added to the stats API.

---

## 2026-08-29 (7) — storage management backend (v0.8.0)
**Done**
- Panel becomes a configuration entry point, not just a viewer: cloud remotes
  and mounts can now be created from the API instead of being hand-edited on
  the host.
- `app/modules/storage.py`: StorageManager (configparser-based remote CRUD with
  atomic writes, connectivity test, systemd unit generation, start/stop/delete)
  plus MockStorage for credential-free development.
- Settings: rclone_binary, rclone_config_path, mount_root, cache_root,
  systemd_unit_dir, systemd_unit_prefix.
- Nine /api/storage/* routes with ValueError -> 422 and other failures -> 409.
- Security gates reviewed line-by-line and verified by hand: name allowlist
  regex, realpath containment against mount root (blocks ../, absolute paths
  and nested traversal), list-form subprocess with no shell, fixed unit-name
  prefix, secret redaction on read, explicit not-configured errors.
- Implementation delegated to a coding subagent; reviewed in depth (this
  touches production writes and permission logic) before commit.
- Tests 16/16, ruff clean.

**Next**
- Storage management UI page.
- Full-replacement roadmap (own scraper/library/playback) per owner decision.

---

## 2026-08-29 (6) — scheduled task center (v0.7.0)
**Done**
- `app/modules/tasks.py`: TasksReader over a sanitized host snapshot (missing
  file / unreadable JSON fail-safe, stale after 600s) + MockTasks covering ok,
  failing-with-streak, never-run and disabled jobs.
- `tasks_snapshot_path` setting, `GET /api/tasks`, env placeholder.
- Panel page 调度中心: three stat cards (total / currently failing / disabled),
  task table (schedule, status tag, relative last-run, duration, failure
  streak highlighted) and an alert card.
- First task produced under the new split-role workflow: implementation was
  delegated to a coding subagent, then reviewed line-by-line and committed by
  the main agent. Review notes: pattern-consistent with mounts.py, all HTML
  interpolation escaped, no real identifiers, null last_run handled.
- Tests 15/15, ruff clean.

**Next**
- Host-side task collector (outside repo) exporting the sanitized snapshot.
- v0.8.0 invites & access.

---

## 2026-08-29 (5) — mount health module (v0.6.0)
**Done**
- Rewrote ROADMAP into a self-driving plan (v0.6 mounts -> v0.7 scheduled
  tasks -> v0.8 invites/access -> v0.9 reports/notifications -> v1.0 live
  import executor + UI pass); no longer waits for per-step direction.
- `app/modules/mounts.py`: MountsReader over a sanitized host snapshot,
  MockMounts for dev. GET /api/mounts.
- Panel page 挂载管理: alive/stuck/cache stat cards, per-mount table
  (kind, options, readdir latency, stuck-process count, cache usage vs
  limit, free space) and an alert list.
- Host collector (outside repo) probes readdir in a child process so a wedged
  FUSE mount cannot hang the collector, counts D-state processes per mount,
  measures VFS cache dirs, and flags a union mount missing allow_other —
  the exact failure that took the library down earlier today.
- Tests 14/14, ruff clean.

**Next**
- v0.7.0 scheduled task center.

---

## 2026-08-29 (4) — drop acquisition module, add media library page (v0.5.0)
**Done**
- Owner decision: download/acquisition management stays out of scope. Removed
  the MoviePilot adapter, all /api/mp/* routes, its settings fields, env
  placeholders, tests and the two panel pages that used it.
- New media library module: EmbyAdapter.libraries() (mock + live via
  VirtualFolders + per-library item counts), GET /api/emby/libraries, and a
  媒体库 page with stat cards + library table. Dashboard now shows library
  counts instead of subscription/download counts.
- Tests 13/13, ruff clean.

**Next**
- Fill remaining pages step by step (invites, scheduled tasks, playback
  reports, mount management) per owner priority.

---

## 2026-08-29 (3) — panel shell redesign (v0.4.0)
**Done**
- Replaced the flat tab page with a proper admin shell: grouped left sidebar
  (概览 / 工作台 / 资源服务 / 系统管理), sticky topbar with page title+subtitle,
  hash routing, 30s auto refresh, toast layer.
- Split static assets into index.html + app.css + app.js (mounted at /static);
  new /api/whoami for the sidebar identity block.
- Pages: dashboard (6 stat cards + sessions/queues/quota/alerts), 搜索订阅,
  下载任务, 网盘上片, 用户管理, 节点管理, 管线状态, 版本更新.
- Page registry (PAGES) so new modules only add one entry + one nav item.
- Tests 13/13, ruff clean.

**Next**
- Fill pages step by step per owner feedback (media library, invites,
  scheduled tasks, playback reports).

---

## 2026-08-29 (2) — MoviePilot acquisition integration (v0.3.0)
**Done**
- `app/adapters/mp.py`: LiveMoviePilot (bearer login w/ token cache + renew on
  401) and MockMoviePilot. Media recognition search, site torrent search,
  subscribe add/list/delete, push download, downloading list.
- Endpoints under /api/mp/*; panel gets a new 搜索/订阅 tab (media search ->
  one-click subscribe w/ season prompt; torrent search -> one-click download;
  subscription table w/ unsubscribe; active downloads w/ progress).
- +1 test (13 passing), ruff clean.

**Next**
- Live import executor bridging host cloud-drive workers.
- Invite codes; notification center.

---

## 2026-08-29 (1) — basic functional web UI (v0.2.0)
**Done**
- Single-file functional panel at / (auth-protected): overview (sessions,
  pipeline queues, quota, fallback, alerts), stream nodes (status + dispatch
  log + enable/disable), Emby users (create/disable/enable/password), import
  jobs (submit/progress/cancel), update tab (check + one-click apply).
- Plain functional styling only; the visual design pass stays in Phase 4.
- Tests 12/12, ruff clean.

---

## 2026-08-28 (7) — root path redirect (v0.1.1)
**Done**
- GET / now 307-redirects to /docs so the panel root is not a bare 404.
- +1 test (12 passing), ruff clean. Released as v0.1.1 to exercise the
  web-triggered update flow end to end.

---

## 2026-08-28 (6) — self-update from the web panel
**Done**
- `app/modules/updater.py`: version (git describe), check origin for newest
  semver release tag, apply update via detached helper (fetch tags, checkout,
  pip install, service restart) so the API process can die safely mid-update.
- Endpoints: GET /api/update/version, GET /api/update/check,
  POST /api/update/apply (409 when already up to date / no valid tag).
- +2 tests (11 passing), ruff clean.

**Next**
- First release tag v0.1.0 + local deployment as a systemd service.
- Live import executor; invite codes.

---

## 2026-08-28 (5) — import lane module skeleton
**Done**
- `app/modules/imports.py`: unified ImportJob lifecycle (queued/running/done/
  failed), ImportManager registry with executor delegation, MockExecutor
  simulating progress. Kinds: cloud-drive, drive-link.
- Endpoints: POST /api/imports, GET /api/imports (+state filter),
  GET /api/imports/{id}, POST /api/imports/{id}/cancel.
- +1 test (9 passing), ruff clean.

**Next**
- Live executor adapter bridging host-side import workers (sanitized IPC).
- Invite-code system.

---

## 2026-08-28 (4) — Emby user management (write ops)
**Done**
- EmbyAdapter contract extended: create_user, set_user_disabled,
  set_user_password, apply_policy (mock + live implementations).
- Endpoints: POST /api/emby/users, /{id}/disable|enable, /{id}/password,
  /{id}/policy (policy patch restricted to an allowlist of safe fields).
- +1 test (8 passing), ruff clean.

**Next**
- Import-lane module skeleton (cloud-drive importers, Phase 2).
- Invite-code system design.

---

## 2026-08-29 (3) — node provisioning, signed URLs, settings-page fix
**Owner-reported issues, all root-caused**
1. *Panel feels laggy* — `/api/emby/libraries` took 2.16s: one item-count query
   per library (N+1), re-run on every page render and every 30s auto-refresh.
   Added a shared TTL cache (libraries 120s, sessions 5s).
2. *Settings page fails to load* — **my bug, shipped in v0.9.0**: `/api/settings`
   never returned `playback`, but the page did `const p = s.playback` and then
   read `p.enabled`, throwing before anything rendered. Added the field and
   pinned the whole payload shape with `test_settings_overview_contract`, since
   this class of bug is invisible until the page is opened.
3. *Nodes are unconfigurable / "云里雾里"* — correct, and the most important
   one. The panel could register a node but never explained how to build one;
   registering a node that does not exist only produces 404s.
4. *Security* — unsigned node URLs are permanent public download links.

**Done**
- `app/modules/signing.py`: nginx `secure_link_md5` compatible signed URLs with
  expiry. Digest is computed over the **decoded** `$uri` and only the result is
  percent-encoded — the reverse order 403s every path with a space or CJK
  character, i.e. most of a Chinese library. Key rotation invalidates every
  link already handed out.
- `app/modules/provisioning.py`: renders the whole node stack from stored
  settings — rclone mount unit (VFS cache, read-only, `Before=nginx`), nginx
  vhost (secure_link, range support, autoindex off), loadprobe unit, and a
  single install script wiring them together with self-checks. Also renders the
  Caddy/nginx front-door rule that routes **only** stream paths to the panel,
  which is the missing answer to "how does emby.example.com dispatch to nodes".
  Nothing is executed and no remote host is contacted; it emits reviewable text.
- Panel serves `/agent/loadprobe.py` so the installer fetches the agent from
  the panel itself and there is exactly one copy of it in the repo.
- Settings page gained 链接安全（签名）and 接入方式 cards; node page can fetch
  its install script.
- Settings/update pages no longer auto-refresh: re-rendering mid-edit wiped
  whatever the operator was typing.

**Verified**
- Signed URL round-trip incl. CJK path; expiry and wrong-path rejection.
- Install script contains every layer (mount, VFS cache, secure_link with the
  shared secret, `user_allow_other`, certbot, probe) and no unrendered template.
- Front-door snippet diverts only `emby/Videos/.../stream`.
- 38 tests passing, ruff clean.

**Next**
- Node-side verification against a real server (ca1) once owner approves.
- Invite codes / access control.

**Open questions**
- Install script assumes Debian/Ubuntu + systemd + nginx. Other distros need
  either detection or a documented manual path.

---

## 2026-08-29 (2) — playback interception (multi-node becomes real)
**Done**
- `app/modules/playback.py`: PlaybackRouter — Emby-compatible stream edge at
  `GET /emby/Videos/{id}/{rest}`. Resolves the item's backing file via Emby,
  uses that **file path** (not the request URL) as the affinity key, and 302s
  the client to the chosen node's copy. Until now the scheduler only had the
  `/stream/` test edge, so no real client ever reached it.
- **Fail-open by construction**: disabled, transcode/HLS, missing `Static=true`,
  unresolved item, no healthy node, empty mapped path and Emby errors all fall
  through to the Emby origin. A panel bug can only mean "not accelerated this
  time", never "playback is broken".
- Operator-configurable path mapping (`strip_prefix` + `path_template`) because
  a node's media root rarely matches Emby's; `{path}` placeholder enforced.
  `GET /api/playback/preview?item_id=` dry-runs the mapping so misconfiguration
  is caught in the UI instead of as 404s in client logs.
- TTL cache (300s) on item->path lookups so a popular title starting on many
  clients does not become one Emby metadata call per client; negatives cached
  too. Cache invalidated on settings save.
- `LiveEmby.item_media_paths()` maps MediaSourceId -> on-disk path, skipping
  http(s) sources that have no local file to serve.
- Decision log (`/api/playback/log`) records reason/node/media_path per
  interception, so "why did this not accelerate" is answerable.
- Interception defaults to **off** and refuses to enable without a node.
- Panel: 播放分流 card in 系统设置 (toggle, direct-only, path mapping, preview).

**Fixed while testing**
- Mock demo nodes were fabricated in `main.py` and never entered the settings
  store, so the settings page showed 0 nodes while the node page showed 2 —
  the same panel contradicting itself, and the "needs a node" guard misfiring.
  Demo nodes now seed through the store like real ones; `_mock_nodes()` removed
  and the scheduler reads nodes from a single source of truth.

**Verified** (live mock instance)
- Real Emby path `/emby/Videos/item42/stream.mkv?Static=true` -> 302 to node.
- Affinity: same item 10/10 to one node; 30 distinct items split 17/13.
- Fail-open: m3u8, no-Static, unknown item, disabled -> all to Emby origin.
- Path template `files/{path}` -> `https://node/files/Movies/Demo/item7.mkv`.
- 28 tests passing, ruff clean.

**Next**
- Node agent: serve mapped media paths (currently the node side is assumed).
- Invite codes / access control (v0.8.0).

**Open questions**
- Node-side auth: clients get a plain node URL. Signed/expiring URLs are needed
  before this is exposed to untrusted users commercially.

---

## 2026-08-29 — settings center + affinity dispatch
**Done**
- `app/core/store.py`: JSON-backed runtime settings document (atomic write,
  mode 600, gitignored data dir). Operator config no longer lives in `.env`.
- `app/modules/settings.py`: settings service — Emby connection, dispatch
  policy and streaming nodes are all editable via API/UI and applied to the
  running process immediately (scheduler is reconfigured in place, no restart).
  API keys are returned masked only; a `__KEEP__` sentinel lets the operator
  edit a URL without re-typing the secret.
- `LiveEmby` now resolves its connection per call from the settings store
  instead of frozen env vars; added `system_info()` + standalone `probe_emby()`
  so the UI can test a connection before saving it.
- Typed domain errors (`ConfigError` / `NotConfigured` / `UpstreamError`) with
  FastAPI handlers -> 422 / 409+needs_setup / 502, so the UI can distinguish
  "you typed something wrong" from "not connected yet" from "Emby is down".
- Scheduler: added `affinity` policy (rendezvous hashing) alongside
  `least-load`. Same path always resolves to the same node, so a title is
  cached once instead of pulled from origin by every node; falls through to the
  next candidate when the preferred node is unhealthy or above the utilisation
  threshold. Dispatch log records policy + reason.
- **Fixed a real modelling bug found during verification**: the old `weight`
  field made "normalized load" an absolute stream count, so comparing it to a
  0-1 threshold always overflowed and every request fell back to least-load
  (60 distinct files all landed on one node). Replaced `weight` with absolute
  `capacity`; load is now `active_streams / capacity`, so one threshold is
  meaningful across a heterogeneous fleet.
- Panel: new 系统设置 page (Emby connect + test, dispatch policy, node summary);
  node page gained add/edit-capacity/delete and shows utilisation %.
- Tests isolated per-test via `conftest.py` (own data dir), +6 tests (22 total),
  ruff clean.

**Verified**
- Live mock instance: same path -> same node 20/20; 60 distinct paths spread
  19/22/19 across three nodes. Secret persisted with mode 600, never returned
  in cleartext; URL-only edit retains the stored key.

**Next**
- Node agent config distribution (push rclone/mount config from the panel).
- Emby PlaybackInfo middleware so real playback uses the 302 scheduler.

**Open questions**
- Panel auth is still a single HTTP-Basic admin; multi-operator accounts and
  audit logging are needed before this is commercially usable.

---

## 2026-08-28 (3) — scheduler dispatch log + probe history
**Done**
- Scheduler keeps per-node probe history (deque, ~3h at 15s interval) and a
  recent dispatch decision log (node chosen, normalized load, candidate count,
  request context). Dry-run picks are NOT recorded; real /stream 302s are.
- New endpoints: `GET /api/nodes/{name}/history`, `GET /api/dispatch/log`.
- +1 test (7 passing), ruff clean.

**Next**
- Host-side collector script (outside repo) exporting sanitized pipeline snapshot.
- Roadmap Phase 2 prep: import-lane module skeleton.

---

## 2026-08-28 (2) — pipeline overview + node probe agent
**Done**
- `app/modules/pipeline.py`: PipelineReader serves a sanitized JSON snapshot
  written by a host-local collector (real paths never enter the repo);
  staleness detection (>300s); MockPipeline for credential-free dev.
- `agent/loadprobe.py`: stdlib-only single-file load probe for streaming
  nodes — /load endpoint reporting ESTABLISHED-connection stream count and
  5s-window egress Mbps, optional bearer token.
- Wired `/api/pipeline` into the app; +1 test (6 passing), ruff clean.

**Next**
- Dispatch log + probe history in scheduler.
- Host-side collector script (lives outside this repo, on the operator host).

**Open questions**
- none new.

---

## 2026-08-28 — Phase 1 scaffold
**Done**
- Repo initialized (public), FastAPI backend skeleton.
- Config strictly from env (`.env.example` only in repo); mock/live adapter
  architecture so the whole panel runs credential-free with `MEDIADECK_MOCK=1`.
- Load-aware 302 stream scheduler: normalized load = active_streams/weight,
  health probing with failure threshold, manual disable/enable, dispatch
  dry-run endpoint, real `/stream/{path}` 302 edge.
- Emby adapter (users, active sessions) in mock + live variants.
- 5 smoke tests passing; dev workflow codified in DEVELOPMENT.md.

**Next**
- Pipeline overview module: read-only queue/quota state via a host-local
  collector script that exports sanitized JSON (keeps real paths out of repo).
- Node probe agent (single-file, deployable to streaming nodes).

**Open questions**
- Panel domain: undecided (owner: "whatever for now").
- Frontend stack decision deferred until Phase 4 UI pass.

---

## 2026-10-08 — Focused check-in interaction correction
- Add strict whole-message check-in commands in private and allowlisted group chats, using the existing verified-watch and daily-idempotent business service.
- Send independent check-in receipts instead of editing menus; keep callback acknowledgements, group actor/reply/topic isolation, and membership gates. Other menu rendering is unchanged.
- Exercise actual update dispatch for Chinese reply transfers without command entities and with Bot suffixes; preserve confirmation, admin mint, ordinary and private-transfer semantics.
- Preserve live catalogue/configuration and all prior main changes; ship through the standard PR/CI/tag workflow. Live-user Telegram messages and financial actions are not test probes.

## 2026-10-09 — v0.40.1 low-budget group games
- Bind only real forum topics, not incidental reply-chain thread IDs; keep original Bot/card/group/actor checks.
- Default poker to ante 10 and a clearly shown common 30-point budget. Support explicit `/炸金花 10 30` up to the configured 500-point ceiling; atomically freeze all players on start, keep old round snapshots, refund unused funds, never lend or mint.
- Default five-player blackwhite to 10 points. Check the creator's stake eligibility without an early debit and recheck atomically on joining. Keep choices sealed and the five-player settlement rules unchanged.
- Show required points at the game entrance without exposing private balances; add actual callback/menu, insufficient-funds, snapshot and conservation regression tests.

## 2026-10-09 — Five-card Niuniu and permanent new group envelopes
- New Niuniu rooms use separate durable records and original-card callbacks: 2–5 equal buy-ins, default 10 points, explicit `/牛牛 100` is 100 per player. Join freezes immediately; leave/timeout/unsafe recovery returns funds. Five players auto-reveal; the host may start with two. One public five-card deal, winner takes the pool, no rake/multiplier/redeal.
- J/Q/K count ten. Any three cards summing to a multiple of ten permit a bull number from the remaining two. No special hands; ties compare the largest face (A low, K high), then spades/hearts/clubs/diamonds. Preserve old three-card snapshots and callbacks solely for safe closure, not new-room creation.
- Keep the five-person blackwhite engine and cash rules intact; refresh only short waiting/result/refund/help copy and buttons without balances or internal accounting explanations.
- New envelopes persist without expiry. Preserve pre-upgrade expiry snapshots; pin only the original inline-claim message, degrade on missing rights. After the last claim stop the original card, send one independent public name/amount receipt, and unpin only that message ID. Durable delivery leases/unknown states prevent blind replay after a crash. Large receipts remain pageable without leaking account data.
- Discovery and the spendable-points board use dedicated original play panels; keep shared escrow, ledger and vector-card infrastructure and parallel live edits unchanged.
- Add optional successful-purchase receipts in existing authorized interaction groups only. Public cards contain only the public display name and purchased item name. Unique committed-order tasks isolate purchase fulfilment from delivery failures, retain unknown sends without blind retries, and survive restart. Telegram → group interactions exposes a default-off switch; disabled-period orders never create queued notices and are never backfilled. Production activation requires explicit authorization; enabling never backfills disabled-period orders.

## 2026-10-10 — Observational device-name counts (local only)
- Count exact trimmed names within each account across players; empty and generic unknown names fall back to the original DeviceId. Count a group only when at least one original ID is unblocked. Share the count across member list/detail, Bot cards and global statistics; never change original rows, per-ID blocking or concurrent-play limits.
- Add expandable name groups with all original login IDs to the member drawer. Label the basis explicitly as name grouping, not unique hardware identity; same-name physical devices may share a group. Preserve the raw devices API and expose groups as an additive detail field.
- Validate synthetic 33→2, account isolation, cross-player grouping, whitespace/unknown names, mixed/full blocking, unchanged raw records/API and Bot/statistics consistency. Desktop/mobile Chromium expands all original IDs and verifies that block requests target only the selected ID. Focused regression: 329 passed; repository lint, Python compilation and native JS syntax checks passed.
- Next: controller review/integration and separately authorized release workflow. No push, PR, deployment, production changes or external messages in this local work. No unresolved implementation decisions.
- Authorized release preparation: align the legacy admin-detail regression with the new device-group and raw-login-record labels; no implementation changes. Full local collection covered in five shards due the command execution time ceiling: 3488 passed, 56 environment-dependent skips, no failures. Repository lint, compilation, native JS syntax and an actual isolated mock uvicorn health check passed. Keep Chromium temporary paths short enough for Unix sockets.
- The existing deployment overlay was checked read-only and reproduced locally: removing the old optional short-drama module together with its callers does not block startup when preserved. It is not part of the release patch. Recheck its state and hashes immediately before any deployment.
- Publication is pending a usable authorized GitHub authentication channel. No push, PR, tag, deployment or service restart has occurred during release preparation.


## 2026-10-11 — Unified recorded viewing and accepted Progress evidence
- Preserve existing recorded cumulative viewing with deterministic source deduplication; scalar history remains cumulative-only. Member detail, account cards and personal reports share one window read model and raw-second aggregation. Existing verified scores, rankings and economic ledgers are not backfilled.
- Personal weekly reports use the previous complete Beijing Monday-to-Monday week, fixed for batch retries. Recorded sessions, title counts and seconds come from the same snapshot; unknown historical detail is not invented.
- Show sourced recent playback and observation limits, including new accounts, pending proof and unknown timestamps placed last in either recent-play sort direction. Optional read-only history failures do not block the list.
- Feed authenticated, upstream-accepted Progress through the original proof gate with bound identity, separate source baselines, report/poll deduplication and bounded credential-free diagnostics. Keep strict pause, seek, rate, stale and restart protections and traffic accounting unchanged.
- Integrated protected-main gates: 3770 tests passed, 56 environment-dependent skips and 2 subtests; repository lint, isolated mock health and actual Chromium UI passed. Source-faithful route/client fixtures are not claims of live client recovery. Unknown daily historical allocation stays an explicit remainder. Standard PR/CI/tag deployment remains mandatory.


## 2026-10-11 — Native Sessions missing playback identity
- Live native Sessions omit PlaySessionId; reuse only their existing issued and observed admission lease after current user/device/session/item matching. Explicit Sessions conflicts still fail. Recheck the binding in the same interval commit transaction, without seat writes or looser proof thresholds.
- Protect replacement leases from old Stop reports, retain report/poll priority and restart baselines, and distinguish progress verification in bounded credential-free counters.
- Add actual route and source-faithful missing-identity regressions, including wrong/absent/unobserved/guarded bindings, ambiguity, replacements, deletion, commit races, stop and restart. Original proof and traffic functions stay identical. Ship only through the standard PR/CI/tag workflow; no live playback or Bot test sends.
- Final local integrated gates: 3785 passed, 56 environment skips and 2 subtests; full lint, isolated mock health and Chromium passed. Natural live Progress acceptance is checked separately after the official tag deployment.


## 2026-10-11 — Self-claims, uncapped game stakes and active-room navigation
- Allow packet senders to claim once under the same membership/audience and atomic ledger rules as other recipients.
- Remove configured business stake ceilings from niuniu and blackwhite commands/settings; keep minimums, available funds, banker collateral and signed-integer storage safety. Existing room stakes/financial snapshots are unchanged.
- Link active-niuniu feedback to its original card in the same group/topic and retain exact guide IDs for terminal cleanup, including timeout, retry and restart recovery. Cleanup never repeats game transactions or targets other rooms.
- Direct handler/atomic packet regressions pass; align administrative browser checks with removal of the maximum-stake field. Release through existing full CI and tagged deployment; no live games or test messages.


## 2026-10-11 — Short-lived niuniu rejection feedback
- Record only confirmed Bot error replies to trusted group niuniu commands for deletion after 60 seconds. Private replies, game cards, final results and existing-room navigation keep their own lifetimes.
- Reuse the durable exact-ID cleanup implementation with an isolated niuniu job kind; leases, restart recovery and retry do not depend on the check-in switch or replay funds. No historical scan or deletion.
- Focused real-handler, cleanup and game regressions: 143 passed; lint passes. Publish through full CI and tagged deployment; no live game or test-message sends.

## 2026-10-11 — Compact self-account card
- Remove explanatory device/watch notes and personal-card keyboards; preserve factual values, unknown states and administrative detail cards.
- Group /me and /myinfo emit standalone cards with exact-ID persistent 60-second deletion, separate from personal/menu lifetimes and check-in settings. Private cards remain.
- Actual handler, clean-up timing, lease recovery, failed send, privacy and source preview regressions pass.

## 2026-10-19 — Preserve unchanged entries after node removal
- Allow only an exactly unchanged stored orphan entry through integration validation; unrelated saves and healthy-entry credential rotation remain possible without remapping or deleting it.
- Continue refusing new orphan bindings and changes to their origin, stream origin, node, restriction or credential; retain revision conflict protection and existing playback behavior.
- New regression reproduced three failures before the change; all nine new cases and 164 focused entry/whitelist regressions pass after it, with focused lint clean.
- Full lint passes. After providing the isolated browser runtime, the complete local suite passes: 4537 passed, 59 skipped, and two subtests passed. Mock startup and health remain verified.
- Release follows the normal PR/CI, merge and tagged deployment workflow; production configuration and orphan bindings are preserved.

## 2026-10-19 — Authenticated session client migration and explicit legacy applicability
- Add opt-in session Client/DeviceName/ApplicationVersion deny matching with configured group and administrator exemptions. Reuse restriction receipts and notices; never disable/delete accounts for this rule, punish failed passwords, or infer identity from a webhook/User-Agent. Preserve the separate web policy.
- Enforce on successful login/playback admission and freshly rechecked existing session samples. Reuse persistent per-session receipts/notices; definite stop refusals retry only on fresh confirmed playback with durable 30-to-300-second backoff, while unknown outcomes never blindly replay.
- Add a generic legacy synchronization helper with explicit operator-approved not_applicable reason/successor and atomic receipts. Missing configuration and active failures remain nonzero, and job acceptance is not reported as completed synchronization.
- Full lint passes. All 4635 collected tests finish across two disjoint 103-file groups: 4576 passed, 59 skipped, and two subtests passed. The stop-refusal regression fails before the fix and passes after it. PR/CI and tagged release remain required before operator configuration and retirement of the old callback; no production configuration or endpoints are included.

## 2026-10-20 — Continuous viewing with inaccurate rate reports
- Tolerate bounded arrival-time jitter only for authenticated, upstream-accepted progress reports; polling keeps its existing activity-clock validation.
- When a positive reported rate disagrees with consistently faster progress, require three bounded, mutually consistent intervals covering at least twenty seconds before crediting the current elapsed interval. Never infer or persist an actual playback rate, backfill candidate intervals, or change traffic accounting.
- Preserve identity, pause, explicit seek, stalled/rewound progress, rate-change, gap, restart and duplicate protections. Persist the original reported rate in diagnostics, mark continuity-based evidence explicitly, and leave the ledger rate unknown for these intervals.
- New regressions reproduce eleven failures before the change. All 4598 tests pass with 59 environment-dependent skips and two subtests; full lint and isolated mock startup/health pass. Release remains subject to the standard PR/CI/tag workflow and deployment authorization. Historical viewing is not rewritten.

## 2026-10-20 — Member self-hosted reverse-proxy templates
- Add a private, bound-member Bot action beside routing rules to download Nginx or Caddy configuration generated from current public origin and node mappings, without administrator, entry or node-signing credentials.
- Keep GD signed redirects on the member's own proxy while preserving raw media paths, signed query parameters, Range and WebSocket behavior; domestic-cloud redirects remain direct. Strip entry assertions and keep media authentication separate from Emby authentication.
- Explain dedicated-domain deployment, certificate/runtime requirements and validation commands. Subpath entries and Workers need their own routing and are not claimed to be covered by these templates.
- Exercise both real engines against isolated TLS upstreams, including same-origin layouts, signed 302-to-206 playback, encoded filenames, suffix ranges, tampering, POST bodies and WebSocket frames. The full local suite was covered in two groups; two stale button assertions were updated and the final affected group passes all 171 tests. Full lint passes; CI also installs both proxy runtimes. No third-party proxy has been changed or declared repaired.

## 2026-10-25 — Telegram Mini App lottery
- Integrate the approved Lucky Studio screens and 17 original emoji images into the actual member Mini App; signed unbound participation stays isolated from member APIs and administrator controls use the existing bound admin role.
- Add frozen drafts/publication, group membership checks, concurrent unique entry, once-only random settlement, atomic inventory/points/invite awards, binding-time claims and manual delivery confirmation. Recipient-bound registration qualifications preserve older gifts and reuse the existing Bot password-choice and atomic admission consumption flow.
- Persist launch/result notices and reward recovery; unknown delivery, timeouts and 5xx never blindly replay. Reuse the existing lifecycle cadence without blocking member maintenance. Document BotFather, privacy, recovery, migration and rollback requirements.
- Add per-activity frozen, default-strict association exclusion: every TG sharing a trusted IP or browser-installation signal is excluded, including the first entrant; retain administrator-only rosters and association clusters. HMAC signals are activity-scoped with a durable random database key. Explicit protected-Cloudflare mode fails closed without a trusted public IP and does not change global proxy handling. Public responses remain indistinguishable for accepted entries; no risk flags or association details leak, and real results/awards are not fabricated.
- Full lint and JavaScript syntax checks pass. Original full-suite coverage remains 5016 passed, 79 environment/opt-in skips and two subtests across two disjoint 114-file groups. After the risk changes, 719 tests in 32 affected files pass, including 45 original lottery tests, 37 association tests and three shipped-UI Chromium flows. Isolated mock startup/health and static resources pass.
- Authorized operator acceptance remains: enable the documented trusted-IP mode only behind the verified protected ingress, preserve the HMAC table in consistent database backups, and verify real Telegram group delivery/registration. Runtime Main Mini App checks remain enforced. No real announcements, push or deployment were performed.
