"""Settings that several plugins must agree on.

`ai`, `joy` and `say` all gate the same banned group: a group is banned
everywhere or it is not banned at all. A per-plugin `Config` would be three
copies of one field that can drift apart, so the field lives here and each
plugin imports the parsed value.

Production `.env`:

    PROHIBITED_GROUPS=["81E7771CC0429DD4FE726EC2B0234D0E"]

The list holds QQ ``group_openid`` values (the 32-char hex form the official
adapter reports), not OneBot group numbers. Leaving the key unset keeps the
group that is banned today instead of silently unbanning it.
"""

from __future__ import annotations

from nonebot import get_plugin_config, logger
from pydantic import BaseModel, Field

#: The banned group as of 2026-12. Only a default: set PROHIBITED_GROUPS in
#: `.env` to replace it, or to `[]` to unban everything.
DEFAULT_PROHIBITED_GROUPS: tuple[str, ...] = ("81E7771CC0429DD4FE726EC2B0234D0E",)


class SharedConfig(BaseModel):
    prohibited_groups: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PROHIBITED_GROUPS)
    )


_config = get_plugin_config(SharedConfig)

#: Every banned ``group_openid``. Empty means nothing is banned.
PROHIBITED_GROUPS: frozenset[str] = frozenset(
    str(group).strip() for group in _config.prohibited_groups if str(group).strip()
)

if PROHIBITED_GROUPS:
    # One line at startup is the only way to confirm from the outside that the
    # .env value was picked up (and which of the two sources won).
    logger.info(
        f"[config] 禁用群 {len(PROHIBITED_GROUPS)} 个："
        + "、".join(sorted(PROHIBITED_GROUPS))
    )
else:
    logger.warning(
        "PROHIBITED_GROUPS 为空：ai / joy / say 不再屏蔽任何群。"
        "如果这是无意的，检查 .env 里的这个键。"
    )
