# GD 个人主页 · 数据与展示规则

[Bot 维护交接](HANDOFF.md) · [配置与修正](PROFILE_SETTINGS.md)

静态主页已上线，七日活动暂未启用。下文保留活动复现案例与布局参数，便于对照模型和测试。

## 命令与数据流

1. [__init__.py](../__init__.py) 注册 `*gdprofile`。私聊或群聊默认查本人，也支持用 GD 用户名、QQ 号或 @用户 查询指定玩家。区分 `*gdprofile help` 和管理命令 `*gdprofiles`。群图会公开昵称、外观及成绩。
2. [profile_command.py](../commands/profile_command.py) 以适配器、Bot 和用户生成的 owner 读取选档，最多并发生成两张。同步档走 [profile_source.py](../services/profile_source.py) 的 `POST /v1/bot/query`，无远端选择时读本地导入档。同步档异常不替换成其他账号。封面和线上外观并发获取，绘图后再核对选档，同档切设备用 summary 校验，变化时丢弃结果。发送走适配器兼容层。
3. [read_model.py](../models/read_model.py) 和 [profile_model.py](../models/profile_model.py) 归一化、分类、排序，输出 ProfileViewModel。同步档使用 `QueryViewCache`，在内存和 `data/query_cache/` 中缓存查询视图。增量路径遇 409、游标或设备不匹配回全量。若请求活动且两端 cursor 不同，最多补读一次 query，仍不一致只保留静态结果。
4. [profile_render.py](../render/profile_render.py) 用 Pillow 输出宽 1440 的动态高度 PNG。单栏或双栏 Top、Demon 和非魔分档、GDDL Tier 对数条、Collection 按数据折叠。缺封面时保留关名。星星资源已随代码入库。早期 `docs/gdprofile/` 设计样图已内化并移除。合成预览留在 `temp/gdprofile-static/`、`temp/gdprofile-activity/`、`temp/gdprofile-acceptance/`，这些目录不随仓库分发。

### 容易误改的口径

- **外观优先使用档案数据**。`read_model.normalize_icons` 统一兼容 Mod/Server 键名（`color`/`color3`）与旧别名（`color1`/`glowColor`），不再强制覆盖完整存档外观；仅在档案外观缺失或不完整时回退到 GD 公开资料（游客、查不到、错配或超时仍隐藏载具行）。昵称、统计和通关仍读选中档案。
- 综合档宏观累计取逐项最大值，单设备切换统计、外观和该设备的关卡名，仍沿用档案的通关判定。Top、Collection 和 GDDL Tier Split 按 `(namespace, 原关 ID)` 去重并应用排除，保留仅通过特殊入口完成的原关。Collection 的完整度也按这批原关计算。
- Demon Split 优先复用主页已有的在线查询。账号 ID 一致（档案无 ID 时核对昵称）、Demon 总数一致、没有排除项且字段 55 有效时，采用公开五档及 Weekly、Gauntlet。字段合计可能低于账号总数，不以 Tier 或收藏数作为下限。在线五档与本地不同则隐藏本地分档增量。
- 本地五档只统计已通关的普通入口，另将已通关的 Clubstep、Theory of Everything 2、Deadlocked 各计入 Classic Easy 一次。Weekly 按期、Gauntlet 按入口单列，Daily 和 Event 不强行补入五档。特殊入口在公开资料中的归类并非所有档案都能由存档复现。近期官方评级和存档可补 GDDL 缺失的难度，不推算 Tier。
- Demon Split 右上角按 Weekly、Gauntlet、Event、Daily 排列。Event 和 Daily 只显示存档中确认通关的 Demon 期数，零次隐藏，尚有未解析期数时用 `+` 标注已确认下限。非魔 Daily 按期排除已确认的 Daily Demon，不从公开字段 56 重复扣减。
- 模式优先用 GD length，5 为 Plat。Mod 的 `k23` 是关卡长度分类，`k26` 是星月数。[save.py](../services/save.py) 导入时读取这两项。早期三份试绘样本均缺逐关星月，非魔分档收起。缺值不可当零；本地导入不生成七日历史。
- 缺少 length 时，除 AREPL、Platinfo 外，也按 Boomlings 全量 Rated Plat Demon 索引确认平台关和 Demon 资格。与 AREDL 冲突时保留未知模式，GDDL rating 为空本身不能证明是平台关。普通平台关优先采用官方子难度，缺少社区名次和真实 Tier 时沿用官方难度估位。Top、Demon Split、活动和进度卡共用分类，2P 仍按声明区分。
- 2P 与手选规则已由 [配置说明](PROFILE_SETTINGS.md) 更新，默认 Duo，可声明 Solo。
- 有候选时模式占比达到 20% 或可靠全集完成率达到 50% 可展开，手选保留该侧，合计不足五张（`COMPACT_DEMON_TOTAL_LIMIT = 5`）用紧凑布局。
- **当前评级优先级与 Classic 兜底排行**：评级按 `CORRECTIONS（difficulty.py） → recent_demons → rated_plat → gddl → 存档` 依次取有依据的值（较新的明确降魔/撤评阻止旧索引复活 Demon，缺记录/失败/空 rating 不能证明撤评或模式）。Classic 候选排行（`rank_classic_candidates`）顺序为：AREDL 主榜 → 有 GDDL 的 Extreme → 无 GDDL 的官方 Extreme → 有 GDDL 的非 Extreme → 无 GDDL 的官方非 Extreme（Insane→Easy）；绝不伪造 GDDL Rating/Tier，缺 Tier 不进 Tier Split。
- **Plat 统一排行**：见 [plat_ranking.py](../models/plat_ranking.py) 与 `rank_plat_candidates`：每个有效通关的 Rated Plat Demon 均进入候选池，全目录按 AREPL MainList 内部顺序桶插入 Pemonlist 独有项，两榜均无名次时按加权单调回归映射的真实普通 Platinfo Tier（含缺档线性插值与超 13 档外推）或官方 Demon 难度参考档（Easy=1、Medium=2、Hard=3、Insane=4.5、Extreme=Tier 6 最靠后样本门槛，对外只展示真实来源或官方难度，绝不伪造排名/Tier）统一排序；Duo 2P 缺双人数据与未知官方难度入未定序尾部，不借单人排名。目录层由 [platbatch.py](../../gdlevelsearch/updater/jobs/platbatch.py) 隔离挑战/变体词条并保留无 Tier 的普通 Pemonlist 条目。

## Collection 与历史降魔保留

[更新任务](../../gdlevelsearch/updater/jobs/demon_totals.py) 每日随主更新独立执行，串行读取 Boomlings 两种模式各五档的首页总数。十档齐全才发布 `gdlevelsearch/data/demon_totals.json`，[读取层](../../gdlevelsearch/api/demon_totals.py) 随 reload_all 重载。遇限流、缺页、触顶或筛选错位保留旧快照。主页只读内存。单跑方法见 [MAINTAINING.md](../../../../MAINTAINING.md)。

- 单档按未舍入比例达到 30% 才展示。缺分母，或某模式未归类 Demon 占比超过 `20%`（`COLLECTION_MAX_UNCLASSIFIED_PCT = 20`，未知模式占比超 `20%` 时影响双侧）时隐藏相应 Collection。**若有效分子超过有效分母，展示分母取二者较大值**（如 279/278 展示为 279/279、100%，上游快照保留原始值供排查，不能从 100% 反推真实全集）。
- 官方关封面直接用主线编号（`official_levels.py`），缺图回退实际难度脸（Auto/普通/Demon/Unrated，不默认画 Demon）。在线手选同时保存可用难度脸。
- **历史降魔/撤评保留规则**：像 Luster（`71681909`，Easy 9⭐）与 Smetana（`74593535`，Normal 9⭐）这类已核实降魔的关卡，在 `difficulty.py::CORRECTIONS` 按当前 9⭐ 与实际难度脸修正；当玩家至少有一个已通关入口保留 `10⭐` 历史证据时，按最后可信历史 Demon 档位仅计一次，个人 Collection 分子/分母同步加一，不重复计入非魔 Split，也不写回全球分母。无 `10⭐` 历史证据时按当前评级处理，普通换档、删关或单次查无结果不自动补额。纯在线 user 字段 55 无逐关明细，仅沿用 `max(原分母, 分子)` 展示保护，不据差额倒推关卡。

## Activity 暂缓启用

[profile_activity.py](../models/profile_activity.py) 已拆出实验计算。生产命令使用 `include_activity=False`，渲染默认 `show_activity=False`。即使安装了 v7 也不会自动开放。渲染层已能画单卡、双卡、PB 进度条、下界 ≥、同格绿色增量和唯一图例。预览使用合成数据，**画得出来不等于统计已验收**。

服务端契约见 `gdaccount-server` 仓库的 `docs/ACTIVITY_API.md`。v7 的 `activity_profile` 独立保存首次有效磁盘同步及最近磁盘时间。summary 顶层和 activity.coverage 提供 `firstBaselineAt`、`historyAvailableAt`、`lastDiskAt`。旧档从有效 ACK 和磁盘观测回溯，损坏 ACK 跳过，缺可靠证据保留 null。v7 生产迁移耗时及旧档覆盖率尚未验证。

- 按 profile 从 `max(firstBaselineAt, enabledAt)` 即 `historyAvailableAt` 起算，按服务端 `asOf` 满 **192 小时**才有资格。展示窗口仍为 `rolling168h`，左开右闭。252 小时只作冗余。全局 warming_up 不能代替个人门槛，v6 缺时间字段或基线未知时收起活动。
- 同档新增设备、切换综合模式或重绑不重置资格，各设备单独建立 Attempts 基线。只比较同设备、同来源的有效磁盘快照，使用 `insideDelta`。明细保留 14 天、观测头 30 天。不要靠查图频率或 changes 重建历史。首次观测时间不代表真实游玩日期。
- 当前新增严格采用 `play_report`，不混入 `snapshot_only` 或 `corroborated`。非魔增量合计超过 25 才展开。攻坚暂定每关至少 100 次且占比至少 20%，最多两张，没破 PB 也能出现。重叠、回档、断点或仅内存快照时要保守处理。阈值还缺真实样本校准。

### Activity 口径定案（Activity A1–A5，2026-12-29 已落入 `profile_activity.py` / `profile_model.py`）

| 项目 | 复现现象 | 已定口径与实现 |
|---|---|---|
| A1 排除记录 | 排除后通关增量消失，250 Att 攻坚卡仍在 | 排除仅撤通关资格，保留真实攻坚卡与全量分母 `comparableSubtotal`；同步修复攻坚卡 PB 取值，改读修正后的有效 PB（排除原值 100 无修正时隐藏 PB 条，下调后显示修正值，不再穿透原始 `activity.normal.best`） |
| A2 多来源 | 唯一原关 Normal 250、Daily 1,000，分子只取 250，分母取 1,250，显示 20% | 不盲加；同原关多来源取最大可靠单来源并标为 `≥` 下界（同值优先 `normal`），不再丢弃无 `normal` 的多来源关；遇多来源整组关闭精确占比输出（`share_available=False`，图上本来只画 Att 不画 `%`） |
| A3 部分覆盖 | 30 关各 100 次原本不展示，多出一条 `missing_attempts` 后冒出两张卡 | 无论完整或部分覆盖、精确或 `≥` 下界，统一按已证实增量执行 `>= 100 Att` 且 `>= 20% comparableSubtotal` 内部筛子；不因资料减少放宽门槛，下界单关不脑补未知增量 |
| A4 缺采样 | 满八天但 `no_disk_sample` 时返回 `confirmed_zero` | 模型拆四态：`hidden_gate`、`insufficient_evidence`、`partial_confirmed`、`confirmed_zero`（与 `shown`）；缺采样或仅有非严格赢局时无新增记 `insufficient_evidence`，绝不冒充零；图上对 `insufficient_evidence` 静默，对 `partial_confirmed` 照常显示已证实的 `+N` |
| A5 Plat PB | 当前全部隐藏 Plat 进度条，早期方案仅缺有效 PB 时隐藏 | 按百分比语义处理：仅当 `1 <= normal_pb <= 99`（Mod v1.0.1+ 已支持协商采集，真实样本待观察）时与 Classic 一样画进度条；`None`、`0` 和 `100` 均隐藏进度条（`100` 退回原本 Plat 已通关语义） |

**后续上线顺序**：Bot 侧 Activity A1–A5 规则已落代码与离线单测，个人主页 Activity 仍默认关闭，无参 `*gdprogress` 周报独立开放。跨仓基线见 [HANDOFF.md](HANDOFF.md)。开启前须核实实际活动基线覆盖率与真实采样缺口分布，并基于真实样本校准阈值（非魔 `> 25`、攻坚 `>= 100 Att / >= 20%` 等）。生产变更需另行确认范围。

## 保留的设计基线（自原方案迁移）

原 `GDPROFILE_PLAN.md` 及 `docs/gdprofile/` 样图已清理，以下两项算例与阈值基线保留作回归参照：

### GDDL Tier Split · C 对数轴

- 淡色横条沿用 Tier 色系，按整张矩阵的最大计数 `M` 统一缩放；`M == 0` 时跳过矩阵。数量 `n == 0` 时不画条、文字淡化；正数条宽为 `round(W * math.log1p(2 * n) / math.log1p(2 * M))`，不另加最小宽度。数字独立于底条宽度排版，条长只呈现分布，不当成完成率。
- 1440 px 样图中五列 `W = 174 px`，八列 `W = 103 px`，缩放时等比调整。
- 八列校验（`M = 1054`、`W = 103`）：`0, 1, 3, 10, 100, 500, 1000, 1054` 依次对应 `0, 15, 26, 41, 71, 93, 102, 103 px`。按 390 px 宽预览，1 张和 3 张分别约为 4 px 和 7 px。校验零档留空、条宽单调不减、最大值占满 `W`。

### 模式展开阈值对照表

假定两侧均有可用候选，以下以 20% 占比 / 50% 可靠全集完成率（小样本指双侧 Demon 合计不足 5 关时采用紧凑布局 `COMPACT_DEMON_TOTAL_LIMIT = 5`；分母缺失时仅按占比判定）对照预期 Top 版面：

| C / P | 预期 Top 版面 |
|---|---|
| 145 / 133、494 / 699 | 两侧。 |
| 2076 / 60、1695 / 126、1930 / 228 | 仅 Classic，Plat 计数仍可见。 |
| 111 / 521、13 / 254 | 仅 Plat。 |
| 7623 / 445 | 仅 Classic，单档达标的 Pemon 仍进 Collection。 |
| 6661 / 691、3991 / 943 | Plat 总体覆盖过半，展开两侧，不据此推断游玩目的。 |
| 80 / 20、81 / 19 | 前者双侧，后者仅 Classic。分母缺失时同样成立。 |
| 0 / 0 | 跳过比例，仍可展示非魔数据。 |

> 对照表使用早期 Boomlings 实测样本基线（Classic 10,290 / Plat 1,017），实际运行以每日更新的 `demon_totals.json` 为准。

## 回归入口

在 Bot 仓库根目录运行离线测试与 Lint：

```powershell
python -m pytest -q tests/test_gdprofile_model.py tests/test_gdaccount_model.py tests/test_gdaccount.py tests/test_gdb50.py tests/test_gdlevelsearch_entry.py tests/test_updater.py
ruff check .
```

重点验证：命令单复数分流、切档取消发送、线上外观失败降级、活动默认关闭、分母兜底与旧快照保留。
