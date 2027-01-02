# AGENTS.md

## 项目概览

基于 NoneBot 2 的 Python 机器人。`bot.py` 注册 OneBot V11 和 QQ 适配器，并从 `pyproject.toml` 加载 `xiaozu_bot/plugins/` 下的插件。

- `xiaozu_bot/plugins/`：各机器人插件。核心 `gdlevelsearch` 的 GD 社区术语、官方关 ID 约定与各数据源定位见 `xiaozu_bot/plugins/gdlevelsearch/DOMAIN.md`；个人档案 `gdaccount`（导入、Mod 同步、主页、`*gdprogress`、`*gdb50`、`*gdconfig`）文档见 `xiaozu_bot/plugins/gdaccount/README.md` 及 `docs/`。
- `xiaozu_bot/utils/`：适配器兼容层（`adapter_compat.py`）、QQ 入口脱敏（`qq_ingress.py`）、原子 JSON 持久化工具（`json_storage.py`，被 `PluginState` 与 updater 共用）、插件状态基类（`plugin_state.py`）、HTTP 客户端（`http_client.py`）、共享配置与 `.env` 加载。
- `scripts/`：不依赖 QQ 连接的本地更新、搜图和审计脚本（必须从仓库根目录运行）。
- `tests/`：使用 NoneBot `~none` driver 的离线单元测试（脚手架见 `tests/README.md`）。
- 配套文档：测试、CI 与线上排障手册见 `MAINTAINING.md`。
- **外部下游契约**：`gdlevelsearch/data/*.json`（尤其 `gddl_levels.json`、`plat_combined.json`、`nlw/ids/lw/hds_levels.json`、`idl/hdl/mdl/edl.json`、`ratedplus.json`、`nong_index.json`）同时作为下游网站 `gd-search` 的数据上游；修改这些快照的文件名、顶层结构或字段拼写（如 `gddl_levels.json` 的 `levels` 数组每行用 `id` 存游戏内数值 ID，详见 `xiaozu_bot/plugins/gdlevelsearch/DOMAIN.md` 第 5 节）前须确认下游兼容。

## 架构脉络

### 两种运行路径

- **`bot.py`**：`load_env()` → `nonebot.init()` → `install_qq_rich_media_compat()` → 注册 OneBot V11 / QQ 适配器 → `load_from_toml("pyproject.toml")` 加载所有插件。插件 import 期有副作用（注册 matcher、读取插件状态、读取模块级缓存），import 成功即插件加载成功。
- **独立脚本**：`scripts/run_updater.py` 与 `scripts/try_search.py` 经 `scripts/_bootstrap.py` 向 `sys.modules` 注入空壳包，按真实包名 `xiaozu_bot.plugins.gdlevelsearch.*` 导入子模块，绕开 `gdlevelsearch/__init__.py` 对适配器和 matcher 的初始化。两脚本均校验工作目录，只能从根目录运行。因此 `gdlevelsearch/{api,render,updater}` 模块顶层**严禁**导入插件根包、QQ 适配器或注册 matcher（`updater/notify.py` 须延迟导入）。
- `updater/jobs/*.py` 顶部的 `try: from ..paths import X / except ImportError: from updater.paths import X` 双路径 import 为此保留（`pyproject.toml` 因此忽略 `TID252`），改 jobs 时勿破坏。

### 插件模型与共用基础设施

- `xiaozu_bot/` 和 `xiaozu_bot/plugins/` 是 PEP 420 命名空间包（无 `__init__.py`）；插件目录自带 `__init__.py`，由 `pyproject.toml` 的 `plugin_dirs` 自动扫描，无需手写注册。
- 每个插件导出 `__plugin_meta__` 与 `Config`（字段必须有默认值，否则 import 期即崩）；新命令若要在 `*help` 中展示，加入 `xiaozubot_help/commands.py::COMMANDS`（超级用户和已下线命令不加）。
- `PluginState`（`xiaozu_bot/utils/plugin_state.py`）默认读取各插件自己的 `data/state.json`，文件不存在时使用空状态，首次变更时原子落盘（`gdaccount` 基于 `PluginState` 扩展为按用户分片与按环境拆分的四组文件：`state.json` + `profiles/*.json`、`selection*.json`、`remote_index*.json`、`profile_prefs*.json`，另含可重建的 `query_cache/`；`.gitignore` 用 `xiaozu_bot/plugins/*/data/*` 覆盖，末尾 `!` 放行手写入库的 `gdlevelsearch/data/unrated_levels.json`）。
- 适配器兼容层（`xiaozu_bot/utils/adapter_compat.py`）统一 OneBot V11 / QQ 事件别名及 `send_image` / `send_audio` / `send_forward` / `react` / `send_group` 等接口；`install_qq_rich_media_compat()` 修补 QQ 适配器本地文件两段式上传；`utils/qq_ingress.py` 在 QQ 事件分发前按插件注册规则脱敏敏感附件并按会话交接下载地址。插件发消息/媒体一律走 `adapter_compat.py`。双适配器差异：`PROHIBITED_GROUPS` 仅匹配 QQ `group_openid`（OneBot 群号不在此列），`gdimport` 仅限 QQ 好友私聊。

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
  - `utils/env.py::load_env()` **只导出 `PLUGIN_ENV_KEYS`** 到 `os.environ`（当前 6 项：`GDDL_API_KEY`、`GOOGLE_SHEETS_API_KEY`、`GDAPI_NAME_SEARCH_ENABLED`、`GD_PROFILE_URL`、`GD_BOT_TOKEN`、`BOT_LOG_DIR`），不整份导入 `.env`（防止 `QQ_BOTS=''` 破坏 QQ 适配器 pydantic 解析）。新增通过 `os.getenv()` 读取的 `.env` 键必须同步登记到 `PLUGIN_ENV_KEYS`。
  - `GDDL_API_KEY`：可选，GDDL 读接口当前免鉴权。
  - `GOOGLE_SHEETS_API_KEY`：缺了会导致 `nlw` / `ids` / `lw` / `hds` / `platdiff` 及下游 `platbatch` 失败。
  - `GDAPI_NAME_SEARCH_ENABLED`：可选，默认 `False`（名称搜索和候选难度补全默认不请求官方 GD 服务器，按 ID 查询不受影响）。
  - `GD_PROFILE_URL` / `GD_BOT_TOKEN`：可选，`gdaccount` 连接同步档案服务时使用（见 `gdaccount/README.md`）。
  - `PROHIBITED_GROUPS`：可选 JSON 数组（由 NoneBot 读取，不经 `PLUGIN_ENV_KEYS`），值为 QQ `group_openid`（32 位十六进制，非 OneBot 群号），`ai` / `joy` / `say` 共用；不配沿用 `utils/config.py` 默认单群，配 `[]` 全部解禁。
- **本地烟测**：改动启动链路、网络/代理（`http_client.py`）、适配器兼容层或插件初始化时，离线测试测不到真实建连，改完须用本地 `.env` 测试号起一次 `python bot.py`（或 `nb run`）验活。

## 数据更新流程

`gdlevelsearch` 关卡缓存位于 `xiaozu_bot/plugins/gdlevelsearch/data/*.json`，由 `updater/` 抓取并发布：

- **触发**：APScheduler（服务器时区）注册三条定时任务：① 每天 **03:00** 主更新；② 每天 **10:00** GDDL 独立快照刷新（与手动更新共享 `_gddl_lock` 防重入）；③ 每小时 **`:15`** `recent_demons` 增量刷新（与主更新共享 `runner._lock`）。超级用户可手动 `*gdsearch_update`（强制包含周更任务）、`*gdsearch_store_update`（别名 `*gdsearch_gddl_update`）、`*gdsearch_aredl_update`（强制刷新 AREDL / AREPL）。
- **依赖闭包与按分支发布（`runner.py`）**：
  - `getmetadata <- nlw ids lw hds idl`（软依赖）：`getmetadata` 本身无独立输出文件，而是逐个改写本轮成功的上游文件（`nlw/ids/lw/hds_levels.json`、`idl.json`）；`_publishable_files()` 仅发布 `getmetadata` 实际 `processed` 的上游文件，失败上游不重写也不发布，保留 `data/` 旧快照。
  - `platbatch <- tpl pemonlist platdiff`（硬依赖，`STRICT_JOBS`）：三者全绿才执行并整组发布；`See "X"` 指针在榜单内找不到主词条时查 `data/gddl_levels.json` 兜底，首次冷启动缺 GDDL 快照时优雅降级为空表、不阻塞运行。
  - 独立分支：`lists` / `sfh` / `ratedplus`（要求 `position` 从 1 连续）/ `demon_totals` / `recent_demons` / `rated_plat`（**7 天周更**，`is_due()` 未到期时记入 `deferred` 跳过，首次建库或手动 `*gdsearch_update` 传 `force_weekly=True` 强制执行）。
  - 产物先写 `data/.staging/`，`publish(allowed=...)` 仅搬运在 `allowed` 白名单内且通过 **50% 条数下限**的文件（首次运行或旧条数为 0 时放行；若上游合法缩容超 50%，需先删旧文件再跑）；失败分支保留 `data/` 旧快照，主更新结果记入 `data/.updater_last_run.json`（`*gdsearch_status` 可查，不含独立 GDDL 扫描状态）。
- **必须内存重载**：主更新无论成败都调用 `reload_all()` 刷新各 `api/` 模块级缓存与 AREDL，无需重启 bot。
- **GDDL 独立快照**：直写 `data/gddl_levels.json`（不走 staging），非首页失败按 ID 合并保留旧记录并记 `partial`/`failedPages`。`gddlapi.py` 在线优先，名称/搜索失败回退快照；`getlevelbyid` 仅显式传 `fallback=True` 才返回降级条目（无完整 `Meta` 和 tags）。

## 核心约束与踩坑

- **关卡 ID 状态**：`> 0` 为真实 ID（含官方关 `1/2/3` 及 The Secret Hollow 实际内部 ID `5004`）；`0` 为墓碑（上游明确标记不存在/已删，扫描快照**保留**以通过页面校验、防止单条坏项打挂整页，索引加载与搜索/查询**必须排除**）；`None` / `""` / `"---"` / `See "X"` 为表格占位（负数与非正整数同样被拒绝）。所有新查询入口一律先过 `services/search.py::_coerce_level_id`（或 `platapi._plat_id` / `nlwapi._usable_id`），禁止裸 `int()`。
- **上游 Sheets 表格**：`updater/jobs/{nlw,ids,lw,hds}.py` 共享 `sheet_table.py`，空行必须 `continue`（不能 `break`），改规则改 `SheetSpec`。5 张表格统一走 `SheetAPI.get_sheets_grid()`（每文档 1 次 `spreadsheets.get`，过滤隐藏行，按 `properties.title` 对齐而非入参顺序）。
- **并发与异步边界**：
  - `on_command` 默认 `block=False`，会话型命令须用会话代际号 + 超时任务身份校验（`timeout_tasks.get(key) is asyncio.current_task()`）。
  - NoneBot 2 中 **`priority` 数值越小越先执行**；会话型 `on_message` 选择器必须保持 `priority=1, block=False`（数值 `<=` 命令 `priority`，勿设成大数如 `100` 排在 `block=True` 命令之后，靠 `block=False` 不吞普通群聊）。
  - `publish()`、网络请求、Pillow 合图等重同步工作放 `asyncio.to_thread`；线程内不可碰 asyncio 对象。
- **只读共享缓存与哨兵**：
  - `render/theme.py` / `draw.py` 中带 `lru_cache` 的对象（底图、渐变、缩放图、遮罩、字体等）修改前必须 `.copy()`。
  - 缺失文件占位一律用 `Path | None = None`，不要用 `Path()`（`bool(Path())` 为 `True` 且指向 `"."`）。
  - 测试里直接改 `nlwlevels` 后须补调 `nlwapi._rebuild_dicts()` 刷新名称索引。
- **网络、存储与运行时不变量**：
  - `utils/http_client.py` 中 `_SYSTEM_PROXY = _detect_system_proxy()` 后紧跟 `_shield_plain_clients_from_system_socks()` **不可删、不可调序**，否则 QQ 适配器在真实环境会误读系统 SOCKS 代理报缺 `python-socks`（离线单测复现不了）。
  - `PluginState` 使用绝对时间 `expires_at`，读取时即检查过期。`change()` 持 `threading.RLock`（单线程可重入、多线程互斥），在 `deepcopy` 草稿上修改，块内抛异常自动丢弃草稿、不污染内存；损坏文件进入只读并禁止覆盖，变更须先原子落盘再提交内存；严禁跨 `await` 持有 `change()`。
  - **时间口径**：定时调度、`jrrp`、`dailydemon` 按服务器本地时区判定跨日；数据快照时间戳（`demon_totals.json`、`rated_plat.json`、`gddl_levels.json`）统一使用 UTC。
  - 缩略图读缓存损坏时仅记日志并视为 miss，不直接 `unlink`（避免并发误删）；`say` 空闲卸载须先拿 `_TTS_SEMAPHORE`；`render/draw.py::_should_skip_gddl` 不可跳过 `stars == 0` 的关卡（未评级关与 GDBrowser 降级缺星负载默认 `stars == 0`，只跳过 `is_demon is False and 0 < stars < 10` 及非 GDDL 官方关）。
- **测试与审查**：
  - 测试必须离线，网络用 `stub_requests` / `stub_httpx`，写盘用 `tmp_path`，插件存储用 `patch_storage`；断言盯行为/状态/数字，不钉整句文案。
  - 先复现再下结论。已证伪的常见误报：QQ `API.__get__` 是纯 async 不受 `to_thread` 影响；`find_metadata_duplicates.py --prune` 键已归一化；`platapi.fetch()` 无变量分裂；`gddl_store` 兼容 `sort="random"`；生产环境为 macOS（非 Windows）。

## 修改原则

- 改动保持聚焦，修改命令、插件、适配器或更新器时同步更新相关测试和文档。
- 插件持久化统一用 `PluginState` 与独立的 JSON 数据模型。不要跨 await 持有 `change()`，不重新引入 Redis 运行时依赖；不恢复已下线的 `game` 插件或 roulette 轮盘/蓝莓功能。
- 新插件放 `xiaozu_bot/plugins/<name>/`，沿用 `__plugin_meta__`、`Config`（必填项给默认值）和 `adapter_compat.py`。
- **`xiaozu_bot/utils/` 严禁耦合具体插件**：`utils/` 只放跨插件共用或启动期基础设施，禁止出现以具体插件命名的模块/符号，禁止硬编码单一插件的域名、文件名、词表、重试策略或诊断逻辑。仅单插件使用的工具直接归入对应插件目录；必须在插件加载前驻留 `utils/` 的能力（如 `qq_ingress.py`、`http_client.py`）必须采用通用命名，并通过注册接口（`register_sensitive_upload_rule`、`register_proxy_host`、`register_forbidden_listener` 等）由插件在 import 期注入自身规则。
- 提交前查 `git status`，确保无 `.env`、临时文件或 `data/` 运行产物（`gdlevelsearch/data/unrated_levels.json` 为手写入库白名单，除外）。

## 文档维护原则

仓库文档主要面向 Coding Agent 与未来维护者（`README.md` 面向访客/用户），只沉淀源码里看不出的为什么、跨仓契约与非直觉不变量，不复述代码实现细节：

- **阶段性文档生命周期**：允许存在有明确生命周期的阶段性计划与跨 Agent 交接文档；任务结束后提取长期有效的规则、约束与关键决策原因，清理失效过程记录。`HANDOFF` 类文档只维护当前状态，不追加历史流水账。
- **公开仓库脱敏**：禁止写入个人环境绝对路径（如 `D:\Code\...`）、真实玩家样本及私有运维信息（宿主机备份目录等）；跨仓引用使用仓库名与相对路径。
- **按条目单一事实源**：不同专题允许拥有各自权威文档；代码或配置本身已是权威定义时（如 `xiaozubot_help/commands.py`、`PLUGIN_ENV_KEYS`），文档优先引用并解释语义，避免重复维护完整清单，其余文档只留简短摘要与链接。
- **变更即消歧**：新增文档前先检查现有归属；规则变更时同步清理被取代的旧描述与失效引用，禁止只追加更正而保留相互冲突的现行规则。
- **维护范围匹配**：文档更新范围与当次实际改动匹配，避免小修演变为全仓文档整理。

### 跨仓库一致性

- 变更共享接口、字段语义、领域定义或 Bot 对外部数据的使用方式时，识别受影响的生产方与消费方。按条目确认权威来源，同步更新本仓负责的文档和相关测试。
- 引用外仓规则时，注明仓库名与相对路径，重点说明 Bot 如何使用该规则。若为独立开发保留外仓规则摘要，标明最后核对的版本或提交；发现差异时，分别说明上游定义和 Bot 当前行为。
- 需要跨仓同步时，在交付报告中按仓库列出变动、权威出处和待核对或待修改项。无法访问外仓或跳过契约测试时明确标注未验证的范围，不将本仓通过视为跨仓已同步。未经用户授权不修改其他仓库。

## 注释规范

- New code comments and docstrings must use concise ASCII English.
- Keep user-facing messages in their intended language; this rule applies only to source comments and documentation strings.
- Explain non-obvious invariants, fallback behavior, concurrency boundaries, and compatibility constraints. Do not annotate straightforward statements.
