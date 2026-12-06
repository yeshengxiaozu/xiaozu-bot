"""`scripts/` 里三个只读核对脚本 + 一条密钥形态扫描。

这几个脚本只在手动排查时跑，正因如此它们的错误输出更容易被当成"数据有问题"：

- ``check_gddl_difficulties`` 读的字段名和快照格式对不上，一份正常的
  ``gddl_levels.json`` 会让每条榜单记录都被判成 ``<not found>``；
- ``find_metadata_duplicates`` 的加载器允许缺数据源，引用分析却按五个固定
  名字直接索引，缺一份就 KeyError；``--prune`` 在这种情况下更不能动手；
- ``audit_creator_names`` 先用全库姓名集合放行，两个真实作者对调也能混过去。

约定和其它测试一样：只写 ``tmp_path``，不读仓库里的运行时 data 目录。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import REPO_ROOT

SCRIPTS_DIR = REPO_ROOT / "scripts"


# ===========================================================================
# 小工具
# ===========================================================================
def _load_script(name: str) -> types.ModuleType:
    """按文件路径加载 scripts/ 下的脚本，保持 sys.path 干净。"""
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_xiaozu_audit_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    # dataclasses 会按 cls.__module__ 去 sys.modules 里找命名空间，必须登记。
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved
        sys.modules.pop(spec.name, None)
    return module


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


# ===========================================================================
# scripts/check_gddl_difficulties.py
# ===========================================================================
CHECKER_FILES = (
    "lw_levels.json",
    "nlw_levels.json",
    "ids_levels.json",
    "idl.json",
    "hds_levels.json",
)


def _make_checker_data(
    tmp_path: Path, gddl_rows: list[dict], lists: dict[str, list[dict]]
) -> Path:
    data_dir = tmp_path / "data"
    _write_json(data_dir / "gddl_levels.json", {"levels": gddl_rows})
    for name in CHECKER_FILES:
        _write_json(data_dir / name, {"levels": lists.get(name, [])})
    return data_dir


@pytest.fixture
def checker() -> types.ModuleType:
    return _load_script("check_gddl_difficulties")


class TestCheckGddlDifficulties:
    def test_matching_snapshot_passes(
        self,
        checker: types.ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """普通的搜索快照行（id + difficulty）必须能被对上。"""
        data_dir = _make_checker_data(
            tmp_path,
            [
                {"id": 1, "name": "One", "difficulty": "Extreme"},
                {"id": 2, "name": "Two", "difficulty": "Insane"},
            ],
            {
                "lw_levels.json": [{"id": 1, "name": "One", "creator": "x"}],
                "idl.json": [{"id": 2, "name": "Two", "creator": "y"}],
            },
        )
        monkeypatch.setattr(sys, "argv", ["check_gddl_difficulties.py", "--data-dir", str(data_dir)])

        assert checker.main() == 0

        out = capsys.readouterr().out
        assert "No difficulty mismatches" in out

    def test_real_mismatch_returns_1(
        self,
        checker: types.ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        data_dir = _make_checker_data(
            tmp_path,
            [{"id": 7, "name": "Seven", "difficulty": "Hard"}],
            {"lw_levels.json": [{"id": 7, "name": "Seven", "creator": "x"}]},
        )
        monkeypatch.setattr(sys, "argv", ["check_gddl_difficulties.py", "--data-dir", str(data_dir)])

        assert checker.main() == 1

        out = capsys.readouterr().out
        assert "expected=Extreme, actual=Hard" in out

    def test_detail_shaped_snapshot_is_a_format_error_not_a_mismatch(
        self,
        checker: types.ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """读到另一种格式时要说"格式不对"，不能把整张表报成一堆不一致。"""
        data_dir = _make_checker_data(
            tmp_path,
            [{"ID": 7, "Meta": {"Difficulty": "Extreme"}}],
            {"lw_levels.json": [{"id": 7, "name": "Seven", "creator": "x"}]},
        )
        monkeypatch.setattr(sys, "argv", ["check_gddl_difficulties.py", "--data-dir", str(data_dir)])

        assert checker.main() == 2

        captured = capsys.readouterr()
        assert "no usable records" in captured.err
        assert "mismatch" not in captured.out


# ===========================================================================
# scripts/find_metadata_duplicates.py
# ===========================================================================
@pytest.fixture
def duplicates() -> types.ModuleType:
    return _load_script("find_metadata_duplicates")


class TestFindMetadataDuplicates:
    def _setup(
        self, tmp_path: Path, sources: dict[str, list[dict]]
    ) -> tuple[Path, Path]:
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        for name, levels in sources.items():
            _write_json(data_dir / name, {"levels": levels})
        metadata = _write_json(
            tmp_path / "metadata.json",
            [{"name": "Orphan", "creator": "someone", "id": 99}],
        )
        return metadata, data_dir

    def test_missing_source_does_not_crash_the_report(
        self,
        duplicates: types.ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """少几份数据源时只读报告要照常出，并说明哪些来源没覆盖到。"""
        metadata, data_dir = self._setup(
            tmp_path, {"nlw_levels.json": [{"name": "A", "creator": "c", "id": 1}]}
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["find_metadata_duplicates.py", "--path", str(metadata), "--data-dir", str(data_dir)],
        )

        assert duplicates.main() is None

        out = capsys.readouterr().out
        assert "未覆盖来源" in out
        assert "ids_levels.json" in out
        # 统计行不能把"没读到"说成"无引用"
        assert "未覆盖: 1 条" in out

    def test_prune_refuses_when_sources_are_incomplete(
        self,
        duplicates: types.ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """缺源时删"未引用"的条目可能把还在用的删掉：必须中止且不动文件。"""
        metadata, data_dir = self._setup(tmp_path, {"nlw_levels.json": []})
        before = metadata.read_text(encoding="utf-8")
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "find_metadata_duplicates.py",
                "--path",
                str(metadata),
                "--data-dir",
                str(data_dir),
                "--prune",
            ],
        )

        with pytest.raises(SystemExit) as caught:
            duplicates.main()

        assert "中止" in str(caught.value)
        assert metadata.read_text(encoding="utf-8") == before
        assert not (tmp_path / "metadata.json.bak").exists()

    def test_prune_with_every_source_deletes_only_unreferenced(
        self,
        duplicates: types.ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        metadata, data_dir = self._setup(
            tmp_path,
            {
                "nlw_levels.json": [{"name": "Keep", "creator": "c", "id": 1}],
                "ids_levels.json": [],
                "lw_levels.json": [],
                "hds_levels.json": [],
                "idl.json": [],
            },
        )
        _write_json(
            metadata,
            [
                {"name": "Keep", "creator": "c", "id": 1},
                {"name": "Orphan", "creator": "someone", "id": 99},
            ],
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "find_metadata_duplicates.py",
                "--path",
                str(metadata),
                "--data-dir",
                str(data_dir),
                "--prune",
            ],
        )

        duplicates.main()

        kept = json.loads(metadata.read_text(encoding="utf-8"))
        assert [entry["name"] for entry in kept] == ["Keep"]
        assert (tmp_path / "metadata.json.bak").exists()

    def test_compute_refs_ignores_unloaded_sources(
        self, duplicates: types.ModuleType
    ) -> None:
        entries = [{"name": "A", "creator": "c"}]
        refs = duplicates.compute_refs(
            entries, {"nlw_levels.json": {("A", "c")}}
        )

        assert refs == {0: ["nlw"]}

    def test_unreferenced_entry_lists_same_name_siblings(
        self,
        duplicates: types.ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Same-name siblings should be printed with refs for in-place comparison."""
        metadata, data_dir = self._setup(
            tmp_path,
            {
                "nlw_levels.json": [{"name": "Twin", "creator": "alice", "id": 7}],
                "ids_levels.json": [],
                "lw_levels.json": [],
                "hds_levels.json": [],
                "idl.json": [],
            },
        )
        _write_json(
            metadata,
            [
                {"name": "Twin", "creator": "alice", "id": 7},
                {"name": "Twin", "creator": "bob", "id": 7},
            ],
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "find_metadata_duplicates.py",
                "--path",
                str(metadata),
                "--data-dir",
                str(data_dir),
            ],
        )

        duplicates.main()

        out = capsys.readouterr().out
        assert "[同名2组]" in out
        sibling_lines = [line for line in out.splitlines() if "-> [0]" in line]
        assert sibling_lines
        assert "id=7" in sibling_lines[0]
        assert "by alice" in sibling_lines[0]
        assert "引用: nlw" in sibling_lines[0]
        assert "[同id]" in sibling_lines[0]
        assert not [line for line in out.splitlines() if "-> [1]" in line]


# ===========================================================================
# scripts/audit_creator_names.py
# ===========================================================================
@pytest.fixture
def creator_audit(tmp_path: Path) -> types.ModuleType:
    module = _load_script("audit_creator_names")
    # 映射表不存在时 load_constants 返回空 dict，正好测"没有映射"的情况
    module.CONSTANTS = tmp_path / "no-such-constants.py"
    return module


class TestAuditCreatorNames:
    def _data(
        self, tmp_path: Path, gddl: list[dict], lists: dict[str, list[dict]]
    ) -> Path:
        data_dir = tmp_path / "data"
        _write_json(
            data_dir / "gddl_levels.json",
            {"total": len(gddl), "levels": gddl},
        )
        for name in ("nlw_levels.json", "ids_levels.json", "hds_levels.json", "lw_levels.json"):
            _write_json(data_dir / name, {"levels": lists.get(name, [])})
        return data_dir

    def test_matching_uploader_is_quiet(
        self, creator_audit: types.ModuleType, tmp_path: Path
    ) -> None:
        data_dir = self._data(
            tmp_path,
            [{"id": 1, "publisherName": "Alice"}],
            {"nlw_levels.json": [{"id": 1, "name": "L", "creator": "Alice"}]},
        )

        findings, _ = creator_audit.collect(data_dir)

        assert findings == []

    def test_swapped_authors_are_reported(
        self, creator_audit: types.ModuleType, tmp_path: Path
    ) -> None:
        """两个真作者对调时，名字在库里都存在，但都不是这一关的上传者。

        以前先看全库姓名集合，这种错误两条都会被放行。
        """
        data_dir = self._data(
            tmp_path,
            [
                {"id": 1, "publisherName": "Alice"},
                {"id": 2, "publisherName": "Bob"},
            ],
            {
                "nlw_levels.json": [
                    {"id": 1, "name": "First", "creator": "Bob"},
                    {"id": 2, "name": "Second", "creator": "Alice"},
                ]
            },
        )

        findings, _ = creator_audit.collect(data_dir)

        assert len(findings) == 2
        assert {item["id"] for item in findings} == {"1", "2"}

    def test_unknown_level_keeps_using_the_global_name_set(
        self, creator_audit: types.ModuleType, tmp_path: Path
    ) -> None:
        """快照里没有这一关时，姓名存在就只能算"无法核对"，不当成错。"""
        data_dir = self._data(
            tmp_path,
            [{"id": 1, "publisherName": "Alice"}],
            {"nlw_levels.json": [{"id": 404, "name": "Ghost", "creator": "Alice"}]},
        )

        findings, _ = creator_audit.collect(data_dir)

        assert findings == []


# ===========================================================================
# 密钥扫描：源码和文档里都不许再出现密钥形态的字面量
# ===========================================================================
SECRET_PATTERNS = {
    "google api key": re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    "64 位 hex 令牌": re.compile(r"\b[0-9a-f]{64}\b"),
}
TEXT_SUFFIXES = frozenset({".py", ".md", ".toml", ".yml", ".yaml", ".json", ".txt"})
SKIP_DIRS = frozenset(
    {".git", ".venv", "build", "dist", "__pycache__", ".pytest_cache", ".ruff_cache",
     ".workbuddy", "temp", "tmp", "pytest-of-yeshengxiaozu"}
)


def test_no_secret_shaped_literals_in_the_tree() -> None:
    """源码 / 文档 / 配置里不能有完整的 key。

    删掉字面量不等于吊销：历史提交里还是明文，所以轮换是运维动作；这条测试
    只负责保证"以后别再抄回来"。
    """
    offenders: list[str] = []
    for root, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in SKIP_DIRS and not name.startswith(".staging")
        ]
        for filename in filenames:
            path = Path(root) / filename
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:  # pragma: no cover - 权限问题不该让测试失败
                continue
            for label, pattern in SECRET_PATTERNS.items():
                if pattern.search(text):
                    offenders.append(f"{path.relative_to(REPO_ROOT)} ({label})")

    assert offenders == []


# ===========================================================================
# 独立脚本读 .env
# ===========================================================================
class TestScriptEnvLoading:
    """key 只从环境变量读之后，独立脚本必须先加载 .env。

    `python scripts/run_updater.py` 不是 `nb run`，NoneBot 那套 .env 加载
    不会发生；不补这一步，`.env` 里明明写了 `GOOGLE_SHEETS_API_KEY`，
    抓表格的任务还是会报「未配置」。
    """

    def test_reads_values_from_the_env_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bootstrap = _load_script("_bootstrap")
        env_file = tmp_path / ".env"
        env_file.write_text(
            "GOOGLE_SHEETS_API_KEY=from-FILE\n", encoding="utf-8"
        )
        monkeypatch.delenv("GOOGLE_SHEETS_API_KEY", raising=False)

        bootstrap.load_env(env_file)

        assert os.environ["GOOGLE_SHEETS_API_KEY"] == "from-FILE"

    def test_explicit_environment_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """命令行 export 的值优先，方便临时换成测试 key。"""
        bootstrap = _load_script("_bootstrap")
        env_file = tmp_path / ".env"
        env_file.write_text("GDDL_API_KEY=from-FILE\n", encoding="utf-8")
        monkeypatch.setenv("GDDL_API_KEY", "from-SHELL")

        bootstrap.load_env(env_file)

        assert os.environ["GDDL_API_KEY"] == "from-SHELL"

    def test_missing_env_file_is_not_an_error(
        self, tmp_path: Path
    ) -> None:
        """没有 .env 是正常用法：全部从真实环境变量来。"""
        bootstrap = _load_script("_bootstrap")

        bootstrap.load_env(tmp_path / "nope.env")
