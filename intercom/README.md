# intercom

A LAN-only page that shows your Hikvision intercom (plus up to two more
cameras) and opens the gate with one hold-to-open button. No login, no
vendor app, no cloud.

```
browser ──https──▶ reverse proxy ──http :8099──▶ intercom-app ──ws──▶ go2rtc ──rtsp──▶ intercom
                                                      │
                                                      └── ISAPI digest PUT (open door)
```

Install instructions live in [../docs/INSTALL.md](../docs/INSTALL.md); the
reasoning behind the split into two services is in
[../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md). **Read
[../SECURITY.md](../SECURITY.md) before you expose this anywhere** — it opens
a physical gate and asks nobody who they are.

## Layout

| Path | What |
| --- | --- |
| `docker-compose.yml` | `go2rtc` (host network) + `intercom-app` (bridge, port 8099) |
| `go2rtc.yaml` | stream definitions; credentials come from the environment |
| `Dockerfile`, `requirements.txt` | the app image (Python 3.13, FastAPI) |
| `app/main.py` | API: health, stream status, WS/MJPEG proxy, gate open, gate log |
| `app/gatestate.py` | gate open/closed from a Frigate classifier over MQTT, for display |
| `app/autoclose.py` | "open and close again": closes the gate after a quiet minute, from Frigate's events |
| `app/sound.py` | feedback tones on the intercom's speaker for accepted / refused codes |
| `app/qr.py` | QR scanner: MQTT-triggered, verifies codes with gatekeys, opens the gate |
| `app/static/index.html` | the page: MSE player, hold-to-open button, status |
| `tools/probe.py` | asks the device which door endpoint and RTSP path are real |
| `tools/make_test_qr.py` | printable A4 sheet of QR codes at 100/60/40/25 mm |
| `tools/make_icons.py` | regenerates the home-screen icons (stdlib only) |
| `tools/npm-proxy-host.sh` | optional: creates an nginx-proxy-manager host and LAN-only access list |
| `.env.example` | every setting, with comments; copy to `.env` (0600) |

## Quick start

From the repository root, `./build.sh setup intercom` copies `.env.example`
into place; or by hand:

```sh
cp .env.example .env && chmod 600 .env
$EDITOR .env      # INTERCOM_HOST / INTERCOM_USER / INTERCOM_PASSWORD at least
```

Confirm the device's endpoints before trusting the defaults — the door path
and the RTSP path differ across Hikvision families, and this is the one step
that saves an evening of guessing:

```sh
docker compose build
docker compose run --rm intercom-app python tools/probe.py
```

Put the working RTSP path in `RTSP_PATH` and the door id in
`INTERCOM_DOOR_ID`. If the capabilities show no door control at all, the
device is a camera family rather than a door station, and the gate endpoint
needs a different approach.

Then start it:

```sh
docker compose up -d
docker compose logs -f
curl -s http://localhost:8099/api/health
```

## API

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/` | the page |
| `GET` | `/api/health` | liveness for the compose healthcheck |
| `GET` | `/api/cameras` | camera list, site name and cooldown; drives the UI |
| `GET` | `/api/stream/status` | `device_reachable`, `go2rtc_up`, `stream_active`, `viewers` |
| `WS` | `/api/stream/ws?src=intercom` | go2rtc MSE websocket, proxied |
| `GET` | `/api/stream/mjpeg?src=intercom` | fallback for browsers without MSE |
| `POST` | `/api/gate/open` | `200 opened`, `429 cooldown / rate_limited`, `503 device_unreachable`, `502 device_error` |
| `GET` | `/api/gate/log?limit=50` | newest attempts first |
| `POST` | `/api/gate/auto` | open and close again: `200 opened` (pulsed) or `watching` (was already open), `409 state_unknown / already_running / unavailable`, else as `/api/gate/open` |
| `DELETE` | `/api/gate/auto` | cancel the running session; pulses nothing |
| `GET` | `/api/gate/state` | `state` (`open` / `closed` / `unknown`), `since`, `reason` when unknown, and `auto` (the open-and-close session) |
| `GET` | `/api/qr/status` | `mqtt_connected`, `scanning`, `persons_at_gate`, `frames_scanned` |
| `GET` | `/api/qr/log?limit=50` | decoded QR codes, newest first; gate codes masked (`GK-…RT (17 chars)`), test-sheet codes whole |
| `GET` | `/api/sound/status` | feedback tones: enabled, volume, cue lengths, last played |
| `POST` | `/api/sound/test?cue=success` | play a cue now (`success` / `error`), to judge them from the gate |

Every gate attempt is appended as one JSON line to `/data/gate.log` in the
`intercom-data` volume, with timestamp, source IP (`ip`), the TCP peer
(`peer`), `X-Forwarded-For` as sent, user agent and outcome. `ip` comes from
the forwarded headers only when `peer` is in `TRUSTED_PROXIES`; otherwise it
is the peer, and `forwarded_for` is just what the client claimed. With no authentication in front of the page, that log is
the only way to ever answer "who opened the gate at ten past two":

```sh
docker compose exec intercom-app tail -n 50 /data/gate.log
```

## Cameras

Slot 1 is the intercom. Slots 2 and 3 are optional extra cameras: set
`CAMERA2_HOST` (and optionally `CAMERA2_NAME`, `CAMERA2_USER`,
`CAMERA2_PASSWORD`, `CAMERA2_RTSP_PATH`, `CAMERA2_RTSP_PORT`) in `.env`, then
`docker compose up -d`. The login defaults to the intercom's. `CAMERA3_*`
works the same way.

With two cameras the page stacks them; with three or four it is a 2×2 grid
(with three, the fourth slot stays empty). On a screen taller than wide, such
as a phone held upright, they form one full-width column instead. Tap a cell to fill the screen, and use Back to return. The gate button stays available in every view.
They do not have to be Hikvision — anything with an RTSP URL works; see
[../docs/CAMERAS.md](../docs/CAMERAS.md) for known paths and for how to go
beyond three.

## QR codes at the gate

Optional. A code held up to the intercom opens the gate if
[`../gatekeys`](../gatekeys) says it is valid at that moment. This app decides
nothing: it decodes, asks, and acts on the answer.

```
frigate ──frigate/events──▶ mosquitto ──▶ intercom-app ──MJPEG──▶ go2rtc
         (person on 'gate')                    │  decode 8 fps
                                               ├──POST /api/verify──▶ gatekeys
                                               └── valid? open the gate (same
                                                   lock and cooldown as the button)
```

It needs [Frigate](https://frigate.video) with an MQTT broker, because that is
what says "someone is standing at the gate". Without them the scanner stays
off and everything else keeps working.

- `GATEKEYS_URL` / `GATEKEYS_TOKEN` in `.env` point at gatekeys; the token
  must match `GATEKEYS_VERIFY_TOKEN` there.
- `QR_ACTION=log` decodes and logs the verdict but never opens — prove it at
  your own gate this way first. `QR_ACTION=open` (the default) opens.
- The person at the gate hears the verdict: a rising chime for accepted, a
  low double beep for refused. See [Feedback tones](#feedback-tones-at-the-gate).
- gatekeys unreachable means no code works; the button is unaffected. It
  never fails open.
- An opening by code is in `/data/gate.log` like any other, with `ip: "qr"`
  and the key's name. The refusal reason lives in `/data/qr.log` and in
  gatekeys' own event log.
- A Frigate `new`/`update` event for a `person` on camera `QR_FRIGATE_CAMERA`
  starts a scan session; `end` for every such person stops it (or
  `QR_STALE_SECONDS` of silence, in case an `end` was missed).
- **No MQTT, no scanning.** There is deliberately no "scan all the time"
  fallback. A lost broker connection ends any running session and it resumes
  on the next person after reconnecting.
- Give the app an MQTT account that can only *read* `frigate/events`, so it
  cannot send Frigate commands.
- Each code is logged once per 30 s (`QR_REPEAT_SECONDS`).
- After the last person leaves, the stream stays open and keeps decoding for
  `QR_LINGER_SECONDS` (90). go2rtc starts an ffmpeg transcode per session and
  the first frame takes ~2.4 s — on a five-second visit that is half the
  session spent blind, so a warm stream is worth the idle CPU.

### How big does a printed code have to be?

Print a test sheet — the same code at four sizes, each labelled, the size
encoded in the text so the log says which tile was read:

```sh
docker run --rm -v "$PWD:/out" intercom-app:latest \
    python tools/make_test_qr.py /out/gate-qr-test.pdf
```

Measured on a 4 MP intercom in daylight, held at arm's length: all four sizes
read, including 25 mm, which covered only **61x54 px** in frame. Take that as
the floor and print real codes at 40 mm or larger — which is what gatekeys'
printable card does.

`QR_DEBUG_FRAMES` keeps the last N frames seen with someone at the gate in
`/data/qr-frames/`, one a second, oldest overwritten. That is how to find out
*why* a code did not read instead of guessing. Those frames are stills of
whoever stands at your gate: switch it on for a debugging session, then set it
back to 0 and delete the directory.

Test the whole path without anyone at the gate (send an `update` rather than a
`new`, so Home Assistant sends no notification):

```sh
docker run --rm --network host eclipse-mosquitto:2 mosquitto_pub \
  -h "$MQTT_HOST" -u "$MQTT_USER" -P "$MQTT_PASSWORD" -t frigate/events \
  -m '{"type":"update","after":{"id":"test","camera":"gate","label":"person"}}'
# ...then the same with "type":"end" to stop it.
```

## Feedback tones at the gate

A refused code looks exactly like a code that was never read: the gate just
does not move. So the intercom answers out loud — a rising three-note chime
when gatekeys accepts a code, a low falling double beep when it does not. On a
valid code the gate controller adds its own voice message a moment later, which
is why the chime is kept under half a second.

The intercom has no "play this file" API. What it has is the two-way audio
channel meant for answering the door, so `app/sound.py` claims that channel and
pushes the tone down it:

```
PUT /ISAPI/System/TwoWayAudio/channels/1/open
PUT /ISAPI/System/TwoWayAudio/channels/1/audioData   <- G.711 u-law, 8 kHz mono
PUT /ISAPI/System/TwoWayAudio/channels/1/close
```

The cues are not audio files: they are synthesised as u-law bytes at import, so
there is nothing to ship and no ffmpeg in the app image. A whole cue takes about
a second end to end, and it is fired and forgotten — the relay never waits on a
beep, and a speaker that fails never stops a code being verified.

```sh
# hear them from the gate without printing a code first
curl -X POST 'http://localhost:8099/api/sound/test?cue=success'
curl -X POST 'http://localhost:8099/api/sound/test?cue=error'
```

- `INTERCOM_SOUND=off` silences them; the scanner is unaffected.
- `INTERCOM_SOUND_VOLUME` (0..1, default 0.7) scales the synthesised tones. The
  device's own speaker volume multiplies it — turn that down first if it
  carries too far at night.
- A cue is skipped while a call is in progress: a visitor talking to the house
  outranks a beep.
- While one cue is playing another is dropped rather than queued, so the beep
  always refers to the code just shown.

Device quirks this had to be built around, all confirmed against the real unit
(DS-KV8213-WME1(C), firmware V3.7.0):

- The response to `audioData` must not be read — the device answers its headers
  at once, then holds the connection until a ~10s idle timeout.
- The connection must stay open while the audio plays; the device plays from the
  socket, so hanging up early cuts the cue short.
- Its digest nonce expires within a couple of seconds and it then answers `401`
  with no fresh challenge, so every request does its own challenge/response.
- Its echo canceller flattens a steady tone, which is why the cues are short
  bursts with hard onsets.

## Gate position

Optional, display only. The app cannot read where the gate is (see
Behaviour notes), but a camera can: a Frigate state classification model
watching the gate through another camera publishes `open` / `closed` over
MQTT. Set `GATE_STATE_TOPIC` to that topic and the page shows
"GATE IS OPEN · SINCE 09:03 · PER CAMERA" above the status line, and labels the
button "Close gate" while it is open.

- `open` means "not fully closed": half-way and moving included.
- It is a camera's opinion. The button, the QR scanner and the cooldown never
  consult it; the video stays the truth. The one thing that does act on it is
  [Open and close again](#open-and-close-again).
- Frigate publishes the state only when it changes, and not retained, so the
  last state is kept in `/data/gate_state.json` across restarts of this app.
- The page says "POSITION UNKNOWN" rather than a remembered value when MQTT is
  down, when Frigate is not `online` (its retained `<prefix>/available`
  topic), and after a Frigate restart until Frigate reports again.
- It uses the QR scanner's MQTT account, which then also needs read access to
  `GATE_STATE_TOPIC` and `<prefix>/available`.

## Open and close again

A second button, "Open and close again automatically" (held like the first):
it opens the gate, waits until nobody is using it, and closes it. Made for a
delivery, the mail, a car driving in.

It needs [Gate position](#gate-position) and the MQTT account; without them
the button is not there. "Close" is just another pulse on a relay that steps
open → stop → close, so every pulse of a session depends on what the camera
reports right before it.

1. Gate reported closed: pulse, then wait for the camera to see it open.
   Already open: no pulse, only watch. Position unknown: refused.
2. Watch Frigate's `<prefix>/events` on `GATE_ACTIVITY_CAMERAS` (default: the
   intercom's camera and the one the position classifier looks through). Any
   tracked object is activity: a person, a car, a dog.
3. After `GATE_AUTOCLOSE_QUIET_SECONDS` (60) without activity, and with the
   gate still reported open: pulse, then wait for the camera to see it closed.
4. Not closed a minute later (the photocell saw something Frigate did not,
   and the gate went back open): back to 2, and another quiet minute before
   the next pulse. After three closes that did not take it gives up and
   leaves the gate open.

The page shows where a session is ("No activity — the gate closes in 42 s")
and the button turns into "Cancel automatic closing".

- Not knowing is not quiet: with the position unknown, MQTT down or Frigate
  offline the countdown does not run.
- An object that stops moving still counts for `GATE_AUTOCLOSE_PARKED_SECONDS`
  (120), then no longer, so a car parked in view does not keep the gate open.
  A car that stands still *in the gateway* for longer than that plus the quiet
  minute is no longer seen as activity.
- Watch the cameras that see what the photocell sees. A camera that tracks
  only people does not see a car leaving; add the one that does to
  `GATE_ACTIVITY_CAMERAS`.
- Any other pulse (the first button, a QR code) ends the session, and so does
  the gate being reported closed: someone took over.
- Never quiet for `GATE_AUTOCLOSE_MAX_SECONDS` (30 minutes): it gives up and
  leaves the gate open. Restarting the app also forgets a running session.
- Every step is in `gate.log` (`action`: `auto_open`, `auto_watch`,
  `auto_close`, `auto_end`).
- It is not a safety device. Frigate can miss a person; the gate's own
  photocells and force limit are what stop it closing on someone.

## Home-screen icon

The site is installable. iPhone: open it in Safari, Share, "Add to Home
Screen". Android: Chrome menu, "Add to Home screen" or "Install app". It then
opens full-screen under `SITE_NAME`. There is deliberately no service worker
and no offline cache: a cached page at a gate would be misleading. Icons are
generated by `tools/make_icons.py` into `app/static/icons/`.

## Behaviour notes

- Hold-to-open (one second) is the confirm gesture; a tap does nothing. A
  mis-tap on a phone should not open the gate to the street.
- The gate's position cannot be read by this app: the intercom pulses a relay
  that other openers share, and a typical gate controller steps open → stop →
  close on each pulse. A successful press reports "signal sent"
  (`opened` in the API and the log means exactly that); the video is the truth.
  A camera can still report it for display: see [Gate position](#gate-position).
- Phone on its side (not a tablet): the active camera goes full screen with the gate button
  and status floating over it; tap the video for real browser fullscreen where
  supported. Swipe sideways to step through cameras.
- Cooldown (`GATE_COOLDOWN_SECONDS`, default 5) and rate limits (6/min per IP,
  20/min global) are enforced server-side; the button mirrors them. The per-IP
  limit uses the address from `X-Forwarded-For` only when the request comes
  from a proxy listed in `TRUSTED_PROXIES`.
- The cooldown starts on every attempt that reached the device, including
  failures, so an unhappy intercom is not hammered.
- Stream loss shows an overlay within about five seconds instead of a frozen
  frame; the page reconnects with backoff and re-syncs to live.
- go2rtc's API is bound to the compose bridge gateway (`172.30.9.1:1984`), so
  only `intercom-app` can reach it. That API exposes the stream URL with the
  credentials in it, which is why it must not be on the LAN.
