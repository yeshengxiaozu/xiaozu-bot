# GD 个人档案 · 架构与跨仓字段对照

[命令说明](../README.md) · [配置与修正](PROFILE_SETTINGS.md) · [主页与活动规则](PROFILE.md) · [进度卡与周报](PROGRESS.md) · [功能 TODO](TODO.md)

字段核对基线为主线 Mod `v1.3.1` 与 Server `v0.13.5`（SQLite 013）。Mod 通道与兼容版本见 `gdaccount-mod` 仓库 `docs/HANDOFF.md`，线上版本以 `gdaccount-server` 仓库 `docs/PROGRESS.md` 为准。

## 模块结构

| 目录 | 模块 | 职责 |
| --- | --- | --- |
| `commands/` | `profile_command`、`progress_command`、`config_command`、`b50`、`pairing` | 命令处理、会话选择与发送 |
| `models/` | `profile_model`、`profile_activity`、`plat_ranking`、`progress_model`、`read_model` | 纯离线归一化、分类、排序与视图模型 |
| `render/` | `profile_render`、`progress_render`、`b50_render` | Pillow 出图（不依赖 HTMLKit / Fontconfig；macOS 字体回退含 `STHeiti Medium`） |
| `services/` | `remote`、`network`、`profile_source`、`save` | 同步服务客户端、查询缓存与 `CCGameManager.dat` 解析 |
| `storage/` | `state`、`config_store` | 按用户分片导入档与按环境拆分展示偏好/本地修正 |

## Mod → Server → Bot 字段覆盖核对

核对范围：`gdaccount-mod`（`live_capture.hpp` / `probe.cpp` / `projection.hpp` / `observe.cpp`）、`gdaccount-server`（`protocol.py` / `storage.py` / `queries.py` / `progress.py`）及 Bot（`read_model.py` / `profile_model.py` / `progress_model.py` / `save.py`）。

| 字段 / 来源 | Mod（XML / 内存直采） | Server | Bot 消费情况 | 状态 |
| --- | --- | --- | --- | --- |
| `GJA_003` / `binaryVersion` | 均采集 | 校验并存储（配对/归档） | 鉴权与身份隔离 | 已覆盖 |
| `GS_value` 统计（11 项） | 均采集 | 全量存 `display.stats` | 展示 6 项：`stars` / `moons` / `demons` / `secret_coins` / `user_coins` / `diamonds` | 已覆盖（`jumps` / `attempts` / `*_completed` 暂不展示） |
| `icons` 外观（17 项） | 均采集 | 全量存 `display.icons` | 经 `icons.FORMS` 渲染 9 种载具 + `color`/`color2`/`color3`/`glow`（兼容旧别名 `color1`/`glowColor`） | 已覆盖（`streak` / `death_effect` 等暂不渲染） |
| `k1` / `k74` / `GLM_*` | 均采集 | 映射 `namespace`/`id`/`source`/`slot` | 全链路消费，官方关统一走 `gdlevelsearch/api/official_levels.py` | 已覆盖 |
| `k2`（`levelName`） | 均采集 | 存 `level_names`，在 `query`/`changes`/`level` 返回 | `read_model.py` / `profile_model.py` / `progress_model.py` | 已覆盖 |
| `k18`（`attempts`）/ `k19`（`normal`） | 均采集 | `history` / `live` / `bot/level` | 全链路消费 | 已覆盖 |
| `k23`（`length`）/ `k26`（`stars`） | 均采集 | `history` / `live` / `bot/level` | `profile_model.py` / `progress_model.py` | 已覆盖 |
| `k88`（PB 增量串） | 均采集 | `live` / `disk` | `read_model.py` → `progress_model.py` | 已覆盖 |
| `collectedCoins`（`GS_3`/`GS_4`/`GS_8`/`GS_value`） | 均采集 | `live` / `disk` 及 `bot/level` | `*gdsearch` 与 `*gdprogress` | 已覆盖 |
| `unresolvedSlots` | 均采集 | 随快照存储并返回 | `read_model.py` / `profile_model.py`（核验标记） | 已覆盖 |
| `pbEvents` / `achievedAt` / `completedAt` / `completionRef` / `completionEvidence` | `observe.cpp` 实时钩子 | `/v1/bot/progress` 的 `events`/`sources`/`completions` | `progress_command.py` 查 `events` 与 `completions` | 已覆盖 |
| `historicalWinFacts`（`k133..k146`） | 协商 `historicalWinFactsV1` 后仅采集磁盘快照的有效完成行，含 `partial=true`；超限时优先移除整组摘要 | `historical.py` | 有意不接入（历史推定报告已放弃） | 有意排除 |
| `k20`（`practice`） | 未采集 | 协议保留字段 | 仅本地 `save.py` 读取，UI 不展示练习 PB | 已知差异 |
| `k25` / `k76`（demon 标记/子难度） | 忽略/未采集 | 协议无此字段 | 仅本地 `save.py` 读取作线上分类缺失兜底 | 已知差异 |

## 待评估（未实施）

- **周报是否预检**：无参 `*gdprogress` 目前直接请求 `activity`。若出现重型读竞争，先核对未满 8 天的请求占比、耗时和 503 记录，再比较 `summary` 预检节省的重型读取与已达门槛用户多一次请求的成本。保留未建基线、剩余等待时间及满 192 小时的边界行为。
- **兼容字段清理**：后续调整读模型或设备就绪判断时，再检查旧响应、缓存与测试对 `manualHardest`、`hasSnapshot` 的依赖。确认可删后再清理，回归本地手选、仅内存同步及跨仓契约。

## 回归与部署要点

- **本地与跨仓回归**（跨仓合约用例需本机检出 `gdaccount-server`）：
  ```powershell
  $env:GD_TEST_SERVER_ROOT='<path-to-gdaccount-server>'
  python -m pytest tests/test_gdconfig.py tests/test_gdprofile_model.py tests/test_gdaccount.py tests/test_gdaccount_model.py tests/test_gdb50.py tests/test_gdprogress.py tests/test_help.py -q
  ruff check .
  ```
- **仅内存同步设备**：`services/remote.py::ready()` 认可任意已确认上传（`diskKnown` 或 `seq > 0`，另兼容 `hasSnapshot`，当前 Server 的 `devices` 不下发该键），避免大存档回退内存同步时被锁死在「等待首次同步」；`diskKnown` 仅约束 7 日活动基线。
- **发布顺序与生产更新**：涉及协议变更时先部署 Server，再更新 Bot，最后发布 Mod。部署生产前先备份 `gdaccount/data/` 运行时文件并检查工作树是否干净，更新重启后核对 QQ `READY` 与用户选档完整性。
