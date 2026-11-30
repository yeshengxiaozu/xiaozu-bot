"""让 gdlevelsearch 的子模块能脱离 bot 进程被 import。

`import xiaozu_bot.plugins.gdlevelsearch.draw` 会先执行包的 __init__.py，
而那个 __init__.py 要拉 onebot 适配器、htmlkit、注册 matcher —— 只有真在
bot 里跑才装得齐。

这里往 sys.modules 里塞一个同名的空壳包（把 __path__ 指对），Python 就不会
再去执行真正的 __init__.py，但子模块之间的相对 import（draw.py 里的
`from .gdapi import ...`）照样能正常解析。
"""

import importlib
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG = "xiaozu_bot.plugins.gdlevelsearch"
PLUGIN_DIR = REPO_ROOT / "xiaozu_bot" / "plugins" / "gdlevelsearch"


def load_env(path: Path | None = None) -> None:
    """把仓库根的 .env 读进环境变量，已经存在的值不覆盖。

    这些脚本不是 `nb run`，NoneBot 那套 .env 加载不会发生。而 key
    （`GDDL_API_KEY` / `GOOGLE_SHEETS_API_KEY`）现在只从环境变量读，
    不加载就会变成「配置明明写在 .env 里，脚本却说没配置」。
    `override=False`：命令行显式 export 的值优先，方便临时换成测试 key。
    缺 .env 不是错误 —— 全部从真实环境变量来也是正常用法。
    """
    env_path = Path(path or REPO_ROOT / ".env")
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        # 不静默改语义：宁可让调用方看到「没加载」，也不要假装读过了。
        print(
            f"! 没装 python-dotenv，跳过 {env_path}；key 请用环境变量传入",
            file=sys.stderr,
        )
        return
    load_dotenv(env_path, override=False)


def load_gdlevelsearch() -> types.ModuleType:
    """装好空壳包，返回它。之后就能 import_submodule('draw') 了。"""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    # 父包也要是空壳，否则 import xiaozu_bot.plugins 会去跑 plugins/ 下的东西
    for name, path in (
        ("xiaozu_bot", REPO_ROOT / "xiaozu_bot"),
        ("xiaozu_bot.plugins", REPO_ROOT / "xiaozu_bot" / "plugins"),
        (PKG, PLUGIN_DIR),
    ):
        if name not in sys.modules:
            mod = types.ModuleType(name)
            mod.__path__ = [str(path)]  # 标成 package
            sys.modules[name] = mod

    return sys.modules[PKG]


def import_submodule(name: str) -> types.ModuleType:
    """import gdlevelsearch 下的某个子模块，比如 'draw' / 'nlwapi'。"""
    load_gdlevelsearch()
    return importlib.import_module(f"{PKG}.{name}")
