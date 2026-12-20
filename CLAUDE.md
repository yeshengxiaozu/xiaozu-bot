# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

> 开发命令、环境变量、数据更新流程与避坑清单见 [AGENTS.md](AGENTS.md)；测试、CI 与排障见 [MAINTAINING.md](MAINTAINING.md)；GD 领域术语与数据源见 [DOMAIN.md](xiaozu_bot/plugins/gdlevelsearch/DOMAIN.md)。本文只记录跨文件的架构脉络。

## 两种运行路径

- **`bot.py`**：`load_env()` → `nonebot.init()` → `install_qq_rich_media_compat()` → 注册 OneBot V11 / QQ 适配器 → `load_from_toml("pyproject.toml")` 加载所有插件。插件 import 期有副作用（注册 matcher、初始化 `data/storage.json`、读取模块级缓存），import 成功即插件加载成功。
- **独立脚本**：`scripts/run_updater.py` 与 `scripts/try_search.py` 经 `scripts/_bootstrap.py` 向 `sys.modules` 注入空壳包，按真实包名 `xiaozu_bot.plugins.gdlevelsearch.*` 导入子模块，绕开 `gdlevelsearch/__init__.py` 对适配器和 matcher 的初始化。两脚本均校验工作目录，只能从根目录运行。
- `updater/jobs/*.py` 顶部的 `try: from ..paths import X / except ImportError: from updater.paths import X` 双路径 import 为此保留（`pyproject.toml` 因此忽略 `TID252`），改 jobs 时勿破坏。

## 插件模型

- `xiaozu_bot/` 和 `xiaozu_bot/plugins/` 是 PEP 420 命名空间包（无 `__init__.py`）；插件目录自带 `__init__.py`，由 `pyproject.toml` 的 `plugin_dirs` 自动扫描，无需手写注册。
- 每个插件导出 `__plugin_meta__` 与 `Config`（字段必须有默认值，否则 import 期即崩）。
- `r = JsonRedis(plugin_storage(__file__))` 在 import 期建 `data/storage.json`（`.gitignore` 用 `xiaozu_bot/plugins/*/data/*` 覆盖，末尾 `!` 放行手写入库的 `gdlevelsearch/data/unrated_levels.json`）。
- 新命令若要在 `*help` 中展示，加入 `xiaozubot_help/commands.py::COMMANDS`（超级用户和已下线命令不加）。

## `gdlevelsearch` 分层

```text
api/       数据源与缓存：gdapi / boomlings / gdbrowserapi / gddlapi / gddl_store / aredlapi / nlwapi / platapi / ratedplusapi / listsapi / unratedlevels / cache / thumbnail
render/    出图：viewmodel / theme / draw（create_image_from_gdlevel）/ icons / iconrender
services/  跨命令聚合与发送：search / send_result 等
commands/  一命令一文件：import 即注册 matcher
updater/   定时抓取流水线：runner / paths / jobs / notify
```

- `gdlevelsearch/__init__.py` re-export 各 matcher 和会话状态以保持测试与外部引用兼容，改动相关符号须同步更新；`reload_all` 必须定义在 `import updater` 之前（定时任务会回头调它）。
- `*gdsearch` / `*gdfullsearch` / `*gdratings` / `*gdsearch_manage` 共用「模块级会话表 + 30s 超时任务 + `on_message` 选择器」模式，清理函数由 `services/search.py::_clear_all_sessions` 统一调用。

## 共用基础设施

- **适配器兼容层**（`xiaozu_bot/utils/adapter_compat.py`）：统一 OneBot V11 / QQ 事件别名及 `send_image` / `send_audio` / `send_forward` / `react` / `send_group` 等接口，含 `install_qq_rich_media_compat()`。插件发消息/媒体一律走这里。
- **持久化**（`xiaozu_bot/utils/json_storage.py`）：`JsonRedis` 模拟 get/set（带过期）、hset/hget、keys glob 与 `batch()`；写盘用临时文件 + `os.replace` 保证原子性，坏文件改名 `.broken` 后从空启动不抛异常，路径统一用 `plugin_storage(__file__)`。
