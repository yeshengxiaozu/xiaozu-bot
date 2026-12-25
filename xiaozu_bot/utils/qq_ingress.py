"""Redact sensitive QQ attachments before dispatch, tracing and validation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from dataclasses import dataclass

from nonebot.adapters.qq import Adapter

FILE_MARKER = "[redacted-upload]"


@dataclass(repr=False)
class Delivery:
    value: str
    session: object


@dataclass(frozen=True)
class SensitiveUploadRule:
    """Filename matching policy for redacting and delivering QQ uploads."""

    exact_filenames: frozenset[str] = frozenset()
    redact_suffixes: frozenset[str] = frozenset()
    redact_element_terms: frozenset[str] = frozenset()


pending: dict[tuple, Delivery] = {}
_waiting: dict[tuple, object] = {}
_rules: list[SensitiveUploadRule] = []


def register_sensitive_upload_rule(
    *,
    exact_filenames: Iterable[str] = (),
    redact_suffixes: Iterable[str] = (),
    redact_element_terms: Iterable[str] = (),
) -> None:
    """Register filenames or suffixes to redact and optionally deliver at ingress."""
    rule = SensitiveUploadRule(
        exact_filenames=frozenset(name for name in exact_filenames if name),
        redact_suffixes=frozenset(s.lower() for s in redact_suffixes if s),
        redact_element_terms=frozenset(t.lower() for t in redact_element_terms if t),
    )
    if rule not in _rules:
        _rules.append(rule)


def expect_upload(key, session):
    _waiting[key] = session


def discard_uploads(key, session):
    if _waiting.get(key) is session:
        _waiting.pop(key)
    for token, item in list(pending.items()):
        if item.session is session:
            pending.pop(token, None)


def take_upload(key, message_id, session):
    item = pending.pop((*key, message_id), None)
    if not item or item.session is not session:
        return None
    return item.value


def _matches_redacted_file(filename: str) -> bool:
    lower = filename.lower()
    return any(
        filename in rule.exact_filenames
        or any(lower.endswith(suffix) for suffix in rule.redact_suffixes)
        for rule in _rules
    )


def _matches_exact_delivery(filename: str) -> bool:
    return any(filename in rule.exact_filenames for rule in _rules)


def _matches_element_terms(raw_elements: str) -> bool:
    if not raw_elements:
        return False
    lower = raw_elements.lower()
    return any(
        term in lower
        for rule in _rules
        for term in rule.redact_element_terms
    )


def _hide(data, marker):
    # QQ may mirror text in reply elements or extension fields.
    for name in tuple(data):
        if name not in {
            "id",
            "author",
            "timestamp",
            "group_id",
            "group_openid",
            "channel_id",
            "guild_id",
            "msg_idx",
        }:
            del data[name]
    data["content"] = marker


def sanitize(bot_id, kind, data):
    if not isinstance(data, dict):
        return
    private = kind == "C2C_MESSAGE_CREATE"
    key = (
        (str(bot_id), (data.get("author") or {}).get("user_openid"))
        if private
        else None
    )
    session = _waiting.get(key)
    files = data.get("attachments") or []
    value = None
    if files and (
        session
        or any(_matches_redacted_file(str(f.get("filename", ""))) for f in files)
    ):
        if (
            session is not None
            and len(files) == 1
            and _matches_exact_delivery(str(files[0].get("filename", "")))
        ):
            value = files[0].get("url")
        _hide(data, FILE_MARKER)
    elif _matches_element_terms(str(data.get("msg_elements") or "")):
        _hide(data, FILE_MARKER)
    if value and data.get("id"):
        token = (*key, data["id"])
        if token not in pending:
            pending[token] = Delivery(value, session)
            asyncio.get_running_loop().call_later(30, pending.pop, token, None)


class SanitizingQQAdapter(Adapter):
    @staticmethod
    def data_to_payload(bot, data):
        try:
            packet = json.loads(data)
            kind = packet.get("t")
            if kind in (
                "C2C_MESSAGE_CREATE",
                "GROUP_AT_MESSAGE_CREATE",
                "DIRECT_MESSAGE_CREATE",
                "AT_MESSAGE_CREATE",
                "MESSAGE_CREATE",
            ):
                sanitize(bot.self_id, kind, packet["d"])
                data = json.dumps(packet, ensure_ascii=False)
            return Adapter.data_to_payload(bot, data)
        except Exception:
            # Validation exceptions can contain the unparsed packet.
            del data
        raise ValueError("Invalid QQ packet")

    async def receive_payload(self, bot, ws):
        # Disable frame dumps for this socket before the gateway handshake.
        protocol = getattr(getattr(ws, "websocket", None), "protocol", None)
        if protocol is not None:
            protocol.debug = False
        return self.data_to_payload(bot, await ws.receive())
