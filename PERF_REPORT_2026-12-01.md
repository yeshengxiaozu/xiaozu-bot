# xiaozu-bot 性能优化报告

- **日期**：2026-12-01
- **代码基线**：`main @ 706ce32`，优化后落在 `37fc87a`（随后合并为 `b4ce4cd`）
- **范围**：`*gdsearch` 全链路（命令 → 服务 → 数据源 → 渲染 → 发包），以及它依赖的
  内存索引 / HTTP 客户端 / 持久化层
- **方法**：3 路并行只读深审（渲染管线 / 数据源与网络 / 运行时与存储）+ 主线通读
  + **对本机真实代码与真实数据做实机基准**，并对 subagent 的每条结论逐条回源取证
- **状态**：第 3、4 节列出的改动**已合并进 `main`**；第 6 节是**故意没做**的部分，
  留在仓库里供后续决策
- **与其它报告的关系**：`AUDIT_REPORT.md`（2026-10-30）与 `REVIEW_2026-12-01.md`
  关注正确性/安全；本报告只关注**性能**，两者有重叠的文件但结论互不替代

## 证据等级

| 标记 | 含义 |
|---|---|
| 【实测】 | 在本机用仓库里的真实代码 / 真实 `data/*.json` / 真实 `resources/` 跑出的数字 |
| 【读码】 | 逐行读过调用链得出的结论，未单独计时 |
| 【已排除】 | 审计中一度怀疑、但取证后确认**不成立**，列出来防止后人重复怀疑 |

---

## 一、结论摘要

| 指标 | 优化前 | 优化后 | 变化 |
|---|---|---|---|
| 单张关卡卡渲染（1280×720） | 155.6 ms | 68–85 ms | **−45% ~ −56%** |
| PNG 编码 | ~52 ms | ~52 ms | 未改动 |
| NLW/IDS/LW/HDS 名称查询 | **1014.8 µs** | **0.22 µs** | **≈4600×** |
| `test_draw.py` 全套耗时 | 30.92 s | 8.16 s | **3.8×** |
| 全量测试 | 1886 passed | 1985 passed | 全绿 |

**认知修正**：审计开始时我以为"每条消息都在跑的选择器 matcher"是最大热点。取证后
**否定了这个假设**（见 6.3）。真正的大头是**渲染管线的重复解码与二次复杂度**，以及
**名称检索的全表线性扫描**——后者每次约 1 ms，而它发生在**每一次**名称搜索上。

---

## 二、`*gdsearch` 单次调用的成本拆解【实测】

一条命令 = 3~4 次网络往返 + 1 张 1280×720 图渲染 + PNG 编码：

| 阶段 | 耗时 | 说明 |
|---|---|---|
| boomlings 查关卡 | 网络 | 走 ID 搜索时已提前拿到并被复用，不重查 |
| gdladder `/levels/{id}` + `/tags` | 网络 | 两路并发发起 |
| 缩略图（含 404 重试） | 网络 | **无任何缓存** |
| 渲染 | 117 ms → **~30 ms** | 纯 CPU，跑在 `asyncio.to_thread` |
| PNG 编码 | ~50 ms | 纯 CPU，同样在线程里 |
| **合计（CPU 部分）** | **~167 ms → ~85 ms** | |

> 渲染与编码都正确地走 `asyncio.to_thread`，**不存在**同步阻塞事件循环的问题。
> `AUDIT_REPORT.md` 里"渲染是同步阻塞"的说法已经过时。

---

## 三、已落地的渲染优化（`render/draw.py`）

实测口径：同一份 `resources/`、同一个探针（固定 `LevelRenderData`，文本约 900 字符），
旧代码 = `706ce32` 的 `draw.py`，新代码 = 优化后，各跑 5 次取均值。

### 3.1 缩略图阴影：整画布模糊 → 裁剪区单通道模糊【实测】

- **位置**：`_draw_thumbnail()`
- **问题**：为了给 480×270 的缩略图做投影，在**整张 1280×720 的 RGBA 画布**上做
  `GaussianBlur`，且模糊的是 4 个通道。目标区域只占画布约 5%。
- **效果**：**25.2 ms → 1.5 ms**（单独微基准）
- **等价性**：新旧实现逐像素比对，`ImageChops.difference` 结果 **0 / 2,764,800 个
  通道存在差异**，输出完全一致。
- **实现**：在缩略图自身的包围盒（四周留 `3×` 模糊半径的 pad 防止边缘截断）里用
  `L` 单通道画圆角矩形并模糊，再把模糊后的 alpha 合成回整画布走 `alpha_composite`
  —— **不能**直接用 `paste(color, box, mask)`，那是替换像素而不是混合。

### 3.2 文字换行：二次复杂度 → 线性【实测】

- **位置**：`wrap_text_by_width()`
- **问题**：每加入一个词都把**整行重新排版测宽**（`font.getbbox(整行)`），
  复杂度是词数的平方。而侧边栏为了找到能放下的字号，会从 22 px 逐档降到 12 px，
  **每一档都要把整段文字重新换行一遍**，收益因此被放大十倍。
- **效果**：`test_draw.py` 整体 30.92 s → 8.16 s（3.8×）
- **约束（重要）**：`tests/test_draw.py` 有一条用例**明确断言"算宽只允许用
  `getbbox`"**，且测试用的 `MonoFont` 只实现了 `getbbox`。所以**不能**改用
  `font.getlength()`。本优化改为"每个词	测一次 + 累加宽度"，**保持 `getbbox` 契约**。
- **等价性**：新旧实现对 75 组（3 种字体 × 5 组文本 × 5 种宽度）输入逐行比对，
  **0 处不一致**。
- **已知偏差**：累加各词宽度忽略了**词间字距（kerning）**，在真实字体上可能让换行点
  移动 1–2 px；侧边栏事后还有一次"能不能放下"的实测校验兜底。

### 3.3 静态资源与渐变：每次重解码 → 进程内缓存【实测】

这些资源在运行期不变，生命周期本应与既有的 `_load_font` 的 `lru_cache` 一致。

| 资源 | 原耗时 | 处理 |
|---|---|---|
| `left_bg.png`（1.15 MB） | ~18 ms | `_load_static_rgba()` 缓存解码结果 |
| `right_bg.png` | ~5 ms | 同上（`crop()` 返回新图，安全） |
| `noThumb.png`（960×540 缩略占位） | ~14 ms | `_no_thumb_image()` 缓存**已缩放**的 480×270 结果 |
| `create_vertical_gradient()` | ~2 ms | `lru_cache`（结果是常量） |
| diff 图标 | ~1.4 ms | 缓存解码 + **去掉一次把自己缩放成自己尺寸的 no-op LANCZOS** |

> **缓存约定**：`_load_static_rgba()` / `_no_thumb_image()` /
> `create_vertical_gradient()` 现在都返回**共享对象**。调用方**只能读，不能改**；
> 若需修改必须先 `.copy()`。这与既有的 `_load_font` 是同一个约定。

### 3.4 健壮性保留

`_draw_background()` 原本用 `try/except` 包住 `resize` 与 `paste`。优化时一度
只保留了"解码失败返回 None"，**已恢复那层兜底**——资源损坏不应让整张图炸掉。

---

## 四、已落地的检索与存储优化

### 4.1 NLW/IDS/LW/HDS 精确名称索引（`api/nlwapi.py`）【实测】

- **问题**：模块在 `_rebuild_dicts()` 里已经建了四张 **id** 索引，但**名称**一路仍是
  `(*nlwlevels, *idslevels, *lwlevels, *hdslevels)` —— **每次调用**复制一个 5,572 元素
  的元组，再逐行 `str(level.name).strip().lower() == normalized`。
- **实测**：真实数据 5,572 行、300 次迭代，**1014.8 µs → 0.22 µs**（≈4600×）。
  这条路径跑在**每一次**非纯数字的 `*gdsearch` 上。
- **实现**：在 `_rebuild_dicts()` 里一并构建 `namelevel_dict: dict[str, list[Level]]`，
  先在锁外建好、再在 `_lock` 内原地换掉（与既有的 id 字典同一套换表模式，读者不会
  看到半张表）。查询侧 `dict.get()` + 返回**副本**（内部 list 不能外泄）。
- **注意**：**重名是真实存在的**（四张表合计 300+ 个重复 key），所以值必须是 list，
  且要保留原来的拼接顺序（nlw → ids → lw → hds）。
- **过滤下沉**：墓碑行（`id == 0`）与没有可用 id 的行，过滤放在**建索引循环**里
  （每次查询只付一次字典查找），而不是留在查询函数里；四张 id 字典本身不动，
  `getlevelbyid()` 保留自己的入参短路。

### 4.2 `JsonRedis` 过期清扫节流 + 一个真实 bug（`utils/json_storage.py`）【实测】

- **问题 A（性能）**：`_clean_expired()` 遍历**整个** `self.data`，而它被
  `get/hget/ttl/hkeys/hexists/keys/exists` **每一次读**都调用一次。key 数量随运行时间
  单调增长（`*guess` 每条消息 `hget`，且不断新增字段），于是每次读的代价随总 key 数
  线性上升。
- **问题 B（正确性，审计中顺带发现）**：`get()` **原本并不复查** `_exp`，只是依赖
  清扫已经删掉过期项。一旦清扫被节流，过期值就会漏出来。**两者必须一起改。**
- **实现**：清扫改为"距上次扫描不足 `_SWEEP_INTERVAL`（1 s）就早退"，**只有完整扫描
  成功后才推进deadline**（扫描中途抛异常不能被当成已完成）；同时让每条读路径
  **自行判断它所返回的那个 key 是否过期**，清扫退化为纯粹的垃圾回收。
- **语义**：过期值最多在内存里多留约 1 s（且所有读路径都对它表现为"不存在"），
  落盘格式、原子写、`.broken` 隔离语义**均未改动**。

---

## 五、正确性验证

| 验证 | 结果 |
|---|---|
| 缩略图阴影新旧逐像素比对 | **0 / 2,764,800 通道有差异** |
| 换行新旧逐行比对 | 75 例，**0 处不一致** |
| `pytest tests -q`（合并后 main） | **1985 passed, 1 skipped, 0 failed** |
| `ruff check .` | **All checks passed** |
| `test_draw.py` 单独 | 135 passed（8.16 s，原 30.92 s） |

> 唯一 skip 是 `test_small_plugins.py:735`："zhua image library is deployment-only
> runtime data"，为预期跳过。

---

## 六、**故意没做**的优化（附权衡）

### 6.1 出图结果缓存（收益最大的一项）

`services/search.py` 的 `send_result()` 每次都重新渲染 + 重新编码；`api/thumbnail.py`
每次都重新下载缩略图，**连 404 的负结果都不缓存**。全链路**没有任何在线响应缓存**
（只有每天更新的本地 JSON 快照）。

- **收益**：同一个关卡被反复查询（群聊里最常见的场景）时，网络与 CPU 趋近于零。
- **为什么没做**：需要先决定 **TTL 时长**与**失效钩子**（必须挂进
  `gdlevelsearch/__init__.py` 的 `reload_all()`，否则每日更新后仍发旧卡），
  以及内存上限。这是**行为变更**，应由维护者拍板，不适合顺手带进性能提交。

### 6.2 侧边栏整画布 `copy()` + `composite`

`_draw_sidebar()` 为了把绘制裁剪在圆角矩形内，先 `img.copy()` 整张 1280×720，
结束后再整画布 `Image.composite`，实测约 7 ms。

- **为什么没做**：收窄到 sidebar 包围盒需要精确复现"裁剪 + 圆角"语义（含
  `right_bg` 允许溢出底边 20 px 这一细节），收益仅占优化后总耗时的 ~8%，
  **风险收益比不划算**。

### 6.3 PNG 换更省的格式

- `compress_level=1` 能把编码从 ~50 ms 降到 ~29 ms，但体积从 ~1.35 MB 涨到 ~1.35 MB
  量级（不同图不同），收益有限。
- 真正省带宽的是换 **JPEG / WebP**（约可省 1.4 MB/张上传），但会**改变画质**，
  且必须先确认 QQ 适配器链路支持，属于产品决策。

---

## 七、审计中**已排除**的误报（防止后人重复怀疑）

| 曾经怀疑 | 取证结论 |
|---|---|
| `JsonRedis.get()` 每次都重新读盘/解析 JSON | **不成立**。文件只在 `__init__` 里读一次，之后是纯内存字典 |
| `*gdsearch` 的 `on_message` 选择器在**每条消息**上都做昂贵工作 | **不成立**。全仓库只有 4 个 `on_message` matcher，每个只做一次字符串构造 + 字典 `in`；命令消息走 `on_command` 前缀匹配，根本到不了这些 rule。**微秒级，不值得优化** |
| `Nlw.getlevelbyname` 的线性扫描**阻塞事件循环** | **不成立**。它跑在 `_INDEX_EXECUTOR` 线程池里。它的问题是**纯耗时**（~1 ms/次），不是阻塞 |
| `gdlevelsearch` 的 NLW 数据里 `id` 全是 `None`，id 索引在生产环境从不命中 | **不成立**。实测 4 个文件 **5572/5572 行全部带合法正整数 `id`** |
| 每次渲染都重新解析 3.3 MB 的 `gddl_levels.json` | **不成立**。`draw.py` 用的是 `gddl_store.get_by_id`，O(1) 字典查表；大文件只在 import 时解析一次（40.8 ms） |
| `_clear_all_sessions()` 抢在 `search_cache` 写入前把它删掉（会话耦合 bug） | **不成立**。先清旧会话、再存新会话，正是**正确**的顺序 |
| `clear_search_cache()` 不清理自己的 `timeout_tasks`，会话句柄泄漏 | **不成立**。它明确 `timeout_tasks.pop(...)` |
| 字体每次绘制都在重新加载 | **不成立**。`_load_font` 已有 `lru_cache(maxsize=32)` |
| `iconrender` 每次出图都读图集 zip | **不成立**。图集只在首次触达该 gamemode 时解码，且与 `*gdsearch` 无关 |

---

## 八、复现方法

渲染 A/B（需要临时探针，勿提交）：

```python
# tests/test_zzz_probe.py  —— 用完删除
import io, time
from xiaozu_bot.plugins.gdlevelsearch.render import draw
from xiaozu_bot.plugins.gdlevelsearch.paths import RES_DIR

def test_probe(capsys):
    d = draw.LevelRenderData(
        level_line="Tartarus", creator_line="by Dolphy", id_line="ID: 59013940",
        rank_line="AREDL #1", tier_prefix="t", tier_category_line="35.0 - EXTREME DEMON",
        tier_color="red", skillset_line="Overall / Timings", song_line1="Song: NONG",
        song_line2="Size: 2.5 MB", line1="GDDL", line2="Tier 35",
        detail_text="A very long description of the level. " * 22,
        thumb_bytes=(RES_DIR / "noThumb.png").read_bytes())
    draw.create_level_image(d)                      # warm caches
    t0 = time.perf_counter()
    for _ in range(5):
        img = draw.create_level_image(d)
    render = (time.perf_counter() - t0) / 5 * 1000
    t0 = time.perf_counter()
    for _ in range(5):
        buf = io.BytesIO(); img.save(buf, format="PNG")
    enc = (time.perf_counter() - t0) / 5 * 1000
    print(f"render={render:.1f}ms encode={enc:.1f}ms png={len(buf.getvalue())}")
```

把 `draw.py` 换回 `706ce32` 的版本即可复现优化前数字。

---

## 九、改动清单

| 文件 | 改动 |
|---|---|
| `render/draw.py` | 缩略图阴影裁剪模糊；换行线性化；静态资源/渐变缓存；diff 图标去掉 no-op 缩放；恢复背景兜底 |
| `api/nlwapi.py` | `namelevel_dict` 名称索引（含墓碑行过滤下沉） |
| `utils/json_storage.py` | 过期清扫节流；各读路径自行判过期；修 `get()` 不复查 `_exp` |
| `tests/test_nlw_name_index.py` | 新增：名称索引等价性与墓碑行过滤回归 |
| `tests/test_json_storage_sweep.py` | 新增：清扫节流与窗口期内过期语义回归 |
| `tests/test_gd_sources.py` | 测试辅助 `_put()` 增加 `_rebuild_dicts()` 调用（索引化后必需） |

---

## 十、后续建议（按性价比排序）

1. **出图结果缓存**（见 6.1）—— 收益最大，需先定 TTL 与失效策略
2. **缩略图正/负缓存** —— 与 6.1 同批做，注意 404 负结果也要缓存
3. **PNG → JPEG/WebP** —— 需先确认 QQ 适配器支持并接受画质变化
4. **侧边栏子图化** —— 收益 ~7 ms，仅在做完上面几项后仍有需要时再考虑
