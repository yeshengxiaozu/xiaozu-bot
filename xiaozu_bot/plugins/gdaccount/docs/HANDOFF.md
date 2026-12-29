# GD 个人档案 · Bot 维护交接

[命令说明](../README.md) · [配置与修正](PROFILE_SETTINGS.md) · [主页与活动设计](PROFILE.md) · [进度卡与周报](PROGRESS.md) · [功能 TODO](TODO.md) · [三仓交接](file:///D:/Code/gdaccount-mod/docs/HANDOFF.md) · [Server 部署记录](file:///D:/Code/gdaccount-server/docs/PROGRESS.md)

## 当前状态

本地已联调，尚未上线，见 [v1.1.0 跨仓交接](V1.1.0.md) 和 [Bot 分工](TODO.md)。Bot 当前功能基线 `3f3b00a` 已推送并部署，按 ID 手选 Hardest 已能保存名称和模式，旧记录已补全。Mac 该次 GDAccount 备份为 `~/bot-backups/hardest-20261229-175756`，上一次工作树整理备份为 `~/bot-backups/main-sync-20261229-174352`。

2026-12-29，Server v0.11.0 和 Mac 正式 Bot 已部署，Mod v1.0.0 已发布。Bot 主分支已包含目录重构、Activity A1–A5、Plat 统一排行、官方 Rated Plat Demon 索引及 `*gdprogress` 二合一。线上 `*help` 与主分支统一公开 `*gdprogress`，搜关彩蛋主题随源码维护。Mac 部署前检查工作树并备份配置和玩家档案，工作树干净时用 `git pull --ff-only` 更新，重启后核对 QQ 连接和档案。

静态主页与 `*gdprogress` 二合一（单关进度卡 + 7 日进度周报）已实现；主页七日活动默认开关仍暂缓，`k146` 自动归日因无法做到完全可靠无限期搁置。关卡 71681909 的历史评级差异及活动口径定案见[主页维护记录](PROFILE.md)。

## 2026-12-29 插件目录重构（已验活并部署）

已按下方分组迁移全部 15 个模块，根目录仅保留 `__init__.py`（以及原位的 `data/`、`resources/`、`docs/`），命令、协议与既有档案格式不变。

| 目录 | 模块 |
| --- | --- |
| commands/ | `__init__`、`profile_command`、`progress_command`、`config_command`、`b50`、`pairing` |
| models/ | `__init__`、`profile_model`、`profile_activity`、`plat_ranking`、`progress_model`、`read_model` |
| render/ | `__init__`、`profile_render`、`progress_render`、`b50_render` |
| services/ | `__init__`、`remote`、`network`、`profile_source`、`save` |
| storage/ | `__init__`、`state`、`config_store` |

- 已将 7 处基于 `__file__` 的路径改为 `Path(__file__).resolve().parents[1]`，核对指向 `gdaccount/data/` 和 `gdaccount/resources/`，并用临时合成旧档验证 `AccountStore`、`Selections`、`RemoteIndex`、`PreferenceStore` 读取正常。
- 已修复 `.gitignore` 中 `models/` 误忽略 `gdaccount/models/__init__.py` 的问题（改为 `/models/`）。
- 已更新 `tests/`、`scripts/audit_gd_history.py`、`gdlevelsearch/DOMAIN.md` 与本目录文档路径，并将 `GDPROFILE_HANDOFF.md` 旧注释引用改为 `docs/PROFILE.md`。
- 已通过 174 项相关回归（含本地 Server 临时库）、241 项 `test_audit_scripts.py` + `test_gdlevelsearch_entry.py`、`ruff check .`、`audit_gd_history.py --help` 及离线 `~none` 插件加载校验（13 个 matcher）。
- 2026-12-29 15:13 已完成本地 `.env` 验活与 Mac 生产部署（备份 `~/bot-backups/gdaccount-deploy-20261229-151256`）：完成目录重构并清理 15 个旧顶层 `.py` 与 3 份旧顶层文档；保留生产 `b50_render.py`（迁入 `render/b50_render.py`）、`profile_render.py`（`min_pill` + JPEG q=93）、`gdlevelsearch/render/` 自定义主题与线上 `xiaozubot_help/commands.py`（暂不在 `*help` 公开 `*gdprogress`）；4 份玩家 JSON 校验一致，`com.xiaozu.bot` 重启后 QQ 建连正常。下次 03:00 主更新或手动 `*gdsearch_update` 将用新版 `platbatch.py` 刷新生产 `plat_combined.json`。

## 2026-12-29 已部署增量

逐文件比对后只替换 gdaccount 下的 __init__.py、config_command.py、profile_source.py、save.py。旧文件保存在 `~/bot-backups/gdaccount-p5-20261229-020319`。重启后插件加载、QQ 连接正常，4 份顶层 JSON 校验一致。保留生产主题、渲染和环境配置。

- **先 Server 后 Bot。** 撤销排除时需还原原生通关前的普通 PB，含 0。自动生成的 restore:0 等命令依赖新 Server 同时处理 excluded=false 和 normal=0，必要时先撤销 Solo。普通 restore 仍清除修正。详见 [配置规则](PROFILE_SETTINGS.md)。
- 修正遇 409 重新读取一次单关，不自动重试写入。B50 发送前复核选档及版本，失败提示“错误：用户在中途修改了档案”。存档解析优先兼容异常文本，账号 ID 损坏时拒绝误认游客。
- 本轮 Windows 相关测试 142 项通过，包含本地 Server 临时库。在 Bot 根目录用 PowerShell 复跑。

~~~powershell
$env:GD_TEST_SERVER_ROOT='D:\Code\gdaccount-server'
.venv/Scripts/python.exe -B -m pytest -p no:cacheprovider -q tests/test_gdconfig.py tests/test_gdb50.py tests/test_gdaccount.py tests/test_gdaccount_model.py tests/test_gdprofile_model.py --tb=short
~~~

## 扩展回归

在 Bot 根目录运行。跨仓项需要本地 Server 及测试依赖。

```powershell
$env:GD_TEST_SERVER_ROOT='D:/Code/gdaccount-server'
.\.venv\Scripts\python.exe -m pytest tests/test_gdconfig.py tests/test_gdprofile_model.py tests/test_gdaccount.py tests/test_gdaccount_model.py tests/test_gdb50.py tests/test_gddl_store_update.py tests/test_help.py -q
.\.venv\Scripts\ruff.exe check .
```

## 生产与回滚索引

Mac 目录 `~/xiaozu-bot`，用户服务 `com.xiaozu.bot`。最新备份见上方部署记录。旧备份仅用于追溯，恢复前核对后续修改，保留真实档案和选档。

- 2026-12-28 配置上线备份在 `~/bot-backups/gdconfig-20261228-214219`。
- 2026-12-27 主页和外观修复在 `~/gdprofile-rollout.h2x7kod7/` 及其 `avatar/` 下。按 `check/manifest.json`、`before.json` 和 `original/` 区分新增与替换文件。
