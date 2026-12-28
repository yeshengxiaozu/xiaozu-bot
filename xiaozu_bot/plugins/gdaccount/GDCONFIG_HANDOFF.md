# gdconfig 分步实施交接 · 2026-12-28

本文对应 [PROFILE_SETTINGS.md](PROFILE_SETTINGS.md) 与 [BOT_CORRECTIONS.md](file:///D:/Code/gdaccount-server/docs/BOT_CORRECTIONS.md) 的 5 步落地计划。**当前已完成 Step 1 + Step 2 + 本地导入金币解析，可独立部署生产；Step 3–5 尚未开工。**

## 已完成与可部署范围

### 1. Step 1 · GDDL 2P 完整快照与 2P 判据定锚

- [gddl_fields.py](../gdlevelsearch/api/gddl_fields.py)：新增 `normalize_two_player_api_row`（在线抓取严格校验 `mode="two_player"`）与 `normalize_two_player_snapshot_row`（读盘拒绝显式 solo 行）；主表 `normalize_snapshot_row` 行为不变，不破坏下游外部项目读取 `gddl_levels.json`。
- [gddl_store.py](../gdlevelsearch/api/gddl_store.py)：抽出共享的分页扫描 `_scan_snapshot_pages` 与发布管线 `_publish_snapshot`（含失败页旧数据按 ID 合并、50% 缩水门禁、`partialRuns` 计数）；`fetch_two_player_levels` / `refresh_two_player_ids` 复用该管线向 `data/gddl_two_player_ids.json` 同时写入完整 `levels` 与向后兼容的 `levelIds`；`reload_two_player_ids` 兼容旧版仅含 `levelIds` 文件；内存新增 `two_player_levels`、`two_player_by_id` 与 `get_two_player_by_id(level_id)`。
- [DOMAIN.md](../gdlevelsearch/DOMAIN.md) & [PROFILE_SETTINGS.md](PROFILE_SETTINGS.md)：已焊死 **Plat 2P 仅以 `PLAT_TWO_PLAYER_IDS` 手写白名单为准**（禁止采信 `AREPL` 的 `two_player` 异常标记如 `127617498 YOU`、GDDL 2P 快照或 `plat_combined.json` 派生名），并明确 `Ambidexter`（`114697399`）默认 Duo 下特判使用 `Ambidexter (2P)` 的 `5 - TOUGH`。

### 2. Step 2 · 展示偏好闭环（零 Server 写入，独立可发）

- [config_store.py](config_store.py)：独立 `PluginState`（`ProfilePrefs`，按 `GD_PROFILE_URL` 区分 `profile_prefs.json` / `profile_prefs-remote.json`）。同步档按 `profile:<profile_id>` 持久化（综合/单设备共享、切设备与重启及他人查询一致）；本地导入档按 `local:<owner>` 独立存储。
- [state.py](state.py)：`AccountStore.delete` 以及 `AccountStore.replace` 替换不同玩家存档（`same_local_player` 判定）时自动清理对应本地展示偏好，避免跨玩家继承。
- [profile_model.py](profile_model.py) / [profile_source.py](profile_source.py) / [profile_command.py](profile_command.py)：
  - 新增 `DisplayPreferences(mode, classic_hardest, plat_hardest)`；`build_profile_model` 仅读取 Bot 本地偏好，**不再导入或回退到远端 `manualHardest`**。
  - `mode` 支持 `auto / classic / plat / both`，显式单侧优先于手选展开；`both` 忽略比例门槛但无候选侧不画空榜；指定单侧无成绩复用 `No ranked clears yet` 空状态；Demon Split / Non-Demon Split / GDDL Tier Split / Collection 不受 `mode` 影响。
  - 仅在确认手选关位于 `excluded` 时通过 `clear_hardest_if_matches` 清理本地对应手选，网络失败或数据暂缺时保留设置。
  - `profile_source` 的 `requester` 默认参数改为 `None` 动态解析 `service_request`，方便离线单测注入。
- [config_command.py](config_command.py) / [\_\_init\_\_.py](__init__.py) / [commands.py](../xiaozubot_help/commands.py)：
  - 新增私聊命令 `*gdconfig`、`*gdconfig help`、`*gdconfig mode <auto|classic|plat|both>`、`*gdconfig hardest <关卡ID或关卡名>`、`*gdconfig hardest <classic|plat> auto`。
  - ID 或唯一精确名直接设置；重名或非精确匹配进入 120s 编号选择会话（展示关名、作者（如有）、ID、模式，`0` 取消，切档/超时失效，写入前复核有效通关状态）。
  - `prepare_command` 统一关闭旧的导入与配置会话；已录入 `*help` 与 `__plugin_meta__`。

### 3. 本地导入金币解析

- [save.py](save.py)：`_SELECTED_SECTIONS` 新增 `GS_3`（unverified user coins）、`GS_4`（verified user coins）与 `GS_8`（official secret coins `unique_<level>_<1..3>`），按来源与关卡汇总去重后的金币槽位，写入每关及每来源的 `coins`（0–3）与 `verified_coins`（0–3）。

### 本次部署文件清单（Mac 白名单替换参考）

新增文件：
- `xiaozu_bot/plugins/gdaccount/config_store.py`
- `xiaozu_bot/plugins/gdaccount/config_command.py`
- `xiaozu_bot/plugins/gdaccount/GDCONFIG_HANDOFF.md`
- `xiaozu_bot/plugins/gdaccount/PROFILE_SETTINGS.md`

修改文件（仅列 Step 1/2 + 金币导入涉及的核心代码与文档，部署前请对照 `git status` 核验原有未提交改动）：
- `xiaozu_bot/plugins/gdlevelsearch/api/gddl_fields.py`
- `xiaozu_bot/plugins/gdlevelsearch/api/gddl_store.py`
- `xiaozu_bot/plugins/gdlevelsearch/DOMAIN.md`
- `xiaozu_bot/plugins/gdaccount/profile_model.py`
- `xiaozu_bot/plugins/gdaccount/profile_source.py`
- `xiaozu_bot/plugins/gdaccount/profile_command.py`
- `xiaozu_bot/plugins/gdaccount/state.py`
- `xiaozu_bot/plugins/gdaccount/save.py`
- `xiaozu_bot/plugins/gdaccount/__init__.py`
- `xiaozu_bot/plugins/xiaozubot_help/commands.py`

> 部署后如想立刻拿到 GDDL 完整 2P 评分，可在私聊用超级用户触发一次 `*gdsearch_gddl_update`（或在次日 07:00 自动刷新）；刷新前旧版仅含 `levelIds` 的 `gddl_two_player_ids.json` 仍可正常加载。

---

## 待续实施清单（Step 3 – Step 5）

接手时直接从 **Step 3** 开始，无需重做 Step 1/2：

### Step 3 · 档案修正读模型与缓存一致性（Server v0.10.0 读侧底座）

- [read_model.py](read_model.py)：
  - `from_query` 接入 `corrections`（缺字段按 `{}`）：先按原规则汇总来源，再应用修正；有效通关严格看 `completed - excluded`；未有效通关时优先用非 `None` 的 `correction.normal`（**`0` 是有效值，禁 truthy 判断**），否则已排除且原 Normal=100 显示 `None`（未知）、原 `<100` 保留原值；Practice 独立取非 `None` 修正或原始峰值；保留 `history/current/disk/attempts` 不改写；提取有效 `solo` 原关键集合。
  - `apply_changes`：游标变化后整体替换 `corrections`（含 `{}`）和 `excluded`，按增量布尔映射合并 `completed`；游标未变且无映射时保留缓存。
  - 新增 `service_completed(view, expected_profile) -> tuple[frozenset[int], frozenset[str]]` 解析 `bot/completed` 的 `solo` 原关键数组（保留原 `service_exclusions` 签名供推关兼容）。
- [profile_source.py](profile_source.py)：
  - 新增 `CorrectionConflictError(code, detail)`（`correct` 的 409：`not_completed` / `exclude_first` / `normal_unknown` / `practice_unknown` / `normal_not_lower` / `practice_not_lower`）与 `CorrectionValidationError`（422），**严格区分** `changes` 的 409（`FullRefreshRequiredError`），禁止 `correct` 触发游标全量重试。
  - 封装 `fetch_level_detail`（`/v1/bot/level`）与 `submit_level_correction`（`/v1/bot/correct`，禁止空补丁）。
  - `QueryViewCache` 按 `(env, owner, profile_id)` 增加 `generation` 代际号，`evict` 在 `key_lock` 下递增代际并清理 RAM+磁盘，`put` 校验代际阻止旧并发请求回填。
- [profile_model.py](profile_model.py) & [profile_command.py](profile_command.py)：
  - `NormalizedAccountInput` 增加 `solo_levels: frozenset[str]`。
  - 当档案存在 `excluded` 时，`_needs_online_demon_modes` / `_needs_online_non_demon` 禁止用 Boomlings 线上汇总覆写 Split，防止排除项被线上汇总补回。

### Step 4 · 2P Duo/Solo 全链路展示与 B50

- [profile_model.py](profile_model.py)：
  - `CatalogSnapshot` 加载 `gddl_two_player`（来自 `gddl_store.two_player_by_id`）与 `plat_two_player_overrides`（特判 `114697399 Ambidexter (2P)`，兜底 `5 - TOUGH`）；清理 `has_two_player` 令 Classic 不再混入 `arepl.two_player` / `plat (2P)`，Plat 仅查 `plat_two_player_ids`。
  - 替换 `rank_classic_candidates`、`rank_plat_candidates`、`_manual_hardest_entry` 与 GDDL Tier Split 的 2P 统一跳过逻辑：按 `original_key in account.solo_levels` 区分 Solo 与默认 Duo，分别取对应排名和难度，同一原关只计一次，缺对应数据可标通关方式，不借另一版本排序或补难度。
- [b50.py](b50.py) / [b50_render.py](b50_render.py) / [profile_render.py](profile_render.py)：
  - `b50.profile` 改调 `service_completed` 透传 `solo` 原关键集合（本地档传空集合）；`b50.select` 替换统一跳过逻辑，按 Solo/Duo 分别查 `aredl_solo`/`aredl_two_player` 与 `gddl_store` Solo/2P 快照；渲染层标出 Solo / 2P（普通关绝不显示 Duo）。

### Step 5 · `*gdconfig` 档案修正写入与合成档案验收

- [config_command.py](config_command.py)：扩展 `level`、`completed <exclude|restore>`、`normal <0-99|clear>`、`practice <0-99|clear>`、`2p <solo|duo>` 五个子命令。
  - 仅本人当前同步档案，旧本地导入档直接提示不可用且零远端请求。
  - 全档搜关（含已排除、仅进度），支持 ID / 完整原键 / 多词关卡名，区分 `official:1` 与 `online:1`。
  - 二次确认状态机绑定会话、本人、档案、`selection_version`、关卡原键与具体补丁；有效通关下调 Normal 预览连带影响并一次性提交 `{"excluded":true,"normal":N}`；成功后清缓存、同步清命中手选、回读 `bot/level`（切档不向新档回显，回读失败提示待核实不重复写入）；与 `pair_reply`（同样监听“确认”）做好私聊消息互斥。
- 同步更新 [commands.py](../xiaozubot_help/commands.py) 帮助，按 [PROFILE_SETTINGS.md](PROFILE_SETTINGS.md) 补齐「档案修正验收 1–4」全部离线合成档案单测（禁止对真实玩家写入测试）。

## 当前回归入口

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_gdconfig.py tests/test_gdprofile_model.py tests/test_gdaccount.py tests/test_gdaccount_model.py tests/test_gdb50.py tests/test_gddl_store_update.py tests/test_help.py -q
.\.venv\Scripts\ruff.exe check .
```
