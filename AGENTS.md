# AGENTS.md

## 项目概览

这是一个基于 NoneBot 2 的 Python 机器人项目。`bot.py` 初始化 NoneBot，注册
OneBot V11 和 QQ 适配器，并从 `pyproject.toml` 加载 `xiaozu_bot/plugins/` 下的插件。

主要目录：

- `xiaozu_bot/plugins/`：机器人插件。`gdlevelsearch` 包含 Geometry Dash 数据源、
  搜索、渲染和更新器（GD 社区术语、官方关 ID 约定与各数据源定位见
  `xiaozu_bot/plugins/gdlevelsearch/DOMAIN.md`）；其他目录提供 AI、TTS、猜图、
  抓图、人品和娱乐命令。
- `xiaozu_bot/utils/`：适配器兼容层和基于 JSON 的持久化存储。
- `scripts/`：不依赖 QQ 连接的本地检查、GD 数据更新和旧 Redis 数据迁移脚本。
- `tests/`：使用 NoneBot `~none` driver 的单元测试和测试替身。
- `MAINTAINING.md`：测试与 CI 的维护手册；修改测试或工作流前先阅读它。

## 环境与安装

- 支持 Python 3.10 及以上；CI 的常规测试版本是 3.10 和 3.13，每周定时任务会覆盖
  3.10 到 3.13。
- 安装项目依赖：`python -m pip install -e .`
- 安装开发依赖：`python -m pip install -e ".[dev]"`
- 需要迁移旧 Redis 数据时再安装：`python -m pip install -e ".[migrate]"`
- `tts` extra 中的 `mlx-audio` 面向 Apple Silicon；不要把它加入 Linux CI 的安装步骤。
- `.env`、插件 `data/`、临时音频和缓存都属于本地运行产物，不要提交凭据或生成数据。
- 两个第三方 key 只从环境变量读：`GDDL_API_KEY`（可选 —— GDDL 读接口目前免鉴权，
  不配也能用）、`GOOGLE_SHEETS_API_KEY`（缺了 `nlw` / `ids` / `lw` / `hds` / `platdiff`
  那几条 Sheets 抓取任务及其下游 `platbatch` 会失败）。
  源码里不再有回退值，`tests/test_audit_scripts.py` 会扫描整棵树防止写回去。
- `PROHIBITED_GROUPS`（可选）是 `ai` / `joy` / `say` 共用的禁用群列表，JSON 数组，
  值必须是 QQ `group_openid`（32 位十六进制），不是 OneBot 群号。不配时沿用
  `xiaozu_bot/utils/config.py` 里的默认那一个群；配成 `[]` 才是全部解禁。

## 运行与本地脚本

命令默认从项目根目录执行：

```bash
python bot.py
python scripts/run_updater.py
python scripts/try_search.py Tartarus
```

`nb run --reload` 也可以，但 `nb` 来自 `nb-cli`，不在项目依赖里，需先
`python -m pip install nb-cli`；没装时用 `python bot.py`。

`python bot.py` 会加载所有插件并启动 bot；加载失败会在启动阶段暴露。`run_updater.py`
需要网络，并将关卡缓存写入被忽略的 `gdlevelsearch/data/`；`try_search.py` 需要已有缓存，
并把图片写入 `temp/`。两个脚本当前都会检查工作目录，因此不要从其他目录调用它们。

- 本地 `.env` 配的是测试用机器人账号。凡是改到启动链路、代理/网络（如 `http_client.py`）、
  适配器兼容层或插件初始化，离线单测（`conftest.py` 会清空代理变量并桩掉网络）测不到真实
  建连，改完后应顺手在本地 `nb run`（或 `python bot.py`）拉起测试号做一次启动烟测。

创建新插件时使用 `xiaozu_bot/plugins/<plugin_name>/`，保持现有的
`__plugin_meta__`、`Config` 和 NoneBot matcher 注册模式。跨 OneBot/QQ 的消息、媒体和
事件逻辑优先复用 `xiaozu_bot/utils/adapter_compat.py`。

## 数据更新流程

`gdlevelsearch` 的关卡数据落在 `xiaozu_bot/plugins/gdlevelsearch/data/*.json`，由
`updater/` 下的十三个抓取任务生成：

- 每天凌晨 3 点自动跑一次（在 NoneBot startup 阶段注册，用 APScheduler 配置的服务器时区）
- 超级用户发 `*gdsearch_update` 手动触发
- 超级用户发 `*gdsearch_store_update`（别名 `*gdsearch_gddl_update`）立即刷新 GDDL 本地缓存
- 超级用户发 `*gdsearch_aredl_update` 强制刷新 AREDL / AREPL，忽略 24 小时缓存窗口
- GDDL 快照另有每天 07:00 的独立刷新任务；写入 `data/gddl_levels.json`，除首页外的失败页
  不会作废整轮扫描，而是按 ID 合并保留旧记录并记 `partial` / `failedPages`

主更新无论全部成功、部分失败还是整体崩溃，都会调 `reload_all()` 把新数据读进内存，
**不需要重启 bot**。各 api 模块在 import 时把数据读进模块级 list/dict，少了这一步，新
json 要等下次重启才生效；aredl 的刷新也挂在这里，跳过它会让 aredl 停在过期缓存上。

### 直接依赖闭包 + 按分支发布

`runner.py` 用 `DEPS` / `OUTPUTS` 两张表描述直接依赖，只有 8 条边：

```
getmetadata <- nlw ids lw hds idl      软依赖：有几个成功上游就处理几个
platbatch   <- tpl pemonlist platdiff  硬依赖：三个必须全部成功才执行
```

`lists` / `sfh` / `ratedplus` 完全独立；GDDL 不在这个流水线里，作为独立后台任务与主更新
同时启动，失败只上报管理员。所有无上游的任务并发跑完（网络 IO 丢线程池），单个任务失败
**只跳过它的直接下游和这些下游的输出文件**：`publish(allowed=...)` 只搬「整条依赖闭包
成功」的文件，失败分支在 `data/` 里保留上一份快照，中间产物留在 `.staging/` 方便排查。
`getmetadata` 只处理本轮成功抓到的上游，失败的上游不读、不补、不写回 staging。
`run_all_async()` 不再因部分失败抛异常，而是返回 `success` / `failed` / `skipped` /
`published`，并把结果写到 `data/.updater_last_run.json`；`*gdsearch_status` 会展示上一次
更新的失败 job 列表。`ratedplus` 抓 pointercrate 的 `/api/v2/demons/listed/`（全表
700+ 条、8 页），落成 `data/ratedplus.json`；`position` 必须从 1 开始连续，否则这一轮不
发布，线上保留上一份快照。

`gddlapi.py` 查询优先走 GDDL 在线接口；按名称或搜索条件查会在在线失败后回退到
`data/gddl_levels.json` 快照。`getlevelbyid` 默认在远端失败时返回 `None`，显式传
`fallback=True` 才返回降级的 `GDDLSearchEntry`——它没有完整的 `Meta` 和 tags。

## 测试与质量检查

```bash
python -m pytest tests -q
python -m pytest tests --cov=xiaozu_bot --cov-report=term-missing
ruff check .
```

测试必须离线运行，不得访问真实网络；需要网络响应时使用 `stub_requests` 或
`stub_httpx`。文件写入使用 pytest 的 `tmp_path`，插件的模块级 `JsonRedis` 使用
`patch_storage` 替换，避免污染工作区。涉及随机数、时间或外部响应时使用测试提供的
替身和固定输入。

CI 中 `ruff check .` 是阻塞合并的门禁；大多数自动修复可以使用 `ruff check --fix .`，
不要使用 `--unsafe-fixes`。当前 CI 不运行 `ruff format --check` 或 pyright。

## 数据与持久化约定

- 运行时持久化使用 `xiaozu_bot/utils/json_storage.py` 的 `JsonRedis`，不把 Redis
  作为 bot 的运行时依赖重新引入。
- 插件数据放在对应插件的 `data/` 下；GD 更新器先写 `data/.staging/`，完整成功后
  才发布到 `data/`。
- `guess/data/` 和 `zhua/data/` 是需要部署者自行准备的运行时资源；猜图临时裁图位于
  `guess/pictures/`。这些目录都被 `.gitignore` 忽略。
- 不要在测试中改写仓库内的生产数据；发现生产代码问题时修改生产代码并补测试，
  不要让测试悄悄绕过问题。

## 已经踩过的坑（2026-12 两轮审计沉淀）

下面每一条都真的在线上或测试里出过事。改相关代码前先扫一眼，能省一次排查。
`MAINTAINING.md` 第 8/10/11 节和 `REVIEW_2026-12-01.md` 有更细的来龙去脉。

### 关卡 id 有四种状态，别用一个"有没有值"糊过去

| 值 | 含义 | 处理 |
|---|---|---|
| `> 0` | 真实 GD 关卡 id | 正常使用 |
| `0` | **墓碑**：这关不存在 | 快照里**保留**，但搜索/查询必须排除 |
| `< 0` | **官方关**：没有实体 id（-4 = The Secret Hollow） | 只用来查 `gdapi.OFFICIAL_LEVELS`，不发 boomlings 请求 |
| `None` / `""` / `"---"` / `See "X"` | 表格占位或缺 id | 不参与任何查询 |

- 任何新的搜索/查询入口，先过 `services/search.py::_coerce_level_id`（或
  `platapi._plat_id` / `nlwapi._usable_id`），**不要**把 id 直接交给渲染或 `int()`。
- `id == 0` 那是"这关不存在"的合法记录，不是脏数据：不要从快照里删除它们，也不要让
  `metadata` 缓存跳过它们——要修的是**读的一侧**。
- 官方关没有缩略图（levelthumbs 上没有任何 id 对得上），`fetch_thumbnail` 对负 id 直接返回
  `None`，别为了"统一"又去发两次注定 404 的请求。

### 上游表格：空行不是表尾

`updater/jobs/{nlw,ids,lw,hds}.py` 以前写的是 `if not lvl: break`。手维护的表格里
分隔行、被清空的行、公式还没回填的行很常见，**一个空格子就会让后面所有关卡消失**，而
`publish()` 的 50% 下限拦不住"丢 40%"。现在是 `continue`，真正的结束只由哨兵文本决定。
四张表共用的循环在 `updater/jobs/sheet_table.py`：列布局、表头规则、跳过/收尾哨兵都在
各自的 `SheetSpec` 里，改哨兵改 spec，**不要**在 spec 之外再写一个 if。

同理两件事要记住：

- **不要退回逐列请求，也不要忽略隐藏行**：5 张榜单（`nlw` / `ids` / `lw` / `hds` / `platdiff`）
  现已统一走 `SheetAPI.get_sheets_grid()`——**每个文档 1 次 `spreadsheets.get`**（全量 5 次，
  避免撞 60 req/min 的 429 配额），同时拉回 `rowMetadata(hiddenByUser, hiddenByFilter)` 过滤
  被 staff 藏在底部替代删除的旧关卡（`values.get` 会把隐藏行照常返回）。此外 API 返回的
  `sheets` 按表格标签页顺序排列而非 `ranges` 入参顺序，必须按 `properties.title` 对齐。
- 表格里出现异常 tier 值（`Demote`/`Promoted`/rerates）时，先对账生产快照再动手，
  本轮就是"看起来会漏、实测没漏"的典型，别照直觉改。

### `Path()` 是 truthy 的

`bool(Path()) is True`，而且它代表 `"."`。用 `field(default_factory=Path)` 当"没有这个
文件"的哨兵，会让 `if data.x:` 永远成立，然后 `Image.open(".")` 抛 `PermissionError` 被吞掉——
**每张卡都走一次异常路径**，日志还刷屏。占位一律用 `Path | None = None`。

### 会话型命令：并发是会真出事的

`on_command` 默认 `block=False`，同一用户 30 秒内发两次 `*gdsearch` 会**并发**跑两个 handler。
慢的那个返回时不能覆盖快的新会话，否则：结果错位、超时任务失去引用、30 秒后醒来的旧任务
把新会话一起删掉。做法是**会话代际号** + 超时任务身份校验：

```python
if timeout_tasks.get(key) is not asyncio.current_task():
    return          # 槽位已经换人，什么都别做
```

另一条：`on_message` 选择器的 `priority` 必须**小于**命令的 `priority`（数值越小越先跑），
否则任何 `block=True` 的 matcher 都能把"选序号 / n / 结束"截胡。需要"不吞群聊"就靠
`block=False`，而不是靠把优先级调到 100。

### 同步大 I/O 与共享缓存

- `publish()` 会 `json.loads` 两份 6-10MB 快照；这类调用必须 `await asyncio.to_thread(...)`，
  否则 03:00 那次更新会把整个 bot 卡住十几秒。反过来，`to_thread` 里的函数**不能**碰
  asyncio 对象（锁、Task、Semaphore）。
- `render/draw.py` 的 `create_vertical_gradient` / `_load_static_rgba` / `_no_thumb_image`
  / `_load_font`（主实现已拆到 `render/theme.py`，含新增的 `_load_scaled_rgba` /
  `_load_icon_at_height` / `_rounded_mask` / `_thumbnail_shadow_tile`）都带 `lru_cache`，
  **同一参数返回同一个只读对象**。要改返回值先 `.copy()`，否则污染缓存会让后续用例连环失败。
- `nlwapi` 的 `getlevelbyname` 读的是 `namelevel_dict` 名称索引，不是 list。测试或工具里
  直接往 `nlwlevels` 塞完数据，必须补一次 `nlwapi._rebuild_dicts()`。

### `NO_PROXY` 与 QQ WebSocket 的 SOCKS 代理坑

`xiaozu_bot/utils/http_client.py` 里 `_SYSTEM_PROXY = _detect_system_proxy()` 之后紧跟的
`_shield_plain_clients_from_system_socks()` **不能删、也不能调换顺序**。CPython 的
`urllib.request.getproxies()` 只要环境变量里有 `NO_PROXY`，就会跳过 macOS sysconf /
Windows 注册表里的系统代理——这样 `httpx` 继续显式走前面捕获到的 Clash HTTP 代理，而 QQ
适配器的 `websockets` 不会误读系统 SOCKS 代理报 `ImportError: connecting through a SOCKS
proxy requires python-socks`。这条坑在线下 pytest 里完全复现不出来（`no_network` 清空了
代理变量），删掉就会在真机启动 QQ 适配器时炸。

### `JsonRedis` 的过期包装壳

`set(key, value, ex=N)` 存的是 `{"_val": ..., "_exp": ...}`。这个壳**不是 hash**：
hash 系列 API 一律走 `_as_hash()` 判定，否则 `hget` 会把 `_val`/`_exp` 泄露给调用方，
`hset` 会把业务字段塞进壳里，四套 API 各说各话。另外 `get()` 现在会复查 `_exp`，
依赖"过期窗口内还能读到旧值"的代码不再成立。

### 审查与测试

- **先复现再下结论**。本轮有 6 条"高危"经取证后不成立（`API.__get__` 在 `to_thread` 里、
  `--prune` 的键归一化、`sort="random"` 的回退、`platapi` 的"变量分裂"等），
  `REVIEW_2026-12-01.md` 第六节专门列了误报清单——怀疑到这些点时先去看它。
- **断言别钉整句文案**。改个标点就会红，而红的地方跟你的改动毫无关系；换成断言稳定片段
  或行为/数字。改文案时记得全仓库 grep 一下断言里的同款字符串。
- CI 的「干净检出守卫」用 `git status` 判断污染，覆盖面被 `.gitignore` 吃掉了大半，
  它绿不等于"测试没写工作区"。

## 修改原则

- 保持改动聚焦，避免顺手重排或重命名无关文件。
- 修改命令、插件、适配器或数据更新流程时，同时更新相关测试和 README/维护文档。
- 不恢复已删除的 `game` 插件、旧的 Redis 运行时方案或已下线的 roulette/blueberry
  功能，除非需求明确要求恢复。
- 提交前检查 `git status`，确认没有凭据、缓存、`data/` 下的运行时文件或临时输出。
  （`gdlevelsearch/data/unrated_levels.json` 是手写数据、故意入库的，不算。）

## 注释规范

- New code comments and docstrings must use concise ASCII English.
- Keep user-facing messages in their intended language; this rule applies only
  to source comments and documentation strings.
- Explain non-obvious invariants, fallback behavior, concurrency boundaries,
  and compatibility constraints. Do not annotate straightforward statements.
