"""
Feedback tones on the intercom's own speaker.

A QR code held up to the camera gets no answer from the gate when it is
refused: the gate simply does not move, which looks exactly like a code that
was never read. This module gives the person at the gate an immediate answer.

The intercom has one speaker and no "play this file" API. What it does have is
the two-way audio channel meant for answering the door:

    PUT /ISAPI/System/TwoWayAudio/channels/1/open       claim the channel
    PUT .../audioData   <raw G.711 u-law, 8 kHz mono>   the device plays it
    PUT .../close                                       release it

So the cues are not files: they are synthesised here as u-law bytes at import
(a few kB, no ffmpeg, nothing to ship) and pushed down that channel.

Things learned from the device (DS-KV8213-WME1(C), firmware V3.7.0) that the
code below depends on:

  * The response to audioData must not be read. The device answers its headers
    at once but then holds the connection until a ~10s idle timeout, so reading
    the body blocks for ten seconds per cue.
  * The connection must stay open while the audio plays; the device plays from
    the socket, not from a buffer it owns. Hanging up early cuts the cue short.
  * Its digest nonce expires within a couple of seconds and it then answers 401
    with no new challenge, which no HTTP client retries on its own. Each request
    therefore does its own challenge/response, which on the LAN costs ~10ms.
  * Its echo canceller fights a steady tone, so the cues are short bursts with
    hard onsets. That is also what reads as a "beep" rather than a hum.

Playing a cue never blocks the gate and never raises: the relay matters, the
beep does not. A cue is skipped while a call is in progress rather than
hijacking the speaker from someone actually talking to a visitor.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time

import httpx

log = logging.getLogger("intercom.sound")

SAMPLE_RATE = 8000  # G.711 is 8 kHz mono; the device accepts nothing else.

INTERCOM_HOST = os.environ.get("INTERCOM_HOST", "")
INTERCOM_USER = os.environ.get("INTERCOM_USER", "")
INTERCOM_PASSWORD = os.environ.get("INTERCOM_PASSWORD", "")
AUDIO_CHANNEL = os.environ.get("INTERCOM_AUDIO_CHANNEL") or "1"
# Off turns the speaker feedback off without touching the QR scanner.
ENABLED = (os.environ.get("INTERCOM_SOUND") or "on").strip().lower() not in ("0", "off", "false", "no")
# Amplitude of the synthesised tones, 0..1. The device's own speaker volume
# multiplies this; turn that down first if the gate is near a bedroom window.
VOLUME = max(0.0, min(1.0, float(os.environ.get("INTERCOM_SOUND_VOLUME") or 0.7)))
SOUND_TIMEOUT = float(os.environ.get("INTERCOM_SOUND_TIMEOUT") or 4)

_BASE = f"http://{INTERCOM_HOST}/ISAPI/System/TwoWayAudio/channels/{AUDIO_CHANNEL}"
_CALL_STATUS_URL = f"http://{INTERCOM_HOST}/ISAPI/VideoIntercom/callStatus"


# --------------------------------------------------------------------------- #
# G.711 u-law
# --------------------------------------------------------------------------- #

_SEG_END = (0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF)


def _linear_to_ulaw(pcm: int) -> int:
    """One 16-bit sample to one u-law byte (ITU-T G.711, the Sun reference)."""
    pcm >>= 2  # u-law works on 14 bits
    if pcm < 0:
        pcm, mask = -pcm, 0x7F
    else:
        mask = 0xFF
    pcm = min(pcm, 8159) + 33  # clip, then bias
    for segment, end in enumerate(_SEG_END):
        if pcm <= end:
            return ((segment << 4) | ((pcm >> (segment + 1)) & 0xF)) ^ mask
    return 0x7F ^ mask


# 64k entries, built once: encoding a cue is then a table lookup per sample.
_ULAW = [_linear_to_ulaw(v) for v in range(-32768, 32768)]


def _encode(samples: list[int]) -> bytes:
    return bytes(_ULAW[s + 32768] for s in samples)


# --------------------------------------------------------------------------- #
# The cues
# --------------------------------------------------------------------------- #

def _tone(freq: float, ms: float, amp: float = 1.0, fade_ms: float = 5.0) -> list[int]:
    """A sine burst. The short fade stops the click a hard edge would make."""
    n = int(SAMPLE_RATE * ms / 1000)
    fade = max(1, int(SAMPLE_RATE * fade_ms / 1000))
    peak = 32000 * VOLUME * amp
    return [
        int(peak * min(1.0, i / fade, (n - i) / fade) * math.sin(2 * math.pi * freq * i / SAMPLE_RATE))
        for i in range(n)
    ]


def _silence(ms: float) -> list[int]:
    return [0] * int(SAMPLE_RATE * ms / 1000)


# The device needs a moment after 'open' before the speaker is live; without a
# lead-in the attack of the first note is swallowed.
_LEAD_IN = _silence(120)

CUES: dict[str, bytes] = {
    # Rising major triad: "in". Kept short because the gate controller says its
    # own voice message a moment later and the two must not talk over
    # each other.
    "success": _encode(
        _LEAD_IN
        + _tone(988, 80) + _silence(20)
        + _tone(1319, 80) + _silence(20)
        + _tone(1568, 170)
    ),
    # Two low falling notes: "no". Deliberately nothing like the success cue,
    # so it is not mistaken for one through a closed car window.
    "error": _encode(
        _LEAD_IN
        + _tone(392, 160) + _silence(60)
        + _tone(262, 300)
    ),
}


def cue_seconds(name: str) -> float:
    return len(CUES[name]) / SAMPLE_RATE


# --------------------------------------------------------------------------- #
# Playback
# --------------------------------------------------------------------------- #

class Speaker:
    """Plays the cues on the intercom. One at a time, never blocking a caller."""

    def __init__(self) -> None:
        self.enabled = bool(ENABLED and INTERCOM_HOST and INTERCOM_USER)
        self.last_played: str | None = None
        self.last_error: str | None = None
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    def status(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "volume": VOLUME,
            "cues": {name: round(cue_seconds(name), 2) for name in CUES},
            "last_played": self.last_played,
            "last_error": self.last_error,
        }

    # -- fire and forget ---------------------------------------------------- #

    def cue(self, name: str) -> None:
        """Start playing a cue. Returns at once: the gate must never wait on a
        beep, and a speaker that fails must not stop a code being verified."""
        if not self.enabled or name not in CUES:
            return
        if self._lock.locked():
            # Already beeping. Queueing would answer the previous code a
            # second late, which is worse than not answering this one.
            log.info("skipping %s cue: the speaker is busy", name)
            return
        task = asyncio.create_task(self.play(name), name=f"sound-{name}")
        # Hold a reference, or the loop may collect the task mid-play.
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def play(self, name: str) -> bool:
        """Play one cue to completion. True if the device took it."""
        if not self.enabled or name not in CUES:
            return False
        # Serialised: the channel is one speaker, and two cues at once would
        # interleave into noise. cue() drops rather than waits; /api/sound/test
        # is a person trying the tones out, so it waits its turn.
        async with self._lock:
            try:
                return await self._play(name)
            except (httpx.HTTPError, OSError) as exc:
                self.last_error = f"{name}: {exc.__class__.__name__}"
                log.warning("could not play %s cue: %s", name, exc)
                return False

    async def _play(self, name: str) -> bool:
        data = CUES[name]
        auth = httpx.DigestAuth(INTERCOM_USER, INTERCOM_PASSWORD)
        timeout = httpx.Timeout(SOUND_TIMEOUT, connect=2.0)
        async with httpx.AsyncClient(auth=auth, timeout=timeout) as client:
            if await self._in_call(client):
                log.info("not playing %s cue: a call is in progress", name)
                return False

            r = await client.put(f"{_BASE}/open", content=b"", headers={"Content-Type": "application/xml"})
            if r.status_code != 200:
                self.last_error = f"{name}: open returned {r.status_code}"
                log.warning("two-way audio open returned %s; speaker busy?", r.status_code)
                return False

            try:
                # Stream, and do not touch the body: reading it waits out the
                # device's idle timeout. Holding the request open for the
                # length of the cue is what actually plays it.
                async with client.stream(
                    "PUT", f"{_BASE}/audioData", content=data,
                    headers={"Content-Type": "application/octet-stream"},
                ) as response:
                    ok = response.status_code == 200
                    if ok:
                        await asyncio.sleep(cue_seconds(name) + 0.25)
                    else:
                        self.last_error = f"{name}: audioData returned {response.status_code}"
                        log.warning("two-way audio audioData returned %s", response.status_code)
            finally:
                # Always release the channel: a channel left open is a speaker
                # nothing else can use, including the next cue.
                await client.put(f"{_BASE}/close", content=b"", headers={"Content-Type": "application/xml"})

        if ok:
            self.last_played = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {name}"
            self.last_error = None
        return ok

    async def _in_call(self, client: httpx.AsyncClient) -> bool:
        """True if someone is on the intercom right now. A visitor talking to
        the house outranks a beep; on any doubt, play the cue."""
        try:
            r = await client.get(_CALL_STATUS_URL)
            if r.status_code != 200:
                return False
            status = ((r.json() or {}).get("CallStatus") or {}).get("status")
        except (httpx.HTTPError, ValueError):
            return False
        return status not in (None, "idle")

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
