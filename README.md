# xiaozu-bot

[![CI](https://github.com/yeshengxiaozu/xiaozu-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/yeshengxiaozu/xiaozu-bot/actions/workflows/ci.yml)

跑在 [NoneBot 2](https://nonebot.dev) 上的个人 QQ 机器人。核心是 Geometry Dash 关卡检索，
其余是群里用得上的小玩具：AI 聊天、语音、猜图、抓图、人品。

> 这是给自己挂着用的，不少逻辑（榜单来源、出图样式）只针对 Geometry Dash。
> 想拿它当 NoneBot 插件样例看也行，除了 `gdlevelsearch` 之外插件都不长。

## 功能

- **GD 关卡检索（`gdlevelsearch`）**：把 AREDL / GDDL / NLW / IDS / LW / HDS / plat chart /
  pointercrate（rated+）等榜单合一建索引；按 ID 查不到时直连 GD 官方服务器兜底（名称搜索默认只查本地榜单与 GDDL，是否直连官方服务器由 `GDAPI_NAME_SEARCH_ENABLED` 控制），结果渲染成一张图发出去；缓存落盘并定时自动更新。
- **GD 个人档案（`gdaccount`）**：支持 QQ 好友私聊导入 `CCGameManager.dat` 或本机 Mod 同步，提供个人主页（`*gdprofile`）、单关进度与周报（`*gdprogress`）、Demon B50（`*gdb50`）、搜关进度与硬币标注及推关排重；详见 [gdaccount/README.md](xiaozu_bot/plugins/gdaccount/README.md)。
- **AI 聊天（`ai`）**：接本地 OpenAI 兼容接口（默认 `http://127.0.0.1:1234`），按群/私聊隔离的多轮上下文。
- **语音（`say`）**：`mlx_audio` 合成语音，只支持 Apple Silicon；模型按需加载，空闲 20 分钟自动卸载回收内存。
- **猜图（`guess`）**、**抓图（`zhua`）**、**每日人品（`jrrp`）**、**杂项（`joy`）**、
  **帮助（`xiaozubot_help`）**。
- `roulette` 只剩 `*map`（随机来张地图）和 `*random`（从给的选项里挑一个）；
  轮盘功能已下线。

## 安装

要求 Python 3.10+。

```bash
python -m pip install -e .
# 可选
python -m pip install -e ".[tts]"      # say 用的 mlx_audio，仅 Apple Silicon
```

各插件用独立的标准 JSON 数据模型，运行时无需 Redis。状态文件为各插件的 `data/state.json`（`gdaccount` 另有分片与选档/偏好文件），旧版 `storage.json` 不再自动导入。`gdaccount` 仍可读取分片前的单文件 `state.json`，下次写入时自动转为分片。备份与状态说明见 [维护手册](MAINTAINING.md#插件状态与备份)。

## 配置

`.env` 里除了 NoneBot 自己的 `SUPERUSERS`、`COMMAND_START`，还要看用哪些功能：

| 变量 | 缺了会怎样 |
| --- | --- |
| `GDDL_API_KEY` | **可以不配**：GDDL 的读接口目前免鉴权（实测不带 key 返回 200）。配了才会在请求里带 `Authorization`，留给以后要求 key 或给配额的情况 |
| `GOOGLE_SHEETS_API_KEY` | 榜单表格抓取直接报错，`run_updater.py` 里 `nlw` / `ids` / `lw` / `hds` / `platdiff`（及其下游 `platbatch`）会失败，其它任务照常发布 |
| `GDAPI_NAME_SEARCH_ENABLED` | **可以不配**：默认为 `False`（名称搜索和候选难度补全不请求官方 GD 服务器）。设成 `true` / `1` / `yes` / `on` 才启用，按 ID 查询不受此开关影响。显式调用 `*gdfullsearch` 始终直连官方 GD 服务器 |
| `PROHIBITED_GROUPS` | **可以不配**：不配时沿用默认的那一个禁用群（`ai` / `joy` / `say` 共用）。写成 JSON 数组，值必须是 QQ `group_openid`：`PROHIBITED_GROUPS=["81E7771CC0429DD4FE726EC2B0234D0E"]`。写 `[]` 才会全部解禁 |
| `GD_PROFILE_URL` / `GD_BOT_TOKEN` | **可以不配**：`gdaccount` 连接同步档案服务时才需要，详见 [gdaccount/README.md](xiaozu_bot/plugins/gdaccount/README.md) |

`GDDL_API_KEY`、`GOOGLE_SHEETS_API_KEY` 与 `GD_BOT_TOKEN` 均只在运行时从环境变量读，源码里没有任何回退值。

**注意优先级**：真实环境变量优先于 `.env`（dotenv 不覆盖已存在的变量）。系统里
已经用 `setx` 设过同名变量时，改 `.env` 是不生效的 —— 要改就改系统那份，或者先
删掉它。`python scripts/run_updater.py` 这类独立脚本也会自己读一次 `.env`，规则相同。

## 跑起来

```bash
python bot.py
# 想用 nb-cli 的热重载，先 pip install nb-cli，再：
# nb run --reload
```

## 常用命令

命令前缀按你的配置来。

| 命令 | 作用 |
| --- | --- |
| `ai <文本>` | 和本地 LLM 聊 |
| `say <文本>` | 文本转语音发出去 |
| `gdprofile` / `gdprogress` / `gdconfig` / `gdimport` / `gdaccinfo` / `gdlogout` / `gdlink`（`gdbind`、`gdpair`） / `gdprofiles` / `gduse` / `gdunlink` | [GD 个人档案](xiaozu_bot/plugins/gdaccount/README.md)（QQ 好友私聊导入或本机 Mod 同步），支持个人主页、进度卡/周报、展示配置、搜关进度标注与 `*gd随机推关 -u` 排除已通关 |
| `gdb50` | 本人 Demon 成绩单，旧版 B35 + 2.2 起 B15，按 AREDL 名次与 GDDL Tier 排序 |
| `gdsearch <id/name>` | 查关卡（本地榜单 + GDDL，按 ID 直连官方服务器）；纯数字会同时按 ID 和名称查，两边都命中就都显示 |
| `gdfullsearch <关键词> [-a] [-d 难度] [-u 难度]` | 直连 GD 服务器搜；`-a` 连未评级，`-d` 只搜 demon，`-u` 只搜非 demon |
| `gdratings <名或id> [-s 排序] [-asc\|-desc] [-v]` | 看这关在 GDDL 上各人提交的 tier / enjoyment。数字既是 ID 又是另一关的名字时会列出候选，用 `id:关卡ID` 指定按 ID 查 |
| `gd随机推关 <最低tier> [最高tier] [最低enj] [最高enj] [-d 难度] [-u]` / `plat随机推关 [tier]` | 按条件随机推关；`*gd随机推关` 加 `-u` 排除当前档案已通关的关卡 |
| `aredlrank <排名>` / `aredlrank <边界1> <边界2>` | 直接出 AREDL 上该排名的关卡图；给两个数字则在两者之间随机抽一个排名（顺序不限） |
| `dailydemon` / `gduser` / `gdicon` / `gdsong` / `references` | 今日关卡、GD 玩家资料/图标、歌曲使用情况与各难度表参考线 |
| `guess_start` / `guess_giveup` | 猜图小游戏 |
| `zhua` / `show` | 随机抓图 / 按名查看 |
| `jrrp` | 今日人品 |

完整公开命令、参数取值与冷却说明以机器人内 `*help`（源码见 [xiaozubot_help/commands.py](xiaozu_bot/plugins/xiaozubot_help/commands.py)）为准。

选择器与分页：`gdsearch` 多候选（30 秒超时）及 `gdfullsearch` 结果均支持回复序号选中；`gdfullsearch` / `gdratings`（2 分钟超时）翻页发 `n`/`下一页` 或 `p`/`上一页`，退出发 `结束`/`取消`。

## 配置与外部依赖

- `ai` 插件的本地接口地址与模型名定义在 `xiaozu_bot/plugins/ai/__init__.py`（默认 `http://127.0.0.1:1234/v1/chat/completions`）；其余跨插件与鉴权配置走 `.env`（密钥别明文提交）。
- OneBot V11 与 QQ 两个适配器都注册了，图片、音频等媒体发送统一走
  `xiaozu_bot/utils/adapter_compat.py`。部分能力限定适配器（如 `gdimport` 仅限 QQ 好友私聊、`PROHIBITED_GROUPS` 仅匹配 QQ `group_openid`）。
- GD 图片使用 Pillow 渲染。

## 目录

- 插件：`xiaozu_bot/plugins`
- GD 关卡缓存：`xiaozu_bot/plugins/gdlevelsearch/data`（缩略图缓存位于 `data/cache/thumbnails`，落盘前校验并预缩放到 `480x270` `.webp`）
- 猜图题库 / 抓图图库：`guess/data`、`zhua/data`（需自备，已 gitignore）；猜图运行时裁图与临时 JPEG 揭晓图位于 `guess/pictures`（答题/认输后即删）
- 临时音频：当前工作目录（`say` 发完即删）

## 开发 / 贡献

- 测试与 CI 怎么查、改什么会红几个用例，看 [MAINTAINING.md](MAINTAINING.md)。
- 项目结构、脚本用法、数据持久化约定，以及 GD 关卡缓存怎么抓怎么发布，看
  [AGENTS.md](AGENTS.md)（其中的「数据更新流程」一节）。单个数据源挂掉只会跳过它的
  直接下游，其余分支照常发布；管理员发 `*gdsearch_status` 可看上一次更新的失败 job 列表。
- 新克隆之后：跑一次 `python scripts/run_updater.py` 生成关卡缓存；`guess` / `zhua` 的
  图库要自己放（仓库里没有，也不影响跑测试）。
- 提 PR 前跑 `python -m pytest` 和 `ruff check .`，确认没带上缓存、`data/` 下的运行时文件
  或密钥。

## License

[MIT](LICENSE.md)
