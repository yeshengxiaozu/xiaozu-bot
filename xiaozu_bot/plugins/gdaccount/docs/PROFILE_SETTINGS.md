# GDAccount 展示偏好与档案修正

[Mac Bot](HANDOFF.md) 接入档案修正时的 Server 版本为 v0.13.3（对应 `gdaccount-server` 仓库的 `docs/BOT_CORRECTIONS.md`）。

## 展示偏好

展示模式只控制 `*gdprofile` 的 Hardest 和 Top。Demon Split、Non-Demon Split、GDDL Tier Split、Collection 等区域沿用各自的数据和显示规则。切换模式不改变通关记录、统计口径或 B50。

| 模式 | Hardest 和 Top 的展示范围 |
| --- | --- |
| `auto`（默认） | 沿用现有自动展开规则，有效手选可展开对应一侧 |
| `classic` | 仅 Classic |
| `plat` | 仅 Plat |
| `both` | 两侧均可展示，忽略自动展开比例门槛 |

Classic 和 Plat 各自独立选择自动或手动 Hardest。显式展示模式优先于手选触发的展开。隐藏某侧保留其设置，重新显示时继续生效。恢复某侧自动选择不影响另一侧，也不改变展示模式。

## 命令交互

练习 PB（`k20`）不提供命令或展示（Mod 亦不采集），仅在读模型兼容既有/合成数据。`**gdconfig` 全部子命令（含 `help` 与只读查询）均仅限 QQ 好友私聊**，群聊触发直接提示「这条指令仅限私聊使用。」，直接操作本人当前选中的档案。命令参数中的关键字不区分大小写。以下展示偏好与档案修正均无需事前二次确认，唯一命中或选定后**立即生效**并在回复中附撤销命令；用户可发送 `*gdprofile` 查看效果，不自动出图。

| 命令 | 行为 |
| --- | --- |
| `*gdconfig` | 显示档案名、当前视图、展示模式、档案隐私状态、两侧实际选出的 Hardest（关卡名、可用 ID、自动或手动，隐藏侧也列出），以及全部生效中的关卡调整（同关合并显示排除、普通 PB 与 Solo；手选 Hardest 不计入调整数量，长列表自动分段） |
| `*gdconfig help` | 显示用法和示例 |
| `*gdconfig hide <on/off>` | 按 QQ 账号级（`owner`）开关档案隐藏，切换 `*gduse` 档位不改变该状态。开启后：他人按 `@用户`/QQ 号查不到该档案（不回退公开资料，避免泄露绑定用户名），出图期间开启隐藏则取消发送；他人按 GD 用户名查时跳过该隐藏用户并回退 GD 公开资料；本人查询及仅限本人的 `*gdb50`/`*gdprogress` 不受影响 |
| `*gdconfig mode <auto/classic/plat/both>` | 修改展示模式 |
| `*gdconfig hardest <关卡ID或关卡名>` | 按关卡所属模式设置该侧 Hardest，保留另一侧和展示模式 |
| `*gdconfig hardest classic auto` | 仅恢复 Classic 自动选择 |
| `*gdconfig hardest plat auto` | 仅恢复 Plat 自动选择 |

### 手选流程

1. 优先识别完整的 `classic auto` 或 `plat auto`。其他输入将 `hardest` 后的全部内容作为查询，保留多词关卡名。
2. 只搜索当前档案的有效通关记录。ID 命中或关卡名唯一精确匹配时直接设置。没有匹配时提示未找到有效通关记录，保留原设置。
3. 有重名或需要确认的非精确匹配时，列出带编号的候选，展示关卡名、作者（如有）、ID 和模式。回复编号选择，回复 `0` 取消。仅此步骤进入会话。超时或切换档案后原选择失效，写入前重新校验通关状态。
4. 成功后回复所属模式、关卡名和 ID。若当前展示模式隐藏该侧，额外说明设置已保存、当前不展示。

按 ID 或 `online:<ID>` 手选时，Bot 仅对已确认的有效通关请求 Boomlings，核对返回 ID 后按 length 判定 Classic 或 Plat，并将原键、名称和可用的回退难度脸存入对应模式的偏好。内置官方关使用本地表，封面接口直接使用主线编号。已有模式冲突或无法判定模式时保留原设置；请求失败但本地模式明确时仍可设置。主页优先使用档案关名，缺失时依次回退已存手选名、本地目录或 ID，不为显示名称联网。手选模式仅补足该条展示，不影响 Split。启动后后台按 ID 去重补齐缺名记录，重选、撤销或排除时同步更新对应名称。

手选同时搜索当前档案关名和目录名，按原键去重（无目录的 Unrated 也可手选）。仅缺模式时，唯一精确命中或选定后才查询该 ID，失败保留原设置。旧导入档可重新导入补名。

例如在 `plat` 下发送 `*gdconfig hardest Bloodbath`，唯一精确命中时回复：

```text
已设置 Classic Hardest：Bloodbath (10565740)
当前仅展示 Plat，切换至 both 可查看两侧。
```

## 展示偏好存储决策

- 展示模式、Classic 手选 Hardest 和 Plat 手选 Hardest 均由 Bot 通过插件内独立的 `PluginState` 持久化。`*gdconfig` 只在 Bot 端写入偏好，Server 已移除 `bot/hardest`，当前查询不下发 `manualHardest`。
- Bot 使用 Server 现有接口读取有效通关和排除记录来校验手选资格。全量快照和增量更新均不得覆盖 Bot 已保存的展示偏好。
- 未来若有独立网页，可自行提供快捷设置面板。一期不要求跨客户端同步展示偏好。

## 展示偏好生效规则

- 设置跟随被查询的档案。综合视图和单设备视图共享配置。本地导入档独立保存，替换为其他玩家的存档时不继承。公开资料回退维持现状。
- 只接受档案内有效通关且模式可判定的关卡。保留 Unrated 手选，2P 改按下文的通关方式展示。手选占第一位，其余条目按原算法补齐并去重。无候选的一侧不画空榜，指定单侧无成绩时复用空状态。
- 手选只读取 Bot 本地偏好，忽略旧响应中的 `manualHardest`。无 Bot 配置时默认展示模式为 `auto`，两侧 Hardest 均自动选择。
- 确认通关被排除时清除对应手选，网络失败或数据暂缺时保留设置。

## 档案修正（同步档 / 本地导入档）

三项修正对同步档案写入 Server（同档所有设备共享），对本地导入档写入 Bot 本地 `profile_prefs*.json`（键 `local:<owner>`，不调用服务端修正接口，沿用同样的命令、范围校验、`restore:N` 撤销与选档版本校验，同账号重导保留、换账号重导或删档清除）。Bot 负责操作入口、2P 目录判定和展示，仅允许本人当前选中档案，身份取自事件，禁止传入查询目标、他人身份或任意档案。无需新增独立命令。

### 修正命令

| 私聊输入 | 预期行为 |
| --- | --- |
| `*gdconfig level <关卡>` | 查看有效通关资格、普通 PB 的原始值、修正值和生效值，以及可用操作。仅对确认的 2P 关显示通关方式。 |
| `*gdconfig completed <exclude/restore/restore:0-99> <关卡>` | 取消或恢复已有通关资格（不能新增通关）；`restore` 清除普通 PB 修正，`restore:N`（`0–99` 整数，需无 Solo 且低于已知原始普通 PB）恢复通关并保留旧 PB 修正（常用于撤销命令） |
| `*gdconfig normal <0–99/clear> <关卡>` | 下调 Normal PB 或清除该项修正 |
| `*gdconfig 2p <solo/duo> <关卡>` | 声明 Solo 或撤销声明、恢复默认 Duo |

1. 关卡参数放在末尾，支持 ID、完整原键或多词关卡名。复用重名选择，候选标出来源。搜索范围要包含已排除和只有进度的关卡，不能套用 Hardest 的有效通关过滤。区分 `official:1` 与 `online:1`，同号有歧义时要求选择。
2. 选定后用现有 Bot 授权 POST `/v1/bot/level`，请求体如 `{"user":"qq:botA:synthetic","profile":"synthetic-profile","level":{"namespace":"online","id":10565740}}`。读取生效的 `normal/practice/completed/excluded`、原始 `raw.normal/practice/completed` 和 `correction.normal/practice/solo`。未知值显示未知，禁用不可用操作并解释原因。
3. ID、完整原键或唯一精确名直接执行，其他情况选编号后立即生效，回复 0 取消选关。写入前检查本人、档案、选档版本和单关状态。反馈以「执行以下以撤销更改：」引出可直接发送的撤销命令，使用完整原键。若同时清除 Solo 或手选 Hardest，依次恢复通关、Solo 和手选。已修正的 PB 恢复到修改前的值，包括 0。原生通关后仍保留旧修正时，撤销命令使用 `completed restore:0 <原键>`（数字为旧值），同时恢复通关并保留旧修正。若已声明 Solo，先撤销 Solo。普通 restore 仍清除修正。
4. POST `/v1/bot/correct`，在同一请求体顶层仅追加本次变更，禁止空补丁。收到 `{"ok":true}` 后先失效缓存，再读 `level` 回显最终状态。切档后不向新档案发送旧结果。回读失败时说明已提交、状态待核实，不重复写入。

### 写入规则

| 项目 | 顶层补丁 | 条件和联动 |
| --- | --- | --- |
| 通关资格 | 取消 `{"excluded":true}`，恢复 `{"excluded":false}` | 两者均需原始通关证据。取消清除 Solo，普通 restore 清除 Normal 修正且不恢复 Solo，restore:N 同时写回原 PB 修正（含 0）。均不传 practice，保留练习原值和修正。 |
| Normal PB | `{"normal":67}` 或 `{"normal":null}` | 有效通关时**立即一次提交** `{"excluded":true,"normal":67}`（无事前二次确认，禁止拆成两次写入），并在事后回复中明确说明同时取消通关、清除 Solo 与对应手选 Hardest 并附撤销命令。清除修正不会恢复通关。 |
| 2P Solo/Duo | Solo 为 `{"solo":true}`，Duo 为 `{"solo":false}` | 仅限目录确认的 2P 有效通关。Server 校验通关，Bot 校验目录。默认 Duo，普通关不显示 Duo。 |

普通 PB 仅接受 0–99 的 JSON 整数，必须严格低于对应已知原始历史上限，不能与当前修正值比较。原值未知时不可填写。0 是有效修正，只有清除该项才传 `null`。布尔值不能为 `null`。

### 读模型、缓存与错误处理

- `read_model.from_query` 读取 `bot/query` 的 `corrections`，旧缓存缺字段视为 `{}`。先汇总来源，普通取普通来源，练习取各来源最高值，再应用修正。以有效 `completed` 判定通关，不能看百分比或是否存在修正条目。有效通关优先，未有效通关时优先使用非空 Normal 修正，否则已排除且原始普通为 100 时显示未知，低于 100 时保留原值。练习独立使用非空修正或原值。保留 history、current、disk、Attempts 和原生统计。
- `read_model.apply_changes` 处理 `bot/changes` 时，游标变化后整体替换 `corrections`（包括空对象）和 `excluded`，按增量布尔映射合并 `completed`。游标未变且未返回映射时保留缓存。仅排除的关卡可无修正条目。
- 写成功后按环境、owner、profile 失效 `QueryViewCache` 和渲染缓存，用代际校验阻止旧请求回填。仅增量请求的 409 `full_refresh_required` 触发全量刷新。401/404 不展示旧私有数据。
- `correct` 的 409 重新读单关并解释，禁止按游标错误重试。`not_completed` 表示缺通关条件，`exclude_first` 要求同时取消通关，`normal_unknown/practice_unknown` 表示原值未知，`normal_not_lower/practice_not_lower` 表示未下调。422 检查类型、范围和空补丁。相同有效设置重复提交不会推进游标。

### 展示和推荐

- 排除项退出 Top 5、手选 Hardest、B50、Collection、Demon Split、GDDL Tier Split 和近期通关，允许重新推荐。不得用线上汇总补回排除项。实际游玩活动和原生总数保留，个人主页 Activity 模块继续关闭。
- Profile 和 B50 按选定通关方式排序。用 `models/profile_model.py` 的分模式目录判断：
  - **Classic**：仅用 `AREDL` 2P 榜单（`aredl_two_player_dict`）与 `GDDL` 完整 2P 快照（`data/gddl_two_player_ids.json`，复用主快照管线保存完整 2P 行及兼容 `levelIds`），不混入 `AREPL` 或 `Plat` 的 2P 标记。
  - **Plat（焊死判据）**：**仅以 `PLAT_TWO_PLAYER_IDS` 手写白名单为准**（`114697399 Ambidexter`、`151848388 Tethered`、`99076862 Ice Climbers`、`115368094 ENTANGLEMENT`），**严禁**采信 `AREPL` 的 `two_player` 标志（如 `127617498 YOU` 并非 2P，系上游误标），也不按 GDDL 2P 快照或 `plat_combined.json` 派生名自动推断 Plat 2P。其中 `Ambidexter`（`114697399`）在默认 Duo 下特判使用 `Ambidexter (2P)` 的派生分档（`5 - TOUGH`），不借用 Solo 的 AREPL / Pemonlist / TPL 排名；其余白名单 Plat 2P 关在 Duo 下不借用 Solo 排名。
  - 按实际 Duo/Solo 取对应排名和难度，同一原关只计一次。缺对应数据可标通关方式，不借另一版本排序或补难度。
- `bot/completed` 的 `online` 和 `official` 仍为整数数组，另有 `solo` 原关键数组（如 `["online:10565740"]`）。将同档声明随通关集合传到 `b50.py`，不能只传 ID 集合。单关、Profile、B50 和推关共用有效通关口径。B50 发送前复核选档和版本，失败时提示「错误：用户在中途修改了档案」。
- 不做重新挑战追踪、自动恢复通关或 Death Tracker 推断。

## 档案修正验收（仅离线合成档案）

> 注：下述 #1/#2 中涉及 Practice PB 的步骤仅用于通过离线合成服务端数据验证读模型兼容性（Bot 不提供 Practice 命令，Mod 亦不采集 `k20`）。

1. 2P 关原始双 PB 均为 100。通过合成数据设 Practice 为 0 并声明 Solo，取消并下调 Normal 至 67。验证仅一次组合写入，结果未通关、67、0、Solo 清除，切换设备和重新同步后一致。
2. 清除 Normal 后普通未知且未通关，恢复后有效通关、Duo、练习 0，清除合成 Practice 回到 100。另测未修正的练习在取消与恢复时不变，已排除且原始普通低于 100 时仍可见。
3. 比对默认 Duo、声明 Solo、撤销、仅单侧榜单和普通关。核对单关、全量、增量、B50 和推荐，覆盖空映射清除、无变化保留、重复提交及旧请求回填。
4. 覆盖同号跨 namespace、跨用户拒绝、本地档零请求、切档和取消选关、未知 PB、0 与 null、409 整包失败无部分写入、422 和授权失效。禁止对真实玩家写入测试。

## 展示偏好验收

1. 无配置的档案与原版自动展示一致。少数模式有候选但未达门槛时，切换到 `both` 可见两侧。
2. 两侧均手选后切换到 `classic`，Plat 隐藏。切回 `both` 后两个手选仍在，且各自只出现一次。
3. 恢复 Classic 自动选择或排除其手选通关，仅 Classic 回到自动排序。无效设置请求保留原配置。
4. 固定同一份数据切换四种模式，逐项比对其他统计的可见性和数值，均应一致。
5. 修改展示偏好后重启 Bot、切换设备或由他人查询，同一档案的设置保持一致。验证展示偏好未写入 Server，远端全量和增量同步均不覆盖本地偏好。
6. 覆盖 ID、多词关卡名、唯一精确命中、重名选择、无匹配、取消、超时和选择中途切档。取消或失效后不得修改任一档案。
