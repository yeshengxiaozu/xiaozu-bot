# GD 个人主页 · 数据与展示规则

[Bot 维护交接](HANDOFF.md) · [配置与修正](PROFILE_SETTINGS.md)

静态主页已上线，七日活动暂未启用。下文保留活动复现案例与布局参数，便于对照模型和测试。

## 命令与数据流

1. [__init__.py](../__init__.py) 注册 `*gdprofile`。私聊或群聊默认查本人，也支持用 GD 用户名、QQ 号或 @用户 查询指定玩家。区分 `*gdprofile help` 和管理命令 `*gdprofiles`。群图会公开昵称、外观及成绩。
2. [profile_command.py](../commands/profile_command.py) 以适配器、Bot 和用户生成的 owner 读取选档，最多并发生成两张。同步档走 [profile_source.py](../services/profile_source.py) 的 `POST /v1/bot/query`，无远端选择时读本地导入档。同步档异常不替换成其他账号。封面和线上外观并发获取，绘图后再核对选档，同档切设备用 summary 校验，变化时丢弃结果。发送走适配器兼容层。
3. [read_model.py](../models/read_model.py) 和 [profile_model.py](../models/profile_model.py) 归一化、分类、排序，输出 ProfileViewModel。同步档使用 `QueryViewCache`，在内存和 `data/query_cache/` 中缓存查询视图。增量路径遇 409、游标或设备不匹配回全量。若请求活动且两端 cursor 不同，最多补读一次 query，仍不一致只保留静态结果。
4. [profile_render.py](../render/profile_render.py) 用 Pillow 输出宽 1440 的动态高度 PNG。B2 单栏或双栏 Top、Demon 和非魔分档、GDDL Tier 对数条、Collection 按数据折叠。缺封面时保留关名。星星资源已随代码入库。早期 `docs/gdprofile/` 设计样图已内化并移除。合成预览留在 `temp/gdprofile-static/`、`temp/gdprofile-activity/`、`temp/gdprofile-acceptance/`，这些目录不随仓库分发。

### 容易误改的口径

- **外观优先使用档案数据**。此前误将 Mod/Server 协议键 `color`/`color3` 当成 `color1`/`glowColor` 读取，导致主色静默回退为 `0`（荧光绿）、辉光色丢失。现已通过 `read_model.normalize_icons` 统一兼容两套键名（经 `yeshengxiaozu` 实档验证 9 形态像素一致，主色 `#ff7d7d` 粉色、辉光 `#fdd4ce`），不再强制覆盖完整存档外观；仅在档案外观缺失或不完整时回退到 GD 公开资料（游客、查不到、错配或超时仍隐藏载具行）。昵称、统计和通关仍读选中档案。
- 综合档宏观累计取逐项最大值，单设备只切统计和外观。有效通关按 `(namespace, 原关 ID)` 去重并应用排除；普通、Daily、Weekly、Event、Gauntlet 同原关不重复加进 All。账号 Demon 总数与去重分档总数可以不同。官方关、Unrated、未知和冲突分别处理。
- 模式优先用 GD length，5 为 Plat。Mod 的 `k23` 是关卡长度分类，`k26` 是星月数。[save.py](../services/save.py) 导入时读取这两项。早期三份试绘样本均缺逐关星月，非魔分档收起。缺值不可当零；本地导入不生成七日历史。
- 2P 与手选规则已由 [配置说明](PROFILE_SETTINGS.md) 更新，默认 Duo，可声明 Solo。
- 有候选时模式占比达到 20% 或可靠全集完成率达到 50% 可展开，手选保留该侧，合计不足五张用紧凑布局。排名规则见模型的 `rank_classic_candidates`、`rank_plat_candidates`，Plat 混榜和并列仍属暂行口径。

## Collection 与 71681909

[更新任务](../../gdlevelsearch/updater/jobs/demon_totals.py) 每日随主更新独立执行，串行读取 Boomlings 两种模式各五档的首页总数。十档齐全才发布 `gdlevelsearch/data/demon_totals.json`，[读取层](../../gdlevelsearch/api/demon_totals.py) 随 reload_all 重载。遇限流、缺页、触顶或筛选错位保留旧快照。主页只读内存。单跑方法见 [MAINTAINING.md](../../../../MAINTAINING.md)。

- 2026-12-27 首轮实测 Classic 10,296、Plat 1,018。只核对首页与分页总数，没有逐关遍历。不要写死这些数字。
- 单档按未舍入比例达到 30% 才展示。缺分母或分子明显不完整时隐藏相应比例。**若有效分子超过有效分母，展示分母取二者较大值**。例，Plat Easy 的 279/278 显示 279/279、100%，上游仍保留 278。排查请查原始快照，不能从图上 100% 反推真实全集。
- **待查线索，暂无修复**。用户筛查真实 import 数据时确认 `71681909` 曾为 Demon，后来降为 9⭐。旧存档、GDDL 与当前 Rated 全集可能使用不同时间点的评级。尚未证明这就是某次超额的原因，也未查清其他关卡。不要加 ID 特判、修改玩家历史或直接扣减计数。
- 后续取脱敏样例，对照同一原关各入口的原始记录、导入归一化结果、同步 history 的 stars/length、同日 GDDL 分类和 Boomlings 当前星级。分别追踪 Demon、非魔和 Collection 分子，区分改评级、元数据缺失、来源冲突和快照日期差。补降级、反向升魔和重复入口用例后再决定归类政策。

## Activity 暂缓启用

[profile_activity.py](../models/profile_activity.py) 已拆出实验计算。生产命令使用 `include_activity=False`，渲染默认 `show_activity=False`。即使安装了 v7 也不会自动开放。B2 已能画单卡、双卡、PB 进度条、下界 ≥、同格绿色增量和唯一图例。预览使用合成数据，**画得出来不等于统计已验收**。

服务端契约见 `D:\Code\gdaccount-server\docs\ACTIVITY_API.md`。v7 的 `activity_profile` 独立保存首次有效磁盘同步及最近磁盘时间。summary 顶层和 activity.coverage 提供 `firstBaselineAt`、`historyAvailableAt`、`lastDiskAt`。旧档从有效 ACK 和磁盘观测回溯，损坏 ACK 跳过，缺可靠证据保留 null。v7 生产迁移耗时及旧档覆盖率尚未验证。

- 按 profile 从 `max(firstBaselineAt, enabledAt)` 即 `historyAvailableAt` 起算，按服务端 `asOf` 满 **192 小时**才有资格。展示窗口仍为 `rolling168h`，左开右闭。252 小时只作冗余。全局 warming_up 不能代替个人门槛，v6 缺时间字段或基线未知时收起活动。
- 同档新增设备、切换综合模式或重绑不重置资格，各设备单独建立 Attempts 基线。只比较同设备、同来源的有效磁盘快照，使用 `insideDelta`。明细保留 14 天、观测头 30 天。不要靠查图频率或 changes 重建历史。首次观测时间不代表真实游玩日期。
- 当前新增严格采用 `play_report`，不混入 `snapshot_only` 或 `corroborated`。非魔增量合计超过 25 才展开。攻坚暂定每关至少 100 次且占比至少 20%，最多两张，没破 PB 也能出现。重叠、回档、断点或仅内存快照时要保守处理。阈值还缺真实样本校准。

### 开启前须处理的复现案例

| 项目 | 观察结果 | 后续验收重点 |
|---|---|---|
| A1 排除记录 | 跨仓临时库复现。排除后通关增量消失，250 Att 攻坚卡仍在 | 在 compute_focus 核对 excluded，明确候选与占比分母如何同步过滤 |
| A2 多来源 | 跨仓临时库复现。唯一原关 Normal 250、Daily 1,000，分子只取 250，分母却取 1,250，显示 20% | 不确定是否重复时不盲加。保留可靠单来源事实，无法对齐口径时关闭精确占比 |
| A3 部分覆盖 | 合成复现。30 关各 100 次原本不展示，多出一条 missing_attempts 后出现两张卡 | 不因资料减少而放宽成仅看 100 次。完整单关可用已确认总量排除必不达标者，只有下界的单关需单独定规则 |
| A4 缺采样 | 跨仓临时库复现。满八天但 no_disk_sample 时返回 confirmed_zero | 区分未满八天、证据不足、部分已确认和确认零新增；缺证据不冒充零 |
| A5 Plat PB | 当前全部隐藏 Plat 进度条，早期方案只要求缺有效 PB 时隐藏 | 产品口径待定，暂保留隐藏 |

**接手顺序**：先核实服务端实际版本、采样覆盖及缺口分布，再决定 A1–A5；不急于改 Mod。v7 部署前先在获授权的备份副本演练迁移与回退。v6 程序拒绝 v7 库，不可直接用旧库覆盖上线后的新写入。生产变更需另行确认范围。

## 保留的设计基线（自原方案迁移）

原 `GDPROFILE_PLAN.md` 及 `docs/gdprofile/` 样图已清理，以下两项算例与阈值基线保留作回归参照：

### GDDL Tier Split · C 对数轴

- 淡色横条沿用 Tier 色系，按整张矩阵的最大计数 `M` 统一缩放；`M == 0` 时跳过矩阵。数量 `n == 0` 时不画条、文字淡化；正数条宽为 `round(W * math.log1p(2 * n) / math.log1p(2 * M))`，不另加最小宽度。数字独立于底条宽度排版，条长只呈现分布，不当成完成率。
- 1440 px 样图中五列 `W = 174 px`，八列 `W = 103 px`，缩放时等比调整。
- 八列校验（`M = 1054`、`W = 103`）：`0, 1, 3, 10, 100, 500, 1000, 1054` 依次对应 `0, 15, 26, 41, 71, 93, 102, 103 px`。按 390 px 宽预览，1 张和 3 张分别约为 4 px 和 7 px。校验零档留空、条宽单调不减、最大值占满 `W`。

### 模式展开阈值对照表

假定两侧均有可用候选，以下以 20% 占比 / 50% 可靠全集完成率（小样本与分母缺失口径见上）对照预期 Top 版面：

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

在 Bot 仓库根目录使用本地虚拟环境，测试全部离线。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_gdprofile_model.py tests/test_gdaccount_model.py tests/test_gdaccount.py tests/test_gdb50.py tests/test_gdlevelsearch_entry.py tests/test_updater.py
.\.venv\Scripts\python.exe -m ruff check .
```

服务端仓库运行 `python -m unittest -q`。2026-12-27 历史回归中，服务端 49 项通过。Bot 分母阶段全量 2,214 项通过；接入命令后本地相关 331 项通过，最后外观修复后本地相关 46 项、Mac 隔离主页 41 项通过。上述为不同阶段记录，未在最终提交上重跑全量。后续验证重点包括命令单复数分流、切档取消发送、线上外观失败降级、活动默认关闭、分母兜底和旧快照保留。
