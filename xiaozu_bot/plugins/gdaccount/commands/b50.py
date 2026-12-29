"""Classic Demon best lists for the active account."""

import asyncio
import math
from dataclasses import dataclass

from nonebot import logger

from ...gdlevelsearch.api import gdapi, gddl_store, thumbnail
from ...gdlevelsearch.api.aredlapi import Aredl
from ...gdlevelsearch.render.icons import FORMS
from ...gdlevelsearch.services.search import _coerce_level_id
from ..models import read_model
from ..render.b50_render import render
from ..services import remote
from ..storage.state import store

# Community estimate for the first upload after the release, not editor metadata.
FIRST_22 = 97_454_627
_THUMB_SLOTS = asyncio.Semaphore(6)


@dataclass(frozen=True)
class Entry:
    level_id: int
    name: str
    difficulty: str
    position: int | None
    tier: float | None

    def order(self):
        if self.position:
            return 0, self.position, self.level_id
        return (
            (1 if self.difficulty == "Extreme" else 2),
            -(self.tier or 0),
            self.level_id,
        )


def select(completed, solo_levels=frozenset()):
    old, new = [], []
    unrated = 0
    for raw in completed:
        level_id = _coerce_level_id(raw)
        if level_id is None or level_id < 0:
            continue
        solo, two_player = Aredl.getrankpair(level_id)
        variant = None
        if two_player is not None or gddl_store.is_two_player(level_id):
            variant = "Solo" if read_model.level_key(level_id) in solo_levels else "2P"
        rank = two_player if variant == "2P" else solo
        lookup = gddl_store.get_two_player_by_id if variant == "2P" else gddl_store.get_by_id
        row = lookup(level_id) or {}
        position = rank.position if getattr(rank, "status", None) == "MainList" else None
        if not isinstance(position, int) or position <= 0:
            position = None
        if not row and not position:
            continue
        tier = row.get("rating")
        if not isinstance(tier, (float, int)) or not math.isfinite(tier) or tier <= 0:
            tier = None
        if not position and tier is None:
            unrated += 1
            continue
        name = row.get("name") or (rank.name if rank else "") or str(level_id)
        if variant:
            name = f"[{variant}] {name}"
        difficulty = "Extreme" if position else row.get("difficulty")
        group = new if level_id >= FIRST_22 else old
        group.append(Entry(level_id, name, difficulty, position, tier))
    return sorted(old, key=Entry.order)[:35], sorted(new, key=Entry.order)[:15], unrated


async def covers(entries):
    images = {}

    async def fetch(entry):
        level_id = entry.level_id
        async with _THUMB_SLOTS:
            try:
                if getattr(entry, "namespace", None) == "official":
                    images[("official", level_id)] = await thumbnail.fetch_main_level_thumbnail(level_id)
                else:
                    images[level_id] = await thumbnail.fetch_thumbnail(level_id)
            except Exception as exc:
                logger.debug(f"[gdb50] cover {level_id}: {type(exc).__name__}")

    # Keep completed downloads when slow hosts exhaust the shared time budget.
    try:
        await asyncio.wait_for(
            asyncio.gather(*(fetch(e) for e in entries)), 10
        )
    except asyncio.TimeoutError:
        pass
    return images


def profile(owner, session):
    """Read the header and clears for one selection under remote.run's owner lock."""
    if remote.selected.read_only:
        raise remote.ServiceError(remote.UNAVAILABLE)
    key = remote.selected.lookup(owner)
    if key is None:
        local = None if store.profiles.read_only else store.profiles.lookup(owner)
        if not local:
            return None
        from ..storage import config_store

        corrections = config_store.prefs_store.get_local_corrections(owner)
        completed, solo_levels = read_model.local_completed(
            local, corrections=corrections
        )
        return completed, {
            **local["account"],
            "stats": local["stats"],
            "solo_levels": solo_levels,
        }
    completed, solo_levels = read_model.service_completed(
        remote.request(owner, "completed", profile=key), key
    )
    view = remote.request(owner, "summary", profile=key)
    header = read_model.service_summary(view, key)
    header["solo_levels"] = solo_levels
    header["account_id"] = view.get("accountId")
    if remote.selected.lookup(owner) != key:
        raise remote.ServiceError(remote.UNAVAILABLE)
    return completed, header


def supplement(header):
    name = header.get("username") or ""
    account = header.get("account_id")
    stats = dict(header.get("stats") or {})
    icons = read_model.normalize_icons(header.get("icons") or {})
    fields = {"stars": "stars", "moons": "moons", "demons": "demons_count"}
    forms = {form.key: form.attr for form in FORMS}
    forms.update(color1="color", color2="color2", glow="acc_glow", glowColor="color3")
    if all(stats.get(k) is not None for k in fields) and all(
        icons.get(k) is not None for k in forms if k != "glowColor"
    ):
        return {**header, "icons": icons}
    try:
        user = (
            gdapi.get_user_by_name(name)
            if name
            else gdapi.get_user_info(account)
            if account
            else None
        )
        if not user:
            return header
        for target, mapping in ((stats, fields), (icons, forms)):
            for key, attr in mapping.items():
                if target.get(key) is None:
                    target[key] = getattr(user, attr, None)
        return {"username": name or user.user_name, "stats": stats, "icons": icons}
    except Exception as exc:
        logger.debug(f"[gdb50] public profile: {type(exc).__name__}")
        return header


async def generate(completed, header):
    if not completed:
        return "当前档案还没有通关记录。"
    if not gddl_store.fetched_at or not Aredl.getmaxposition():
        return "GDDL 或 AREDL 榜单尚未就绪，请稍后再试。"
    old, new, unrated = await asyncio.to_thread(select, completed, header.get("solo_levels", frozenset()))
    if not old and not new:
        return (
            f"没有可排名的传统模式 Demon（已收录但暂无排名或 Tier 的有 {unrated} 关）。"
        )
    images, player = await asyncio.gather(
        covers(old + new), asyncio.to_thread(supplement, header)
    )
    return await asyncio.to_thread(render, old, new, unrated, images, player)
