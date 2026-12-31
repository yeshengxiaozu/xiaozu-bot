# GD 个人档案 · Bot 维护交接

[命令说明](../README.md) · [配置与修正](PROFILE_SETTINGS.md) · [主页与活动设计](PROFILE.md) · [进度卡与周报](PROGRESS.md) · [功能 TODO](TODO.md) · [三仓交接](file:///D:/Code/gdaccount-mod/docs/HANDOFF.md) · [Server 部署记录](file:///D:/Code/gdaccount-server/docs/PROGRESS.md)

## 2026-12-31 · 硬币、隐私隐藏、官方关统一与 `*gdprogress` 精修（已部署 Mac）

- **Server (`98837e2`)**：`app/queries.py` 在 `/v1/bot/level` 响应补充 `collectedCoins`（已上线 `gdaccount-v2`，111 项单测通过）。
- **Bot (`f97a81b` + `fbd4dd0`)**：
  - `*gdsearch` 新增关卡已收币图标（点亮已收、暗显未收，`0/3` 显示、`0/0` 隐藏）。
  - `*gdconfig hide <on|off>` 支持隐藏个人档案（禁止他人主动查询导入/同步数据，按 GD 用户名查时回退公开资料）。
  - 新增 `gdlevelsearch/api/official_levels.py` 作为官方主线 `1–22` 与 The Tower `5001–5004` 的单一映射来源（含难度脸、封面 ID、GDDL 槽位 `1/2/3 -> 14/18/20`），并接入 `thumbnail.py::fetch_level_thumbnail(namespace, level_id)`，替代多处散落映射。
  - `*gdprogress` 单关卡片重排并精修至宽 `1100 px`：用真实星星/月亮图替换 `★`（解决 macOS 豆腐块 `□`），移除 `k88 Save History` / `Live PB Events` 等内部说明文案，增加独立 `Full Fluke` 暖金横幅（纯净星星无射线/光晕 + 右侧 `0% -> 100%` 迷你贝塞尔曲线），并统一 `Synced` 与未通关 7d 胶囊文字色为 `SUB_INK`。
  - Mac 生产已同步部署并重启 `com.xiaozu.bot`（`tests/test_gdprogress.py` 13 passed）。

### Mod → Server → Bot 字段覆盖核对（基线：Mod v1.3.0 / Server v0.13.3）

核对范围：`gdaccount-mod` 的 `src/live_capture.hpp`、`src/probe.cpp`、`src/projection.hpp`、`src/history_facts.hpp`、`src/observe.cpp`，`gdaccount-server` 的 `app/protocol.py`、`app/storage.py`、`app/queries.py`、`app/progress.py`，以及 Bot 的 `models/read_model.py`、`models/profile_model.py`、`models/progress_model.py`、`services/save.py`。

| 字段 / 来源 | Mod（XML / 内存直采） | Server | Bot 消费情况 | 状态 |
| --- | --- | --- | --- | --- |
| `GJA_003` / `binaryVersion` | 均采集 | 校验并存储（配对/归档） | 鉴权与身份隔离 | 已覆盖 |
| `GS_value` 统计（11 项） | 均采集 | 全量存 `display.stats` | 展示 6 项：`stars` / `moons` / `demons` / `secret_coins` / `user_coins` / `diamonds` | 已覆盖（`jumps` / `attempts` / `official_completed` / `online_completed` / `daily_completed` 暂不展示） |
| `icons` 外观（17 项） | 均采集 | 全量存 `display.icons` | 经 `icons.FORMS` 渲染 9 种载具 + `color` / `color2` / `color3` / `glow`（13 项，兼容旧别名 `color1` / `glowColor`） | 已覆盖（`streak` / `ship_streak` / `death_effect` / `icon_type` 暂不渲染） |
| `k1` / `k74` / `GLM_*` | 均采集 | 映射 `namespace` / `id` / `source` / `slot` | 全链路消费，官方关统一走 `official_levels.py` | 已覆盖 |
| `k2`（`levelName`） | 均采集 | 存 `level_names`，在 `query`/`changes`/`level` 返回 | `read_model.py` / `profile_model.py` / `progress_model.py` | 已覆盖 |
| `k18`（`attempts`）/ `k19`（`normal`） | 均采集 | `history` / `live` / `bot/level` | 全链路消费 | 已覆盖 |
| `k23`（`length`）/ `k26`（`stars`） | 均采集 | `history` / `live` / `bot/level` | `profile_model.py` / `progress_model.py` | 已覆盖 |
| `k88`（PB 增量串） | 均采集 | `live` / `disk` | `read_model.py` → `progress_model.py` | 已覆盖 |
| `collectedCoins`（`GS_3`/`GS_4`/`GS_8`/`GS_value`） | 均采集（内存走 `hasSecretCoin(id_pos)`） | `live` / `disk` 及 `bot/level`（`98837e2`） | `*gdsearch` 与 `*gdprogress` | 已覆盖 |
| `unresolvedSlots` | 均采集 | 随快照存储并返回 | `read_model.py` / `profile_model.py`（核验标记） | 已覆盖 |
| `pbEvents` / `achievedAt` / `completedAt` / `completionRef` / `completionEvidence` | `observe.cpp` 实时钩子 | `/v1/bot/progress` 的 `events` / `sources` / `completions` | `progress_command.py` 查 `events` 与 `completions`（`sources` 暂未调用） | 已覆盖 |
| `historicalWinFacts`（`k133,k134,k136,k137,k138,k139,k142,k145,k146`） | 仅完整磁盘快照（内存探针按需） | `historical.py` 及显式 `historicalSources`/`historicalCompletions` | 有意不接入（历史推定报告已放弃） | 有意排除 |
| `k20`（`practice`） | 未采集（`probe.cpp` 与 `live_capture.hpp` 均无，`Window::add` 丢弃 `e.practice`） | 协议保留字段 | 仅本地 `save.py` 读取，UI 不展示练习 PB | 已知差异 |
| `k25`（demon 标记）/ `k76`（demon 子难度） | `k25` 忽略、`k76` 未采集 | 协议无此字段 | 仅本地 `save.py` 读取作回退兜底 | 已知差异 |

## 2026-12-30 · 字体修复（本地已验证，尚未部署）

启动时的 Fontconfig 默认配置报错来自未使用的 HTMLKit。已移除依赖和 NoneBot 自动加载项。现有 GD 图片由 Pillow 直接渲染，无需额外安装 Fontconfig。Mac 的固定苹方路径不存在时，资料卡、进度图和 B50 增加 STHeiti Medium 备选。

Mac 隔离加载第三方插件，移除前后警告从 1 条降至 0 条。使用相同华文黑体和 Pusab 的中英文样图像素一致。禁用 HTMLKit 导入后全套测试 2311 项通过，1 项跨仓跳过。补齐 Server 路径并加入字体用例后，相关 106 项全部通过。下次部署须同步 pyproject.toml 和渲染代码，重启后核对新日志和中文出图。

## 2026-12-30 · v1.1.0 上线

Server v0.12.0（7617ab5）、Mac Bot、Mod v1.1.0（ac51c29）已依次上线。下方 12 月 29 日的部署状态仅作历史记录。

- 档案关名可用于手选 Hardest。本地导入档支持关卡修正，主页、进度与 B50 共用修正结果。已修复免空格 @ 查询并保留仅内存设备的兼容处理。
- [近期 Demon](NEW_RATE.md) 首次回填 30 页，300 关中 46 关为 Plat。每小时第 15 分钟增量刷新，重叠回扫计入 10 页上限，未追平时续扫。空响应或限流保留旧快照。Plat 全量每周刷新，Demon 总数仍每日更新。
- 本地 Server 91 项、Bot 2312 项通过。Mac 隔离测试 766 项通过，跨仓用例在本地验证。QQ 已就绪，桥接健康。Server 迁移前后 8 张表行数一致，公网账号和游客同步验证通过。Mod 快速解析已修复重复通关标记。
- Windows 同输入五轮中位数，Bot 读取两万条普通关名从 856.2 ms 降至 735.9 ms，转义密集时可能变慢。Server 五千条首次全量查询从 162.9 ms 降至 78.6 ms。缓存命中另计，见[性能对照](file:///D:/Code/gdaccount-server/docs/archive/VERIFY-1.1.md)。
- Mac 从 3f3b00a 和两处热修按白名单更新 34 个文件。备份在 ~/bot-backups/gdaccount-110-20261230-022128/。后续同步先比对线上工作树，保留运行数据。
- Plat 中间 PB 留待上线后观察。只统计 Plat 上升到 1–99% 的事件，初查未见样本，不能据此判断采集失败。

## 2026-12-29 本地交接

Bot 本地 `main` 到 `ec494b1`，领先 `origin/main` 三个提交。**暂不推送、不部署**。Mod `8a028e0`、Server `3b0261b` 已分别本地提交。三仓联调完成，正式发布顺序为 Server → Bot → Mod。

| Bot 提交 | 已完成 |
| --- | --- |
| `0a8c538` | [v1.1.0 档案关名](V1.1.0.md)。同步和导入支持按档案名手选 Hardest，保留 ID 手选、Boomlings 补名及模式校验 |
| `08377b5` | 近期评级方案 A1–A3。官方封面直传主线编号，避免把 Stereo Madness 映射到 Clubstep。缺图回退实际难度脸，gdsearch 分开处理奖励和难度 |
| `ec494b1` | A4–A5。当前评级优先，已核实的历史降魔按原关去重，保留 Demon 并增加个人分母，不重复计入非魔 Split |

全量 2303 项通过，8 条警告，Ruff 通过。Stereo Madness 真实封面和 Easy 回退脸均已验证。复测前在仓库根目录设置 PowerShell 环境变量 `$env:GD_TEST_SERVER_ROOT='D:\Code\gdaccount-server'`，再运行 `.venv/Scripts/python -m pytest tests -q` 和 `.venv/Scripts/python -m ruff check .`。

### B1 / B2 与近期热修状态（本地已完成，暂未推送/全量部署）

- **B1 近期 Rated Demon 增量 + Plat 周更**：
  - 实测 Boomlings `type=11&diff=-2`（不传 `demonFilter` / `len`）可单流合并 Classic + Plat 与全部五档 Demon（`total=10703`，15 页 150/150 去重，`len=5` 总数 1018 与全量一致，`Retail Rush 154515655`、`SkyBridge 153345398`、`An Evening Hike 106675199` 均落在前 6 页）。
  - 新增 `gdlevelsearch/api/recent_demons.py` 与 `updater/jobs/recent_demons.py`（每小时 `:15` 独立增量刷新，常规回扫 3 页重叠页、突发上限 10 页支持 `caught_up`/`resume_page` 续扫、首次回填 30 页、遇限流/403 立即停止并保留旧快照，30 天滚动观察期且下游接替后才退出）；同步接入 `PUBLISHED_FILES`、`runner.JOBS`/`OUTPUTS` 与 `reload_all()`。
  - `updater/jobs/rated_plat.py` 新增 `fetched_at` 与 7 天到期检查 `is_due()`；`runner.run_all_async(force_weekly=False)` 在未到期时将 `rated_plat` 记入 `deferred`（不报警、保留旧快照），首次建库、满 7 天或手动 `*gdsearch_update`（`force_weekly=True`）时执行；`demon_totals` 维持每日。
- **B2 Classic 官方 Demon 兜底排行**：
  - `profile_model.py` 接入 `recent_demons`（A5 优先级：`CORRECTIONS → recent_demons → rated_plat → gddl → 存档`），并按确认口径在 `rank_classic_candidates` 补齐无 GDDL Rating 的官方 Demon 兜底：AREDL → 有 GDDL 的 Extreme → **无 GDDL 的 Extreme（`Extreme Demon`）** → 有 GDDL 的非 Extreme → **无 GDDL 的非 Extreme（Insane→Easy）**；保留 2P、特殊关与手选规则，不伪造 GDDL Rating/Tier，缺 Tier 不进 Tier Split。
- **`*gdprofile@某人` 免空格匹配修复**（仅本地已修，未单独热补 Mac）：
  - `gdaccount/__init__.py` 为 `gdprofile` 增加 `_gdprofile_boundary` 规则，允许 `*gdprofile` 后紧跟 `mention_user` / `at` 触发，同时仍拒绝 `*gdprofileextra` / `*gdprofiles`。
- **本地导入档支持 `*gdconfig` 关卡修正**（仅本地已完成，未热补 Mac）：
  - `storage/config_store.py` 在 `ProfilePrefs` 的 `local:<owner>` 条目内扩展持久化 `corrections`（含 `excluded` / `normal` / `solo` 校验，随 `clear_local` 清理、同账号重导保留、换账号重导清空）。
  - `models/read_model.py`（`local_correction_effect` / `status` / `exclusions` / `local_completed`）、`models/profile_model.py`（`normalize_local_profile`）、`services/profile_source.py`（`fetch_local_level_detail` / `submit_local_level_correction`）、`commands/config_command.py`、`commands/profile_command.py`、`commands/b50.py` 与 `storage/state.py` 全部接入，与同步档保持一致语义（含排除自动清手选 Hardest、`2p solo/duo` 联动 B50 与搜关进度）。
  - `tests/test_gdconfig.py` 新增 `test_local_import_corrections_full_flow`，`test_gdconfig.py` + `test_gdaccount.py` + `test_gdprofile_model.py` 159 passed，改动文件 `ruff check` 通过。
- **Mod `v1.0.1` 紧急修复包已发布至 `gdaccount-server`**（兼容当前未升级的 Server `v0.11.0`）：
  - 修复 `projection.hpp` / `probe.cpp`（2.2091 主线与 2.2081 兼容分支同步）：将 `GLM_01 / GLM_03 / GLM_10 / GLM_16` 中 `id <= 0` 或 `GLM_10` 缺失 `k1` 的脏占位行改为按行跳过（对齐 Bot `save.py`，不再抛 `missing original ID` 锁死磁盘和内存双通道）。
  - 核实 `v1.0.1` 全部新 wire 字段（`platformerPBEventsV1`、`levelNamesV1`）均严格按服务端 `capabilities` 协商开关，与线上 `v0.11.0` 完全兼容；包含大存档上限调高（64 位 128 MiB / 32 位 64 MiB）。
  - 五平台合包（`windows` / `android64` / `android32` / `macos` / `ios`）已通过 `release.py build/pack/check/publish` 发布至 `gdaccount-server` 并完成公网 `/v1/mod/latest/download` 校验（`size=4839426`，`sha256=87b8245091a3fead780302bad65f6217` `bf25d4921b2b64e09487b284ea0dc0ad`）。
- **尚未完成的后续项**：见 [NEW_RATE.md](NEW_RATE.md) 历史成绩与 Collection 细则及本页下方未解决统计边界；发布顺序仍为 Server → Bot → Mod。

### 尚未解决的统计边界

12 月 27 日 InideuX 的 Classic Easy 超额 2839/2836 来自在线 user 字段 55。该接口没有逐关明细。Mac 旧导入档中 7739 个有效在线通关均缺星级，Luster 虽已通关，无法据此证明通关时为 Demon。现实现要求至少一个已通关入口保留 10⭐，否则按当前评级处理。在线聚合仍用显示分母保护，不要据差额倒推 ID 或修改玩家档案。详见 [PROFILE.md](PROFILE.md)。

## 2026-12-29 20:04–20:10 紧急热修（仅内存同步选档 & Mod 大存档上限）

排查 GD 2.2081 兼容版真机同步（`EpicMonster418`）时发现两层叠加问题（2.2091 正式版用户同样命中）：一是大存档（`> 32 MiB`）在 Mod 端 `probe.cpp` 触发 `Disk: disk size [D01]` 后持续回退为 `source="memory"` 快照，`diskKnown` 保持 `0`；二是 Bot 的 `services/remote.py::ready()` 此前硬要求 `diskKnown=True`，导致仅内存同步设备既不会在配对后自动选档，也被 `*gdprofiles` / `*gduse` 锁死为「等待首次同步」（服务端 `/v1/bot/summary`、`/v1/bot/query` 及主页模型均完整支持 `disk=None`）。

- **Bot 热修（本地工作树 + Mac 生产已直补）**：
  - `xiaozu_bot/plugins/gdaccount/services/remote.py`：`ready(device)` 放宽为认可任意已确认上传（`diskKnown`、`hasSnapshot` 或 `seq > 0`），`diskKnown` 仅继续约束 7 日活动基线；`*gdprofiles` 对 `diskKnown=False` 的可用设备标注 `（仅内存同步）` 而不阻断选档。
  - `tests/test_gdaccount.py`：调整未同步用例为 `seq=0`，新增 `test_memory_only_device_selectable_and_auto_selected`；本地 `.venv` 与 Mac 生产均已通过 `pytest tests/test_gdaccount.py -q`（62 passed），本地 `ruff check` 通过。
  - Mac 生产机备份位于 `~/bot-backups/gdaccount-ready-fix-20261229/`（含原 `remote.py`、`test_gdaccount.py`、`selection-remote.json.bak`）。注意 Mac 工作树在基线 `3f3b00a` 上有这 2 个文件的未提交热修补丁，下次全量发布执行 `git pull --ff-only` 前需先比对或清理。
- **Mac 生产选档补录**：停用 `com.xiaozu.bot` 后，为 6 名已有完整快照且未手动 `*gduse 0` 的用户原子补写入 `selection-remote.json`（`10 → 16` 条：`EpicMonster418`、`ss787850`、`gdiamondgaming`、`apinkmonstergd`、`WHTblaster`、`SpaceBin4`；未动无快照的 `InideuX`/`tigeo`/`stallia`），重启服务后 `20:09:35` 确认 QQ `EventType.READY`。
- **Mod 大存档上限调整（仅本地编译打包，未自动发线上更新）**：
  - 2.2081（`D:\Code\gdaccount-mod\build-2208`）与 2.2091 主线（`D:\Code\gdaccount-mod`）的 `src/probe.cpp` 和 `src/save_hook.cpp` 同步调高 `maxFile`（64 位 `128 MiB` / 32 位 `64 MiB`）与 `maxXML`（64 位 `512 MiB` / 32 位 `128 MiB`，主线 `codec()` 初始预分配封顶 `64 MiB` 按需倍增）。
  - 2.2081 三端（Win64 / ARM64 / ARM32）已重编并重打合包至 `D:\Code\gdaccount-mod\build-2208\out\gd-2.2081\yeshengxiaozu.gdaccount.geode`；2.2091 主线 Windows 已重编至 `D:\Code\gdaccount-mod\build\yeshengxiaozu.gdaccount.geode`。

## 上次生产部署

本地已联调，尚未上线，见 [v1.1.0 跨仓交接](V1.1.0.md) 和 [Bot 分工](TODO.md)。Bot 当前功能基线 `3f3b00a` 已推送并部署，按 ID 手选 Hardest 已能保存名称和模式，旧记录已补全。Mac 该次 GDAccount 备份为 `~/bot-backups/hardest-20261229-175756`，上一次工作树整理备份为 `~/bot-backups/main-sync-20261229-174352`。

2026-12-29，Server v0.11.0 和 Mac 正式 Bot 已部署，Mod v1.0.0 已发布。Bot 主分支已包含目录重构、Activity A1–A5、Plat 统一排行、官方 Rated Plat Demon 索引及 `*gdprogress` 二合一。线上 `*help` 与主分支统一公开 `*gdprogress`，搜关彩蛋主题随源码维护。Mac 部署前检查工作树并备份配置和玩家档案，工作树干净时用 `git pull --ff-only` 更新，重启后核对 QQ 连接和档案。

静态主页与 `*gdprogress` 二合一（单关进度卡 + 7 日进度周报）已实现；主页七日活动默认开关仍暂缓，`k146` 自动归日因无法做到完全可靠无限期搁置。关卡 71681909 的历史评级差异及活动口径定案见[主页维护记录](PROFILE.md)。

## 2026-12-29 插件目录重构（已验活并部署）

已按下方分组迁移全部 15 个模块，根目录仅保留 `__init__.py`（以及原位的 `data/`、`resources/`、`docs/`），命令、协议与既有档案格式不变。

| 目录 | 模块 |
| --- | --- |
| commands/ | `__init__`、`profile_command`、`progress_command`、`config_command`、`b50`、`pairing` |
| models/ | `__init__`、`profile_model`、`profile_activity`、`plat_ranking`、`progress_model`、`read_model` |
| render/ | `__init__`、`profile_render`、`progress_render`、`b50_render` |
| services/ | `__init__`、`remote`、`network`、`profile_source`、`save` |
| storage/ | `__init__`、`state`、`config_store` |

- 已将 7 处基于 `__file__` 的路径改为 `Path(__file__).resolve().parents[1]`，核对指向 `gdaccount/data/` 和 `gdaccount/resources/`，并用临时合成旧档验证 `AccountStore`、`Selections`、`RemoteIndex`、`PreferenceStore` 读取正常。
- 已修复 `.gitignore` 中 `models/` 误忽略 `gdaccount/models/__init__.py` 的问题（改为 `/models/`）。
- 已更新 `tests/`、`scripts/audit_gd_history.py`、`gdlevelsearch/DOMAIN.md` 与本目录文档路径，并将 `GDPROFILE_HANDOFF.md` 旧注释引用改为 `docs/PROFILE.md`。
- 已通过 174 项相关回归（含本地 Server 临时库）、241 项 `test_audit_scripts.py` + `test_gdlevelsearch_entry.py`、`ruff check .`、`audit_gd_history.py --help` 及离线 `~none` 插件加载校验（13 个 matcher）。
- 2026-12-29 15:13 已完成本地 `.env` 验活与 Mac 生产部署（备份 `~/bot-backups/gdaccount-deploy-20261229-151256`）：完成目录重构并清理 15 个旧顶层 `.py` 与 3 份旧顶层文档；保留生产 `b50_render.py`（迁入 `render/b50_render.py`）、`profile_render.py`（`min_pill` + JPEG q=93）、`gdlevelsearch/render/` 自定义主题与线上 `xiaozubot_help/commands.py`（暂不在 `*help` 公开 `*gdprogress`）；4 份玩家 JSON 校验一致，`com.xiaozu.bot` 重启后 QQ 建连正常。下次 03:00 主更新或手动 `*gdsearch_update` 将用新版 `platbatch.py` 刷新生产 `plat_combined.json`。

## 2026-12-29 已部署增量

逐文件比对后只替换 gdaccount 下的 __init__.py、config_command.py、profile_source.py、save.py。旧文件保存在 `~/bot-backups/gdaccount-p5-20261229-020319`。重启后插件加载、QQ 连接正常，4 份顶层 JSON 校验一致。保留生产主题、渲染和环境配置。

- **先 Server 后 Bot。** 撤销排除时需还原原生通关前的普通 PB，含 0。自动生成的 restore:0 等命令依赖新 Server 同时处理 excluded=false 和 normal=0，必要时先撤销 Solo。普通 restore 仍清除修正。详见 [配置规则](PROFILE_SETTINGS.md)。
- 修正遇 409 重新读取一次单关，不自动重试写入。B50 发送前复核选档及版本，失败提示“错误：用户在中途修改了档案”。存档解析优先兼容异常文本，账号 ID 损坏时拒绝误认游客。
- 本轮 Windows 相关测试 142 项通过，包含本地 Server 临时库。在 Bot 根目录用 PowerShell 复跑。

~~~powershell
$env:GD_TEST_SERVER_ROOT='D:\Code\gdaccount-server'
.venv/Scripts/python.exe -B -m pytest -p no:cacheprovider -q tests/test_gdconfig.py tests/test_gdb50.py tests/test_gdaccount.py tests/test_gdaccount_model.py tests/test_gdprofile_model.py --tb=short
~~~

## 扩展回归

在 Bot 根目录运行。跨仓项需要本地 Server 及测试依赖。

```powershell
$env:GD_TEST_SERVER_ROOT='D:/Code/gdaccount-server'
.\.venv\Scripts\python.exe -m pytest tests/test_gdconfig.py tests/test_gdprofile_model.py tests/test_gdaccount.py tests/test_gdaccount_model.py tests/test_gdb50.py tests/test_gddl_store_update.py tests/test_help.py -q
.\.venv\Scripts\ruff.exe check .
```

## 生产与回滚索引

Mac 目录 `~/xiaozu-bot`，用户服务 `com.xiaozu.bot`。最新备份见上方部署记录。旧备份仅用于追溯，恢复前核对后续修改，保留真实档案和选档。

- 2026-12-28 配置上线备份在 `~/bot-backups/gdconfig-20261228-214219`。
- 2026-12-27 主页和外观修复在 `~/gdprofile-rollout.h2x7kod7/` 及其 `avatar/` 下。按 `check/manifest.json`、`before.json` 和 `original/` 区分新增与替换文件。
