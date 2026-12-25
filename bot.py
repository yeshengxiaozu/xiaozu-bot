import os
import socket
import sys
import time
from pathlib import Path

import nonebot
from nonebot.adapters.onebot.v11 import Adapter as ONEBOT_V11Adapter
from nonebot.log import default_format, logger

from xiaozu_bot.utils.adapter_compat import install_qq_rich_media_compat
from xiaozu_bot.utils.env import PLUGIN_ENV_KEYS, load_env
from xiaozu_bot.utils.qq_ingress import SanitizingQQAdapter as QQAdapter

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

def _wait_for_network(
    hosts: tuple[str, ...] = ("bots.qq.com", "api.sgroup.qq.com"),
    *,
    timeout: float = 120.0,
    interval: float = 3.0,
) -> bool:
    """Wait until required QQ gateway hosts resolve before starting NoneBot.

    Avoids boot-time races where launchd starts the bot before macOS brings
    up networking/DNS.
    """
    deadline = time.monotonic() + timeout
    start = time.monotonic()
    waited = False

    while True:
        unresolved: list[str] = []
        for host in hosts:
            try:
                socket.getaddrinfo(host, 443)
            except OSError:
                unresolved.append(host)

        if not unresolved:
            if waited:
                logger.info(
                    f"[startup] DNS ready after {time.monotonic() - start:.1f}s"
                )
            return True

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.error(
                f"[startup] DNS still unavailable after {timeout:.0f}s "
                f"for {', '.join(unresolved)}; exiting so launchd can retry."
            )
            return False

        if not waited:
            logger.warning(
                f"[startup] Waiting for DNS ({', '.join(unresolved)}) "
                f"before starting NoneBot..."
            )
            waited = True

        time.sleep(min(interval, remaining))


if __name__ == "__main__":
    if not _wait_for_network():
        sys.exit(1)
    nonebot.run()
