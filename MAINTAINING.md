# 测试、CI 与线上排障手册

写给半年后忘了细节的维护者：遇到 CI 红灯、改测试、环境损坏或 GD 更新器异常时直接查这里。项目约定与开发避坑见 [AGENTS.md](AGENTS.md)，测试脚手架 API 见 [tests/README.md](tests/README.md)。

---

## 1. CI 红了怎么查

`.github/workflows/ci.yml` 平时测 Python **3.10**（承诺下限）和 **3.13**（生产版本），每周一跑 3.10–3.13 全矩阵；不需要任何 secret。

- **测试失败**：本地先跑 `python -m pytest tests -q`。本地绿、CI 红通常是 3.10 vs 3.13 差异（见第 3 节）或本地多了运行时数据（如 `zhua/data/` 图库，干净检出里没有，对应图库校验用例在 CI 上应自动 skip）。
- **干净检出守卫失败**：import 或测试产生了未被 `.gitignore` 覆盖的新文件，按日志里的 `git status --porcelain` 清单处理（测试写文件改为写 `tmp_path`；新运行时产物补 `.gitignore`）。
- **收集阶段失败**：通常是插件 import 期报错（语法错、缺依赖、或 `Config` 加了无默认值的必填字段）。本地跑 `python -m pytest tests --collect-only -q` 复现。
- **Lint (ruff) 失败**：存量已清零，红灯一定是本次改动引入。跑 `ruff check .` 和 `ruff check --fix .`；若规则确实不适用，加到 `pyproject.toml` 的 `[tool.ruff.lint] ignore` 并写明原因。
  > ⚠️ **禁止跑 `ruff check --unsafe-fixes`**：它会改坏 `updater/__init__.py` 的相对导入（`from .. import reload_all`），平时不炸、跑定时任务回调时才崩。

---

## 2. 测试维护规则

### 改了 X 预期红几个

| 改动类型 | 预期红几个 | 处理 |
|---|---|---|
| 改回复文案、语气、错别字、表情 | **0** | 这套测试故意不测文案 |
| 新增命令 / 新增插件 | **0–1** | 不强制写测试；帮助表可按需登记 |
| 调常量（重试次数、阈值） | **1–3** | 改断言，优先直接引用模块常量 |
| 重构插件内部结构（行为不变） | **10–40** | 按 `AttributeError` / `ImportError` 机械同步 |
| 升级 NoneBot 破坏性版本 | **0 或一大片** | 只需先修 `tests/conftest.py` 里的 `run_handler()` 与 `FakeBot.call_api`，所有 handler 用例都从这两处进 |

### 故意不测文案

断言只盯「有没有回、回了几条、状态/数字/ID 对不对、走哪个分支、发图还是文字」，不抄整句原文。撞到漏网的文案断言直接删掉该测试函数。

### 这些回归测试永远别删

每条都对应过真实线上故障（另可用 `grep -rn "回归\|看着不对\|以前" tests/` 识别坑注释）：

| 位置 | 守住的故障 |
|---|---|
| `tests/conftest.py` & `tests/test_harness_smoke.py` | 离线测试地基与断网守卫 |
| `tests/test_updater.py::TestGetMetadata` | `getmetadata` 缺 import 导致更新器从未真正发布 |
| `tests/test_updater.py::TestSetupUpdaterSslPatch` | `setup_updater()` 不得全局改写标准库 SSL 工厂 |
| `tests/test_updater.py::TestPaths` | staging → 正式目录原子发布与 50% 下限保护 |
| `tests/test_updater_isolation.py` & `TestDependencyIsolation` | 单源失败隔离与 `reload_all()` 必执行 |
| `tests/test_plugin_state.py` | 损坏 `state.json` 保持原样并禁写，写盘失败保留上个版本 |
| `tests/test_small_plugins.py`（`TestGuess*` 空题库守卫） | 题库为空时 `*guess_start` 死循环 |
| `tests/test_audit_scripts.py::test_no_secret_shaped_literals_in_the_tree` | 防止 API key 字面量重新写入源码/文档 |

### 怎么安全删测试

判断标准只有一条：**这条用例守的行为还在不在？** 行为已下线则跟着删；行为还在但测试挡路则不可掏空。所有 fixture 均为 function 作用域，删完跑 `python -m pytest tests -q` 和覆盖率确认没大跌即可。

---

## 3. 日常命令与本地环境排障

```bash
python -m pip install -e ".[dev]"
python -m pytest tests -q
python -m pytest tests/test_gdapi.py::TestDecryptPassword -q
python -m pytest -m "not slow"
python -m pytest -x --lf
python -m pytest tests --cov=xiaozu_bot --cov-report=term-missing
```

CI 钉死的测试依赖版本在 `.github/workflows/ci.yml`（`pytest` / `pytest-asyncio` / `pytest-cov`），ruff 版本在 `requirements-lint.txt`；升级时先本地跑绿再同步版本号。

### Windows `nb run` 报 `No Python at "...\python.exe"`

全局 `nb` 会优先使用当前目录的 `.venv`，而 venv 里的 `python.exe` 只是转发器；当 `.venv/pyvenv.cfg` 指向的基础解释器被删除后整个 venv 会失效。

- **重建（推荐）**：删掉 `.venv`，用本机 Python 重建并 `python -m pip install -e ".[dev]"`。
- **快修**：把 `.venv/pyvenv.cfg` 的 `home` / `executable` / `version` 改成本机**同 minor 版本** Python。
- **插件加载烟测**（无需 QQ）：
  ```bash
  .venv/Scripts/python -c "import nonebot; nonebot.init(); nonebot.load_from_toml('pyproject.toml')"
  ```

### 本地用 3.13 复现 CI

```bash
py -3.13 -m venv .venv313
.venv313/Scripts/python -m pip install -e . pytest pytest-asyncio pytest-cov
.venv313/Scripts/python -m pytest tests -q
```

---

## 4. 加新插件检查清单

- [ ] 放 `xiaozu_bot/plugins/<名字>/`，`pyproject.toml` 自动扫描；导出 `__plugin_meta__` 与带默认值的 `Config`
- [ ] 持久化用 `PluginState` 子类与 `plugin_storage(__file__)`，`xiaozu_bot/plugins/*/data/*` 已由 `.gitignore` 覆盖
- [ ] 需要显示在 `*help` 里则登记到 `xiaozu_bot/plugins/xiaozubot_help/commands.py::COMMANDS`
- [ ] 不强制写测试，推送前本地跑一遍 `python -m pytest tests -q` 和 `ruff check .`

---

## 5. GD 更新器与线上排障

### 手动跑与安全试跑

```bash
python scripts/run_updater.py      # 全量更新（无需 bot / QQ）
python scripts/run_updater.py tpl  # 安全试跑：仅 1 个请求，产出中间文件，不动 data/
```

两条硬规矩：
1. **指定任务名时别加 `--continue`**（该分支失败时仍会发布）；全量流水线本身已按依赖闭包隔离。
2. **全量前先备份 `data/`**（大部分快照被 gitignore，只有 `unrated_levels.json` 入库）。

### 常见故障排查

- **查看上次更新状态**：查 `data/.updater_last_run.json` 或发 `*gdsearch_status`。主定时任务启动日志须见 `[UPDATER] daily update job registered`。
- **上游非 200 静默 return**：`sfh.py` / `tpl.py` / `pemonlist.py` 非 200 时不写文件；runner 会报 `MissingOutputError` 并跳过下游，具体原因看 job 日志。
- **GDDL v4** 只调用 `/api/levels`。在线关卡的 `id` 是 UUID，`levelId` 才是游戏 ID。搜索与扫描入口把 `levelId` 映射到数值 `id`，不向业务层传递 UUID。缺少游戏 ID 的页面走失败回退，0 仅保留在扫描快照。保留网站使用的 `data/gddl_levels.json` 字段结构。上游难度筛选用小写，详情中的 `Meta.Song`、标签 `tagId/ReactCount` 和提交 `User/SecondUser` 大小写混用。双人评分按需查 `<id>_2p`，只合并相同关卡的双人记录。
- **IDL 抓站改版**（`updater/jobs/idl.py`）：读取 RSC 的 `"levels":[...]` 数组（通常 `/main` 1..75 + `/extended` 76..150），按排名去重并校验 1..150 连续。缺字段或页面改版时对照异常中的 `markers=` 与实际页面排查，保留旧快照。
- **`platdiff` 表格特殊值**：`---`（未出占位）、`See "X"`（继承主词条，缺失时查 GDDL 快照兜底）、`Main Level`（映射官方内部 ID `5004`）均由 `updater/jobs/platbatch.py` 处理，改表一般无需动代码。
- **凭据 / `.env` 不生效**：真实系统环境变量优先于 `.env`（Windows 可查 `[Environment]::GetEnvironmentVariable("GOOGLE_SHEETS_API_KEY", "User")`）。`bot.py` 与 `scripts/_bootstrap.py` 共用 `utils/env.py::load_env()`，**只导出 `PLUGIN_ENV_KEYS`**——不能把整个 `.env` 注入 `os.environ`，否则 `QQ_BOTS=''` 会导致 QQ 适配器启动时 pydantic 解析失败。改 `.env` 后需重启进程。
- **GD 服务器返回 Error 1005**：Cloudflare 封锁出口 IP / ASN，`boomlings._raise_if_blocked()` 会抛 `GDAPIBlocked` 并提示拦截；只能换出口网络或等待解封，改 UA 无效。

---

## 6. 运行时关键边界与低优先盲区

改动相关模块时留意这几条非直觉边界：

- **`guess` 题图与答案图分离**：题图 `{session}.png` 先写临时文件再原子替换，私聊覆盖旧题前备份 `.prev` 以便失败或启动时恢复；揭晓答案写 `{session}_answer.jpg`（JPEG q=88），结束后 `finally` 一并删除。
- **`say` 空闲卸载**：合成完清 MLX cache；空闲满 1200s 后卸载协程必须先获取 `_TTS_SEMAPHORE` 再在后台线程清 `_MODEL` 与 `gc.collect()`，避免与超时未退出的推理线程撞车。
- **缩略图与磁盘缓存**：`api/thumbnail.py` 做完整 `Image.open(...).load()` 校验并预缩放到 `480x270` `.webp`；读损只记日志视为 miss 不直接 `unlink`。`api/cache.py` 用 `os.scandir` 淘汰并按 1h 节流刷新 mtime。
- **`iconrender` 与 AREDL 负缓存**：`icons.zip` 首次渲染玩家图标时按需双检锁加载；`aredlapi.py` 仅在 HTTP 200、`level_id` 与 `two_player` 均匹配且显式含 `description` 字段时才负缓存空串。

**当前已知低优先测试覆盖盲区**（非缺陷，有空再补）：`utils/async_tools.py::await_thread_completion`、`api/boomlings.py::_raise_if_blocked` / `_parse_user_response`、`utils/http_client.py::close_*`、`utils/adapter_compat.py::extract_sent_message_id` / `send_forward`、`commands/help.py` 的 `*gdsearch_update` handler。

## 搜关性能与 GDDL 限流

- **GDDL 403 排查**：搜索 `[gddl] HTTP 403`。日志记录接口路径、客户端线路 `transport`（直连 direct、显式代理 proxy、自定义客户端 custom）、`cf-ray`、`cf-mitigated`（缺失显示 `-`）和 `body`。正文仅从前 8 KiB 提取错误码或已知特征，不记录原文和查询参数。`cf-ray` 仅用于关联请求，不能单凭它判定封 IP。默认策略收到 403 立即返回，不切换线路重试。
- **QQ 拒发关卡卡片**：带缩略图的卡片收到 `40034006` 时，用同一份关卡资料生成占位图卡片并补发一次。日志记录关卡 ID 与错误码。原先已用占位图、其他错误或补发失败时，按适配器原有方式报告错误。

GD 插件与独立更新脚本统一从 `xiaozu_bot.utils.http_client` 导入请求、会话及重试策略。名称来源显式选择网络池或本地索引池，网络拥堵时保留本地结果。

- `[gdsearch.perf]` 只存最近 512 次处理的内存样本。至少 20 次且距上次汇总满一小时后，下一次结束时输出一条 INFO。重启丢弃未汇总样本。每列依次为样本数、中位数、P95、最大值，时间单位毫秒。没有逐次性能日志或独立性能文件。
- `image` 和 `other` 从处理函数进入到退出，含选择器。后者也含取消或无效选择。`name`、`id` 为搜索，`card` 包含获取资料与合图，`png` 编码，`send` 为适配器发送。`gd_wait`、`prefetch_wait`、`gddl`、`tags`、`aredl`、`thumb` 可能重叠，不能直接相加。仅缩略图设 3 秒额外上限。
- 本地名称候选唯一且为正 ID 才预取 GD 详情，独立线程最多 2 个，没有空位则正常查询。在线合并后仅相同 ID 可复用。预取失效仍走原流程，不抢跑 GDDL。名称收集超时会重查内存快照，保留线上明确空结果。
- 后台 GDDL 扫描最多 3 个工作线程，每次起发至少间隔 1.25 秒。每页最多 4 次 HTTP 请求，失败等待 5、15、30 秒。429 全扫描共享冷却，采用退避与 Retry-After 的较大值，超过 300 秒放弃本轮。交互请求不加入该队列。看 `[gddl_store] scan` 的 attempts、rate_limits 和 failures，按每百页比较多轮。
- 缺首页、总数无效、没有可用结果、新鲜记录不足旧量一半或缺页且无旧记录时拒绝发布，任务层报告失败。后续空页重试耗尽按缺页处理。部分发布按 ID 补旧，检查 `partial`、`failedPages`、`partialRuns`。单轮至少 10 页或连续 3 轮部分发布触发 ERROR，正常恢复后计数清零。任务 completed 仅代表写入成功。

## 插件状态升级

1. 只支持各插件自己的 data/state.json，schema_version 为 1。更新前停止旧实例，备份并核对四份状态，禁止新旧程序同时写。没有文件会从空状态启动，不会读取旧 storage.json。已完成转换的实例无需再次转换。
2. jrrp 保存 users，zhua 保存 cooldowns，guess 保存 sessions、cooldowns 与 statistics，gdlevelsearch 保存 daily_levels 和 recent_level_ids。expires_at 为绝对时间，过期项不会重新激活。
3. 验证日期、冷却截止时间、累计统计和答题状态。出现 [state] 错误时保留原件，修复或恢复备份后重启。每次变更先写临时文件、fsync 并原子替换，再提交内存。
4. 回退旧版本前停止新实例，备份 state.json。先对账切换后的业务更新，恢复旧版对应的 storage.json 再启动。仅回退代码会丢失可见状态。

## GD 主页完成率分母

每日主更新独立执行 demon_totals，可在仓库根目录单跑 python scripts/run_updater.py demon_totals。按 Classic、Plat 各五档串行读取 Boomlings 首页分页总数，间隔一秒。gdlevelsearch/data/demon_totals.json 记录 UTC 日期和十档原始总数。遇到 403、429、空页、截断上限或模式与难度不符立即停止，整批沿用旧文件，不阻塞其他分支。定时更新后由 reload_all() 重载，单独运行脚本后需让运行中的 Bot 重载。

每日 03:00 主更新独立执行 `rated_plat`，可用 `python scripts/run_updater.py rated_plat` 单独刷新。按 Boomlings 的 Rated、Plat 和五档 Demon 筛选条件逐页读取，每页间隔一秒。校验总数、偏移、页长、星月、模式、难度和全局 ID 唯一性后才发布 `gdlevelsearch/data/rated_plat.json`。任一档失败保留旧索引，不影响社区榜或分母任务。定时任务自动重载，独立脚本执行后需重载 Bot 缓存。

主页查询只读内存。首次缺快照时隐藏 Collection。单档达到 30% 才显示，实际通关超过快照时以通关数作为展示分母，保留原始快照供排查。
