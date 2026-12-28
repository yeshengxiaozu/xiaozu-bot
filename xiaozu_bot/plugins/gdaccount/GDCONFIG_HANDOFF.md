# gdconfig 与 Mod v1.0.0 交接 · 2026-12-29

先读 [三仓总交接](file:///D:/Code/gdaccount-mod/docs/PHASE5.md) 和 [Server 部署记录](file:///D:/Code/gdaccount-server/docs/PROGRESS.md)。Server v0.11.0 上线后已更新 Mac 正式 Bot。下方 12 月 28 日的记录只覆盖 Phase 0。

## 2026-12-29 已部署增量

逐文件比对后只替换 gdaccount 下的 __init__.py、config_command.py、profile_source.py、save.py。旧文件保存在 `~/bot-backups/gdaccount-p5-20261229-020319`。重启后插件加载、QQ 连接正常，4 份顶层 JSON 校验一致。保留生产主题、渲染和环境配置。

- **先 Server 后 Bot。** 撤销排除时需还原原生通关前的普通 PB，含 0。自动生成的 restore:0 等命令依赖新 Server 同时处理 excluded=false 和 normal=0，必要时先撤销 Solo。普通 restore 仍清除修正。详见 [配置规则](PROFILE_SETTINGS.md)。
- 修正遇 409 重新读取一次单关，不自动重试写入。B50 发送前复核选档及版本，失败提示“错误：用户在中途修改了档案”。存档解析优先兼容异常文本，账号 ID 损坏时拒绝误认游客。
- 本轮 Windows 相关测试 142 项通过，包含本地 Server 临时库。下方 165/164 是上一轮不同范围的记录。本轮复跑用 Bot 根目录 PowerShell。

~~~powershell
$env:GD_TEST_SERVER_ROOT='D:\Code\gdaccount-server'
.venv/Scripts/python.exe -B -m pytest -p no:cacheprovider -q tests/test_gdconfig.py tests/test_gdb50.py tests/test_gdaccount.py tests/test_gdaccount_model.py tests/test_gdprofile_model.py --tb=short
~~~

- *gdprogress、Activity 新展示和 k146 自动归日延后。

## Phase 0 部署记录 · 2026-12-28

### 已上线行为

- 私聊发送 `*gdconfig` 查看展示模式、两侧 Hardest、全部生效的排除、普通 PB 和 Solo。手选只在 Hardest 栏显示。相同原关合并，长列表分条，末尾保留帮助入口。
- 选定即生效，重名保留编号选择。反馈使用「执行以下以撤销更改：」，按顺序列出恢复原状态的命令。恢复旧 PB 兼容 0。通关、Solo 与手选若联动清除，按顺序恢复。撤销 Solo 用 `*gdconfig 2p duo <关卡>`。不开放练习 PB 编辑。
- `bot/query` 与 `bot/changes` 的 corrections 全量替换，completed 是增量，excluded 全量替换。档案修正不改原始成绩。后续进度上传不能自行取消修正。默认 Duo，显式 Solo 按对应榜单。配对确认与导入同意继续保留。

### 发布核验

Mac 的 ~/xiaozu-bot 于北京时间 21:42 更新。只替换 gdaccount 下 __init__.py、b50.py、config_command.py、profile_command.py、profile_model.py、profile_source.py、read_model.py、save.py 及 xiaozubot_help/commands.py。备份 ~/bot-backups/gdconfig-20261228-214219。逐文件核验一致。生产已有的 profile_render.py、特殊主题、环境和真实数据保留。launchd 服务 com.xiaozu.bot 已重启，gdaccount 加载成功，QQ 已连接，档案目录顶层 JSON 校验一致。未向真实玩家发命令或写入测试修正。

Windows 165 项通过，含 Server v0.10.0 实际代码和临时 SQLite 跨仓测试。Mac 生产副本 164 项通过，因无 Server 检出跳过该跨仓测试。Bot 仓库本地修改尚未提交，生产机器也有独立修改，切勿整仓覆盖。

## 回归

在 Bot 根目录运行。跨仓项需要本地 Server 及测试依赖。

```powershell
$env:GD_TEST_SERVER_ROOT='D:/Code/gdaccount-server'
.\.venv\Scripts\python.exe -m pytest tests/test_gdconfig.py tests/test_gdprofile_model.py tests/test_gdaccount.py tests/test_gdaccount_model.py tests/test_gdb50.py tests/test_gddl_store_update.py tests/test_help.py -q
.\.venv\Scripts\ruff.exe check .
```
