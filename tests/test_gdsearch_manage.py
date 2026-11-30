"""*gdsearch_manage / *gdsearch_status 的测试。

两个命令都是 SUPERUSER 专用，测试直接调 handler（run_handler 不经过权限检查）。
运行时文件都通过 fixture 指到 tmp_path，绝不碰仓库 data/。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import SUPERUSER_ID, FakeBot, run_handler, sent_texts
from xiaozu_bot.plugins.gdlevelsearch import (
    gdsearchmanage,
    gdsearchmanage_select,
    gdsearchstatus,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import manage
from xiaozu_bot.plugins.gdlevelsearch.updater import paths, runner


@pytest.fixture(autouse=True)
def _clean_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例独立的会话状态与上一次更新状态。"""
    monkeypatch.setattr(manage, "manage_sessions", {})
    monkeypatch.setattr(runner, "load_last_run", lambda: None)


@pytest.fixture(autouse=True)
def _isolated_data_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """data/ 与 .staging 也指到 tmp_path。

    手动补 id 会调 getmetadata + publish；不隔离的话测试会读写仓库里真实的
    榜单快照（.staging 里本来就留着上一次更新没发布的中间产物）。
    """
    data = tmp_path / "data"
    staging = data / ".staging"
    staging.mkdir(parents=True)
    monkeypatch.setattr(paths, "DATA_DIR", data)
    monkeypatch.setattr(paths, "STAGING_DIR", staging)
    return data


@pytest.fixture
def manage_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 manage 的两个运行时文件指到 tmp_path。"""
    monkeypatch.setattr(manage, "UNMATCHED_PATH", tmp_path / "metadata_unmatched.json")
    monkeypatch.setattr(manage, "METADATA_CACHE_PATH", tmp_path / "metadata.json")
    return tmp_path


def _write_unmatched(tmp: Path, entries: list[dict]) -> None:
    (tmp / "metadata_unmatched.json").write_text(
        json.dumps(entries, ensure_ascii=False), encoding="utf-8"
    )


def _write_cache(tmp: Path, entries: list[dict]) -> None:
    (tmp / "metadata.json").write_text(
        json.dumps(entries, ensure_ascii=False), encoding="utf-8"
    )


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _sample_entries() -> list[dict]:
    return [
        {"name": "Alpha", "creator": "alice", "reason": "not-found", "added_at": "t"},
        {"name": "Beta", "creator": "bob", "reason": "ambiguous", "added_at": "t"},
        {"name": "Gamma", "creator": "carol", "reason": "not-found", "added_at": "t"},
    ]


class TestGdsearchManage:
    async def test_empty_args_shows_first_page_and_starts_session(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path
    ) -> None:
        _write_unmatched(manage_paths, _sample_entries())
        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage"), arg=""
        )
        texts = sent_texts(fake_bot)
        assert len(texts) == 1
        for token in (
            "共 3 条",
            "1. Alpha by alice",
            "2. Beta by bob [多条候选]",
            "3. Gamma by carol [查无此关]",
        ):
            assert token in texts[0], token
        assert manage.manage_sessions != {}

    async def test_assign_writes_cache_and_removes_entry(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path
    ) -> None:
        _write_unmatched(manage_paths, _sample_entries())
        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage 1 123456"),
            arg="1 123456",
        )
        text = sent_texts(fake_bot)[-1]
        assert "已记录：Alpha by alice -> 123456" in text
        assert "剩余 2 条" in text
        cache = _read(manage_paths / "metadata.json")
        assert cache == [{"name": "Alpha", "creator": "alice", "id": 123456}]
        remaining = _read(manage_paths / "metadata_unmatched.json")
        assert [(e["name"], e["creator"]) for e in remaining] == [
            ("Beta", "bob"),
            ("Gamma", "carol"),
        ]

    async def test_manual_id_publishes_only_what_getmetadata_rewrote(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        manage_paths: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """补一个 id 只能发布本轮改过的文件。

        publish() 不带 allowed 时会遍历整个共享 .staging，把别的任务留下、
        还没被自己的判定接受的文件一起推到正式目录 —— 一次手工补 id 就能
        提前上线半份榜单。
        """
        _write_unmatched(manage_paths, _sample_entries())
        unrelated = paths.staged("plat_combined.json")
        unrelated.write_text('{"levels": [{"id": 9}]}', encoding="utf-8")

        seen_kwargs: dict = {}

        def fake_main(sources=None, **kwargs) -> dict:
            seen_kwargs.update(kwargs)
            paths.staged("nlw_levels.json").write_text(
                '{"levels": [{"id": 1, "tag": "NEW"}]}', encoding="utf-8"
            )
            return {"processed": ["nlw_levels.json"], "failed": {}}

        monkeypatch.setattr(manage.getmetadata, "main", fake_main)
        # 补完要重载内存，否则"立刻生效"只是一句话；这里只记录调用，不真去读盘。
        reloaded: list[bool] = []
        monkeypatch.setattr(
            manage, "reload_all", lambda offline=False: reloaded.append(offline)
        )

        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage 1 123456"),
            arg="1 123456",
        )

        data = paths.DATA_DIR
        assert (data / "nlw_levels.json").exists()
        assert not (data / "plat_combined.json").exists(), "无关文件不能被发布"
        assert unrelated.exists(), "无关文件应该留在 staging 里"
        # 流水线之外的调用只读正式快照，别把 staging 里的半成品当输入
        assert seen_kwargs == {"from_published": True}
        assert reloaded == [True], "发布之后必须重载，否则内存里还是旧榜单"

    async def test_last_assign_ends_session(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path
    ) -> None:
        _write_unmatched(manage_paths, _sample_entries()[:1])
        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage 1 7"), arg="1 7"
        )
        text = sent_texts(fake_bot)[-1]
        assert "没有剩余待匹配关卡了" in text
        assert manage.manage_sessions == {}
        assert _read(manage_paths / "metadata_unmatched.json") == []

    async def test_out_of_range_index_is_rejected(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path
    ) -> None:
        _write_unmatched(manage_paths, _sample_entries())
        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage 99 1"), arg="99 1"
        )
        assert "序号超出范围" in sent_texts(fake_bot)[-1]

    async def test_second_page_accepts_the_numbers_it_shows(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        manage_paths: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """清单显示全局序号（第 2 页从 11 起），输入也要收下 11。

        以前要求 1..10 再叠页偏移：照抄屏幕上的 11 得到"序号超出范围"，
        输入页面上根本没有的 1 才命中第 11 条。
        """
        entries = [
            {"name": f"L{i:02d}", "creator": "c", "reason": "not-found", "added_at": "t"}
            for i in range(1, 12)
        ]
        _write_unmatched(manage_paths, entries)
        monkeypatch.setattr(manage.getmetadata, "main", lambda sources=None: {"processed": []})

        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage n"), arg="n"
        )
        assert "11. L11 by c" in sent_texts(fake_bot)[-1]

        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage 11 777"),
            arg="11 777",
        )

        assert "已记录：L11 by c -> 777" in sent_texts(fake_bot)[-1]
        cache = _read(manage_paths / "metadata.json")
        assert cache == [{"name": "L11", "creator": "c", "id": 777}]

    async def test_help_subcommand_returns_usage(
        self, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage help"), arg="help"
        )
        text = sent_texts(fake_bot)[-1]
        assert "*gdsearch_manage" in text
        assert "*gdsearch_status" in text

    async def test_paging(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path
    ) -> None:
        entries = [
            {"name": f"L{i:02d}", "creator": "c", "reason": "not-found", "added_at": "t"}
            for i in range(1, 12)
        ]
        _write_unmatched(manage_paths, entries)
        event = make_group_event("*gdsearch_manage")
        await run_handler(gdsearchmanage, fake_bot, event, arg="")
        first = sent_texts(fake_bot)[-1]
        assert "第 1/2 页" in first and "1. L01 by c" in first and "10. L10 by c" in first
        await run_handler(gdsearchmanage, fake_bot, event, arg="n")
        second = sent_texts(fake_bot)[-1]
        assert "第 2/2 页" in second and "11. L11 by c" in second
        await run_handler(gdsearchmanage, fake_bot, event, arg="p")
        assert "第 1/2 页" in sent_texts(fake_bot)[-1]

    async def test_exit_ends_session(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path
    ) -> None:
        _write_unmatched(manage_paths, _sample_entries())
        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage 结束"), arg="结束"
        )
        assert "已退出" in sent_texts(fake_bot)[-1]
        assert manage.manage_sessions == {}

    async def test_select_message_assigns_during_session(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path
    ) -> None:
        _write_unmatched(manage_paths, _sample_entries())
        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage"), arg=""
        )
        assert manage.manage_sessions != {}
        await run_handler(gdsearchmanage_select, fake_bot, make_group_event("1 42"))
        assert "已记录：Alpha by alice -> 42" in sent_texts(fake_bot)[-1]
        cache = _read(manage_paths / "metadata.json")
        assert cache == [{"name": "Alpha", "creator": "alice", "id": 42}]

    async def test_select_ignores_foreign_text(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path
    ) -> None:
        _write_unmatched(manage_paths, _sample_entries())
        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage"), arg=""
        )
        before = len(sent_texts(fake_bot))
        await run_handler(gdsearchmanage_select, fake_bot, make_group_event("hello world"))
        assert len(sent_texts(fake_bot)) == before


class TestGdsearchStatus:
    async def test_status_reports_counts_and_times(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        manage_paths: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _write_unmatched(manage_paths, _sample_entries())
        _write_cache(manage_paths, [{"name": "A", "creator": "a", "id": 1}])
        # 状态命令读 paths.DATA_DIR 下的榜单/aredl 文件，指到 tmp
        monkeypatch.setattr(manage.paths, "DATA_DIR", manage_paths)
        for name, count in [
            ("nlw_levels.json", 10),
            ("ids_levels.json", 5),
            ("lw_levels.json", 7),
            ("hds_levels.json", 3),
            ("aredl_levels.json", 2),
            ("arepl_levels.json", 4),
        ]:
            (manage_paths / name).write_text(
                json.dumps({"levels": list(range(count))}), encoding="utf-8"
            )

        await run_handler(gdsearchstatus, fake_bot, make_group_event("*gdsearch_status"))

        text = sent_texts(fake_bot)[-1]
        for token in (
            "待手动匹配关卡：3",
            "metadata 缓存：1 条",
            "nlw: 10",
            "ids: 5",
            "lw: 7",
            "hds: 3",
            "aredl 2、arepl 4",
            "榜单最后修改时间（四者最早）：",
            "AREDL 最后修改时间（两者最早）：",
        ):
            assert token in text, token

    async def test_status_tolerates_missing_files(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """data/ 里什么都没有时也能出状态，不抛。"""
        monkeypatch.setattr(manage.paths, "DATA_DIR", manage_paths)
        await run_handler(gdsearchstatus, fake_bot, make_group_event("*gdsearch_status"))
        text = sent_texts(fake_bot)[-1]
        assert "待手动匹配关卡：0" in text
        assert "无" in text
        assert "上一次更新：无记录" in text
        assert "失败 job：无" in text

    async def test_status_列出上一次更新的失败_job(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        manage_paths: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(manage.paths, "DATA_DIR", manage_paths)
        monkeypatch.setattr(
            runner,
            "load_last_run",
            lambda: {
                "finished_at": 1730000000.0,
                "success": ["nlw", "lists"],
                "failed": [
                    {"job": "idl", "error": "预期连续的 150 个排名", "type": "RuntimeError"},
                    {"job": "getmetadata:hds_levels.json", "error": "写回失败", "type": "OSError"},
                ],
                "skipped": [
                    {"job": "platbatch", "reason": "上游未全部成功", "missing": ["tpl"]}
                ],
                "published": ["nlw_levels.json"],
            },
        )

        await run_handler(gdsearchstatus, fake_bot, make_group_event("*gdsearch_status"))

        text = sent_texts(fake_bot)[-1]
        assert "上一次更新：" in text
        assert "成功 2、失败 2、跳过 1、发布 1 个文件" in text
        assert "失败 job：idl [RuntimeError] 预期连续的 150 个排名" in text
        assert "失败 job：getmetadata:hds_levels.json [OSError] 写回失败" in text
        assert "跳过 job：platbatch（上游未全部成功：tpl）" in text


# ==========================================================================
# reload 子命令
# ==========================================================================
class TestGdsearchManageReload:
    async def test_reload_works_even_without_unmatched_entries(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """清单是空的时候也要能重载 —— 那才是最需要重载的时刻"""
        calls: list[str] = []

        def fake_reload_all(*, offline: bool = False) -> None:
            assert offline is True, "manage reload must not touch the network"
            calls.append("reload")

        monkeypatch.setattr(manage, "reload_all", fake_reload_all)

        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage"), arg="reload"
        )

        assert calls == ["reload"]
        assert "没有待手动匹配的关卡" not in sent_texts(fake_bot)[-1]
        assert manage.manage_sessions == {}

    async def test_reload_takes_precedence_over_the_list(
        self, fake_bot: FakeBot, make_group_event: Any, manage_paths: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """有待匹配项时，reload 优先于渲染清单"""
        _write_unmatched(manage_paths, _sample_entries())
        calls: list[str] = []

        def fake_reload_all(*, offline: bool = False) -> None:
            assert offline is True
            calls.append("reload")

        monkeypatch.setattr(manage, "reload_all", fake_reload_all)

        await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage 重载"),
            arg="重载",
        )

        assert calls == ["reload"]
        assert "待手动匹配" not in sent_texts(fake_bot)[-1]

    async def test_reload_failure_is_reported_not_raised(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(**kwargs: object) -> None:
            raise RuntimeError("缓存文件坏了")

        monkeypatch.setattr(manage, "reload_all", boom)

        result = await run_handler(
            gdsearchmanage, fake_bot, make_group_event("*gdsearch_manage"), arg="reload"
        )

        assert result is True
        assert "重载失败" in sent_texts(fake_bot)[-1]


class TestManagePermission:
    """两个命令都声明了 SUPERUSER，别只靠注释。

    handler 是直接调的（run_handler 不经过权限检查），所以这里单独问一次
    matcher 的权限对象：非管理员必须是 False，否则一个普通群成员就能用
    `*gdsearch_manage 1 123` 改线上榜单。
    """

    async def test_superuser_passes(self, fake_bot: FakeBot, make_group_event: Any) -> None:
        event = make_group_event("*gdsearch_manage", user_id=int(SUPERUSER_ID))

        assert await gdsearchmanage.permission(fake_bot, event) is True
        assert await gdsearchstatus.permission(fake_bot, event) is True

    async def test_ordinary_member_is_rejected(
        self, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        event = make_group_event("*gdsearch_manage", user_id=12345678)

        assert await gdsearchmanage.permission(fake_bot, event) is False
        assert await gdsearchstatus.permission(fake_bot, event) is False
