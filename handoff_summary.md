# Sentinel Handoff Summary

Use this file as continuity across chats. At the **start** of a new session, ask the assistant to read this file, continue from **Current Status**, and update this file before wrapping up.

---

## Project

- **Name:** Sentinel Home  
- **Repo:** `https://github.com/billerl/sentinel-home.git`  
- **Primary branch:** `main`  
- **Clone path:** `git clone … && cd sentinel-home` (repo folder name `sentinel-home`)

---

## Current Status (October 2026 restructure — supersedes the Qt notes below)

- **Headless engine.** The PySide6 GUI was removed. It only ever ran invisibly under `xvfb-run`.
  `main.py` → `sentinel/engine/engine.py` (`Engine`) → one `CameraPipeline` thread per camera
  profile (`sentinel/engine/camera.py`). The web viewer is the UI; Telegram is the remote control.
  Feature glue lives in small classes the engine builds and hands what they need (late-starting parts such
  as `presence`/`packages`/`audio` as lambdas, so tests can swap them): `Engine.family`
  (`sentinel/engine/family.py`: phones, pets, places, the Family/Timeline pages) and `Engine.news`
  (`sentinel/engine/news.py`: package, recap, routine and weather messages to every unpaused chat).
  `Engine.cars` (`sentinel/engine/cars.py`): the Vehicles page, the "whose car is this?" and "Wrong car?"
  Telegram buttons, and the driveway's arrive/leave events and car statuses.
  Engine code uses only Telegram's public methods (`is_paused`, `unpaused_chats`, `commands_help_text`).
- **Deploy:** `sentinel.service` runs `xvfb-run venv/bin/python main.py`. Xvfb is no longer
  needed, but the unit still works with it. To deploy without sudo, SIGTERM the python process;
  systemd restarts it in about 10 s, and SIGTERM finalizes in-progress clips.
- **Web viewer:** listens on `127.0.0.1:8088` only and is reached through the Cloudflare tunnel.
  - `/`: live grid plus the motion timeline and clip player.
  - `/zones`: zone/line editor. It uses `/api/config/cameras`; POSTs need JSON plus the `X-Sentinel-Request: 1` header.
  - Cameras get opaque per-process ids, so RTSP URLs never reach the browser.
- **Recordings:**
  - Files are `recorded_videos/YYYY-MM-DD/<camera-ip>_HHMMSS_ms.avi`, indexed in `recorded_videos/recordings.db` by `sentinel/recordings/store.py`.
  - Retention: 30 days, plus a low-disk safety net that always keeps the last 24 hours.
  - Clips are recorded clean, with no overlays, at the camera's real fps.
  - Browsers get H.264 MP4 converted on demand with the bundled ffmpeg (`imageio-ffmpeg`).
- **Motion quality:**
  - Analysis runs at 320 px width.
  - MOG2 shadows are thresholded away, and frames where more than 45% of the picture changes are ignored.
  - Motion must persist for 3 frames.
  - Zone test: the bottom-centre point is in the zone, or the box overlaps it by at least 30%.
- **Cameras** (IPC-D3E43WD-S): main streams were set to 2560x1440 H.264 at 4 Mbps (not used yet).
  Substreams are 640x360 at 12 fps and are used for live view and detection.
- **HD clips** (`sentinel/recordings/hd_recorder.py`):
  - ffmpeg copies each main stream into 2 s **Matroska** segments in `/dev/shm/sentinel-buffer/<ip>`.
  - MPEG-TS segments from these cameras segfault the bundled static ffmpeg 7.0.2 when read back.
  - Finished clips are joined into `<clip>_hd.mp4` with 5 s pre-roll and 3 s post-roll. `recordings.hd_path` stores it; playback and Telegram prefer it.
- **Object detection:**
  - `sentinel/detection/objects.py` runs YOLOX-tiny ONNX on OpenVINO, CPU only. The user isn't in the `render` group and there's no OpenCL runtime.
  - `sentinel/engine/objects.py` has a single `DetectionWorker` thread and a per-camera `CameraObjectTracker`.
  - Tracker rules: 2 hits needed; distance fallback for matching fast movers; label voting; vehicles must move; motionless people need score ≥ 0.65; learned static spots.
  - It also writes the plain-English `describe()` text.
  - Models live in `models/detector/` (gitignored); download them from the YOLOX GitHub releases.
  - Delivery / vehicle-type recognition: `sentinel/detection/vehicle_type.py` runs the CLIP ViT-B/32 image
    encoder (`models/classifier/clip_vit_b32_vision.onnx`, gitignored, see readme) on each alerting
    vehicle's largest crop and compares it with precomputed text embeddings
    (`sentinel/detection/vehicle_prompts.npz`). After editing `VEHICLE_TYPES`, rebuild them with
    `tools/build_vehicle_prompts.py`. Recognised deliveries add a `delivery` clip label and alert group;
    vehicles are re-checked (up to 3 times) as they get closer, which can send a second "📦" alert.
    "tractor" (2026-11-10) is `DAYLIGHT_ONLY`: named only when it wins in daylight; otherwise it is dropped and
    the rest renormalised, so every other vehicle scores exactly as before it was added (2,400 stored photos:
    the only change was the real tractor; at night 13 parked cars had come out "tractor"). A tractor is the
    family's own when the Vehicles page has exactly one vehicle of kind "tractor" (fingerprints can't tell
    tractors apart; camera.py `_check_vehicle_type`).
  - Body type (2026-12-13): ViT-B/32 often called pickups and cars "SUV". With the optional
    `clip_vit_l14_vision.onnx` (`BodyTypeModel`, `body_prompts.npz`, loads in the background) ViT-L/14 decides
    car / SUV / pickup / minivan / van whenever ViT-B/32's answer is one of those; deliveries and tractors are
    unchanged. On 165 hand-labelled vehicle passes: 68% -> 88-91% (pickups 66 -> 95%); ~0.75 s per check on 4 CPU threads (not the iGPU:
    it slowed object detection to 450 ms a frame), so with it every type check runs on the object-extras thread.
  - Which animal (2026-11-18, `subject_check.ANIMAL_ONLY_TYPES`): the family's black dog went out as "a bird" (YOLOX
    calls it bird/cow; "a black cat" pulled CLIP to cat). Extra dog/bird descriptions ("a black dog", "a crow"...)
    are stored in subject_prompts.npz flagged `animal_only` and used only for tracks the detector called an animal:
    16 hand-checked back yard sightings 11 -> 15 right; 69 person tracks decided exactly as before (with them,
    a child half behind a car in IR became a dog). The HD crop was tried too and was worse (8 of 18): the sub crop
    is sharp enough at these sizes, and the HD keyframe is often a different moment. Rebuild with
    `tools/build_vehicle_prompts.py <text_model> <tokenizer> subject` (only that file).
  - "2 people" (`objects.companions`, 2026-11-10): only other person tracks seen within 1 s of this one and not
    overlapping its box. Before, any confirmed track counted, incl. the same person's ghost track (lost behind a
    car, picked up as a new track; tracks live TRACK_TTL_SECONDS) and a "dog" relabelled to person: 36 of 137
    Driveway person alerts in a week said 2+. Replay of 67 clips: 23 -> 15 multi-person alerts, the 15 all real.
  - Far vehicles (box < 1/4 of the frame width) are checked on the HD stream instead: a background
    thread (`DetectionWorker.run_later`) waits for the segment holding the sighting to close, decodes its
    keyframe (`HDRecorder.keyframe_near`, ~0.6 CPU-s), re-finds the vehicle with YOLOX near the scaled box
    and classifies the sharp crop; the alert photo becomes an HD close-up. Adds ~3 s to those alerts;
    at most one grab per camera per 2 s, and skipped when two jobs are already queued.
  - `web.show_zones` (live-page "Zones: on/off" button) only hides the drawn outlines.
  - Camera substreams were raised to 1280x720 @12 fps, 2048 kbps VBR (2026-10-22): sharper live view and
    car close-ups; engine ~95% of one core (was ~43% at 640x360). If more cameras need the headroom,
    drop substreams back to 640x360 first. The grid asks `/snapshot.jpg?w=` for tile-sized JPEGs
    (rounded to 320/480/640/960, capped at 1.5x device pixels) so phones don't pull full frames.
  - Camera settings changed via ISAPI with the admin logins (not stored): OSD names, NTP hourly with
    correct Eastern DST, HLC on the Garage camera. Smart supplement light (IR + white light on events)
    was already on. No SD cards installed.
  - Other camera brands: the Add-a-camera form has a brand menu (paths in `camera_probe.BRAND_PATHS` and the
    page's BRAND_PATHS), an optional high-res path (saved as `record_source`), and "Test connection"
    (`camera_probe.probe_camera`: TCP reach, one RTSP DESCRIBE with digest/basic auth for clear
    401/404 answers, then a real frame). `main_stream_url` guesses high-res paths for Anpviz/Hikvision,
    Dahua/Amcrest, Reolink, Uniview, Tapo and Foscam. These Anpviz cameras answer unknown paths with the
    main stream, so the probe warns when the "substream" is wider than 1280 px.
  - Household vehicles (`sentinel/engine/household.py`, page `/vehicles`, DB `recorded_videos/household.db`,
    photos in `recorded_videos/.household/`): the user names groups of photos; those become per-car CLIP
    references (separately for day and infrared). `PresenceTracker` checks every camera once a minute:
    parked = same spot in 2 scans, left = missing 3 scans (8 when the spot can't be compared in this light).
    At night the detector misses parked cars, so scans also run on an equalizeHist copy, and a missed car
    whose spot still looks the same (`spot_look`, a day and an IR picture per spot, NCC >= 0.6) is still
    there; people over an empty spot only pause the count. Paint colour (`crop_colour`) counts only in
    daylight or under Sentinel's own white light, never lamp light; a daytime photo clearly closer in
    colour to another car isn't auto-filed (`COLOUR_VETO`: ten Edge photos once snowballed under the
    Fusion). White light for cars (`camera_light.py`): at night a moving car turns the camera's white light
    on for 150 s via ISAPI with the admin login in git-ignored `camera_admin.json` (Sentinel's own camera
    login can only watch); colour then picks between close shape matches (`LIT_POOL`). Identity sticks to the parking spot, unknown
    cars are retried each scan and their arrival is recorded (time = first seen) once named. Arrivals and
    departures go into the events table (grp `household`) and answer "when did X get home / leave",
    "is X home", "what cars are in the driveway". Infrared detection (`is_greyscale`) uses per-pixel
    channel spread (IR ≈ 3, day 20+). CLIP separates cars well by day, poorly at night — rely on spot
    stickiness and naming at dawn rather than lowering thresholds. A guessed name (`unchecked`: any name the family didn't
    give, in the dark or by elimination) is re-checked by daylight (`_recheck`, ruling out only other spots' sure names): paint colour doubting it + the same other car matched
    RENAME_AGREE (3) checks in a row renames it (`on_renamed` relabels its "got home" event); DOUBT_SCANS (10)
    doubts without a better match drop the name (event removed, whose-car question, re-recorded once named;
    the doubted car is `ruled_out` for that parking). Names the family gave are never overruled.
    Fingerprints: DINOv2-small (`car_fingerprint.py`) when its model is installed, else CLIP; each model has
    its own thresholds (`BARS`, DINOv2's calibrated on the household's photos, incl. a "far ahead of every other
    car" rule). `HouseholdStore.use_fingerprint` redoes saved photos made with the other model from their crops
    at startup (engine thread `_use_car_fingerprints`; `ready` False meanwhile, so nothing is named); the
    `clip` column keeps CLIP's embedding for the body type used in suggestion groups.
    Car vote (`sentinel/engine/car_vote.py`): once per light per parking, ~3 min after a car
    parks, the tracker hands the 224 px crop + the fingerprints' scores to `CarVote` (`PresenceTracker.voter`).
    A background thread asks the offline helper's Ollama: Qwen 3.5 4B picks the family car from each car's
    `looks` text (vehicles.looks, e.g. "red pickup with a ladder rack"; cars without one aren't offered);
    only when it disagrees with the fingerprints' best guess is Gemma 3 4B asked (~1 min a photo here); 2 of 3
    wins, all different = not sure. Results go to `recorded_videos/car_votes.jsonl` + `.car_votes/` photos
    (14 days) and a `car_vote` log line. Skips quietly without Ollama or the models;
    waits while the offline helper answers someone; keep_alive 30 s so llama-server memory doesn't grow over
    many photos (it hit the service's 10 GB cap after ~25 in a row). Settings: `car_vote_enabled`,
    `car_vote_models`. Measured on 51 labelled family photos: fingerprints 39 right; vote 44 right, 2 wrong,
    5 not sure (night infrared is the weak spot: no paint colour).
    Since 2026-12-04 it NAMES unknown cars by daylight (family asked; `car_vote_names`, default on): when an
    unnamed parked car is due a "whose car?" question (daylight, not white-light-lit), `PresenceTracker._vote_first`
    submits a naming job (`on_result` callback, front of the queue, fingerprint scores without cars parked
    elsewhere) and holds the question up to VOTE_WAIT_S (15 min). A family car that isn't parked elsewhere is
    taken as an `unchecked` guess (daylight colour rechecks can still drop it; night photos aren't filed under
    it); not sure / none of ours / no answer = ask as before. Log `car_named_by_vote`. Checked against the
    tracker's names (2026-12-04): day 12 right, 1 wrong (lamp-lit), night 4 wrong of 9, hence daylight only.
  - Live page on phones (≤760 px wide, or a short touch screen in landscape): page scrolls, cameras stack
    (two across in landscape), and "Live / Events" tabs at the bottom; Events adds a tap-friendly clip
    list (newest first) under the timeline bars. Desktop layout is unchanged.
  - HD ffmpeg processes die with Sentinel (PR_SET_PDEATHSIG) and the buffer folder is recreated if
    missing. Run any second/test engine with `SENTINEL_BUFFER_ROOT` set: two engines sharing
    /dev/shm/sentinel-buffer wipe each other's buffers, and orphaned ffmpeg hold camera sessions (the
    cameras then refuse new RTSP sessions with "500 Internal Server Error").
  - Tracker matching (`CameraObjectTracker.update`): overlap matches first for every track, then nearness
    (reach = one vehicle length) for leftovers, never onto a box where another live track stands. Before
    this, a parked car missed for a frame at night took its neighbour's box and "drove" across the
    driveway (29 false alerts replayed from 2026-10-24/25; 3 real ones after).
  - Never-ending motion (`sentinel/detection/nuisance.py`): a 16x9 grid; a cell active in 30 of the last
    90 ten-second slots is muted (motion wholly inside muted cells doesn't start recordings), unmuted after
    5 quiet minutes or at once when the object detector reports a real subject there (`note_subject`, which
    also starts a recording). Object detection still runs on muted motion (`activity_streak`). Made for a
    spider web swinging in front of the Garage lens in IR (~1500 clips one night).
  - Score bar (`sentinel/engine/sports.py`, setting `sports_teams` "CLE, GB" = ESPN abbreviations, "" = off,
    `/api/scores` GUEST): ESPN's public NFL scoreboard JSON (no key), fetched server-side only when a page asks
    (30 s while a followed game is on or within 30 min of kickoff, else 10 min; failures retried after 2 min);
    finals stay 30 min. grid.html `#scores` above `#music` (flex: none, layoutGrid re-run on show/hide), polled
    every 15 s; hidden on phones. Added 2026-12-06 from a voice note (Browns + Packers).
  - Football screen (`/football`, `sentinel/engine/football.py` + `routes/football.py`, static football.js/.css;
    GUEST; Home tile 🏈; voice "show the Browns game on the TV" -> `#map=football[_<abbr>]` framed by grid.js): the
    same `sports_teams`, drawn for a TV or projector on a fixed 1920x1080 stage scaled to the window. Before kickoff
    a matchup screen (helmets facing each other, countdown, venue, TV network); during the game a tilted 3D field
    (CSS perspective; labels placed from projected marker divs) with line of scrimmage, first-down line, the
    drive's plays and the last play animated by kind (`play_kind`: run, scramble zig-zag, pass arc, incomplete X,
    sack in red, kicks, penalty flag...), touchdown/field goal/turnover full-screen moments (from score changes,
    so a missed poll still shows), the other followed game small in a corner (also before kickoff; tap or the arrow
    keys switch to it); after it the final. Two followed games played at once (both live, or kicking off within 30
    min of each other and less than 3 h away): `/football` without `?team=` splits into two iframes
    (`?team=X&embed=1`, side by side; a tap on a half = that game full screen); `?view=both` / "show both games on
    the TV" (`#map=football_both`) splits whenever two followed games are listed. Data: ESPN's
    public scoreboard (5 s while a followed game is on or within 15 min of kickoff, else 5 min; gzip) + summary per game (3 s live, 1 h final; page polls every 2.5 s live),
    fetched server-side only while a screen asks, stale copy up to 15 min if ESPN fails. Field position `u` =
    yards from the away goal line (away attacks right): ytez for a home-team spot, 100 - ytez for an away one.
    `?replay=<ESPN id>[&step=N][&speed=s]` steps through a finished game (arrows/space) to try it between games.
    Helmet pictures are the install's own (team logos are trademarks): `recorded_videos/football/helmets/
    <abbr>.png` (facing right) + `<abbr>_left.png` (facing left, lettered logos copied back unflipped),
    served by `/football/helmet/<abbr>[_left].png`; missing ones are drawn as a plain helmet in team colours.
    Built 2026-12-18 for the user's projector idea.
  - Weather tile (`sentinel/engine/weather.py`, settings `weather_location`/`weather_units`, `/api/weather`):
    Open-Meteo, free/no key, server-side, 10-min cache; shown only in a grid cell that would be empty.
    `/api/weather` also carries `inside` (the BroadLink RM4's thermometer via `HeaterControl.inside()`, in the
    weather's units; null when no reading in 10 min). On a TV (`TV_PAGE`, class `tv`: `renderWeatherTv`) the tile
    shows only big things: outside + inside temperature, clock, "words · High · Low · wind" (shrinks to fit:
    `fitWxLine`), the next 4 hours and the family row; sizes from `--cqh`/`--cqw` so Chrome 56 gets the same.
    Sky picture behind it and the home page's weather card (`static/sky.js` + `sky.css`): `/api/weather` gives
    `sky` (clear/partly/cloudy/fog/rain/snow/storm from the WMO code, `weather.sky_kind`) and `sun_min` (today's
    sunrise/sunset in minutes); the page's own clock picks day/dawn/dusk/night (±30 min of sunrise/sunset), so it
    changes on time between weather updates. Gradients, SVG hills, sliding cloud strips, falling rain/snow layers,
    lightning; a shade on top + text shadow keep the numbers readable. `.wx-sky` is the tile's first child and
    survives redraws (`setWeatherHtml`) so the clouds don't jump. Transform/opacity animations only (Chrome 56 TV).
    The night moon is tonight's real one: `/api/weather` adds `moon` {lit 0-1, waxing, up} worked out on each request
    (`sentinel/engine/moon.py`, Schlyter's low-precision moon, the weather town's coordinates, nothing fetched);
    sky.js draws the lit part as an SVG (right side while waxing) and `moon-down` hides it while set or new (< 3%).
  - QR sign-in for the Fire TV: `/login` shows a QR on wide screens (`POST /login/pair`), a signed-in phone
    approves at `/pair/<code>`, the TV's poll (`/login/pair/<code>`) gets the session cookie. Codes: one use,
    3 min, bound to the requesting IP, 3 per IP. Sessions persist as SHA-256 token hashes in
    `.web_sessions.json` (0600), so restarts don't sign anyone out. The grid reloads itself when
    `X-Sentinel-Boot` changes (after an update) and has a Reload button (Fire TV has no F5).
  - "Keep me signed in" (and QR-paired TVs) = a remembered session: lasts `session_max_days` (365) with no
    idle limit and no IP binding — phones on mobile data change IP constantly. Unticked logins keep the
    60-min idle limit and IP binding.
  - Claude fallback (`sentinel/engine/assistant.py`, settings `assistant_enabled`/`assistant_daily_limit`/
    `assistant_model`): messages none of the built-in parsers understood are queued (`consume_free_text`) and
    answered by the official `claude -p` (user's own Max login on this PC; allowed for personal use of the
    unmodified binary; `--bare` can't be used with a subscription login). Locked down: `--tools ""`, fixed
    `--system-prompt`, `--max-turns 1`, no session files, empty MCP config, cwd ~/.cache/sentinel-assistant,
    ANTHROPIC_API_KEY removed from env. If `~/.config/sentinel/claude-token` exists (mode 600, made with
    `claude setup-token`, ~1 year), it is passed as `CLAUDE_CODE_OAUTH_TOKEN`, so Sentinel doesn't share (or
    break with) the interactive Claude Code login; tests point `assistant.TOKEN_FILE` at a temp file. Context = last 48 h of events (150 lines max), cars home, cameras,
    weather, command list (~9k chars; ~5 s with Sonnet). Every miss is logged as `telegram_not_understood`
    so common phrasings can be taught to the rule-based parser later.
  - Voice assistant (2026-10-27, `sentinel/audio/voice.py`, settings `voice_enabled`, `voice_follow_up`,
    `voice_wake_threshold` 0.5 (Settings > Audio field since 2026-11-04), `voice_gain` 4, `voice_wake_model`, `audio_output`): one `arecord` on
    plughw:0,0 (front "Headphone Mic"; mixer set by Sentinel at start since it isn't persisted) -> 150-4000 Hz
    band-pass -> openWakeWord hey_jarvis (gain 4; ~0.35 core) -> after the wake word, recording until 1 s of
    quiet (thresholds follow the room's noise) -> normalised -> faster-whisper base.en int8, hinted with the
    household's names from the Family/Vehicles pages (`whisper_prompt`, `Engine._voice_names`) (~2.3 s per
    question; segments with no_speech_prob > 0.6 and stock inventions like "Thank you" dropped). Recording
    starts at the wake word, so one-breath "Hey Jarvis, who's home?" works. `Engine.answer_voice`: time,
    weather, enable/disable (asks first), household and event questions locally (`to_speech` strips emoji,
    bullets, links, long lists), else Claude. Requests both Telegram and voice understand (recap, package taken
    in, pets going out / recall, where is X, family cars, movement inside) are registered once each in
    `Engine._build_commands` (`sentinel/engine/commands.py`): Telegram's question filter, `answer_question` and
    `answer_voice` all ask that registry. Then Claude with `VOICE_SYSTEM_PROMPT`; Claude's COMMAND needs a spoken
    "yes". Follow-ups without the wake word for 5 s, at most 5 turns. A follow-up Whisper doubts (no-speech > `FOLLOW_UP_DOUBT` 0.3)
    is acted on only if Sentinel understands it itself (`answer_voice(doubtful=True)` returns None before Claude),
    else ignored (`voice_ignored`): room talk had been answered by Claude, but real "Pause"/"Stop" score ~0.55. Alerts stay silent during a
    conversation (`AudioAlertSystem.busy`/play lock). openWakeWord's `reset()` keeps its audio buffer, so
    2 s of silence is pushed through after each conversation or it re-wakes on the old "Hey Jarvis".
    `audio_output: remote` plays via `paplay` to /run/user/<uid>/pulse/native (the xrdp session), falling
    back to aplay; "speakers" = `aplay -D plughw:0,0` (front line-out jack; the service has no PipeWire, so
    ALSA "default" fails with "Host is down"). main.py ends with `os._exit(0)` after `engine.stop()`: CTranslate2/onnxruntime crashed in
    interpreter teardown and the core dump delayed a restart by a minute.
  - Spotify (2026-10-27, `sentinel/engine/spotify.py`, settings `spotify_client_id`, `spotify_device`,
    `spotify_refresh_token` [never sent to the browser]): Web API only, music plays on the family's own
    Connect devices (Fire TV app, phones, "Alex's Echo Dot"). PKCE; one-shot listener on 127.0.0.1:8888 or
    paste-the-address. `parse_music_command` handles play/pause/skip/previous/volume/now/move incl. Whisper's
    "Place on Tom Petty". Search: exact artist -> artist, exact album, matching track, "some <genre>" ->
    first non-Spotify-owned playlist (Spotify's editorial playlists are blocked for new apps since Nov 2024).
    Dev-mode app: the account's email must be listed under User Management. Never run a second
    SpotifyService on the live settings (a refresh can rotate the token and log the engine out; the dev
    harness blanks it). Live page: now-playing bar (/api/spotify, polled 5 s; ticker on phones).
    An unknown speaker name by voice ("play Spotify on the kitchen") offers the list (VoiceReply.confirm).
    "Play X on the TV" when no TV is a speaker (2026-11-03): `SpotifyService.open_on_tv` (engine wires it to
    `SmartSwitches.open_app`) turns the TV on and opens its Spotify app, says "Opening Spotify on the TV", then
    polls the speaker list for up to 30 s (`TV_APPEAR_SECONDS`). A TV Spotify still lists but that answers 404
    (switched off with its own remote) gets the same treatment. Only words naming a TV do this.
  - The PC as a Spotify speaker (2026-10-28, `sentinel/audio/spotify_player.py`, setting
    `spotify_speaker_name` [default "Sentinel"]): supervises `bin/spotifyd` (v0.4.2 release binary, not in
    git) with `.spotifyd/spotifyd.conf` (generated each start) and `.spotifyd/oauth/credentials.json` (from
    `spotifyd authenticate`, port 8898; pasted redirects are forwarded to its listener). Discovery is off
    (ufw is on; no firewall change needed). Runs only once signed in; restarts with back-off. Audio:
    `alsa-sentinel.conf` via `ALSA_CONFIG_PATH=/usr/share/alsa/alsa.conf:<it>` (only Sentinel and its
    children): dmix on hw:PCH,0; `sentinel_speaker` (voice) and `sentinel_music` (softvol control
    "Sentinel Music", ducked to 60% ≈ -20 dB while `AudioAlertSystem.busy`). "Here", "this speaker",
    "the computer" = this speaker. Voice volume commands (`parse_volume_command`): "turn the PC down" =
    Master (setting `pc_volume`, re-applied at start since ALSA forgets it), "speak up" = `volume`.
  - Family locations (2026-10-27, `sentinel/engine/location.py`, `recorded_videos/location.db` [mode 600]):
    OwnTracks HTTP mode posts to public `POST /owntracks` (HTTP Basic: per-person username + random token;
    20 failures/10 min per IP -> 429; no Cloudflare Access in front, checked). Tables: people (with a 7-day
    `invite` code for `/join/<code>`, the public setup page: consent, App Store/Play links, `owntracks:///config?
    inline=` link + .otrc download + manual values, permission steps, polls `/join/<code>/status`), places
    (name as said after "at"; "Home" special; radius 50-2000 m), fixes (one row per person: latest position,
    current place, place_since NULL = there when tracking began), visits (arrived/left, pruned at 30 days).
    Every location post is also kept in `points` (person_id, ts PK; late/duplicate posts kept once) for the
    Family timeline, until the person deletes it (2026-10-31: the user asked for a Google-Timeline-style
    history; the setup page's consent text says so). Geofence: arrive inside radius with acc <= max(250, 2r); leave beyond
    radius + clamp(acc, 100..300) with acc <= 500; phone transition events (waypoints in the setup config)
    trusted by place name; late out-of-order fixes ignored. Rule from the user: the phone is the person,
    the car is separate ("Elizabeth is at the salon. Elizabeth's Fusion is at home."); person<->car link = the
    vehicle's `owner` matching the person's name/aliases. Questions (`location_question`) are checked before
    car questions in Telegram and voice; anything naming a car word stays a car question. Alerts: settings
    `location_alerts_enabled` + per-place checkbox, 15 min cooldown per person+place, respects Pause.
    Telegram: a 📍 pin then a name adds/moves a place (`text_interceptor`); "where" answers send map pins
    for people between places. Live page: `/api/family` -> lights row in the weather tile (tile gets class
    `fam` to tighten spacing; measured to fit at 1280x800, 1920x1080 and phone width).
    Quiet phones (2026-12-19: a phone silent two days kept its person "home" with a green light and no arrival
    was ever said): tables `heard` (last post of any kind per phone, `since`, `warned`) and `heard_gaps`
    (silences >= 1 h not reported). Limit per phone = 1.25x its longest silence in 21 days, 6-36 h (iPhones
    sit silent 12-17 h overnight; Android checks in every 15 min); the timeline's gaps stand in for the first
    3 days. `Family.check_quiet_phones` (engine tick, every 5 min): one Telegram 📵 with what to check, and
    📱 when it's back (log `phone_quiet` / `phone_back`). `/api/family` gives `quiet` -> faded dot + label.
  - Pets with collar trackers (2026-11-06): a person with `tracker` set (Meshtastic node id) is a pet. A LoRa base
    station (Pi + meshtasticd) runs `tools/meshtastic_bridge.py`, which posts the tracker's positions to /owntracks
    with the pet's own login (acc from precisionBits/HDOP, so public-channel blur never counts) and checks in
    every 20 s with `{"_type": "status"}`. The yard (table `yard`, one outline tapped on the Family page) gives
    `left_yard`/`back_in_yard` changes (outside = beyond the edge by max(8 m, acc); fixes > 50 m ignored;
    `fixes.in_yard`; a change needs two readings in a row, `_yard_pending`, since 2026-11-07: indoor strays) -> Telegram + map pin + speaker, 5 min cooldown. Pets skip place alerts and person routines
    and don't count for `Family.nobody_home`. "The dogs are going out" (`outing_command`): for an hour, check-ins
    get `reportLocation` every 30 s and the base asks the collar (`sendPosition(wantResponse=True)`).
    Battery (2026-11-12): collars keep device telemetry off the mesh, so the bridge asks each collar in reach for it
    every 30 min (`battery_due`, a telemetry request; the answer rides along as `batt` on the next positions).
    "What's Grace's tracker battery at?" = `LocationQuestion("battery")` -> `battery_sentence` (phones too).
  - Mesh chat (2026-11-08, `sentinel/engine/mesh.py`, page `/mesh`): the same bridge also checks in at
    POST /mesh/bridge (Basic auth = the first tracker's login; `bridge_checkin` refuses non-trackers) with the
    base's id/name, channels (public = default/no key), invite links and every text it heard; Sentinel answers
    with messages to send (`send`, handed out until the base reports sent/relayed/delivered/failed; given up
    after 10 min), `want_nodes` (node list at most once a minute; kept in memory) and one-shot
    `make_channel`/`rename`. Conversations: peer = node id (direct, only those addressed to the base) or
    "#<channel index>"; inbound deduped on (sender, packet id). Direct messages go out on the public channel
    (or the private one the radio was heard on), never the primary "Sentinel" one (the collars'); with known
    keys the firmware encrypts them end to end. Invites: the base's contact URL (meshtastic.org/v/, public key
    only) and, per private secondary channel, an add-only channel URL (meshtastic.org/e/?add=true#, holds the
    key; the page response is no-store). The primary channel is never offered. Telegram: direct + private
    channels, setting `mesh_alerts_enabled`, respects Pause. Pets' collars are left out of the radio list.
    Nicknames (table `nicknames`, node -> name; Sentinel-only, never sent to the mesh) replace the radio's name in
    chats, the radio list, thread senders and Telegram; `radio` / `nick` fields keep the radio's own name.
    Unread (direct + private channels only): `unread()` -> /api/mesh/unread, polled every 20 s by grid.js, a
    pulsing 📡 pill at the end of the weather tile's family row (`.wx-family a.mesh`; checked at 960x540 with 6-8
    lights). Jarvis announces (`_announce`, setting `mesh_speak_enabled`, quiet 22-7, 2 min per sender) and
    "read my mesh messages" (`read_command`, in the command registry: Telegram + voice) reads up to 5 and marks
    them read. The wrong-login lockout for phones, setup links and the base station is now shared
    (`WebContext.device_login_blocked/failed`).
  - Recipes (2026-11-08, `sentinel/engine/recipes.py`, page `/recipes`, recipes.db + recorded_videos/recipes/
    photos): save a link (page, Telegram `save_link_command`, Android share target in manifest.webmanifest ->
    /recipes?url=). Saving is a background job (`start_save` -> /api/recipes/job/<id>). Pages: schema.org Recipe
    JSON-LD (`recipe_data`, handles @graph/HowToSection/ISO durations), else Claude reads the page text
    (`Assistant.complete`, a new one-off call with its own system prompt, same lockdown and daily limit).
    Videos (`VIDEO_LINK`: Instagram reels, TikTok, Shorts, Facebook): yt-dlp in the venv (keep it current;
    Instagram reels download without a login as of 2026-11-08), audio via the bundled ffmpeg -> Whisper base.en
    (faster-whisper's own decoder fails with this PyAV); when caption + speech hold < 3 amounts, on-screen text
    is read too (RapidOCR in the venv, a frame per 1.5 s, unchanged frames skipped, max 40; ~50 s for a 1-min
    reel; Instagram's auto captions aren't downloadable). Claude writes it up marking guessed amounts "(est.)",
    the cover (or the sharpest frame) is the photo, the URL is kept ("▶ Watch the reel"). Pasted text works too.
    Fetching only reaches public addresses (`_public`, every redirect checked). A recipe has `original` and
    `ours` (the family's version; edits/swaps/twists are drafts in the page until "Save as our version").
    Swap = Claude options per ingredient (amounts as written, step rewrites); twist = Claude rewrites keeping
    ingredient ids. Cooking mode posts its step to /api/recipes/cooking; Jarvis/Telegram cooking commands
    (`cooking_command`: next/back/repeat/go to step N/how much X/ingredients/timer) only while it's open (4 h),
    the page polls to follow; the timer is spoken by Jarvis when done. "What can I make with X" ranks the box
    locally (`can_make`). The TV tile's "Open remote" is now its own big button beside the power tile.
  - Backup (2026-11-08, `sentinel/engine/backup.py`, Settings → Backup, state in recorded_videos/backup.json):
    nightly at `backup_time` (03:30, `due()` like the recap, 3 h window) and "Back up now". Finds USB filesystems
    with lsblk (transport passed down to partitions) and mounts them with `udisksctl mount` — the service is
    outside the desktop session, so that needs the polkit rule in installation-guide.md "Backup drive". Only a
    drive with a "Sentinel Backup" folder is used ("Use this drive" makes it + README.txt); `_remove` refuses any
    path outside that folder (the family keeps their own files on the drive). Layout: snapshots/<date>/ (every
    *.db via SQLite's backup API, the small files and folders of recorded_videos, settings.json; last 7 nights),
    mirror/ (wifi_motion logs, models/, firmware/ minus build dirs; kept in step), videos/<day>/ (the last
    `backup_video_days` days, newest first; when full, older days give way). `backup_remote` (SSH host,
    validated against option smuggling) gets the snapshot by rsync into dated folders hard-linked to the night
    before (last 7). Problems (drive gone after it was set up, copy errors, remote failure) go to the first
    Telegram chat. recovery/ on the drive only: `backup_extra` paths (default ~/.ssh + CLAUDE.local.md; JSON-only
    setting) copied at their original paths under files/, plus a generated RECOVERY.md (restore steps for a person
    or a new Claude).
    Storage early warning (2026-11-27): after each nightly run `_watch_storage` notes free space (backup.json
    `storage`: [day, free, total, library bytes], 60 nights) for the backup drive, this PC and the backup SSH hosts
    (`df -PB1 .`). Filling rate = used minus the "Offline Library" folder's .zim files, over up to 30 days (needs 7);
    Telegram warning when full within `storage_warn_days` (60) or under 10% free or video_full, at most weekly per
    place, listing video / library's biggest books / everything else and the choices (bigger drive, fewer books,
    fewer video days). Settings → Backup shows a 📈 line per place. tools/offline/download.sh keeps 150 GB free
    (RESERVE_GB) so the library never squeezes out video.
  - Family timeline + personal logins (2026-10-31; restore point: tag `pre-timeline` +
    `../checkpoints/pre-timeline/`). `/timeline`: person chips, month calendar (days with points), the day's
    stops and drives (`sentinel/engine/timeline.py`: positions with acc <= 300 m clustered within 120 m;
    a stop lasts 5+ min and isn't all >= 10 km/h; a phone quiet > 10 min before a position elsewhere stayed
    until the drive there (30 mph guess); one-point GPS blips glued back; same-place stops joined) on a
    Leaflet map (vendored in static/leaflet, OSM tiles darkened by CSS filter; tile requests send the site
    origin as Referer, which OSM's policy wants). Unnamed stops: "1.0 mi northeast of Home" + "Name this
    place" (POST /api/places with the stop's coordinates, radius 100). The user chose: everyone signed in sees
    everyone's whole history (all immediate family); only the person, signed in as themselves, can delete
    theirs (`/api/timeline/<id>/delete`, 403 otherwise; the Family page's "Forget location" also clears it).
    Personal logins: people.web_hash (bcrypt) + one-use 7-day `/account/<code>` link from the Family page
    ("Make login link"; they choose a password, 8+ chars, and are signed in). /login tries the shared
    household login first, then the person's (username = their OwnTracks username; "alex" is both, the
    password decides); person sessions are stored as username "person:<username>" (`PERSON_PREFIX`).
    Everyone has the same rights for now; the user plans to make the shared login admin-only once
    personal logins are proven. Settings → Web password changes your own when signed in as yourself.
  - Voices: Kokoro (`models/kokoro/`, kokoro-onnx, 3 threads) with voice ids `kokoro:<name>`; household uses
    `kokoro:af_heart`. Sentences are synthesised while the previous one plays, into one raw aplay/paplay
    stream (~1.3 s to the first word). Piper stays loaded as the fallback. By voice, Claude may answer
    general questions (VOICE_SYSTEM_PROMPT); house facts still only from DATA. Claude limit 100/day.
  - CPU: the Dell BIOS locked the i5-9500T at 800 MHz (unrecognised adapter). Root service
    `sentinel-cpu-unlock` (source ~/Documents/sentinel_home/cpu-unlock/, not in this repo) re-enables turbo
    via MSRs and caps RAPL at 30/40 W. Timings in older notes were measured at 800 MHz.
  - Presence flip-flops fixed (2026-10-25): a parked car partly hidden (box IoU 0.2–0.5, doors open) or
    covered by a person no longer counts as missing; an unknown parked car is named only after
    IDENTIFY_AGREE (2) confident checks in a row (it's re-checked every scan, so one lucky match used to
    stick); MATCH_MIN/MARGIN raised to 0.88/0.03 (leave-out test on the household photos); "arrived"/"left"
    only when the car isn't also parked in another spot. Photos are auto-filed only when the photo itself
    passes the strict AUTO_MATCH bar (by day) or the parking was clearly recognised by day (night): filing on
    the spot's identity alone had put 18 photos of an unnamed grey sunroof sedan under the blue Edge (and 2 of
    a white Crown Vic under the Jeep). Those 20 were unfiled (vehicle_id NULL); backup
    recorded_videos/household.db.bak-20261025. The grey sedan (middle spot, probably Elizabeth's Fusion from the
    re-aimed camera's angle) is now unknown until the family names it.
  - Car fixes (2026-10-27, from the family's voice notes; backup ../checkpoints/pre-car-fixes/):
    - Parking spots decide motion alerts (camera `_parked_car_stays`): a vehicle track on a spot the
      presence check saw (before the track began) stays quiet while that spot is occupied (a car box IoU>0.3,
      or a person covering it); one that started on a spot and left it says "X is leaving", named from the
      spot. Was: box changes (all four doors open) read as "Alex's Truck is driving past" on a parked Mercedes.
      2026-11-06: "leaving" also needs the spot to stop *looking* like its car (`PresenceTracker.still_parked`:
      `spot_look` vs the scans' looks and the camera thread's last view of the car there, `Parked.seen_look`, so
      the white light switching on doesn't break the match) for LEAVE_EMPTY_FRAMES frames and LEAVE_EMPTY_SECONDS
      in a row; one matching frame resets it. Rain and a cobweb across the infrared picture had the detector lose
      the parked Edge and its track hop onto the next car: six false "Edge is leaving" in 15 minutes. The white
      light ignores tracks still on a spot that looks the same (it had hidden the Civic from the driveway check
      for 8 minutes, which then said it left). Replay of 06:10-06:36: 6 false alerts -> 0; five real departures
      (day, dusk, night) alert as before.
    - Naming: `identify(exclude=, colour=)`. Cars parked elsewhere are ruled out; near-ties by day are
      settled by paint colour (`colour_signature`, HSV histogram of the crop's middle; COLOUR_POOL 0.03,
      COLOUR_MARGIN 0.08). Leave-one-day-out on the 140 family-named day photos: 38 right/2 wrong -> 69/6.
      A trained classifier (logistic regression on CLIP) was no better.
    - "Not ours" snowball fixed: auto-hidden photos (ignored=1, auto=1) no longer hide more photos; only the
      user's marks (auto=0) count, and only when closer than any family car by AUTO_MARGIN. It had hidden
      18 -> 96 photos/day. 195 hidden since 2026-10-21 were given back (all night ones, plus clear family-car
      day ones); 99 day ones kept as "not ours".
    - The 3-a-day "whose car?" limit is kept in .household/asks.json (restarts used to reset it: 10 asks).
    - Parked cars survive a restart in .household/presence.json, including each spot's day/night look:
      without it, a car the detector misses at night "left" 3 minutes after a restart (2026-11-07).
    - Telegram car alerts carry "✏️ Wrong car?" / "🚗 Whose car is this?" (`fx:` buttons): pick a family car
      or "Not ours"; the photo is filed as a user label and a still-parked spot takes the new identity.
    - Unnamed car alerts are put right by themselves (`Cars._settle_alert`, from `on_change`): a family car
      first seen parked up to 5 min after (or last seen up to 5 min before) an unnamed car alert on the same
      camera, with exactly one such alert, edits it ("✓ That was X", button -> "✏️ Wrong car?", via the message
      ids `trigger_photo_alert(on_sent=)` reports). Its photo (often side-on, driving in: parked references are
      top-down) is filed as an auto reference when the fingerprints also rank that car first (cap 200 a light);
      a later "Wrong car?" moves that same photo. Log `car_alert_named`.
  - VLM evaluation (2026-10-25): Tencent WeVisOne-VL-2B on this CPU took 3.5–6.5 min per image (good
    answers). Not usable without an NVIDIA GPU; YOLOX-tiny + CLIP stays.
- **Alerts:**
  - `alert_mode` is `objects` by default: a Telegram photo plus a natural sentence, then the clip.
  - The per-camera/per-type cooldown is `object_alert_cooldown`.
  - The user's `telegram_motion_alerts` was **off**; it was left off.
- **Reminders** (`sentinel/engine/reminders.py`, `recorded_videos/reminders.db`): Claude turns "remind me
  Wednesday at 9 ..." into the exact command `Remind YYYY-MM-DD HH:MM <what>`; it is saved only after a ✅ tap
  (Telegram) or a spoken yes, then sent on Telegram at that time (voice ones to every chat; late ones say so).
  `Reminders` lists, `Cancel reminder N` removes. Checked every 15 s in the command loop.
- **Samsung TVs** (`sentinel/engine/samsung_tv.py`, a second SmartSwitches driver; TV state, token and app
  list in `recorded_videos/samsung_tv.json`, mode 600): found by SSDP; REST :8001 (who it is, apps, launch)
  and the remote-control websocket :8002 (keys; minimal RFC 6455 client, no new dependency). First use
  needs "Allow" on the TV. Answering = on (2018 models have no PowerState; the network drops within ~5 s
  of the picture). On = Wake-on-LAN until it answers (~10 s, needs "Power On with Mobile"), then KEY_POWER
  (the packet only wakes its network). `tv_parse`/`tv_command` in switches.py: open/put on <app>, volume,
  mute, "what's on"; `understands()` routes Telegram/Claude suggestions. Can't pick channels inside apps.
  Playback (2026-11-07): pause/play (KEY_PAUSE/KEY_PLAY), rewind/fast forward N seconds/minutes = arrow
  presses of SEEK_STEP (10 s, sent in the background), "mute for N" = KEY_MUTE + a timer that presses it again
  (cancelled by a Sentinel mute/unmute meanwhile). Sleep timer (2026-11-20): "sleep 30" (bare numbers are minutes),
  "sleep timer an hour", "turn off the TV in 45 minutes" (`_SLEEP`/`_TV_OFF_IN`, `sleep_duration`, max 4 h) =
  `_sleep_timer`: a Timer that turns the TV off with `set()` and says nothing (the user falls asleep in front of
  it); skipped if the TV is already off (power would turn it on). In memory only: a restart forgets it. A snore
  detector (YAMNet on the house mic) was tried first and dropped: the kitchen mic didn't hear the recliner. By voice, said without "TV" they still mean the TV while it's
  on (the family's rule: TV unless Spotify/"the music" is named); Telegram's bare "pause" stays the alerts'.
  Power state is tracked by Sentinel (dark network wake-ups every few minutes look like "on"; SCREEN_AFTER).
  KEY_POWER only works once the TV is fully awake (port 9197 answers; ~30 s after a wake, and closed in the
  shutdown minutes after "off"), so `_power_on` waits for it, then presses again if the TV drops away.
  KEY_POWERON/KEY_POWEROFF are ignored by a 2018 model. "Off" presses power whenever the TV answers unless
  Sentinel itself switched it off <4 min ago (a TV on via its own remote showing cable looks "off" at first).
  Web remote (grid.html `#tvr`, "Open remote" on the TV tile): `/api/tv/<id>` (+ `/key` from the TV_KEYS
  list, `/open`, `/type` = SendInputString, `/icon/<app>` = the TV's own icon via `ed.apps.icon`, cached in
  `recorded_videos/.tv_icons/`). Keys go over a kept-open connection (`_send`, closed after 60 s idle). A TV that doesn't say hello within `HELLO_SECONDS` (4 s; 30 s before it has ever allowed Sentinel) is given up on once, not retried (a hung remote channel or a waiting Allow pop-up froze the phone's remote 20 s per tap); a quick refusal still gets one more try. Logged as `tv_remote_stuck`.
- **Fire TVs** (`sentinel/engine/fire_tv.py`, third SmartSwitches driver, needs `adb-shell`): only ones with
  ADB debugging on (port 5555; first connection = "Allow USB debugging?" on the TV; key in
  `recorded_videos/.adb/`). Id = hash of the serial number (Fire OS hides its MAC from ADB). Real screen state
  from `dumpsys power`; on/off = KEYCODE_WAKEUP/SLEEP; remote keys mapped from the Samsung names (`KEYS`,
  `supports()` hides the rest in the remote); apps = `pm list packages -3` + known Amazon ones (`APP_NAMES`).
  A Fire TV running Fully Kiosk (the live view) gets "Show/Reload cameras" (`show_live`) and "put the cameras
  on the TV" / "reload the cameras". Commands name the TV ("on the Sentinel TV"); unnamed = the Samsung.
- **TV screen on the phone** (`sentinel/engine/tv_mirror.py`, `/api/tv/<id>/screen` MJPEG, `/api/tv/<id>/tap`):
  while a Fire TV's remote is open, the TV's hardware encoder records its screen (`screenrecord`, 960x540 H.264,
  started detached with `setsid nohup ... & sleep 1` or it dies with the shell) into `/data/local/tmp`; Sentinel
  reads the new bytes every 0.25 s with `tail -c +N` over the normal ADB connection (a live stream would hold the
  one connection the key presses need; a PNG screenshot takes ~10 s on that TV). The bundled ffmpeg decodes to
  JPEGs: one thread each way + `-fps_mode passthrough`, else it holds back ~6 frames; after a quiet poll an access
  unit delimiter (`FRAME_DONE`) releases the last frame of a still menu. No viewer for 15 s: recording stopped and
  the file removed. Tapping the picture = `input tap`. Copy-protected apps (Netflix...) show black.
- **Home screens off the tunnel** (`server._keep_home_screens_home`, `/handoff`, `auth.create_handoff`):
  `web.bind_host` may list several addresses (one werkzeug server each). When one is a home-LAN IPv4, a TV
  browser (`TV_BROWSER`) loading a page through the tunnel whose `Cf-Connecting-Ip` is in this PC's own public
  IPv6 /64 (`_from_this_home`, read from /proc/net/if_inet6) is redirected to `http://<lan>:<port>/handoff`
  with a one-time 60 s ticket that signs the same login in there. The camera TV had been pulling ~3 Mbit/s
  out through Cloudflare and back, all day. Settings edits: stop the service first (it saves on shutdown).
- **Severe weather warnings** (`sentinel/engine/weather_alerts.py`): api.weather.gov active alerts for the house
  (`home_coords`, rounded to 2 decimals) every 2 min. `level()`: Warnings/Emergencies with severity Severe/Extreme
  (minus slow ones like Flood Warning) = "loud": said out loud day or night + every chat (ignores pause) + the red
  `/api/weather/alerts` banner on the camera and Home pages; other warnings and watches = Telegram + banner;
  advisories/statements ignored. Announced ids (with their level) persist in `weather_alerts.json`; an Update
  referencing an announced id stays quiet unless it became loud. "Any weather alerts?" by voice.
- **Package alerts** (`sentinel/engine/packages.py`, `sentinel/detection/package_check.py`): every 10 s the door
  cameras' snapshot (names with door/porch/entry/step, or `package_cameras`) is compared with the last one without a
  person (`changes()`: brightness-matched diff, compact blobs, not the clock strip or edges). Only within
  VISIT_WINDOW (3 min) after the camera pipeline saw a person (`visit()`, every person detection ≥0.45) and once
  nobody has been seen for 20 s. A blob CLIP calls a package (PACKAGE_MIN 0.7; prompts in package_prompts.npz,
  built by tools/build_vehicle_prompts.py) on two snapshots in a row is reported with a photo, stored as a
  "package" event (visit headline, delivery questions, recap) and fires "seen: package" routines. Sunset reminder if
  still there; "gone" message only when nobody is home. Replay of 18 days of Front Door clips: see the commit.
  The quiet picture is saved on stop (`recorded_videos/.packages/`) and reused after a restart if under 3 min old:
  otherwise a parcel left during a deploy became the new reference (2026-11-08). The restart itself is NOT a visit
  (that turned shadows moving during deploys into two false parcels, 2026-11-09): a person must still be seen.
- **Morning recap** (`sentinel/engine/recap.py`): at `recap_time` (07:00; skipped if Sentinel was down past 9:00)
  every unpaused chat gets the night since `recap_since` (21:00) from the events table (people, deliveries, animals,
  cars that stopped, a count of cars driving past, family cars, then parcels waiting, warnings and the weather) and
  an H.264 highlight video: up to 8 moments x 4 s cut from the motion clips with OpenCV, captioned, piped to the
  bundled ffmpeg. "Recap" in Telegram sends one for last night until now.
- **Tasmota plugs** (`sentinel/engine/tasmota.py`, fourth SmartSwitches driver): plugs running the open Tasmota
  firmware, over its local HTTP API (`/cm?cmnd=Status 0`, `Power<n> On|Off`, `FriendlyName<n>`). Tasmota doesn't
  announce itself, so the home /24 is swept (port 80, then Status 0) when none is known, when a known one stops
  answering at its address, and every 3 h. Several relays = one switch per relay. No web-password support.
- **Spotify on this PC is blocked by Spotify** (2026-11-03): it refuses audio keys to unofficial players
  ("Spotify refused the audio key"; spotifyd 0.4.2 and go-librespot 0.10.5 both tried). `spotify_fallback_device`
  (Settings > Spotify): music asked for on this PC is checked ~8 s after it starts (`_check_this_pc`) and, if not
  playing there, moved to that speaker; this PC is then skipped for a day (`_pc_broken_until`).
  **Way round it (2026-11-24): `spotify_speaker_kind: "web"`** (`sentinel/audio/spotify_web.py`,
  `SpotifyWebSpeaker`, chosen by `spotify_player.make_speaker`): Spotify's own web player isn't refused, so a
  Firefox on open.spotify.com is kept open on a hidden screen (`xvfb-run -a`, profile `.spotify-web/profile`,
  prefs written each start: Widevine on, autoplay allowed). It plays into a PipeWire null sink
  (`sentinel_spotify`, loaded with pactl when missing; `PULSE_SINK`), and `parec <sink>.monitor | aplay -D
  sentinel_music` carries that into the shared ALSA mixer, so ducking and the music volume work as before
  (Firefox straight into the card would make PipeWire take the card from dmix). The service has no session:
  the children get `XDG_RUNTIME_DIR=/run/user/<uid>` (needs `loginctl enable-linger`). In Spotify it is called
  "Web Player (Firefox)" (can't be renamed: `speaker_name()` returns that, and "on Sentinel" / the old name
  still mean this PC in `_pick_device`). Sign-in is on the PC's own screen, once: `tools/spotify_web_login.sh`
  (leaves `.spotify-web/signed_in`). Firefox is restarted every 6 h while nothing is playing (`playing()` =
  an uncorked stream on our sink) in case an idle web player drops out of Spotify's list. Tried first and
  dropped: go-librespot 0.10.7 (refused like spotifyd) and Spotify's desktop app (flatpak: blank window, hangs
  in main_view_init on Xvfb and on a real screen).
- **Sound cards** (`sentinel/audio/devices.py`, Settings > Audio): `voice_device` (mic, e.g.
  `plughw:CARD=USB,DEV=0` for a Jabra Speak 410: voice 29 dB above room noise vs 13 dB on the front mic jack,
  Whisper clearly better), `audio_device` (voice/chimes card) and `music_device` ("auto" = the PC's line-out when
  its jack-sense says something's plugged in, else the voice's card). Cards by ALSA id, not number. Non-default
  choices write a runtime ALSA conf (`use_cards`, its own dmix ipc_key per card) used via `alsa_env()`; volume
  follows the card ("Master" on PCH, "PCM" on the Jabra). The front-mic mixer setup runs only for the PC's jack.
- **Smart plugs and switches** (`sentinel/engine/switches.py`, known devices in `recorded_videos/switches.json`):
  Kasa plugs/power strips/wall switches over their local protocol (TCP/UDP 9999, XOR-scrambled JSON; no
  cloud, no new dependency). Found by UDP broadcast at start, every 15 min and on "Find new devices"; known
  ones are polled every 10 s (changes from the plug's button or the Kasa app are logged as
  `switch_changed source=outside`). Each outlet of a multi-outlet plug is its own switch (id
  `kasa-<mac>-<n>`, stable when the router hands out a new address). Names come from the plug (renaming
  writes back to it). Live page: 💡 Switches drawer (desktop) / Switches tab (phones), `/api/switches*`.
  Voice and Telegram: "patio lights on", "turn off the patio lights", "are the patio lights on?" (switch
  immediately; Claude's suggestions ask yes first / show a ✅ button). New makes = another driver class
  with `discover/status/set/rename` (Shelly and Tasmota have local HTTP APIs). Newer KLAP-only Kasa/Tapo
  devices don't answer on 9999 and aren't supported. No automations yet (e.g. lights on for a person at night).
- **Wake word practice** (2026-11-12; `VoiceAssistant._practice` + `_capture` in `sentinel/audio/voice.py`,
  `sentinel/audio/wake_samples.py`, `Engine._practice_reply`): "train Jezebel" / "practice the wake word" returns a
  `VoiceReply(practice=...)`; the assistant beeps, records one short utterance (SpeechEnd: 6 s wait, 0.5 s end
  silence, 3 s max), trims it to the speech (`trim_speech`, 0.24 s lead / 0.32 s tail) and keeps it as the wake
  model hears the room (band-pass, x `voice_gain`, int16 16 kHz) in `recorded_videos/wake_samples/<model>/*.wav`
  + `index.jsonl` (Whisper's transcript, to weed out mistakes). Not kept: under 0.25 s or over 2 s of talking;
  three of those in a row, silence, "stop"/"done" or 30 clips end the sitting. With the setting
  `voice_keep_wake_sounds` (off by default; 2026-11-24) the last 3 s the wake models heard are also kept when the
  second word wakes and a request follows (`<model>_live`) or nearly wakes (`<model>_near`, a logged
  `voice_trial_score` that wasn't just "Hey Jarvis"), and when either word wakes with nothing said after it or only
  the TV (`<model>_false`: sounds to train it NOT to wake to; `_keep_woke`, judged in `_conversation`), newest 300
  of each: practice clips are said close to the microphone and score ~0.9, while everyday use across the room often
  scores 0.1-0.4. Before training, weed the `_false` ones where someone did say the name and then went quiet. Nothing is retrained by Sentinel:
  the clips go into the openWakeWord training outside the repo as real positives. Why: the custom model was
  trained on synthetic voices only (real misses scored 0.11-0.17 against a 0.45 threshold).
- **Quiet cameras** (2026-11-11; `sentinel/engine/quiet.py`, first in the `Commands` registry so voice and Telegram
  share it): "pause the garage camera [notifications] for 2 hours" / "mute the driveway alerts" (a zone name finds
  its camera) / "pause all cameras for 30 minutes" / "resume the garage camera" / "which cameras are paused?".
  Stops only that camera's alerts in `_on_object` / `_on_motion` (house speaker, Telegram photo + its clip, Hear
  alerts); events are still stored and `routines.seen` still runs. Default 60 min, max 24 h, by camera display
  name, kept in `recorded_videos/quiet_cameras.json` across restarts; shown in Status. A camera (or "all cameras")
  must be named, so bare "pause" (music), "Pause 30" (a chat) and "pause the TV" are untouched. In the Telegram
  help text, so the Claude assistant knows it. Asked for after Jarvis answered "I can't pause just the garage
  camera" (2026-11-11 16:04). No web button yet.
- **Hear alerts in a browser** (2026-11-11; `sentinel/engine/heard.py` HeardAlerts, `static/hear.js` on the home page and the camera page (grid.html; not TVs),
  `sentinel/web/routes/talk.py` GET `/api/heard?after=N` + `/api/heard/<id>.wav`; role: user): the 🔕 Hear alerts
  button in the home page's header makes that page poll every 3 s and play each new alert in Jarvis's voice
  (`AudioAlertSystem.synthesize`, made once per alert; id 0 = the "I'll read alerts out here." hello), words shown
  at the top. Fed from `_on_object` (same point as the house speaker, so the Alerts groups + cooldown apply),
  `_on_motion` when objects are off, and `HouseNews` (packages, routine messages, weather warnings). In memory
  only (last 30; older than 90 s isn't read; ids start at boot time in ms so they rise across restarts). The
  switch is per device (localStorage `sentinel-hear`); browsers need one tap per page load before sound, so the
  button turns to "Tap to hear alerts" when autoplay is refused. No neural voice / speaker off -> 404 -> the
  browser's own speechSynthesis. Not tested on a real Quest 3 or phone yet.
- **Talk button** (2026-11-10; `sentinel/engine/phone_talk.py` PhoneTalk, `static/talk.js` on the home page and the camera page, Since 2026-11-29 the button sits in the page's top bar (`header .bar` on Home, `header` on the camera page; the floating corner button covered the timeline's newest end and the phone tabs); it floats only on a page without a header.
  `sentinel/web/routes/talk.py` POST `/api/talk` + `/api/talk/answer`): the phone records (MediaRecorder: webm/opus
  on Android, mp4/aac on iPhone, 32 kbit/s; stops itself after ~1.3 s quiet once speech was heard, 2.5 s while
  taking a note; level from a WebAudio analyser) and posts base64 JSON (that route alone allows 4 MB; others keep
  256 KB). `voice.decode_audio` = bundled ffmpeg via a temp file (an iPhone mp4's index is at the end) -> 16 kHz;
  `VoiceAssistant.transcribe` = the house Whisper (one transcription at a time, `_transcribe_lock`); then
  `Engine.answer_voice` as from the house mic, "Let me think." dropped; reply spoken by
  `AudioAlertSystem.synthesize` (WAV, Kokoro/Piper, full level, the Jarvis voice) and played on the phone (the
  player is started silently during the tap so phones allow sound later). confirm -> Yes/No buttons, dictate ->
  records the note next; both wait 2 min by id. Needs HTTPS (getUserMedia): the tunnel address; only TVs are
  moved to the home-network http address. Hidden on TV/kiosk browsers.
- **Family lights on the weather card** (2026-11-12; `Family.family_lights`, `.dot.*` in `grid.css`): one dot per person: `home` green, `place` blue (at a saved place), `moving` yellow blinking, `stopped` orange (an unsaved spot for `LIGHT_STOPPED_S` = 15 min, from `_stopped_since`: the tail run of points within `SPOT_STAY_M`), `off` grey (no recent fix).
- **Plain volume words = the Jabra** (2026-11-13): `parse_volume_command` takes "volume up/down", "volume 40", "turn it up", "louder", "speaker up" as the PC (Jabra) volume; `parse_music_command` only changes Spotify's volume when "spotify" or "music" is said.
- **Held infrared recordings** (2026-11-13, `remotes.trim_ir`, applied in `Remotes.press`): an IR code that is 4+ copies of one frame (gaps > 20 ms split them; copies must match within 35%) is sent as its first copy (2 copies still merged quick taps). The soundbar's Volume up was 17 copies (~2 s), so each phone-remote tap took 2 s on the server and taps queued (`web_slow_server` ~2000 ms on `/api/tv/.../key`). Stored codes are unchanged; 3-copy codes (TV Power) are left alone. Infrared sends are also spaced: the next waits until the last one's length (`ir_seconds`) + `IR_QUIET` (0.35 s) has passed, since taps 0.2 s apart were one held press to the soundbar.
- **Samsung page that never opens** (2026-11-12): `show_live` returns False when no page checks in within `PAGE_WAIT` + `OPEN_WAIT` (the TV accepted the remote connection but ignored `ed.apps.launch` and `ed.installedApp.get` until restarted); `tv_command` then says so instead of "Okay" (`tv_page_not_opened` in the log). A TV that refuses the connection (OSError, e.g. just restarted) gets `_tv_failed`'s plain "isn't answering ... restart it" instead of the raw error.
- **Profile picture framing** (2026-11-12, `people.html` `squarePicture`): picking a photo opens a move-and-zoom picker (drag, slider, pinch, wheel; up to 6x) and only the chosen square is uploaded; the server side (`Family.set_photo`) is unchanged. The original isn't kept, so re-framing means picking the file again.
- **Voice notes for Claude, both ways** (2026-11-23; `Engine.save_claude_note`, `Engine.say_claude_reply`): "take a note
  for Claude" appends to `~/Documents/sentinel_home/claude-notes.md` (+ Telegram). Claude's answer goes the other way:
  Claude writes `claude-reply.txt` beside it (a .tmp then mv); the command loop's 5-s tick reads it, deletes it, says it
  on the Jabra and sends "🤖 Claude: …" to Telegram (log `claude_reply_said`). A file, not a web endpoint: localhost is
  not trusted (cloudflared connects from 127.0.0.1), and only something on this PC can write the file.
- **Pet tracker → TV** (2026-11-23; `Switches.tv_show_page`, POST `/api/lost/tv`, `lost.html` `showOnTv`): a TV picker
  (TVs with a live page, `camera_tvs()`, last choice kept in localStorage) + "Show on TV" opens `#map=<pet ids>` the same
  way "show Xena's location on the TV" does.
- **The yard on the House page** (2026-11-24 voice note; `house.seen_things`, `Engine._house_seen`, `"seen"` in
  `/api/house/live`): rooms of kind `yard` are flat ground (lawn, driveway; optional `color`), left out of the page's
  scale so the house keeps its size. The drawing's `views` say where each camera looks: four spots in its picture
  (0-1) and the same four on the plan; `ground_point` is the plane-to-plane mapping (numpy solve), clamped near the
  four spots and to the far edge past the horizon. Listed: each camera's live tracks (2+ hits, 0.5+, seen in the last
  `SEEN_SECONDS`, feet = bottom middle of the box; vehicles 80% down) and the parked family cars from
  `PresenceTracker.spots` (a moving track over a parked spot is that car, not a second one). The page draws simple
  figures (`makeFigure`), glides them between polls and logs new arrivals. Rough by nature: flat ground, no lens
  correction, detection only runs while a camera sees motion. Views are hand-estimated per install (no editor yet).
- **Room temperatures on the House page** (2026-11-23; kind `thermometer` in `house.KINDS`, `Engine._thermometers`):
  the RM4's HTS2 sensor (`heater.inside()`, None when stale) is a placeable device; the room it sits in shows its
  temperature beside the room name and in the room list. Add more kinds of thermometer to `_thermometers`.
- **Live timeline** (2026-11-23; `timeline.LIVE_SECONDS`, `day_view()["live"]`, `timeline.html`): stops are listed newest
  first (1 = now). Today re-loads quietly every 15 s; a position under 15 min old is a pulsing dot (map follows it), and
  after the last stop ended a "Driving now" row shows time, miles and mph. Only as live as OwnTracks reports
  ("significant changes": ~20 s to 4 min while driving); move mode was declined (battery).
- **Old collar position warning** (2026-11-23; `Family.stale_collars`, `STALE_COLLAR_SECONDS` 15 min): "keep an eye on
  Xena" adds "Heads up: Xena's collar hasn't sent a location since 6:38am, so the map shows where Xena was then, not
  now." Spoken too: the outing command speaks the first sentence plus any "Heads up" sentence. Why: Jarvis said
  "watching Xena" over a 5-hour-old fix while the collar answered the base but had no GPS fix.
- **Offline helper** (2026-11-26, the user: "in a network outage ... an AI survival / home remedy / edible plant guide";
  `sentinel/engine/offline.py`, `sentinel/web/routes/offline.py`, page `/offline` + 🧭 Home tile, install in
  installation-guide.md "Offline helper", scripts + user units in `tools/offline/`). Two programs outside Sentinel, both
  user services on 127.0.0.1: Ollama (`gemma3:4b`, also reads photos; Nice 15, CPUWeight 20, idle I/O, 3 threads per
  request, unloads 5 min after the last question) and kiwix-serve (`--urlRootLocation=/library`, catalogue rebuilt
  from checksum-verified `*.zim.ok` files every 15 min, `--monitorLibrary`). Sentinel passes `/library/...` through
  behind its own sign-in (GET only, no cookies or other headers from the library server), so phones need no new port.
  An answer: kiwix full-text search (natural questions work; tag-list pages skipped) -> the best-matching paragraphs
  of the top 2 articles + snippets of the next 2, ~2000 characters (1100 spoken), because this CPU reads only ~30-35
  tokens/s (a 1300-token prompt took 37-45 s) and writes ~8/s -> the AI answers with sources. Measured: ~70 s on the
  page, ~35 s spoken. A photo is looked at once ("name the main thing", ~50 s), the library searched for that name and
  the second pass reads the name, not the photo again (that doubled the time to 2 min 20). Safety: the system prompt
  never calls a wild plant safe, and any question about eating wild things (or any photo) gets FIELD_GUIDE appended in
  code, whatever the model wrote; serious health questions start with "Call 911". One question at a time; the page
  starts a job and polls it (text streams in). **Fallback**: Telegram (`answer_with_assistant`) and voice
  (`_offline_voice`) ask it when Claude gave nothing (turned off for voice, internet down, limit used up, error);
  answers start "🧭 Offline:" and are never offered as commands. `Assistant.online()` looks for api.anthropic.com
  first (3 s, remembered a minute) so an outage doesn't wait out the claude command's own retries. Setting
  `offline_helper_enabled` (Settings → Telegram), `offline_ai_model`. Tests point it at port 9 (`_test_env`).
  Not built yet (agreed with the user): the local AI working out loosely worded *commands* before Claude (wants real
  examples from `telegram_not_understood` / voice logs first; controls stay on the fixed rules).
- **Local guides** (2026-11-27, the user: "regional wildlife info for foraging, hunting, raw material resources"):
  free PDFs (state wildlife field guides, hunting/fishing regulations, extension sheets, Army survival manuals, USDA
  canning, geology bulletins) in folders under "Offline Library/Local guides" on the backup drive (setting
  `offline_guides_folder`, else found on /media/<user>/*). Kiwix only reads .zim books and packing them into one
  needs zim-tools (not installed), so `sentinel/engine/guides.py` indexes them itself: `pdftotext` per page (niced) ->
  FTS5 table `pages` (porter stemming, bm25 with the title weighted) in recorded_videos/offline_guides.db, a cache
  left out of the nightly backup; re-read only when a PDF's size/mtime changes, every 30 min in a thread. A folder whose
  files have `.ok` markers (get-guides.sh) skips PDFs still without one (half-downloaded). `OfflineHelper.excerpts`
  reads 2 guide pages first when the question is about wildlife/foraging/hunting/fishing/trees/rocks (LOCAL regex, not
  a health question), else 1 after the books; their text comes from the index (no fetch). /guides lists them by
  folder and searches; /guides/page/<rowid> shows a page's text (readable on any phone) with prev/next and the
  original PDF at #page=N (/guides/file/<rel>, realpath-checked inside the folder). All USER role.
- **Sortify** (first called "Where is it?"; renamed by the user the same day) (2026-11-24, a voice note: "tell you a component like my darts or a 10 millimeter socket ... later I
  could say, hey Jarvis, where is it"; `sentinel/engine/things.py`, `recorded_videos/things.db`, page `/things`, Home
  tile): one row per thing = name as said, where (the words after the name, kept whole: "in the red toolbox"), is/are,
  who, when. `parse_put` ("my X is in Y" with my/our only, "I put/keep/left X in Y", "remember (that) X is in Y";
  "remember my X" has no place: by voice `Engine._things_voice` asks "Where are they?" and takes the next words through
  `VoiceReply.dictate`), `parse_find`, `parse_forget`, `is_list`. Registered once in the command registry just before
  the family "location" question (voice stage "late", Telegram too): a plain "where is Kate" or "forget X" is only
  taken when a thing by that name is kept (`_things_understood`), while "where did I put X" always is. Names compare
  by `key()` (articles and plurals dropped, "ten millimeter" = "10 mm"), then by words in common, then near spellings
  (Whisper's "stopper motor"). Not things: cars, phones, people words, "it" (`_NOT_THINGS`). Shared by the whole
  family; no private things.
  **Places and spots** (same day: the user had been typing "Desktop Small Blue Cabinet R1C3"): column `spot` = where
  inside the place ("R1C3", "second drawer"). `split_place` takes it off the end of a place said in one breath (a
  row/column, an ordinal + drawer/shelf/bin..., "drawer 3", or whatever follows a comma), `clean_spot` writes
  rows and columns as R1C3; old rows were split once when the column was added. A place keeps one spelling
  (`place_key`). `inside()` / `contents()` + `parse_inside` answer "what's in the blue cabinet R1C3?" (only when such
  a place holds something). The page groups by place then spot (numeric sort, the spot's photo), or A to Z; the two
  place boxes offer what's already kept (datalists). Two file inputs: one with `capture="environment"` (Take a photo:
  with only `accept="image/*"` the user's Android offered the gallery but no camera), one without (Choose).
  **Another name for it** ("is it smart enough to look for skeleton key?" for a thing kept as "antique-style key"):
  when what find() gives isn't `sure()` (the same name, or every asked word in a thing's name) and the assistant
  is on, `Things.pick` shows Claude the list (`PICK_SYSTEM`, numbers back, at most 3, or NONE) and the answer says
  "Probably the ...". By words alone "skeleton key" had found "keys" (a shared word). No answer from Claude = the
  words' result. The list is also in `assistant_context` for "where is ..." questions the registry didn't claim.
  **From a photo** (same day; `PhotoScans` in things.py, `Assistant.look`): the page shrinks the photo (1800 px
  canvas -> raw JPEG body, `X-Place` header; route raises `request.max_content_length` like Photos/Print), the server
  shrinks to 1568 px, keeps it in `recorded_videos/things_photos/<16 hex>.jpg` and asks Claude in a thread
  (`LOOK_SYSTEM`: JSON only, `{"items": [...], "unsure": [{"looks_like", "guess"}]}`; `parse_seen` cleans it). The page
  polls `/api/things/photo/<id>`, shows the items as tick-off chips and each unsure one as a question (guess button,
  type, skip), and only "Keep these" saves (`save()` takes the names the person ended up with, `put(another=True)`:
  the same name elsewhere is a different row; the photo's file name goes in `things.photo`). Scans live in memory
  2 h; `_tidy` deletes photos no thing or waiting scan uses; a thing moved by words loses its photo. The photo goes
  to Anthropic through `claude -p --input-format stream-json` with `--tools ""` (an image block on stdin; no file
  tool), only when `assistant_enabled`, counted against the daily limit: the one case where a picture leaves the
  house, and never a camera's (say so wherever that promise is written).
- **Addresses** (2026-12-19, a voice note: "a tile I can take pictures of or copy and paste addresses in and it creates an
  address book"; `sentinel/engine/addresses.py`, `recorded_videos/addresses.db`, page `/addresses`, Home tile 📇): one row
  per person/household (name, line1, line2, city, state, zip, country, phone, email, note, by, updated). In: a photo or
  pasted text goes to `AddressScans` (in memory only, photo too; 2 h): with "ask Claude" on, `Assistant.look`/`complete`
  with `READ_SYSTEM` -> JSON contacts (`parse_reply`; envelope "sender"/"recipient" role, the page unticks recipients);
  off, or Claude failing (the reason goes in the scan's `note`), the photo is read on this PC by RapidOCR
  (`read_photo_here` -> `ocr_lines`: reading order, blank line at a big gap, OCR's dropped spaces and "Ml" fixed) and
  text by `parse_text` (US style: blocks, one-per-line with commas, or run together: a new address starts after the
  "City, ST ZIP" line; phones/emails picked out anywhere; a stray line with no address or contact is dropped). Each
  found entry carries `update` = the book's entry with the same `key()` name or the same street+ZIP, and `unchanged`
  (nothing new: starts unticked). `AddressBook.keep` updates those (non-empty fields win, the old name kept when it's
  the same person) and adds the rest. Voice/Telegram: command "address book" (late stage, before "things"):
  `parse_ask` ("what's X's address/phone/email/contact info", "the address for X", "where does X live") is only taken
  when `find()` has someone by those words. `/addresses/contacts.vcf` = vCard 3.0 for phones. All USER role.
- **Darts link** (2026-11-24): optional setting `darts_url`, likewise = a 🎯 tile on Home (the scorer itself lives in the separate game site). "Let's play darts" / "show the dartboard on the TV" opens `<darts_url>/tv` (its scoreboard) on a TV, the same way as the dice game (`DARTS_WORDS`, `#map=darts`). The scorer's own page has "Show scoreboard on <TV>" buttons: it has no logins, so the Home tile's link carries a key (`?k=`, made once in `.darts_tv_key`, owner-only, not in git) which the scorer passes to `/api/local/darts_tv` (GET = the TVs, POST = `tv_show_page(.., "#map=darts")`); that route answers only this computer itself (127.0.0.1 without Cloudflare's headers) with the right key, so a phone that only scanned a game's QR code gets no TV buttons. Game-site side (2026-11-24, later): up to 10 players, the TV scoreboard goes to two columns above 5, and every game has its rules ("How to play" / "Rules").
- **Dice game link** (2026-11-21): optional setting `games_url` (Settings → Remote access; owner) = a separate family game site. Home page gets a 🎲 tile; "let's play Yahtzee" / "put the dice game on the TV" (`switches.GAME_WORDS`, `_TV_GAME`, checked before Spotify) goes through `camera_lookup` -> `#map=game`, which the TV page (grid.js `mapFromHash`) frames as `<games_url>/tv?new=1` (the game site makes or reuses a game ready to join). "Show the cameras" closes it like a map. The game itself is not part of Sentinel.
- **Location map on the TV** (2026-11-10; `Family.map_lookup/map_view/set_photo`, `templates/where.html`, `/where`,
  `/api/where`, `/person_photo/<id>.jpg`, POST `/api/people/<id>/photo`): "show me Kate's location" / "where Kate is" /
  "everyone's location" goes through the same path as "show me the front door": `Engine._camera_page` asks
  `map_lookup` first and returns `#map=<ids|all>`; the TV's camera page (grid.js `mapFromHash`) opens `/where` in a
  full-screen iframe (Back = hash pops = closed). The map fits everyone (no animation: Chrome 56), people within 60 m
  share a pin, labels go to the side away from a close neighbour, a pet alone gets Esri aerial tiles + the yard, else
  OSM (dark-inverted). Data by XMLHttpRequest every 15 s (old fetch drops the cookie). Pictures: the People page
  crops/shrinks to 400 px in the browser (requests are capped at 256 KB), the server re-encodes a 256 px JPEG
  (`<location db dir>/people_photos/<id>.jpg`, removed with the person). The frame needs X-Frame-Options
  SAMEORIGIN (DENY blanked the TV). Map tiles come through Sentinel (`/map_tile/<street|aerial>/z/x/y.png`,
  `sentinel/web/map_tiles.py`: fetched with Sentinel's User-Agent, kept a week on disk under `.map_tiles`):
  OpenStreetMap sent the TV's browser "Access blocked" tiles.
- **Fly-by on the TVs** (2026-11-13; `Planes.overhead`, `/api/planes/overhead`, `static/flyby.js` + `flyby.css`):
  the TVs' camera page (`TV_PAGE` only: Samsung + Fire TV kiosk) asks every 10 s; the server looks 10 nm round the
  house (the same 10 s position cache) and predicts from speed + heading (flat-ground, from the last-heard position
  `seen_pos` s ago) which planes will pass within 3 miles sideways (`FLYBY_NM`), any height, in the next 45 s (`eta`, and up
  to 15 s after). The page starts the fly-by so the plane is mid-screen at its closest point, once per plane per
  pass: a drawn side view of its kind (ICAO type code -> ~15 families: narrow, wide, quad, trijet, rj, ejet,
  turboprop, c130, airlifter, bizjet, twin, high/low-wing single, heli, fighter; else by ADS-B category) in its
  airline's colours (call-sign prefix -> `LIVERIES`; colours only, no logos; private planes a stable colour from the
  registration; military grey), crossing west->east or east->west as it really flies, contrail above 25,000 ft, and a
  card (airline + number or registration, type, from -> to, height, mph, heading). One at a time (queued).
  Costs: one adsb.lol call per 10 s while a TV shows the camera page (the Fire TV kiosk: all day).
- **3D printer** (2026-11-29; `sentinel/engine/printer3d.py`, `routes/printer3d.py`, `templates/printer3d.html`, `/3d`):
  a Bambu Lab printer, kept OFF the security camera grid on purpose (its own page + Home tile 🧊). All local: MQTT 3.1.1
  over TLS on 8883 (user `bblp`, password = the access code from the printer's Settings > LAN Only screen; the
  printer's certificate is signed by Bambu's own CA, so it isn't verified; the serial = the certificate's subject CN,
  needed for the topics `device/<serial>/report|request`). A small hand-written client (no new dependency): CONNECT,
  SUBSCRIBE, PINGREQ every 30 s, `pushall` on connect and every 5 min; the printer sends deltas, merged into one state
  (`merge`). Camera: `rtsps://bblp:<code>@<ip>:322/streaming/live/1` (only with "LAN Only Liveview" on), opened by
  `PrinterCamera` only while the page asks for pictures (25 s linger) or a print runs; ~30% of one core while open
  (1080p decode + 3 JPEGs/s). Config in `recorded_videos/bambu.json` (mode 600; setup card on the page, admins only;
  the code is never sent back to the page). Diary (`recorded_videos/printer3d/journal.json` + `prints/<id>/`): a job
  starts when gcode_state goes PREPARE/RUNNING with a new subtask (no "started" message for one already running when
  Sentinel connects; a restart mid-print carries on from the saved `current`); one camera picture per layer
  (every N layers so ~420 at most) -> `timelapse.mp4` with the bundled ffmpeg (libx264) when it ends + `cover.jpg`.
  Alerts (`Engine._printer3d_news`: Telegram photo then video, + Hear alerts; `printer3d_speak` off = Telegram only, nothing out loud): started (with ETA), first layer done
  (photo), paused unless by someone (stg_cur 16) or from the page, finished / failed (spoken 7-22 h), stopped
  (print_error 0x0300400C or the page's Stop: Telegram only). Commands: ledctrl, pause/resume/stop, print_speed; the
  printer's reply (same sequence_id) is checked: newer firmware may refuse non-Bambu clients without Developer Mode.
  "How's the print going?" (command "3d printer", voice late; Telegram adds a camera photo) and "show the 3D printer
  on the TV" (`_camera_page` -> `#map=printer` -> grid.js frames `/3d?tv=1`, Chrome-56-safe page).
  **Slicing** (`sentinel/engine/slicer.py`, Engine.slicer): Bambu Studio's CLI (Flathub `com.bambulab.BambuStudio`
  --user, or `bambu-studio` on PATH; this PC: 2.9.2 flatpak) with Bambu's system profiles FLATTENED (the CLI wants
  whole profiles; `inherits` chains resolved in `Profiles`): machine "Bambu Lab <model> <nozzle> nozzle", process by
  quality (default = the machine's default_print_profile), filament by the AMS spool's tray_info_idx = filament_id
  (else "Generic <type>"), `curr_bed_type` = Textured PEI Plate unless the filament's textured_plate_temp is 0 (PETG on
  the default plate failed "Filaments are not compatible with the plate type"). Args: --orient 1 --arrange 1
  --slice 0 --export-3mf; DISPLAY removed (the CLI's own plate picture fails anyway: it asks GLFW for OpenGL "3.5"),
  so `render_preview` draws one from the sliced 3MF's mesh (painter's algorithm, OpenCV) -> preview.png + put in the
  file as Metadata/plate_1.png. Benchy: 10 s. Send = implicit FTPS (990, TLS session reuse for data) to the printer's
  storage; 553 "Could not create file" = no USB stick (seen 2026-11-29: the X2D had none). Starting the print is left to
  the printer's screen (no project_file MQTT command: may need Developer Mode, and someone should check the plate).
  Jobs in recorded_videos/printer3d/jobs/<id> (newest 30), in memory only. Page card "Print something"; Telegram:
  `TelegramNotifier.document_handler` -> `Engine._telegram_file` (download_file, 20 MB Bot API limit) -> photo +
  buttons p3d:send / p3d:slot (re-slice with another spool) / p3d:no.
  **Plain words + library + Start** (`sentinel/engine/print_chat.py` = the Telegram/voice conversation, Engine.print_chat):
  `slicer.parse_request` turns "fuzzy skin, 20% infill, black, 2 copies, a brim, 50% bigger" into process overrides
  (fuzzy_skin external/all, sparse_infill_density/pattern, wall_loops, brim_type, enable_support/support_type,
  ironing_type, spiral_mode), quality, spool (colour name/type/label vs the AMS), --scale, copies (the model path
  repeated: --repetitions is refused by the CLI). The page's "Anything else?" box and a Telegram file's caption use it.
  Every model goes to recorded_videos/printer3d/models/<slug>/ (model.<ext> + meta.json with `last` settings); "print
  the shelf bracket again in black" (command "3d print by name", voice late, only claims when `match_model` finds a
  kept model >= 0.72) slices with last time's settings + the new words, uploads, then Telegram gets the part + a FRESH
  plate photo with ▶️ Start (p3d:start). Start = MQTT `project_file` (url ftp:///<file>, ams_mapping + ams_mapping2 for
  the dual-nozzle models, md5 from the 3MF); success only once gcode_state turns PREPARE/RUNNING within 25 s. UNTESTED on
  the real printer (no USB stick yet): the url form and whether the firmware accepts it without Developer Mode.
- **Planes overhead** (2026-11-10; `sentinel/engine/planes.py`, `templates/planes.html`, `/planes`, `/api/planes`):
  "what plane is that?" / "any planes around?" (command "planes", voice stage late) and "show me the planes" on the
  TV (`_camera_page` -> `#map=planes`; grid.js opens `/planes` instead of `/where`). Positions: adsb.lol
  `/v2/point/<home>/40` (free, no key), reused 10 s. Routes: adsbdb.com `/v0/callsign/<cs>` for airline-style call
  signs, kept 6 h; a route is told only when `route_fits` (the plane is within max(60 nm, 15%) of the
  origin->destination path and heading within 60 deg of the destination): adsbdb returns one route per flight number
  and airlines reuse numbers (live check 2026-11-10: 6 of 13 looked-up routes fit, the rest were other legs).
  Since 2026-11-11 the stops come first from adsb.lol's route list (`STOPS_URL`, vrs-standing-data.adsb.lol, the
  tar1090 data: stops in order, 404 for unknown numbers), then adsbdb's pair (also the airline's name); `pick_leg`
  tries every leg in order, then each leg the other way round (a number flown back). Live check 11-11: adsbdb alone
  0 of 6 airliners over the house fit, with adsb.lol + reverse 5 of 6.
  "That" = nearest by slant distance (ground + height). ICAO type codes -> names in `TYPE_NAMES`. adsb.im's
  position-aware routeset needs prior approval, so it isn't used. A USB ADS-B receiver could feed `nearby` later.
  Away from home (> AWAY_NM 5 nm) it looks over the asker: `planes.ASKER` (a ContextVar) is set by
  `Engine.answer_question` (Telegram first name -> person -> their phone fix, < 1 h old: `Engine.asker_spot`) and by
  `/api/talk` (lat/lon the page sends when geolocation is already granted, else the personal login's fix); `/planes` on a
  phone (not a TV UA) watches the browser's position and asks `/api/planes?lat=&lon=`. Planes on the ground are left
  out of answers (unless nothing flies); the map labels the closest 15 flying ones. Home page tile ✈️ Planes.
  "What was that" (also "plane" misheard as "playing" next to "flew over") ranks planes by their closest pass in
  the last LOOKBACK 180 s (walked back along track at ground speed). "Any military planes?" (kind "military"):
  /v2/point radius MIL_RADIUS_NM 150, dbFlags & 1 only, no route lookups; map: military red + always labeled.
- **Pet tracker** (was "Lost dog"; renamed 2026-11-13, big blue Recall button at the top; `Family.set_lost/lost_view` in `sentinel/engine/family.py`, `lost_command` in location.py, page
  `/lost`, `/api/lost*`): "Grace is lost" (page button, voice, Telegram) = every unpaused chat gets the news, the
  `remote_web_url` + `/lost` link and the last fix as a pin; the base's check-ins then ask the collar every
  OUTING_POLL_SECONDS (as an outing, but with no end) and a new pin goes out when the pet has moved >= 30 m, at most
  every 5 min. The search is kept in settings `lost_pets` (id -> since) so a deploy doesn't end it; "found" clears
  it. The page polls `/api/lost` every 5 s (fix, last 30 min of points, or since 15 min before the search) and shows
  the viewer's own position via `watchPosition` (https only, i.e. through the tunnel) with distance and heading.
  "lost" is registered before "going out" ("Grace got out" = loose). The yard alert carries the link too.
- **Heater cost card** (2026-11-11; `remotes.html` only, `#cost`, no server side): $/kWh, watts, hours heating a
  day, propane $/gal and boiler efficiency -> electric cost per day/month for 4-24 h, the same heat from propane
  (3,412 BTU/kWh, 91,500 BTU/gal), which is cheaper and the break-even propane price. Inputs in localStorage
  `sentinel-heat-cost`. Hours are the user's estimate: Sentinel can't see when the heater is heating.
- **Heater thermostat** (`sentinel/engine/heater.py`, card on `/remotes`, `/api/heater*`, state in
  `recorded_videos/heater.json`): holds a target with a remote-only heater (EdenPURE: 13-step setting, Auto/High
  mode, Power) by stepping its setting with the learned Temp up/down buttons from the BroadLink's HTS2 thermometer
  (`Remotes.climate`, smoothed). The setting is counted (STEPS+1 presses down, then up) on start, after a failed
  press and every 6 h. One step per 15 min; >3°F short = top step until within 1°F, then back to the step that held
  the target last time. Never presses Power or Mode (toggles, no feedback); every safety action is "all the way
  down" (>= 78°F, no reading for 10 min); bottom step and still 3°F over for 45 min = "may be on High" message.
  A power-monitoring plug (to see on/off; tabled) must allow for the fan running 1-5 min after Power off.
  SmartSwitches.extras = [heater, remotes] get the words no switch or TV took.
- **Learned remotes** (`sentinel/engine/remotes.py`, page `/remotes`, `/api/remotes*`, codes in
  `recorded_videos/remotes.json`): IR and RF buttons of things with only a remote (heater, soundbar, ceiling fans),
  sent by a BroadLink RM4 Pro/mini through python-broadlink (local encrypted protocol; "Lock device" must be off in
  the BroadLink app, which is only needed for Wi-Fi setup). Teaching runs on a thread the page polls: IR =
  `enter_learning` + `check_data`; RF = `sweep_frequency`/`check_frequency` (hold the button), then
  `find_rf_packet` + `check_data` (press again). The BroadLink is found at its saved address, else by broadcast
  (and again when a send fails, so a new address is picked up); after a miss it waits 60 s before searching again.
  Words: what's left after fillers must be exactly a remote's name plus one of its buttons ("soundbar volume up 3
  times", "power on the soundbar"; "turn the soundbar up" = Volume up). SmartSwitches hands over to it when no
  switch or TV matches, so Telegram, voice and Claude's suggestions all reach it. Toggle-only Power buttons are
  never sent for "turn on/off" (Sentinel can't see the state).
- **Wi-Fi motion sensors** (`sentinel/engine/wifi_motion.py`, firmware in `firmware/`, page `/sensors`,
  `/api/wifi_motion*`, known boards in `recorded_videos/wifi_sensors.json`, every score in
  `recorded_videos/wifi_motion/YYYY-MM-DD.csv` for 14 days). An ESP32-S3 measures CSI (52 sub-carrier amplitudes,
  normalised per frame against AGC jumps) and serves a "score" (mean per-sub-carrier std over 1 s, x1000) 4x/s at
  `GET /status`; Sentinel finds boards by their UDP hello (port 47301, the packet's source address is used) and
  polls once a second. Frames to measure: every board (firmware 2.x, one firmware for the Feather, XIAO and
  generic S3 boards) joins the home Wi-Fi and broadcasts fixed-rate HT20 MCS0 ESP-NOW frames 50/s on the router's
  channel, and measures only those frames (HT MCS0 20 MHz) from the other boards; a board that hears no other board
  pings the router 50/s and measures its replies. The router alone is not enough: on a weak link it falls back to
  802.11b (no CSI), even when the board leaves 11b out of its rates. Each board heard is its own "line" (`links` in
  /status, ids `<board>-<link>`, e.g. `8d24-df1c`; the router line `rtr` only while no other board is heard) with its
  own quiet level and motion. Two boards hearing each other measure one path from both ends: the Sensors page and
  `view()` group them by `path_id` (the two board ids sorted, e.g. `2350-8d24`), one card per path, moving when
  either end is; names are stored per path. Each board hears ~32-45 of the 50/s (it can't listen while sending).
  `GET /identify` flashes a board's LED for 20 s. A board on USB takes the Wi-Fi as one serial line
  `wifi<TAB>ssid<TAB>password`. The send-only `firmware/wifi_motion_beacon` still works as a line source. Motion: the 1 s
  median above 1.4x the quiet level for 0.5 s, held 15 s. The quiet level = the median of the last 30 s whenever
  those were steady (p90/p10 <= 1.25; still 1.08-1.13, walking 1.49-1.68), so a steady jump (someone settled
  next to a board, a door) is learned within ~1 min instead of reading as motion; re-learned after a board restart
  or a switch between beacon and router. Tuned on one evening's recording (`MotionJudge` is pure: replay the CSVs).
  A board on the far side of a stone wall barely sees anything: same floor, open line. Setup: a new board makes an
  open AP "Sentinel-Sensor-<id>" with a page at 192.168.4.1 (Wi-Fi password stays on the board); OTA via espota
  (password in the git-ignored `firmware/wifi_motion/secrets.h`). Routines can start on them (see Routines); the Sensors page sets a movement line per path (1.1-8x; real walks reach 5-12x,
  `ratios` in wifi_sensors.json), relearns a path's quiet level, names boards and flashes a board's LED.
- **Routines** (`sentinel/engine/routines.py`, `recorded_videos/routines.db`, page `/routines`, `/api/routines*`):
  "when X, only if Y, then Z". Triggers: camera sees person/vehicle/animal/delivery (`_on_object`, deliveries also
  count as vehicles), motion (`_on_motion`, every frame; a motion routine fires at most every 30 s per camera and
  ignores motion for 20 s after a routine switched a light), sunset/sunrise/clock time (`tick` every 5 s in the
  command loop), phone arrives/leaves Home (OwnTracks changes), family car arrives/leaves (`_on_household_change`).
  Wi-Fi motion sensor (`sensor`, path ids from `WifiMotion.paths()`; `WifiMotion.on_motion` -> `RoutineRunner.sensor`
  - Routines and a battery (2026-11-18): `only.battery_of` (person id) + `only.battery_below` (5-95 %): the person's last
    known `batt` (hook `battery`, `locations.fix(pid)`); unknown = skip; a dead/off tracker keeps its last level (still
    reminds); on the charger a T1000-E reads 100 (quiet). Page: "only when <person>'s phone or tracker battery is below".
  - Routines and the outdoor temperature (2026-11-12): trigger `{"type": "temp", "below"|"above": degrees}` (checked each minute in `tick`, fires once per crossing, re-arms `TEMP_REARM` back the other side; the first look only notes the side) and `only.temp_below` / `only.temp_above`. The number is the weather card's (`Engine._outdoor_temp`, hook `outdoor_temp`); unknown = the routine waits. The page's ONLY drop-down has below / above / between (between = both keys).
  on each moving reading, at most every 30 s per routine and path; "until quiet" uses `WifiMotion.last_motion`;
  no 20 s settling after a light switches, which only fools cameras). Sensor *rules* add groups to that trigger:
  `sensors` (any of these start it), `all` (must also move), `none` (must stay still), `within` seconds (default 5).
  A rule is decided `within` s after the movement that started it (`_decide`, a timer: the sensors react a few
  seconds apart as someone walks through), from each sensor's latest moving reading; one decision at a time per
  routine, at most every 30 s once it fired. The editor posts to `/api/routines/check` as you edit: the routine in
  words (or what's missing) and `RoutineRunner.replay()` over the last 24 h from `WifiMotion.moments()` (each
  single burst: path, start, end, peak x quiet level; table `moments` in wifi_motion.db, 7 days), counting a burst
  only if it reaches the path's movement line as it is now. It also polls `/api/wifi_motion` for live dots and a
  "would it go off now" line.
  Limits: dark/light (own sunrise-equation maths from Home place or the weather town; no location = 18:00-07:00),
  from/to hours (may cross midnight), days, nobody home (all location-sharing phones away). Steps: switch on/off
  (on "for N min" or "until_quiet N min" = until no motion on the routine's cameras; re-triggers extend it), Telegram
  text (+ the sighting's photo), say aloud; per routine, Telegram at most every 5 min and speech every 2 min
  (each routine on its own, so one routine per room names each room in turn). A light is only turned
  off by the routine that turned it on, never one switched on by hand; held lights are listed in
  `recorded_videos/routine_holds.json` and switched off at the next start. Stored by ids (cameras = host, switches,
  people, cars); `normalize()` accepts names. By voice/Telegram Claude emits `COMMAND: Routine {json}`; Sentinel
  describes it in its own words and saves it only after "yes" / the ✅ tap (a typed `Routine {json}` isn't saved).
  `routines.REQUEST` sends "new routine ..." phrases straight to Claude.
  Routines that only switch lights also fire on "maybe a person" (`CameraObjectTracker.maybe_people`): a moving
  (`Track.walked`, measured against the narrowest box) person track in the zone at >= 0.30 (`ROUTINE_PERSON_SCORE`; 0.33 caught the walk ~20 s late),
  logged as `maybe_person`. Alerts are unchanged. Why: a person walking through the back yard in IR scored 0.38
  (alert bar 0.45). Replayed 1,042 Back Yard night clips (Oct 27-Nov 2): 3 extra triggers (the real walk, a bug
  on the lens that also fooled the alert path, patio chairs at dusk once). Also: the weather card has a clock.
- **House page** (`sentinel/engine/house.py`, `templates/house.html`, `/house`, `/api/house*`, saved in
  `recorded_videos/house.json`: a floor plan is personal, so it never goes into git). A 3D drawing of the home in
  three.js r128 (MIT, served from `static/three/` so it stays local) with the real devices placed on it. The drawing =
  rooms (rectangles `parts` for hit-testing + an optional outline `poly`, a floor height `y` and ceiling `top` so a
  split-level can sit half a floor up or down, `level` 0/1, wall `gaps` = openings, `"door"` ones framed in yellow),
  features (steps, windows/sliding doors, doors, boxes for furniture/fireplace, rails) and text marks, all in the
  floor plan's own units (the page scales it to fit). It's replaced whole (`POST /api/house/drawing`); there is no
  wall editor yet: it's made from a floor plan or photos with Claude Code. Devices are placed by what they are
  (`switch:<id>`, `sensor:<board id>`, `camera:<camera address>`, never the web id, which changes every start, or
  the RTSP URL) with `POST /api/house/device`; ＋ Add device on the page lists every known device not yet on the map.
  `GET /api/house/live` (polled every 1.5 s) = paths (motion only, no score graphs), boards, switches and cameras
  (address + current web id for snapshots). A path's line lights up while it sees movement, and the room its
  midpoint is in lights up with it (a simple first rule; the routines' any/all/but-not rules could drive rooms
  later). Fire TV / smart-TV browsers start in the flat Top view with antialiasing off.
  Since 2026-11-11: remotes taught to the BroadLink are devices too (`remote:<remote name>`: spaces allowed for this
  kind only; `Remotes.renamed` -> `HouseLayout.rename_ref` keeps a renamed remote's place), drawn purple (a fan = a
  disc at the ceiling, soundbar = a bar, heater = a box); their card has a button per learned button
  (`/api/remotes/press`) and the heater's thermostat state (`house_live` adds `remotes` + `heater`). **Show ▾** hides
  room names, marks, device names, sensor lines or whole kinds of device (sensors, cameras, plugs, TVs, remotes),
  remembered per browser (localStorage `house.show`). **Device view** opens the device's own page: a camera full
  screen (`/live#cam=<web id>`), a TV's remote (`/live#remote=<switch id>`, read in grid.js), `/live#switches`,
  `/sensors` or `/remotes`.
- **Slow-page timing** (2026-11-11): every response carries `Server-Timing: app;dur=<ms>` and requests Sentinel took
  over 1 s are logged (`web_slow_server`, except `/stream`, `/api/talk`, TV screens). `static/slowlog.js` (home, live,
  house pages) watches the browser's resource timing and posts requests over 2.5 s to `/api/slow` (logged `web_slow`:
  path, total ms, wait to first byte, Sentinel's own ms, connection type). Big total with small `took` = the
  connection (phone network or Cloudflare tunnel), not Sentinel.
- **Telegram commands added:** `access` (remote-access guide) and `videos <when> [people|vehicles|animals] [camera]` (`sentinel/engine/queries.py`).
- **Web:** `/settings` covers status, cameras, detection, Telegram, recording, audio, remote access, password and help.
- **Home page** (`/`, `home.html`, 2026-11-04): weather, who's home, navigation tiles with live status (cameras, indoor
  movement, ...) and the switches. The camera grid moved to `/live` (`grid.html`; its header keeps only camera controls:
  Home, Timeline, Data saver, Zones, Switches, Reload). TV browsers (`TV_BROWSER` in `sentinel/web/context.py`: Fire TV "AFT..." in
  Fully Kiosk, Samsung Tizen) still get the grid at `/`, so kiosk start URLs didn't change. Other pages' back link = Home.
  Since 2026-11-07 the grid's script and styles are `static/grid.js` + `static/grid.css` (`grid.html` is only the
  markup). They load with `?v=<boot id>`, so a page that reloads itself after an update gets the new files; `BOOT_ID`
  and the first camera list stay inline in `grid.html` (they come from the server). `/static` needs no login.
  Tile order (2026-11-14): press and hold a tile ~0.45 s to lift it, drag, drop (touch + mouse events in `home.html`;
  a move before the hold ends is a scroll, a hold suppresses the tap and the phone's link menu). Saved per login in
  `recorded_videos/home_layouts.json` (`sentinel/engine/home_layout.py`, POST `/api/home_layout`, "household" or
  "person:<id>"; only tile keys = each tile's `data-key`); the page applies it before "Add more" sorting, unknown/new
  tiles go to the end, `[]` = Reset layout. `#main-tiles` uses `grid-auto-flow: dense` so wide tiles leave no holes.
- **Roles** (2026-11-11, `sentinel/web/roles.py`): guest < user < admin < owner. The shared household login
  (settings `web.auth`) is always the owner, so it can't be locked out; a person's own login carries `people.role`
  (`location.db`, "user" unless changed; `role_since` = when it was given). `roles.install()` adds one
  `before_request` that looks the route up in `ACCESS` (endpoint name -> minimum role, or a function of the URL's
  `<action>`) and answers 403 (JSON for the API, a small page otherwise) below that role. A route missing from
  `ACCESS` is the owner's only, and `tests/test_roles.py` fails until it is listed. Signed-out requests still get
  the route's own redirect/401. Login links and removing a login: any admin for a user/guest, only the owner for an
  admin (2026-11-27, `_admins_login` in routes/family.py). Rules about *whose* thing it is live in the routes: a user's own picture, timeline
  history and routines (`routines.owner` = "made by"; household ones are an admin's; a user's routine can't have a
  Telegram step until each person has their own chat), an admin can't delete or re-key another admin or give the
  admin role, a guest's recordings start on the day they became a guest. `OWNER_SETTINGS` (the Telegram token and
  chat ids, Claude, the Spotify client id, remote access, backups) are refused to an admin unless left unchanged
  (the page saves whole sections). `WebContext.viewer()` gives the request's `Viewer` (role, person); a personal
  login stops working the moment it is removed (`web_account`, and `WebAuthManager.revoke_user` ends its sessions).
  Pages: `<body data-role>` + `static/roles.css` hide elements marked `data-min="admin"`; that is tidiness only.
  **Change log**: `after_request` writes a line to `recorded_videos/changes.db` for the POSTs named in `CHANGES`
  (who, role, what, the thing's name; never values), repeats within 10 minutes folded into one; Settings → Change
  log (`/api/changes`, owner and admins). `/api/me` tells a page who is signed in. Not covered: Jarvis by voice and
  the Telegram chat. Still to come: device approval, guest passes that end by themselves, a Telegram chat per
  person, a view-only role for TVs.
- **Timeline privacy** (2026-11-11): a person's timeline is their own. `/api/timeline` lists only the viewer and
  the pets for a user; the owner and admins also get the others, limited to `OTHERS_TIMELINE_HOURS` (48):
  `Family.timeline_people(viewer, others, private=True)` drops older days and `timeline_day(..., since=)` reads no
  point from before the line, so the day that holds it shows nothing earlier. Where people are now is unchanged.
- **Notes** (2026-11-11, `/notes`, `sentinel/engine/notes.py`, `recorded_videos/notes.db`): notes and lists, each
  private ("Only me", the default for a note) or shared ("The family", the default for a list). `Notes` decides
  who may do what from the person asking: a private note exists only for its writer (anyone else, owner and admins
  included, gets "no longer exists"); a shared one is read and edited by every user; only the writer changes who
  sees it; the writer or an admin deletes a shared one. The household login is nobody in particular: what it writes
  is always shared. Lists change one item at a time (`/api/notes/<id>/items`: add / toggle / remove / clear_done) so
  two phones don't undo each other; the page refreshes every 15 s and keeps half-typed items. Deleting a person
  deletes their private notes and hands their shared ones to the household. Plain text on disk and in the backup
  (not encrypted); never part of Telegram, voice or the Claude context. Not in the change log (content, not setup).
- **Movement history** (`/sensors/history`, `/api/wifi_motion/events?day=`): stretches of indoor movement per path
  (gaps < 2 min merged) in `recorded_videos/wifi_motion.db`, 30 days. `WifiMotion.answer()` answers "any movement
  inside today?" / "anyone in the living room?" (a path named in the text) on Telegram and by voice; camera names or
  outdoor words keep a question with the cameras. The last day's movement goes into Claude's DATA.
- **Replay tool idea:** run the detector and tracker over a sample of a day's clips to check accuracy before changing thresholds.
- **Known issues for the user:**
  - The Rear Door camera (.11) looks at carport rafters, with an orange object against the lens.
  - The Garage camera clock is about 33 min slow (enable NTP on the cameras; needs admin).
  - The Cinnamon desktop in the xrdp session idles at about 300% CPU.
- **Next ideas:** delivery-vehicle recognition (CLIP zero-shot on vehicle crops), running detection on HD frames, a web events list with thumbnails, and an LLM/VLM chat ("did anyone come by?").

## Older status (Qt desktop era, kept for history)

- **Desktop app** (PySide6 + OpenCV) — multi-session: each camera has its own `MotionDetector` and profile in `settings.json` → `camera_profiles`.
- **RTSP** — discovery, sub-stream preference, per-host logins, reconnect timer when streams drop.
- **Motion** — MOG2, contours, night-bug filter, motion-triggered recording, Telegram clip request path respects **recording enabled**.
- **Zone / line gating (fixed logic, Apr 2026)**  
  - **No zones, no lines:** any qualifying motion can trigger.  
  - **Zones only:** centroid must be inside a polygon (**no longer bypassed** by empty entry-lines returning “true”).  
  - **Lines only:** line-crossing logic only (entry lines empty no longer makes `_line_crossed_for_track` return true).  
  - **Both:** zone **OR** line crossing.  
  - Line crossing uses **segment intersection** with the drawn segment.  
- **Vertical camera view** — `MotionDetector` applies `cam_orientation` **inside** `detect_motion()` so zones/lines match the UI; duplicate rotate removed from `MainWindow.update_feed`.
- **Embedded MultiView** — `QStackedWidget` so grid gets full feed area; grid tiles **letterbox** (`KeepAspectRatio`); **single-click** tile = active camera for controls; **double-click** = single view; overlay mode draws **each** camera’s zones on its own tile; `_ensure_grid_tiles` avoids rebuilding the grid every frame.
- **Camera dropdown** — connected sessions stay listed after discovery returns empty; `_ensure_camera_selectable` on connect; reconnect starts when all sessions drop.
- **Audio** — Piper preferred; **WAV amplitude scaled** from volume slider before `aplay`; pyttsx3 fallback.
- **Telegram** — `urllib` HTTPS to `api.telegram.org` (needs **internet egress** from the host, not the camera LAN).
- **Logging** — `sentinel/logging_utils.py` → append JSONL to `sentinel_events.log` (gitignored `*.log`): connect, read errors, stream drop, reconnect, recording toggle, volume, etc.
- **Web viewer (May 2026)** — Optional Flask server in `sentinel/web/`: `FrameBroker` receives the same display frames as the UI from `MainWindow.update_feed` (no second RTSP decode). Routes: `/login` (bcrypt + session cookie + IP lockout/backoff), `/`, `/api/cameras`, `/stream?id=…` MJPEG (query param — camera ids are often RTSP URLs with slashes), `/snapshot.jpg?id=…`. Defaults (merged): `web.bind_host=127.0.0.1`, `web.port=8088`; **`0.0.0.0`** common for LAN phones; refuse bind inside `web.camera_subnet_block`. `python -m sentinel.web.set_password` sets credentials. Logs: `web_login_*`, `web_session_revoked`, `web_server_start`. Deps: **Flask**, **bcrypt** in `requirements.txt`. Lazy package `__getattr__` in `sentinel/web/__init__.py`. Since 2026-11-07 the routes live in `sentinel/web/routes/`, one module per area, each with `register(app, ctx)` (`ctx` = `WebContext` in `context.py`: engine, broker, auth, session check, `config_guard`, `result`); `WebServer.start` only sets up and calls them. Deliberately not blueprints, so endpoint names stay the bare function names (`url_for("live_page")` in templates and code). New routes go in their area's module. **Cloudflare Tunnel:** see checklist section below + **`installation-guide.md`**.
- **GPU / VAAPI** — user chose to **hold off** on hardware decode (see plan `cpu_vs_gpu_decode` in Cursor plans if present); stay on OpenCV CPU decode until revisited.

### Runtime log review (Apr 29, 2026 sample)

From `sentinel_events.log` on disk (one file sample; **not** multi-day unless the app ran continuously and the file was not rotated):

- **Errors:** `camera_read_error` (frame read failures) and `camera_stream_dropped` clustered around transient RTSP/H.264 issues on **192.168.0.10** and **192.168.0.11**; **`camera_reconnect_success`** appeared (no `camera_reconnect_failed` in sample).
- **Risk:** each JSON line can include the **full RTSP URL with embedded credentials** — treat `sentinel_events.log` like a secret; consider **redacting URLs** in a future logging change.

---

## Docs (keep in sync when behavior changes)

- `readme.md` — user-facing overview + tables  
- `installation-guide.md` — venv, Piper (`requirements-piper.txt`, `models/`, `aplay`), Telegram network note, **web viewer + Cloudflare Tunnel / Tailscale**, logging, tests  
- `project-structure.md` — paths, new modules (`logging_utils.py`, `sentinel/web/`, `tests/`)  
- `handoff_summary.md` — this file  

---

## Known environment / safety

- **`settings.json`** — gitignored; may contain RTSP passwords and Telegram token — never commit.  
- **`sentinel_events.log`** — gitignored (`*.log`). **May contain RTSP passwords** in `camera_id` / URL fields — restrict file permissions and avoid sharing.  
- **GPU** — not used yet; decode + MOG2 are CPU-bound unless a future GStreamer/VAAPI or OpenCV-CUDA path is added (**deferred by user**).  
- **Git on agent host:** this environment often has **no `git` binary** — the assistant **cannot** run `git fetch`/`push` here. On your machine run:
  ```bash
  cd /path/to/sentinel-home
  git fetch origin && git status -sb
  git log origin/main..HEAD --oneline   # unpushed commits
  git log HEAD..origin/main --oneline   # commits on remote you lack
  ```
  Then `git add -A && git commit … && git push origin main` as needed.

---

## Piper quick reference

| Step | Action |
|------|--------|
| 1 | `pip install -r requirements-piper.txt` |
| 2 | Linux: `sudo apt install -y alsa-utils` → `aplay` |
| 3 | Add `models/<voice>.onnx` [+ `.json`] |
| 4 | Run app; console: `Piper TTS initialised with voice: …` |

Implementation: `sentinel/audio/alert_system.py` (`_apply_volume_to_wav`, `_speak_piper`).

---

## Cloudflare Tunnel (remote HTTPS) — operator checklist

**Full prose + example `config.yml`:** [`installation-guide.md`](installation-guide.md) → section **“Remote HTTPS with Cloudflare Tunnel (typical)”**.

Nothing in this repo installs or configures `cloudflared`; the user (or next chat) does that on the **Sentinel PC**. Summary:

| Step | Action |
|------|--------|
| 1 | **Web viewer OK locally:** Sentinel running, `web.enabled` true, password set (`python -m sentinel.web.set_password`), reachable at `http://127.0.0.1:8088` (or whatever `web.port` is). |
| 2 | **Install `cloudflared`** on the same PC (OS package or `.deb` from Cloudflare’s GitHub releases). |
| 3 | **`cloudflared tunnel login`** — browser; choose the Cloudflare **zone** that holds the domain (e.g. `example.com`). |
| 4 | **`cloudflared tunnel create <name>`** — creates tunnel; note UUID / credentials path under `~/.cloudflared/`. |
| 5 | **`cloudflared tunnel route dns <name> cams.example.com`** — creates DNS pointing at the tunnel (replace hostname). |
| 6 | **`~/.cloudflared/config.yml`** — map `hostname: cams.example.com` → **`service: http://127.0.0.1:8088`** (must match `settings.json` `web.port`; see install guide for full YAML including `http_status:404` fallback). |
| 7 | **Run as service:** `sudo cloudflared service install` then `sudo systemctl enable --now cloudflared` (or distro equivalent). |
| 8 | **Optional hardening:** Cloudflare **Zero Trust → Access** policy on `cams.example.com` (email OTP / Google) *before* Sentinel’s own login. |

**Bind host vs tunnel**

- **Tunnel-only (recommended for remote):** `web.bind_host` can stay **`127.0.0.1`** — `cloudflared` connects to localhost; cameras stay isolated; no extra LAN exposure.
- **Same Wi‑Fi phones without tunnel:** set `web.bind_host` to **`0.0.0.0`** or the PC’s LAN IP (not inside `web.camera_subnet_block`). Firewall may need **`8088/tcp`** allowed.

**Not done automatically**

- DNS hostname choice (`cams.*` vs other subdomain).
- Cloudflare Access policies.
- Troubleshooting: `journalctl -u cloudflared`, Tunnel **Metrics** in Zero Trust dashboard, verify ingress URL matches loopback + port.

---

## Suggested next-chat prompts

- “Read `handoff_summary.md`. Add GStreamer + VAAPI RTSP decode behind a feature flag and document deps in `installation-guide.md`.”  
- “Read `handoff_summary.md`. Add a UI button to tail the last N lines of `sentinel_events.log`.”  
- “Read `handoff_summary.md`. Redact RTSP credentials in `sentinel_events.log` (log host + path only).”  
- “Read `handoff_summary.md`. Add web viewer recording playback or CSRF tokens on logout POST.”  
- “Read `handoff_summary.md`. Help debug Cloudflare Tunnel → Sentinel web viewer (ingress, Access, MJPEG).”

---

## Next session checklist

- [ ] Read this file first.  
- [ ] Confirm user goal.  
- [ ] Run smoke checks before large refactors.  
- [ ] Update this file before ending: changes, validation, blockers, next steps.

---

## Session update template

### Date/Time  
### Goal worked on  
### Changes made  
### Validation performed  
### Open issues / risks  
### Next recommended step  

---

## Latest session update

### Date/Time

- Monday, May 4, 2026 (UTC-4) — optional HTTP web viewer + auth + docs

### Goal worked on

- Live multi-camera **web page** (MJPEG grid) with **login**, **bcrypt** password, **session cookies**, **IP lockout** with exponential backoff, **bind-host guard** so the server never listens on the camera-only subnet, **Cloudflare Tunnel** / Tailscale documentation. Isolated camera LAN unchanged.

### Changes made

- New package **`sentinel/web/`**: `frame_broker.py`, `auth.py`, `bind_util.py`, `server.py`, `set_password.py`, `templates/login.html`, `templates/grid.html`; lazy **`__getattr__`** in `sentinel/web/__init__.py` so lightweight imports skip NumPy.  
- **`sentinel/app.py`**: when `web.enabled` and `web.auth.password_hash` set, start `FrameBroker` + `WebServer` thread; pass broker into `MainWindow`.  
- **`sentinel/ui/main_window.py`**: `update_feed` publishes to broker (`web.published_frame` raw vs overlay path); `disconnect_camera` / stream-drop / empty sessions **unpublish** / **clear**.  
- **`sentinel/settings/manager.py`**: `WEB_VIEWER_DEFAULTS`, `ensure_web_defaults()`, `save_settings(..., force=)` for CLI. **`sentinel/__init__.py`** added (package marker).  
- **`requirements.txt`**: `Flask>=3.0.0`, `bcrypt>=4.0.0`.  
- **Tests:** `tests/test_frame_broker.py`, `tests/test_web_auth.py`, `tests/test_web_bind.py`.  
- **Docs:** `readme.md`, `installation-guide.md` (web + Tunnel + Tailscale), `project-structure.md`, this handoff.  
- **Handoff:** Added **“Cloudflare Tunnel — operator checklist”** section (table + bind-host guidance); install guide remains canonical for YAML/commands.

### Validation performed

- **`tests.test_web_bind`**: passes with system Python (no venv).  
- **Full suite** (`unittest discover`): not run in agent — image lacked `python3-venv` / preinstalled NumPy; user should run `pip install -r requirements.txt` in a venv and `python3 -m unittest discover -s tests -p 'test_*.py'`.

### Open issues / risks

- **Logout** is POST without CSRF token (home / tunnel use case; harden if exposed broadly).  
- **`web_login_*` events** may include `username_attempted` — low sensitivity; still local log.  
- Cloudflare free tier **video proxying** policy: keep `max_fps` / `jpeg_quality` modest or prefer Tailscale.

### Next recommended step

- **Cloudflare Tunnel:** follow the **“Cloudflare Tunnel (remote HTTPS) — operator checklist”** table above; paste-ready **`config.yml`** and commands live in **`installation-guide.md`** (Tunnel subsection). Prefer **`web.bind_host: "127.0.0.1"`** when using tunnel-only remote access.  
- Optional: run full unit tests locally; commit and push (agent host may lack `git`).

- Voice, commands vs questions (2026-11-12): `VoiceReply.done` (a switch/TV/music/volume command that worked: `tone("done")` instead of the sentence when `voice_quiet_commands`, default on) and `.final` (spoken, e.g. "Playing ..."); after either, `_conversation` doesn't listen for a follow-up.
- Voice follow-ups (2026-11-12): only after an open-ended answer. Claude ends such a spoken reply with a last line `MORE` (`assistant.split_more`) -> `VoiceReply.chat` -> `_conversation` listens `FOLLOW_UP_WAIT` (30 s); everything else is the last word. `Engine._voice_chat` (last 4 exchanges, `VOICE_CHAT_SECONDS`) goes into the next prompt as EARLIER IN THIS CONVERSATION.
- Web search for spoken questions (2026-11-12): `assistant_web_search` (off by default) -> `build_command(web=True)` gives Claude the WebSearch tool only (`WEB_MAX_TURNS`, `WEB_TIMEOUT_SECONDS`) and swaps the voice prompt's "can't look anything up" rule for `WEB_LOOKUP`. Voice only; Telegram never searches. Measured: a news question ~21 s, ~17k input tokens; a plain fact ~2 s.
- Print page (2026-11-17): `/print` (user role) -> `sentinel/engine/printing.py` `Printer`. Upload is the raw request body (not JSON) with `X-Sentinel-Request: 1` (CSRF: a custom header forces a preflight) and `X-File-Name`; the route lifts `request.max_content_length` to `MAX_BYTES` (30 MB) for itself only (the app's limit stays 256 KB). Kind is checked by first bytes (PDF/JPEG/PNG), then `lp -d <queue> -n copies -t title -o print-color-mode=... [-o page-ranges=...] [-o print-scaling=fit for photos]`; the temp file is removed once lp returns. Queue = settings `printing.queue`, else `lpstat -d`. Status asks the printer itself (`ipptool get-printer-attributes` on the queue's ipp:// device) and turns printer-state-reasons into plain words; `-report` reasons are ignored except media-empty (HP says an empty tray as `media-empty-report`). Jobs listed are the ones sent from here (in memory), done once `lpstat -o` no longer has them; Stop = `cancel` (only ours). Home tile `print` (needs `printer`), checked every 5 min.
- "Hey Jarvis" at a camera (2026-11-17): setting `voice_camera` (an IP; Settings > Audio) -> `Engine._start_camera_ear` -> `sentinel/audio/camera_ear.py` `CameraEar`. Needs the camera's admin login in camera_admin.json (`"car_light": false` = signals only, no car light): `CameraLights.ensure_sound` turns `<Audio><enabled>` on for stream 101 (recordings stay silent: HD recorder is `-map 0:v:0`). ffmpeg `-allowed_media_types audio` on `pipeline.hd_source()` -> s16le pipe (never a file) -> `BandPass` -> openWakeWord `hey_jarvis_v0.1` at `voice_wake_threshold`, gain `voice_gain` -> `SpeechEnd` (4 s wait, 7 s max) -> words via `VoiceAssistant.words` (no `voice_heard` log) or its own Whisper -> `Engine._ear_command`: `switches.parse` only, no TVs, no status questions. Light: `CameraLights.listening` (white) then `answer(host, 1|2)` flashes, then the original mode (kept in the light state file meanwhile). Light answers turned OFF 2026-11-17 (the engine passes no `light`; never seen in daylight, family asked to remove): CameraEar still supports one. Logs: camera_ear_wake (score), switch_changed source "camera voice", camera_ear_not_done; never the words. ffmpeg can ignore SIGTERM: `_end_ffmpeg` kills after 5 s (a leftover holds a camera connection). Tested at the back yard camera: 6/6 wakes (0.91-0.99), 5/6 commands heard.
- Voice requests on the timeline (2026-11-17): `sentinel/engine/voice_log.py` `VoiceLog` (voice_requests.db, 90 days): place, said, did, ok. `Engine._answer_from(place)` wraps answer_voice for the house mic ("Inside") and the Talk button ("Phone"); `_ear_command(text, place)` adds the camera's display name with `said=""` (outdoor words stay private) and switches with source `voice (<camera>)`. `/api/recordings` returns `voice` (user role and up; guests get []). grid.js: pink (#ff5fd2) 🎙️ Voice row + legend filter `voice`, list rows `voiceRow`. Setting is now `voice_cameras` (comma-separated IPs; checkboxes in Settings > Audio); `Engine.camera_ears` per camera. All three cameras are IPC-D3E43WD-S: mic yes, speaker no; ColorVu white light seemingly stays off in day mode (flash not seen at 10:30).
- Print black & white (2026-11-17): cups-filters 2.0.0's universal filter printed colour whatever it was told (print-color-mode=monochrome, ColorModel=Gray, even cupsColorSpace=18: the URF was always sRGB; checked with cupsfilter and the queue's PPD from http://localhost:631/printers/DeskJet.ppd). So `Printer._gray` makes a grey copy first: PDFs with Ghostscript (GRAY_PDF: pdfwrite, ColorConversionStrategy=Gray), photos with Pillow (convert L, EXIF-rotated). If it can't, nothing prints (no colour ink spent).
- Black & white now goes around CUPS entirely (same day): `Printer._send_gray` -> Ghostscript `jpeggray` 300 dpi per page (`-sPageList` for page ranges; photos via Pillow) -> ipptool Print-Job straight to the queue's ipp:// device (`IPP_PRINT`: image/jpeg, print-color-mode=monochrome (the printer also lists process-monochrome, so monochrome = black ink only), print-quality, print-scaling=fit, copies), one job per page (multiple-document-jobs-supported=false). Jobs show as `printer-<first id>`, done via Get-Job-Attributes, Stop via Cancel-Job. Colour still goes through `lp`. Verified 2026-11-17 11:2x: printer job 2 completed. The grey-PDF-via-lp path (`_gray`) remains only for a printer CUPS doesn't reach by ipp://.
- Photos to the old PC (2026-11-17): settings backup_photos_folder ("Backup of Photos", a folder on the backup drive outside "Sentinel Backup") + backup_photos_remote ("oldpc", ~/.ssh/config: 192.168.1.200 user luke, key ~/.ssh/oldpc_backup). `Backup._photos_to_remote` runs nightly after the drive step: rsync -rt --modify-window=2 (exFAT), NO --delete, into PHOTOS_DEST=PhotoBackup; result photos_ok, shown on Settings > Backup; failures go in the night's problems (Telegram warning).
- Photos page (2026-11-17): `sentinel/engine/photos.py` `Photos` + `routes/photos.py` + `photos.html`. Reads the backup drive (mount from `Backup.drives()` "ours", cached 30 s). Shared folders = setting `photos_shared_folders` (admin, Settings > Photos; never `Sentinel Backup`/`Family Photos`/system folders), read-only. Albums: `Family Photos/<owner>/<album>/` on the drive, rows in photos.db (owner person id, NULL = household login; shared flag). Private = owner only whatever the role. Index: background os.walk of shared folders + albums into photos.db (media + dirs with counts/cover), on start if older than 12 h, after settings change, admin "Look through the drive again"; SKIP_DIRS (AppData, Program Files...) and photos < 30 KB skipped outside albums (icons). Thumbs (320) and screen copies (2048, capped 3 GB) in recorded_videos/.photo_cache keyed by path+size+mtime. Uploads stream to the drive (500 MB max), type by magic bytes, never overwrite and never reuse a name (used_names) because the nightly copy is --ignore-existing. Backup copies `Family Photos` to oldpc:FamilyPhotos too.
- Photos home-network only (same day, the family's choice): `WebContext.from_home_network()` = no Cf-Connecting-Ip/Cf-Ray header (cloudflared always adds them) and remote_addr in HOME_NETS (RFC1918, loopback, fc00::/7; not ip.is_private, which counts documentation blocks). routes/photos.py `before_request` refuses every PHOTO_ENDPOINTS route otherwise (the page renders photos_away.html with `ctx.home_base` + /photos). Also fixed: Photos cache/db paths are absolute (send_file reads relative paths from the Flask package folder: every thumbnail 404'd on day one).
- Photos over Tailscale too (same day): `from_home_network(tailscale=True)` adds TAILSCALE_NETS (100.64.0.0/10, fd7a:115c:a1e0::/48); web.bind_host gets this PC's Tailscale IP (server `_tailscale_address` -> `ctx.tailscale_base`, shown on photos_away.html with the home address, as text to type: Chrome refused the link from the tunnel page to a private address, ERR_TOO_MANY_RETRIES, and never connected).
- Outdoor words (same day, the family's choice): what's said after "Hey Jarvis" at a camera is now kept like the house mic (voice_log `said`, and a `voice_heard` log line with source = the camera name); the privacy wanted was for conversations outside, which are still never kept (only post-wake-word audio is transcribed).
- Voice clips (same day): `VoiceLog.add(..., audio=)` saves what was said after the wake word as a 16 kHz WAV (first 20 s) in recorded_videos/voice_clips/<id>.wav, CLIP_DAYS 30 (words 90). Sources: VoiceAssistant.last_audio (set in _hear), PhoneTalk.last_audio, CameraEar passes it to act(text, audio). `/voice/clip/<id>` (user role) plays it; grid.js `playVoice` (▶ on the pink mark's summary and on list rows).
- Outdoor Jarvis and the dogs (same day): `_ear_command` also takes location.outing_command (watch / out / back in -> family.start_outing) and beep_command (recall -> family.beep_pets) before switches. Not lost_command (it messages every chat).
- Album files (2026-11-17, 7c70127): an album (`Family Photos/<owner>/<album>`) lists any file, kind "file" (📄 tile,
  Download only via `send_file(as_attachment=True)`, never inline; no thumbnail, never the cover). Hidden/dot files are
  skipped everywhere; shared folders stay photos+videos only. The old PC's Documents/Downloads are in luke's private
  album "Old PC Files": seen only when signed in as luke (the household login can't see private albums).
- Fire TV after a power cut (2026-11-17, 22be379): `FireTVDriver._screen_on` also reads `/proc/uptime` in the same ADB
  call; `_after_start`: uptime < `BOOT_WINDOW` (600 s) and an Amazon home screen/screensaver (`HOME_SCREENS`) in front
  (`dumpsys window | grep mCurrentFocus`) -> launches Fully once for that power-up (`firetv_live_after_start`). Another
  app in front = someone chose it: that power-up is marked handled. Fully's own remote admin (2323) is off.
- Outdoor Jarvis vs birds (2026-11-18, f0bba09): `camera_ear.voice_share` = share of FFT energy in 100-1000 Hz of the
  audio after the wake word; under `VOICE_SHARE_MIN` (0.3) -> `camera_ear_not_voice` and no Whisper. Real yard requests
  measured 41-73 %, bird false wakes 2-16 %.
- Telegram send log (2026-11-18, d29f3a3): `telegram_notifier._open(request, timeout)` wraps every send (`_post_json`,
  video 120 s, photo 20 s): `telegram_send_failed` (warning) or `telegram_send_slow` (> `SLOW_SEND_SECONDS` 5 s), with
  the method name only (the URL has the bot token). Late alerts on the phone with no such events = Telegram held them.
