# AGENTS.md

## 项目概览

基于 NoneBot 2 的 Python 机器人。`bot.py` 注册 OneBot V11 和 QQ 适配器，并从 `pyproject.toml` 加载 `xiaozu_bot/plugins/` 下的插件。

- `xiaozu_bot/plugins/`：各机器人插件。核心 `gdlevelsearch` 的 GD 社区术语、官方关 ID 约定与各数据源定位见 `xiaozu_bot/plugins/gdlevelsearch/DOMAIN.md`。
- `xiaozu_bot/utils/`：适配器兼容层（`adapter_compat.py`）、QQ 入口脱敏（`qq_ingress.py`）、JSON 持久化（`json_storage.py`）、HTTP 客户端（`http_client.py`）、共享配置与 `.env` 加载。
- `scripts/`：不依赖 QQ 连接的本地更新和搜图脚本（必须从仓库根目录运行）。
- `tests/`：使用 NoneBot `~none` driver 的离线单元测试（脚手架见 `tests/README.md`）。
- 配套文档：测试、CI 与线上排障手册见 `MAINTAINING.md`。

## 架构脉络

### 两种运行路径

- **`bot.py`**：`load_env()` → `nonebot.init()` → `install_qq_rich_media_compat()` → 注册 OneBot V11 / QQ 适配器 → `load_from_toml("pyproject.toml")` 加载所有插件。插件 import 期有副作用（注册 matcher、读取插件状态、读取模块级缓存），import 成功即插件加载成功。
- **独立脚本**：`scripts/run_updater.py` 与 `scripts/try_search.py` 经 `scripts/_bootstrap.py` 向 `sys.modules` 注入空壳包，按真实包名 `xiaozu_bot.plugins.gdlevelsearch.*` 导入子模块，绕开 `gdlevelsearch/__init__.py` 对适配器和 matcher 的初始化。两脚本均校验工作目录，只能从根目录运行。
- `updater/jobs/*.py` 顶部的 `try: from ..paths import X / except ImportError: from updater.paths import X` 双路径 import 为此保留（`pyproject.toml` 因此忽略 `TID252`），改 jobs 时勿破坏。

### 插件模型与共用基础设施

- `xiaozu_bot/` 和 `xiaozu_bot/plugins/` 是 PEP 420 命名空间包（无 `__init__.py`）；插件目录自带 `__init__.py`，由 `pyproject.toml` 的 `plugin_dirs` 自动扫描，无需手写注册。
- 每个插件导出 `__plugin_meta__` 与 `Config`（字段必须有默认值，否则 import 期即崩）；新命令若要在 `*help` 中展示，加入 `xiaozubot_help/commands.py::COMMANDS`（超级用户和已下线命令不加）。
- `PluginState`（`xiaozu_bot/utils/plugin_state.py`）只读取各插件自己的 `data/state.json`，文件不存在时使用空状态，首次变更时原子落盘（`.gitignore` 用 `xiaozu_bot/plugins/*/data/*` 覆盖，末尾 `!` 放行手写入库的 `gdlevelsearch/data/unrated_levels.json`）。
- 适配器兼容层（`xiaozu_bot/utils/adapter_compat.py`）统一 OneBot V11 / QQ 事件别名及 `send_image` / `send_audio` / `send_forward` / `react` / `send_group` 等接口，含 `install_qq_rich_media_compat()`；插件发消息/媒体一律走这里。

### `gdlevelsearch` 分层

```text
api/       数据源与缓存：gdapi / boomlings / gdbrowserapi / gddlapi / gddl_store / aredlapi / nlwapi / platapi / ratedplusapi / listsapi / unratedlevels / cache / thumbnail
render/    出图：viewmodel / theme / draw（create_image_from_gdlevel）/ icons / iconrender
services/  跨命令聚合与发送：search / send_result 等
commands/  一命令一文件：import 即注册 matcher
updater/   定时抓取流水线：runner / paths / jobs / notify
```

- `gdlevelsearch/__init__.py` 仅导入各命令模块以触发 NoneBot matcher 注册（不放进 `commands/__init__.py`，避免独立脚本加载 `commands.fullsearch` 时拉入 `manage.py`）；`reload_all` 必须定义在 `import updater` 之前（定时任务会回头调它）。
- `*gdsearch` / `*gdfullsearch` / `*gdratings` / `*gdsearch_manage` 共用「模块级会话表 + 超时任务 + `on_message` 选择器」模式，清理函数由 `services/search.py::_clear_all_sessions` 统一调用。

## 环境、配置与常用命令

支持 Python 3.10+（CI 常规测 3.10 / 3.13，每周一跑 3.10–3.13）。以下命令均在根目录执行：

```bash
python -m pip install -e ".[dev]"        # 基础用 -e .
python bot.py                            # 启动 bot（或装 nb-cli 后 nb run --reload）
python scripts/run_updater.py            # 联网刷新 GD 缓存到 gdlevelsearch/data/
python scripts/try_search.py Tartarus    # 本地搜图烟测，输出写入 temp/
python -m pytest tests -q                # 离线单元测试
ruff check .                             # CI 阻塞门禁（自动修用 --fix，禁止 --unsafe-fixes）
```

- `tts` extra（`mlx-audio`）仅面向 Apple Silicon，不加入 Linux CI。CI 不运行 `ruff format --check` 和 `pyright`。
- **环境变量**（均不入库、源码无回退值，`tests/test_audit_scripts.py` 守卫）：
  - `GDDL_API_KEY`：可选，GDDL 读接口当前免鉴权。
  - `GOOGLE_SHEETS_API_KEY`：缺了会导致 `nlw` / `ids` / `lw` / `hds` / `platdiff` 及下游 `platbatch` 失败。
  - `PROHIBITED_GROUPS`：可选 JSON 数组，值为 QQ `group_openid`（32 位十六进制，非 OneBot 群号），`ai` / `joy` / `say` 共用；不配沿用 `utils/config.py` 默认单群，配 `[]` 全部解禁。
- **本地烟测**：改动启动链路、网络/代理（`http_client.py`）、适配器兼容层或插件初始化时，离线测试测不到真实建连，改完须用本地 `.env` 测试号起一次 `python bot.py`（或 `nb run`）验活。

## 数据更新流程

`gdlevelsearch` 关卡缓存位于 `xiaozu_bot/plugins/gdlevelsearch/data/*.json`，由 `updater/` 抓取并发布：

- **触发**：每天 03:00 APScheduler（服务器时区）；超级用户 `*gdsearch_update`、`*gdsearch_store_update`（别名 `*gdsearch_gddl_update`）、`*gdsearch_aredl_update`（强制刷新 AREDL / AREPL）。GDDL 快照另有 07:00 独立刷新任务。
- **依赖闭包与按分支发布（`runner.py`）**：
  - `getmetadata <- nlw ids lw hds idl`（软依赖：有几个成功上游处理几个）
  - `platbatch <- tpl pemonlist platdiff`（硬依赖：三者全绿才执行）
  - `lists` / `sfh` / `ratedplus` 彼此独立；`ratedplus` 要求 `position` 从 1 连续，否则本轮不发布。
  - 产物先写 `data/.staging/`，`publish(allowed=...)` 仅搬运「整条依赖闭包成功且通过 50% 条数下限」的文件；失败分支保留 `data/` 旧快照，运行结果记入 `data/.updater_last_run.json`（`*gdsearch_status` 可查）。
- **必须内存重载**：主更新无论成败都调用 `reload_all()` 刷新各 `api/` 模块级缓存与 AREDL，无需重启 bot。
- **GDDL 独立快照**：直写 `data/gddl_levels.json`（不走 staging），非首页失败按 ID 合并保留旧记录并记 `partial`/`failedPages`。`gddlapi.py` 在线优先，名称/搜索失败回退快照；`getlevelbyid` 仅显式传 `fallback=True` 才返回降级条目（无完整 `Meta` 和 tags）。

## 核心约束与踩坑

- **关卡 ID 四种状态**：`> 0` 为真实 ID；`0` 为墓碑（快照**保留**，搜索/查询**必须排除**）；`< 0` 为官方关（如 `-4` = The Secret Hollow，仅查 `gdapi.OFFICIAL_LEVELS`，不请求 Boomlings，缩略图直接返回 `None`）；`None` / `""` / `"---"` / `See "X"` 为表格占位（不参与查询）。所有新查询入口一律先过 `services/search.py::_coerce_level_id`（或 `platapi._plat_id` / `nlwapi._usable_id`），禁止裸 `int()`。
- **上游 Sheets 表格**：`updater/jobs/{nlw,ids,lw,hds}.py` 共享 `sheet_table.py`，空行必须 `continue`（不能 `break`），改规则改 `SheetSpec`。5 张表格统一走 `SheetAPI.get_sheets_grid()`（每文档 1 次 `spreadsheets.get`，过滤隐藏行，按 `properties.title` 对齐而非入参顺序）。
- **并发与异步边界**：
  - `on_command` 默认 `block=False`，会话型命令须用会话代际号 + 超时任务身份校验（`timeout_tasks.get(key) is asyncio.current_task()`）。
  - `on_message` 选择器优先级必须**小于**命令优先级（靠 `block=False` 不吞群聊，勿调高 priority）。
  - `publish()`、网络请求、Pillow 合图等重同步工作放 `asyncio.to_thread`；线程内不可碰 asyncio 对象。
- **只读共享缓存与哨兵**：
  - `render/theme.py` / `draw.py` 中带 `lru_cache` 的对象（底图、渐变、缩放图、遮罩、字体等）修改前必须 `.copy()`。
  - 缺失文件占位一律用 `Path | None = None`，不要用 `Path()`（`bool(Path())` 为 `True` 且指向 `"."`）。
  - 测试里直接改 `nlwlevels` 后须补调 `nlwapi._rebuild_dicts()` 刷新名称索引。
- **网络、存储与运行时不变量**：
  - `utils/http_client.py` 中 `_SYSTEM_PROXY = _detect_system_proxy()` 后紧跟 `_shield_plain_clients_from_system_socks()` **不可删、不可调序**，否则 QQ 适配器在真实环境会误读系统 SOCKS 代理报缺 `python-socks`（离线单测复现不了）。
  - `PluginState` 使用绝对时间 `expires_at`，读取时即检查过期。损坏文件禁止覆盖，变更须先落盘再更新内存。
  - 缩略图读缓存损坏时仅记日志并视为 miss，不直接 `unlink`（避免并发误删）；`say` 空闲卸载须先拿 `_TTS_SEMAPHORE`；`render/draw.py::_should_skip_gddl` 不可跳过 `stars == 0` 的关卡。
- **测试与审查**：
  - 测试必须离线，网络用 `stub_requests` / `stub_httpx`，写盘用 `tmp_path`，插件存储用 `patch_storage`；断言盯行为/状态/数字，不钉整句文案。
  - 先复现再下结论。已证伪的常见误报：QQ `API.__get__` 是纯 async 不受 `to_thread` 影响；`find_metadata_duplicates.py --prune` 键已归一化；`platapi.fetch()` 无变量分裂；`gddl_store` 兼容 `sort="random"`；生产环境为 macOS（非 Windows）。

## 修改原则

- 改动保持聚焦，修改命令、插件、适配器或更新器时同步更新相关测试和文档。
- 插件持久化统一用 `PluginState` 与独立的 JSON 数据模型。不要跨 await 持有 `change()`，不重新引入 Redis 运行时依赖；不恢复已下线的 `game` 插件或 roulette 轮盘/蓝莓功能。
- 新插件放 `xiaozu_bot/plugins/<name>/`，沿用 `__plugin_meta__`、`Config`（必填项给默认值）和 `adapter_compat.py`。
- **`xiaozu_bot/utils/` 严禁耦合具体插件**：`utils/` 只放跨插件共用或启动期基础设施，禁止出现以具体插件命名的模块/符号，禁止硬编码单一插件的域名、文件名、词表、重试策略或诊断逻辑。仅单插件使用的工具直接归入对应插件目录；必须在插件加载前驻留 `utils/` 的能力（如 `qq_ingress.py`、`http_client.py`）必须采用通用命名，并通过注册接口（`register_sensitive_upload_rule`、`register_proxy_host`、`register_forbidden_listener` 等）由插件在 import 期注入自身规则。
- 提交前查 `git status`，确保无 `.env`、临时文件或 `data/` 运行产物（`gdlevelsearch/data/unrated_levels.json` 为手写入库白名单，除外）。

## 注释规范

- New code comments and docstrings must use concise ASCII English.
- Keep user-facing messages in their intended language; this rule applies only to source comments and documentation strings.
- Explain non-obvious invariants, fallback behavior, concurrency boundaries, and compatibility constraints. Do not annotate straightforward statements.
