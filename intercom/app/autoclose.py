"""
Open and close again — open the gate, wait until nobody is using it, close it.

The second button on the page starts a session:

    pulse (open) ─▶ wait for "open" ─▶ watch for activity ─▶ quiet for a
    minute ─▶ pulse (close) ─▶ wait for "closed"
                  ▲                                 │ not closed
                  └──────── another quiet minute ◀──┘ (up to CLOSE_TRIES)

Two things this app cannot do by itself, and where it gets them:

  * Where the gate is. The relay steps open → stop → close on each pulse, so
    "close" is just another pulse, and a pulse sent to a gate that is already
    closed OPENS it. Every pulse of a session is therefore conditional on the
    position reported by app/gatestate.py, read immediately before it.
  * Whether anyone is there. Frigate publishes every object it tracks on
    <prefix>/events; this module follows the cameras that look at the gate.
    A person, a car, a courier, a dog: anything Frigate tracks counts.

So the feature exists only when GATE_STATE_TOPIC and MQTT are set up. Without
them the button is not shown.

The rules, all of them leaning towards leaving the gate alone:

  * Not knowing is not quiet. While the position is unknown, MQTT is down or
    Frigate is offline, the quiet minute does not run.
  * An object that stops moving (Frigate: stationary) still counts for
    GATE_AUTOCLOSE_PARKED_SECONDS, then no longer: a car parked in view must
    not keep the gate open all day, a car paused in the gateway must.
  * Any other pulse — the button, a QR code — ends the session. Someone took
    over, and a second pulse on a moving gate would stop it half-way.
  * The gate reported closed ends the session: somebody closed it.
  * A close the camera does not confirm within CLOSE_TIMEOUT — usually the
    photocell saw something Frigate did not and sent the gate back open —
    is tried again after another quiet minute, CLOSE_TRIES times in all.
    By then the gate has long stopped moving, so the retry pulse is a close
    and not a stop half-way.
  * A session that never gets its quiet minute gives up after
    GATE_AUTOCLOSE_MAX_SECONDS and leaves the gate open.
  * A session lives in memory. Restarting the app forgets it, gate open.

This is not a safety device. Frigate can miss a person; the gate's own
photocells and force limit are what stop it closing on someone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable

import aiomqtt

from . import gatestate
from .gatestate import MQTT_HOST, MQTT_PASSWORD, MQTT_PORT, MQTT_USER, GateState

log = logging.getLogger("intercom.autoclose")


def _topic_camera(topic: str) -> str:
    """frigate/<camera>/classification/<model> → <camera>."""
    parts = topic.split("/")
    return parts[1] if len(parts) >= 3 else ""


# Close after this long without activity.
QUIET_SECONDS = float(os.environ.get("GATE_AUTOCLOSE_QUIET_SECONDS") or 60)
# An object that stopped moving keeps counting as activity for this long.
PARKED_SECONDS = float(os.environ.get("GATE_AUTOCLOSE_PARKED_SECONDS") or 120)
# Give up (gate left open) when a session has lasted this long.
MAX_SECONDS = float(os.environ.get("GATE_AUTOCLOSE_MAX_SECONDS") or 1800)
# How long the camera gets to see the gate start opening, and finish closing.
OPEN_TIMEOUT = 60.0
CLOSE_TIMEOUT = 60.0  # closing takes ~25 s
# Device errors in a row before giving up on the close pulse.
CLOSE_ATTEMPTS = 3
# Close pulses the camera did not confirm before giving up, gate left open.
CLOSE_TRIES = 3
# Frigate repeats a tracked object at least once a minute; one it has said
# nothing about for this long is presumed gone (a missed 'end').
STALE_SECONDS = 180.0
# After (re)connecting, objects already at the gate are unknown until Frigate
# repeats them. Until then the view does not count as quiet.
SETTLE_SECONDS = 75.0

# Frigate cameras whose objects count as activity at the gate. Default: the
# intercom's own camera and the one the position classifier looks through.
_default_cameras = {os.environ.get("QR_FRIGATE_CAMERA") or "gate", _topic_camera(gatestate.GATE_STATE_TOPIC)}
ACTIVITY_CAMERAS = {
    c.strip() for c in (os.environ.get("GATE_ACTIVITY_CAMERAS") or "").split(",") if c.strip()
} or {c for c in _default_cameras if c}
EVENTS_TOPIC = f"{gatestate.GATE_STATE_TOPIC.split('/', 1)[0]}/events" if gatestate.GATE_STATE_TOPIC else ""

ENABLED = gatestate.ENABLED


class Activity:
    """Which objects Frigate is tracking on the gate cameras right now."""

    def __init__(self) -> None:
        self.connected = False
        self.connected_at = 0.0  # monotonic
        self.last_error: str | None = None
        # id -> {"label", "camera", "heard", "still_since" (None while moving)}
        self._objects: dict[str, dict[str, Any]] = {}

    def on_event(self, payload: Any, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        try:
            event = json.loads(payload)
            after = event.get("after") or {}
            kind = event.get("type")
        except (ValueError, TypeError, AttributeError):
            return
        eid = after.get("id")
        if not eid or after.get("camera") not in ACTIVITY_CAMERAS or after.get("false_positive"):
            return
        if kind == "end":
            self._objects.pop(eid, None)
        elif kind in ("new", "update"):
            known = self._objects.get(eid)
            still_since = None
            if after.get("stationary"):
                # First heard of while already still: it may have just
                # stopped, so its grace period starts now.
                still_since = known["still_since"] if known and known["still_since"] is not None else now
            self._objects[eid] = {"label": after.get("label") or "object", "camera": after.get("camera"),
                                  "heard": now, "still_since": still_since}

    def active(self, now: float | None = None) -> list[str]:
        """Labels of the objects that count as activity, e.g. ['car', 'person']."""
        now = time.monotonic() if now is None else now
        for eid in [e for e, o in self._objects.items() if now - o["heard"] > STALE_SECONDS]:
            del self._objects[eid]
        return sorted(
            o["label"] for o in self._objects.values()
            if o["still_since"] is None or now - o["still_since"] < PARKED_SECONDS
        )

    def watching(self, now: float) -> bool:
        """Connected for long enough to know what is at the gate."""
        return self.connected and now - self.connected_at >= SETTLE_SECONDS

    def clear(self) -> None:
        self._objects.clear()


class AutoClose:
    """One session at a time. main.py owns the relay and the gate log and
    hands both in: `pulse(action)` returns 'opened' when the relay was pulsed,
    `log_entry(dict)` appends to gate.log."""

    def __init__(self, gate_state: GateState) -> None:
        self.gate_state = gate_state
        self.activity = Activity()
        self.pulse: Callable[[str], Awaitable[str]] | None = None
        self.log_entry: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self.phase = "idle"  # idle | opening | monitoring | closing
        self.started: float | None = None       # epoch, for the page
        self.last: dict[str, Any] | None = None  # how the previous session ended
        self._quiet_since: float | None = None   # monotonic; None = not quiet
        self._hold: str | None = None            # why the quiet minute is not running
        self.close_tries = 0                     # close pulses sent this session
        self._session: asyncio.Task | None = None
        self._mqtt: asyncio.Task | None = None

    # ------------------------------------------------------------------ state

    @property
    def running(self) -> bool:
        return self.phase != "idle"

    def status(self) -> dict[str, Any]:
        closes_in = None
        if self.phase == "monitoring" and self._quiet_since is not None:
            closes_in = max(0.0, round(QUIET_SECONDS - (time.monotonic() - self._quiet_since), 1))
        return {
            "available": ENABLED,
            "phase": self.phase,
            "started": self.started,
            "hold": self._hold if self.phase == "monitoring" else None,  # activity | no_view | None
            "closes_in": closes_in,
            "quiet_seconds": QUIET_SECONDS,
            # > 0 while monitoring: an earlier close did not take, this is a retry.
            "close_tries": self.close_tries,
            "max_close_tries": CLOSE_TRIES,
            # `age` rather than a timestamp: the page's clock is not ours.
            "last": {**self.last, "age": round(time.time() - self.last["at"], 1)} if self.last else None,
            "activity_connected": self.activity.connected,
        }

    # -------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if not ENABLED:
            log.info("open-and-close disabled: it needs GATE_STATE_TOPIC and MQTT")
            return
        log.info("open-and-close watches Frigate camera(s) %s on %s", ", ".join(sorted(ACTIVITY_CAMERAS)), EVENTS_TOPIC)
        self._mqtt = asyncio.create_task(self._mqtt_loop(), name="autoclose-mqtt")

    async def stop(self) -> None:
        tasks = [t for t in (self._session, self._mqtt) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ---------------------------------------------------------------- session

    def begin(self, pulsed: bool) -> None:
        """Start a session. `pulsed` says the caller just pulsed the relay to
        open the gate; False means it was already open and is only watched."""
        self.phase = "opening" if pulsed else "monitoring"
        self.started = time.time()
        self.last = None
        self._quiet_since, self._hold = None, None
        self.close_tries = 0
        self._session = asyncio.create_task(self._run(), name="autoclose-session")

    def cancel(self, reason: str) -> bool:
        """End the running session without touching the gate. Call with the
        gate lock held, so this never lands in the middle of a pulse."""
        if not self.running:
            return False
        if self._session:
            self._session.cancel()
        self._finish("cancelled", reason)
        return True

    def _finish(self, outcome: str, detail: str | None = None) -> None:
        log.info("open-and-close ended: %s%s", outcome, f" ({detail})" if detail else "")
        self.phase = "idle"
        self.last = {"outcome": outcome, "detail": detail, "at": time.time()}
        if self.log_entry:
            asyncio.get_running_loop().create_task(self.log_entry({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ip": "auto", "action": "auto_end",
                "outcome": outcome, "detail": detail,
            }))

    async def _run(self) -> None:
        try:
            outcome, detail = await self._steps()
        except asyncio.CancelledError:
            raise  # cancel() or shutdown; cancel() has recorded the outcome
        except Exception as exc:  # a bug must not leave the page saying "watching"
            log.exception("open-and-close failed")
            outcome, detail = "error", exc.__class__.__name__
        self._finish(outcome, detail)

    async def _steps(self) -> tuple[str, str | None]:
        deadline = time.monotonic() + MAX_SECONDS

        if self.phase == "opening":
            # "open" means "not fully closed", so this turns up as soon as the
            # gate starts to move. If it never does, the pulse did something
            # else than open the gate, and nothing here may pulse again.
            opened_by = time.monotonic() + OPEN_TIMEOUT
            while self.gate_state.status()["state"] != "open":
                if time.monotonic() > opened_by:
                    return "did_not_open", None
                await asyncio.sleep(1.0)
            self.phase = "monitoring"

        while True:
            outcome = await self._quiet_then_pulse(deadline)
            if outcome is not None:
                return outcome
            self.close_tries += 1
            self.phase = "closing"
            closed_by = time.monotonic() + CLOSE_TIMEOUT
            while self.gate_state.status()["state"] != "closed":
                if time.monotonic() > closed_by:
                    break
                await asyncio.sleep(1.0)
            else:
                return "closed", None
            if self.close_tries >= CLOSE_TRIES:
                return "close_unconfirmed", None
            log.info("gate not closed after close %d of %d; waiting for another quiet minute",
                     self.close_tries, CLOSE_TRIES)
            self.phase = "monitoring"

    async def _quiet_then_pulse(self, deadline: float) -> tuple[str, str | None] | None:
        """Wait for a quiet minute with the gate open, then pulse. None when
        the pulse went out, else how the session ends."""
        self._quiet_since, self._hold = None, None
        failures = 0
        while True:
            now = time.monotonic()
            state = self.gate_state.status()["state"]
            if state == "closed":
                # After a close of ours that the camera saw late, it is ours.
                return ("closed", None) if self.close_tries else ("closed_by_other", None)
            if now > deadline:
                return "gave_up", None

            if state != "open" or not self.activity.watching(now):
                self._quiet_since, self._hold = None, "no_view"
            elif self.activity.active(now):
                self._quiet_since, self._hold = None, "activity"
            else:
                self._hold = None
                if self._quiet_since is None:
                    self._quiet_since = now
                if now - self._quiet_since >= QUIET_SECONDS:
                    assert self.pulse is not None
                    result = await self.pulse("auto_close")
                    if result == "opened":
                        return None
                    if result in ("device_unreachable", "device_error"):
                        failures += 1
                        if failures >= CLOSE_ATTEMPTS:
                            return "close_failed", result
                    # cooldown or rate limit: the next round tries again
            await asyncio.sleep(1.0)

    # ------------------------------------------------------------------- MQTT

    async def _mqtt_loop(self) -> None:
        backoff = 2.0
        while True:
            try:
                # Its own connection, like the other two listeners: none of
                # them may be able to disturb another.
                async with aiomqtt.Client(
                    MQTT_HOST, MQTT_PORT, username=MQTT_USER, password=MQTT_PASSWORD,
                    identifier="intercom-app-autoclose", keepalive=30,
                ) as client:
                    await client.subscribe(EVENTS_TOPIC)
                    self.activity.connected = True
                    self.activity.connected_at = time.monotonic()
                    self.activity.last_error = None
                    backoff = 2.0
                    log.info("MQTT connected, listening on %s", EVENTS_TOPIC)
                    async for message in client.messages:
                        self.activity.on_event(message.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # aiomqtt.MqttError, OSError, ...
                self.activity.last_error = f"mqtt: {exc}"
                if self.activity.connected:
                    log.warning("MQTT connection lost: %s", exc)
                else:
                    log.warning("MQTT connect failed: %s (retry in %ds)", exc, backoff)
            # Blind: a session holds (see _steps) until the events are back.
            self.activity.connected = False
            self.activity.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)
