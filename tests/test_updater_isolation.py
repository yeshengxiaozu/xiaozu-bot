"""更新器的「隔离性」测试：更新器再怎么挂，也不能把 bot 带下水。

这个文件和 test_updater.py 分工不同：
  - test_updater.py 测的是「更新器自己干活对不对」；
  - 这个文件测的是「更新器出事的时候，bot 还能不能正常跑」。

之所以单独拎出来，是因为更新器是整个程序里最脆的一块 —— 它依赖 7 个外部
数据源（Google Sheets、GitHub raw、boomlings），任何一个
超时、改格式、限流都可能让它挂掉，而它是在 bot 进程里跑的定时任务。
这里每一条都对应一个「本来可能把 bot 拖垮」的路径。

conftest 的 no_network 是 autouse 的，所以这个文件里的「断网」是真断网。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import NetworkBlocked
from tests.test_gdapi import aredl_dict_payload, aredl_globals  # noqa: F401
from xiaozu_bot.plugins import gdlevelsearch
from xiaozu_bot.plugins.gdlevelsearch.api import aredlapi, nlwapi, platapi
from xiaozu_bot.plugins.gdlevelsearch.updater import paths


class TestStartupSurvivesNoNetwork:
    """断网时 bot 必须能正常启动。"""

    async def test_启动钩子在断网时不抛异常(self) -> None:
        """`_refresh_aredl_on_startup` 是注册在 driver.on_startup 上的。

        nonebot 的启动钩子抛异常会让整个启动流程失败 —— 也就是说
        api.aredl.net 挂掉的那天，bot 根本起不来。
        所以它必须自己把异常吃掉。
        """
        # 真断网：conftest 的 no_network 会让 aredlapi.reload() 里的请求抛
        # NetworkBlocked，正好模拟「连不上 AREDL」
        await gdlevelsearch._refresh_aredl_on_startup()
        # 没抛出来就算过

    async def test_启动钩子失败后插件仍然可用(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        aredl_globals: Any,
    ) -> None:
        """刷新失败之后，插件仍能把磁盘上的旧数据读回来，命令还能查。

        `data/` 是被 gitignore 的部署产物，CI 的干净检出里根本没有
        `aredl_levels.json`。所以不能拿"打完钩子内存里有没有数据"当断言 ——
        那测的是跑测试的机器有没有跑过 updater，而不是这里想守住的行为。
        自己造一份快照并把 WORK_FOLDER 指过去，重载必须把它读进来。
        """
        workdir = tmp_path / "aredl_data"
        workdir.mkdir()
        cache = workdir / "aredl_levels.json"
        row = aredl_dict_payload(name="cached-row")
        # timestamp 故意写成过期：钩子会真的去拉一次网络（被 conftest 拦掉），
        # 走到"刷新失败"那条分支；随后 reload_all(offline=True) 只读磁盘。
        cache.write_text(
            json.dumps({"timestamp": 0, "levels": [row]}), encoding="utf-8"
        )
        monkeypatch.setattr(aredlapi, "WORK_FOLDER", workdir)

        await gdlevelsearch._refresh_aredl_on_startup()
        gdlevelsearch.reload_all(offline=True)

        # 命令查 id 走 aredl_dict，查名次走 aredl_max_position，两个都得能用。
        # 这里只断言"这份快照被读回来了"，不假设机器上还有别的缓存 ——
        # 本仓库的 data/ 里可能另有 arepl 快照，CI 里则一份都没有。
        assert aredlapi.aredl_dict[row["level_id"]].name == "cached-row"
        assert aredlapi.aredl_max_position >= 1


class TestReloadIsolatesPerSource:
    """一个数据源挂了，不能连累另外两个，也不能把内存里的旧数据清空。"""

    def test_单个源抛异常不影响其他源(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called: list[str] = []

        def boom() -> None:
            called.append("nlw")
            raise RuntimeError("模拟 nlw 数据文件读坏了")

        monkeypatch.setattr(nlwapi, "reload", boom)
        monkeypatch.setattr(platapi, "reload", lambda: called.append("plat"))
        monkeypatch.setattr(aredlapi, "reload", lambda **kw: called.append("aredl"))

        gdlevelsearch.reload_all()  # 不该抛

        # nlw 炸了，但 plat 和 aredl 照样跑到了
        assert called == ["nlw", "plat", "aredl"]

    def test_三个源全挂也不抛(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """最坏情况：磁盘上的缓存全坏了。bot 该继续跑，只是搜不到东西。"""

        def boom() -> None:
            raise OSError("模拟磁盘读不了")

        for mod in (nlwapi, platapi, aredlapi):
            monkeypatch.setattr(mod, "reload", boom)

        gdlevelsearch.reload_all()  # 不该抛


class TestDailyJobNeverEscapes:
    """定时任务无论怎么挂，都不能把异常抛给 apscheduler。"""

    async def test_流水线失败时任务本身不抛(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from xiaozu_bot.plugins.gdlevelsearch import updater

        async def boom(*a: Any, **kw: Any) -> None:
            raise RuntimeError("模拟整条流水线挂了")

        reported: list[str] = []

        async def fake_report(**kw: Any) -> None:
            reported.append(kw.get("title", ""))

        async def no_gddl() -> None:
            """Keep the independent background job out of this assertion."""

        monkeypatch.setattr(updater, "run_all_async", boom)
        monkeypatch.setattr(updater, "gddl_update_job", no_gddl)
        monkeypatch.setattr(gdlevelsearch, "reload_all", lambda: None)
        monkeypatch.setattr(
            "xiaozu_bot.plugins.gdlevelsearch.updater.notify.report_error", fake_report
        )

        await updater.daily_update_job()  # 不该抛

        assert reported == ["数据更新失败"]

    async def test_没有bot连着时上报不会把真正的错误顶掉(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """回归：`get_bot()` 以前写在 try 外面。

        定时任务是在 bot 进程里跑的，但**没有任何 QQ 客户端连着的时候**
        （刚启动、断线重连中、OneBot 那头挂了）`get_bot()` 抛
        ValueError("There are no bots to get.")。
        它以前在 try 外面，于是这个 ValueError 会从 daily_update_job 的
        except 分支里冒出去，把原始错误顶掉 —— 日志里只剩「没有 bot」，
        真正挂在哪一步反而看不见了。
        """
        from xiaozu_bot.plugins.gdlevelsearch.updater import notify

        def no_bots() -> Any:
            raise ValueError("There are no bots to get.")

        monkeypatch.setattr(notify, "get_bot", no_bots)
        monkeypatch.setattr(notify, "_last_error_key", None)

        # 不该抛：拿不到 bot 只能记日志，不能变成第二个异常
        await notify.report_error(
            title="数据更新失败", err=RuntimeError("真正的错误"), context={"job": "x"}
        )

    async def test_整条链路_断网加没有bot_也不抛(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """最真实的坏情况：半夜三点断网，而且那会儿 bot 恰好没连上。"""
        from xiaozu_bot.plugins.gdlevelsearch import updater
        from xiaozu_bot.plugins.gdlevelsearch.updater import notify

        async def boom(*a: Any, **kw: Any) -> None:
            raise NetworkBlocked("模拟断网")

        def no_bots() -> Any:
            raise ValueError("There are no bots to get.")

        async def no_gddl() -> None:
            """Only the main pipeline is under test here."""

        monkeypatch.setattr(updater, "run_all_async", boom)
        monkeypatch.setattr(updater, "gddl_update_job", no_gddl)
        monkeypatch.setattr(gdlevelsearch, "reload_all", lambda: None)
        monkeypatch.setattr(notify, "get_bot", no_bots)
        monkeypatch.setattr(notify, "_last_error_key", None)

        await updater.daily_update_job()  # 从头到尾一声不吭地扛住


class TestPublishRefusesToWipeGoodData:
    """发布前的下限检查：解析出空数据时，宁可不发布也不能盖掉线上的。"""

    @staticmethod
    def _write(path: Path, n: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"timestamp": 0, "levels": [{"name": f"lv{i}"} for i in range(n)]}
        path.write_text(json.dumps(payload), encoding="utf-8")

    @pytest.fixture
    def dirs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        data, staging = tmp_path / "data", tmp_path / "data" / ".staging"
        data.mkdir(parents=True, exist_ok=True)
        staging.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(paths, "DATA_DIR", data)
        monkeypatch.setattr(paths, "STAGING_DIR", staging)
        return data, staging

    def test_空数据不会盖掉线上数据(self, dirs: tuple[Path, Path]) -> None:
        """上游表格改格式 -> 解析出 [] -> job 不抛异常 -> 以前会直接发布上去。"""
        data, staging = dirs
        self._write(data / "nlw_levels.json", 1565)
        self._write(staging / "nlw_levels.json", 0)

        moved = paths.publish()

        assert moved == [], "空数据绝对不能发布"
        assert len(json.loads((data / "nlw_levels.json").read_text())["levels"]) == 1565

    def test_腰斩也拦住(self, dirs: tuple[Path, Path]) -> None:
        """插一行空行会让解析在中间 break，产出一份「看着正常」的半截数据。"""
        data, staging = dirs
        self._write(data / "hds_levels.json", 2000)
        self._write(staging / "hds_levels.json", 300)

        assert paths.publish() == []
        assert len(json.loads((data / "hds_levels.json").read_text())["levels"]) == 2000

    def test_正常波动照常发布(self, dirs: tuple[Path, Path]) -> None:
        """实测一次真实更新：hds -3.9%、ids +1.7%、plat +3.4%，都得放行。"""
        data, staging = dirs
        self._write(data / "hds_levels.json", 2108)
        self._write(staging / "hds_levels.json", 2025)

        assert paths.publish() == ["hds_levels.json"]
        assert len(json.loads((data / "hds_levels.json").read_text())["levels"]) == 2025

    def test_首次发布没有旧数据时放行(self, dirs: tuple[Path, Path]) -> None:
        """干净部署：data/ 里还什么都没有，这时候不该拦。"""
        _, staging = dirs
        self._write(staging / "lw_levels.json", 5)

        assert paths.publish() == ["lw_levels.json"]

    def test_一个文件被拦不影响其他文件(self, dirs: tuple[Path, Path]) -> None:
        data, staging = dirs
        self._write(data / "nlw_levels.json", 1000)
        self._write(staging / "nlw_levels.json", 0)      # 该拦
        self._write(data / "ids_levels.json", 1000)
        self._write(staging / "ids_levels.json", 1010)   # 该放行

        assert paths.publish() == ["ids_levels.json"]
        assert len(json.loads((data / "nlw_levels.json").read_text())["levels"]) == 1000


@pytest.fixture
def temp_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Point DATA_DIR/STAGING_DIR at tmp_path so nothing touches the repo."""
    data = tmp_path / "data"
    staging = data / ".staging"
    staging.mkdir(parents=True)
    monkeypatch.setattr(paths, "DATA_DIR", data)
    monkeypatch.setattr(paths, "STAGING_DIR", staging)
    return data, staging


def _write_levels(path: Path, n: int) -> None:
    """Write a readable snapshot holding n level objects."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"levels": [{"name": f"lv{i}"} for i in range(n)]}
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestPublishDoesNotFreezeTheLoop:
    """publish() reads whole snapshots, so it must not run on the event loop."""

    async def test_发布跑在工作线程上(
        self, temp_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: it used to be a direct call from run_all_async().

        Counting a 6-10 MB snapshot pair takes seconds, and the whole bot --
        every command of every plugin -- stayed frozen for that long.
        """
        import asyncio
        import threading

        from xiaozu_bot.plugins.gdlevelsearch.updater import runner

        main_thread = threading.get_ident()
        observed: list[tuple[int, bool]] = []
        real_publish = runner.publish

        def spy(allowed: Any) -> list[str]:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                in_loop = False
            else:
                in_loop = True
            observed.append((threading.get_ident(), in_loop))
            return real_publish(allowed)

        def job_nlw() -> None:
            _write_levels(paths.staged("nlw_levels.json"), 3)

        monkeypatch.setattr(runner, "JOBS", {"nlw": job_nlw})
        monkeypatch.setattr(runner, "DEPS", {})
        monkeypatch.setattr(runner, "OUTPUTS", {"nlw": ("nlw_levels.json",)})
        # The module-level lock is bound to the loop that used it first, and
        # pytest starts a new loop per test.
        monkeypatch.setattr(runner, "_lock", asyncio.Lock())
        monkeypatch.setattr(runner, "publish", spy)

        result = await runner.run_all_async()

        assert result["published"] == ["nlw_levels.json"]
        assert len(observed) == 1
        thread_id, in_loop = observed[0]
        assert thread_id != main_thread, "publish() still blocks the event loop"
        assert in_loop is False


class TestPublishedCountCache:
    """The live snapshot's count is memoized; the staged one is always parsed."""

    @staticmethod
    def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
        """Record every real parse while keeping _entry_count's behaviour."""
        parsed: list[Path] = []
        real = paths._entry_count

        def counting(path: Path) -> "int | None":
            parsed.append(Path(path))
            return real(path)

        monkeypatch.setattr(paths, "_entry_count", counting)
        return parsed

    def test_同一份旧快照只解析一次(
        self, temp_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data, staging = temp_dirs
        _write_levels(data / "nlw_levels.json", 1000)
        _write_levels(staging / "nlw_levels.json", 1)  # far below MIN_KEEP_RATIO
        parsed = self._count_parses(monkeypatch)

        assert paths.publish() == []
        assert paths.publish() == []

        # The live file did not change, so the second run must reuse its count.
        assert parsed.count(data / "nlw_levels.json") == 1
        # Staged files were just written; their count proves they are readable.
        assert parsed.count(staging / "nlw_levels.json") == 2

    def test_旧快照被改写后重新解析(
        self, temp_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data, staging = temp_dirs
        _write_levels(data / "nlw_levels.json", 1000)
        _write_levels(staging / "nlw_levels.json", 1)
        parsed = self._count_parses(monkeypatch)

        assert paths.publish() == []
        _write_levels(data / "nlw_levels.json", 100)  # new size -> new cache key
        assert paths.publish() == []

        assert parsed.count(data / "nlw_levels.json") == 2

    def test_读不出条数的旧文件不进缓存(
        self, temp_dirs: tuple[Path, Path]
    ) -> None:
        data, _ = temp_dirs
        broken = data / "nlw_levels.json"
        broken.write_text('{"levels": [{"name": "half', encoding="utf-8")
        before = len(paths._count_cache)

        assert paths._published_entry_count(broken) is None
        assert paths._published_entry_count(broken) is None

        assert len(paths._count_cache) == before, "a failed parse must be retried"

    def test_缓存有上限(self, temp_dirs: tuple[Path, Path]) -> None:
        data, _ = temp_dirs
        limit = paths._COUNT_CACHE_LIMIT
        for index in range(limit + 4):
            path = data / f"snapshot_{index}.json"
            _write_levels(path, 3)
            assert paths._published_entry_count(path) == 3

        assert len(paths._count_cache) <= limit

    def test_三种形状与读不出的数据(
        self, temp_dirs: tuple[Path, Path]
    ) -> None:
        data, _ = temp_dirs
        (data / "bare_list.json").write_text(
            json.dumps([{"id": i} for i in range(3)]), encoding="utf-8"
        )
        (data / "levels.json").write_text(
            json.dumps({"levels": [{"id": i} for i in range(4)]}), encoding="utf-8"
        )
        (data / "flat_map.json").write_text(
            json.dumps({str(i): {"id": i} for i in range(2)}), encoding="utf-8"
        )

        assert paths._published_entry_count(data / "bare_list.json") == 3
        assert paths._published_entry_count(data / "levels.json") == 4
        assert paths._published_entry_count(data / "flat_map.json") == 2

        # Rows must be objects: a parse accident stays uncountable.
        (data / "strings.json").write_text('["a", "b"]', encoding="utf-8")
        (data / "scalars.json").write_text('{"1": 1}', encoding="utf-8")
        assert paths._published_entry_count(data / "strings.json") is None
        assert paths._published_entry_count(data / "scalars.json") is None


class TestBotWorksWithBrokenData:
    """数据文件缺失/损坏时，命令要能给出提示，而不是把 handler 炸掉。"""

    def test_数据文件是坏json时reload不抛(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """磁盘写到一半断电，留下半截 json。bot 重启时不能因此起不来。"""
        broken = tmp_path / "nlw_levels.json"
        broken.write_text('{"levels": [{"name": "半截', encoding="utf-8")

        def boom() -> None:
            json.loads(broken.read_text(encoding="utf-8"))

        monkeypatch.setattr(nlwapi, "reload", boom)
        monkeypatch.setattr(platapi, "reload", lambda: None)
        monkeypatch.setattr(aredlapi, "reload", lambda **kw: None)

        gdlevelsearch.reload_all()  # reload_all 会把每个源的异常吃掉


class TestUpdaterImportIsSideEffectSafe:
    """import 更新器这件事本身不能联网、不能崩。"""

    def test_断网下import整个updater包(self) -> None:
        """`gdlevelsearch/__init__.py` 里 `from . import updater` 是模块级的。

        updater/__init__.py 在模块级就跑了 setup_updater()。要是它联网或者
        抛异常，整个 gdlevelsearch 插件就加载不了，bot 直接少一大块功能。
        """
        import importlib

        mod = importlib.import_module(
            "xiaozu_bot.plugins.gdlevelsearch.updater"
        )
        assert hasattr(mod, "daily_update_job")

    def test_ssl默认上下文工厂未被破坏(self) -> None:
        """Regression: importing updater must leave stdlib HTTPS context factory intact."""
        import ssl

        assert callable(ssl._create_default_https_context)
        ctx1 = ssl._create_default_https_context()
        ctx2 = ssl._create_default_https_context()
        assert isinstance(ctx1, ssl.SSLContext)
        assert ctx1 is not ctx2


class TestSchedulerRegistration:
    """The daily job is registered during startup and standalone imports stay safe."""

    def test_启动钩子负责注册任务(self) -> None:
        import nonebot

        from xiaozu_bot.plugins.gdlevelsearch import updater

        assert updater._register_daily_update_job_on_startup in (
            nonebot.get_driver()._lifespan._startup_funcs
        )

    def test_注册使用固定id且沿用scheduler时区(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys
        from types import SimpleNamespace

        from xiaozu_bot.plugins.gdlevelsearch import updater

        calls: list[tuple[object, str, dict]] = []

        class FakeScheduler:
            def add_job(self, func: object, trigger: str, **kwargs: object) -> None:
                calls.append((func, trigger, kwargs))

        monkeypatch.setitem(
            sys.modules,
            "nonebot_plugin_apscheduler",
            SimpleNamespace(scheduler=FakeScheduler()),
        )

        assert updater.register_daily_update_job() is True
        assert calls == [
            (
                updater.daily_update_job,
                "cron",
                {
                    "hour": 3,
                    "minute": 0,
                    "id": "gdlevelsearch.daily_update",
                    "replace_existing": True,
                    "coalesce": True,
                    "max_instances": 1,
                    "misfire_grace_time": 3600,
                },
            )
        ]

    def test_注册_gddl_快照七点刷新任务(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys
        from types import SimpleNamespace

        from xiaozu_bot.plugins.gdlevelsearch import updater

        calls: list[tuple[object, str, dict]] = []

        class FakeScheduler:
            def add_job(self, func: object, trigger: str, **kwargs: object) -> None:
                calls.append((func, trigger, kwargs))

        monkeypatch.setitem(
            sys.modules,
            "nonebot_plugin_apscheduler",
            SimpleNamespace(scheduler=FakeScheduler()),
        )

        assert updater.register_gddl_snapshot_refresh_job() is True
        assert calls == [
            (
                updater.gddl_snapshot_refresh_job,
                "cron",
                {
                    "hour": 7,
                    "minute": 0,
                    "id": "gdlevelsearch.gddl_snapshot_refresh",
                    "replace_existing": True,
                    "coalesce": True,
                    "max_instances": 1,
                    "misfire_grace_time": 3600,
                },
            )
        ]

    def test_注册失败时启动钩子不抛异常(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """回归：以前这里 raise RuntimeError。

        缺 APScheduler 时 `require()` 已经会让插件加载失败，启动钩子再抛一次
        只会把「自动更新不可用」升级成「整个 gdlevelsearch 消失」。
        """
        from xiaozu_bot.plugins.gdlevelsearch import updater

        monkeypatch.setattr(updater, "register_daily_update_job", lambda: False)
        monkeypatch.setattr(
            updater, "register_gddl_snapshot_refresh_job", lambda: False
        )

        updater._register_daily_update_job_on_startup()

    def test_没有apscheduler时插件仍能加载并注册命令(self) -> None:
        """回归：require() 是硬依赖时整个插件会静默消失。

        load_plugin 只把 ImportError 记日志，bot 照常起来，用户看到的是
        「机器人活着但不理我」。用子进程隔离，避免影响本进程已加载的插件。
        """
        import subprocess
        import sys

        script = """
import sys
sys.path.insert(0, ".")
import nonebot
nonebot.init(driver="~none", command_start={"*"})
sys.modules["nonebot_plugin_apscheduler"] = None
nonebot.load_plugin("xiaozu_bot.plugins.gdlevelsearch")
loaded = [p.name for p in nonebot.get_loaded_plugins()]
assert "gdlevelsearch" in loaded, loaded
from nonebot.matcher import matchers
assert matchers, "no matchers registered"
print("OK")
"""
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parent.parent,
            check=False,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "OK" in proc.stdout

    async def test_gddl_快照刷新运行中跳过重复触发(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import asyncio

        from xiaozu_bot.plugins.gdlevelsearch import updater

        monkeypatch.setattr(updater, "_gddl_lock", asyncio.Lock())
        updater._gddl_lock.locked = lambda: True

        async def fail_to_thread(func, *args, **kwargs):
            raise AssertionError("refresh should not run while locked")

        monkeypatch.setattr(asyncio, "to_thread", fail_to_thread)
        await updater.gddl_snapshot_refresh_job()
        assert updater._gddl_lock.locked() is True


class TestNoNetworkAtImportTime:
    """整个插件树在断网下必须 import 得动（no_network 是 autouse 的）。"""

    @pytest.mark.parametrize(
        "name",
        [
            "xiaozu_bot.plugins.gdlevelsearch",
            "xiaozu_bot.plugins.gdlevelsearch.updater",
            "xiaozu_bot.plugins.gdlevelsearch.updater.runner",
            "xiaozu_bot.plugins.gdlevelsearch.updater.paths",
            "xiaozu_bot.plugins.gdlevelsearch.updater.notify",
        ],
    )
    def test_模块能import(self, name: str) -> None:
        import importlib

        assert importlib.import_module(name) is not None
