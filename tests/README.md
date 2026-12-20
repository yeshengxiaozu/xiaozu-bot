# 测试说明

## 文件一览

| 文件 | 测什么 |
| --- | --- |
| `test_harness_smoke.py` | 脚手架本身：nonebot 初始化、fixture、断网守卫 |
| `test_adapter_compat.py` | OneBot V11 / QQ 适配器兼容层与富媒体上传 |
| `test_env_loading.py` | `utils/env.py` 与 `bot.py` 环境变量加载 |
| `test_http.py` | `utils/http_client.py` 传输策略、重试与密钥脱敏 |
| `test_args_parser.py` / `test_gd_args.py` | 通用参数与 GD 命令参数解析 |
| `test_json_storage.py` / `test_json_storage_sweep.py` | `utils/json_storage.py`、清扫节流与 Redis 迁移脚本 |
| `test_gdapi.py` | `gdlevelsearch/api/gdapi.py`（GD 官方服务器协议解析） |
| `test_gd_sources.py` / `test_listsapi.py` / `test_nlw_name_index.py` | GDDL / NLW / plat / rated+ / lists / icons / dailydemon 数据源与索引 |
| `test_gd_resilience.py` | 离线回退、代理与外部故障韧性 |
| `test_search_and_ratings.py` | `commands/fullsearch.py` / `commands/ratings.py` 分页会话 |
| `test_gdlevelsearch_entry.py` | `gdlevelsearch/__init__.py`：`search_by_name`、`reload_all`、各命令 handler |
| `test_gdsearch_manage.py` | `*gdsearch_manage` / `*gdsearch_status` 管理与后台重建 |
| `test_draw.py` | `gdlevelsearch/render/draw.py` 纯函数与 `_fetch_thumbnail` |
| `test_updater.py` / `test_updater_isolation.py` / `test_gddl_store_update.py` | `gdlevelsearch/updater/` 抓取流水线、依赖隔离与 GDDL 快照刷新 |
| `test_small_plugins.py` | jrrp / joy / roulette / zhua / say / ai / guess |
| `test_help.py` | `xiaozubot_help` 命令表、隐藏分类与 handler |
| `test_audit_scripts.py` | 离线审计脚本与源码密钥扫描守卫 |

## 运行命令

在仓库根目录执行（`conftest.py` 使用 `~none` driver，无需 fastapi driver）：

```bash
python -m pytest tests -q
python -m pytest tests -q -x
python -m pytest tests -q -m "not slow"
python -m pytest tests --cov=xiaozu_bot --cov-report=term-missing
```

## `conftest.py` 导入期行为与常量

收集测试前，`tests/conftest.py` 在模块级把仓库根目录加入 `sys.path`、调用一次 `nonebot.init(driver="~none", ...)`（插件 import 期就需要），并把 loguru 降噪到 WARNING 以上。配置写死不读 `.env`，按需 `from tests.conftest import SUPERUSER_ID`：

`COMMAND_START={"*"}` | `COMMAND_SEP={"."}` | `SUPERUSER_ID="10000"` | `BOT_SELF_ID="10001"` | `DEFAULT_USER_ID=12345` | `DEFAULT_GROUP_ID=67890` | `DEFAULT_TIME=1700000000`

## 常用 Fixture

- **存储**：`json_redis`（落在 `tmp_path/storage.json`）、`make_json_redis(name, initial=...)`、`patch_storage(module, initial=...)`（替换插件模块级 `r` 并在测后还原，避免污染 `data/`）。
- **事件与 Bot**：`make_group_event(text, ...)`、`make_private_event(text, ...)`、`onebot_adapter`、`fake_bot`（记录 `.calls` / `.called_apis`，用 `.api_results` 预设返回值）。
- **网络**：
  - `no_network`（**autouse**）：分四层拦死真实出网——① `requests` / `httpx` transport；② `http.client`（含 `urllib`/`httplib2`，不放行环回防代理穿透）；③ 清代理环境变量并禁用 `urllib.request.getproxies`；④ 裸 socket（仅放行环回，保 Windows ProactorEventLoop self-pipe）。勿改 `no_network`，模拟请求一律用桩。
  - `stub_requests` / `stub_httpx` + `make_response` / `make_httpx_response`：URL 先全等再子串匹配；未登记直接抛 `NetworkBlocked`；返回值放异常实例可测错误分支。
- **其他**：`seeded_random(seed)`（部分插件 import 期无参播种，测随机前先调）、`repo_root`。

```python
def test_aredl(stub_requests, make_response):
    stub_requests.get("https://api.aredl.net/v2/api/aredl/levels", make_response(json_data=[...]))
    ...

async def test_ai(stub_httpx):
    stub_httpx.post("/v1/chat/completions", httpx.Response(200, json={...}))
```

## 编写与目录约定

- **离线与隔离**：不联网、不写工作区（只写 `tmp_path`）、不依赖真实时钟 / 执行顺序 / 未播种随机。
- **目录**：`tests/` 是包，新建子目录顺手加 `__init__.py` 防止同名测试文件收集冲突。
- **pytest 配置**（`pyproject.toml`）：`asyncio_mode = "auto"`（`async def test_xxx` 无需装饰器）、`asyncio_default_fixture_loop_scope = "function"`、已登记 `slow` / `integration` / `updater` markers。
