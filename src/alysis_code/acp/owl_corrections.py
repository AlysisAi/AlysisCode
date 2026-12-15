"""One direct Owl request's text corrections, in their original send order."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..agent.steering import MAX_PENDING_STEER_MESSAGES, MAX_STEER_MESSAGE_CHARS


@dataclass
class Delivery:
    texts: list[str]
    read: bool = False


@dataclass
class OwlCorrections:
    sent: dict[str, str] = field(default_factory=dict)
    batches: list[Delivery] = field(default_factory=list)
    uncertain: bool = False

    def begin(self, texts: list[str]) -> Delivery:
        batch = Delivery(texts)
        self.batches.append(batch)
        return batch

    def accept(self, session, prompt, engine, params: dict[str, Any], call) -> bool:
        from ..ide.protocol import redact_secrets

        owl = prompt.owl
        send_id = params.get("sendId")
        text = params.get("text")
        if (
            not owl
            or not owl.guarded
            or owl.identity != (params.get("turnId"), params.get("owlId"))
            or not isinstance(send_id, str)
            or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", send_id)
            or not isinstance(text, str)
            or not text.strip()
            or len(text) > MAX_STEER_MESSAGE_CHARS
            or redact_secrets(text) != text
        ):
            return False
        text = text.strip()
        if send_id in self.sent:
            return self.sent[send_id] == text and not self.uncertain
        if (
            not engine
            or session.followup_parent
            or getattr(engine, "owl_coordination", False)
            or owl.routine
            or owl.terminal
            or owl.stopped
            or owl.stalled
            or owl.question_id
            or owl.connection_id
            or owl.approval_id
            or owl.draft_id
            or prompt.cancel_requested
            or prompt.ended is not None
            or self.uncertain
            or len(self.sent) >= MAX_PENDING_STEER_MESSAGES
        ):
            return False

        engine.owl_correction_batch = self.begin
        self.sent[send_id] = text
        try:
            result = call(
                "chat.steer",
                {
                    "session_id": session.session_id,
                    "expected_job_id": prompt.job_id,
                    "message": text,
                },
            )
        except Exception as error:
            if getattr(error, "code", None) in {
                "steer_target_changed",
                "steering_unavailable",
                "session_idle",
                "session_busy",
            }:
                self.sent.pop(send_id)
                if not self.sent:
                    engine.owl_correction_batch = None
                return False
            self.uncertain = True
            raise
        if (
            result.get("accepted") is not True
            or result.get("job_id") != prompt.job_id
            or result.get("session_id") != session.session_id
            or result.get("dropped") != 0
            or result.get("truncated") is not False
        ):
            self.uncertain = True
            raise ValueError("Unconfirmed delivery")
        return True

    def finish(self, session, prompt, engine, call) -> dict[str, Any]:
        if engine is not None:
            engine.owl_correction_batch = None
        entries = list(self.sent.items())
        received = [text for batch in self.batches for text in batch.texts]
        confirmed = [batch.read for batch in self.batches for _ in batch.texts]
        texts = list(self.sent.values())
        if texts[: len(received)] != received:
            self.uncertain = True
            confirmed = []
        prompt.read_corrections = tuple(
            item for item, read in zip(entries, confirmed, strict=False) if read
        )
        unread = []
        try:
            receipt = call("chat.steer.take", {"session_id": session.session_id})
            if (
                not self.uncertain
                and receipt.get("session_id") == session.session_id
                and receipt.get("messages") == texts[len(received) :]
            ):
                unread = [key for key, _ in entries[len(received) :]]
        except Exception:
            # Unknown delivery must never be treated as permission to repeat a request.
            pass
        return {
            "sessionUpdate": "alysis_owl_corrections",
            "turnId": prompt.owl.identity[0],
            "read": [key for key, _ in prompt.read_corrections],
            "unread": unread,
        }
