"""gdlevelsearch/updater 子系统的测试。

覆盖三块：

1. `paths.py` —— staging / published 两级目录的划分，以及 `publish(allowed)`
   按依赖闭包发布的原子搬运语义；
2. `runner.py` —— 直接依赖闭包调度，重点锁住 **单个 job 挂了只跳过它的
   直接下游，互不相关的分支照常发布**（idl 连累 aredl 那类故障）；
3. `jobs/*` —— 把"纯转换（原始表格列 -> 规整记录）"和"抓取"拆开，
   只测纯转换那一半，一个网络请求都不发。
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import requests

import xiaozu_bot.plugins.gdlevelsearch.updater as updater_pkg
from xiaozu_bot.plugins import gdlevelsearch
from xiaozu_bot.plugins.gdlevelsearch.api import gdapi
from xiaozu_bot.plugins.gdlevelsearch.updater import notify, paths, runner
from xiaozu_bot.plugins.gdlevelsearch.updater.jobs import (
    constants,
    demon_totals,
    gddl,
    getmetadata,
    googlesheetapi,
    hds,
    idl,
    ids,
    lists,
    lw,
    metadata,
    nlw,
    pemonlist,
    platbatch,
    platdiff,
    rated_plat,
    ratedplus,
    sfh,
    tpl,
)
from xiaozu_bot.utils import http_client as http_transport
from xiaozu_bot.utils.http_client import ServiceUnavailable

pytestmark = pytest.mark.updater

# 表格里用到的几个非 ASCII 字符，写成转义避免在别的编辑器里被吃掉
ARROW = "↓"  # ↓，ids / hds 的分档表头前缀
INF = "∞"  # ∞，hds 里"无限存档点"


# ==========================================================================
# 公共 fixture / 小工具
# ==========================================================================
@pytest.fixture
def data_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """把 paths.DATA_DIR / STAGING_DIR 指到 tmp_path，绝不碰仓库里的 data/。

    paths 里那几个函数都是运行时读模块级全局，所以在这里换掉就等于
    所有 `from ..paths import staged` 的 job 也一起换掉了。
    """
    data = tmp_path / "data"
    staging = data / ".staging"
    staging.mkdir(parents=True)
    monkeypatch.setattr(paths, "DATA_DIR", data)
    monkeypatch.setattr(paths, "STAGING_DIR", staging)
    return SimpleNamespace(data=data, staging=staging)


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _snapshot(tag: str, name: str = "nlw_levels.json") -> str:
    """A minimal but readable snapshot, so publish() can count its records.

    publish() now refuses to replace a good file with one it cannot parse
    (that is what a truncated write looks like), so fixtures must write real
    JSON instead of placeholder strings.
    """
    if name == "nong_index.json":
        # Values are song objects, not scalars: publish() now refuses to count
        # a mapping whose values are not objects (that shape is a parse
        # accident, and counting it would let a broken file replace a good one).
        return json.dumps({str(index + 1): {"tag": tag} for index in range(2)})
    return json.dumps({"levels": [{"id": 1, "tag": tag}]})


def _tag(path: Path) -> str:
    """Read back the tag written by _snapshot."""
    payload = _read_json(path)
    if isinstance(payload, list):
        return payload[0]["tag"]
    if "levels" in payload:
        return payload["levels"][0]["tag"]
    value = next(iter(payload.values()))
    return value["tag"] if isinstance(value, dict) else value


class FakeClock:
    """替换 job 模块里的 `time`，把 sleep 记下来而不是真睡。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def time(self) -> float:
        return self.now


# ==========================================================================
# paths.py
# ==========================================================================
class TestPaths:
    """staging / published 的目录划分与原子发布"""

    def test_目录常量由_file_推出来且不随_cwd_变化(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = (paths.PLUGIN_DIR, paths.DATA_DIR, paths.STAGING_DIR)
        assert all(p.is_absolute() for p in before)

        monkeypatch.chdir(tmp_path)

        assert before == (paths.PLUGIN_DIR, paths.DATA_DIR, paths.STAGING_DIR)
        assert Path(paths.__file__).resolve().parent.parent == paths.PLUGIN_DIR
        assert paths.PLUGIN_DIR.name == "gdlevelsearch"
        assert paths.DATA_DIR == paths.PLUGIN_DIR / "data"
        assert paths.STAGING_DIR == paths.DATA_DIR / ".staging"

    def test_发布清单(self) -> None:
        # bot 只读 PUBLISHED_FILES 里这几个
        assert paths.PUBLISHED_FILES == (
            "gddl_levels.json",
            "nlw_levels.json",
            "ids_levels.json",
            "lw_levels.json",
            "hds_levels.json",
            "idl.json",
            "hdl.json",
            "mdl.json",
            "edl.json",
            "plat_combined.json",
            "nong_index.json",
            "ratedplus.json",
            "rated_plat.json",
            "recent_demons.json",
            "demon_totals.json",
        )

    def test_ensure_dirs_两级目录都建出来(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data = tmp_path / "nested" / "data"
        monkeypatch.setattr(paths, "DATA_DIR", data)
        monkeypatch.setattr(paths, "STAGING_DIR", data / ".staging")

        assert not data.exists()
        paths.ensure_dirs()

        assert data.is_dir()
        assert (data / ".staging").is_dir()

    def test_ensure_dirs_可以重复调(self, data_dirs: SimpleNamespace) -> None:
        paths.ensure_dirs()
        paths.ensure_dirs()
        assert data_dirs.staging.is_dir()

    def test_staged_落在_staging_并顺手建目录(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data = tmp_path / "data"
        staging = data / ".staging"
        monkeypatch.setattr(paths, "DATA_DIR", data)
        monkeypatch.setattr(paths, "STAGING_DIR", staging)

        assert not staging.exists()
        p = paths.staged("nlw_levels.json")

        assert p == staging / "nlw_levels.json"
        assert staging.is_dir()  # staged() 自己会把目录建出来

    def test_staged_不受_cwd_影响(
        self, data_dirs: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        p = paths.staged("nlw_levels.json")
        assert p.is_absolute()
        assert p == data_dirs.staging / "nlw_levels.json"

    def test_staged_or_published_优先本次抓到的(
        self, data_dirs: SimpleNamespace
    ) -> None:
        (data_dirs.staging / "nlw_levels.json").write_text("new", encoding="utf-8")
        (data_dirs.data / "nlw_levels.json").write_text("old", encoding="utf-8")

        assert (
            paths.staged_or_published("nlw_levels.json")
            == data_dirs.staging / "nlw_levels.json"
        )

    def test_staged_or_published_没抓到就退回上一次发布的(
        self, data_dirs: SimpleNamespace
    ) -> None:
        (data_dirs.data / "nlw_levels.json").write_text("old", encoding="utf-8")

        assert (
            paths.staged_or_published("nlw_levels.json")
            == data_dirs.data / "nlw_levels.json"
        )

    def test_staged_or_published_两边都没有也返回_data_下的路径(
        self, data_dirs: SimpleNamespace
    ) -> None:
        # 不存在时不抛，返回 DATA_DIR 下的路径，交给调用方自己 FileNotFoundError
        p = paths.staged_or_published("missing.json")
        assert p == data_dirs.data / "missing.json"
        assert not p.exists()

    def test_publish_按清单顺序搬运并留下中间产物(
        self, data_dirs: SimpleNamespace
    ) -> None:
        # 故意乱序写入，验证返回值是按 PUBLISHED_FILES 的顺序而不是写入顺序
        (data_dirs.staging / "nong_index.json").write_text(
            _snapshot("n", "nong_index.json"), encoding="utf-8"
        )
        (data_dirs.staging / "nlw_levels.json").write_text(
            _snapshot("a"), encoding="utf-8"
        )
        (data_dirs.staging / "tpl.json").write_text("mid", encoding="utf-8")

        moved = paths.publish()

        assert moved == ["nlw_levels.json", "nong_index.json"]
        assert _tag(data_dirs.data / "nlw_levels.json") == "a"
        assert _tag(data_dirs.data / "nong_index.json") == "n"
        # 搬走之后 staging 里不该再有这两个
        assert not (data_dirs.staging / "nlw_levels.json").exists()
        # 中间产物不发布，留在 staging
        assert (data_dirs.staging / "tpl.json").exists()
        assert not (data_dirs.data / "tpl.json").exists()

    def test_publish_覆盖上一次的同名文件(self, data_dirs: SimpleNamespace) -> None:
        (data_dirs.data / "lw_levels.json").write_text(
            _snapshot("old"), encoding="utf-8"
        )
        (data_dirs.staging / "lw_levels.json").write_text(
            _snapshot("new"), encoding="utf-8"
        )

        assert paths.publish() == ["lw_levels.json"]
        assert _tag(data_dirs.data / "lw_levels.json") == "new"

    def test_publish_只发布_allowed_里的文件(self, data_dirs: SimpleNamespace) -> None:
        (data_dirs.staging / "nlw_levels.json").write_text(
            _snapshot("new"), encoding="utf-8"
        )
        (data_dirs.staging / "idl.json").write_text(
            _snapshot("new-idl"), encoding="utf-8"
        )
        (data_dirs.data / "idl.json").write_text(
            _snapshot("old-idl"), encoding="utf-8"
        )

        moved = paths.publish(allowed={"nlw_levels.json"})

        assert moved == ["nlw_levels.json"]
        assert _tag(data_dirs.data / "idl.json") == "old-idl"
        # 闭包外的文件留在 staging 方便排查，线上保留旧快照
        assert (data_dirs.staging / "idl.json").exists()

    def test_publish_staging_为空时返回空列表(
        self, data_dirs: SimpleNamespace
    ) -> None:
        assert paths.publish() == []

    def test_publish_拒绝替换成读不出条数的文件(
        self, data_dirs: SimpleNamespace
    ) -> None:
        """半截 JSON 是"写坏了"，不是"新数据"：旧快照必须留着。"""
        (data_dirs.data / "nlw_levels.json").write_text(
            _snapshot("OLD"), encoding="utf-8"
        )
        (data_dirs.staging / "nlw_levels.json").write_text(
            '{"levels": [{"id": 1', encoding="utf-8"
        )

        assert paths.publish() == []

        assert _tag(data_dirs.data / "nlw_levels.json") == "OLD"
        assert (data_dirs.staging / "nlw_levels.json").exists()

    def test_publish_拒绝把映射表缩到一条(
        self, data_dirs: SimpleNamespace
    ) -> None:
        """nong_index.json 是 id -> 歌曲 的字典，缩水保护对它也生效。

        以前 _entry_count 只认 {"levels": [...]}，字典一律返回 None，
        于是"从几百条缩到一条"照样发布。
        """
        (data_dirs.data / "nong_index.json").write_text(
            json.dumps({str(i): {"name": f"song{i}"} for i in range(10)}),
            encoding="utf-8",
        )
        (data_dirs.staging / "nong_index.json").write_text(
            json.dumps({"1": {"name": "only-one"}}), encoding="utf-8"
        )

        assert paths.publish() == []

        assert len(_read_json(data_dirs.data / "nong_index.json")) == 10

    def test_publish_映射表变大照常发布(
        self, data_dirs: SimpleNamespace
    ) -> None:
        (data_dirs.data / "nong_index.json").write_text(
            '{"1": {"id": 1}}', encoding="utf-8"
        )
        (data_dirs.staging / "nong_index.json").write_text(
            '{"1": {"id": 1}, "2": {"id": 2}}', encoding="utf-8"
        )

        assert paths.publish() == ["nong_index.json"]
        assert _read_json(data_dirs.data / "nong_index.json") == {
            "1": {"id": 1},
            "2": {"id": 2},
        }

    def test_单个文件替换失败不影响其它文件(
        self, data_dirs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Windows 上文件被占用时 os.replace 会 EPERM。

        以前这条异常会直接从 publish() 冒出去，整个批次停在那一个文件上，
        后面的合格快照一个都发不出去。
        """
        (data_dirs.staging / "nlw_levels.json").write_text(
            _snapshot("NEW"), encoding="utf-8"
        )
        (data_dirs.staging / "idl.json").write_text(
            _snapshot("NEW-IDL"), encoding="utf-8"
        )

        real_replace = paths.os.replace

        def flaky(src: Any, dst: Any) -> None:
            if Path(dst).name == "nlw_levels.json":
                raise PermissionError("被别的进程占着")
            real_replace(src, dst)

        monkeypatch.setattr(paths.os, "replace", flaky)

        assert paths.publish() == ["idl.json"]
        assert not (data_dirs.data / "nlw_levels.json").exists()
        assert (data_dirs.staging / "nlw_levels.json").exists()
        assert _tag(data_dirs.data / "idl.json") == "NEW-IDL"

    def test_publish_没有旧文件时不看条数(
        self, data_dirs: SimpleNamespace
    ) -> None:
        """首次更新没有可比对象，一条也要发布，否则新部署永远拿不到数据。"""
        (data_dirs.staging / "nlw_levels.json").write_text(
            _snapshot("FIRST"), encoding="utf-8"
        )

        assert paths.publish() == ["nlw_levels.json"]
        assert _tag(data_dirs.data / "nlw_levels.json") == "FIRST"

    def test_clear_staging_只删文件不删子目录(
        self, data_dirs: SimpleNamespace
    ) -> None:
        (data_dirs.staging / "a.json").write_text("x", encoding="utf-8")
        (data_dirs.staging / "b.json").write_text("y", encoding="utf-8")
        sub = data_dirs.staging / "sub"
        sub.mkdir()
        (sub / "keep.json").write_text("z", encoding="utf-8")
        (data_dirs.data / "published.json").write_text("keep", encoding="utf-8")

        paths.clear_staging()

        assert list(data_dirs.staging.iterdir()) == [sub]
        assert (sub / "keep.json").exists()  # 子目录里的东西不动
        assert (data_dirs.data / "published.json").exists()  # 已发布的绝不能动

    def test_clear_staging_目录不存在时什么都不做(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(paths, "STAGING_DIR", tmp_path / "nope")
        paths.clear_staging()  # 不该抛


# ==========================================================================
# runner.py —— 直接依赖闭包调度
# ==========================================================================
@pytest.fixture
def fresh_lock(monkeypatch: pytest.MonkeyPatch) -> asyncio.Lock:
    """给每个用例换一把新的 asyncio.Lock。

    模块级那把是 import 期建的，asyncio.Lock 一旦在某个事件循环上用过就绑死了，
    而 pytest-asyncio 每个用例一个新循环 —— 不换的话用例之间会互相污染。
    """
    lock = asyncio.Lock()
    monkeypatch.setattr(runner, "_lock", lock)
    return lock


def _install_jobs(
    monkeypatch: pytest.MonkeyPatch,
    jobs: dict,
    deps: dict | None = None,
    outputs: dict | None = None,
) -> None:
    """Install a small job graph. No downstream job unless deps is given."""
    monkeypatch.setattr(runner, "JOBS", jobs)
    monkeypatch.setattr(runner, "DEPS", deps or {})
    monkeypatch.setattr(runner, "OUTPUTS", outputs or {})


class TestRunnerTables:
    """JOBS / DEPS / OUTPUTS 这三张表本身"""

    def test_jobs_表就是这些且指向对的函数(self) -> None:
        from xiaozu_bot.plugins.gdlevelsearch.updater.jobs import recent_demons

        assert {
            "nlw": nlw.fetch,
            "ids": ids.fetch,
            "lw": lw.fetch,
            "hds": hds.fetch,
            "idl": idl.fetch,
            "lists": lists.fetch,
            "platdiff": platdiff.fetch,
            "tpl": tpl.fetch,
            "pemonlist": pemonlist.fetch,
            "platbatch": platbatch.batch_process,
            "sfh": sfh.fetch,
            "ratedplus": ratedplus.fetch,
            "rated_plat": rated_plat.fetch,
            "recent_demons": recent_demons.fetch,
            "demon_totals": demon_totals.fetch,
            "getmetadata": getmetadata.main,
        } == runner.JOBS

    def test_依赖表只声明直接上游(self) -> None:
        assert runner.DEPS == {
            "getmetadata": ("nlw", "ids", "lw", "hds", "idl"),
            "platbatch": ("tpl", "pemonlist", "platdiff"),
        }
        assert runner.STRICT_JOBS == frozenset({"platbatch"})
        for name, upstreams in runner.DEPS.items():
            assert name in runner.JOBS
            assert all(up in runner.JOBS for up in upstreams)

    def test_输出表覆盖所有会落盘的_job(self) -> None:
        assert set(runner.OUTPUTS) == set(runner.JOBS)
        assert runner.OUTPUTS["getmetadata"] == ()
        assert runner.OUTPUTS["lists"] == ("hdl.json", "mdl.json", "edl.json")


class TestRunnerRunAll:
    """run_all_async 的编排语义：失败只沿 DEPS 传播"""

    async def test_全部成功时发布整个闭包(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def job_nlw() -> None:
            paths.staged("nlw_levels.json").write_text(
                _snapshot("NEW"), encoding="utf-8"
            )

        def job_batch() -> None:
            paths.staged("plat_combined.json").write_text(
                _snapshot("COMBINED"), encoding="utf-8"
            )

        _install_jobs(
            monkeypatch,
            {"nlw": job_nlw, "batch": job_batch},
            {"batch": ("nlw",)},
            {"nlw": ("nlw_levels.json",), "batch": ("plat_combined.json",)},
        )

        result = await runner.run_all_async()

        assert result["failed"] == []
        assert sorted(result["success"]) == ["batch", "nlw"]
        assert result["published"] == ["nlw_levels.json", "plat_combined.json"]
        assert _tag(data_dirs.data / "nlw_levels.json") == "NEW"
        assert _tag(data_dirs.data / "plat_combined.json") == "COMBINED"
        assert list(data_dirs.staging.iterdir()) == []

    async def test_单个_job_失败只跳过它的直接下游(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """核心不变量：失败不横向传染，互不相关的分支照常发布。"""
        (data_dirs.data / "idl.json").write_text(_snapshot("OLD"), encoding="utf-8")
        ran: list[str] = []

        def job_ok() -> None:
            ran.append("nlw")
            paths.staged("nlw_levels.json").write_text(
                _snapshot("NEW"), encoding="utf-8"
            )

        def job_bad() -> None:
            ran.append("idl")
            raise ValueError("表格挂了")

        def job_unrelated() -> None:
            ran.append("sfh")
            paths.staged("nong_index.json").write_text(
                _snapshot("FRESH", "nong_index.json"), encoding="utf-8"
            )

        def job_downstream() -> None:  # pragma: no cover - 不该被跑到
            ran.append("batch")

        _install_jobs(
            monkeypatch,
            {
                "nlw": job_ok,
                "idl": job_bad,
                "sfh": job_unrelated,
                "batch": job_downstream,
            },
            {"batch": ("idl",)},
            {
                "nlw": ("nlw_levels.json",),
                "idl": ("idl.json",),
                "sfh": ("nong_index.json",),
                "batch": ("plat_combined.json",),
            },
        )

        # 部分失败用返回值表达，不再抛异常打断调用方的 reload_all()
        result = await runner.run_all_async()

        assert "nlw" in ran and "sfh" in ran
        assert "batch" not in ran  # 只有直接下游被跳过
        assert {entry["job"] for entry in result["failed"]} == {"idl"}
        assert result["skipped"][0]["job"] == "batch"
        assert "表格挂了" in result["failed"][0]["error"]
        assert result["published"] == ["nlw_levels.json", "nong_index.json"]
        assert _tag(data_dirs.data / "nlw_levels.json") == "NEW"
        assert _tag(data_dirs.data / "nong_index.json") == "FRESH"
        # 失败分支保留旧快照
        assert _tag(data_dirs.data / "idl.json") == "OLD"

    async def test_静默_return_没写文件也算失败(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """tpl/pemonlist/sfh 出错时只 return 不写文件，不能算成功。"""
        _install_jobs(
            monkeypatch,
            {"tpl": lambda: None, "platbatch": lambda: None},
            {"platbatch": ("tpl",)},
            {"tpl": ("tpl.json",), "platbatch": ("plat_combined.json",)},
        )

        result = await runner.run_all_async()

        assert result["failed"][0]["type"] == "MissingOutputError"
        assert result["skipped"][0]["job"] == "platbatch"
        assert result["published"] == []

    async def test_跑之前会清掉上次留下的残渣(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 上一次失败留在 staging 里的半成品
        (data_dirs.staging / "hds_levels.json").write_text("STALE", encoding="utf-8")

        def job_nlw() -> None:
            paths.staged("nlw_levels.json").write_text(
                _snapshot("NEW"), encoding="utf-8"
            )

        _install_jobs(
            monkeypatch, {"nlw": job_nlw},
            outputs={"nlw": ("nlw_levels.json",)},
        )

        result = await runner.run_all_async()

        # 残渣既没被发布，也不在 staging 了
        assert result["published"] == ["nlw_levels.json"]
        assert not (data_dirs.data / "hds_levels.json").exists()
        assert not (data_dirs.staging / "hds_levels.json").exists()

    async def test_同一层的_job_是并发跑的(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """三个 job 在同一个 barrier 上会合 —— 串行跑的话必然超时。"""
        barrier = threading.Barrier(3)

        def make(name: str):
            def _job() -> None:
                barrier.wait(timeout=10)

            _job.__name__ = name
            return _job

        _install_jobs(
            monkeypatch,
            {"a": make("a"), "b": make("b"), "c": make("c")},
        )

        result = await runner.run_all_async()

        assert result["failed"] == [], "barrier 没凑齐说明这一层其实是串行跑的"
        assert sorted(result["success"]) == ["a", "b", "c"]

    async def test_层与层之间是串行的(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[str] = []
        guard = threading.Lock()

        def make(name: str):
            def _job() -> None:
                with guard:
                    events.append(name)

            return _job

        _install_jobs(
            monkeypatch,
            {"a": make("a"), "b": make("b"), "c": make("c")},
            {"c": ("a", "b")},
        )

        await runner.run_all_async()

        assert set(events[:2]) == {"a", "b"}
        assert events[2] == "c"  # 下游一定在上游全部结束之后

    async def test_已经有一个在跑的时候直接拒绝(
        self, fresh_lock: asyncio.Lock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called: list[str] = []
        _install_jobs(monkeypatch, {"a": lambda: called.append("a")})

        async with fresh_lock:
            with pytest.raises(RuntimeError, match="已经有一个更新任务在跑了"):
                await runner.run_all_async()

        assert called == []  # 一个 job 都没起

    async def test_失败结果里带上_job_名和异常类型(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def job_bad() -> None:
            raise KeyError("missing-column")

        _install_jobs(monkeypatch, {"bad": job_bad})

        result = await runner.run_all_async()

        entry = result["failed"][0]
        assert entry["job"] == "bad"
        assert entry["type"] == "KeyError"
        assert "missing-column" in entry["error"]

    def test_run_all_同步版就是把_async_版跑一遍(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 同步入口自己 asyncio.run，所以这个用例必须是同步的
        monkeypatch.setattr(runner, "_lock", asyncio.Lock())

        def job_nlw() -> None:
            paths.staged("nlw_levels.json").write_text(
                _snapshot("NEW"), encoding="utf-8"
            )

        _install_jobs(
            monkeypatch, {"nlw": job_nlw},
            outputs={"nlw": ("nlw_levels.json",)},
        )

        result = runner.run_all()

        assert result["success"] == ["nlw"]
        assert result["published"] == ["nlw_levels.json"]


class TestDependencyIsolation:
    """用真实 DEPS 表回归：idl 挂了不能连累无关分支，也不能冻结 aredl。"""

    @staticmethod
    def _fake_jobs(
        monkeypatch: pytest.MonkeyPatch, failing: set[str]
    ) -> list[str]:
        """Replace every fetcher with a writer, leaving the real tables intact."""
        seen_sources: list[str] = []

        def make_writer(name: str):
            def _job() -> None:
                for filename in runner.OUTPUTS[name]:
                    paths.staged(filename).write_text(
                        _snapshot(f"NEW-{name}", filename), encoding="utf-8"
                    )

            return _job

        def boom() -> None:
            raise RuntimeError("上游挂了")

        def meta(sources) -> dict:
            seen_sources.extend(sources)
            return {"processed": list(sources), "failed": {}}

        fake = {}
        for name in runner.JOBS:
            if name in failing:
                fake[name] = boom
            elif name == "getmetadata":
                fake[name] = meta
            else:
                fake[name] = make_writer(name)
        monkeypatch.setattr(runner, "JOBS", fake)
        return seen_sources

    async def test_idl_失败时_其它分支照常发布且_metadata_只处理成功的上游(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (data_dirs.data / "idl.json").write_text(_snapshot("OLD"), encoding="utf-8")
        seen_sources = self._fake_jobs(monkeypatch, {"idl"})

        result = await runner.run_all_async()

        assert [entry["job"] for entry in result["failed"]] == ["idl"]
        assert "platbatch" in result["success"]  # 平台分支与 idl 无关
        assert "lists" in result["success"]
        assert "getmetadata" in result["success"]
        assert "idl.json" not in seen_sources  # 失败上游不处理
        assert "nlw_levels.json" in seen_sources
        assert "idl.json" not in result["published"]  # 失败上游不发布
        assert "plat_combined.json" in result["published"]
        assert "nong_index.json" in result["published"]
        assert _tag(data_dirs.data / "idl.json") == "OLD"
        assert (data_dirs.data / "nlw_levels.json").exists()
        assert runner.load_last_run()["failed"] == result["failed"]

    async def test_发布被拒绝的闭包要进失败列表(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """任务"成功"但文件被发布器拒了，也必须算这一轮失败。

        以前只有 publish() 里一行 error 日志，`*gdsearch_status` 里这一轮
        仍然显示全部成功，而线上其实还是旧快照。
        """

        def job_truncated() -> None:
            paths.staged("nlw_levels.json").write_text("{半截", encoding="utf-8")

        _install_jobs(
            monkeypatch,
            {"nlw": job_truncated},
            outputs={"nlw": ("nlw_levels.json",)},
        )

        result = await runner.run_all_async()

        assert "nlw" in result["success"]
        assert "nlw_levels.json" not in result["published"]
        assert {
            "job": "publish:nlw_levels.json",
            "error": "staged output was rejected by publish()",
            "type": "PublishRejected",
        } in result["failed"]
        assert runner.load_last_run()["failed"] == result["failed"]
        assert not (data_dirs.data / "nlw_levels.json").exists()

    async def test_platdiff_失败时_platbatch_被跳过但其它分支照常发布(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (data_dirs.data / "plat_combined.json").write_text(
            _snapshot("OLD"), encoding="utf-8"
        )
        self._fake_jobs(monkeypatch, {"platdiff"})

        result = await runner.run_all_async()

        assert [entry["job"] for entry in result["skipped"]] == ["platbatch"]
        assert "plat_combined.json" not in result["published"]
        assert _tag(data_dirs.data / "plat_combined.json") == "OLD"
        # 元数据分支和完全独立的分支都不受影响
        assert "nlw_levels.json" in result["published"]
        assert "ratedplus.json" in result["published"]

    async def test_getmetadata_整层挂掉时_五个榜单文件都不发布(
        self,
        data_dirs: SimpleNamespace,
        fresh_lock: asyncio.Lock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._fake_jobs(monkeypatch, set())

        def bad_meta(sources) -> dict:
            raise RuntimeError("metadata 缓存坏了")

        monkeypatch.setitem(runner.JOBS, "getmetadata", bad_meta)

        result = await runner.run_all_async()

        assert [entry["job"] for entry in result["failed"]] == ["getmetadata"]
        assert "nlw_levels.json" not in result["published"]
        assert "idl.json" not in result["published"]
        assert not (data_dirs.data / "nlw_levels.json").exists()
        # 平台分支不依赖 metadata，照常发布
        assert "plat_combined.json" in result["published"]


# ==========================================================================
# jobs/constants.py
# ==========================================================================
class TestConstants:
    """常量表整表断言 —— 这些 ID / 表名写错了就是整个数据源静默错位"""

    # 这里以前有一条 test_各表的_spreadsheet_id，把 7 个 ID 的字面量和从
    # constants 里 import 进来的同一批字面量对了一遍 —— 抄一遍常量再和自己比，
    # 只有「有人故意改了 ID」时才会红，而那时候它也说不出哪个 ID 才是对的。
    # 真正有价值的只有下面这条「ID 互不相同」：复制粘贴少改一个字母，
    # 两张表会静默读到同一个文档，是这块唯一会自己发生的错。
    # （platrank / platdata 已下线，剩 5 个还在用的 ID。）
    def test_五张活跃表来自五个不同的文档(self) -> None:
        assert len({
            constants.NLW_ID,
            constants.HDS_ID,
            constants.IDS_ID,
            constants.LW_ID,
            constants.PLAT_DIFF_ID,
        }) == 5

    def test_各表的_sheet_名(self) -> None:
        # 原表就是这么拼错的（Levles / Plevles），不要"顺手修好"
        assert constants.NLW_REGULAR_LEVELS_NAME == "Tha Levles"
        assert constants.NLW_PENDING_LEVELS_NAME == "Pending Levles"
        assert constants.NLW_REGULAR_PLATFORMER_LEVELS_NAME == "Tha Plevles"
        assert constants.NLW_PENDING_PLATFORMER_LEVELS_NAME == "Plending Plevles"
        assert constants.HDS_LEVELS_NAME == "THE List"
        assert constants.HDS_PLATFORMER_LEVELS_NAME == "THE Plat List"
        assert constants.IDS_LEVELS_NAME == "Tha Levels"
        assert constants.IDS_PLATFORMER_LEVELS_NAME == "Tha Platformer Levels"
        assert constants.LW_LEVELS_NAME == "Tha Levles"
        assert constants.LW_PENDING_LEVELS_NAME == "Pending Levles"
        assert constants.PLAT_DIFF_NAME == "The Chart"

    def test_改名表的几个代表项(self) -> None:
        # 不数条数：改名表会随开发增删，规模断言只会让加一行改名的改动
        # 无谓变红；代表项本身错了才是真的抄错表。
        assert constants.FRUITY_CREATORS_HDS["durainhead"] == "durianhead"
        assert constants.FRUITY_CREATORS_HDS["iIHogartIi"] == "IHogartI"

        assert constants.FRUITY_LEVELS_NLW["Graphite Wordle"] == "Graphite World"
        assert constants.FRUITY_LEVELS_NLW["troll levle"] == "troll level"
        assert constants.FRUITY_CREATORS_NLW["Meloo Meroo"] == "Meroo"
        assert constants.FRUITY_CREATORS_NLW[""] == ""
        assert constants.FRUITY_LEVELS_IDS["'10"] == "10"
        assert constants.FRUITY_CREATORS_IDS["Shocksidan"] == "Shocksidian"
        assert constants.FRUITY_CREATORS_IDS["not no ob"] == "SaQreeZ"
        assert constants.FRUITY_LEVELS_HDS["ABLAZE (New Info)"] == "ABLAZE"
        # The sheet strikes "NightRise" through; formatting is invisible to the
        # API, so the prefix only disappears through this mapping.
        assert constants.FRUITY_LEVELS_HDS["NightRise Night of Demon"] == "Night of Demon"
        # "Sound of Infinity" is deliberately absent: two different levels share
        # that sheet name and one key cannot map both.
        assert "Sound of Infinity" not in constants.FRUITY_LEVELS_HDS
        # "Hdl level mix" too: renaming it would invalidate the cached id of a
        # stars-0 level that the demon-only matcher can never find again.
        assert "Hdl level mix" not in constants.FRUITY_LEVELS_HDS

    def test_moonthly_前缀是两个带尾空格的月亮(self) -> None:
        assert constants.MOONTHLIES_PREFIX == ["\U0001f31a ", "\U0001f31d "]
        assert all(p.endswith(" ") for p in constants.MOONTHLIES_PREFIX)


# ==========================================================================
# jobs/platdiff.py
# ==========================================================================
def _diff_cols(names: list[str], **over: Any) -> dict:
    n = len(names)
    cols: dict = {
        "names": list(names),
        "ids": [""] * n,
        "creators": [""] * n,
        "tags": [""] * n,
        "enjoyments": [""] * n,
        "videos": [None] * n,
    }
    cols.update(over)
    return cols


class TestPlatDiffModel:
    def test_to_dict_字段齐全且和_from_dict_往返一致(self) -> None:
        """落盘格式就是这 8 个键，注意 sheet_index 落盘时叫 sheetIndex。

        （原来 to_dict 和往返是两条用例，测的是同一份键映射，合成一条。）
        """
        full = {
            "sheetIndex": 7,
            "tier": "5",
            "name": "Null",
            "id": "123",
            "creator": "Someone",
            "tags": "Coin, Deathless",
            "enjoyment": 8.5,
            "video": "https://y/1",
        }
        entry = platdiff.PlatDiff(
            name="Null",
            id="123",
            creator="Someone",
            tags="Coin, Deathless",
            enjoyment=8.5,
            video="https://y/1",
            tier="5",
            sheet_index=7,
        )
        assert entry.to_dict() == full
        assert platdiff.PlatDiff.from_dict(full).to_dict() == full

        # None 也得原样转回来，不能被什么 `or ""` 的兜底吃掉
        sparse = {
            "sheetIndex": 3,
            "tier": "2",
            "name": "Foo",
            "id": "1",
            "creator": "Bar",
            "tags": "",
            "enjoyment": None,
            "video": None,
        }
        assert platdiff.PlatDiff.from_dict(sparse).to_dict() == sparse

    def test_from_dict_缺字段时用默认值(self) -> None:
        entry = platdiff.PlatDiff.from_dict({})
        assert entry.name == ""
        assert entry.id == ""
        assert entry.creator == ""
        assert entry.tags == ""
        assert entry.enjoyment is None
        assert entry.video is None
        assert entry.tier is None
        assert entry.sheet_index == -1

    # _parse_enjoyment 只有四条分支：None / strip 完是空 / float 转得动 /
    # float 转不动。一条分支留一行，原来那 9 行里有 4 行是同一条分支的同义词
    # （"" 和 "   "、"8.5" 和 "-1.5"、"N/A" 和 "8,5"）。
    # "0" 单独留着：0.0 是 falsy，兜底逻辑写歪的话最容易在这里变成 None。
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, None),
            ("   ", None),
            (" 7 ", 7.0),
            ("0", 0.0),
            ("8,5", None),
        ],
    )
    def test_parse_enjoyment(self, raw: str | None, expected: Any) -> None:
        assert platdiff.PlatDiff._parse_enjoyment(raw) == expected


class TestPlatDiffBuild:
    """build_plat_diff_list：把 The Chart 的列还原成分档条目"""

    def test_按_TIER_表头分档(self) -> None:
        cols = _diff_cols(
            ["TIER 1", "Alpha", "Beta", "TIER 2", "Gamma"],
            ids=["", "1", "2", "", "3"],
            creators=["", "A", "B", "", "C"],
        )
        entries = platdiff.build_plat_diff_list(cols)

        assert [(e.name, e.tier, e.id, e.sheet_index) for e in entries] == [
            ("Alpha", "1", "1", 1),
            ("Beta", "1", "2", 2),
            ("Gamma", "2", "3", 4),
        ]

    def test_第一个表头之前的行全丢掉(self) -> None:
        cols = _diff_cols(["Level Name", "Header Junk", "TIER 1", "Alpha"])
        entries = platdiff.build_plat_diff_list(cols)
        assert [e.name for e in entries] == ["Alpha"]

    def test_空行跳过但不中断且_sheet_index_继续走(self) -> None:
        cols = _diff_cols(["TIER 1", "Alpha", "", "   ", "Beta"])
        entries = platdiff.build_plat_diff_list(cols)
        assert [(e.name, e.sheet_index) for e in entries] == [("Alpha", 1), ("Beta", 4)]

    def test_小写的_tier_1_是关卡名不是表头(self) -> None:
        # 源码注释就点了这件事：真有个关卡叫 "tier 1"
        cols = _diff_cols(["TIER 1", "tier 1"])
        entries = platdiff.build_plat_diff_list(cols)
        assert [(e.name, e.tier) for e in entries] == [("tier 1", "1")]

    def test_光秃秃一个_TIER_会把当前档位清空(self) -> None:
        # name[4:] 为空 -> last_tier 变回 None -> 后面的行全被丢掉
        cols = _diff_cols(["TIER 1", "Alpha", "TIER", "Beta"])
        entries = platdiff.build_plat_diff_list(cols)
        assert [e.name for e in entries] == ["Alpha"]

    def test_名字两端空白被裁掉(self) -> None:
        cols = _diff_cols(["TIER 1", "  Alpha  "])
        assert platdiff.build_plat_diff_list(cols)[0].name == "Alpha"

    def test_列长度不齐时用空串和_None_兜底(self) -> None:
        cols = {
            "names": ["TIER 1", "Alpha", "Beta"],
            "ids": ["", "1"],  # 短一截
            "creators": [],
            "tags": [],
            "enjoyments": [],
            "videos": [None, "https://v/1"],
        }
        entries = platdiff.build_plat_diff_list(cols)

        assert [(e.name, e.id, e.creator, e.tags, e.video) for e in entries] == [
            ("Alpha", "1", "", "", "https://v/1"),
            ("Beta", "", "", "", None),
        ]

    def test_enjoyment_解析失败的落成_None(self) -> None:
        cols = _diff_cols(
            ["TIER 1", "Alpha", "Beta", "Gamma"],
            enjoyments=["", "9.25", "??", ""],
        )
        entries = platdiff.build_plat_diff_list(cols)
        assert [e.enjoyment for e in entries] == [9.25, None, None]

    def test_全空输入产出空列表(self) -> None:
        assert platdiff.build_plat_diff_list({}) == []
        assert platdiff.build_plat_diff_list(_diff_cols([])) == []

    def test_隐藏行跳过且不影响分档和行号(self) -> None:
        cols = _diff_cols(
            [
                "TIER 20 - SILENT",
                "Coming never....",
                "TIER 1",
                "Alpha",
                "Hidden Level",
                "Beta",
            ],
            hidden_rows={0, 1, 4},
        )
        entries = platdiff.build_plat_diff_list(cols)
        assert [(e.name, e.tier, e.sheet_index) for e in entries] == [
            ("Alpha", "1", 3),
            ("Beta", "1", 5),
        ]

    def test_fetch_plat_diff_levels_单次网格请求并过滤隐藏行与忽略B列(self) -> None:
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {
                            "properties": {"title": "The Chart"},
                            "data": [
                                {
                                    "rowData": [
                                        {"values": [{"formattedValue": "TIER 20 - SILENT"}]},
                                        {"values": [{"formattedValue": "Coming never...."}]},
                                        {"values": [{"formattedValue": "TIER 1"}]},
                                        {
                                            "values": [
                                                {"formattedValue": "Alpha"},
                                                {"formattedValue": "IGNORED-B"},
                                                {"formattedValue": "12345"},
                                                {"formattedValue": "CreatorA"},
                                                {"formattedValue": "Robot"},
                                                {"formattedValue": "8.5"},
                                                {"hyperlink": "https://v/1"},
                                            ]
                                        },
                                    ],
                                    "rowMetadata": [
                                        {"hiddenByUser": True},
                                        {"hiddenByUser": True},
                                        {},
                                        {},
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ]
        )

        entries = platdiff.fetch_plat_diff_levels(service, "PLAT-ID", "The Chart")
        assert len(service.values_calls) == 0
        assert len(service.get_calls) == 1
        assert service.get_calls[0]["ranges"] == ["'The Chart'!A:G"]
        assert [(e.name, e.id, e.creator, e.tags, e.enjoyment, e.video, e.tier, e.sheet_index) for e in entries] == [
            ("Alpha", "12345", "CreatorA", "Robot", 8.5, "https://v/1", "1", 3)
        ]


class TestPlatDiffCache:
    def test_存读往返(self, data_dirs: SimpleNamespace) -> None:
        entries = platdiff.build_plat_diff_list(
            _diff_cols(["TIER 1", "Alpha"], ids=["", "42"], enjoyments=["", "7"])
        )
        platdiff.save_plat_diff_cache(entries)

        payload = _read_json(data_dirs.staging / "platdiff.json")
        assert isinstance(payload["timestamp"], float)
        assert payload["entries"] == [
            {
                "sheetIndex": 1,
                "tier": "1",
                "name": "Alpha",
                "id": "42",
                "creator": "",
                "tags": "",
                "enjoyment": 7.0,
                "video": None,
            }
        ]

        loaded = platdiff.load_plat_diff_cache()
        assert [e.to_dict() for e in loaded] == payload["entries"]

    def test_缓存不存在时返回空列表(self, data_dirs: SimpleNamespace) -> None:
        assert platdiff.load_plat_diff_cache() == []

    def test_staging_没有就读上一次发布的(self, data_dirs: SimpleNamespace) -> None:
        _write_json(
            data_dirs.data / "platdiff.json",
            {"timestamp": 1.0, "entries": [{"name": "Old", "sheetIndex": 0}]},
        )
        loaded = platdiff.load_plat_diff_cache()
        assert [e.name for e in loaded] == ["Old"]


# ==========================================================================
# jobs/platbatch.py
# ==========================================================================
class TestExtractBaseName:
    # 一行一条分支。原来还有一行 ("Moongrinder (Coin)")，和第一行走的是同一条
    # 分支（有括号且两半都不空），删掉不掉覆盖。
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("Null (Deathless)", ("Null", "Deathless")),
            ("Normal Level", ("Normal Level", None)),
            ("A (B) (C)", ("A (B)", "C")),  # rsplit：只拆最后一对
            ("(Coin)", ("(Coin)", None)),  # 主名为空 -> 不算附属词条
            ("Foo ()", ("Foo ()", None)),  # 后缀为空 -> 不算
            ("Foo (", ("Foo (", None)),  # 没有右括号
            ("Foo )", ("Foo )", None)),  # 没有左括号
            ("", ("", None)),
        ],
    )
    def test_提取主名与后缀(self, name: str, expected: tuple) -> None:
        assert platbatch.extract_base_name(name) == expected


class TestMergePlatData:
    """新的 merge：platdiff 是全集，tpl/pemonlist 只按 level ID 补排名。

    旧实现按 name 合并三张表；重写之后 platdiff 里没有 id 的词条也保留，
    留给 process_derived_levels() 从主词条继承 ID。
    """

    def _write_sources(
        self,
        dirs: SimpleNamespace,
        *,
        tpl_map: dict | None = None,
        pemon_map: dict | None = None,
        platdiff_entries: list | None = None,
    ) -> None:
        if tpl_map is not None:
            _write_json(dirs.staging / "tpl.json", tpl_map)
        if pemon_map is not None:
            _write_json(dirs.staging / "pemonlist.json", pemon_map)
        if platdiff_entries is not None:
            _write_json(
                dirs.staging / "platdiff.json",
                {"timestamp": 0, "entries": platdiff_entries},
            )

    def test_tpl_和_pemonlist_按_id_给_platdiff_补排名(
        self, data_dirs: SimpleNamespace
    ) -> None:
        self._write_sources(
            data_dirs,
            tpl_map={"138993732": {"id": "138993732", "name": "Null", "position": 3}},
            pemon_map={
                "138993732": {"id": "138993732", "name": "Null", "position": "21"}
            },
            platdiff_entries=[
                {"name": "Null", "id": "138993732", "tier": "5", "creator": "A"}
            ],
        )

        level = platbatch.merge_plat_data()["Null"]

        assert level.id == "138993732"
        assert level.tpl == "3"  # 数字 position 也转成 str
        assert level.pemonlist == "21"
        assert (level.tier, level.creator) == ("5", "A")

    def test_id_数字和字符串都能对上(self, data_dirs: SimpleNamespace) -> None:
        # platdiff 里 id 是 int、tpl 里是 str，两边都转成 str 再比
        self._write_sources(
            data_dirs,
            tpl_map={"7": {"id": "7", "position": "2"}},
            platdiff_entries=[{"name": "Null", "id": 7}],
        )
        assert platbatch.merge_plat_data()["Null"].tpl == "2"

    def test_匹配只看_id_不拿_tpl_pemonlist_的_name_改名(
        self, data_dirs: SimpleNamespace
    ) -> None:
        self._write_sources(
            data_dirs,
            tpl_map={"1": {"id": "1", "name": "Old Name", "position": "9"}},
            platdiff_entries=[{"name": "Real Name", "id": "1"}],
        )
        level = platbatch.merge_plat_data()["Real Name"]
        assert level.name == "Real Name"
        assert level.tpl == "9"

    def test_只有_tpl_pemonlist_里有的关卡不会凭空出现(
        self, data_dirs: SimpleNamespace
    ) -> None:
        self._write_sources(
            data_dirs,
            tpl_map={"1": {"id": "1", "position": "3"}},
            pemon_map={"2": {"id": "2", "position": "4"}},
            platdiff_entries=[],
        )
        assert platbatch.merge_plat_data() == {}

    def test_platdiff_没有_id_的词条也保留_等派生阶段继承(
        self, data_dirs: SimpleNamespace
    ) -> None:
        self._write_sources(
            data_dirs,
            platdiff_entries=[
                {"name": "Null", "id": "138993732"},
                {"name": "Null (Deathless)", "tier": "6"},
            ],
        )
        merged = platbatch.merge_plat_data()
        assert set(merged) == {"Null", "Null (Deathless)"}
        assert merged["Null (Deathless)"].id is None
        assert merged["Null (Deathless)"].tier == "6"

    def test_名字为空或全空白的行被丢掉(self, data_dirs: SimpleNamespace) -> None:
        self._write_sources(
            data_dirs,
            platdiff_entries=[
                {"name": "", "id": "1"},
                {"name": "   ", "id": "2"},
            ],
        )
        assert platbatch.merge_plat_data() == {}

    @pytest.mark.parametrize("blank", ["", "   ", None])
    def test_空_ID_的不同写法都算没有_ID(
        self, data_dirs: SimpleNamespace, blank: object
    ) -> None:
        """表格解析把缺 ID 的格子写成空串，而不是 None。

        以前只有 None 算"没有 ID"，于是主关加两个空 ID 变体都写进同一个
        "" 键，前两个被后一个覆盖，等派生阶段要继承 ID 时已经没得继承了。
        """
        self._write_sources(
            data_dirs,
            platdiff_entries=[
                {"name": "Null", "id": "138993732"},
                {"name": "Null (Deathless)", "id": blank, "tier": "6"},
                {"name": "Null (Coin)", "id": blank, "tier": "7"},
            ],
        )

        merged = platbatch.merge_plat_data()

        assert set(merged) == {"Null", "Null (Deathless)", "Null (Coin)"}
        assert merged["Null (Deathless)"].id is None
        assert merged["Null (Coin)"].id is None
        # 派生阶段从主关继承，两个变体都要拿到同一个 ID
        merged = platbatch.process_derived_levels(merged)
        assert merged["Null (Deathless)"].id == "138993732"
        assert merged["Null (Coin)"].id == "138993732"

    def test_平台索引里的空_ID_不占键(self, data_dirs: SimpleNamespace) -> None:
        """tpl/pemonlist 里 id 为空的记录不能都挤到 "" 这个键上。"""
        self._write_sources(
            data_dirs,
            tpl_map={"a": {"id": "", "position": "1"}, "b": {"id": " ", "position": "2"}},
            platdiff_entries=[],
        )

        merged = platbatch.merge_plat_data()

        assert merged == {}

    def test_名字两端空白被裁掉后再合并(self, data_dirs: SimpleNamespace) -> None:
        self._write_sources(
            data_dirs,
            platdiff_entries=[{"name": " Null ", "id": "1", "tier": "5"}],
        )
        merged = platbatch.merge_plat_data()
        assert set(merged) == {"Null"}
        assert (merged["Null"].id, merged["Null"].tier) == ("1", "5")

    @pytest.mark.parametrize(
        ("tags", "expected"),
        [
            ("Coin, Deathless", ["Coin", "Deathless"]),
            ("  Coin ,, Deathless  ", ["Coin", "Deathless"]),
            ("Coin", ["Coin"]),
            ("", []),
            ("   ", []),
            (",,,", []),
            (["Coin", " Deathless "], ["Coin", "Deathless"]),
            (["Coin", "", "  "], ["Coin"]),
            (["Coin", 1], ["Coin", "1"]),
        ],
    )
    def test_tags_字符串按逗号拆_列表逐个规整(
        self, data_dirs: SimpleNamespace, tags: Any, expected: list
    ) -> None:
        self._write_sources(
            data_dirs, platdiff_entries=[{"name": "Null", "tags": tags}]
        )
        assert platbatch.merge_plat_data()["Null"].tags == expected

    def test_tags_缺失时保持空列表(self, data_dirs: SimpleNamespace) -> None:
        self._write_sources(data_dirs, platdiff_entries=[{"name": "Null"}])
        assert platbatch.merge_plat_data()["Null"].tags == []

    def test_tier_creator_enjoyment_video_原样带过来(
        self, data_dirs: SimpleNamespace
    ) -> None:
        self._write_sources(
            data_dirs,
            platdiff_entries=[
                {
                    "name": "Null",
                    "id": "1",
                    "tier": "5",
                    "creator": "Someone",
                    "enjoyment": 8.0,
                    "video": "https://v/1",
                }
            ],
        )
        level = platbatch.merge_plat_data()["Null"]
        assert (level.tier, level.creator) == ("5", "Someone")
        assert (level.enjoyment, level.video) == (8.0, "https://v/1")

    def test_tpl_pemonlist_没有_position_时字段保持_None(
        self, data_dirs: SimpleNamespace
    ) -> None:
        self._write_sources(
            data_dirs,
            tpl_map={"1": {"id": "1", "position": None}},
            pemon_map={"1": {"id": "1"}},
            platdiff_entries=[{"name": "Null", "id": "1"}],
        )
        level = platbatch.merge_plat_data()["Null"]
        assert level.tpl is None
        assert level.pemonlist is None

    def test_源文件缺失时跳过不报错(self, data_dirs: SimpleNamespace) -> None:
        assert platbatch.merge_plat_data() == {}

    def test_部分源文件缺失时其余照常(self, data_dirs: SimpleNamespace) -> None:
        self._write_sources(
            data_dirs,
            platdiff_entries=[{"name": "Null", "id": "1", "tier": "3"}],
        )
        merged = platbatch.merge_plat_data()
        assert set(merged) == {"Null"}
        assert (merged["Null"].tpl, merged["Null"].pemonlist) == (None, None)

    def test_非_dict_的输入行被跳过(self, data_dirs: SimpleNamespace) -> None:
        self._write_sources(
            data_dirs,
            tpl_map={"1": "not-a-dict", "2": {"id": "2", "position": "3"}},
            pemon_map={"3": None, "4": {"id": "4", "position": "5"}},
            platdiff_entries=[
                None,
                "junk",
                {"name": "Null", "id": "2"},
                {"name": "Beta", "id": "4"},
            ],
        )
        merged = platbatch.merge_plat_data()
        assert set(merged) == {"Null", "Beta"}
        assert (merged["Null"].tpl, merged["Beta"].pemonlist) == ("3", "5")

    def test_同名不同_id_的词条只留最后一个(self, data_dirs: SimpleNamespace) -> None:
        # 最终 dict 按 name 为键，撞名时后面的覆盖前面的（会打 warning）
        self._write_sources(
            data_dirs,
            platdiff_entries=[
                {"name": "Null", "id": "1", "tier": "A"},
                {"name": "Null", "id": "2", "tier": "B"},
            ],
        )
        merged = platbatch.merge_plat_data()
        assert set(merged) == {"Null"}
        assert (merged["Null"].id, merged["Null"].tier) == ("2", "B")

    def test_没_id_的那行不会顶掉有_id_的(self, data_dirs: SimpleNamespace) -> None:
        """表格里同一关常被列两次：一次填了 id，一次空着. 空的那份不能赢."""
        self._write_sources(
            data_dirs,
            platdiff_entries=[
                {"name": "Null", "id": "138993732", "tier": "A"},
                {"name": "Null", "id": "", "tier": "B"},
            ],
        )
        merged = platbatch.merge_plat_data()
        assert (merged["Null"].id, merged["Null"].tier) == ("138993732", "A")


class TestResolveSeeIdReferences:
    """id 列写成 `See "X"` 的派生词条：主词条不在榜单里时按名字兜底."""

    def test_主词条在榜单里就直接用它的_id(self) -> None:
        merged = {
            "Base": platbatch.PlatLevel(name="Base", id="777"),
            "Base (Coin)": platbatch.PlatLevel(name="Base (Coin)", id='See "Base"'),
        }
        assert platbatch.resolve_see_id_references(merged, {}) == 1
        assert merged["Base (Coin)"].id == "777"

    def test_主词条不在榜单里时按名字查快照(self) -> None:
        merged = {
            "Third Axis (Coin)": platbatch.PlatLevel(
                name="Third Axis (Coin)", id='See "Third Axis"'
            ),
        }
        assert platbatch.resolve_see_id_references(
            merged, {"third axis": "100890827"}
        ) == 1
        assert merged["Third Axis (Coin)"].id == "100890827"

    def test_两边都找不到就保持原样(self) -> None:
        merged = {"Mystery (Coin)": platbatch.PlatLevel(name="Mystery (Coin)", id='See "Mystery"')}
        assert platbatch.resolve_see_id_references(merged, {}) == 0
        assert merged["Mystery (Coin)"].id == 'See "Mystery"'

    def test_没有指针对时完全不读快照(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom() -> dict[str, str]:
            raise AssertionError("不该去读 GDDL 快照")

        monkeypatch.setattr(platbatch, "load_level_name_index", _boom)
        merged = {"A": platbatch.PlatLevel(name="A", id="1")}
        assert platbatch.resolve_see_id_references(merged) == 0

    def test_负数官方关_id_不会被当成指针(self) -> None:
        merged = {"Official": platbatch.PlatLevel(name="Official", id="-4")}
        assert platbatch.resolve_see_id_references(merged, {}) == 0
        assert merged["Official"].id == "-4"


class TestProcessDerivedLevels:
    def test_附属词条继承主词条的_id_并被反向引用(self) -> None:
        merged = {
            "Null": platbatch.PlatLevel(name="Null", id="123"),
            "Null (Deathless)": platbatch.PlatLevel(name="Null (Deathless)"),
        }
        result = platbatch.process_derived_levels(merged)

        assert result["Null (Deathless)"].derived_from == "Null"
        assert result["Null (Deathless)"].id == "123"
        assert result["Null"].derived_levels == ["Null (Deathless)"]
        assert result["Null"].derived_from is None

    def test_附属词条排在主词条前面也照样认(self) -> None:
        merged = {
            "Null (Coin)": platbatch.PlatLevel(name="Null (Coin)"),
            "Null": platbatch.PlatLevel(name="Null", id="7"),
        }
        result = platbatch.process_derived_levels(merged)
        assert result["Null (Coin)"].id == "7"
        assert result["Null"].derived_levels == ["Null (Coin)"]

    def test_找不到主词条的挑战保留挑战身份_作者括号保持主词条(self) -> None:
        merged = {
            "Orphan (Coin)": platbatch.PlatLevel(name="Orphan (Coin)", id="9"),
            "jeans (Seerys)": platbatch.PlatLevel(name="jeans (Seerys)", id="131293951"),
            "3 Deathless Pillars": platbatch.PlatLevel(
                name="3 Deathless Pillars", id="114662399", tags=["Deathless"]
            ),
            "ECSTASIS": platbatch.PlatLevel(name="ECSTASIS", id="108103482"),
            "ECSTASIS (Unnerfed)": platbatch.PlatLevel(
                name="ECSTASIS (Unnerfed)", id="111340700"
            ),
        }
        result = platbatch.process_derived_levels(merged)
        assert result["Orphan (Coin)"].derived_from == "Orphan"
        assert result["Orphan (Coin)"].id == "9"
        assert result["jeans (Seerys)"].derived_from is None
        assert result["jeans (Seerys)"].id == "131293951"
        assert result["3 Deathless Pillars"].derived_from is None
        assert result["ECSTASIS (Unnerfed)"].derived_from is None
        assert result["ECSTASIS (Unnerfed)"].id == "111340700"

    def test_主词条没有_id_时不覆盖附属词条已有的_id(self) -> None:
        merged = {
            "Null": platbatch.PlatLevel(name="Null", id=None),
            "Null (Coin)": platbatch.PlatLevel(name="Null (Coin)", id="55"),
        }
        result = platbatch.process_derived_levels(merged)
        assert result["Null (Coin)"].id == "55"
        assert result["Null"].derived_levels == ["Null (Coin)"]

    def test_重复调用不会把引用塞两遍(self) -> None:
        merged = {
            "Null": platbatch.PlatLevel(name="Null", id="1"),
            "Null (Coin)": platbatch.PlatLevel(name="Null (Coin)"),
        }
        platbatch.process_derived_levels(merged)
        platbatch.process_derived_levels(merged)
        assert merged["Null"].derived_levels == ["Null (Coin)"]

    def test_一个主词条挂多个附属词条(self) -> None:
        merged = {
            "Null": platbatch.PlatLevel(name="Null", id="1"),
            "Null (Coin)": platbatch.PlatLevel(name="Null (Coin)"),
            "Null (Deathless)": platbatch.PlatLevel(name="Null (Deathless)"),
        }
        platbatch.process_derived_levels(merged)
        assert merged["Null"].derived_levels == ["Null (Coin)", "Null (Deathless)"]


class TestCleanLevelData:
    def test_横杠占位统一清成_None(self) -> None:
        level = platbatch.PlatLevel(name="X", tpl="-", pemonlist="-")
        platbatch.clean_level_data(level)
        assert level.tpl is None
        assert level.pemonlist is None

    def test_正常值不动(self) -> None:
        level = platbatch.PlatLevel(name="X", tpl="12", pemonlist="34")
        platbatch.clean_level_data(level)
        assert (level.tpl, level.pemonlist) == ("12", "34")

    def test_tags_里的三横杠占位被剔掉但仍是列表(self) -> None:
        level = platbatch.PlatLevel(name="X", tags=["---"])
        platbatch.clean_level_data(level)
        assert level.tags == []

        level2 = platbatch.PlatLevel(name="X", tags=["Coin", "---", "Deathless"])
        platbatch.clean_level_data(level2)
        assert level2.tags == ["Coin", "Deathless"]

    @pytest.mark.parametrize(
        ("raw_id", "fixed"),
        [
            ("112363390", "112603907"),
            ("104683046", "0"),
            ("127566338", "0"),
            ("Pending Removal", "0"),
            # 还没出的占位行统一打成 0（不存在），最后被 batch_process 丢掉
            ("---", "0"),
            # 官方关 The Secret Hollow 的实际内部 id 为 5004
            ("Main Level", "5004"),
            ("999", "999"),
            (None, None),
        ],
    )
    def test_ID_FIX_修正表(self, raw_id: str | None, fixed: str | None) -> None:
        level = platbatch.PlatLevel(name="X", id=raw_id)
        platbatch.clean_level_data(level)
        assert level.id == fixed

class TestBatchProcess:
    def test_端到端_合并_派生_清理_排序_落盘(
        self, data_dirs: SimpleNamespace
    ) -> None:
        _write_json(
            data_dirs.staging / "tpl.json",
            {
                #不给相应词条
            },
        )
        _write_json(
            data_dirs.staging / "platdiff.json",
            {
                "entries": [
                    {"name": "Null","id":"138993732" ,"tier": "5", "tags": "Coin, ---", "creator": "A"},
                    {"name": "Null (Deathless)", "tier": "6", "tags": ""},
                ]
            },
        )
        _write_json(
            data_dirs.staging / "pemonlist.json",
            {
                "138993732":{"id":"138993732","name": "Null", "position": "21"}
            },
        )

        merged = platbatch.batch_process()

        payload = _read_json(data_dirs.staging / "plat_combined.json")
        assert isinstance(payload["timestamp"], float)
        names = [item["name"] for item in payload["levels"]]
        # id 被 ID_FIX 打成 "0" 的 Alpha 已被剔除，其余按 name 排序
        assert names == ["Null", "Null (Deathless)"]

        null = payload["levels"][0]
        assert null["id"] == "138993732"
        assert null["tpl"] is None
        assert null["pemonlist"] == "21"
        assert null["tags"] == ["Coin"]  # "---" 被剔掉
        assert null["derived_levels"] == ["Null (Deathless)"]

        derived = payload["levels"][1]
        assert derived["derived_from"] == "Null"
        assert derived["id"] == "138993732"  # 从主词条继承
        assert derived["tier"] == "6"

        # 返回值是清理/过滤之后的 dict 好像还有点问题 我有空再修修
        assert set(merged) == {"Null", "Null (Deathless)"}

    def test_没有任何源文件时也能产出空的_plat_combined(
        self, data_dirs: SimpleNamespace
    ) -> None:
        platbatch.batch_process()
        payload = _read_json(data_dirs.staging / "plat_combined.json")
        assert payload["levels"] == []

    def test_四关回归_挑战隔离_pemon补全_输入顺序无关与确定性(
        self, data_dirs: SimpleNamespace
    ) -> None:
        """Section 2.3 & 8: normal vs challenge separation, Pemon-only preservation, order invariance."""
        _write_json(
            data_dirs.data / "gddl_levels.json",
            {
                "levels": [
                    {"id": 100890827, "name": "Third Axis"},
                    {"id": 106440422, "name": "Mountain Roof"},
                    {"id": 130436879, "name": "Zafield"},
                ]
            },
        )
        _write_json(data_dirs.staging / "tpl.json", {})
        _write_json(
            data_dirs.staging / "pemonlist.json",
            {
                "98222333": {"id": 98222333, "name": "Maethrillian", "position": 517, "creator": "Destriv"},
                "100890827": {"id": 100890827, "name": "Third Axis", "position": 516, "creator": "funwolf7"},
                "555001": {"id": 555001, "name": "10 Rooms For Fun", "position": 480, "creator": "MakerA"},
                "555002": {"id": 555002, "name": "SameTitle", "position": 490, "creator": "PemonAuthor"},
            },
        )
        entries_order_a = [
            {"name": "Maethrillian (Deathless)", "id": "98222333", "tier": "2 - EASY"},
            {"name": "Mountain Roof (Deathless)", "id": "106440422", "tier": "1 - BEGINNER"},
            {"name": "Third Axis (Coin)", "id": 'See "Third Axis"', "tier": "7 - DIFFICULT"},
            {"name": "Zafield (Deathless)", "id": "130436879", "tier": "1 - BEGINNER"},
            {"name": "jeans (Seerys)", "id": "131293951", "tier": "4 - INTERMEDIATE"},
            {"name": "SameTitle", "id": "555099", "tier": "3 - MODERATE"},
            {"name": "Null (Coin)", "id": "123", "tier": "8 - FORMIDABLE"},
            {"name": "Null (Deathless)", "id": "123", "tier": "9 - CRUEL"},
            {"name": "Null", "id": "123", "tier": "6 - CHALLENGING"},
            {"name": "Null", "id": "", "tier": "1 - BEGINNER"},
            {"name": "Ghost (Deathless)", "id": 'See "Ghost"', "tier": "5 - TOUGH"},
        ]

        _write_json(data_dirs.staging / "platdiff.json", {"entries": entries_order_a})
        platbatch.batch_process()
        payload_a = _read_json(data_dirs.staging / "plat_combined.json")

        # Reversed input order must yield the exact same normalized rows & summary.
        _write_json(
            data_dirs.staging / "platdiff.json",
            {"entries": list(reversed(entries_order_a))},
        )
        platbatch.batch_process()
        payload_b = _read_json(data_dirs.staging / "plat_combined.json")

        assert payload_a["levels"] == payload_b["levels"]
        assert payload_a["summary"] == payload_b["summary"]
        assert payload_a["summary"]["unresolved_challenges"] == ["Ghost (Deathless)"]

        by_name = {row["name"]: row for row in payload_a["levels"]}
        # 1) Maethrillian: normal Pemon #517 (no tier), Deathless challenge keeps Tier 2 without Pemon.
        assert by_name["Maethrillian"]["id"] == "98222333"
        assert by_name["Maethrillian"]["pemonlist"] == "517"
        assert by_name["Maethrillian"]["tier"] is None
        assert by_name["Maethrillian"]["derived_from"] is None
        assert by_name["Maethrillian (Deathless)"]["derived_from"] == "Maethrillian"
        assert by_name["Maethrillian (Deathless)"]["tier"] == "2 - EASY"
        assert by_name["Maethrillian (Deathless)"]["pemonlist"] is None

        # 2) Third Axis: normal Pemon #516 (no tier), Coin challenge resolves ID without stealing Pemon.
        assert by_name["Third Axis"]["id"] == "100890827"
        assert by_name["Third Axis"]["pemonlist"] == "516"
        assert by_name["Third Axis"]["tier"] is None
        assert by_name["Third Axis"]["derived_from"] is None
        assert by_name["Third Axis (Coin)"]["id"] == "100890827"
        assert by_name["Third Axis (Coin)"]["derived_from"] == "Third Axis"
        assert by_name["Third Axis (Coin)"]["tier"] == "7 - DIFFICULT"
        assert by_name["Third Axis (Coin)"]["pemonlist"] is None

        # 3 & 4) Mountain Roof & Zafield: only Deathless challenges exist, never main entries.
        assert "Mountain Roof" not in by_name
        assert by_name["Mountain Roof (Deathless)"]["derived_from"] == "Mountain Roof"
        assert "Zafield" not in by_name
        assert by_name["Zafield (Deathless)"]["derived_from"] == "Zafield"

        # Pemon-only normal level preserved without tier; same-name different-ID kept both.
        assert by_name["10 Rooms For Fun"]["id"] == "555001"
        assert by_name["10 Rooms For Fun"]["pemonlist"] == "480"
        assert by_name["10 Rooms For Fun"]["tier"] is None
        assert by_name["SameTitle"]["id"] == "555099"
        assert by_name["SameTitle (PemonAuthor)"]["id"] == "555002"

        # Author disambiguation stays main; same-ID normal + multiple challenges all survive.
        assert by_name["jeans (Seerys)"]["derived_from"] is None
        assert by_name["Null"]["id"] == "123"
        assert by_name["Null"]["tier"] == "6 - CHALLENGING"
        assert set(by_name["Null"]["derived_levels"]) == {"Null (Coin)", "Null (Deathless)"}
        assert by_name["Null (Coin)"]["derived_from"] == "Null"
        assert by_name["Null (Deathless)"]["derived_from"] == "Null"


# ==========================================================================
# jobs/tpl.py + jobs/pemonlist.py —— 两个榜单 API 抓取，结构几乎一样
# ==========================================================================
class TestTplMapping:
    def test_levelID_转成_int_键并规整字段(self) -> None:
        data = [
            {"levelID": "123", "name": "Null", "position": 3, "author": "Someone"},
            {"levelID": 456, "name": "Beta", "position": "7", "author": None},
        ]
        assert tpl.build_level_mapping(data) == {
            123: {"id": 123, "name": "Null", "position": 3, "creator": "Someone"},
            456: {"id": 456, "name": "Beta", "position": "7", "creator": None},
        }

    @pytest.mark.parametrize("level_id", [None, "abc", [], {}])
    def test_拿不到数字_id_就跳过(self, level_id: Any) -> None:
        assert tpl.build_level_mapping([{"levelID": level_id, "name": "X"}]) == {}

    def test_非_dict_和非列表输入都返回空(self) -> None:
        assert tpl.build_level_mapping("junk") == {}
        assert tpl.build_level_mapping([None, "x"]) == {}


class TestTplFetch:
    def test_抓到之后写进_staging(
        self,
        data_dirs: SimpleNamespace,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "gdplatformerlist.com/api/levels",
            make_response(
                200,
                json_data=[
                    {"levelID": "123", "name": "Null", "position": 3, "author": "Someone"}
                ],
            ),
        )

        tpl.fetch()

        assert _read_json(data_dirs.staging / "tpl.json") == {
            "123": {"id": 123, "name": "Null", "position": 3, "creator": "Someone"}
        }
        assert stub_requests.calls[0]["timeout"] == 30

    def test_非_200_直接返回不落盘(
        self,
        data_dirs: SimpleNamespace,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get("gdplatformerlist.com/api/levels", make_response(503))
        assert tpl.fetch() is None
        assert not (data_dirs.staging / "tpl.json").exists()

    def test_解析结果是空映射时保留旧快照(
        self,
        data_dirs: SimpleNamespace,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "gdplatformerlist.com/api/levels", make_response(200, json_data=[])
        )
        tpl.fetch()
        assert not (data_dirs.staging / "tpl.json").exists()

    def test_请求抛异常时不落盘(
        self, data_dirs: SimpleNamespace, stub_requests: Any
    ) -> None:
        stub_requests.get("gdplatformerlist.com/api/levels", RuntimeError("boom"))
        tpl.fetch()
        assert not (data_dirs.staging / "tpl.json").exists()


class TestPemonlistMapping:
    def test_level_id_转成_int_键并规整字段(self) -> None:
        data = {
            "data": [
                {"level_id": "123", "name": "Null", "placement": 3, "creator": "A"},
                {"level_id": 456, "name": "Beta", "placement": "7", "creator": None},
            ]
        }
        assert pemonlist.build_level_mapping(data) == {
            123: {"id": 123, "name": "Null", "position": 3, "creator": "A"},
            456: {"id": 456, "name": "Beta", "position": "7", "creator": None},
        }

    @pytest.mark.parametrize("level_id", [None, "abc", [], {}])
    def test_拿不到数字_id_就跳过(self, level_id: Any) -> None:
        data = {"data": [{"level_id": level_id, "name": "X"}]}
        assert pemonlist.build_level_mapping(data) == {}

    def test_data_不是_dict_或列表时返回空(self) -> None:
        assert pemonlist.build_level_mapping("junk") == {}
        assert pemonlist.build_level_mapping({"data": "junk"}) == {}
        assert pemonlist.build_level_mapping({"data": [None, "x"]}) == {}


class TestPemonlistFetch:
    def test_抓到之后写进_staging(
        self,
        data_dirs: SimpleNamespace,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "pemonlist.com/api/list",
            make_response(
                200,
                json_data={
                    "data": [
                        {"level_id": "123", "name": "Null", "placement": 21, "creator": "A"}
                    ]
                },
            ),
        )

        pemonlist.fetch()

        assert _read_json(data_dirs.staging / "pemonlist.json") == {
            "123": {"id": 123, "name": "Null", "position": 21, "creator": "A"}
        }
        assert stub_requests.calls[0]["timeout"] == 30

    def test_非_200_直接返回不落盘(
        self,
        data_dirs: SimpleNamespace,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get("pemonlist.com/api/list", make_response(503))
        assert pemonlist.fetch() is None
        assert not (data_dirs.staging / "pemonlist.json").exists()

    def test_解析结果是空映射时保留旧快照(
        self,
        data_dirs: SimpleNamespace,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "pemonlist.com/api/list", make_response(200, json_data={"data": []})
        )
        pemonlist.fetch()
        assert not (data_dirs.staging / "pemonlist.json").exists()

    def test_请求抛异常时不落盘(
        self, data_dirs: SimpleNamespace, stub_requests: Any
    ) -> None:
        stub_requests.get("pemonlist.com/api/list", RuntimeError("boom"))
        pemonlist.fetch()
        assert not (data_dirs.staging / "pemonlist.json").exists()


# ==========================================================================
# IDL RSC arrays and split rankings
# ==========================================================================
def _idl_rsc(decoded: str) -> str:
    """Wrap decoded RSC text in one JS-string escaping layer."""
    return decoded.replace("\\", "\\\\").replace('"', '\\"')


def _idl_levels_array_text(levels: list[tuple]) -> str:
    """Current layout: a single ``"levels":[...]`` array."""
    payload = [
        {
            "id": f"id-{position}",
            "formerRank": None,
            "name": name,
            "position": position,
            "publisher": publisher,
            "packs": [{"id": "p", "name": "Pack", "position": 47}],
        }
        for name, position, publisher in levels
    ]
    decoded = (
        'self.__next_f.push([1,"{"levels":'
        + json.dumps(payload, ensure_ascii=False)
        + '}"])'
    )
    return _idl_rsc(decoded)


def _idl_full() -> list[tuple]:
    return [(f"Level {i}", i, f"C{i}") for i in range(1, 151)]


class TestIdlFetch:
    def test_当前格式_main_75_加_extended_75_合并成_150(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get(
            "insanedemonlist.com/main",
            make_response(200, text=_idl_levels_array_text(_idl_full()[:75])),
        )
        stub_requests.get(
            "insanedemonlist.com/extended",
            make_response(200, text=_idl_levels_array_text(_idl_full()[75:])),
        )

        idl.fetch()

        payload = _read_json(data_dirs.staging / "idl.json")
        assert isinstance(payload["timestamp"], float)
        assert [item["position"] for item in payload["levels"]] == [
            str(i) for i in range(1, 151)
        ]
        assert payload["levels"][0] == {
            "position": "1",
            "name": "Level 1",
            "creator": "c1",
        }
        assert payload["levels"][-1] == {
            "position": "150",
            "name": "Level 150",
            "creator": "c150",
        }
        assert stub_requests.urls == [idl.MAIN_URL, idl.EXTENDED_URL]

    def test_complete_main_skips_extended(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get(
            "insanedemonlist.com/main",
            make_response(200, text=_idl_levels_array_text(_idl_full())),
        )

        idl.fetch()

        payload = _read_json(data_dirs.staging / "idl.json")
        assert [item["position"] for item in payload["levels"]] == [
            str(i) for i in range(1, 151)
        ]
        assert stub_requests.urls == [idl.MAIN_URL]

    @pytest.mark.parametrize("page", [
        '{"level":{"name":"x","position":1,"publisher":"p"}}',
        '{"levels":[{"name":"x","position":1}]}',
        '{"levels":[{"name":"x","position":1,"publisher":"p"}',
    ])
    def test_invalid_layout_never_publishes(
        self, page, data_dirs, monkeypatch, stub_requests, make_response
    ):
        output = data_dirs.staging / "idl.json"
        monkeypatch.setattr(idl, "OUTPUT_PATH", output)
        stub_requests.get(idl.MAIN_URL, make_response(200, text=_idl_rsc(page)))
        with pytest.raises(RuntimeError, match="levels"):
            idl.fetch()
        assert not output.exists()

    def test_RSC_重复渲染同一排名时按_position_去重(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        full = _idl_full()
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get(
            "insanedemonlist.com/main",
            make_response(200, text=_idl_levels_array_text(full + full)),
        )

        idl.fetch()

        payload = _read_json(data_dirs.staging / "idl.json")
        assert [item["position"] for item in payload["levels"]] == [
            str(i) for i in range(1, 151)
        ]
        assert stub_requests.urls == [idl.MAIN_URL]

    def test_extended_重定向回_main_时按排名去重(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        full = _idl_full()
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get(
            "insanedemonlist.com/main",
            make_response(200, text=_idl_levels_array_text(full[:149])),
        )
        stub_requests.get(
            "insanedemonlist.com/extended",
            make_response(200, text=_idl_levels_array_text(full)),
        )

        idl.fetch()

        payload = _read_json(data_dirs.staging / "idl.json")
        assert [item["position"] for item in payload["levels"]] == [
            str(i) for i in range(1, 151)
        ]

    def test_名字里的转义字符能正确还原(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        levels = [(f"Level {i}", i, f"C{i}") for i in range(2, 151)]
        levels.append(('Quote " and \\ slash', 1, "Creator1"))
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get(
            "insanedemonlist.com/main",
            make_response(200, text=_idl_levels_array_text(levels)),
        )

        idl.fetch()

        payload = _read_json(data_dirs.staging / "idl.json")
        assert payload["levels"][0]["name"] == 'Quote " and \\ slash'

    def test_条数不是_150_就抛_RuntimeError_不落盘(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get(
            "insanedemonlist.com/main",
            make_response(200, text=_idl_levels_array_text([("Only", 1, "c")])),
        )
        stub_requests.get(
            "insanedemonlist.com/extended",
            make_response(200, text=_idl_levels_array_text([("Only", 1, "c")])),
        )

        with pytest.raises(RuntimeError, match="150"):
            idl.fetch()
        assert not (data_dirs.staging / "idl.json").exists()

    def test_排名不连续也不落盘(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        broken = [(f"Level {i}", i, f"C{i}") for i in range(1, 150)]
        broken.append(("Duplicate #1", 1, "c"))
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get(
            "insanedemonlist.com/main", make_response(200, text=_idl_levels_array_text(broken))
        )
        stub_requests.get(
            "insanedemonlist.com/extended",
            make_response(200, text=_idl_levels_array_text(broken)),
        )

        with pytest.raises(RuntimeError, match="150"):
            idl.fetch()
        assert not (data_dirs.staging / "idl.json").exists()

    def test_missing_array_logs_markers_without_publishing(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get(
            "insanedemonlist.com/main",
            make_response(200, text="<html>no levels here</html>"),
        )

        with pytest.raises(RuntimeError, match="markers="):
            idl.fetch()
        assert not (data_dirs.staging / "idl.json").exists()
        assert stub_requests.urls == [idl.MAIN_URL]

    def test_HTTP_错误直接抛出去(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        monkeypatch.setattr(idl, "OUTPUT_PATH", data_dirs.staging / "idl.json")
        stub_requests.get("insanedemonlist.com/main", make_response(503))
        stub_requests.get("insanedemonlist.com/extended", make_response(503))

        with pytest.raises(http_transport.ServiceUnavailable):
            idl.fetch()
        assert not (data_dirs.staging / "idl.json").exists()


# ==========================================================================
# jobs/lists.py —— hdl/mdl/edl 三个榜单：_list.json + 逐关 json
# ==========================================================================
def _stub_lists_routes(
    stub_requests: Any,
    make_response: Any,
    base_url: str,
    names: list,
    name_map: dict | None = None,
) -> None:
    stub_requests.get(f"{base_url}/_list.json", make_response(200, json_data=list(names)))
    if name_map is not None:
        stub_requests.get(
            f"{base_url}/_name_map.json", make_response(200, json_data=name_map)
        )
    for position, name in enumerate(names, start=1):
        stub_requests.get(
            f"{base_url}/{name}.json",
            make_response(
                200,
                json_data={"id": position * 10, "author": position, "name": name},
            ),
        )


class TestListsLevelFetch:
    def test_带_name_map_时作者_id_换成作者名(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            "https://hdl.pages.dev/data/Alpha.json",
            make_response(200, json_data={"id": 11, "author": 1, "name": "Alpha"}),
        )
        out = lists._fetch_level(
            "https://hdl.pages.dev/data",
            "Alpha",
            3,
            {"1": "Mapper"},
            lists.RequestSession(),
        )
        assert out == {
            "id": "11",
            "position": "3",
            "name": "Alpha",
            "creator": "Mapper",
        }

    def test_name_map_查不到时原样用_author_id(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            "https://hdl.pages.dev/data/Alpha.json",
            make_response(200, json_data={"id": 11, "author": 2, "name": "Alpha"}),
        )
        out = lists._fetch_level(
            "https://hdl.pages.dev/data",
            "Alpha",
            1,
            {"1": "Mapper"},
            lists.RequestSession(),
        )
        assert out["creator"] == "2"

    def test_没有_name_map_时作者就是_author_id(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            "https://hdl.pages.dev/data/Alpha.json",
            make_response(200, json_data={"id": 11, "author": 7, "name": "Alpha"}),
        )
        out = lists._fetch_level(
            "https://hdl.pages.dev/data", "Alpha", 1, None, lists.RequestSession()
        )
        assert out["creator"] == "7"


class TestListsListFetch:
    def test_按_position_顺序返回(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        base = "https://hdl.pages.dev/data"
        _stub_lists_routes(
            stub_requests, make_response, base, ["Alpha", "Beta"]
        )
        out = lists._fetch_list(base, False)
        assert [item["name"] for item in out] == ["Alpha", "Beta"]
        assert [item["position"] for item in out] == ["1", "2"]
        # 没有 name_map，作者就是 author_id 的字符串
        assert [item["creator"] for item in out] == ["1", "2"]

    def test_use_name_map_才拉_name_map(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        base = "https://hdl.pages.dev/data"
        _stub_lists_routes(
            stub_requests, make_response, base, ["Alpha", "Beta"], {"1": "Mapper"}
        )
        out = lists._fetch_list(base, True)
        assert out[0]["creator"] == "Mapper"
        assert any("_name_map.json" in url for url in stub_requests.urls)

    def test_超过_150_个只取前_150(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        base = "https://hdl.pages.dev/data"
        names = [f"Lv{i}" for i in range(1, 152)]
        # 只登记前 150 个的关卡路由；第 151 个要是真去请求会 NetworkBlocked
        _stub_lists_routes(stub_requests, make_response, base, names)
        out = lists._fetch_list(base, False)
        assert len(out) == 150
        assert out[-1]["name"] == "Lv150"

    def test_单个关卡失败时带上名次和名字(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        base = "https://hdl.pages.dev/data"
        stub_requests.get(f"{base}/_list.json", make_response(200, json_data=["Alpha", "Beta"]))
        stub_requests.get(
            f"{base}/Alpha.json",
            make_response(200, json_data={"id": 1, "author": 1, "name": "Alpha"}),
        )
        stub_requests.get(f"{base}/Beta.json", requests.HTTPError("boom"))

        with pytest.raises(RuntimeError, match="Beta"):
            lists._fetch_list(base, False)


class TestListsFetch:
    def test_三个榜单并发抓取并各自落盘(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        configs = {
            "hard": {
                "base_url": "https://hdl.example/data",
                "use_name_map": True,
                "output_name": "hdl",
            },
            "medium": {
                "base_url": "https://mdl.example/data",
                "use_name_map": False,
                "output_name": "mdl",
            },
            "easy": {
                "base_url": "https://edl.example/data",
                "use_name_map": False,
                "output_name": "edl",
            },
        }
        monkeypatch.setattr(
            lists,
            "LISTS",
            {
                name: {
                    **cfg,
                    "output": data_dirs.staging / f"{cfg['output_name']}.json",
                }
                for name, cfg in configs.items()
            },
        )
        for cfg in configs.values():
            _stub_lists_routes(
                stub_requests,
                make_response,
                cfg["base_url"],
                ["Alpha", "Beta"],
                {"1": "Mapper"} if cfg["use_name_map"] else None,
            )

        lists.fetch()

        hard = _read_json(data_dirs.staging / "hdl.json")
        assert [item["name"] for item in hard] == ["Alpha", "Beta"]
        assert [item["creator"] for item in hard] == ["Mapper", "2"]
        medium = _read_json(data_dirs.staging / "mdl.json")
        assert [item["creator"] for item in medium] == ["1", "2"]
        assert _read_json(data_dirs.staging / "edl.json") == medium


# ==========================================================================
# jobs/nlw.py + jobs/ids.py + jobs/hds.py + jobs/lw.py
#
# 这四个 `build_level_list` 现在都转给 `jobs/sheet_table.py`，各自只剩一份 spec。
# 用例仍按「共有 / 部分共有 / 某表独有」三层分：
#   1. 四张表共有的骨架  -> TestSheetBuildersCommon，按 (模块, 造列助手, 造表头)
#      参数化，以后再加一张表只要多一行参数，不用再抄一遍用例；
#   2. 只有部分表有的分支 -> 也在那个类里，但参数只列有这条分支的表
#      （比如 FRUITY 改名表只有 nlw/ids/hds 有，enjoyment 只有 nlw/lw 有）；
#   3. 某张表独有的分支   -> 留在下面各自的 TestXxxBuild 里，一条都没少。
# ==========================================================================
def _nlw_cols(levels: list[str], **over: Any) -> dict:
    n = len(levels)
    cols: dict = {
        "levels": list(levels),
        "creators": [""] * n,
        "checkpoints": [None] * n,
        "lengths": [""] * n,
        "skillsets": [""] * n,
        "enjoyments": [""] * n,
        "descriptions": [""] * n,
        "videos": [None] * n,
    }
    cols.update(over)
    return cols


def _ids_cols(levels: list[str], **over: Any) -> dict:
    n = len(levels)
    cols: dict = {
        "levels": list(levels),
        "creators": [""] * n,
        "lengths": [""] * n,
        "checkpoints": [None] * n,
        "skillsets": [""] * n,
        "descriptions": [""] * n,
        "videos": [None] * n,
    }
    cols.update(over)
    return cols


def _hds_cols(levels: list[str], **over: Any) -> dict:
    return _ids_cols(levels, **over)


def _lw_cols(levels: list[str], **over: Any) -> dict:
    n = len(levels)
    cols: dict = {
        "levels": list(levels),
        "creators": [""] * n,
        "lengths": [""] * n,
        "skillsets": [""] * n,
        "enjoyments": [""] * n,
        "descriptions": [""] * n,
        "videos": [None] * n,
    }
    cols.update(over)
    return cols


def _bar_header(tier: str) -> str:
    """nlw / lw 的分档表头长这样：`| Extreme Tier`"""
    return f"| {tier} Tier"


def _arrow_header(tier: str) -> str:
    """ids / hds 的分档表头长这样：`↓ Extreme ↓`"""
    return f"{ARROW} {tier} {ARROW}"


# 四张表都会产出的字段
_BASE_FIELDS = {
    "sheetIndex",
    "tier",
    "name",
    "creator",
    "length",
    "skillset",
    "description",
    "video",
}

# (模块, 造列助手, 造表头, 这张表比公共字段多出来的字段)
_ALL_SHEETS = [
    pytest.param(nlw, _nlw_cols, _bar_header, {"enjoyment", "checkpoints"}, id="nlw"),
    pytest.param(ids, _ids_cols, _arrow_header, {"checkpoints"}, id="ids"),
    pytest.param(hds, _hds_cols, _arrow_header, {"checkpoints"}, id="hds"),
    pytest.param(lw, _lw_cols, _bar_header, {"enjoyment"}, id="lw"),
]

# 有 checkpoints 列、有 FRUITY 改名表的那三张（lw 两样都没有，见 TestLwBuild）
_FRUITY_SHEETS = [
    pytest.param(nlw, _nlw_cols, _bar_header, id="nlw"),
    pytest.param(ids, _ids_cols, _arrow_header, id="ids"),
    pytest.param(hds, _hds_cols, _arrow_header, id="hds"),
]

# 用竖线表头、带 enjoyment 列的那两张
_BAR_SHEETS = [
    pytest.param(nlw, _nlw_cols, id="nlw"),
    pytest.param(lw, _lw_cols, id="lw"),
]


class TestSheetBuildersCommon:
    """四份 build_level_list 共有（或三份/两份共有）的行为，按表参数化"""

    @pytest.mark.parametrize(("mod", "make_cols", "header", "extra_fields"), _ALL_SHEETS)
    def test_骨架_表头分档_表头前的行丢掉_sheetIndex_按原始行号_空白裁掉(
        self, mod: Any, make_cols: Any, header: Any, extra_fields: set
    ) -> None:
        cols = make_cols(
            ["Junk", header("Extreme"), "Alpha", header("Insane"), "Beta"],
            creators=["", "", "AuthorA", "", "AuthorB"],
            skillsets=["", "", "  memory  ", "", ""],
            descriptions=["", "", "  长得像  ", "", ""],
        )
        entries = mod.build_level_list(cols)

        # 表头行本身不产出条目；表头之前的 "Junk" 因为 last_tier 还是 None 被丢掉；
        # sheetIndex 记的是原始行号（把丢掉的行也算进去），不是产出序号
        assert [
            (e["name"], e["tier"], e["creator"], e["sheetIndex"]) for e in entries
        ] == [
            ("Alpha", "Extreme", "AuthorA", 2),
            ("Beta", "Insane", "AuthorB", 4),
        ]
        # 技能点和描述两端空白被裁掉
        assert entries[0]["skillset"] == "memory"
        assert entries[0]["description"] == "长得像"
        # 字段集：公共那批 + 这张表自己多出来的（反过来也钉住了「ids/hds 没有
        # enjoyment」「lw 没有 checkpoints」）
        assert set(entries[0]) == _BASE_FIELDS | extra_fields
        # 一列都没有时不炸，产出空列表
        assert mod.build_level_list(make_cols([])) == []

    @pytest.mark.parametrize(("mod", "make_cols", "header"), _FRUITY_SHEETS)
    def test_中间的空关卡名跳过而不中断_且存档点空值落成_None(
        self, mod: Any, make_cols: Any, header: Any
    ) -> None:
        """空名字行只是分隔行或没回填的公式，不能把后面整段关卡一起丢掉。

        get_column_values 把空单元格映射成 ""，以前 `if not lvl: break` 让
        表格中间任何一行空名字截断整张表，而 publish() 的 50% 下限拦不住
        "丢 40%"。只剩空白的格子还会被当成一条关卡（nlw/lw 会把它 strip 成
        空名字）。sheetIndex 仍然记原始行号，跳过的空行照样占号。
        """
        gap = make_cols([header("A"), "Alpha", "", "  ", "Beta"])
        assert [(e["name"], e["sheetIndex"]) for e in mod.build_level_list(gap)] == [
            ("Alpha", 1),
            ("Beta", 4),
        ]

        filled = make_cols([header("A"), "Alpha"], checkpoints=[None, "  3  "])
        assert mod.build_level_list(filled)[0]["checkpoints"] == "3"
        blank = make_cols([header("A"), "Alpha"], checkpoints=[None, ""])
        assert mod.build_level_list(blank)[0]["checkpoints"] is None

    # 三张表各带一份 FRUITY 改名表（表内容本身在 TestConstants 里对）。
    # hds 那行的作者名故意用了张表里没有的：FRUITY_CREATORS_HDS 是空表，
    # 走的是「查不到就原样透传」那条路。
    # rename = ((表里的关卡名, 改完的), (表里的作者名, 改完的))
    @pytest.mark.parametrize(
        ("mod", "make_cols", "header", "rename"),
        [
            pytest.param(
                nlw, _nlw_cols, _bar_header,
                (("troll levle", "troll level"), ("Meloo Meroo", "Meroo")),
                id="nlw",
            ),
            pytest.param(
                ids, _ids_cols, _arrow_header,
                (("'10", "10"), ("Shocksidan", "Shocksidian")),
                id="ids",
            ),
            pytest.param(
                hds, _hds_cols, _arrow_header,
                (("ABLAZE (New Info)", "ABLAZE"), ("Whoever", "Whoever")),
                id="hds",
            ),
        ],
    )
    def test_关卡名和作者名走各自的改名表(
        self, mod: Any, make_cols: Any, header: Any, rename: tuple
    ) -> None:
        (raw_name, want_name), (raw_creator, want_creator) = rename
        cols = make_cols([header("A"), raw_name], creators=["", raw_creator])
        entry = mod.build_level_list(cols)[0]
        assert (entry["name"], entry["creator"]) == (want_name, want_creator)

    @pytest.mark.parametrize(("mod", "make_cols"), _BAR_SHEETS)
    def test_Shortcuts_整档和_None_Yet_占位都跳过但不中断(
        self, mod: Any, make_cols: Any
    ) -> None:
        cols = make_cols(
            ["| Shortcuts", "Jump To X", _bar_header("A"), "None Yet!", "Alpha"]
        )
        assert [e["name"] for e in mod.build_level_list(cols)] == ["Alpha"]

    # 这些行一出现就 break，后面的全不要。两类混在一起：`Not enough levels
    # for you?` 是个**档名**，其余是关卡名那一列里的收尾提示行。
    @pytest.mark.parametrize(
        ("mod", "make_cols", "stoppers"),
        [
            pytest.param(
                nlw, _nlw_cols,
                [
                    _bar_header("Not enough levels for you?"),
                    "Can't find an extreme you like?",
                    "If you STILL can't find an extreme, try this",
                ],
                id="nlw",
            ),
            pytest.param(
                lw, _lw_cols,
                [
                    _bar_header("Not enough levels for you?"),
                    "Can't find an extreme you like?",
                    "If you STILL can't find an extreme, try this",
                    "More info on pending levels here.",  # 这句只有 lw 认
                ],
                id="lw",
            ),
        ],
    )
    def test_这些行一出现就收工(
        self, mod: Any, make_cols: Any, stoppers: list[str]
    ) -> None:
        for stopper in stoppers:
            cols = make_cols([_bar_header("A"), "Alpha", stopper, "Beta"])
            assert [e["name"] for e in mod.build_level_list(cols)] == ["Alpha"], stopper

    @pytest.mark.parametrize(("mod", "make_cols"), _BAR_SHEETS)
    def test_enjoyment_转得动就转_转不动落成_None(
        self, mod: Any, make_cols: Any
    ) -> None:
        cols = make_cols(
            [_bar_header("A"), "Alpha", "Beta", "Gamma", "Delta"],
            enjoyments=["", "9.1", "", "n/a", "0"],
        )
        # "0" 单独摆一格：0.0 是 falsy，兜底写歪了最容易在这里变成 None
        assert [e["enjoyment"] for e in mod.build_level_list(cols)] == [
            9.1, None, None, 0.0
        ]

    @pytest.mark.parametrize(
        ("mod", "make_cols", "raw_tier"),
        [
            pytest.param(ids, _ids_cols, "Hard Demon/Extreme Demon Rerates", id="ids"),
            pytest.param(hds, _hds_cols, "Plegacy", id="hds"),
        ],
    )
    def test_特定档名会被改写成_Legacy(
        self, mod: Any, make_cols: Any, raw_tier: str
    ) -> None:
        cols = make_cols([_arrow_header(raw_tier), "Alpha", "Beta"])
        assert [e["tier"] for e in mod.build_level_list(cols)] == ["Legacy", "Legacy"]

    # 审阅意见怀疑 hds 的 "Demoted"/"Promoted" 和 ids 的 rerates 会把
    # last_tier 改成 Legacy 之后再也不复位。表里每个档位都以 `↓ X ↓` 表头
    # 开头，这一步在读到下一关之前就把 last_tier 覆盖掉了，所以实际只覆盖
    # 当前档位；生产快照也对得上（hds 的 147 条 Legacy = Graveyard 63 +
    # Plegacy 84，ids 的 68 条 = rerates 整段，两段下面都还是正常档位）。
    # 这条用例把"下一个表头就复位"钉住，避免以后改成整表生效。
    @pytest.mark.parametrize(
        ("mod", "make_cols", "rows", "expected"),
        [
            pytest.param(
                hds,
                _hds_cols,
                [
                    _arrow_header("A"), "Alpha",
                    _arrow_header("Graveyard"), "Demoted", "Beta", "Promoted", "Gamma",
                    _arrow_header("B"), "Delta",
                ],
                [
                    ("Alpha", "A"),
                    ("Beta", "Legacy"),
                    ("Gamma", "Legacy"),
                    ("Delta", "B"),
                ],
                id="hds",
            ),
            pytest.param(
                ids,
                _ids_cols,
                [
                    _arrow_header("A"), "Alpha",
                    _arrow_header("Hard Demon/Extreme Demon Rerates"), "Beta", "Gamma",
                    _arrow_header("B"), "Delta",
                ],
                [
                    ("Alpha", "A"),
                    ("Beta", "Legacy"),
                    ("Gamma", "Legacy"),
                    ("Delta", "B"),
                ],
                id="ids",
            ),
        ],
    )
    def test_Legacy_只覆盖当前档位_下一个表头就复位(
        self, mod: Any, make_cols: Any, rows: list[str], expected: list[tuple]
    ) -> None:
        # 段内的 Demoted/Promoted 标记行不产出条目，档位里的关卡照常保留
        entries = mod.build_level_list(make_cols(rows))
        assert [(e["name"], e["tier"]) for e in entries] == expected

    @pytest.mark.parametrize(("mod", "make_cols", "header", "_extra"), _ALL_SHEETS)
    def test_隐藏行跳过_不改分档且保留原_sheetIndex(
        self, mod: Any, make_cols: Any, header: Any, _extra: set
    ) -> None:
        cols = make_cols(
            [
                header("Extreme"),
                "Alpha",
                "Hidden Removed",
                header("Hidden Tier"),
                "Beta",
            ],
            hidden_rows={2, 3},
        )
        entries = mod.build_level_list(cols)
        assert [(e["name"], e["tier"], e["sheetIndex"]) for e in entries] == [
            ("Alpha", "Extreme", 1),
            ("Beta", "Extreme", 4),
        ]


class TestNlwBuild:
    """nlw 独有的分支（共有的那些在 TestSheetBuildersCommon）"""

    def test_月更前缀被剥掉(self) -> None:
        prefix = constants.MOONTHLIES_PREFIX[0]
        cols = _nlw_cols([_bar_header("A"), prefix + "Some Level"])
        assert nlw.build_level_list(cols)[0]["name"] == "Some Level"

    def test_周更日期行不是关卡(self) -> None:
        """pending 表里 "1 week = 12-14-2026" 是随日期滚动的标签行。

        日期每周都变，FRUITY 键留不住，只能在这里按形状过滤；不过滤的话它
        每轮都会变成一个「查无此关」丢进待匹配清单。
        """
        cols = _nlw_cols(
            [
                _bar_header("A"),
                "Alpha",
                "1 week = 12-14-2026",
                "2 weeks = 12-21-2026",
                "Beta",
            ]
        )
        assert [e["name"] for e in nlw.build_level_list(cols)] == ["Alpha", "Beta"]

    def test_像日期的正常关名不被误伤(self) -> None:
        """过滤条件要卡住 "N week(s) = MM-DD-YYYY"，别的写法照常当关卡。"""
        cols = _nlw_cols(
            [
                _bar_header("A"),
                "1 week = 12-14",
                "12-14-2026",
                "week = 12-14-2026",
                "Beta",
            ]
        )
        assert [e["name"] for e in nlw.build_level_list(cols)] == [
            "1 week = 12-14",
            "12-14-2026",
            "week = 12-14-2026",
            "Beta",
        ]

    def test_底端隐藏的已降级关卡不会混入最后档位(self) -> None:
        """Regression test for hidden staff-archived rows under Excruciating Tier."""
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {
                            "properties": {"title": "Tha Plevles"},
                            "data": [
                                {
                                    "rowData": [
                                        {"values": [{}, {"formattedValue": "| Inexorable Tier"}]},
                                        {
                                            "values": [
                                                {"hyperlink": "https://v/1"},
                                                {"formattedValue": "delightful climb"},
                                                {"formattedValue": "creatorA"},
                                                {"formattedValue": "3"},
                                                {"formattedValue": "Precision", "note": "hard"},
                                                {"formattedValue": "8.0"},
                                                {"formattedValue": "desc", "note": "extra"},
                                            ]
                                        },
                                        {"values": [{}, {"formattedValue": "| Excruciating Tier"}]},
                                        {"values": [{}, {"formattedValue": "None Yet!"}]},
                                        {},
                                        {
                                            "values": [
                                                {"hyperlink": "https://v/2"},
                                                {"formattedValue": "The Tower XXII"},
                                                {"formattedValue": "o1iv3"},
                                            ]
                                        },
                                    ],
                                    "rowMetadata": [
                                        {},
                                        {},
                                        {},
                                        {},
                                        {},
                                        {"hiddenByUser": True},
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ]
        )

        entries = nlw.fetch_levels(service, "Tha Plevles", platformer=True)
        assert len(service.values_calls) == 0
        assert len(service.get_calls) == 1
        assert service.get_calls[0]["ranges"] == ["'Tha Plevles'!A:G"]
        assert [(e["name"], e["tier"], e["sheetIndex"], e["skillset"], e["description"], e["video"]) for e in entries] == [
            ("delightful climb", "Inexorable", 1, "Precision[hard]", "desc[extra]", "https://v/1"),
        ]

    def test_fetch_all_levels_四张工作表合并为一次_Sheets_请求且按标题对齐(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Return sheets in reverse tab order to verify title-based matching."""
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {
                            "properties": {"title": constants.NLW_REGULAR_PLATFORMER_LEVELS_NAME},
                            "data": [
                                {
                                    "rowData": [
                                        {"values": [{}, {"formattedValue": "| Inexorable Tier"}]},
                                        {"values": [{}, {"formattedValue": "PlatLvl"}]},
                                    ]
                                }
                            ],
                        },
                        {
                            "properties": {"title": constants.NLW_PENDING_PLATFORMER_LEVELS_NAME},
                            "data": [
                                {
                                    "rowData": [
                                        {"values": [{}, {"formattedValue": "| Pending Tier"}]},
                                        {"values": [{}, {"formattedValue": "PendPlatLvl"}]},
                                    ]
                                }
                            ],
                        },
                        {
                            "properties": {"title": constants.NLW_PENDING_LEVELS_NAME},
                            "data": [
                                {
                                    "rowData": [
                                        {"values": [{}, {"formattedValue": "| Pending Tier"}]},
                                        {"values": [{}, {"formattedValue": "PendRegLvl"}]},
                                    ]
                                }
                            ],
                        },
                        {
                            "properties": {"title": constants.NLW_REGULAR_LEVELS_NAME},
                            "data": [
                                {
                                    "rowData": [
                                        {"values": [{}, {"formattedValue": "| Beginner Tier"}]},
                                        {"values": [{}, {"formattedValue": "RegLvl"}]},
                                    ]
                                }
                            ],
                        },
                    ]
                }
            ]
        )
        monkeypatch.setattr(googlesheetapi.SheetAPI, "get_service", staticmethod(lambda: service))

        data = nlw.fetch_all_levels()
        assert len(service.values_calls) == 0
        assert len(service.get_calls) == 1
        assert service.get_calls[0]["ranges"] == [
            f"'{constants.NLW_REGULAR_LEVELS_NAME}'!A:G",
            f"'{constants.NLW_PENDING_LEVELS_NAME}'!A:G",
            f"'{constants.NLW_PENDING_PLATFORMER_LEVELS_NAME}'!A:G",
            f"'{constants.NLW_REGULAR_PLATFORMER_LEVELS_NAME}'!A:G",
        ]
        assert [e["name"] for e in data["regular"]] == ["RegLvl"]
        assert [e["name"] for e in data["pending"]] == ["PendRegLvl", "PendPlatLvl"]
        assert [e["name"] for e in data["platformer"]] == ["PlatLvl"]


class TestIdsBuild:
    """ids 独有的分支"""

    def test_Other_和_Spreadsheet_Fakes_整档跳过(self) -> None:
        cols = _ids_cols(
            [
                _arrow_header("Other"),
                "Junk",
                _arrow_header("Spreadsheet Fakes (Legacy)"),
                "Fake",
                _arrow_header("Real"),
                "Alpha",
            ]
        )
        assert [e["name"] for e in ids.build_level_list(cols)] == ["Alpha"]


class TestHdsBuild:
    """hds 独有的分支 —— 四张表里特殊处理最多的一张"""

    def test_Demoted_Promoted_这两行之后的都归到_Legacy(self) -> None:
        cols = _hds_cols(
            [_arrow_header("A"), "Alpha", "Demoted", "Beta", "Promoted", "Gamma"]
        )
        entries = hds.build_level_list(cols)
        assert [(e["name"], e["tier"]) for e in entries] == [
            ("Alpha", "A"),
            ("Beta", "Legacy"),
            ("Gamma", "Legacy"),
        ]

    def test_Plending_档整档跳过(self) -> None:
        cols = _hds_cols(
            [_arrow_header("Plending"), "Junk", _arrow_header("A"), "Alpha"]
        )
        assert [e["name"] for e in hds.build_level_list(cols)] == ["Alpha"]

    def test_两个特殊字面量会被换掉_无限存档点和一串小于号(self) -> None:
        cols = _hds_cols(
            [_arrow_header("A"), "Alpha"],
            checkpoints=[None, INF],
            skillsets=["", "<" * 28],
        )
        entry = hds.build_level_list(cols)[0]
        assert entry["checkpoints"] == "INF"
        assert entry["skillset"] == "NERVE CONTROL"

    def test_小于号数量不对就原样保留(self) -> None:
        # 源码比的是恰好 28 个的那个字面量，27 个不算
        cols = _hds_cols([_arrow_header("A"), "Alpha"], skillsets=["", "<" * 27])
        assert hds.build_level_list(cols)[0]["skillset"] == "<" * 27


class TestHdsColumns:
    """classic 表和 plat 表的列布局不一样，抄错一列是静默错位

    "THE List" 现在是 A 占位 / B 关名 / C 视频 / D 作者 / E 长度 / F skillset /
    G FUN / H 描述 / I 关卡 ID，单次抓取 B:H 并跳过 G（FUN），A/I 不读。
    """

    def test_classic_表只读它需要的那几列(self) -> None:
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {
                            "properties": {"title": constants.HDS_LEVELS_NAME},
                            "data": [
                                {
                                    "startColumn": 1,  # Column B
                                    "rowData": [
                                        {
                                            "values": [
                                                {"formattedValue": "Alpha"},       # B: level
                                                {"hyperlink": "https://v/hds"},    # C: video
                                                {"formattedValue": "CreatorA"},    # D: creator
                                                {"formattedValue": "Long"},        # E: length
                                                {"formattedValue": "Timings"},     # F: skillset
                                                {"formattedValue": "9.9 FUN"},     # G: skipped
                                                {"formattedValue": "Real desc"},   # H: description
                                            ]
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ]
        )

        cols = hds.fetch_regular_cells(service, constants.HDS_LEVELS_NAME)

        assert service.values_calls == []
        assert len(service.get_calls) == 1
        assert service.get_calls[0]["ranges"] == [
            f"'{constants.HDS_LEVELS_NAME}'!B:H"
        ]
        assert cols["levels"] == ["Alpha"]
        assert cols["videos"] == ["https://v/hds"]
        assert cols["creators"] == ["CreatorA"]
        assert cols["lengths"] == ["Long"]
        assert cols["skillsets"] == ["Timings"]
        assert cols["descriptions"] == ["Real desc"]

    def test_plat_表布局没变(self) -> None:
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {
                            "properties": {"title": constants.HDS_PLATFORMER_LEVELS_NAME},
                            "data": [
                                {
                                    "rowData": [
                                        {
                                            "values": [
                                                {"formattedValue": "PlatAlpha"},
                                                {"hyperlink": "https://v/plat"},
                                                {"formattedValue": "CreatorB"},
                                                {"formattedValue": "5"},
                                                {"formattedValue": "Robot"},
                                                {"formattedValue": "Plat desc"},
                                            ]
                                        }
                                    ]
                                }
                            ],
                        }
                    ]
                }
            ]
        )

        cols = hds.fetch_platformer_cells(service, constants.HDS_PLATFORMER_LEVELS_NAME)

        assert service.values_calls == []
        assert len(service.get_calls) == 1
        assert service.get_calls[0]["ranges"] == [
            f"'{constants.HDS_PLATFORMER_LEVELS_NAME}'!A:F"
        ]
        assert cols["levels"] == ["PlatAlpha"]
        assert cols["videos"] == ["https://v/plat"]
        assert cols["creators"] == ["CreatorB"]
        assert cols["checkpoints"] == ["5"]
        assert cols["skillsets"] == ["Robot"]
        assert cols["descriptions"] == ["Plat desc"]


class TestLwBuild:
    """lw 独有的分支 —— 它和另外三张差得最多：没有 FRUITY 改名表，
    也没有 checkpoints 列。"""


    def test_区间名整行也能当分档表头(self) -> None:
        # 源码里那张区间名清单是个字面量 list，这里照着摆一遍：一行档名 + 一行关卡
        sections = [
            "Low End",
            "Low-Mid Range",
            "Mid Range",
            "Mid-High Range",
            "High End",
            "Ouchie",
            "Unknown",
        ]
        rows: list[str] = []
        for section in sections:
            rows += [section, f"Lv-{section}"]

        entries = lw.build_level_list(_lw_cols(rows))
        assert [(e["name"], e["tier"]) for e in entries] == [
            (f"Lv-{section}", section) for section in sections
        ]

    def test_作者名不走改名表(self) -> None:
        # LW 没有 FRUITY 表，作者名原样透传（连 NLW 那边会改的名字也不改）
        cols = _lw_cols([_bar_header("Easy"), "Alpha"], creators=["", "Meloo Meroo"])
        assert lw.build_level_list(cols)[0]["creator"] == "Meloo Meroo"

    def test_空行一律跳过_既不截断也不产出空名字条目(self) -> None:
        """lw 以前是 `i > 50 and not lvl` 才中断。

        50 行内的空行会落成一条 name == "" 的记录，第 51 行之后的空行照样把
        后面的关卡截掉。现在四张表一致：空行只跳过，真正的结束只由哨兵行
        决定（见 TestSheetBuildersCommon）。
        """
        names = [_bar_header("Easy")] + [f"Lv{i}" for i in range(1, 52)] + ["", "After"]
        entries = lw.build_level_list(_lw_cols(names))
        assert [e["name"] for e in entries] == [
            f"Lv{i}" for i in range(1, 52)
        ] + ["After"]

        # 旧规则里 i <= 50 的那段空行，也不再产出空名字记录
        cols = _lw_cols(["| Easy Tier", "Alpha", "", "Beta"])
        assert [e["name"] for e in lw.build_level_list(cols)] == ["Alpha", "Beta"]


# ==========================================================================
# jobs/googlesheetapi.py —— 假的 googleapiclient，不碰凭据也不联网
# ==========================================================================
class _FakeExecutable:
    def __init__(self, result: Any) -> None:
        self._result = result

    def execute(self) -> Any:
        if isinstance(self._result, BaseException):
            raise self._result
        return self._result


class _FakeValuesEndpoint:
    def __init__(self, owner: "FakeSheetsService") -> None:
        self._owner = owner

    def get(self, **kwargs: Any) -> _FakeExecutable:
        self._owner.values_calls.append(kwargs)
        rng = kwargs.get("range")
        if self._owner.values_by_range and rng in self._owner.values_by_range:
            return _FakeExecutable(self._owner.values_by_range[rng])
        return _FakeExecutable(self._owner.values_result)


class _FakeSpreadsheets:
    def __init__(self, owner: "FakeSheetsService") -> None:
        self._owner = owner

    def values(self) -> _FakeValuesEndpoint:
        return _FakeValuesEndpoint(self._owner)

    def get(self, **kwargs: Any) -> _FakeExecutable:
        self._owner.get_calls.append(kwargs)
        if self._owner.get_results:
            return _FakeExecutable(self._owner.get_results.pop(0))
        return _FakeExecutable({})


class FakeSheetsService:
    """Fake sheets service for SheetAPI unit tests."""

    def __init__(
        self,
        values_result: Any = None,
        get_results: list | None = None,
        values_by_range: dict[str, Any] | None = None,
    ) -> None:
        self.values_result = {} if values_result is None else values_result
        self.values_by_range = dict(values_by_range or {})
        self.get_results = list(get_results or [])
        self.values_calls: list[dict] = []
        self.get_calls: list[dict] = []

    def spreadsheets(self) -> _FakeSpreadsheets:
        return _FakeSpreadsheets(self)


class TestSheetExecute:
    def test_sheet_execute_global_concurrency_is_one(self) -> None:
        active = 0
        maximum = 0
        lock = threading.Lock()
        first_started = threading.Event()

        def request() -> str:
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
                first_started.set()
            threading.Event().wait(0.05)
            with lock:
                active -= 1
            return "ok"

        results: list[str] = []

        def worker() -> None:
            results.append(googlesheetapi._execute(request))

        first = threading.Thread(target=worker)
        second = threading.Thread(target=worker)
        first.start()
        assert first_started.wait(1)
        second.start()
        first.join(1)
        second.join(1)

        assert results == ["ok", "ok"]
        assert maximum == 1

    def test_sheet_execute_retries_transport_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sleeps: list[float] = []
        attempts = 0
        monkeypatch.setattr(googlesheetapi.time, "sleep", sleeps.append)

        def request() -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ServiceUnavailable("transport down")
            return "ok"

        assert googlesheetapi._execute(request) == "ok"
        assert attempts == 2
        assert sleeps == [2]


class TestSheetAPI:
    def test_get_service_优先读环境变量(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict = {}

        def fake_build(name: str, version: str, **kwargs: Any) -> str:
            captured.update({"name": name, "version": version, **kwargs})
            return "SERVICE"

        monkeypatch.setattr(googlesheetapi, "build", fake_build)
        monkeypatch.setenv("GOOGLE_SHEETS_API_KEY", "MY-KEY")

        assert googlesheetapi.SheetAPI.get_service() == "SERVICE"
        assert captured["name"] == "sheets"
        assert captured["version"] == "v4"
        assert captured["developerKey"] == "MY-KEY"
        # 代理化传输：build 必须拿到自定义的 http，否则 Sheets 会回到 httplib2
        assert isinstance(captured["http"], googlesheetapi._SheetsHttp)

    def test_get_service_没设环境变量就明确报错(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """没有回退 key：缺配置要说出来，不能拿一把共享 key 静默顶着。"""
        monkeypatch.delenv("GOOGLE_SHEETS_API_KEY", raising=False)

        with pytest.raises(RuntimeError) as caught:
            googlesheetapi.SheetAPI.get_service()

        assert "GOOGLE_SHEETS_API_KEY" in str(caught.value)

    def test_get_column_values_整列取值(self) -> None:
        service = FakeSheetsService(
            values_result={"values": [["a"], [], ["c"], ["d", "ignored"]]}
        )
        out = googlesheetapi.SheetAPI.get_column_values(service, "SID", "Tha Levles", "B")

        assert out == ["a", "", "c", "d"]
        assert service.values_calls == [
            {"spreadsheetId": "SID", "range": "'Tha Levles'!B:B"}
        ]

    def test_get_column_values_空表返回空列表(self) -> None:
        service = FakeSheetsService(values_result={})
        assert googlesheetapi.SheetAPI.get_column_values(service, "SID", "S", "A") == []

    def test_get_column_values_出错时原样抛(self) -> None:
        service = FakeSheetsService(values_result=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            googlesheetapi.SheetAPI.get_column_values(service, "SID", "S", "A")

    def test_get_hyperlink_column_取超链接(self) -> None:
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {
                            "data": [
                                {
                                    "rowData": [
                                        {"values": [{"hyperlink": "https://v/1"}]},
                                        {"values": [{}]},
                                        {},
                                        {"values": []},
                                    ]
                                }
                            ]
                        }
                    ]
                }
            ]
        )
        out = googlesheetapi.SheetAPI.get_hyperlink_column(service, "SID", "S", "A")

        assert out == ["https://v/1", None, None, None]
        assert service.get_calls[0] == {
            "spreadsheetId": "SID",
            "ranges": ["'S'!A:A"],
            "fields": "sheets/data/rowData/values/hyperlink",
        }

    def test_get_hyperlink_column_没有_rowData_时返回空列表(self) -> None:
        service = FakeSheetsService(get_results=[{"sheets": [{"data": [{}]}]}])
        assert googlesheetapi.SheetAPI.get_hyperlink_column(service, "S", "S", "A") == []

    def test_get_hyperlink_column_结构不对时抛出去(self) -> None:
        service = FakeSheetsService(get_results=[{}])
        with pytest.raises(KeyError):
            googlesheetapi.SheetAPI.get_hyperlink_column(service, "S", "S", "A")

    def test_get_column_values_with_note_把备注拼进内容(self) -> None:
        service = FakeSheetsService(
            values_result={"values": [["a"], ["b"], ["c"]]},
            get_results=[
                {
                    "sheets": [
                        {
                            "data": [
                                {
                                    "rowData": [
                                        {"values": [{"note": "n1"}]},
                                        {"values": [{}]},
                                        {"values": [{"note": "n3"}]},
                                    ]
                                }
                            ]
                        }
                    ]
                },
            ],
        )
        out = googlesheetapi.SheetAPI.get_column_values_with_note(
            service, "SID", "S", "E"
        )

        assert out == ["a[n1]", "b", "c[n3]"]
        assert service.get_calls == [
            {
                "spreadsheetId": "SID",
                "ranges": ["'S'!E:E"],
                "fields": "sheets/data/startRow,sheets/data/rowData/values/note",
            }
        ]

    def test_get_column_values_with_note_支持_startRow_偏移(self) -> None:
        service = FakeSheetsService(
            values_result={"values": [["a"], ["b"], ["c"], ["d"]]},
            get_results=[
                {
                    "sheets": [
                        {
                            "data": [
                                {
                                    "startRow": 2,
                                    "rowData": [
                                        {"values": [{"note": "n3"}]},
                                        {"values": [{"note": "n4"}]},
                                    ],
                                }
                            ]
                        }
                    ]
                }
            ],
        )
        out = googlesheetapi.SheetAPI.get_column_values_with_note(
            service, "SID", "S", "E"
        )

        assert out == ["a", "b", "c[n3]", "d[n4]"]
        assert len(service.get_calls) == 1

    def test_get_column_values_with_note_没有备注时原样返回(self) -> None:
        service = FakeSheetsService(
            values_result={"values": [["a"], ["b"]]},
            get_results=[
                {"sheets": [{"data": [{}]}]},
            ],
        )
        assert googlesheetapi.SheetAPI.get_column_values_with_note(
            service, "SID", "S", "A"
        ) == ["a", "b"]
        assert len(service.get_calls) == 1

    def test_get_hidden_rows_识别用户隐藏与筛选隐藏(self) -> None:
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {
                            "data": [
                                {
                                    "rowMetadata": [
                                        {},
                                        {"hiddenByUser": True},
                                        {"hiddenByUser": False},
                                        {"hiddenByFilter": True},
                                        {"hiddenByUser": True, "hiddenByFilter": True},
                                    ]
                                }
                            ]
                        }
                    ]
                }
            ]
        )
        out = googlesheetapi.SheetAPI.get_hidden_rows(service, "SID", "Tha Plevles")

        assert out == frozenset({1, 3, 4})
        assert service.get_calls == [
            {
                "spreadsheetId": "SID",
                "ranges": ["'Tha Plevles'!A:A"],
                "fields": (
                    "sheets/data/startRow,"
                    "sheets/data/rowMetadata/hiddenByUser,"
                    "sheets/data/rowMetadata/hiddenByFilter"
                ),
            }
        ]

    def test_get_hidden_rows_支持_startRow_偏移与空表(self) -> None:
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {
                            "data": [
                                {
                                    "startRow": 5,
                                    "rowMetadata": [
                                        {},
                                        {"hiddenByUser": True},
                                    ],
                                }
                            ]
                        }
                    ]
                },
                {},
            ]
        )
        assert googlesheetapi.SheetAPI.get_hidden_rows(service, "SID", "S") == frozenset({6})
        assert googlesheetapi.SheetAPI.get_hidden_rows(service, "SID", "S") == frozenset()

    def test_column_index_conversion_roundtrip(self) -> None:
        for idx, letter in [(0, "A"), (7, "H"), (25, "Z"), (26, "AA"), (27, "AB")]:
            assert googlesheetapi.column_to_index(letter) == idx
            assert googlesheetapi.index_to_column(idx) == letter
        with pytest.raises(ValueError):
            googlesheetapi.column_to_index("")
        with pytest.raises(ValueError):
            googlesheetapi.column_to_index("1A")
        with pytest.raises(ValueError):
            googlesheetapi.index_to_column(-1)

    def test_get_sheets_grid_按标题匹配并按需裁剪字段掩码(self) -> None:
        service = FakeSheetsService(
            get_results=[
                {
                    "sheets": [
                        {"properties": {"title": "Sheet B"}, "data": [{"rowData": [{}]}]},
                        {"properties": {"title": "Sheet A"}, "data": [{"rowData": []}]},
                    ]
                }
            ]
        )
        grids = googlesheetapi.SheetAPI.get_sheets_grid(
            service,
            "SID",
            {"Sheet A": ("A", "F"), "Sheet B": ("B", "H")},
            include_hyperlinks=True,
            include_notes=False,
        )
        assert list(grids) == ["Sheet A", "Sheet B"]
        assert grids["Sheet B"] == {"rowData": [{}]}
        assert service.get_calls == [
            {
                "spreadsheetId": "SID",
                "ranges": ["'Sheet A'!A:F", "'Sheet B'!B:H"],
                "fields": (
                    "sheets(properties/title,"
                    "data(startRow,startColumn,"
                    "rowMetadata(hiddenByUser,hiddenByFilter),"
                    "rowData/values(formattedValue,hyperlink)))"
                ),
            }
        ]

    def test_get_sheets_grid_缺少目标工作表时抛_KeyError(self) -> None:
        service = FakeSheetsService(
            get_results=[
                {"sheets": [{"properties": {"title": "Other"}, "data": [{}]}]}
            ]
        )
        with pytest.raises(KeyError, match="Missing"):
            googlesheetapi.SheetAPI.get_sheets_grid(service, "SID", {"Missing": ("A", "C")})

    def test_extract_grid_columns_支持偏移与稀疏行和三类列(self) -> None:
        grid = {
            "startRow": 2,
            "startColumn": 1,  # Column B
            "rowData": [
                {
                    "values": [
                        {"formattedValue": "Lvl1"},
                        {"hyperlink": "https://v/1"},
                        {"formattedValue": "Wave", "note": "fast"},
                    ]
                },
                {"values": [{"formattedValue": "0"}]},  # short row, falsy "0" string
            ],
            "rowMetadata": [{}, {"hiddenByFilter": True}],
        }
        cols = googlesheetapi.SheetAPI.extract_grid_columns(
            grid,
            {
                "levels": ("B", "values"),
                "videos": ("C", "hyperlink"),
                "skillsets": ("D", "note"),
            },
        )
        assert cols["levels"] == ["", "", "Lvl1", "0"]
        assert cols["videos"] == [None, None, "https://v/1", None]
        assert cols["skillsets"] == ["", "", "Wave[fast]", ""]
        assert cols["hidden_rows"] == frozenset({3})

        with pytest.raises(ValueError, match="precedes"):
            googlesheetapi.SheetAPI.extract_grid_columns(grid, {"bad": ("A", "values")})


# ==========================================================================
# jobs/sfh.py
# ==========================================================================
class TestFetchSfhMapping:
    def test_按_verifiedLevelIDs_展开映射(self) -> None:
        data = {
            "nongs": {
                "hosted": {
                    "song-1": {
                        "name": "Song A",
                        "artist": "Artist A",
                        "url": "https://s/a",
                        "verifiedLevelIDs": [111, 222],
                    }
                }
            }
        }
        assert sfh.build_level_to_song_mapping(data) == {
            111: {"name": "Song A", "artist": "Artist A", "url": "https://s/a"},
            222: {"name": "Song A", "artist": "Artist A", "url": "https://s/a"},
        }

    @pytest.mark.parametrize("missing", ["name", "artist", "url"])
    def test_缺关键字段的歌跳过(self, missing: str) -> None:
        song = {
            "name": "A",
            "artist": "B",
            "url": "C",
            "verifiedLevelIDs": [1],
        }
        song[missing] = None
        data = {"nongs": {"hosted": {"s": song}}}
        assert sfh.build_level_to_song_mapping(data) == {}

    @pytest.mark.parametrize("verified", [[], None, "123", {}])
    def test_verifiedLevelIDs_不是非空列表就跳过(self, verified: Any) -> None:
        data = {
            "nongs": {
                "hosted": {
                    "s": {
                        "name": "A",
                        "artist": "B",
                        "url": "C",
                        "verifiedLevelIDs": verified,
                    }
                }
            }
        }
        assert sfh.build_level_to_song_mapping(data) == {}

    def test_字符串_id_转成_int_不能转的跳过(self) -> None:
        data = {
            "nongs": {
                "hosted": {
                    "s": {
                        "name": "A",
                        "artist": "B",
                        "url": "C",
                        "verifiedLevelIDs": ["123", "abc", None, 456],
                    }
                }
            }
        }
        assert sorted(sfh.build_level_to_song_mapping(data)) == [123, 456]

    def test_同一个关卡被多首歌认领时后面的覆盖前面的(self) -> None:
        data = {
            "nongs": {
                "hosted": {
                    "s1": {"name": "A", "artist": "x", "url": "u", "verifiedLevelIDs": [1]},
                    "s2": {"name": "B", "artist": "y", "url": "v", "verifiedLevelIDs": [1]},
                }
            }
        }
        assert sfh.build_level_to_song_mapping(data)[1]["name"] == "B"

    def test_没有_nongs_节点时返回空映射(self) -> None:
        assert sfh.build_level_to_song_mapping({}) == {}
        assert sfh.build_level_to_song_mapping({"nongs": {}}) == {}


class TestFetchSfhMain:
    def test_抓到之后写进_staging(
        self,
        data_dirs: SimpleNamespace,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        payload = {
            "nongs": {
                "hosted": {
                    "s": {
                        "name": "Song",
                        "artist": "Artist",
                        "url": "https://s/1",
                        "verifiedLevelIDs": [42],
                    }
                }
            }
        }
        stub_requests.get("sfh-index.min.json", make_response(200, json_data=payload))

        sfh.fetch()

        out = data_dirs.staging / "nong_index.json"
        # json 的 key 只能是字符串，落盘之后 42 -> "42"
        assert _read_json(out) == {
            "42": {"name": "Song", "artist": "Artist", "url": "https://s/1"}
        }
        assert stub_requests.calls[0]["timeout"] == 30

    def test_非_200_直接返回不落盘(
        self,
        data_dirs: SimpleNamespace,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get("sfh-index.min.json", make_response(503))
        assert sfh.fetch() is None
        assert not (data_dirs.staging / "nong_index.json").exists()


# ==========================================================================
# jobs/ratedplus.py —— pointercrate 榜单：分页、游标自适应、完整性自证
# ==========================================================================
def _rated_record(
    record_id: int,
    position: int,
    name: str,
    level_id: Any,
    **over: Any,
) -> dict[str, Any]:
    """一条 pointercrate 记录。两个 id 不一样：`id` 是站点自己的记录 id，
    `level_id` 才是 bot 要用的游戏内关卡 id。"""
    record: dict[str, Any] = {
        "id": record_id,
        "position": position,
        "rated_position": position,
        "name": name,
        "level_id": level_id,
        "requirement": 50,
        "video": "https://youtu.be/v",
        "publisher": {"id": 1, "name": "Publisher"},
        "verifier": {"id": 2, "name": "Verifier"},
        "rated": True,
    }
    record.update(over)
    return record


class FakeRatedplusEndpoint:
    """按 `after` 游标分页的假接口；没登记的游标直接报错，防止用例偷偷发请求。"""

    def __init__(
        self,
        pages: dict[Any, Any],
        *,
        rejected_limits: dict[int, int] | None = None,
    ) -> None:
        self.pages = pages
        self.rejected_limits = rejected_limits or {}
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, method: str, url: str, *, headers: Any = None, timeout: Any = None
    ) -> Any:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        limit = int(query["limit"][0])
        after = int(query["after"][0]) if "after" in query else None
        self.calls.append(
            {"method": method, "limit": limit, "after": after, "timeout": timeout}
        )
        status = self.rejected_limits.get(limit)
        if status is not None:
            return SimpleNamespace(status_code=status, json=lambda: None)
        if after not in self.pages:
            raise AssertionError(f"未登记的游标: {after!r}")
        payload = self.pages[after]
        if isinstance(payload, BaseException):
            raise payload
        return SimpleNamespace(status_code=200, json=lambda: payload)


class TestRatedplusCollect:
    def test_翻页直到_position_凑齐(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 第一页故意乱序给，验证返回前会按 position 重排
        endpoint = FakeRatedplusEndpoint(
            {
                None: [
                    _rated_record(3, 3, "Gamma", 300),
                    _rated_record(1, 1, "Alpha", 100),
                ],
                3: [_rated_record(2, 2, "Beta", 200)],
            }
        )
        monkeypatch.setattr(ratedplus, "http_request", endpoint)

        got = ratedplus.collect(delay=0)

        assert [item["name"] for item in got] == ["Alpha", "Beta", "Gamma"]
        assert [call["after"] for call in endpoint.calls] == [None, 3]

    def test_游标是记录_id_时自动切换并继续翻(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`after` 的语义没写进文档：按位置翻回同一页就说明它是记录 id。

        检测到的那一页一条新记录都没有（全是重复），但这时不能当成「翻完了」，
        否则整张表只会拿到第一页。
        """
        first = [
            _rated_record(11, 1, "Alpha", 100),
            _rated_record(12, 2, "Beta", 200),
            _rated_record(13, 3, "Gamma", 300),
        ]
        endpoint = FakeRatedplusEndpoint(
            {
                None: first,
                3: first,
                13: [_rated_record(14, 4, "Delta", 400)],
                14: [],
            }
        )
        monkeypatch.setattr(ratedplus, "http_request", endpoint)

        got = ratedplus.collect(delay=0)

        assert [item["name"] for item in got] == ["Alpha", "Beta", "Gamma", "Delta"]
        assert [call["after"] for call in endpoint.calls] == [None, 3, 13, 14]

    def test_重复记录只收一次(self, monkeypatch: pytest.MonkeyPatch) -> None:
        first = [
            _rated_record(1, 1, "Alpha", 100),
            _rated_record(2, 2, "Beta", 200),
        ]
        endpoint = FakeRatedplusEndpoint(
            {
                None: first,
                2: [_rated_record(2, 2, "Beta", 200), _rated_record(3, 3, "Gamma", 300)],
                3: [],
            }
        )
        monkeypatch.setattr(ratedplus, "http_request", endpoint)

        got = ratedplus.collect(delay=0)

        assert [item["name"] for item in got] == ["Alpha", "Beta", "Gamma"]

    def test_limit_被拒时降级到更小的页(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        endpoint = FakeRatedplusEndpoint(
            {None: [_rated_record(1, 1, "Alpha", 100)], 1: []},
            rejected_limits={100: 422},
        )
        monkeypatch.setattr(ratedplus, "http_request", endpoint)

        got = ratedplus.collect(delay=0)

        assert [item["name"] for item in got] == ["Alpha"]
        assert [call["limit"] for call in endpoint.calls] == [100, 50, 50]

    def test_其它状态码不降级直接失败(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        endpoint = FakeRatedplusEndpoint({None: []}, rejected_limits={100: 403})
        monkeypatch.setattr(ratedplus, "http_request", endpoint)

        with pytest.raises(ratedplus.RatedplusFetchError, match="HTTP 403"):
            ratedplus.collect(delay=0)
        assert [call["limit"] for call in endpoint.calls] == [100]

    def test_请求异常包成_fetch_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise http_transport.ServiceUnavailable("boomlings down")

        monkeypatch.setattr(ratedplus, "http_request", _boom)

        with pytest.raises(ratedplus.RatedplusFetchError, match="request failed"):
            ratedplus.collect(delay=0)


class TestRatedplusVerify:
    def test_位置稠密就通过(self) -> None:
        ratedplus.verify(
            [_rated_record(1, 1, "A", 1), _rated_record(2, 2, "B", 2)]
        )

    def test_有空档就不认(self) -> None:
        with pytest.raises(ratedplus.RatedplusFetchError, match="not dense"):
            ratedplus.verify(
                [_rated_record(1, 1, "A", 1), _rated_record(3, 3, "C", 3)]
            )

    def test_缺_position_也不认(self) -> None:
        """上游把 position 改名的话，每条都会缺位置，必须留住旧快照"""
        with pytest.raises(ratedplus.RatedplusFetchError, match="no position"):
            ratedplus.verify([_rated_record(1, 1, "A", 1), {"id": 2, "name": "B"}])

    def test_空表不认(self) -> None:
        with pytest.raises(ratedplus.RatedplusFetchError, match="empty"):
            ratedplus.verify([])


class TestRatedplusBuildLevels:
    def test_落盘用的是游戏内关卡_id_不是站点记录_id(self) -> None:
        out = ratedplus.build_levels([_rated_record(999, 1, "Bloodbath", 10565740)])

        assert out == [
            {
                "id": 10565740,
                "position": 1,
                "rated_position": 1,
                "name": "Bloodbath",
                "creator": "Publisher",
                "verifier": "Verifier",
                "requirement": 50,
                "rated": True,
                "video": "https://youtu.be/v",
            }
        ]

    def test_没有_level_id_的记录被丢掉(self) -> None:
        out = ratedplus.build_levels(
            [
                _rated_record(1, 1, "Alpha", None),
                _rated_record(2, 2, "Beta", 200),
            ]
        )
        assert [row["name"] for row in out] == ["Beta"]

    def test_未_rated_的词条也保留(self) -> None:
        """还没拿到 placement 的关卡也要进快照，搜索时才看得见同名的那一关"""
        out = ratedplus.build_levels(
            [
                _rated_record(1, 1, "Thinking Space II", 119544028),
                _rated_record(
                    2,
                    39,
                    "Thinking Space II",
                    132854166,
                    rated=False,
                    rated_position=None,
                ),
            ]
        )
        assert [(row["id"], row["rated"], row["position"]) for row in out] == [
            (119544028, True, 1),
            (132854166, False, 39),
        ]

    def test_缺可选字段时落成_None_空格裁掉(self) -> None:
        out = ratedplus.build_levels(
            [{"id": 1, "position": 1, "name": "  Alpha  ", "level_id": "300"}]
        )
        assert out == [
            {
                "id": 300,
                "position": 1,
                "rated_position": None,
                "name": "Alpha",
                "creator": None,
                "verifier": None,
                "requirement": None,
                "rated": False,
                "video": None,
            }
        ]


class TestRatedplusFetch:
    def test_抓完之后写进_staging(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(ratedplus, "PAGE_DELAY", 0)
        monkeypatch.setattr(
            ratedplus,
            "http_request",
            FakeRatedplusEndpoint(
                {
                    None: [
                        _rated_record(1, 1, "Alpha", 100),
                        _rated_record(2, 2, "Beta", 200),
                    ],
                    2: [],
                }
            ),
        )

        ratedplus.fetch()

        payload = _read_json(data_dirs.staging / "ratedplus.json")
        assert isinstance(payload["timestamp"], float)
        assert [row["id"] for row in payload["levels"]] == [100, 200]

    def test_接口挂了就保留旧快照(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(ratedplus, "PAGE_DELAY", 0)
        monkeypatch.setattr(
            ratedplus,
            "http_request",
            FakeRatedplusEndpoint({None: RuntimeError("offline")}),
        )

        assert ratedplus.fetch() is None
        assert not (data_dirs.staging / "ratedplus.json").exists()

    def test_位置有空档就不落盘(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # position 2 永远没拿到：这种残缺表不能发布
        monkeypatch.setattr(ratedplus, "PAGE_DELAY", 0)
        monkeypatch.setattr(
            ratedplus,
            "http_request",
            FakeRatedplusEndpoint(
                {
                    None: [
                        _rated_record(1, 1, "Alpha", 100),
                        _rated_record(3, 3, "Gamma", 300),
                    ],
                    3: [],
                }
            ),
        )

        ratedplus.fetch()

        assert not (data_dirs.staging / "ratedplus.json").exists()

    def test_一条可用关卡都没有时不落盘(
        self,
        data_dirs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(ratedplus, "PAGE_DELAY", 0)
        monkeypatch.setattr(
            ratedplus,
            "http_request",
            FakeRatedplusEndpoint(
                {None: [_rated_record(1, 1, "Alpha", None)], 1: []}
            ),
        )

        ratedplus.fetch()

        assert not (data_dirs.staging / "ratedplus.json").exists()


# ==========================================================================
# jobs/metadata.py
# ==========================================================================
class TestMetadataHelpers:
    # ("Someone", "someone") 那行删了：它测的「转小写」被下面那行一起测了。
    # "A&B" 单独留着 —— 替换不看词边界，没空格也照换，这是真会咬人的地方。
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("  Someone  ", "someone"),
            ("A & B", "a and b"),
            ("A&B", "aandb"),
            ("", ""),
        ],
    )
    def test_normalize_creator_name(self, raw: str, expected: str) -> None:
        assert metadata.normalize_creator_name(raw) == expected

    def test_缓存存读往返(self, tmp_path: Path) -> None:
        cache = [{"name": "Null", "creator": "someone", "id": 123}]
        metadata.save_metadata_cache(cache, str(tmp_path))

        assert (tmp_path / "metadata.json").exists()
        assert metadata.load_metadata_cache(tmp_path) == cache

    def test_缓存不存在时返回空列表(self, tmp_path: Path) -> None:
        assert metadata.load_metadata_cache(tmp_path / "nope") == []

    def test_缓存损坏时返回空列表而不是炸(self, tmp_path: Path) -> None:
        (tmp_path / "metadata.json").write_text("{ 不是 json", encoding="utf-8")
        assert metadata.load_metadata_cache(tmp_path) == []


class TestRateLimiter:
    def test_间隔不够时补睡(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = FakeClock(start=100.0)
        monkeypatch.setattr(metadata, "time", clock)

        limiter = metadata.RateLimiter(0.5)
        limiter.wait()  # 第一次：_last=0，elapsed 巨大，不睡
        assert clock.slept == []

        limiter.wait()  # 紧接着再来一次：elapsed=0，补睡 0.5
        assert clock.slept == [0.5]

    def test_已经过了间隔就不睡(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = FakeClock(start=100.0)
        monkeypatch.setattr(metadata, "time", clock)

        limiter = metadata.RateLimiter(0.5)
        limiter.wait()
        clock.now += 10.0
        limiter.wait()

        assert clock.slept == []


class FakeSearchPage:
    """Minimal stand-in for gdapi.SearchPage."""

    def __init__(self, levels: list[Any], total: int | None = None, page_size: int = 10) -> None:
        self.levels = levels
        self.total = len(levels) if total is None else total
        self.page_size = page_size


def _gd_level(
    level_id: int, name: str, creator: str | None, stars: int = 10
) -> Any:
    return SimpleNamespace(
        level_id=level_id,
        level_name=name,
        creator_name=creator,
        stars=stars,
    )


class TestFetchLevelId:
    def test_same_name_creator_picks_the_right_level(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = FakeSearchPage(
            [_gd_level(1, "Null", "Alice"), _gd_level(2, "Null", "Bob")]
        )
        calls: list[dict] = []

        def fake_search(**kwargs: Any) -> FakeSearchPage:
            calls.append(kwargs)
            return page

        monkeypatch.setattr(metadata, "search_levels_page", fake_search)

        assert metadata.fetch_level_id("Null", "Bob") == 2
        assert calls[0]["query"] == "Null"
        assert calls[0]["page"] == 0
        assert calls[0]["star"] is True

    def test_collab_creator_component_matches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            metadata,
            "search_levels_page",
            lambda **kwargs: FakeSearchPage([_gd_level(1, "Null", "Bob")]),
        )

        assert metadata.fetch_level_id("Null", "Alice, Bob & Carol") == 1

    def test_and_more_suffix_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            metadata,
            "search_levels_page",
            lambda **kwargs: FakeSearchPage([_gd_level(1, "Null", "Alice")]),
        )

        assert metadata.fetch_level_id("Null", "Alice and more") == 1

    def test_short_creator_prefix_matches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Boomlings sometimes carries a longer account name than the sheet."""
        monkeypatch.setattr(
            metadata,
            "search_levels_page",
            lambda **kwargs: FakeSearchPage([_gd_level(1, "Null", "nikver19")]),
        )

        assert metadata.fetch_level_id("Null", "nikver") == 1

    def test_same_name_without_creator_match_is_ambiguous(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = FakeSearchPage(
            [_gd_level(1, "Null", "Alice"), _gd_level(2, "Null", "Bob")]
        )
        monkeypatch.setattr(metadata, "search_levels_page", lambda **kwargs: page)

        with pytest.raises(metadata.AmbiguousLevelMatch):
            metadata.fetch_level_id("Null", "Zed")

    def test_single_same_name_is_accepted_without_creator_match(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A lone same-name level is accepted even when the credit changed.

        GD is the authoritative source and every rated list level is in it, so
        a single exact-name hit is almost always the right level. Requiring a
        creator match here would send every renamed credit to manual matching.
        """
        monkeypatch.setattr(
            metadata,
            "search_levels_page",
            lambda **kwargs: FakeSearchPage([_gd_level(79548377, "Mariana", "ArtsiBurn")]),
        )

        assert metadata.fetch_level_id("Mariana", "bv57") == 79548377

    def test_multiple_same_names_without_creator_match_is_ambiguous(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two same-name demons and no creator match must not be guessed."""
        page = FakeSearchPage(
            [
                _gd_level(79548377, "Mariana", "ArtsiBurn"),
                _gd_level(144448963, "Mariana", "bv57"),
            ]
        )
        monkeypatch.setattr(metadata, "search_levels_page", lambda **kwargs: page)

        with pytest.raises(metadata.AmbiguousLevelMatch):
            metadata.fetch_level_id("Mariana", "somebody else")

    def test_non_exact_name_and_non_demon_are_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = FakeSearchPage(
            [_gd_level(1, "Null 2", "Alice"), _gd_level(2, "Null", "Alice", stars=5)]
        )
        monkeypatch.setattr(metadata, "search_levels_page", lambda **kwargs: page)

        assert metadata.fetch_level_id("Null", "Alice") is None

    def test_second_page_is_searched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = FakeSearchPage(
            [_gd_level(i, f"Other {i}", "Alice") for i in range(10)],
            total=20,
        )
        second = FakeSearchPage([_gd_level(99, "Null", "Bob")], total=20)

        def fake_search(**kwargs: Any) -> FakeSearchPage:
            return first if kwargs["page"] == 0 else second

        monkeypatch.setattr(metadata, "search_levels_page", fake_search)

        assert metadata.fetch_level_id("Null", "Bob") == 99

    def test_fourth_page_is_searched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """37 rated results ("hope") put the target on page 4; must still reach it."""

        def fake_search(**kwargs: Any) -> FakeSearchPage:
            page = kwargs["page"]
            if page < 3:
                return FakeSearchPage(
                    [_gd_level(i, f"Other {i}", "Alice") for i in range(10)],
                    total=37,
                )
            return FakeSearchPage(
                [_gd_level(147051414, "Hope", "SaQreeZ")], total=37
            )

        monkeypatch.setattr(metadata, "search_levels_page", fake_search)

        assert metadata.fetch_level_id("Hope", "SaQreeZ") == 147051414

    def test_search_error_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(**kwargs: Any) -> Any:
            raise gdapi.GDAPIUnavailable("down")

        monkeypatch.setattr(metadata, "search_levels_page", boom)

        with pytest.raises(gdapi.GDAPIUnavailable):
            metadata.fetch_level_id("Null", "Alice")

    def test_no_candidates_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            metadata, "search_levels_page", lambda **kwargs: FakeSearchPage([])
        )

        assert metadata.fetch_level_id("Null", "Alice") is None


class TestEnrichLevelsWithIds:
    def test_actual_concurrency_is_capped_at_three(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        active = 0
        maximum = 0
        lock = threading.Lock()

        def fetch(name: str, creator: str) -> int:
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            threading.Event().wait(0.03)
            with lock:
                active -= 1
            return int(name)

        monkeypatch.setattr(metadata, "fetch_level_id", fetch)
        levels = [{"name": str(i), "creator": "Someone"} for i in range(8)]

        metadata.enrich_levels_with_ids(
            levels, cache_dir=tmp_path, max_workers=99, interval=0
        )

        assert maximum == 3
        assert all(level["id"] == i for i, level in enumerate(levels))

    def test_全都命中缓存时一次请求都不发(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        metadata.save_metadata_cache(
            [{"name": "Null", "creator": "someone", "id": 111}], str(tmp_path)
        )
        called: list[str] = []
        monkeypatch.setattr(
            metadata, "fetch_level_id", lambda *a, **k: called.append("x")
        )

        levels = [{"name": "Null", "creator": "  Someone  "}]
        metadata.enrich_levels_with_ids(levels, cache_dir=tmp_path, interval=0)

        assert levels[0]["id"] == 111
        assert called == []

    def test_没缓存就去抓并写回缓存(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(metadata, "fetch_level_id", lambda name, creator: 999)

        levels = [{"name": "Null", "creator": "A & B"}]
        metadata.enrich_levels_with_ids(
            levels, cache_dir=tmp_path, max_workers=2, interval=0
        )

        assert levels[0]["id"] == 999
        assert metadata.load_metadata_cache(tmp_path) == [
            {"name": "Null", "creator": "a and b", "id": 999}
        ]

    def test_单个关卡抓取抛异常不影响整体(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def flaky(name: str, creator: str) -> int:
            if name == "Bad":
                raise RuntimeError("boom")
            return 1

        monkeypatch.setattr(metadata, "fetch_level_id", flaky)

        levels = [{"name": "Bad", "creator": "X"}, {"name": "Good", "creator": "Y"}]
        metadata.enrich_levels_with_ids(
            levels, cache_dir=tmp_path, max_workers=2, interval=0
        )

        assert "id" not in levels[0]
        assert levels[1]["id"] == 1

    def test_同名同作者只抓一次(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        def counting(name: str, creator: str) -> int:
            calls.append(name)
            return 5

        monkeypatch.setattr(metadata, "fetch_level_id", counting)

        levels = [
            {"name": "Null", "creator": "Someone"},
            {"name": "Null", "creator": "Someone"},
        ]
        # max_workers=1 让第二个必然在第一个写完 cache_map 之后才跑
        metadata.enrich_levels_with_ids(
            levels, cache_dir=tmp_path, max_workers=1, interval=0
        )

        assert calls == ["Null"]
        assert levels[0]["id"] == levels[1]["id"] == 5


# ==========================================================================
# jobs/getmetadata.py
# ==========================================================================
@pytest.fixture
def gm_data_dir(
    data_dirs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """在 data_dirs 之上，把 getmetadata.DATA_DIR 也指到 tmp_path。

    getmetadata 是 `from ..paths import DATA_DIR` 直接把**值**拿过来的，
    import 期就绑死了 —— 和 staged / staged_or_published 那种"运行时读
    paths 模块全局"的函数不一样，data_dirs 里改 paths.DATA_DIR 到不了它这。
    不单独指过来的话，enrich 的 cache_dir 会是仓库里真的 data/，
    测试会往仓库写 metadata.json。
    """
    monkeypatch.setattr(getmetadata, "DATA_DIR", data_dirs.data)
    return data_dirs


class TestGetMetadata:
    def test_load_json_file_读得回来(self, tmp_path: Path) -> None:
        p = _write_json(tmp_path / "a.json", {"levels": [1, 2]})
        assert getmetadata.load_json_file(p) == {"levels": [1, 2]}

    def test_load_json_file_文件不存在返回_None(self, tmp_path: Path) -> None:
        assert getmetadata.load_json_file(tmp_path / "nope.json") is None

    def test_load_json_file_内容不是_json_时抛出去(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.json"
        p.write_text("{ 不是 json", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            getmetadata.load_json_file(p)

    def test_save_json_file_保留非_ascii(self, tmp_path: Path) -> None:
        p = tmp_path / "out.json"
        getmetadata.save_json_file(p, {"name": "中文关卡"})
        raw = p.read_text(encoding="utf-8")
        assert "中文关卡" in raw  # ensure_ascii=False
        assert json.loads(raw) == {"name": "中文关卡"}

    def test_DATA_DIR_确实从_paths_import_进来了(self) -> None:
        """回归守卫：以前只 import 了 staged / staged_or_published，

        main() 里却用 DATA_DIR，第一行 logger.info 就 NameError。而
        getmetadata 是 runner 的后处理 job；它读不到缓存目录会直接挂掉，
        那一轮的五个榜单文件都会因为缺 metadata 而不发布。
        """
        assert getmetadata.DATA_DIR == paths.DATA_DIR

    def test_main_补完_metadata_写回_staging(
        self, gm_data_dir: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """四个数据源都补上 id，并且写回的是 staging 而不是 data/。"""
        seen: list[tuple[int, Path]] = []

        def fake_enrich(levels: list[dict], cache_dir: Path, **kw: Any) -> None:
            seen.append((len(levels), Path(cache_dir)))
            for i, lv in enumerate(levels):
                lv["id"] = 1000 + i

        monkeypatch.setattr(getmetadata, "enrich_levels_with_ids", fake_enrich)

        sources = ["nlw_levels.json", "ids_levels.json", "lw_levels.json", "hds_levels.json"]
        for name in sources:
            _write_json(
                gm_data_dir.staging / name,
                {"levels": [{"name": name, "creator": "Someone"}]},
            )

        getmetadata.main()

        # 每个数据源各补一次，cache_dir 一律是 DATA_DIR（metadata.json 跨次复用，不发布）
        assert seen == [(1, gm_data_dir.data)] * 4
        for name in sources:
            assert _read_json(gm_data_dir.staging / name)["levels"][0]["id"] == 1000
            # 绝不能直接写进 data/ —— 那是 runner publish() 的活
            assert not (gm_data_dir.data / name).exists()

    def test_main_读不到_staging_就退回上一次发布的(
        self, gm_data_dir: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """staging 里没有的那份，从 data/ 读，补完之后写到 staging。"""
        monkeypatch.setattr(
            getmetadata,
            "enrich_levels_with_ids",
            lambda levels, cache_dir, **kw: [lv.__setitem__("id", 7) for lv in levels],
        )
        _write_json(
            gm_data_dir.data / "ids_levels.json",
            {"levels": [{"name": "Acheron", "creator": "Someone"}]},
        )

        getmetadata.main()

        assert _read_json(gm_data_dir.staging / "ids_levels.json")["levels"][0]["id"] == 7
        # 上一次发布的那份原地没动
        assert "id" not in _read_json(gm_data_dir.data / "ids_levels.json")["levels"][0]

    def test_main_一个数据源都没读到就直接返回(
        self, gm_data_dir: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called: list[int] = []
        monkeypatch.setattr(
            getmetadata,
            "enrich_levels_with_ids",
            lambda *a, **kw: called.append(1),
        )

        getmetadata.main()  # 不该抛

        assert called == []
        assert list(gm_data_dir.staging.iterdir()) == []

    def test_main_只处理传入的上游_其余不读不写(
        self, gm_data_dir: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """runner 只把本轮成功抓到的文件名传进来，失败上游保持旧快照。"""
        monkeypatch.setattr(
            getmetadata,
            "enrich_levels_with_ids",
            lambda levels, cache_dir, **kw: [lv.__setitem__("id", 7) for lv in levels],
        )
        for name in ("nlw_levels.json", "idl.json"):
            _write_json(
                gm_data_dir.staging / name,
                {"levels": [{"name": name, "creator": "Someone"}]},
            )

        result = getmetadata.main(["nlw_levels.json"])

        assert result["processed"] == ["nlw_levels.json"]
        assert result["failed"] == {}
        assert _read_json(gm_data_dir.staging / "nlw_levels.json")["levels"][0]["id"] == 7
        # idl.json 没被读、没被补、没被写回
        assert "id" not in _read_json(gm_data_dir.staging / "idl.json")["levels"][0]

    def test_main_单个源补失败时只隔离这一个源(
        self, gm_data_dir: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_enrich(levels: list[dict], cache_dir: Path, **kw: Any) -> None:
            if levels[0]["name"] == "bad.json":
                raise RuntimeError("history API 挂了")
            levels[0]["id"] = 9

        monkeypatch.setattr(getmetadata, "enrich_levels_with_ids", fake_enrich)
        for name in ("a.json", "bad.json"):
            _write_json(
                gm_data_dir.staging / name,
                {"levels": [{"name": name, "creator": "Someone"}]},
            )

        result = getmetadata.main(["a.json", "bad.json"])

        assert result["processed"] == ["a.json"]
        assert "history API 挂了" in result["failed"]["bad.json"]
        assert "id" not in _read_json(gm_data_dir.staging / "bad.json")["levels"][0]


# ==========================================================================
# updater/notify.py —— 只测消息拼装，一条消息都不真发
# ==========================================================================
@pytest.fixture
def notify_env(monkeypatch: pytest.MonkeyPatch, fake_bot: Any) -> Any:
    """把 notify.get_bot 换成假 Bot，并清掉去重用的模块级状态。"""
    monkeypatch.setattr(notify, "get_bot", lambda *a, **k: fake_bot)
    monkeypatch.setattr(notify, "_last_error_key", None)
    return fake_bot


class TestNotify:
    def test_error_key_是类型加消息(self) -> None:
        assert notify._error_key(ValueError("boom")) == "ValueError:boom"
        assert notify._error_key(KeyError("k")) == "KeyError:'k'"

    def test_qq_的裸_openid_要补_c2c_前缀(self) -> None:
        """原来 ADMIN_ID 是裸 openid，send_private 会直接抛 AdapterFeatureUnsupported，
        通知永远发不出去 —— 这里把翻译规则钉住。"""
        openid = "F64625024CCE65B4A389808F50896488"
        assert notify._private_target(openid, qq=True) == f"qq:c2c:{openid}"
        # OneBot 是数字号，原样交给 send_private
        assert notify._private_target("3251605531", qq=False) == "3251605531"
        # 已经是适配器中立键的不要再套一层
        assert notify._private_target("qq:dms:42", qq=True) == "qq:dms:42"

    async def test_把错误私聊给管理员(self, notify_env: Any) -> None:
        await notify.report_error("数据更新失败", ValueError("boom"), {"job": "nlw"})

        assert notify_env.called_apis == ["send_private_msg"]
        api, payload = notify_env.calls[0]
        # 收件人来自 SUPERUSERS（conftest 里是 10000），不再有单独的 ADMIN_ID
        assert payload["user_id"] == "10000"
        # 只认「这条通知说的是哪件事」：标题、异常类型、异常消息、上下文都带上了
        # 就行，模板怎么排版、怎么措辞不管
        msg = payload["message"]
        assert "数据更新失败" in msg
        assert "ValueError" in msg
        assert "boom" in msg
        assert "nlw" in msg

    async def test_多个上下文键都带上了(self, notify_env: Any) -> None:
        await notify.report_error(
            "t", ValueError("x"), {"job": "nlw", "stage": "publish"}
        )
        msg = notify_env.calls[0][1]["message"]
        assert "nlw" in msg
        assert "publish" in msg

    async def test_同一个错误不重复刷屏(self, notify_env: Any) -> None:
        await notify.report_error("t", ValueError("boom"))
        await notify.report_error("t", ValueError("boom"))
        assert len(notify_env.calls) == 1

    async def test_换了错误就会再报一次(self, notify_env: Any) -> None:
        await notify.report_error("t", ValueError("boom"))
        await notify.report_error("t", ValueError("另一个"))
        assert len(notify_env.calls) == 2

    async def test_发送失败也不往外抛(self, notify_env: Any) -> None:
        notify_env.api_results["send_private_msg"] = RuntimeError("连接断了")
        await notify.report_error("t", ValueError("boom"))  # 不该抛
        assert notify_env.called_apis == ["send_private_msg"]

    async def test_在_except_里调用时带上真实_traceback(
        self, notify_env: Any
    ) -> None:
        try:
            raise ValueError("boom")
        except ValueError as e:
            await notify.report_error("t", e)

        msg = notify_env.calls[0][1]["message"]
        # 带的是真 traceback：抛出点那一帧在里面（不认分隔行怎么写）
        assert "Traceback (most recent call last)" in msg
        assert "test_在_except_里调用时带上真实_traceback" in msg

    async def test_except_外调用时也带上异常链(
        self, notify_env: Any
    ) -> None:
        err = RuntimeError("GET https://example.test failed")
        err.__cause__ = ValueError("HTTP 429")

        await notify.report_error("t", err)

        msg = notify_env.calls[0][1]["message"]
        assert "NoneType: None" not in msg
        assert "HTTP 429" in msg

    async def test_gd_403_私聊提醒换节点(self, notify_env: Any) -> None:
        ok = await notify._send_forbidden_alert(
            "POST http://www.boomlings.com/database/getGJLevels21.php"
        )

        assert ok is True
        msg = notify_env.calls[0][1]["message"]
        assert "403" in msg
        assert "换节点" in msg

    def test_gd_403_队列只保留最新请求(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fresh = queue.Queue(maxsize=1)
        monkeypatch.setattr(notify, "_forbidden_queue", fresh)

        notify.flag_gd_forbidden("first")
        notify.flag_gd_forbidden("second")

        assert fresh.get_nowait() == "second"

    async def test_多管理员任一成功即算成功_不打_error(
        self, notify_env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            notify_env.config,
            "superusers",
            {"3251605531", "F64625024CCE65B4A389808F50896488"},
        )
        attempts: list[str] = []
        sent: list[str] = []
        errors: list[str] = []

        async def flaky_send(bot: Any, target: str, msg: str) -> None:
            attempts.append(target)
            # Fail the first recipient of each notification so the loop must
            # fall back to the second admin regardless of set iteration order.
            if len(attempts) % 2 == 1:
                raise RuntimeError("invalid openid for qq adapter")
            sent.append(target)

        monkeypatch.setattr(notify, "send_private", flaky_send)
        monkeypatch.setattr(notify.logger, "error", errors.append)
        monkeypatch.setattr(notify.logger, "exception", errors.append)

        await notify.report_error("数据更新失败", ValueError("boom"))
        ok = await notify._send_forbidden_alert("POST boomlings")

        assert ok is True
        assert len(attempts) == 4
        assert len(sent) == 2
        assert errors == []

    async def test_所有管理员都失败才记_error(
        self, notify_env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        admins = {"3251605531", "F64625024CCE65B4A389808F50896488"}
        monkeypatch.setattr(notify_env.config, "superusers", admins)
        attempted: list[str] = []
        errors: list[str] = []

        async def always_fail(bot: Any, target: str, msg: str) -> None:
            attempted.append(target)
            raise RuntimeError("unreachable")

        monkeypatch.setattr(notify, "send_private", always_fail)
        monkeypatch.setattr(notify.logger, "error", errors.append)

        await notify.report_error("数据更新失败", ValueError("boom"))
        ok = await notify._send_forbidden_alert("POST boomlings")

        assert ok is False
        assert len(attempted) == 4
        assert set(attempted) == admins
        assert len(errors) == 2
        assert all("所有 SUPERUSERS 发送失败" in msg for msg in errors)


# ==========================================================================
# updater/__init__.py —— 每日任务入口
# ==========================================================================
class TestGddlSnapshotRefreshJob:
    """Scheduled 10:00 GDDL snapshot refresh job, independent of runner."""

    async def test_成功时不上报也不抛(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reported: list = []
        monkeypatch.setattr(updater_pkg, "_gddl_lock", asyncio.Lock())
        monkeypatch.setattr(gddl.gddl_store, "refresh", lambda: True)
        monkeypatch.setattr(notify, "report_error", lambda **kw: reported.append(kw))

        await updater_pkg.gddl_snapshot_refresh_job()

        assert reported == []

    async def test_失败时上报且不往外抛(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reported: dict = {}

        async def fake_report(title: str, err: Exception, context: Any = None) -> None:
            reported.update({"title": title, "err": err, "context": context})

        def boom() -> bool:
            raise RuntimeError("GDDL 暂时不可用")

        monkeypatch.setattr(updater_pkg, "_gddl_lock", asyncio.Lock())
        monkeypatch.setattr(gddl.gddl_store, "refresh", boom)
        monkeypatch.setattr(notify, "report_error", fake_report)

        await updater_pkg.gddl_snapshot_refresh_job()  # must not propagate

        assert reported["title"] == "GDDL snapshot refresh failed"
        assert isinstance(reported["err"], RuntimeError)
        assert reported["context"] == {
            "job": updater_pkg.GDDL_SNAPSHOT_REFRESH_JOB_ID,
            "stage": "refresh",
        }

    async def test_上一次还在跑时直接跳过(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called: list = []
        lock = asyncio.Lock()
        monkeypatch.setattr(updater_pkg, "_gddl_lock", lock)
        monkeypatch.setattr(gddl.gddl_store, "refresh", lambda: called.append("refresh") or True)

        await lock.acquire()
        try:
            await updater_pkg.gddl_snapshot_refresh_job()
        finally:
            lock.release()

        assert called == []

    def test_fetch_直接写正式快照并重载索引(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GDDL writes directly to data/ and reloads in-memory indexes."""
        calls: list[tuple[tuple, dict]] = []

        def fake_refresh(*args: Any, **kwargs: Any) -> bool:
            calls.append((args, kwargs))
            return True

        monkeypatch.setattr(gddl.gddl_store, "refresh", fake_refresh)

        gddl.fetch()

        assert calls == [((), {})]

    def test_fetch_失败时抛错让上层上报(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gddl.gddl_store, "refresh", lambda *a, **k: False)

        with pytest.raises(RuntimeError):
            gddl.fetch()


class TestDailyUpdateJob:
    async def test_跑完之后重载内存缓存(self, monkeypatch: pytest.MonkeyPatch) -> None:
        order: list[str] = []

        async def fake_run_all_async() -> dict:
            order.append("run")
            return {"success": ["nlw"], "failed": [], "published": ["nlw_levels.json"]}

        def fail_gddl() -> bool:
            raise AssertionError("03:00 daily update must not trigger GDDL refresh")

        monkeypatch.setattr(updater_pkg, "run_all_async", fake_run_all_async)
        monkeypatch.setattr(gdlevelsearch, "reload_all", lambda: order.append("reload"))
        monkeypatch.setattr(gddl.gddl_store, "refresh", fail_gddl)

        await updater_pkg.daily_update_job()

        assert order == ["run", "reload"]

    async def test_失败时上报且照样重载(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """流水线整体崩了也要 reload：已发布的文件得进内存，aredl 不能冻结。"""
        order: list[str] = []
        reported: dict = {}

        async def boom() -> dict:
            raise RuntimeError("Updater failed: [...]")

        async def fake_report(title: str, err: Exception, context: Any = None) -> None:
            reported.update({"title": title, "err": err, "context": context})

        monkeypatch.setattr(updater_pkg, "run_all_async", boom)
        monkeypatch.setattr(gdlevelsearch, "reload_all", lambda: order.append("reload"))
        monkeypatch.setattr(notify, "report_error", fake_report)

        await updater_pkg.daily_update_job()  # 不该往外抛

        assert order == ["reload"]
        assert reported["title"] == "数据更新失败"
        assert isinstance(reported["err"], RuntimeError)
        assert reported["context"] == {"job": "daily_update", "stage": "run_all"}

    async def test_部分失败时按部分失败上报且重载(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        reported: dict = {}

        async def fake_run_all_async() -> dict:
            order.append("run")
            return {
                "success": ["nlw"],
                "failed": [
                    {"job": "idl", "error": "解析失败", "type": "RuntimeError"}
                ],
                "skipped": [],
                "published": ["nlw_levels.json"],
                "finished_at": 1730000000.0,
            }

        async def fake_report(title: str, err: Exception, context: Any = None) -> None:
            reported.update({"title": title, "err": err, "context": context})

        monkeypatch.setattr(updater_pkg, "run_all_async", fake_run_all_async)
        monkeypatch.setattr(gdlevelsearch, "reload_all", lambda: order.append("reload"))
        monkeypatch.setattr(notify, "report_error", fake_report)

        await updater_pkg.daily_update_job()

        assert order == ["run", "reload"]
        assert reported["title"] == "数据更新部分失败"
        assert "idl" in str(reported["err"])
        assert reported["context"]["published"] == ["nlw_levels.json"]


class TestSetupUpdaterSslPatch:
    """setup_updater() must not mutate stdlib ssl._create_default_https_context.

    Historically setup_updater() replaced ssl._create_default_https_context at
    import time (first with an SSLContext instance, breaking all stdlib HTTPS
    callers with TypeError, and later with a certifi partial). Every HTTP path
    in this repo already uses httpx/requests with certifi, so leaving the
    stdlib hook untouched avoids process-wide side effects on other adapters.
    """

    def test_挂上去的是工厂而不是_SSLContext_实例(self) -> None:
        import ssl

        # import updater_pkg 时 setup_updater() 已经跑过了
        assert callable(ssl._create_default_https_context)
        assert not isinstance(ssl._create_default_https_context, ssl.SSLContext)
        assert isinstance(ssl._create_default_https_context(), ssl.SSLContext)

    def test_每次调用给一个新的_context(self) -> None:
        """标准库拿到 context 之后会就地改它（set_alpn_protocols /

        post_handshake_auth），共用同一个实例的话连接之间会互相串。
        """
        import ssl

        assert (
            ssl._create_default_https_context()
            is not ssl._create_default_https_context()
        )

    def test_标准库默认_context_仍开着校验(self) -> None:
        import ssl

        ctx = ssl._create_default_https_context()

        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True
        assert ctx.cert_store_stats()["x509_ca"] > 0

    def test_标准库建_HTTPS_连接不再_TypeError(self) -> None:
        import http.client
        import ssl

        # 只构造不连接：conftest 的守卫封的是 connect，构造本身不出网
        conn = http.client.HTTPSConnection("example.invalid", 443)

        assert conn._context.verify_mode == ssl.CERT_REQUIRED

    def test_setup_updater_不改写全局_ssl_且可以重复调用(
        self, data_dirs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """setup_updater() creates updater dirs without touching global SSL state."""
        import ssl

        def sentinel_factory() -> ssl.SSLContext:
            return ssl.create_default_context()

        monkeypatch.setattr(ssl, "_create_default_https_context", sentinel_factory)

        updater_pkg.setup_updater()
        updater_pkg.setup_updater()

        assert ssl._create_default_https_context is sentinel_factory
        assert data_dirs.data.is_dir()
        assert data_dirs.staging.is_dir()


# ==========================================================================
# metadata.py —— 自动匹配「确定失败」落盘未匹配清单
# ==========================================================================
class TestMetadataUnmatched:
    """自动匹配确定失败（查无此关 / 多条候选）落盘 metadata_unmatched.json；

    成功与网络/异常不落盘（下次跑大概率自愈）。
    """

    @staticmethod
    def _unmatched(tmp_path: Path) -> list[dict]:
        path = tmp_path / "metadata_unmatched.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    @staticmethod
    def _entries(
        levels: list[dict],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        fetch: Any,
    ) -> None:
        monkeypatch.setattr(metadata, "fetch_level_id", fetch)
        metadata.enrich_levels_with_ids(levels, tmp_path, max_workers=2, interval=0)

    def test_not_found_records_unmatched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """官方搜索里没有同名 demon -> 记 not-found，关卡没有 id。"""
        levels = [{"name": "X", "creator": "Alice"}]
        self._entries(levels, tmp_path, monkeypatch, fetch=lambda n, c: None)
        assert "id" not in levels[0]
        entry = self._unmatched(tmp_path)[0]
        assert entry["name"] == "X"
        assert entry["creator"] == "alice"
        assert entry["reason"] == "not-found"
        assert "added_at" in entry

    def test_unmatched_records_source_sheet(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """未匹配条目要记下来源表，管理员才知道去翻哪张 sheet。"""
        monkeypatch.setattr(metadata, "fetch_level_id", lambda n, c: None)
        metadata.enrich_levels_with_ids(
            [{"name": "X", "creator": "Alice"}], tmp_path,
            max_workers=1, interval=0, source="NLW",
        )
        assert self._unmatched(tmp_path)[0]["source"] == "NLW"

    def test_source_label_maps_snapshot_files(self) -> None:
        assert metadata.source_label("nlw_levels.json") == "NLW"
        assert metadata.source_label("hds_levels.json") == "HDS"
        assert metadata.source_label("idl.json") == "IDL"
        # 没有映射的文件名退回 stem，不抛异常
        assert metadata.source_label("something_else.json") == "something_else"

    def test_ambiguous_records_unmatched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同名候选有多个、作者选不出唯一 -> 记 ambiguous，等人工选择。"""
        def ambiguous(name: str, creator: str) -> int:
            raise metadata.AmbiguousLevelMatch("two candidates")

        levels = [{"name": "X", "creator": "Bob"}]
        self._entries(levels, tmp_path, monkeypatch, fetch=ambiguous)
        assert "id" not in levels[0]
        entry = self._unmatched(tmp_path)[0]
        assert entry["name"] == "X" and entry["creator"] == "bob"
        assert entry["reason"] == "ambiguous"

    def test_outer_exception_is_not_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """网络/其他异常不落盘：多半是瞬时问题，下次跑大概率自愈。"""
        def boom(name: str, creator: str) -> Any:
            raise RuntimeError("network down")

        levels = [{"name": "X", "creator": "Alice"}]
        self._entries(levels, tmp_path, monkeypatch, fetch=boom)
        assert "id" not in levels[0]
        assert self._unmatched(tmp_path) == []

    def test_success_fetch_does_not_record_unmatched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """抓取成功：关卡有 id，清单不新增条目，metadata 缓存照常扩展。"""
        levels = [{"name": "X", "creator": "Alice"}]
        self._entries(levels, tmp_path, monkeypatch, fetch=lambda n, c: 123)
        assert levels[0]["id"] == 123
        assert self._unmatched(tmp_path) == []
        cache = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
        assert cache == [{"name": "X", "creator": "alice", "id": 123}]

    def test_cache_hit_removes_previous_unmatched(self, tmp_path: Path) -> None:
        """本轮自动解决（缓存命中）的旧未匹配条目被清掉，无关条目保留。"""
        _write_json(tmp_path / "metadata.json", [{"name": "X", "creator": "alice", "id": 42}])
        _write_json(tmp_path / "metadata_unmatched.json", [
            {"name": "X", "creator": "alice", "reason": "not-found", "added_at": "t"},
            {"name": "Y", "creator": "bob", "reason": "ambiguous", "added_at": "t"},
        ])
        levels = [{"name": "X", "creator": "Alice"}]
        metadata.enrich_levels_with_ids(levels, tmp_path, max_workers=1, interval=0)
        assert levels[0]["id"] == 42
        remaining = self._unmatched(tmp_path)
        assert [(e["name"], e["creator"]) for e in remaining] == [("Y", "bob")]

    def test_early_return_still_prunes_unmatched(self, tmp_path: Path) -> None:
        """所有关卡都命中缓存（无需抓取）时，也要清理已解决的未匹配条目。"""
        _write_json(tmp_path / "metadata.json", [{"name": "X", "creator": "alice", "id": 42}])
        _write_json(tmp_path / "metadata_unmatched.json", [
            {"name": "X", "creator": "alice", "reason": "not-found", "added_at": "t"},
        ])
        levels = [{"name": "X", "creator": "Alice"}]
        metadata.enrich_levels_with_ids(levels, tmp_path, max_workers=1, interval=0)
        assert levels[0]["id"] == 42
        assert self._unmatched(tmp_path) == []


@pytest.mark.parametrize("failure", [None, 403, 429, "empty", "cap", "wrong_mode", "wrong_diff"])
def test_demon_totals_batch(data_dirs, stub_httpx, monkeypatch, failure):
    api = gdlevelsearch.demon_totals
    monkeypatch.setattr(api, "DATA_DIR", data_dirs.data)
    monkeypatch.setattr(api, "_current", None)
    monkeypatch.setattr(demon_totals, "PAGE_DELAY", 0)
    seen = []
    previous = _write_json(data_dirs.data / api.FILE, {"old": {}})

    def respond(request):
        data = urllib.parse.parse_qs(request.content.decode(), keep_blank_values=True)
        assert [data[k][0] for k in ("page", "type", "str", "star", "diff")] == ["0", "0", "", "1", "-2"]
        index = int(data["demonFilter"][0])
        seen.append((data["len"][0], index))
        length = 5 if data["len"] == ["5"] else 3
        code = (3, 4, 0, 5, 6)[index - 1]
        total = 100 * length + index
        if len(seen) == 6:
            if isinstance(failure, int):
                return httpx.Response(failure, text="blocked")
            if failure == "empty":
                return httpx.Response(200, text="-1")
            if failure == "cap":
                total = 9999
            if failure == "wrong_mode":
                length = 3
            if failure == "wrong_diff":
                code = 4
        rows = "|".join(f"1:{i}:15:{length}:18:10:43:{code}" for i in range(10, 20))
        return httpx.Response(200, text=f"{rows}###{total}:0:10#hash")

    stub_httpx.post("getGJLevels21.php", respond)
    if failure:
        with pytest.raises((ValueError, demon_totals.boomlings.GDAPIUnavailable)):
            demon_totals.fetch()
        assert len(seen) == 6
        assert not paths.staged(api.FILE).exists()
        assert paths.publish(allowed=[api.FILE]) == []
        assert _read_json(previous) == {"old": {}}
        return
    runner.JOBS["demon_totals"]()
    assert seen == [(length, i) for length in ("0,1,2,3,4", "5") for i in range(1, 6)]
    assert paths.publish(allowed=runner.OUTPUTS["demon_totals"]) == [api.FILE]
    api.reload()
    totals = api.snapshot()
    assert totals.classic["Hard"] == 303 and totals.plat["Extreme"] == 505
    _write_json(previous, {"classic": {}})
    api.reload()
    assert api.snapshot() is totals

@pytest.mark.parametrize("failure", [None, "duplicate", "short", "changed", "wrong_mode"])
def test_rated_plat_pages(data_dirs, stub_httpx, monkeypatch, failure):
    api = gdlevelsearch.rated_plat
    monkeypatch.setattr(api, "DATA_DIR", data_dirs.data)
    monkeypatch.setattr(api, "by_id", {})
    monkeypatch.setattr(rated_plat, "PAGE_DELAY", 0)

    def respond(request):
        data = urllib.parse.parse_qs(request.content.decode())
        assert [data[k][0] for k in ("star", "diff", "len")] == ["1", "-2", "5"]
        index = int(data["demonFilter"][0])
        offset = int(data["page"][0]) * 10
        code = (3, 4, 0, 5, 6)[index - 1]
        total = 11
        start = index * 100 + offset
        length = 5
        if offset and index == 5:
            if failure == "short":
                return httpx.Response(200, text="-1")
            if failure == "duplicate":
                start = 100
            if failure == "changed":
                total = 12
            if failure == "wrong_mode":
                length = 3
        rows = "|".join(
            f"1:{i}:2:Name:15:{length}:17:1:18:10:43:{code}"
            for i in range(start, start + min(10, total - offset))
        )
        return httpx.Response(200, text=f"{rows}###{total}:{offset}:10#hash")

    stub_httpx.post("getGJLevels21.php", respond)
    if failure:
        with pytest.raises(ValueError):
            rated_plat.fetch()
        assert not (data_dirs.staging / api.FILE).exists()
        return
    runner.JOBS["rated_plat"]()
    assert paths.publish(allowed=runner.OUTPUTS["rated_plat"]) == [api.FILE]
    api.reload()
    assert len(api.by_id) == 55
    assert api.by_id[310] == api.RatedPlat("Name", "Hard")
    _write_json(data_dirs.data / api.FILE, {"levels": []})
    api.reload()
    assert len(api.by_id) == 55


def test_rated_plat_weekly_due_and_runner_defer(data_dirs, monkeypatch):
    api = gdlevelsearch.rated_plat
    monkeypatch.setattr(rated_plat, "DATA_DIR", data_dirs.data)
    monkeypatch.setattr(api, "DATA_DIR", data_dirs.data)

    # Missing file -> due (first build).
    assert rated_plat.is_due(now=1_800_000_000) is True

    # Fresh published snapshot (< 7 days) -> not due.
    fresh = {
        "fetched_at": "2026-12-28T03:00:00Z",
        "counts": {"Easy": 1, "Medium": 1, "Hard": 1, "Insane": 1, "Extreme": 1},
        "levels": [
            {"id": 100 + i, "name": f"P{i}", "difficulty": d}
            for i, d in enumerate(("Easy", "Medium", "Hard", "Insane", "Extreme"))
        ],
    }
    _write_json(data_dirs.data / api.FILE, fresh)
    one_day_later = 1798426800 + 86400  # 2026-12-29T03:00:00Z
    assert rated_plat.is_due(now=one_day_later) is False

    # Past 7 days -> due again.
    eight_days_later = 1798426800 + 8 * 86400
    assert rated_plat.is_due(now=eight_days_later) is True

    # Runner defers weekly job when not due without marking it failed/skipped,
    # and runs it when force_weekly=True.
    called = []
    monkeypatch.setattr(runner, "JOBS", {"rated_plat": lambda: (called.append("run"), _write_json(data_dirs.staging / api.FILE, fresh))})
    monkeypatch.setattr(runner, "DEPS", {})
    monkeypatch.setattr(runner, "OUTPUTS", {"rated_plat": (api.FILE,)})
    monkeypatch.setattr(runner, "WEEKLY_DUE_CHECKERS", {"rated_plat": lambda: False})

    res_deferred = asyncio.run(runner.run_all_async())
    assert called == []
    assert res_deferred["deferred"] == ["rated_plat"]
    assert res_deferred["failed"] == [] and res_deferred["skipped"] == []

    res_forced = asyncio.run(runner.run_all_async(force_weekly=True))
    assert called == ["run"]
    assert res_forced["deferred"] == []
    assert res_forced["published"] == [api.FILE]


def test_recent_demons_backfill_overlap_resume_and_handover(data_dirs, stub_httpx, monkeypatch):
    from xiaozu_bot.plugins.gdlevelsearch.api import gddl_store
    from xiaozu_bot.plugins.gdlevelsearch.api import rated_plat as rplat_api
    from xiaozu_bot.plugins.gdlevelsearch.api import recent_demons as rd_api
    from xiaozu_bot.plugins.gdlevelsearch.updater.jobs import recent_demons as rd_job

    monkeypatch.setattr(rd_api, "DATA_DIR", data_dirs.data)
    monkeypatch.setattr(rd_job, "DATA_DIR", data_dirs.data)
    monkeypatch.setattr(rd_api, "by_id", {})
    monkeypatch.setattr(rd_api, "meta", {})
    monkeypatch.setattr(rd_job, "PAGE_DELAY", 0)
    monkeypatch.setattr(rd_job, "OVERLAP_PAGES", 2)
    monkeypatch.setattr(rd_job, "REGULAR_MAX_PAGES", 3)
    monkeypatch.setattr(rd_job, "BACKFILL_MAX_PAGES", 4)
    monkeypatch.setattr(rplat_api, "by_id", {})
    monkeypatch.setattr(gddl_store, "by_id", {})

    def encode_row(lid, name, length, code):
        return f"1:{lid}:2:{name}:6:{7 + lid % 2}:15:{length}:17:1:18:10:43:{code}"

    # 4 pages (40 levels), mixing Classic and Plat plus reference levels.
    pages = {
        0: [
            encode_row(154515655, "Retail Rush", 4, 3),
            encode_row(153345398, "SkyBridge", 3, 3),
            encode_row(106675199, "An Evening Hike", 5, 4),  # initially Medium, changes to Easy later
            *(encode_row(200000 + i, f"C{i}", 3, 6) for i in range(7)),
        ],
        1: [encode_row(200010 + i, f"C{10 + i}", 2, 5) for i in range(10)],
        2: [encode_row(200020 + i, f"P{i}", 5, 0) for i in range(10)],
        3: [encode_row(200030 + i, f"C{30 + i}", 1, 3) for i in range(10)],
        4: [encode_row(200040 + i, f"C{40 + i}", 1, 3) for i in range(10)],
    }
    state = {"pages": pages, "total": 50, "fail": False}

    def respond(request):
        if state["fail"]:
            return httpx.Response(403, text="1005")
        data = urllib.parse.parse_qs(request.content.decode())
        assert data["type"][0] == "11" and data["diff"][0] == "-2"
        p = int(data["page"][0])
        rows = state["pages"].get(p, [])
        creators = state.get("creators", "8:MiXeD:123|7:Guest:0")
        return httpx.Response(200, text=f"{'|'.join(rows)}#{creators}##{state['total']}:{p * 10}:10#hash")

    stub_httpx.post("getGJLevels21.php", respond)

    # 1) Initial backfill caps at BACKFILL_MAX_PAGES=4 (40 levels).
    t0 = 1_798_500_000.0
    m1 = rd_job.fetch(now=t0)
    assert m1["pages_scanned"] == 4 and m1["caught_up"] is True
    assert paths.publish(allowed=(rd_api.FILE,)) == [rd_api.FILE]
    rd_api.reload()
    assert len(rd_api.by_id) == 40
    publisher = rd_api.by_id[154515655]
    assert (publisher.creator_name, publisher.creator_id, publisher.account_id) == ("MiXeD", 8, 123)
    assert rd_api.by_id[153345398].account_id == 0
    state["creators"] = ""
    assert rd_api.by_id[154515655].mode == "classic" and rd_api.by_id[154515655].difficulty == "Easy"
    assert rd_api.by_id[106675199].mode == "plat" and rd_api.by_id[106675199].difficulty == "Medium"
    first_seen_hike = rd_api.by_id[106675199].first_seen_at

    # 2) Overlap refresh catches difficulty change on An Evening Hike without stopping at first known ID.
    state["pages"][0][2] = encode_row(106675199, "An Evening Hike", 5, 3)  # Medium -> Easy
    t1 = t0 + 3600
    m2 = rd_job.fetch(now=t1)
    assert m2["pages_scanned"] == 2 and m2["caught_up"] is True
    assert paths.publish(allowed=(rd_api.FILE,)) == [rd_api.FILE]
    rd_api.reload()
    assert rd_api.by_id[106675199].difficulty == "Easy"
    assert rd_api.by_id[106675199].first_seen_at == first_seen_hike
    assert rd_api.by_id[154515655].creator_name == "MiXeD"
    assert rd_api.by_id[200031].account_id == 123

    # 3) Burst of unseen IDs hits REGULAR_MAX_PAGES=3 -> marks caught_up=False, resume_page=3; next run resumes.
    burst_pages = {
        0: [encode_row(300000 + i, f"N{i}", 3, 3) for i in range(10)],
        1: [encode_row(300010 + i, f"N{10 + i}", 3, 4) for i in range(10)],
        2: [encode_row(300020 + i, f"N{20 + i}", 3, 5) for i in range(10)],
        3: [encode_row(300030 + i, f"N{30 + i}", 3, 6) for i in range(10)],
        4: pages[0],  # all already known -> stops resume
    }
    state["pages"] = burst_pages
    t2 = t1 + 3600
    m3 = rd_job.fetch(now=t2)
    assert m3["caught_up"] is False and m3["resume_page"] == 3
    assert paths.publish(allowed=(rd_api.FILE,)) == [rd_api.FILE]
    rd_api.reload()
    assert 300029 in rd_api.by_id and 300030 not in rd_api.by_id

    # A resumed scan shares its request budget with the overlap pages.
    monkeypatch.setattr(rd_job, "BACKFILL_MAX_PAGES", 6)
    t3 = t2 + 3600
    partial = rd_job.fetch(now=t3 - 60)
    assert partial["pages_scanned"] == 3
    assert not partial["caught_up"] and partial["resume_page"] == 4
    assert paths.publish(allowed=(rd_api.FILE,)) == [rd_api.FILE]
    m4 = rd_job.fetch(now=t3)
    assert m4["caught_up"] is True and m4["resume_page"] == 0
    assert paths.publish(allowed=(rd_api.FILE,)) == [rd_api.FILE]
    rd_api.reload()
    assert 300030 in rd_api.by_id

    # 4) After >30 days: entries NOT covered downstream are retained; covered entries exit cleanly.
    monkeypatch.setattr(
        rplat_api, "by_id", {106675199: rplat_api.RatedPlat("An Evening Hike", "Easy")}
    )
    monkeypatch.setattr(
        gddl_store,
        "by_id",
        {
            154515655: {"id": 154515655, "difficulty": "Easy", "rating": 2.5},  # covered -> exits
            153345398: {"id": 153345398, "difficulty": "Easy", "rating": None},  # no rating -> kept
        },
    )
    t_old = t3 + 31 * 86400
    rd_job.fetch(now=t_old)
    assert paths.publish(allowed=(rd_api.FILE,)) == [rd_api.FILE]
    rd_api.reload()
    assert 106675199 not in rd_api.by_id  # handed over to rated_plat
    assert 154515655 not in rd_api.by_id  # handed over to gddl_store with rating
    assert 153345398 in rd_api.by_id      # missing GDDL rating -> stays in recent_demons

    # 5) Rate limit / block raises and preserves live snapshot.
    from xiaozu_bot.plugins.gdlevelsearch.api.boomlings import GDAPIUnavailable

    with monkeypatch.context() as ctx:
        from types import SimpleNamespace
        ctx.setattr(rd_job.boomlings, "awarded_demon_page", lambda page: SimpleNamespace(total=0, levels=[]))
        with pytest.raises(ValueError, match="Empty Awarded"):
            rd_job.fetch(now=t_old + 1800)
        assert 153345398 in rd_api.by_id

    state["fail"] = True
    with pytest.raises(GDAPIUnavailable):
        rd_job.fetch(now=t_old + 3600)
    assert 153345398 in rd_api.by_id


def test_register_recent_demons_hourly_job(monkeypatch):
    import sys

    from xiaozu_bot.plugins.gdlevelsearch import updater

    recorded = {}

    class FakeScheduler:
        def add_job(self, func, trigger, **kwargs):
            recorded["func"] = func
            recorded["trigger"] = trigger
            recorded["kwargs"] = kwargs
            return SimpleNamespace(next_run_time="2026-12-29 21:15:00")

    fake_mod = SimpleNamespace(scheduler=FakeScheduler())
    monkeypatch.setitem(sys.modules, "nonebot_plugin_apscheduler", fake_mod)
    assert updater.register_recent_demons_job() is True
    assert recorded["func"] is updater.recent_demons_refresh_job
    assert recorded["trigger"] == "cron"
    assert recorded["kwargs"]["minute"] == 15
    assert recorded["kwargs"]["id"] == updater.RECENT_DEMONS_JOB_ID
