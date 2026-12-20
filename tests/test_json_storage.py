"""Plugin paths, atomic writes and independent script entry points."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import REPO_ROOT
from xiaozu_bot.utils import json_storage
from xiaozu_bot.utils.json_storage import plugin_storage, write_json_atomic

SCRIPTS_DIR = REPO_ROOT / "scripts"
_MISSING = object()


def _load_script(name: str, *, restore_syspath: bool = True) -> types.ModuleType:
    """按文件路径加载 scripts/ 下的脚本，不塞进 sys.modules。

    这几个脚本在模块级会改 sys.path（run_updater 塞
    gdlevelsearch 目录），跑测试的进程是所有测试共用的，所以默认加载完就还原，
    免得污染别人。
    """
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_xiaozu_test_script_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    try:
        spec.loader.exec_module(module)
    finally:
        if restore_syspath:
            sys.path[:] = saved
    return module


# ===========================================================================
# plugin_storage
# ===========================================================================
class TestPluginStorage:
    """路径是相对插件文件算的，不是相对 cwd —— 这就是这个函数存在的理由。"""

    def test_path_is_relative_to_plugin_file(self, tmp_path: Path) -> None:
        """<插件目录>/data/state.json"""
        plugin_file = tmp_path / "plugins" / "demo" / "__init__.py"

        assert plugin_storage(plugin_file) == (
            tmp_path / "plugins" / "demo" / "data" / "state.json"
        ).resolve()

    def test_path_does_not_depend_on_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """换个工作目录，同一个插件文件算出来的路径必须一模一样。"""
        plugin_file = tmp_path / "plugins" / "demo" / "__init__.py"
        before = plugin_storage(plugin_file)

        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)

        assert plugin_storage(plugin_file) == before

    def test_relative_plugin_file_is_resolved_against_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """反过来：传相对路径就还是跟着 cwd 走（Path.resolve 的语义）。

        调用方传的都是 `__file__`（3.9+ 是绝对路径），所以生产上不会踩到；
        这条只是把边界钉住。
        """
        monkeypatch.chdir(tmp_path)
        here = Path.cwd()

        assert plugin_storage("demo_plugin.py") == here / "data" / "state.json"

        sub = tmp_path / "sub"
        sub.mkdir()
        monkeypatch.chdir(sub)
        assert plugin_storage("demo_plugin.py") == Path.cwd() / "data" / "state.json"
        assert Path.cwd() != here

    def test_accepts_str_and_path_alike(self, tmp_path: Path) -> None:
        """str 和 Path 传进来结果一样。"""
        plugin_file = tmp_path / "plugins" / "demo" / "__init__.py"

        assert plugin_storage(str(plugin_file)) == plugin_storage(plugin_file)

    def test_custom_file_name(self, tmp_path: Path) -> None:
        """第二个参数能换文件名，目录固定还是 data/。"""
        plugin_file = tmp_path / "plugins" / "demo" / "__init__.py"

        assert plugin_storage(plugin_file, "levels.json") == (
            tmp_path / "plugins" / "demo" / "data" / "levels.json"
        ).resolve()

    def test_does_not_create_anything(self, tmp_path: Path) -> None:
        """纯算路径，不建目录也不建文件。"""
        plugin_file = tmp_path / "plugins" / "demo" / "__init__.py"

        result = plugin_storage(plugin_file)

        assert not result.exists()
        assert not result.parent.exists()

    @pytest.mark.parametrize("plugin", ["jrrp", "guess", "zhua"])
    def test_matches_real_plugin_layout(self, plugin: str) -> None:
        """拿仓库里真的插件文件算一遍，落点必须是 plugins/<x>/data/state.json。

        只算路径，不 import 插件，所以没有任何副作用。
        """
        plugin_file = REPO_ROOT / "xiaozu_bot" / "plugins" / plugin / "__init__.py"
        assert plugin_file.is_file()

        assert plugin_storage(plugin_file) == (
            REPO_ROOT / "xiaozu_bot" / "plugins" / plugin / "data" / "state.json"
        )


class TestWriteJsonAtomic:
    def test_writes_complete_payload_then_replaces(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "snapshot.json"
        seen: list[tuple[Path, Path, str]] = []
        real_replace = os.replace

        def spy_replace(src: Any, dst: Any) -> Any:
            seen.append((Path(src), Path(dst), Path(src).read_text(encoding="utf-8")))
            return real_replace(src, dst)

        monkeypatch.setattr(json_storage.os, "replace", spy_replace)
        write_json_atomic(path, {"levels": [1, 2], "中文": "值"}, indent=2)

        assert len(seen) == 1
        src, dst, content = seen[0]
        assert src.name.startswith(".snapshot.json.") and src.name.endswith(".tmp")
        assert dst == path
        assert json.loads(content) == {"levels": [1, 2], "中文": "值"}
        assert not src.exists()
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "levels": [1, 2],
            "中文": "值",
        }

    def test_failed_replace_preserves_old_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "snapshot.json"
        path.write_text('{"levels": [1]}', encoding="utf-8")

        def boom(src: Any, dst: Any) -> Any:
            raise OSError("磁盘满了")

        monkeypatch.setattr(json_storage.os, "replace", boom)
        with pytest.raises(OSError, match="磁盘满了"):
            write_json_atomic(path, {"levels": [1, 2]})

        assert json.loads(path.read_text(encoding="utf-8")) == {"levels": [1]}
        assert list(tmp_path.glob("*.tmp")) == []

    def test_serialization_failure_keeps_old_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "snapshot.json"
        path.write_text('{"levels": [1]}', encoding="utf-8")
        monkeypatch.setattr(
            json_storage.os, "replace", lambda *a: pytest.fail("不应 replace")
        )

        with pytest.raises(TypeError):
            write_json_atomic(path, {"levels": [object()]})

        assert json.loads(path.read_text(encoding="utf-8")) == {"levels": [1]}
        assert list(tmp_path.glob("*.tmp")) == []

    def test_creates_missing_parent_directory(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "data" / "snapshot.json"
        write_json_atomic(path, {"ok": True})
        assert json.loads(path.read_text(encoding="utf-8")) == {"ok": True}


# ===========================================================================
# scripts/_bootstrap.py
# ===========================================================================
class TestBootstrapScript:
    @pytest.fixture
    def bootstrap(self) -> types.ModuleType:
        return _load_script("_bootstrap")

    def test_constants_point_at_the_real_tree(
        self, bootstrap: types.ModuleType
    ) -> None:
        assert bootstrap.REPO_ROOT == REPO_ROOT
        assert bootstrap.PKG == "xiaozu_bot.plugins.gdlevelsearch"
        assert bootstrap.PLUGIN_DIR == (
            REPO_ROOT / "xiaozu_bot" / "plugins" / "gdlevelsearch"
        )
        assert bootstrap.PLUGIN_DIR.is_dir()

    def test_load_gdlevelsearch_installs_shell_packages(
        self, bootstrap: types.ModuleType
    ) -> None:
        """往 sys.modules 里塞空壳包，__path__ 指对，但不执行真的 __init__.py。

        这个用例会临时动 sys.modules（整个测试进程共用），所以退出时严格还原，
        并且最后断言确实还原干净了 —— 不能影响别的测试文件。
        """
        names = ("xiaozu_bot", "xiaozu_bot.plugins", bootstrap.PKG)
        saved_modules = {name: sys.modules.get(name, _MISSING) for name in names}
        saved_path = list(sys.path)

        try:
            for name in names:
                sys.modules.pop(name, None)

            package = bootstrap.load_gdlevelsearch()

            assert package is sys.modules[bootstrap.PKG]
            assert package.__path__ == [str(bootstrap.PLUGIN_DIR)]
            # 空壳：不是真 import 出来的，没有 spec / 文件
            assert package.__spec__ is None
            assert not hasattr(package, "__file__")
            # 父包也被塞成了空壳
            assert sys.modules["xiaozu_bot"].__path__ == [
                str(REPO_ROOT / "xiaozu_bot")
            ]
            # 幂等：已经在 sys.modules 里就不再替换
            assert bootstrap.load_gdlevelsearch() is package
            assert str(REPO_ROOT) in sys.path
        finally:
            for name, module in saved_modules.items():
                if module is _MISSING:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
            sys.path[:] = saved_path

        for name, module in saved_modules.items():
            assert sys.modules.get(name, _MISSING) is module


# ===========================================================================
# scripts/run_updater.py
# ===========================================================================
class TestRunUpdaterScript:
    def test_constants_point_at_the_real_tree(self) -> None:
        module = _load_script("run_updater")

        assert module.REPO_ROOT == REPO_ROOT
        assert module.PLUGIN_DIR == REPO_ROOT / "xiaozu_bot" / "plugins" / "gdlevelsearch"
        assert (module.PLUGIN_DIR / "updater").is_dir()

    def test_import_does_not_make_the_plugin_dir_a_top_level_root(self) -> None:
        """不要再把 gdlevelsearch/ 塞进 sys.path 当顶层包。

        那样 `updater` 是个只有三层的包，jobs/metadata.py 的
        `from ...api.http` 会 "attempted relative import beyond top-level
        package"，在选择任务之前就 ImportError。现在走
        xiaozu_bot.plugins.gdlevelsearch.updater，import 期只额外加上
        scripts/（为了 import _bootstrap）。
        """
        saved = list(sys.path)
        try:
            module = _load_script("run_updater", restore_syspath=False)
            assert sys.path[0] == str(SCRIPTS_DIR)
            assert str(module.PLUGIN_DIR) not in sys.path
        finally:
            sys.path[:] = saved

    def test_unknown_job_name_exits_2_in_a_clean_process(self) -> None:
        """真起一个子进程跑 CLI：导入链要能通，任务名写错要报"没有这些任务"。

        这是审计里点名的验收方式 —— 模块级导入路径的错在同进程里可能被
        前面 import 过的东西掩盖，只有干净子进程 + 正确 cwd 才算数。
        """
        completed = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "run_updater.py"), "definitely-not-a-job"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

        assert completed.returncode == 2, completed.stderr[-2000:]
        assert "没有这些任务" in completed.stderr
        assert "ImportError" not in completed.stderr

    def test_single_job_mode_publishes_only_that_job(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """指定任务模式不能把 staging 里别人的文件一起发出去。

        不带 allowed 的 publish() 会搬走整个 .staging：上一次失败留下的
        半成品，会在这一轮"成功"的假象下被推到正式目录。
        """
        from xiaozu_bot.plugins.gdlevelsearch.updater import paths as updater_paths
        from xiaozu_bot.plugins.gdlevelsearch.updater import runner

        module = _load_script("run_updater")
        data = tmp_path / "data"
        staging = data / ".staging"
        staging.mkdir(parents=True)
        monkeypatch.setattr(updater_paths, "DATA_DIR", data)
        monkeypatch.setattr(updater_paths, "STAGING_DIR", staging)

        # 上一轮失败留下的中间产物
        (staging / "plat_combined.json").write_text(
            '{"levels": [{"id": 9}]}', encoding="utf-8"
        )

        def job_sfh() -> None:
            updater_paths.staged("nong_index.json").write_text(
                '{"1": {"id": 1}}', encoding="utf-8"
            )

        monkeypatch.setitem(runner.JOBS, "sfh", job_sfh)
        monkeypatch.setitem(runner.OUTPUTS, "sfh", ("nong_index.json",))
        monkeypatch.chdir(REPO_ROOT)
        monkeypatch.setattr(sys, "argv", ["run_updater.py", "sfh"])

        assert module.main() == 0

        assert (data / "nong_index.json").exists()
        assert not (data / "plat_combined.json").exists(), "别人留下的文件不能被发布"
        assert "已发布 1 个文件" in capsys.readouterr().out

    def test_single_job_without_its_output_counts_as_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """任务"跑完了"却没写出声明的输出，等于没成功，不能算进已发布。"""
        from xiaozu_bot.plugins.gdlevelsearch.updater import paths as updater_paths
        from xiaozu_bot.plugins.gdlevelsearch.updater import runner

        module = _load_script("run_updater")
        data = tmp_path / "data"
        staging = data / ".staging"
        staging.mkdir(parents=True)
        monkeypatch.setattr(updater_paths, "DATA_DIR", data)
        monkeypatch.setattr(updater_paths, "STAGING_DIR", staging)

        monkeypatch.setitem(runner.JOBS, "sfh", lambda: None)
        monkeypatch.setitem(runner.OUTPUTS, "sfh", ("nong_index.json",))
        monkeypatch.chdir(REPO_ROOT)
        monkeypatch.setattr(sys, "argv", ["run_updater.py", "sfh"])

        assert module.main() == 1

        out = capsys.readouterr().out
        assert "没有生成输出" in out
        assert not (data / "nong_index.json").exists()

    def test_refuses_to_run_outside_repo_root(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """不在仓库根目录直接返回 2 —— 这一步在 import updater 之前，所以不联网。"""
        module = _load_script("run_updater")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["run_updater.py"])

        assert module.main() == 2

        assert "请在仓库根目录运行" in capsys.readouterr().err
