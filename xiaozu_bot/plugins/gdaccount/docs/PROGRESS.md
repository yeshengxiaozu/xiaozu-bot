# GD 进度卡片与周报（`*gdprogress`）

[命令说明](../README.md) · [Bot 维护交接](HANDOFF.md) · [主页数据与展示规则](PROFILE.md) · [配置与修正](PROFILE_SETTINGS.md) · [功能 TODO](TODO.md)

## 定位与命令入口

`*gdprogress` 为二合一进度查询命令，私聊或群聊均可使用，默认仅作用于**本人当前选中的档案**（不跨人查询未公开攻坚进度）。入口注册在 [__init__.py](../__init__.py)，交互逻辑在 [progress_command.py](../commands/progress_command.py)，纯离线视图模型在 [progress_model.py](../models/progress_model.py)，Pillow 出图在 [progress_render.py](../render/progress_render.py)。

| 用法 | 适用档案 | 行为 |
| --- | --- | --- |
| `*gdprogress <关卡名或ID>` | 本地导入档 + 同步档 | 生成单关进度卡（封面、社区定位、官方统一难度脸与星月图、已收硬币、Normal PB、总 Attempts、`k88`/实时事件破纪录曲线、Full Fluke 专属面板、多来源明细） |
| `*gdprogress`（无参数） | 同步档（满 8 天基线） | 生成本人近 7 日进度周报（7 日宏观增量、严格 `play_report` 近期通关清单、Top 4 攻坚与破 PB 突破） |
| `*gdprogress help` / `帮助` | 全部 | 显示简明用法与示例 |

- **并发与切档保护**：共用 2 槽并发信号量；所有存档读取、网络请求与 Pillow 绘图均在 `asyncio.to_thread` 中执行；出图后复核选档与 `selection_version`，中途切档取消发送。
- **重名选择器**：`*gdprogress <关卡>` 复用 `*gdconfig` 的全关卡匹配规则（支持 `ID`、`official:N`、`online:N`、精确/模糊关名，包含已排除与仅进度关卡）。唯一命中直接出图；多项匹配时按 `(owner, session_id)` 开启 60 秒编号选择会话（回复 `1–N` 出图，`0` 取消），选择器注册为 `priority=1, block=False` 不吞群聊。

## 单关进度卡规则（`*gdprogress <关卡>`）

1. **只看 Normal PB，不展示 Practice PB**：
   - Normal PB 直接取归一化后的有效修正值（见 [PROFILE.md](PROFILE.md) Activity A1）：已排除且无 `normal` 修正、原值 100 时保持未知（不画进度条）；下调 PB 后展示修正值，绝不穿透原始 100%。
   - **Plat 进度条口径（Activity A5）**：仅 `1 <= normal_pb <= 99`（Mod v1.0.1+ 协商 `platformerPBEventsV1` 后支持采集，真实样本待观察）与 Classic 一样画进度条；`None`、`0` 与 `100` 均隐藏进度条（`100` 退回原本 Plat 已通关语义，以状态条呈现）。
2. **破纪录曲线（`k88` + 实时 `pb_events`）与 Full Fluke**：
   - 本地导入（`save.py` 的 `progress_deltas`）与同步档（`read_model.py` 的 `k88`）统一归一化至 `NormalizedSource.progress_deltas`；同步档同时查询 `/v1/bot/progress` 的 `events` 与 `completions` 补齐达成日期与实录节点，不在图上展示 `k88 Save History` / `Live PB Events` 等内部来源文案。
   - 累加还原每次破纪录节点并按间距智能选标（首尾优先、大跃升优先、最小间距 56 px、最多 10 个标签，取消 X 轴刻字）；若关卡已排除或存在 `normal` 下调修正，里程碑严格按有效 PB 上限截断（已排除且 PB 为空时整块隐藏），绝不通过 `k88` 泄露原 100%。
   - Classic 单关 `0% -> 100%`（Full Fluke）改用独立的暖金渐变横幅面板（`FLUKE_H = 176`，与折线面板互斥）：左侧为纯净无射线/无光晕星星图标与 `FULL FLUKE` 标题（含尝试次数副标题），右侧为 2 倍超采样的 `0% -> 100%` 迷你贝塞尔曲线。Plat 不启用 Full Fluke 特效。
   - 优先使用原生 `k88`。回退到实时事件时，保留已知的起始 PB。例如首条事件为 75% → 100% 时，曲线从 75% 开始，增量为 25 个百分点。只有明确记录 `before=0`、`after=100` 的单步通关才可由事件判定为 Full Fluke，起点缺失或无效时不判定。
   - 无 `k88`/事件记录或 Plat 仅含 0/100 节点时，自动折叠折线面板。
3. **官方关映射、硬币与多来源自动折叠**：
   - 官方主线 `1–22` 与 The Tower `5001–5004` 统一走 `gdlevelsearch/api/official_levels.py` 与 `thumbnail.py::fetch_level_thumbnail(namespace, level_id)`，徽章使用真实难度脸与星/月 PNG（避免 macOS 字体缺字豆腐块）。
   - 单关已收硬币读取本地导入或同步档 `collectedCoins`（Server `98837e2` 已在 `/v1/bot/level` 暴露）。
   - 单来源直接展示精确总 Attempts；多来源不盲加（对齐 Activity A2），取最大单来源并标 `≥` 下界。
   - **Entry Sources 自动折叠**：只有 `Normal` 一条入口时整块隐藏；仅在实际存在多个来源（如 Normal + Daily / Weekly / Gauntlet / Event）或仅有非 Normal 来源时展开，且只渲染有数据的来源（不画空 `--` 占位格）。
4. **社区定位标签**：
   - Classic 走 AREDL MainList + GDDL Tier（或官方难度 / Unrated / Official）；Plat 走 [plat_ranking.py](../models/plat_ranking.py) 统一口径与 `catalog.plat_rank()`（遵守 2P 白名单与 Solo 声明，绝不跨方式借排名，绝不伪造 Tier）。

## 近 7 日进度周报规则（无参 `*gdprogress`）

1. **8 天基线门槛与降级提示**：
   - 复用 `profile_activity.evaluate_history_gate`（满 192 小时 `historyAvailableAt -> asOf`、窗口限定 `rolling168h`）。
   - 本地导入档提示仅同步档支持周报，并引导使用 `*gdprogress <关卡>`；同步档未满 8 天时按 `remaining_seconds` 提示剩余等待天数/小时；无内容时区分 `confirmed_zero` / `confirmed_empty` 与 `insufficient_evidence`（Activity A4）。
2. **三块正文面板（缺项自动省略）**：
   - **7-Day Gains**：读取 `activity.macro.fields`（星 / 月 / Demon / 钻石 / 两类金币），遇 `membership_changed` / `straddles_start` / `missing_base` 优先取 `insideDelta` 并标 `≥`。
   - **Recent Clears**：严格取 `evidence == "play_report"`，按原关去重并排除 `excluded`，按 Demon 优先 + `firstObserved` 倒序展示前 6 关（附 UTC+8 `MM-DD` 日期与真实社区定位），总数大于 6 时在副标题标明总通关数。
   - **Focus & PB Breakthroughs**：复用 `profile_activity.compute_focus(..., max_cards=4)`（继承全部 Activity A1–A5 规则：排除保留活动但走有效 PB、多来源取最大单源并标 `≥`、部分覆盖不放宽 20% 筛子、Plat 仅 1–99 画条，且全程不展示虚假 `%`），有 7 日 PB 提升时附 `PB before% -> best%` 胶囊。
3. **不包含按日柱图**：`k146` 自动归日因无法做到完全可靠已**无限期搁置**，周报不画按日活跃柱图。

## 视觉规范

[progress_render.py](../render/progress_render.py) 单关卡片宽 `SINGLE_WIDTH = 1100` px，封面固定 `522×294`（缺封面回退柔和垂直渐变与难度脸图标），进度条通过独立 RGBA 层叠加高光并经圆角遮罩裁切后描边，副文案与胶囊（`Synced`、未通关 `7d`）采用柔和莓果深色 `SUB_INK`（无粗描边）；周报 `render_weekly` 保持独立排版。

## 回归入口

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_gdprogress.py tests/test_gdprofile_model.py tests/test_help.py -q
.\.venv\Scripts\ruff.exe check .
```
