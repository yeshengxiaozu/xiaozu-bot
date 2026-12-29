# GDAccount 与 gdlevelsearch 近期评级及 Collection 方案

实施方案。A1–A5、B1、B2 均已于 2026-12-30 部署到 Mac Bot。gdlevelsearch 维护共享索引，GDAccount 只读消费。只跟踪 Demon，不做 Classic 全量扫描，不依赖 Mod 或 Import 升级。Plat 全量每周一次、Awarded 增量每小时 `:15`（常规 3 页重叠页）已定稿并落地。

## A1–A5

| 项目 | 实现与验收 |
| --- | --- |
| A1 官方关 Hardest 封面 | 仅在请求封面时将 `official:1` 映射到数字 1。存档、匹配和缓存区分 `online:1`，不走 Boomlings 在线关搜索。验收 Stereo Madness 命中和缺图两条路径。 |
| A2 非魔回退脸 | 缺封面时按实际难度脸展示，兼容 Auto、普通难度、Demon 和未评级。缺数据时用已知星级兜底，再缺则用未知图标。不能默认画 Demon。 |
| A3 gdsearch 难度脸 | 核对 Boomlings 难度分子与分母、Auto 和 Demon 标志。难度脸与奖励分开渲染。Luster 71681909 应为 Easy 9⭐，Smetana 74593535 应为 Normal 9⭐。残留的 Demon 子难度不能单独证明当前为 Demon。 |
| A4 评级修正 | 在 gdlevelsearch 集中维护少量已核实的 ID、模式、当前评级、来源和复核日期，支持撤销。前述两关用于回归。不可把整张 Derated 表当黑名单。 |
| A5 当前评级优先 | 人工确认修正 → 近期有效 Boomlings 数据 → 官方 Plat 全集 → GDDL → 存档。按字段取有依据的值，保留来源与时间。较新的明确降魔或撤评结果阻止旧索引复活 Demon。缺记录、请求失败、空 rating 均不能证明撤评或模式。 |

普通 Demon 五档变动按当前档位，移出原档再计入新档，只计一次。现存特殊关、2P、排除规则及手选 Hardest 资格保持不变。手选不会改变统计。

## B1 近期 Rated Demon 增量

保留 [Rated Plat 全集任务](../../gdlevelsearch/updater/jobs/rated_plat.py) 作为低频校准。近期新增不能补齐老平台关，导入档缺 length 时仍需这个集合判断模式。

| 任务 | 建议频率 | 请求量与边界 |
| --- | --- | --- |
| Rated Plat 全量 | 首次无缓存、每周一次或手动强刷 | 五档各按 10 条分页，278/183/168/177/212 共 104 次，串行间隔 1 秒。B1 实施时按最后成功时间判断到期，跳过时保留原文件。 |
| [Demon 总数](../../gdlevelsearch/updater/jobs/demon_totals.py) | 维持每日 | 两种模式五档各查首页，共 10 次。总数变化不直接触发全量。 |
| Awarded 增量 | 先试每小时一次 | 先实测能否合并两种模式、不分五档只取 Demon。若单页足够则每天 24 次。若要分模式则至少 48 次。记录实际翻页和复查成本后再定频率。 |

全量从每日改为每周，Plat 全量单项从每周约 728 次降至 104 次。总预算还要计入增量、复查及失败请求。若每小时需要按十档各查一页，每天就要 240 次，应改用低频批量回扫。

1. 先采样验证 Awarded 最近新增覆盖率，与普通 Rated 近期样本对照，分别统计漏项、模式和分页稳定性。历史总数差异不足以证明近期漏收。不能只以关卡 ID 大小代替获得评级时间。
2. 首次尝试回填近 30 天，缺可靠日期时记录实际页数和覆盖边界。后续回扫重叠页，不能遇到首个已知 ID 就停止。设置页数上限，达到上限记录未追平状态并支持续扫。
3. 按在线原关 ID 保存名称、模式、星月数、难度脸、Demon 档位、首次发现和最后核实时间。近期回扫刷新变档。GDDL 收录后继续观察，只有下游能接替当前分类才退出增量。Plat 等全量快照接替。出现冲突时定向复核，不能因移出 Awarded 首页就删除。
4. 沿用 staging、校验、失败保留旧快照和内存重载。限流时停止。增量与全量独立发布，按 ID 合并去重。查询、出图不逐关联网。
5. 回归 An Evening Hike 106675199 官方 Easy、旧 GDDL Medium，Retail Rush 154515655 与 SkyBridge 153345398 缺 GDDL，以及 Namized 三关和 InideuX Plat Easy 278 个 ID 全覆盖。样例固定为离线夹具，实时总数不写死。

## B2 Classic 排行兜底

有官方 Demon 身份但无 GDDL Rating 的关卡进入对应 Split、Collection 和 Top 候选。保留原有可比较记录的排序，缺排行依据的候选按官方 Extreme 至 Easy 排序，同档稳定排序。与已有榜单的具体插入位置在实现前用样图确认。禁止伪造 GDDL Rating、Tier 或榜单名次，缺 Tier 不进入 Tier Split。增量与 GDDL 同时命中只计一次。

## 历史成绩与 Collection

按已确认的产品口径保留历史数量，每个符合条件的历史关给该玩家对应档位增加一个分母。此规则用于兼容历史成绩，Boomlings 内部算法仍未证实。

- 有逐关证据时，按当前同模式同档位全集统计有效通关。已证实曾以 Demon 身份通关、现已撤评且退出全集的原关，按最后可信历史档位给该玩家分子和分母各加 1。若原分子已含该关，只补分母。例如 270/278 加一关为 271/279。普通、Weekly、Gauntlet 等重复入口仅补一次。重新入榜时撤销补额，按当前档位正常计入。不得写回全球分母或玩家原始记录。
- 降为仍有星级的非魔与完全撤评采用同一历史保留规则。Luster 和 Smetana 的当前关卡资料按 9⭐ 展示，已确认的历史 Demon 通关保留原档并补个人分母，不重复进入非魔 Split。只有降级后通关的玩家按当前评级统计。没有历史证据时不凭残留子难度或通关 ID 推断通关时间。删除、单次查无结果和普通换档都不能自动补额。
- 纯在线 user 字段 55 只有聚合数，没有逐关身份。保留上游数量，展示分母沿用 `max(原分母, 分子)`，不再叠加猜测的历史关。未超额时无法从聚合数还原隐藏的历史补额。保留真实分母供排查。
- 12 月 27 日调研中 InideuX 在线 Classic Easy 为 2839/2836。其 Mac 导入档命中 Derated 的 8 个通关全为非魔，Strange Ratings 只命中 Luster。没有证据将超额全部归给 Luster。对照同日快照，分清在线字段 55 和本地按 ID 去重的结果。

参考 [Profile 现行行为](PROFILE.md)、[Derated](https://docs.google.com/spreadsheets/d/1BBx9X8IYBtr7dA5cWu_smM2XBkLZzCXy7TjeEWRgag0/edit#gid=1407055905)、[Strange Ratings](https://docs.google.com/spreadsheets/d/1BBx9X8IYBtr7dA5cWu_smM2XBkLZzCXy7TjeEWRgag0/edit#gid=14548018)。
