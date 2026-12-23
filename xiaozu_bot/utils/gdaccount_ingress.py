"""Guard account messages before QQ dispatch, tracing and event validation."""

import asyncio
import json
from dataclasses import dataclass

from nonebot.adapters.qq import Adapter

FILE_MARKER = "[gdaccount-upload]"


@dataclass(repr=False)
class Delivery:
    value: str
    session: object


pending = {}
_waiting = {}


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
        or any(str(f.get("filename", "")).lower().endswith(".dat") for f in files)
    ):
        if (
            session is not None
            and len(files) == 1
            and files[0].get("filename") == "CCGameManager.dat"
        ):
            value = files[0].get("url")
        _hide(data, FILE_MARKER)
    elif "ccgamemanager.dat" in str(data.get("msg_elements") or "").lower():
        _hide(data, FILE_MARKER)
    if value and data.get("id"):
        token = (*key, data["id"])
        if token not in pending:
            pending[token] = Delivery(value, session)
            asyncio.get_running_loop().call_later(30, pending.pop, token, None)


class AccountQQAdapter(Adapter):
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
