"""Generate the caller's static homepage without blocking the event loop."""

import asyncio
from dataclasses import replace

from nonebot import logger

from ..gdlevelsearch.api import gdapi
from ..gdlevelsearch.render.icons import FORMS
from . import b50, profile_render, profile_source, remote
from .state import store

_slots = asyncio.Semaphore(2)


def _selection(owner):
    if remote.selected.read_only:
        raise remote.ServiceError(remote.UNAVAILABLE)
    key = remote.selected.lookup(owner)
    if key is not None:
        return key, None
    if store.profiles.read_only:
        raise remote.ServiceError("导入档暂不可用，请稍后再试。")
    return None, store.profiles.lookup(owner)


def _load(owner):
    with remote._locks[hash(owner) % len(remote._locks)]:
        selection = _selection(owner)
        bundle = profile_source.load_profile_bundle(owner, include_activity=False)
    if bundle is None:
        return None
    return selection, bundle.display_device, profile_source.build_view(bundle)


def _unchanged(owner, selection, device):
    # Recheck after thumbnail I/O, including same-profile device switches.
    with remote._locks[hash(owner) % len(remote._locks)]:
        if _selection(owner) != selection:
            return False
        key, _ = selection
        if key is None:
            return True
        view = remote.request(owner, "summary", profile=key)
        return view.get("profile") == key and view.get("device") == device


def _online_icons(header):
    # Never mix save palette indices with the public GD avatar.
    name = header.username.strip()
    if not name or name == "游客":
        return {}
    try:
        user = gdapi.get_user_by_name(name)
        if not user or (user.user_name or "").casefold() != name.casefold():
            return {}
        if header.account_id and user.account_id != header.account_id:
            return {}
        if user.color is None or user.color2 is None:
            return {}
        icons = {form.key: max(1, getattr(user, form.attr, 1) or 1) for form in FORMS}
        icons.update(color1=user.color, color2=user.color2,
                     glow=bool(user.acc_glow), glowColor=user.color3)
        return icons
    except Exception as exc:
        logger.debug(f"[gdprofile] avatar unavailable: {type(exc).__name__}")
        return {}


async def _avatar(header):
    try:
        return await asyncio.wait_for(asyncio.to_thread(_online_icons, header), timeout=10)
    except asyncio.TimeoutError:
        return {}


async def generate(owner: str) -> bytes | str:
    if _slots.locked():
        return "主页生成中，请稍后再试。"
    async with _slots:
        try:
            loaded = await asyncio.to_thread(_load, owner)
            if loaded is None:
                return "暂无个人档案，请私聊 *gdlink 绑定或 *gdimport 导入。"
            selection, device, model = loaded
            entries = [
                entry
                for section in (model.top.classic, model.top.plat)
                if section.visible
                for entry in section.entries
                if entry.namespace == "online"
            ]
            images, icons = await asyncio.gather(b50.covers(entries), _avatar(model.header))
            model = replace(model, header=replace(model.header, icons=icons))
            image = await asyncio.to_thread(profile_render.render, model, images)
            if not await asyncio.to_thread(_unchanged, owner, selection, device):
                return "当前档案已切换，请重新发送 *gdprofile。"
            return image
        except remote.ServiceError as exc:
            return str(exc)
        except Exception as exc:
            logger.warning(f"[gdprofile] generation failed: {type(exc).__name__}")
            return "暂时无法生成主页，请稍后再试。"
