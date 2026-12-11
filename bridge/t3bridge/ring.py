"""Dictation from a Pebble Index 01 ring, through the Pebble app's webhook.

Hold the ring's button and talk: the Pebble app on your phone transcribes the note and
POSTs it to the bridge (multipart/form-data, signed with HMAC-SHA256; the format is
INDEX_WEBHOOK_API.md in github.com/coredevices/mobileapp). Each note becomes events
like a microphone call's (voice.py): "text" for the words, and "send" when the note ends
with "send it" or came from the ring's other gesture (double-click and hold). The device
polls GET /v1/ring for them and treats them as it treats the microphone's.

The webhook lives on the same loopback listener as Twilio's (VOICE_PORT), at /ring, so
the one tunnel serves both. A request counts only with a valid signature; the signing
secret is RING_WEBHOOK_SECRET, entered in the Pebble app as the gesture's signing secret.
"""

from __future__ import annotations

import email.parser
import email.policy
import hashlib
import hmac
import logging
import re
import threading
import time

from .voice import split_send

log = logging.getLogger("t3bridge.ring")

MAX_BODY = 16 * 1024 * 1024  # the audio part, if the app is set to send it too
SKEW = 300  # seconds a signed request's timestamp may be off
KEEP_EVENTS = 600.0  # a note waits this long for the device to pick it up
KEEP_DELIVERIES = 3600.0  # the app retries a failed delivery for about 10 minutes
SEND_TRIGGER = "double-click-hold"
_CLEAR = re.compile(r"^\W*(scratch that|clear it|start over)\W*$", re.I)


class Ring:
    def __init__(self, secret: str, clock=time.time):
        self.key = secret.strip().encode()
        self.clock = clock
        self.cond = threading.Condition()
        self.events: list[dict] = []
        self.deliveries: dict[str, float] = {}
        self.last_n = 0

    # ---- the Pebble app's side --------------------------------------------------

    def receive(self, headers, body: bytes) -> tuple[int, str]:
        """One webhook request. `headers`: case-insensitive (an http.client message).
        Returns (HTTP status, a short message for the app's Recent runs)."""
        version = headers.get("X-Index-Webhook-Version", "")
        if version != "1":
            return 400, "unsupported webhook version"
        try:
            stamp = int(headers.get("X-Index-Timestamp", ""))
        except ValueError:
            return 401, "requests must be signed (turn on Sign requests)"
        now = self.clock()
        if abs(now - stamp) > SKEW:
            return 401, "expired request (is the phone's clock right?)"
        delivery = headers.get("X-Index-Delivery", "")
        trigger = headers.get("X-Index-Trigger", "")
        test = headers.get("X-Index-Test", "") == "true"
        signed = f"v{version}\n{stamp}\n{delivery}\n{trigger}\n{1 if test else 0}\n".encode() + body
        expected = hmac.new(self.key, signed, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, headers.get("X-Index-Signature", "").lower()):
            return 401, "bad signature (check the signing secret)"
        with self.cond:
            for old in [d for d, t in self.deliveries.items() if now - t > KEEP_DELIVERIES]:
                del self.deliveries[old]
            if delivery and delivery in self.deliveries:
                return 200, "already received"
        fields = parse_form(headers.get("Content-Type", ""), body)
        if test or fields.get("test") == "true":
            with self.cond:
                self.deliveries[delivery] = now
                self._add(now, "test")
            log.info("ring: test event received")
            return 200, "ok: T3 KOde got the test event"
        text = (fields.get("transcription") or "").strip()
        if not text:
            # 4xx: the app won't retry. Set "What to send" to Transcription (or Both).
            return 422, "no transcription: set What to send to Transcription only or Both"
        with self.cond:
            self.deliveries[delivery] = now
            if _CLEAR.match(text):
                self._add(now, "clear")
            else:
                words, send = split_send(text)
                if words:
                    self._add(now, "text", words)
                if send or trigger == SEND_TRIGGER:
                    self._add(now, "send")
        log.info("ring: a note (%d words%s)", len(text.split()),
                 ", send" if trigger == SEND_TRIGGER else "")
        return 200, "ok"

    def _add(self, now: float, kind: str, text: str | None = None) -> None:
        """With self.cond held. Events are numbered by the time in milliseconds, so a
        device's `after` still means the same after a bridge restart."""
        n = max(int(now * 1000), self.last_n + 1)
        self.last_n = n
        self.events.append({"n": n, "kind": kind, **({"text": text} if text else {})})
        self.events = [e for e in self.events if now * 1000 - e["n"] <= KEEP_EVENTS * 1000][-100:]
        self.cond.notify_all()

    # ---- the device's side ------------------------------------------------------

    def wait(self, after: int, timeout: float) -> dict:
        """Events numbered above `after` (from the last ten minutes), once there are any
        or after `timeout` seconds. `last`: what to pass as `after` next time."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                now_ms = self.clock() * 1000
                events = [e for e in self.events if e["n"] > after and now_ms - e["n"] <= KEEP_EVENTS * 1000]
                left = deadline - time.monotonic()
                if events or left <= 0:
                    break
                self.cond.wait(left)
            return {"events": events, "last": max([after, *(e["n"] for e in events)])}


def parse_form(content_type: str, body: bytes) -> dict[str, str]:
    """The text fields of a multipart/form-data body (file parts are skipped)."""
    if not content_type.lower().startswith("multipart/form-data"):
        return {}
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body)
    out = {}
    for part in msg.iter_parts() if msg.is_multipart() else ():
        name = part.get_param("name", header="content-disposition")
        if not name or part.get_filename():
            continue
        payload = part.get_payload(decode=True) or b""
        out[name] = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return out
