# GD 个人档案 · 待推进事项

[命令说明](../README.md) · [架构与字段对照](HANDOFF.md) · [主页与活动规则](PROFILE.md) · [进度卡与周报](PROGRESS.md) · [配置与修正](PROFILE_SETTINGS.md)

## 当前未完事项

| 优先级 | 事项 | 现状与下一步 |
| --- | --- | --- |
| 1 | Plat 1–99% 真实样本观察 | Bot（Activity A5 / `*gdprogress`）、Mod v1.0.1+ 与 Server（[核对基线](HANDOFF.md)） 均已支持，待实测 autoscroller 上报样本 |
| 并行 | 主页 Activity 正式开放 | Bot 侧计算与渲染已完成（`include_activity=False` / `show_activity=False` 默认关闭）；开放前须抽样核对真实采样缺口分布并校准非魔 `> 25`、攻坚 `>= 100 Att / >= 20%` 等阈值 |
| 并行 | Collection 在线字段 55 超额 | 有逐关证据的历史降魔保留已实现（见 [PROFILE.md](PROFILE.md)）；纯在线公开资料字段 55 无逐关明细，目前保留 `max(原分母, 分子)` 展示分母保护，不从差额反推具体关卡 |
| 可选 | `*gdprogress` 查询他人进度 | 当前默认仅限本人档案；若未来开放 `@用户 / QQ / GD名` 查询，须先明确隐私与授权边界 |

## 已搁置

- **`k146` 自动归日**：因无法做到完全可靠，已无限期搁置；`*gdprogress` 周报不包含按日活跃柱图。
