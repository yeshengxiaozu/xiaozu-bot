import os
from pathlib import Path

import nonebot
from nonebot.adapters.onebot.v11 import Adapter as ONEBOT_V11Adapter
from nonebot.log import default_format, logger

from xiaozu_bot.utils.adapter_compat import install_qq_rich_media_compat
from xiaozu_bot.utils.env import PLUGIN_ENV_KEYS, load_env
from xiaozu_bot.utils.gdaccount_ingress import AccountQQAdapter as QQAdapter

# Plugins read keys with os.getenv(); nonebot.init() only fills its own config
# and leaves os.environ untouched. Export only plugin keys: pushing NoneBot's
# own settings (QQ_BOTS='') into os.environ breaks pydantic parsing.
load_env(keys=PLUGIN_ENV_KEYS)


def _configure_file_logging() -> None:
    """Attach a daily-rotating log file sink to BOT_LOG_DIR or ./logs."""
    configured = os.getenv("BOT_LOG_DIR", "").strip()
    log_dir = (
        Path(configured).expanduser()
        if configured
        else Path(__file__).resolve().parent / "logs"
    )
    log_dir.mkdir(parents=True, exist_ok=True)

    # Keep files uncompressed so recent days (today & yesterday) stay directly
    # readable by log-monitoring scripts; rotation uses the device local time.
    logger.add(
        log_dir / "nb-run-{time:YYYY-MM-DD}.log",
        rotation="00:00",
        retention="14 days",
        encoding="utf-8",
        format=default_format,
    )


_configure_file_logging()
nonebot.init(driver="~fastapi+~httpx+~websockets")

driver = nonebot.get_driver()
install_qq_rich_media_compat()
driver.register_adapter(ONEBOT_V11Adapter)
driver.register_adapter(QQAdapter)


nonebot.load_from_toml("pyproject.toml")

if __name__ == "__main__":
    nonebot.run()
