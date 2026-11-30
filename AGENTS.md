# AGENTS.md

## 项目概览

这是一个基于 NoneBot 2 的 Python 机器人项目。`bot.py` 初始化 NoneBot，注册
OneBot V11 和 QQ 适配器，并从 `pyproject.toml` 加载 `xiaozu_bot/plugins/` 下的插件。

主要目录：

- `xiaozu_bot/plugins/`：机器人插件。`gdlevelsearch` 包含 Geometry Dash 数据源、
  搜索、渲染和更新器；其他目录提供 AI、TTS、猜图、抓图、人品和娱乐命令。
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
  不配也能用）、`GOOGLE_SHEETS_API_KEY`（缺了 `tpl` / `pemonlist` / `platdiff`
  那几条抓取任务会失败）。
  源码里不再有回退值，`tests/test_audit_scripts.py` 会扫描整棵树防止写回去。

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

创建新插件时使用 `xiaozu_bot/plugins/<plugin_name>/`，保持现有的
`__plugin_meta__`、`Config` 和 NoneBot matcher 注册模式。跨 OneBot/QQ 的消息、媒体和
事件逻辑优先复用 `xiaozu_bot/utils/adapter_compat.py`。

## 数据更新流程

`gdlevelsearch` 的关卡数据落在 `xiaozu_bot/plugins/gdlevelsearch/data/*.json`，由
`updater/` 下的十三个抓取任务生成：

- 每天凌晨 3 点自动跑一次（在 NoneBot startup 阶段注册，用 APScheduler 配置的服务器时区）
- 超级用户发 `*gdsearch_update` 手动触发
- 超级用户发 `*gdsearch_store_update` 立即刷新 GDDL 本地缓存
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
