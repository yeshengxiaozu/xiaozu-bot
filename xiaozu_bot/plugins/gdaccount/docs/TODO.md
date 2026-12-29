# GD 个人档案 · 功能与验收 TODO

[命令说明](../README.md) · [维护交接](HANDOFF.md) · [主页与活动规则](PROFILE.md) · [进度卡与周报](PROGRESS.md) · [配置与修正](PROFILE_SETTINGS.md)

## 当前分工 · 2026-12-29

按可独立验收的事项计，剩 5 项，其中 1 项可选。范围为 GDAccount，未把已完成的部署和无限期搁置项计入。

| 顺序 | 事项 | 负责人和下一步 |
| --- | --- | --- |
| 1 | v1.0.1 Plat PB | Mod 工作区真机取证，Server 核对回执，Bot 验证进度卡。已有本地实现，避免重复开发 |
| 2 | [v1.1.0 档案关名搜索](V1.1.0.md) | 三仓已在本地实现并联调，待真机验收及独立发布 |
| 并行 | Collection 超额 | 已实现有依据的历史保留，在线字段 55 超额仍待查。见 [近期评级](NEW_RATE.md) |
| 并行 | 主页 Activity 开放 | Bot 抽样检查证据与布局，Server 协助核对采样，独立决定开关 |
| 可选 | 查询他人进度 | 先决定公开范围和授权方式，默认仅本人 |

## 1. `*gdprogress`（二合一：单关进度卡 + 近期动态周报，已实现）

### Phase 1 · 单关进度卡（`*gdprogress <关卡名/ID>`）

- [x] **命令入口与目标解析**：私聊与群聊可用，作用于本人当前档案；复用 `*gdconfig level` 的关卡匹配与重名选择器（60 秒超时、`priority=1, block=False`，区分 `official:1` 与 `online:1`，兼容本地导入档与同步档）。
- [x] **基础卡片信息**：封面、关名、作者、社区定位（Classic 走 AREDL / GDDL Tier，Plat 走统一排行快照 / 官方难度，保留 2P / Solo 标记）。
- [x] **核心进度与修正对齐**：
  - [x] Normal PB 进度条 / 通关状态（遵循 A1 有效修正口径，不穿透被排除的原始 100%；Plat 遵循 A5 仅 `1–99%` 画条、`0/100` 退回原语义；**不展示 Practice PB**）。
  - [x] 总 Attempts（单源取精确值，多源取最大单源下界 `≥`，不盲加）。
  - [x] **多来源自动折叠**：只有 `Normal` 一条入口时整块隐藏；仅在实际存在多个来源（或非 Normal 来源）时展开，且只展示有数据的来源。
- [x] **`k88` New Best 破纪录阶梯曲线**：本地导入（`progress_deltas`）与同步档（`k88`）统一解析入 `NormalizedSource.progress_deltas`，累加还原每次破 PB 节点并绘制折线/里程碑；已排除或下调 PB 的关卡严格按有效 PB 截断/隐藏，不泄露原始 100%。
- [x] **出图与视觉**：新建 [progress_render.py](../render/progress_render.py)，复用粉白卡片基底，副文案采用柔和莓果深色（`#6e475d` / `#91627b`）且关闭粗描边；缺封面优雅回退难度图标。

### Phase 2 · 近期进度周报（无参 `*gdprogress`）

- [x] **宏观 7 日增量**：读取 `/v1/bot/activity` 的 `macro`（星 / 月 / Demon / 钻石 / 两类金币，遵守 `membership_changed` / `straddles_start` 保护规则）。
- [x] **近期通关清单**：列出 7 日内严格 `play_report` 新增通关的具体关名、难度、排名与 UTC+8 日期（去重并排除 `excluded`，展示前 6 关并标注总数）。
- [x] **近期攻坚与破 PB 列表**：复用 A1–A5 口径展示 Top 4 攻坚关与 `PB before% -> best%` 突破标签（不画虚假 `%`，四态覆盖诚实降级）。
- [x] **8 天门槛与未同步降级**：本地导入档与未满 192 小时同步档给出清晰提示（附剩余等待时间），不伪造历史。
- [ ] **可选扩展**：群聊是否放开 `@用户 / QQ / GD名` 查他人进度（当前默认仅查本人）。

---

## 2. 其他待推进项（按依赖排序）

### 近期可执行（本地 / 发布）

- [x] **本地 `.env` 验活**：已通过 `python bot.py` 实测插件加载、调度与测试号 QQ 建连正常。
- [x] **生产机（Mac）部署同步**：2026-12-29 15:13 已备份至 `~/bot-backups/gdaccount-deploy-20261229-151256` 并完成目录重构、A1–A5、Plat 排行重构、`platbatch` 与 `*gdprogress`（后续已加入线上 `*help`）部署，4 份玩家 JSON 一致、`com.xiaozu.bot` 重启正常。
- [x] **生产 Plat 缓存核对**：2026-12-29 只读检查 Mac 16:21 的 `plat_combined.json` 及 `rated_plat.json`。Easy 到 Extreme 官方数量 278/183/168/177/212，共 1018；按 ID 匹配社区普通主条目 136/109/137/161/210，其中有普通 Tier 124/109/137/161/209。此处未合并 AREPL。Maethrillian 和 Third Axis 主条目为 Pemon #517、#516，Mountain Roof 和 Zafield 只有 Deathless 派生条目，普通榜回退官方 Easy。与 `tests/test_gdprofile_model.py` 四关用例一致。
- [x] **按 ID 手选关名及模式**：`3f3b00a` 已部署，补齐两条 The Nightmare。按名检索档案见 [v1.1.0](V1.1.0.md)。

### 待外部条件 / 取证 / 跨仓定稿

- [ ] **Activity 正式开放（`*gdprofile` 开关）**：Server 部署记录已到 v0.11.0 / SQLite 010。抽样观察真实采样缺口分布 → 校准非魔 `> 25`、攻坚 `>= 100 Att / >= 20%` 等阈值 → 开启 `include_activity` / `show_activity`。
- [ ] **Collection 超额与 `71681909` 历史改评级**：本地逐关保留规则见 [近期评级](NEW_RATE.md)。在线字段 55 仍缺逐关证据，保留展示分母保护。后续按同一时点的脱敏快照复核，不能从总数反推具体多计的关卡。
- [ ] **Mod v1.0.1 Plat 非 0 非 100 进度联调**：Bot 侧 A5 与 `*gdprogress`（`1–99%` 画条、`0/100` 隐藏）均已提前就位，待 Mod v1.0.1 采集上线后实测 autoscroller 关卡。

### 已搁置

- **~~`k146` 自动归日~~**：因无法做到完全可靠，已**无限期搁置**；`*gdprogress` 周报不包含按日活跃柱图。
