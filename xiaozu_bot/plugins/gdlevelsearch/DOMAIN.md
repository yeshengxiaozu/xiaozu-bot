# Geometry Dash 领域常识与数据源说明

> 本文面向在 `gdlevelsearch` 插件上开发、排查或重构的开发者与 agent，说明 Geometry Dash 社区术语、官方关 ID 历史约定以及本插件接入的各数据源定位。工程架构、更新流水线与历史踩坑见根目录 [AGENTS.md](../../../AGENTS.md) 与 [MAINTAINING.md](../../../MAINTAINING.md)。

## 1. 模式、难度与评级的核心区分

### Classic vs Platformer（`Plat`）

- **Classic（传统自动横版）**：角色自动向右推进，必须无检查点从 `0%` 一命打到 `100%`。游戏内时长对应 `Tiny / Short / Medium / Long / XL`（`length` 字段 `0–4`）。
- **Platformer（2.2 平台模式）**：角色可自由左右移动与停顿，依靠检查点推进，`length == 5`（`gdapi.LENGTH_PLAT`），星级图标用月亮 `🌙`（Moons）而非星星 `⭐`（Stars）。
  - 同一平台关 ID 下常有 `(2P)`、`(Deathless)`、`(Coin)`、`(Unnerfed)` 等派生变体；在 `updater/jobs/platbatch.py` 生成的 `data/plat_combined.json` 中通过 `derived_from` / `derived_levels` 关联主词条并继承主词条 ID。
- **两套体系不可混读**：`Plat` 汇总表中的关卡在 `GDDL` 中通常没有 Tier 评分；`AREDL` 面向 Classic Extreme Demon，`AREPL` 面向 Platformer Extreme Demon。

### “Insane” 为何在多处重名？

在 GD 与各社区表里，`Insane` 同时承担三层不同语义，切勿按字面跨表对号入座：

1. **非恶魔星级难度**：官方常规关卡难度为 `Auto`(1★) → `Easy`(2★) → `Normal`(3★) → `Hard`(4–5★) → `Harder`(6–7★) → **`Insane`**(8–9★)。此处 `Insane` **不是 Demon**，低于所有恶魔难度。
2. **Demon 五级子难度**：10★ Demon 内部细分为 `Easy Demon`、`Medium Demon`、`Hard Demon`、**`Insane Demon`**、`Extreme Demon`。
   - 注意 Boomlings 协议里两套不同刻度：请求筛选参数 `demonFilter` 是 `1–5`，而关卡响应字段 `43`（`demon_difficulty`）是 `3=Easy, 4=Medium, 0=Hard, 5=Insane, 6=Extreme`。
   - `GDDL` 原字段常省略 `Demon` 后缀，只存 `'Easy' .. 'Extreme'`。
3. **表格细分档位**：难度表内部会再用 `Easy / Medium / Hard / Very Hard / Insane / Extreme` 划分档位：
   - 例如 **`NLW-Insane`** 指 Extreme Demon 中段档位，远难于普通 Insane Demon；
   - `Plat` 表的 **`10 - INSANE`**（第 10 档）与 `NLW-Insane` 毫无对应关系，不可按英文名直接换算。

> 补充机制：社区 Demon 刚过审（刚 Rated）时系统初始默认一律是 **`Hard Demon`**，需等待玩家投票重定难度。因此 `HDS` 表专门设有 `Demote`（名义 Hard Demon、实际接近 Medium Demon）与 `Leaderboard Mods Wall Of Shame`（实为 Insane Demon 却仍标成 Hard Demon 的归档）。

### Rating（加星与装饰框）≠ Difficulty（难度）

- **`Unrated`**：未获官方作者 RobTop 加星（不计入官方恶魔计数），但可以是极高难度的社区自制关——Pointercrate **`Rated+`** 与 **`TPL`** 均专门收录高质量 Unrated 关；本插件还维护了一份入库的 `data/unrated_levels.json`（`api/unratedlevels.py`）。
- **`Rated` → `Featured` → `Epic` → `Legendary` → `Mythic`**：代表官方加星后的推荐/装饰等级（对应 `feature_score` 与 `epic` 字段 `0–3`），只体现质量/装饰评级，不代表难度高低。

## 2. 官方关卡 ID（主线 `1–22`、`5001–5004` 与 GDDL 槽位 `1–3`）

官方主线 `1–22` 与 The Tower `5001–5004` 的单一元数据来源集中在 `api/official_levels.py`（名称、模式、星/月、难度脸、硬币、`thumb_id` 与 `GDDL_SLOT_TO_OFFICIAL_ID`）；`api/gdapi.py::OFFICIAL_LEVELS` 仅保留面向 `*gdsearch` 渲染的 4 个内置恶魔/平台关记录。**切勿混淆两套编号**：

| 命名空间 / 场景 | 编号规则 | 对应关卡 | 处理方式与封面入口 |
| --- | --- | --- | --- |
| `gdaccount` 官方命名空间（`official:<N>`） | 主线原编号 `1–22` + The Tower `5001–5004` | `official:1` = Stereo Madness，**`14 / 18 / 20`** = Clubstep / ToE2 / Deadlocked，`5001–5004` = The Tower 四关 | 统一查 `api/official_levels.py`，封面走 `api/thumbnail.py::fetch_level_thumbnail("official", N)`（直传主线编号，不经 GDDL 槽位重映射）。 |
| `gdsearch` / GDDL 槽位（`online` 兼容入口） | `1 / 2 / 3` | Clubstep / Theory of Everything 2 / Deadlocked | **`GDDL` 仅把 3 个官方 Classic 恶魔编成 `1 / 2 / 3`**。`*gdsearch` 沿用 `1 / 2 / 3` 以便与 GDDL 关联；封面经 `api/thumbnail.py::_thumbnail_id_for()` 映射回 `14 / 18 / 20`。 |
| 官方平台关（The Tower） | `5004`（`5001–5004`） | The Secret Hollow | GDDL 不收录，实际游戏内部 ID 为 `5004`，由 `updater/jobs/platbatch.py::ID_FIX`（`"Main Level": "5004"`）映射。仅查本地元数据与 plat 数据，不请求 Boomlings；`levelthumbs.prevter.me` 可直接按 `5001–5004` 拉取封面。 |
| 墓碑 / 占位 | `0` / `None` / `""` / `"---"` / `See "X"` | 不存在或待继承 ID 的表格行 | 详见根目录 `AGENTS.md`「关卡 ID 状态」；`0` 为墓碑需在查询侧排除，`See "X"` 由 `platbatch.resolve_see_id_references()` 解析。 |

- **官方原声曲目**：Boomlings 响应字段 `12`（`official_song`）为 0-based（Stereo Madness 为 `0`，Clubstep 为 `13`，练习曲目为 `-1`），定义在 `api/gdapi.py::OFFICIAL_SONG_MAP`；`GDLevel.song_id` 在无自定义曲目时返回 `-(official_song + 1)`（即主线曲目对应 `-1..-22`、练习曲目为 `0`，既便于辨认主线关编号，又不与正数 Newgrounds ID 冲突）。正整数 `custom_song_id` 中，`> 10_000_000` 为 GD 2.2 官方内置无版权曲库（Music Library），`< 10_000_000` 为 Newgrounds 曲目。

## 3. 数据源与插件模块对应关系

### 上游游戏协议与主索引

| 缩写 | 全称 / 来源 | 收录范围与作用 | 本插件实现位置与要点 |
| --- | --- | --- | --- |
| **Boomlings** | GD 官方游戏服务器协议 | 拉取实时关卡、用户与曲目信息 | `api/boomlings.py` + `api/gdapi.py`；作为首选实时源。 |
| **GDBrowser** | `gdbrowser.com` 社区镜像 | Boomlings 被 WAF 拦截或不可用时的降级兜底 | `api/gdbrowserapi.py`；`gdapi.get_level_by_id()` 链路为 `OFFICIAL_LEVELS → Boomlings → GDBrowser → 本地磁盘缓存`。 |
| **GDDL** | *Geometry Dash Demon Ladder* (`gdladder.com`) | 全 Demon 社区众包天梯；提供 **`Tier 1–39`**、**`Enj`**（好玩度）、`Solo/2P` 拆分、`Tags` 与提交评分 | `api/gddlapi.py` + `api/gddl_store.py` + `updater/jobs/gddl.py`；在线优先，失败时回退到 `data/gddl_levels.json`（Solo 主快照）与 `data/gddl_two_player_ids.json`（复用同一扫描/合并管线的完整 2P 快照，保留兼容字段 `levelIds`），10:00 独立刷新。渲染侧对非 GDDL 官方关（如 `5004`）及已确认正星级非恶魔（`0 < stars < 10` 且排除 `1/2/3`）跳过 GDDL 远端与本地快照查询。 |
| **Levelthumbs** | `levelthumbs.prevter.me` | 社区维护的关卡封面缩略图服务 | `api/thumbnail.py`；按 `/medium → 原图 → /small` 降级（含坏字节回退），完整解码校验并预缩放到 `480x270` 后落本地 `.webp` 缓存；`1/2/3` 映射为 `14/18/20`，`5001–5004` 直接按内部 ID 请求。 |

### Classic 线性排行与表格流

| 缩写 | 全称 | 收录范围与机制 | 本插件实现位置与要点 |
| --- | --- | --- | --- |
| **Rated+** | *Pointercrate Demonlist · Rated+* | 传统 Pointercrate Top 150 + Legacy，并收录经评审的高质量 **Unrated** 极难关 | `api/ratedplusapi.py` + `updater/jobs/ratedplus.py` → `data/ratedplus.json`；抓 `/api/v2/demons/listed/` 全表，要求 `position` 从 1 连续。 |
| **AREDL** | *All Rated Extreme Demons List* (`aredl.net`) | 全部官方已加星的 Classic Extreme Demon 连续排名，附 `2P`、`Legacy` 与 **`EDEL`**（好玩度） | `api/aredlapi.py`；带 24h 缓存窗口，`reload_all(offline=False)` 遵守 24h 窗口按需拉新（`*gdsearch_aredl_update` 传 `force=True` 强制刷新，`offline=True` 仅读本地缓存）。 |
| **NLW** | *Non-Listworthy Extreme Demons* | Google 表格：未进传统 Top 150 的极难关分档表，附 `Skillset` 与评论（含 `Low End` 等估分、`Pending` 与 `Fuck` 特殊分区） | `updater/jobs/nlw.py` + `api/nlwapi.py`；共用 `sheet_table.py` 抓取框架。 |
| **LW** | *Listworthy Extreme Demons* | Google 表格：够格进 Demonlist 主榜的极难关 8 档表 | `updater/jobs/lw.py` + `api/nlwapi.py`。 |
| **IDS** | *Insane Demon Spreadsheet* | Google 表格：`Insane Demon` 分档表（注意不是 8–9★ 普通 Insane） | `updater/jobs/ids.py` + `api/nlwapi.py`。 |
| **HDS** | *Hard Demon Spreadsheet* | Google 表格：`Hard Demon` 分档表（含底端 `Demote` 与 `Wall Of Shame`） | `updater/jobs/hds.py` + `api/nlwapi.py`。 |

### Classic 非 Extreme Top 150 子榜（注意区分 `*DS` 与 `*DL`）

- **`*DS`（Spreadsheet）** 是按档位归类的全量分档表（上千关），**`*DL`（Demon List）** 是只排各自难度最难前 `150` 名的线性榜：
  - **IDL**：*Insane Demon List*（`updater/jobs/idl.py`）
  - **HDL** / **MDL** / **EDL**：*Hard / Medium / Easy Demon List*（`updater/jobs/lists.py` + `api/listsapi.py`；注意 `EDL` 是 **Easy** Demon List，不是 Extreme）

### Platformer 与音频来源

| 缩写 | 全称 / 来源 | 作用与区别 | 本插件实现位置与要点 |
| --- | --- | --- | --- |
| **AREPL** | *All Rated Extreme Platformer List* (`aredl.net`) | 平台模式版 `AREDL`，仅收官方已加星的平台极难恶魔 | `api/aredlapi.py`（与 AREDL 同模块管理）。 |
| **Plat** | *Platinfo Platformer Chart* + **TPL** + **Pemonlist** | 平台综合分档表（`1 - BEGINNER` 至 `13 - TERRIFYING`）；**`TPL`**（*The Platformer List*）同时收 **Rated + Unrated**，**`Pemonlist`** 仅收 **已 Rated** 平台恶魔 | `updater/jobs/{tpl,pemonlist,platdiff,platbatch}.py` → `data/plat_combined.json`，`api/platapi.py` 读取。三路全部成功才执行 `platbatch`。 |
| **SFH** | *Song File Hub* (`songfilehub.com`) | 索引 **NONG**（*Not On Newgrounds*）替换音源下载链接 | `updater/jobs/sfh.py` → `data/nong_index.json`。 |
| **Unrated 白名单** | 仓库手写维护 | 收录知名 Unrated 关（Challenge / ILL / 未加星极难等）及自定义 `note`，补充 `*gdsearch` 命中与卡片附注 | `api/unratedlevels.py` → `data/unrated_levels.json`（唯一随仓库入库的 `data/*.json`）。 |
| **Boomlings 统计与索引** | 官方服务器实时分页 | `demon_totals` 存 Classic/Plat 十档总数（`*gdprofile` Collection 分母）；`rated_plat` 存全量 Rated Plat Demon 逐关 ID/难度（7 天周更）；`recent_demons` 每小时增量补齐近期新加星 Demon | `updater/jobs/{demon_totals,rated_plat,recent_demons}.py` + `api/{demon_totals,rated_plat,recent_demons}.py`。 |
| **人工评级修正表** | 代码内维护 | 少量已核实降魔/改评级关卡的权威覆盖（如 Luster `71681909`、Smetana `74593535`），仅供本机器人内部消费，非下游 JSON 快照 | `api/difficulty.py::CORRECTIONS`。 |

## 4. 容易混淆的通用概念

- **2P 关卡判定口径（Classic 与 Plat 严格分离）**：
  - **Classic**：以 `GDDL` 2P 快照（`data/gddl_two_player_ids.json`）与 `AREDL` 2P 榜单（`aredl_two_player_dict`）为准，不混入 `AREPL` 或 `Plat` 表的 2P 标记。
  - **Platformer（Plat）**：**仅以 `gdaccount/models/profile_model.py::PLAT_TWO_PLAYER_IDS` 手写白名单为准**（`114697399 Ambidexter`、`151848388 Tethered`、`99076862 Ice Climbers`、`115368094 ENTANGLEMENT`）。**禁止**使用 `AREPL` 的 `two_player` 字段（如 `127617498 YOU` 并非 2P 关，系上游误标），也不使用 `GDDL` 2P 快照或 `plat_combined.json` 派生名自动推断 Plat 2P。
  - **`Ambidexter`（`114697399`）特判**：Plat 2P 极少见，Solo 沿用主词条排名与难度，默认 Duo（2P）特判使用 `Ambidexter (2P)` 的派生分档（`5 - TOUGH`），不借用 Solo 的 AREPL / Pemonlist / TPL 排名；其余白名单 Plat 2P 关在默认 Duo 下暂无独立分档，不借用 Solo 排名。
- **`Publisher` ≠ `Creator` ≠ `Verifier`**：多人合作关（Megacollab）有很多装饰/布局作者（常简写为 `作者 & more`），但 GD 服务器上只挂 1 个上传账号（`Publisher`，常由主持或代发号上传），`Verifier` 则是首通验证者。
- **跨表重复与默认身份**：默认主键是游戏内关卡 ID。同一关卡往往同时出现在 `GDDL`、`AREDL`、`Rated+`、`NLW`、`IDL` 等多张表里，聚合查询（`services/search.py`）和渲染视图模型（`render/viewmodel.py`）按 ID 汇聚各源字段，不可把各源条目数直接相加。
## recent_demons.json 发布者字段

`levels[]` 的 `creator_name` 保留游戏内发布者用户名大小写，`creator_id` 是游戏内 User ID，`account_id` 是账号 ID（未注册为 0）。三者均来自同页 Boomlings 响应。旧记录随正常回扫补齐，缺失时用户名为空字符串、ID 为 null。

## 5. 对下游网站（`gd-search`）的数据契约提醒

`gdlevelsearch/data/*.json`（尤其 `gddl_levels.json`、`plat_combined.json`、`nlw/ids/lw/hds_levels.json`、`idl/hdl/mdl/edl.json`、`ratedplus.json`、`nong_index.json`）不仅供本机器人读取，还作为独立网站项目 `gd-search` 的上游快照数据源。改动快照文件名、顶层包装或已有字段拼写（例如 `gddl_levels.json` 是含 `levels` 数组的对象，每行 `id` 为游戏内数值 ID，主快照不混入 2P 条目）前，必须同步确认 `gd-search` 兼容。

`updater/paths.py` 的 `PUBLISHED_FILES` 只界定 Bot 的暂存发布范围。AREDL、AREPL 由 `api/aredlapi.py` 独立校验并原子写入，`recent_demons.json` 是网站近期关卡索引的可选输入。网站实际读取的源、字段校验与摘要投影以 `gd-search` 仓库 `scripts/export_snapshots.py` 的 `SOURCES`、`read_snapshot` 和 `GDDL_FIELDS` 为准（核对提交 `cb7f5ce`）。变更快照格式时用该导出器验证受影响的源。
