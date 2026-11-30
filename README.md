# xiaozu-bot

[![CI](https://github.com/yeshengxiaozu/xiaozu-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/yeshengxiaozu/xiaozu-bot/actions/workflows/ci.yml)

跑在 [NoneBot 2](https://nonebot.dev) 上的个人 QQ 机器人。核心是 Geometry Dash 关卡检索，
其余是群里用得上的小玩具：AI 聊天、语音、猜图、抓图、人品。

> 这是给自己挂着用的，不少逻辑（榜单来源、出图样式）只针对 Geometry Dash。
> 想拿它当 NoneBot 插件样例看也行，除了 `gdlevelsearch` 之外插件都不长。

## 功能

- **GD 关卡检索（`gdlevelsearch`）**：把 AREDL / GDDL / NLW / IDS / LW / HDS / plat chart /
  pointercrate（rated+）几个榜单合一建索引，本地查不到就直连 GD 官方服务器兜底，结果渲染成
  一张图发出去；缓存落盘、每天自动更新。
- **AI 聊天（`ai`）**：接本地 OpenAI 兼容接口（默认 `http://127.0.0.1:1234`），多轮上下文。
- **语音（`say`）**：`mlx_audio` 合成语音，只支持 Apple Silicon。
- **猜图（`guess`）**、**抓图（`zhua`）**、**每日人品（`jrrp`）**、**杂项（`joy`）**、
  **帮助（`xiaozubot_help`）**。
- `roulette` 只剩 `*map`（随机来张地图）和 `*random`（从给的选项里挑一个）；
  轮盘和蓝莓经济已经删了。

## 安装

要求 Python 3.10+。

```bash
python -m pip install -e .
# 可选
python -m pip install -e ".[tts]"      # say 用的 mlx_audio，仅 Apple Silicon
python -m pip install -e ".[migrate]"  # 只有从旧 Redis 迁数据时才要
```

不再依赖 Redis——持久化改用 `JsonRedis`（`xiaozu_bot/utils/json_storage.py`），数据落在
各插件的 `data/storage.json`。从 Redis 迁移时先停止机器人，避免并发写入；
`--force` 会将迁移数据合并到已有文件，迁移失败时 Redis 源数据仍会保留。

## 跑起来

```bash
python bot.py
```

需要自动重载时，先安装 `nb-cli`，再运行 `nb run --reload`。

GDDL 在线访问不要求密钥；如需使用自己的密钥，可以设置 `GDDL_API_KEY`。
Google Sheets 更新任务需要 `GOOGLE_SHEETS_API_KEY`，未配置时相关更新任务会失败，
但已保存的本地快照仍可使用。
历史版本中暴露过的密钥必须在服务商侧吊销并轮换，删除当前代码不能撤销历史泄露。

### 在远端配置 API 密钥

配置后，这两个键从**进程环境变量**读取（GDDL 密钥可省略）；单独写进 NoneBot 的 `.env` 并不保证
`os.getenv` 能读到。不要把真实密钥提交到 Git 或贴进日志、聊天。

临时启动（只对当前 shell 和它启动的进程生效）：

```bash
# 可选：export GDDL_API_KEY='你的GDDL密钥'
export GOOGLE_SHEETS_API_KEY='你的Google密钥'
python bot.py
# 同一 shell 下运行更新器也会继承这两个变量
# python scripts/run_updater.py
```

持久化可在服务器新建仅自己可读的文件，例如 `~/.config/xiaozu-bot/keys.env`，
内容为下面两行（用编辑器替换值，不要把真实值写进 shell 历史）：

```text
# 可选：GDDL_API_KEY='你的GDDL密钥'
GOOGLE_SHEETS_API_KEY='你的Google密钥'
```

先用 `mkdir -p ~/.config/xiaozu-bot` 创建目录并用编辑器保存该文件，然后：

```bash
chmod 700 ~/.config/xiaozu-bot
chmod 600 ~/.config/xiaozu-bot/keys.env
set -a
. ~/.config/xiaozu-bot/keys.env
set +a
python bot.py
```

只 `source` 自己信任的文件，shell 会执行其中内容。若用 systemd 管理机器人，
在服务的 `[Service]` 中添加 `EnvironmentFile=/绝对路径/keys.env`，确认运行服务的
用户有读取权限，然后执行 `systemctl daemon-reload` 并重启对应服务。systemd 的
EnvironmentFile 语法不是 shell；使用简单的 `KEY=值`，不要写 shell 命令。
单独运行更新器时也要导入环境。轮换后更新文件并重启机器人。

## 常用命令

命令前缀按你的配置来。

| 命令 | 作用 |
| --- | --- |
| `ai <文本>` | 和本地 LLM 聊 |
| `say <文本>` | 文本转语音发出去 |
| `gdsearch <id/name>` | 查关卡（本地榜单 + GD 官方服务器）；纯数字会同时按 ID 和名称查，两边都命中就都显示 |
| `gdfullsearch <关键词> [-a] [-d 难度] [-u 难度]` | 直连 GD 服务器搜；`-a` 连未评级，`-d` 只搜 demon，`-u` 只搜非 demon |
| `gdratings <名或id> [-s 排序] [-asc] [-v]` | 看这关在 GDDL 上各人提交的 tier / enjoyment；数字名称冲突时用 `id:关卡ID` |
| `aredlrank <排名>` / `aredlrank <边界1> <边界2>` | 直接出 AREDL 上该排名的关卡图；给两个数字则在两者之间随机抽一个排名（顺序不限） |
| `guess_start` / `guess_giveup` | 猜图小游戏 |
| `zhua` | 随机抓图 |
| `jrrp` | 今日人品 |

`gdfullsearch` / `gdratings` 结果分页：输序号选中、`n` 下一页、`p` 上一页、`结束` 取消。

## 配置与外部依赖

- 本地 LLM 地址、各插件开关走环境变量 / 配置文件；密钥别明文提交。
- OneBot V11 与 QQ 两个适配器都注册了，图片、音频等媒体发送统一走
  `xiaozu_bot/utils/adapter_compat.py`。
- 出图依赖 `nonebot_plugin_htmlkit`。

## 目录

- 插件：`xiaozu_bot/plugins`
- GD 关卡缓存：`xiaozu_bot/plugins/gdlevelsearch/data`
- 猜图题库 / 抓图图库：`guess/data`、`zhua/data`（需自备，已 gitignore）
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
