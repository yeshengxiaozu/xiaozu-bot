# 一个人怎么维护这套测试和 CI

这份文档是写给「半年后的你」的：那时候你已经忘了这套东西是怎么搭起来的，
只想赶紧把手上的改动推上去。

**先记住一句话**：测试是给你省事的，不是给你添堵的。
**哪条测试开始给你添堵，就删掉它** —— 具体哪些能删、怎么删，见第 3、5 节。

---

## 1. CI 红了怎么办

打开 GitHub 上那次 run，看是哪个 job 红的，然后对号入座：

### 「测试 (Python 3.x)」红了

最常见，说明真的有用例挂了。本地复现：

```bash
python -m pytest tests -q
```

本地也红 → 照第 2 节的表查你改了什么。
本地绿、CI 红 → 大概率是版本差异（本地是 3.10，CI 还跑 3.13），
按第 6 节起一个 3.13 环境再跑一遍。

也可能是**本地有 CI 没有的运行时数据**。典型例子是 `zhua` 的图库：
`xiaozu_bot/plugins/zhua/data/` 里的图片被 `.gitignore` 挡着，干净检出里一张都没有，
但开发机上有。`TestZhuaCommand` 因此统一用 `tmp_path` 造的假图库跑命令；
只有「`descriptions` 的键是否都对应真实文件」那一条会在没图时跳过 ——
它守的是部署数据本身的错别字，本地有图时才测得到，不该让 CI 跟着红。

### 「测试」里的「干净检出守卫」红了

它在说：**有文件被创建出来，而 `.gitignore` 没盖住它**。
上面会打出 `git status --porcelain` 的结果，那就是清单。

- 新加的插件建了自己的 `data/` → 已经被 `xiaozu_bot/plugins/*/data/` 这条通配规则盖住了，
  不该红。如果还是红了，说明产物落在别的位置，把那个位置加进 `.gitignore`。
  （例外：手写数据要入库，见 `.gitignore` 末尾那条 `!` 规则。）
- 你给 pytest 加了新的报告参数（`--junitxml=xxx.xml` 之类）→ 把产物加进 `.gitignore`。
- 某个用例往仓库里写东西了 → 改成写 `tmp_path`（见第 5 节）。

### 「测试」里的收集阶段就失败了

日志里会有一整段 traceback（这一步专门保证了会把日志打出来）。
几乎总是**某个插件 import 不动**：改坏了语法、少了依赖、
或者插件的 `Config` 加了个必填字段但没给默认值。
本地复现：

```bash
python -m pytest tests --collect-only -q
```

### 「Lint (ruff)」红了

**存量已经清到 0 了，所以它红 = 你这次改动引入的**，不是历史遗留。
本地复现和修：

```bash
ruff check .          # 看是哪条
ruff check --fix .    # 大部分能自动修
```

`--fix` 修不掉的，看报错说的规则名，自己改。
如果你觉得那条规则本身不合理（比如它逼你改一个框架要求的签名），
去 `pyproject.toml` 的 `[tool.ruff.lint] ignore` 里加一条，**并写清楚为什么** ——
那个列表里现在每一条都有理由，别破坏这个习惯。

⚠️ **`ruff check --fix` 可以随便跑，但不要跑 `--unsafe-fixes`。**
实测它会把 `updater/__init__.py` 里的 `from .. import reload_all` 改成
`from gdlevelsearch import reload_all` —— 这个名字在三条代码路径里一条都 import 不到，
而且它在抓取完成后的钩子里，**跑定时任务的时候才炸**，几小时后才发现。

---

## 2. 我改了 X，测试红了几个？

| 你改了什么 | 预期红几个 | 怎么办 |
|---|---|---|
| 机器人的一句回复（改文案、改语气、改错别字、加表情） | **0** | 不用管。这套测试**故意不测文案**，见第 3 节 |
| 给某个插件加了个命令 | **0-1** | 帮助注册表是反射出来的，会自己跟上。还会自动多出两个通过的用例 |
| 调了个常量（重试次数、阈值） | **1-3** | 改掉断言里的数字。断言写成 `== 模块.那个常量` 的形式就不用再改第二次 |
| 重构某个插件内部（行为没变） | **10-40** | 全是 `AttributeError` / `ImportError`，报错很直白，按提示逐个改，机械活 |
| 升级依赖 | **0 或者一大片** | 见下 |
| 加了个新插件 | **0** | 新插件不写测试完全没问题 |

**升级依赖那一行展开说**：要么 0 个，要么 700 个，中间没有。
700 个的时候不要慌，**只有两个地方要改**：

- `tests/test_small_plugins.py` 里的 `run_handler()`
- `tests/conftest.py` 里 `FakeBot.call_api`

所有 handler 测试都是从这两个口子进去的，nonebot 换了内部 API 就是它们先炸。
改完这两处，几百个用例一起变绿。

---

## 3. 这套测试**故意不测文案**

回复的文字怎么写，是会一直改的 —— 换语气、改错别字、加表情。
所以这套测试里**没有任何一条断言是在盯回复的措辞**。
改文案不会让任何用例变红，你可以随便改。

测试盯的是「bot 到底有没有正常工作」，具体是这些：

- **有没有回**、回了几条
- **状态对不对** —— 血量、回合、余额、人品值存没存进去
- **数字和 id 对不对** —— 这些出现在回复里是因为它们**就是结果**，不是文案
- **走的是哪个分支** —— 调了哪个接口、传了什么参数
- **发的是图还是文字**

一开始这套测试是连文案一起测的（350 个用例在盯字面文本）。
后来全删了，原因很简单：**改一句话就要跟着改测试，那是纯粹的负担，
而且它挡不住任何真正的 bug** —— 文案写错了不会让 bot 崩，
逻辑写错了才会，而逻辑是另外那些断言在盯的。

**所以，如果你以后加新测试**：别把回复的原文抄进断言。
要断言「回了东西」就用 `assert len(sent_texts(fake_bot)) == 1`，
要断言结果就断言那个数字或 id，别断言整句话长什么样。

**万一还是有一条盯文案的测试挂了**（漏网的），处理方式是：
**直接删掉整个测试函数**。删掉不会有任何副作用 —— 不影响别的用例，
不会让覆盖率塌方，CI 也不会因为用例变少而红。

---

## 4. 这些永远别删

下面每一条都对应一个**真的发生过**的故障。删了就等于把那个坑重新挖开。

| 位置 | 它守的是什么 |
|---|---|
| `tests/conftest.py` | 整套测试的地基，还有那个「不许联网」的守卫。删了所有用例都跑不起来，而且会真的去连 GD 的服务器 |
| `tests/test_harness_smoke.py` | 验证地基本身是好的。它挂了，别的用例全都不可信 |
| `tests/test_updater.py::TestGetMetadata` | `getmetadata.py` 用了 `DATA_DIR` 却没 import，`main()` 第一句就 NameError。它是更新流程第二阶段且失败即中止 —— 也就是说**更新器从来没有真正发布过数据** |
| `tests/test_updater.py::TestSetupUpdaterSslPatch` | 曾经把 `ssl._create_default_https_context` 赋成 SSLContext 实例导致全进程 HTTPS 崩溃；现已移除全局 SSL patch，此组用例守住 `setup_updater()` 不改写全局 SSL 工厂 |
| `tests/test_updater.py::TestPaths` | 「跑完才发布」那套 staging → 正式目录的搬运。它坏了会用半截数据覆盖好数据 |
| `tests/test_json_storage.py::TestLoadAndSave` | storage.json 写坏时要改名留档、从空的重来，而不是抛异常。它抛异常的话插件在 import 期就挂了，整个 bot 起不来 |
| `tests/test_small_plugins.py` 里的 `TestGuess*` 空题库守卫 | 题库为空（干净 clone 就是这个状态）时 `*guess_start` 会死循环，把整个事件循环拖死 |

还有一个笨办法可以认出「这条测试记录了一个真实的坑」：

```bash
grep -rn "回归\|看着不对\|以前" tests/
```

这些注释是故意写的。看到就别动。

---

## 5. 怎么安全地删测试

**默认还是删掉一整个 `class Test...` 或整个文件。** 但如果某段功能已经确定
不再需要（参数、分支、函数被移除），就允许只删对应的单个测试方法或
parametrize 参数，不必为了保持类完整而给已删代码留一条测试。

判断标准只有一条：**这条用例守的行为还在不在？**

- 行为已经删了：跟着删，同类的其它用例该留还留。
- 行为还在、只是测试挡路：不许掏空。要么改实现，要么先确认这是产品决策。

安全的原因：每个 fixture 都是 function 作用域（每个用例一份全新的），
用例之间没有共享状态，模块级也没有可变全局变量。所以删任何一块，
剩下的都照常跑。

删完确认一下：

```bash
python -m pytest tests -q                                  # 还是全绿
python -m pytest tests --cov=xiaozu_bot --cov-report=term  # 覆盖率没大跌
```

覆盖率掉了一大截，说明你删的不是「重复」而是「唯一一份覆盖」，撤回来。
掉一两个百分点是正常的。

---

## 6. 日常命令速查

```bash
python -m pytest                                     # 全跑，十几秒
python -m pytest tests/test_gdapi.py                 # 只跑一个文件
python -m pytest tests/test_gdapi.py::TestDecryptPassword   # 只跑一个类
python -m pytest -k password                         # 按名字筛
python -m pytest -m "not slow"                       # 跳过 Pillow 合图那些慢的
python -m pytest -x --lf                             # 只跑上次失败的，第一个错就停
python -m pytest --cov=xiaozu_bot --cov-report=term-missing  # 覆盖率 + 没覆盖到的行号
```

装开发依赖：

```bash
python -m pip install -e ".[dev]"
```

CI 的测试工具版本钉在 `.github/workflows/ci.yml`（pytest / pytest-asyncio /
pytest-cov），lint 版本钉在 `requirements-lint.txt`（ruff）。它们不会自己跟着
PyPI 走，所以升级时要先按上面的命令在本地跑一遍，再改钉住的版本号 —— 否则
「本地绿 = CI 绿」只是碰巧。

### `nb run` 说找不到 python / `No Python at '"...\python.exe'`

症状（Windows，根目录直接 `nb run`）：

```
使用 Python: ...\xiaozu-bot\.venv\Scripts\python.exe
No Python at '"C:\Users\<user>\.cache\codex-runtimes\...\python.exe'
```

这**不是 nb 的问题，也不是 PATH 里没有 python**。`nb` 是全局装的 nb-cli，
它会自动挑当前目录下的 `.venv` —— 所以只要那个 venv 是坏的，`nb run` 就一起坏。
venv 里的 `python.exe` 只是个转发器，它按 `.venv/pyvenv.cfg` 里的 `home` / `executable`
去找真正的解释器；那个基础解释器一旦被删（换 Python 版本、清缓存目录、删过某个
运行时都可能），整个 venv 立刻报废，**连带 `pip` / `pytest` / `ruff` 的 exe 全部失效**。

先看一眼：

```bash
cat .venv/pyvenv.cfg     # home / executable 指向哪
ls <那个 home>            # 目录还在不在
```

两条修法，按情况选：

- **重建（推荐，最干净）**：删掉 `.venv`，用本机同版本 Python 重来一遍，
  再 `python -m pip install -e ".[dev]"`。
- **改指向（快，不用重装 site-packages）**：把 `pyvenv.cfg` 的 `home` / `executable` /
  `version` 改成本机**同 minor 版本**的 Python（例如 3.12.x）。`Lib/site-packages`
  里的东西是按 ABI 编的（`cp312-win_amd64.pyd`），同 minor 版本之间可以继续用，
  所以不用重装。改完先 `.venv\Scripts\python -c "import nonebot"` 验一下。

顺手确认一下装完能不能真把插件都拉起来（不需要连 QQ）：

```bash
.venv/Scripts/python -c "import nonebot; nonebot.init(); nonebot.load_from_toml('pyproject.toml')"
```

**用生产的 Python 版本（3.13）跑一遍**，本地平时用的可能不是它：

```bash
py -3.13 -m venv .venv313
.venv313/Scripts/python -m pip install -e ".[migrate]" pytest pytest-asyncio pytest-cov
.venv313/Scripts/python -m pytest tests -q
```

（`.venv313/` 已经被 `.gitignore` 里的 venv 规则盖住了。）

---

## 7. 加新插件的检查清单

- [ ] 插件放在 `xiaozu_bot/plugins/<名字>/`，`pyproject.toml` 的 `plugin_dirs` 会自动扫到，不用登记
- [ ] 要存数据就用 `JsonRedis(plugin_storage(__file__))`，数据会落在插件自己的 `data/` 下，
      **`.gitignore` 已经用 `xiaozu_bot/plugins/*/data/*` 通配盖住了，不用再加规则**
      （`.gitignore` 末尾有一条 `!` 专门放行手写的 `unrated_levels.json`）
- [ ] 命令想出现在 `*help` 里，就往 `xiaozu_bot/plugins/xiaozubot_help/commands.py` 的 `COMMANDS` 里加一条；
      不加也不会有测试红（注册表只检查「文档里写了的命令确实存在」，不检查反过来）
- [ ] **不用写测试**。新插件没有测试不会让 CI 红
- [ ] 推之前本地 `python -m pytest -q` 跑一遍，确认没碰坏别的东西

---

## 8. 更新器（gdlevelsearch 的数据更新）出问题时

### 失败隔离策略（2026-11-14 起）

主流水线不再「一个任务挂了就全不发布」。`runner.py` 的 `DEPS` 只声明直接依赖：
`getmetadata <- nlw/ids/lw/hds/idl`（软依赖，有几个成功上游就处理几个），
`platbatch <- tpl/pemonlist/platdiff`（硬依赖，三个必须全绿）。其余任务互不相关，
单个失败只跳过它的直接下游；`publish(allowed=...)` 按依赖闭包发布成功分支，失败分支
保留 `data/` 里的旧快照。`run_all_async()` 用返回值表达部分失败，不再抛异常，
`reload_all()` 无论成败都执行（aredl 的刷新就在这一步，以前 idl 挂掉会连它一起冻住）。

排查一次部分失败：看 `data/.updater_last_run.json`，或直接发 `*gdsearch_status`，
里面会列出上一次失败的 job、被跳过的下游、发布时间与发布文件数。

手动跑一次（不需要 bot 在线，也不需要连 QQ）：

```bash
python scripts/run_updater.py
```

**2026-07-27 实测跑通过一次**（GDDL 接入前）：10 个任务全绿，发布 6 个文件，用时 135 秒。
数据变动量：hds -83 条、ids +26、nlw +27、plat_combined +53、nong_index +17
（都是上游榜单的正常增删，核对过不是被截断）。

GDDL 是独立于主流水线的后台任务，快照发布为
`xiaozu_bot/plugins/gdlevelsearch/data/gddl_levels.json`。它每天凌晨 3 点和主更新
同时启动（`updater/__init__.py` 里的 `gddl_update_job`），每天 07:00 还会运行
`gddl_snapshot_refresh_job` 刷新快照；GDDL 失败只上报管理员，不影响主流水线。
两个 job 都**直写 `data/`**、不走 `data/.staging/`：这份快照比主流水线慢十几分钟，
走 staging 时永远赶不上那一次 `publish()`，要等下一轮 `clear_staging()` 被删掉。
快照扫描允许非首页失败：已抓到的页会与旧快照按 ID 合并后发布，失败页记录在
`failedPages`，`partial` 标记本轮是否为部分成功。`gddlapi.py` 的名称/搜索查询
会回退到这份快照；按 ID 查询需要显式传 `fallback=True` 才返回降级的
`GDDLSearchEntry`。

GDDL API 4.0.0（v4）是破坏性改版：DTO 全部改 camelCase，`id` 变成 UUID、游戏内
ID 改名 `levelId`，新增 `mode` 并把双人关拆成独立行（`two_player`，`/levels/<id>`
不再带 `TwoPlayer*`，要 `GET /levels/<id>_2p`），`length` / `difficulty` / `rarity`
变字符串枚举，搜索的 `difficulty` 参数大小写也从 `Extreme` 变成 `extreme`。
兼容处理集中在 `api/gddl_fields.py`，解析层（`gddlapi.py`）同时认 v3/v4 两种报文，
**`gddl_levels.json` 的 schema 保持 v3 不变**（行里 `id` 仍是游戏内 ID 整数，
`difficulty` 仍首字母大写，`rarity` 仍是整数 0-4，双人重复行丢弃）—— 有下游项目
直接读这份快照，改这里不要动行结构。v4 的双人评分在 `getlevelbyid` 里按需再请求
一次 `<id>_2p` 补回 `TwoPlayer*`，渲染层的 `/x(2p)` 后缀因此不受影响。

主 updater 的 APScheduler job 在 NoneBot startup 阶段注册，沿用 APScheduler 的
服务器时区，并使用 job id `gdlevelsearch.daily_update`。启动日志必须出现
`[UPDATER] daily update job registered`；如果只看到 APScheduler 的日志而没有这条，
先检查插件加载是否在 startup 阶段报错。

### IDL 数据源（2026-11-23 起：Main / Extended 重新分页）

`updater/jobs/idl.py` 抓 insanedemonlist.com。这个站反复改 RSC 结构，
目前已出现过三种布局，解析器按优先级依次尝试、命中即停：

1. `"level":{...}` —— 当前布局，每个关卡一个对象作为组件 props。
   `/main` 给 1..75、`/extended` 给 76..150，各 75 条，`/extended` 不再 307 跳回。
2. `"levels":[...]` —— 2026-11-14 的布局，`/main` 单页给全部 150 条，
   `/extended` 307 跳回 `/main`。
3. Pages Router 时代的 `\"level\":{...}` 转义碎片（字段顺序固定）—— 最后兜底的正则。

RSC flight chunk（`self.__next_f.push`）是 JS 字符串，JSON 引号被二次转义成
`\"`；解析器先反转义一层，再做括号平衡 + `json.loads`。每种格式都要求条目
含 `name` / `position` / `publisher`，缺字段就换下一种；三种都不行就抛
带标记命中数的 RuntimeError，绝不落盘。输出结构不变：
`{"timestamp", "levels":[{position, name, creator}]}`，creator 是 publisher 小写。

`/main` 不完整才补拉 `/extended`，全程按 position 去重，所以重复渲染或跳转
不会把 150 条翻倍；最后校验恰好 150 条且排名连续 1..150。
再报错时先按第 1 步那样 `curl -L` 两个页面，对照日志里 `[IDL]` 打出的
`markers=`（`raw_level` / `decoded_level` / `decoded_levels` 和字段计数），
判断是换了键名还是换了字段名。

想先小范围试试，用这个 —— 它只发 1 个 API 请求，而且产出的
`tpl.json` 属于中间文件（不在 `PUBLISHED_FILES` 里），
**跑它绝对不会动 `data/`**：

```bash
python scripts/run_updater.py tpl
```

⚠️ **两条硬规矩**：

1. **别在指定任务名的时候加 `--continue`。** 指定任务分支在「有任务失败但加了
   --continue」的情况下**照样会发布**。完整流水线不受这个参数影响：它永远跑完
   所有独立分支，并按依赖闭包发布成功部分。
2. **跑全量之前先备份 `data/`。** 那个目录基本都在 `.gitignore` 里，被盖掉就找不回来了
   （只有 `gdlevelsearch/data/unrated_levels.json` 是入库的，删了还能 `git checkout` 救）：
   ```bash
   cp -r xiaozu_bot/plugins/gdlevelsearch/data ~/gd-data-backup
   ```

### 关卡 id 的四种状态（2026-12-01 起）

榜单表格、metadata 缓存、搜索结果和卡片渲染现在共用同一套 id 语义。四处落地点：
`services/search.py` 的 `TOMBSTONE_LEVEL_ID` / `_coerce_level_id`、`api/platapi.py` 的
`_plat_id`、`api/nlwapi.py` 的 `_usable_id`、`api/gddl_store.py` 的 `_valid_id`。

| id 取值 | 含义 | 从哪来 | 消费侧怎么处理 |
|---|---|---|---|
| `None` / `""` / `"---"` / `See "X"` | 没有 id：表格占位，或指向另一个词条的指针 | 榜单表格里人手写 | 一律当「取不到」：不进搜索、不按 id 查询、不拿去渲染 |
| `0` | 这关不存在（墓碑） | metadata 缓存会给查不到的关卡写这种行；`platbatch.ID_FIX` 把「还没出 / 已移除」的表格行打成 `"0"` | 快照里**保留**这些行，搜索与查询**必须排除**（`_coerce_level_id` 返回 `None`） |
| `< 0` | 官方关，没有实体 GD 关卡 id | `platbatch.ID_FIX`（`"Main Level"` → `"-4"`）、`gdapi.OFFICIAL_LEVELS` | 正常参与搜索和渲染；缩略图直接跳过，不发请求 |
| `> 0` | 真实 GD 关卡 id | 榜单表格、GD 服务器 | 正常使用 |

**硬规则**：**任何新的搜索 / 查询入口都必须先过 `_coerce_level_id`（或对应的
`_plat_id` / `_usable_id`），不允许直接把 id 交给渲染或 `int()`。** 漏了这一步，
墓碑行会以 `id = 0` 混进搜索结果；裸 `int()` 则会在一行 `None` / `""` / `"---"` /
`See "X"` 上抛 `ValueError`，一条脏行就能带走整次搜索。

**表格维护者视角**（`platdiff` 的 id 列，改表不用动代码）：

- `---` = 这关还没出。当占位用，`ID_FIX` 会把它打成 `"0"`，最后由 `batch_process` 丢弃；
- `See "X"` = 派生词条指向主词条。`platbatch` 先看主词条在不在榜单里，不在就按名字查
  GDDL 快照兜底（`resolve_see_id_references` → `load_level_name_index`）；两边都找不到
  时保留原样并记 warning，随后同样被 `batch_process` 丢掉；
- `Main Level` = 官方关，`ID_FIX` 把它映射成负 id。

这三类写法都归 `updater/jobs/platbatch.py` 管；**只有要给官方关换 id 时才改 `ID_FIX`**。
`batch_process` 只发布 `_id_number` 解析得出整数的条目，所以 `plat_combined.json` 里
不会再有 `"0"`、空串或没解析掉的 `See "X"`。

**The Secret Hollow 为什么是 -4**：GDDL 没有这一关，boomlings 也没有它的实体关卡 id，
所以 `api/gdapi.py` 的 `OFFICIAL_LEVELS[-4]` 是一条手搓的官方记录（`length = 5` 让它按
platformer 走月亮图标，`stars = 7` 是榜单上写的 moons 数）。负 id 只是「官方关第 4 个」
这个槽位，不能拿去查服务器。

### 已知还没修的坑，出问题先怀疑这几个

- `updater/jobs/sfh.py`（以及 `tpl.py` / `pemonlist.py`）—— 拿到非 200 会静默
  return，不写文件。runner 现在会在任务结束后校验 `OUTPUTS`：没落盘就记
  `MissingOutputError` 并跳过直接下游，但 job 内部的日志仍是排查第一手信息。

### 已经修掉的（别再照着老文档怀疑它们）

- ~~`nong_index.json` 发布了但没人 reload 它~~ —— 现在是 `draw.reload_nong_index()`，
  挂在 `reload_all()` 的源列表里，每天更新后跟着重载；文件读不到时保留旧索引。
- ~~单个任务失败就整轮不发布、连 aredl 重载都跳过~~ —— 现在按直接依赖闭包隔离；
  `getmetadata` 按可用上游逐个处理，`platbatch` 保持三个上游全绿的硬门槛。
- ~~`getmetadata` 写回失败只记日志~~ —— `save_json_file` 现在让异常上抛，
  `main()` 逐源捕获，失败源不进入 `processed`，不会被当成新数据发布。
- ~~`publish()` 没有下限检查~~ —— 现在有了。新数据条目数不到旧数据的 50% 就拒绝发布
  那个文件，其余文件照常。上游表格改格式导致解析出空列表时，线上数据不会被盖掉。
  （门槛设在 50% 是因为实测一次真实更新的波动是 -3.9% ~ +3.4%。）
- ~~`notify.py` 的 `get_bot()` 写在 try 外面~~ —— 现在拿不到 bot 就把整份报告写进日志，
  不会再用「There are no bots to get.」把真正的错误顶掉。

`tests/test_updater_isolation.py` 和 `tests/test_updater.py::TestDependencyIsolation`
专门盯「更新器出事会不会连累 bot、会不会连累互不相关的分支」，删了任何一个
都等于把对应的坑重新挖开。

### GD 服务器返回 error 1005

`*gduser` 之类的命令直接打 boomlings。若服务器出口 IP / ASN 被 Cloudflare 拦掉，
响应是 `1005` 或一个带 `Error 1005` 的 HTML 页，而不是 RobTop 的 `key:value`。
`gdapi._raise_if_blocked()` 会把它抛成 `GDAPIBlocked`，命令明确回「当前 IP 被拦截」，
不再误报「没有找到对应的用户」。这是网络层封锁，改代码绕不过去：换出口网络或
等封锁解除才能恢复；只改 UA 没用（空 UA 只是绕过 1020，不解决 1005）。

---

## 9. 这套 CI 到底在干什么

`.github/workflows/ci.yml`，推 `main`、开 PR、手动触发时跑：

- **Lint** —— `ruff check .`，**会阻塞**。存量已经从 4712 清到 0，
  所以它红一定是这次改动带进来的。清理是一次做完的：
  4712 → 1232（关掉既定风格）→ 578（654 条安全自动修）→ 102（手工清死代码）→ 0（结构性规则）。
  关掉的每条规则在 `pyproject.toml` 里都写了理由。
- **测试** —— 平时只测 **3.10**（`requires-python` 承诺的下限）和 **3.13**（生产实际跑的版本）。
  中间的 3.11 / 3.12 交给每周一的定时任务跑全矩阵。
- 两个「工作区必须干净」的守卫只在 3.13 那一档跑，免得同一个问题报三遍。

不需要任何 secret / token。

---

## 10. 已知技术债（来自 2026-10-30 代码审计）

一次性的静态审计见 `AUDIT_REPORT.md`。那份报告里的待办**已经全部处理完**：
能修的都修了，其余按下面两条结论划掉，所以这一节现在没有未排期项 ——
真要找活干，先看 `REVIEW_2026-12-01.md` 第五节（覆盖率盲区）。

- **L-1 / T-7（`updater/jobs` 重复抓取）已抽成模板**：四张 Sheets 榜单共用一个
  `jobs/sheet_table.py`（`SheetSpec` 描述列映射 / 表头 / 改名表 / 收尾哨兵），
  三个 URL 抓取器共用一个 `jobs/url_index.py`。以后新加一张表只写 spec，不抄循环。
- **L-15（`.env.dev.bak`）不是缺陷**：那是生产环境的配置备份，炸了可以临时顶上去。
  未入库、不含凭据，留在本机工作目录即可。

「主人」不再写死：`ai` 的清空指令、`say` 的 500 字豁免和 `*say_i` 白名单都改判
`SUPERUSER`，也就是 `.env` 的 `SUPERUSERS`。现在只跑 QQ 适配器，填 openid 就行；
哪天又接回 OneBot，再把数字号加进去（`SuperUser` 比的是 `event.get_user_id()`）。
`.env` 已被 `.gitignore` 盖住，换机器记得自己补。

禁用群也不再写死：`ai` / `joy` / `say` 共用 `xiaozu_bot/utils/config.py` 里的
`PROHIBITED_GROUPS`，值从 `.env` 的 `PROHIBITED_GROUPS=["<group_openid>", ...]` 读；
不写这个键时沿用目前那一个群，不会被悄悄解禁。

错误上报的收件人也跟着改成 `SUPERUSERS`（`updater/notify.py`），并补了 `qq:c2c:`
前缀 —— 原来是裸 openid 交给 `send_private`，QQ 适配器第一步就抛
`AdapterFeatureUnsupported`，所以「发过通知」只体现在日志里，人从来没收到过。


---

## 11. 2026-11-30 复核：审计里点名的「成功」回报

外部审计（`XIAOZU_BOT_AUDIT.md`，不在仓库里）挑的是同一类问题：**流程说成功了，
数据或状态其实没到位**。这一轮把其中能本地验证的都改了，并给每条补了回归测试。
下面按「原来错在哪 / 现在为什么对」记，方便以后别照着旧行为改回去。

| 位置 | 原来的问题 | 现在的行为 |
|---|---|---|
| `scripts/run_updater.py` | 把插件目录塞进 `sys.path`、按顶层包 `updater` 导入，`jobs/metadata.py` 的 `from ...api.http` 直接 "beyond top-level package"，选任务之前就 ImportError | 走 `_bootstrap` + `xiaozu_bot.plugins.gdlevelsearch.updater`；任务名写错会正常报「没有这些任务」并退出 2（有子进程测试） |
| `scripts/migrate_redis_to_json.py` | `JsonRedis` 写盘失败只记日志，脚本照样打印「已写入」并返回 0；所有非正 TTL 都被当成永久键 | 按插件在内存组装后一次原子写（`JsonRedis.set_many`，失败抛 `OSError`），写不成退出 1 且保留旧文件；`ttl=0` / `-2` 的键跳过并回显原因；值和毫秒 TTL 走同一次 MULTI（`GET`+`PTTL`），按绝对截止时间提交；预演不再回显键值 |
| `utils/json_storage.py` | 非 UTF-8、顶层不是 object 的「合法 JSON」都不进隔离分支：前者让插件 import 失败，后者启动看似成功、第一条命令才炸 | 两类都隔离成 `.broken`（不覆盖上一份备份）并从空开始；`OSError` 属于「读不到」而不是「坏了」，不拿空数据覆盖，也不抛（抛了插件就加载失败）：本次运行转成只读，写入一律记 error |
| `utils/json_storage.py` | `incr` 不看过期时间、写完还丢掉 TTL | 过期键从 `amount` 重新开始且无 TTL；未过期的键保留原截止时间 |
| `updater/paths.py` | 条数无法计算的文件（坏 JSON / 类型不对 / `nong_index.json` 这种映射）不触发任何保护，照常 `os.replace` | 读不出条数就拒绝发布该文件；映射表也按 key 数参与 50% 缩水保护 |
| `commands/manage.py` | 手工补 id 后 `publish()` 不带 `allowed`，把共享 staging 里别的任务留下的文件一起推上线 | 只发布本轮 `getmetadata` 写过的文件；拿不到 `processed` 就这一次不发布 |
| `commands/manage.py` | 清单显示全局序号（第 2 页从 11 起），操作分支却只收 1..10 再叠页偏移 | 统一按全局序号解析，并校验它落在当前页里 |
| `api/gddl_store.py` | 离线快照匹配器忽略 `minSubmissionCount`，*dailydemon 可能选中提交数不足的关卡并缓存一天 | 快照没有提交数字段，带这个条件的查询直接返回「回答不了」，不再给出没验证过的候选 |
| `say/__init__.py` | `wait_for` 超时后推理线程还在跑，信号量立刻释放（下一句并行），那份迟到音频没人删 | 名额跟着推理线程走（线程结束才 release），被放弃的结果由 worker 自己删文件；等待时长仍是 `TTS_TIMEOUT` |
| `commands/fullsearch.py` | 请求重试耗尽和「服务器回 -1」都返回空页，翻页会话把它缓存成最后一页 | `raise_on_request_error=True` 区分两者：失败页不缓存、不写 `last_page`，提示「服务暂时不可用」 |
| `commands/fullsearch.py` / `ratings.py` | 同一会话两次「下一页」并发时会各取同一页、各加一次页码，最后停在空页 | 每个会话一把 `asyncio.Lock`，锁住「翻页 + 排版」整段 |
| `commands/ratings.py` | 纯数字只有 `len > 4` 才当 ID，4 位 ID 被当名字搜；1-3 位 ID 永远搜不到 | 先按 ID 查，ID 不在 GDDL 里再看名字；名字也没有时 4 位以上仍按 ID 用（数字关名不受影响） |
| `joy/__init__.py` | 频道消息也过 `is_group_event()`，但 `get_group_id()` 给的是 channel_id，却被拼成 `qq:group:` | 用 `get_group_target(event)` 决定目标；频道走 `send_to_channel`，键盘只给群 |
| `ai/__init__.py` | 先刷新 `_last_seen` 再读历史：空闲 30 分钟后的第一句仍带旧上下文 | 先用旧时间戳判断过期、清掉，再更新；回复后的回收逻辑不变 |
| `ai/__init__.py` | DEBUG 日志逐条打印发给模型的 messages，错误响应整段转储 | 只记模型、条数、字符数和顶层字段名；测试用哨兵文本钉住 |
| `zhua/__init__.py` | `*show` 只遍历 `descriptions`，目录里有但没写描述的图「显示得出名字、点播说名字错误」 | 候选以磁盘为准，描述只是可选文案 |
| `render/draw.py` | enjoyment 0 分被当成缺值，卡片显示 `Enj: N/A`；双人 0 分连 `(2p)` 一起丢 | 判 `is not None`；单人 0、双人 0、缺值三种情况都有测试 |
| `jobs/platbatch.py` | 表格解析把缺 ID 的格子写成空串，只有 `None` 算「没有 ID」，多个空 ID 变体挤在 `""` 键上互相覆盖 | 合并边界统一 `strip()` 后把空串当缺失，派生阶段仍能从主关继承 ID |
| `api/gddlapi.py` / `jobs/googlesheetapi.py` | 两个第三方 key 是源码字面量（旧报告里也抄了一份） | 只读 `GDDL_API_KEY` / `GOOGLE_SHEETS_API_KEY`；GDDL 读接口实测免鉴权，没 key 就不发 Authorization 头（也不打 warning），Sheets 缺 key 直接报错。`tests/test_audit_scripts.py` 会扫整棵树，防止再抄回来 |
| `jobs/googlesheetapi.py` / `utils/http_client.py` | 共享 HTTP 层先对 429 做 3 次短退避再抛 `ServiceUnavailable`，Sheets 层原本的 60s 配额退避接不到，03:00 一个 429 就把 nlw 判失败 | Sheets 请求关掉 HTTP 层 status retry，让 googleapiclient 抛 `HttpError`；连接类失败由 Sheets 层继续退避。日志和上报里的 `key=` 统一遮蔽 |
| `scripts/check_gddl_difficulties.py` | 按详情接口的 `ID` / `Meta.Difficulty` 读搜索快照，正常记录全部变成 `<not found>` | 读 `id` / `difficulty`；快照读不出记录时报「格式不对」并退出 2，不和「难度不一致」混在一起 |
| `scripts/find_metadata_duplicates.py` | 五个数据源缺一个就在引用分析里 KeyError；`--prune` 在同条件下也可能删掉仍在用的条目 | 只遍历真正加载到的来源，报告里写明「未覆盖」；`--prune` 要求五源齐全，否则中止且不写任何文件 |
| `scripts/audit_creator_names.py` | 先用全库姓名集合放行，两个真实作者对调也查不出来 | 先和**这一关**的 `publisherName` 比；只有快照里没有这一关时才退回全局姓名集合 |

| `updater/paths.py`（复核补） | 单个文件 `os.replace` 失败（Windows 上被占用）直接把异常抛出 `publish()`，整批停住 | 只跳过那一个文件，其余照常发布；读不出条数/行不是对象的文件仍然拒发 |
| `updater/runner.py`（复核补） | 文件被发布器拒绝时只有一行日志，`*gdsearch_status` 仍显示本轮全成功；`UNOWNED_FILES` 还会把旧版本留在 staging 的 gddl 快照推上线 | 被拒的文件进 `failed`（`PublishRejected`）；`UNOWNED_FILES` 删除 —— GDDL 现在自己发布，staging 里不该有它 |
| `scripts/run_updater.py`（复核补） | 「只跑指定任务」模式先不清理 staging、再 `publish()` 不带 allowed：上一轮失败的中间产物会被当成这一轮的输出推上线；任务没写出声明输出也算成功 | 开跑前 `clear_staging()`，只发布本轮 `OUTPUTS`（getmetadata 另加 processed），输出缺失算失败，被拒文件单独回显 |
| `commands/manage.py`（复核补） | 手工补 id 读的是 `staged_or_published()`，会吃到 staging 里的半成品；发布完不重载，内存里还是旧榜单 | 走更新器那把锁（等更新跑完），只读正式快照（`from_published=True`），发布后 `reload_all(offline=True)` |
| `commands/ratings.py`（复核补） | 数字既是 ID 又是另一个关卡名时静默按 ID 查，用户拿到的不是想查的那关 | 两边都查，指向不同关卡就列候选并要求 `id:关卡ID`；`id:` 前缀强制按 ID 查 |
| `commands/fullsearch.py` / `ratings.py`（复核补） | 翻页协程被取消时锁已经释放，而线程还在改页码，等于没串行 | 线程完成前不返回（`await_thread_completion`），锁跟着线程走 |
| `guess/__init__.py`（复核补） | 发图失败时答案和 45 秒冷却已经写进去了：群里没人看到题，却在冷却里、答案也换了 | 开题前快照旧状态，发图失败按原 TTL 恢复（没有旧题就删掉这些键） |
| `render/draw.py`（复核补） | nong 索引只判 JSON 能不能解析，换成合法数组也会替换进来，之后每张卡片 `AttributeError` | 只接受 object，解析或形状不对保留上一份索引 |
| `ai/__init__.py`（复核补） | 同一会话并发两轮 `*ai` 会互相覆盖上下文：轻则丢一轮历史，重则出现连续两条 `user` | 按会话一把 `asyncio.Lock` 串行（锁带引用计数，归零即从表里删掉）；上下文只在回复非空时才写 |
| `guess/__init__.py`（复核补） | 出题发图失败时只回滚了答案和冷却，磁盘上的裁剪图已经是新题的，于是「旧答案 + 新图」被配在一起 | 先把旧图备份成 `{session}.png.prev`，发图失败连图一起回滚、成功后删备份；私聊覆盖旧题前显式清掉旧题 |
| `say/__init__.py`（复核补） | `wait_for` 超时后推理线程恰好在 `abandon()` 之前完成，那份音频既没人发也没人删，永久留在工作目录 | `_TTSJob.abandon()` 看到已经产生的文件就一并删掉；`finish` 与 `abandon` 谁先到都不会留下文件 |
| `updater/__init__.py`（复核补） | import 期 `setup_updater()` 全局改写 `ssl._create_default_https_context`，波及进程内其他适配器与插件 | 移除全局 SSL patch（现有 HTTP 调用均经 `httpx`/`requests` 自带 certifi），单测守住 `setup_updater()` 不触碰标准库 SSL 工厂 |
| `jobs/googlesheetapi.py`（复核补） | `get_column_values_with_note` 多发一次无用的全表 `spreadsheets.get` 且未传 `fields` 掩码、未按 `startRow` 校正行号 | 移除冗余元数据请求，改用 `fields="sheets/data/startRow,sheets/data/rowData/values/note"` 精准取备注并按 `startRow` 偏移对齐 |
| `pyproject.toml`（复核补） | ruff 没启用 `S`（bandit），没有任何安全类静态门禁 | 启用 `S`。全仓库 21 条命中里 18 条是 `random` 掷骰/抽图（S311）与 QQ 上传接口要求的 md5/sha1 校验和（S324），逐条核过后写进 ignore 并注明理由；余下 `async_tools` 的取消路径（S110）与独立脚本读 constants 的 `exec`（S102）就地 `noqa` |
| `xiaozubot_help/commands.py`（复核补） | `jrrp` / `jwz` / `today` / `ultra` / `nsdd` / `news` 都标着「只能在群里用」，但注册的 matcher 只有 `rule_notban`，私聊照样触发 | 删掉这句不成立的限制，只保留真实存在的「超过 100 字会被忽略」 |
| `tests/test_gddl_store_update.py` / `test_updater_isolation.py`（复核补） | 弱测试：`lambda: called.append(...) or True` 恒为真；`hasattr(module, "reload_all")` 在 import 时就为真 | 换成普通函数并补 `refresh -> False` 分支（断言上报且返回 False）；启动钩子用例改成真的调一次 `reload_all(offline=True)` 并比对内存表长度 |
| `jobs/sheet_table.py` / `jobs/url_index.py`（2026-12 收尾） | nlw/ids/lw/hds 四份 `build_level_list` 与 tpl/pemonlist/sfh 三份抓取流程各抄一遍，约 700 行同构代码；改一列映射要同步改四处 | 抽出 `SheetSpec`（列布局 / 表头规则 / 跳过与收尾哨兵 / 改名表 / 字面量修正）与 `UrlIndex`；四张表各剩一份 spec，三个 URL 抓取器只留自己的 payload 解析。各表原有分支（lw 的区间表头、hds 的 ∞ 与 Demoted/Promoted、ids 的 rerates）全部保留 |
| `xiaozu_bot/utils/config.py`（2026-12 收尾） | 禁用群 `group_openid` 在 `ai` / `joy` / `say` 各写死一份 | 三处共用 `PROHIBITED_GROUPS`，从 `.env` 的 `PROHIBITED_GROUPS=["<openid>"]` 读；不配时沿用原来的那个群，配成 `[]` 才等于全部解禁 |
| `utils/json_storage.py`（2026-12 收尾） | 每次改动都整份序列化 + `fsync`；`guess` 开一道题写 4 次盘 | 新增 `JsonRedis.batch()`：块内照常改内存、结束（含异常退出）时只落一次盘。`guess` 的开题、清会话、回滚三处已合并 |
| `api/gddl_store.py`（2026-12 收尾） | 单页失败固定睡 60s 再重试一次；首页不走重试，抖一下整轮放弃 | 退避改 5/10/20s（`RETRY_DELAYS`），最多再试三次；首页也走同一条重试路径 |
| `pyproject.toml`（2026-12 收尾） | `[dev]` 的 pytest 系依赖只写下限，与 CI 钉的 `==` 不一致 | `pytest==9.1.1` / `pytest-asyncio==1.4.0` / `pytest-cov==7.1.0`，与 `.github/workflows/ci.yml` 对齐 |

### 凭据轮换（2026-11-30 已完成）

两个 key 都已在服务端重签，新值只写在 `.env`（`.gitignore:223`，未跟踪），远端
运行环境的 `.env` 同步写了一份同样的。上一轮核对过：新 GDDL key 带 `Authorization`
返回 200，新 Sheets key 读榜单表格返回 200、不带 key 是 403；旧的 Sheets key 已经
是 403，确认失效。

以后换 key 会踩的坑记在这里：

- **系统里的同名变量优先于 `.env`**（`load_dotenv(override=False)`）。这次本机就有一条
  用户级 `GOOGLE_SHEETS_API_KEY`，值是已吊销的旧 key —— `.env` 里写新值也不生效，
  抓表格直接 403。已删除。换完先确认
  `[Environment]::GetEnvironmentVariable("<名字>", "User")` 返回 `$null`。
- GDDL 读接口实测**免鉴权**（`/api/levels`、`/submissions`、`/tags` 不带 key 都返回
  200），所以 `GDDL_API_KEY` 是可选项，不再打「会 401」的 warning。
- `scripts/` 下的独立脚本不是 `nb run`，要自己 `_bootstrap.load_env()` 读一次 `.env`，
  且必须在导入 jobs **之前**（key 是 import 期就进了模块级变量的）。
- **`nb run` 同样不会把 `.env` 注入 `os.environ`。** 实测 `nonebot.init()` 只读它自己的
  配置，插件里 `os.getenv("GOOGLE_SHEETS_API_KEY")` 仍是空。2026-12-01 03:00 的
  daily_update 因此把 nlw / ids / lw / hds / platdiff 五个表格任务全判成「未配置」，
  只有不依赖表格的任务发布了。现在 `bot.py` 在 `init()` 之前调
  `xiaozu_bot.utils.env.load_env()`，和 `_bootstrap.load_env()` 共用同一个标准库实现——
  服务器环境没装 `python-dotenv`，不能依赖它。改 `.env` 之后仍然要重启进程才生效。
  **只导出 `PLUGIN_ENV_KEYS`（两个 key）**：第一版把整个 `.env` 塞进 `os.environ`，
  `QQ_BOTS=''` 变成空串后 pydantic 按 JSON 解析失败，bot 在
  `register_adapter(QQAdapter)` 阶段直接起不来（14:47 复现，8080 无监听）。NoneBot
  自己的配置继续由它解析。

### 历史清理（2026-11-30 已完成）

用 `git-filter-repo` 一次重写了所有 refs，做了三件事：

- `--replace-text` 把两个旧 key 换成 `***REMOVED***`。现在 `git log --all -S` 对两个
  旧值都是 0 命中。
- `--path xiaozu_bot/plugins/guess/dist.zip --invert-paths` 删掉 57 MB 的 PyInstaller
  产物（零引用，`ebf9c10` 之后已不在索引里，blob 却还留在历史）。
- `--path xiaozu_bot/plugins/guess/data --invert-paths` 和
  `--path xiaozu_bot/plugins/guess/pictures --invert-paths` 删掉历史里的测试图
  （1.27 GB + 40 MB）。这两个目录本来就被 `.gitignore` 忽略、由部署机自备，删的只是
  早期误提交进去的旧副本；当前工作区文件一个没动。

结果：`.git` 从 1.2 GB 降到 23 MB。这一步不只是为了让仓库干净——**如果不删这些图，
force push 要传 1.13 GiB，GitHub 每次都在 89% 处回 HTTP 408 掐断**；瘦到 22 MiB 后
一次就过。

代价和边界，换 clone 之前先看：

- **所有 commit hash 都变了。** 别的 clone 要重新 clone，或者
  `git fetch --prune && git reset --hard origin/main`（工作区别留未提交改动）。
- `main` 的旧 commit 在 GitHub 上仍可能按 SHA 访问一段时间（unreachable object 缓存），
  要彻底清除得联系 GitHub Support。仓库没有 fork（0 个），不用管下游副本。
- `guess/pictures/.gitignore` 那个空占位文件随目录一起被删了；`guess` 插件在需要时
  自己 `PICTURES_DIR.mkdir(parents=True, exist_ok=True)`，不影响运行。

还没做的：

- 没有了。`.env.dev.bak` 是生产环境的配置备份（未入库、不含凭据），属于刻意保留。

另外，`tests/test_gdsearch_manage.py` 这轮加了 `_isolated_data_dirs` autouse fixture：
手动补 id 的路径会调 `getmetadata` + `publish()`，不隔离就会读写仓库里真实的榜单快照
（还能把 `.staging` 里上一轮留下的中间产物提前发布）。

---

## 12. 2026-12-18 性能优化与故障边界

这一轮针对图片 I/O、常驻内存与冗余请求做了收敛，几条非直觉的故障边界记在这里，改相关模块时别踩回去：

- **`guess` 题图与答案图分离**：题目小裁图仍是 `{session}.png`（无损 PNG），揭晓答案的全尺寸画框图改为写出 `{session}_answer.jpg`（JPEG `quality=88`），答题猜中或认输发送后在 `finally` 中一并删除。开题裁图先在后台线程写入独立临时文件 `.{session}.{pid}.{uuid}.crop.png`，私聊替换活跃旧题时先将旧裁图复制为 `.prev`（保留原图不断档，启动清理时若发现活跃题缺失 `.png` 会优先从 `.prev` 恢复），再 `os.replace` 覆盖正式题图。`JsonRedis` 写入仍留在主线程，**不要**把 `r.incr` / `r.batch()` 丢进 `to_thread`（`_batch_depth` 是实例级状态，跨线程共享会串批次）。
- **`say` 20 分钟空闲卸载与信号量互斥**：每次合成收尾调用 MLX `clear_cache()`；模型空闲满 `MODEL_IDLE_TTL`（1200s）后由事件循环定时器拉起卸载协程，必须先拿 `_TTS_SEMAPHORE` 再在后台线程置空 `_MODEL`、`gc.collect()` 并清缓存——这样超时后仍在后台跑的推理线程和排队中的请求都不会与卸载撞车。提前唤醒时需在释放槽位后按剩余时长重新调度。
- **缩略图缓存校验与预缩放（`480x270`）**：`api/thumbnail.py` 对远端字节做完整 `Image.open(...).load()` 校验（`/medium` 返回坏字节会继续回退尝试原图 URL），超过卡片槽位 `480x270` 的图片预缩放到 `480x270` WebP（`quality=88`）再原子落盘。读缓存发现损坏时**只记日志并视为 miss，不直接 `unlink`**，避免并发慢读者误删另一请求刚重抓写好的有效文件；`api/cache.py` 用 `os.scandir` 快路径淘汰并在 `read_bytes(..., touch=True)` 上按 1 小时节流刷新 mtime。
- **GDDL 非恶魔裁剪与 AREDL 空描述负缓存**：`render/draw.py::_should_skip_gddl` 仅对负 ID 及明确正星级非恶魔（`is_demon is False` 且 `0 < stars < 10`，排除 `1/2/3`）跳过 GDDL 远端请求，**不能**把 `stars == 0` 算进去（GDBrowser 缺字段降级或未评级关默认 `stars == 0`），且正 ID 始终保留本地 `gddl_store.get_by_id` 快照兜底。注意在测试 `_fetch_all_data` 时**不要**靠桩函数抛 `AssertionError` 验证“未调用”——`asyncio.gather(..., return_exceptions=True)` 加 `_optional_remote_result` 会吞掉 `Exception` 造成假绿，必须用调用计数断言。`aredlapi.py` 仅在 HTTP 200、`level_id` 为正整数且匹配、`two_player` 为匹配布尔值且显式含 `description` 字段时才缓存空串 `""`，缺 `level_id` 的异常响应按 `_DETAIL_ERROR` 处理以便下次重试。
- **`iconrender` 懒加载与静态底图缓存**：`icons.zip` 改为首次渲染玩家图标时双检锁按需读入（模块属性 `ICON_ARCHIVE` 通过 `__getattr__` 兼容）；`draw.py::_base_background` 带 `lru_cache`，取出后必须 `.copy()` 再绘制。
