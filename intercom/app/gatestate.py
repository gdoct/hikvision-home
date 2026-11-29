"""
Gate state — whether the gate is open or closed, as seen by a camera.

The gate has no position sensor: the intercom pulses a relay that other
openers share, and the controller steps open → stop → close on each pulse.
Nothing in this app can read where the gate is. What can is a Frigate state
classifier that looks at the gate through another camera and publishes `open`
or `closed` over MQTT (see "Gate position" in README.md):

    frigate ──frigate/<camera>/classification/<model>──▶ MQTT broker ──▶ this module

This module only listens and remembers. It is a display, not a control:

  * The gate button does not depend on it and never consults it.
  * `open` means "not fully closed" — half-way and moving included.
  * It is a camera's opinion. The video stays the truth.

When it says `unknown`, and why that is the honest answer:

  * Frigate publishes the state only when it changes, and not retained. So the
    last state is kept in /data and restored at start-up; a change that
    happened while this app was down is only seen at the next change.
  * MQTT down, or Frigate not `online` (its retained availability topic):
    nobody is watching the gate, so the remembered state is not shown.
  * Frigate coming back online forgets the remembered state: Frigate
    re-announces the state itself within a minute or so of starting, and
    until then the old value may be wrong.

Switched off unless GATE_STATE_TOPIC is set (and MQTT_HOST / MQTT_USER, which
the QR scanner shares). The MQTT account needs read access to that topic and
to `<prefix>/available`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import aiomqtt

log = logging.getLogger("intercom.gatestate")

MQTT_HOST = os.environ.get("MQTT_HOST", "").strip()
MQTT_PORT = int(os.environ.get("MQTT_PORT") or 1883)
MQTT_USER = os.environ.get("MQTT_USER", "").strip()
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")

# e.g. frigate/<camera>/classification/<model>
GATE_STATE_TOPIC = os.environ.get("GATE_STATE_TOPIC", "").strip()
# Frigate's retained online/offline/stopped announcement: <prefix>/available.
AVAILABLE_TOPIC = f"{GATE_STATE_TOPIC.split('/', 1)[0]}/available" if GATE_STATE_TOPIC else ""
GATE_STATE_PATH = Path(os.environ.get("GATE_STATE_PATH") or "/data/gate_state.json")

ENABLED = bool(MQTT_HOST and MQTT_USER and GATE_STATE_TOPIC)
KNOWN = ("open", "closed")


class GateState:
    def __init__(self) -> None:
        self.mqtt_connected = False
        # None until Frigate's availability topic has been heard.
        self.source_online: bool | None = None
        self.state: str | None = None
        self.since: float | None = None  # epoch seconds the state was heard
        self.last_error: str | None = None
        self._task: asyncio.Task | None = None
        self._restore()

    # ------------------------------------------------------------ persistence

    def _restore(self) -> None:
        if not ENABLED:
            return
        try:
            saved = json.loads(GATE_STATE_PATH.read_text(encoding="utf-8"))
            if saved.get("topic") == GATE_STATE_TOPIC and saved.get("state") in KNOWN:
                self.state, self.since = saved["state"], float(saved["since"])
                log.info("restored gate state %s (heard %s)", self.state,
                         time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.since)))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log.warning("could not restore gate state from %s: %s", GATE_STATE_PATH, exc)

    def _save(self) -> None:
        try:
            GATE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = GATE_STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"topic": GATE_STATE_TOPIC, "state": self.state, "since": self.since}),
                           encoding="utf-8")
            tmp.replace(GATE_STATE_PATH)
        except OSError as exc:
            log.warning("could not save gate state to %s: %s", GATE_STATE_PATH, exc)

    # ------------------------------------------------------------------ state

    def status(self) -> dict[str, Any]:
        watching = self.mqtt_connected and self.source_online is True
        known = watching and self.state in KNOWN
        if not ENABLED:
            reason = "not configured"
        elif not self.mqtt_connected:
            reason = "mqtt down"
        elif self.source_online is not True:
            reason = "frigate offline"
        elif not known:
            reason = "waiting for frigate to report"
        else:
            reason = None
        return {
            "enabled": ENABLED,
            "state": self.state if known else "unknown",
            "since": self.since if known else None,
            "reason": reason,
            "last_error": self.last_error,
        }

    # -------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if not ENABLED:
            log.info("gate state disabled: GATE_STATE_TOPIC / MQTT_HOST / MQTT_USER not set")
            return
        self._task = asyncio.create_task(self._mqtt_loop(), name="gatestate-mqtt")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    # ------------------------------------------------------------------- MQTT

    async def _mqtt_loop(self) -> None:
        backoff = 2.0
        while True:
            try:
                # Its own connection and client id: the QR scanner's session
                # logic treats its connection dropping as "nobody at the gate",
                # and the two must not be able to disturb each other.
                async with aiomqtt.Client(
                    MQTT_HOST, MQTT_PORT, username=MQTT_USER, password=MQTT_PASSWORD,
                    identifier="intercom-app-gatestate", keepalive=30,
                ) as client:
                    await client.subscribe(AVAILABLE_TOPIC)
                    await client.subscribe(GATE_STATE_TOPIC)
                    self.mqtt_connected = True
                    self.last_error = None
                    backoff = 2.0
                    log.info("MQTT connected, listening on %s", GATE_STATE_TOPIC)
                    async for message in client.messages:
                        self._on_message(str(message.topic), message.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # aiomqtt.MqttError, OSError, ...
                self.last_error = f"mqtt: {exc}"
                if self.mqtt_connected:
                    log.warning("MQTT connection lost: %s", exc)
                else:
                    log.warning("MQTT connect failed: %s (retry in %ds)", exc, backoff)
            self.mqtt_connected = False
            self.source_online = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    def _on_message(self, topic: str, payload: Any) -> None:
        try:
            text = payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else str(payload)
        except UnicodeDecodeError:
            return
        text = text.strip().lower()

        if topic == AVAILABLE_TOPIC:
            online = text == "online"
            if online and self.source_online is False:
                # Frigate restarted. It re-announces the gate state itself;
                # until it does, what we remember may be out of date.
                log.info("frigate back online: forgetting gate state until it reports")
                self.state, self.since = None, None
                self._save()
            elif online != self.source_online:
                log.info("frigate is %s", text or "?")
            self.source_online = online
            return

        if topic == GATE_STATE_TOPIC and text in KNOWN:
            if text != self.state:
                log.info("gate is %s", text)
                self.state, self.since = text, time.time()
                self._save()
