from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from xiaozu_bot.plugins import gdaccount
from xiaozu_bot.plugins.gdaccount.commands import b50


@pytest.fixture
def charts(monkeypatch):
    rows, ranks, two_player_aredl, two_player_gddl = {}, {}, set(), set()
    monkeypatch.setattr(b50.gddl_store, "get_by_id", rows.get)
    monkeypatch.setattr(b50.gddl_store, "fetched_at", "test")
    monkeypatch.setattr(
        b50.gddl_store, "is_two_player", lambda k: k in two_player_gddl
    )
    monkeypatch.setattr(
        b50.Aredl,
        "getrankpair",
        lambda k: (
            ranks.get(k),
            SimpleNamespace(name="2P") if k in two_player_aredl else None,
        ),
    )
    monkeypatch.setattr(b50.Aredl, "getmaxposition", lambda: 100)
    return rows, ranks


def test_b50_excludes_two_player_levels(monkeypatch):
    rows = {
        1: {"name": "BothAredl", "difficulty": "Extreme", "rating": 36},
        2: {"name": "Gddl2pExtreme", "difficulty": "Extreme", "rating": 30},
        3: {"name": "Gddl2pInsane", "difficulty": "Insane", "rating": 18},
        4: {"name": "Gddl2pUnrated", "difficulty": "Hard", "rating": None},
        5: {"name": "SoloMain", "difficulty": "Extreme", "rating": 25},
        6: {"name": "SoloInsane", "difficulty": "Insane", "rating": 16},
        7: {"name": "SoloUnrated", "difficulty": "Easy", "rating": None},
    }
    ranks = {
        1: SimpleNamespace(name="BothAredl", position=85, status="MainList"),
        5: SimpleNamespace(name="SoloMain", position=200, status="MainList"),
    }
    aredl_2p = {1}
    gddl_2p = {2, 3, 4}
    monkeypatch.setattr(b50.gddl_store, "get_by_id", rows.get)
    monkeypatch.setattr(b50.gddl_store, "fetched_at", "test")
    monkeypatch.setattr(b50.gddl_store, "is_two_player", lambda k: k in gddl_2p)
    monkeypatch.setattr(
        b50.Aredl,
        "getrankpair",
        lambda k: (
            ranks.get(k),
            SimpleNamespace(name="2P") if k in aredl_2p else None,
        ),
    )
    monkeypatch.setattr(b50.Aredl, "getmaxposition", lambda: 1000)

    old, new, skipped = b50.select(set(rows))
    assert [e.level_id for e in old] == [5, 6]
    assert not new
    assert skipped == 1


def test_b50_limits_and_boundary(charts):
    rows, _ = charts
    start = b50.FIRST_22
    for k in range(start - 40, start + 20):
        rows[k] = {"name": "Test", "difficulty": "Easy", "rating": 2}
    old, new, skipped = b50.select(set(rows) | {0, -4, None, "---"})
    assert [e.level_id for e in old] == list(range(start - 40, start - 5))
    assert [e.level_id for e in new] == list(range(start, start + 15))
    assert skipped == 0
    old, new, _ = b50.select({start - 1, *range(start, start + 20)})
    assert len(old) == 1 and len(new) == 15


def test_b50_solo_then_unlisted_extremes_then_tiers(charts):
    rows, ranks = charts
    for k, tier in enumerate([3, 14, 19, 10, None, 34], 1):
        rows[k] = {
            "name": "Test",
            "difficulty": "Extreme" if k >= 4 else "Hard",
            "rating": tier,
        }
    for k, rank in [(6, 9), (7, 2)]:
        ranks[k] = SimpleNamespace(name="EX", position=rank, status="MainList")
    old, new, skipped = b50.select(frozenset(range(1, 9)))
    assert [e.level_id for e in old] == [7, 6, 4, 3, 2, 1]
    assert not new and skipped == 1


@pytest.mark.parametrize("switch", [False, True])
async def test_b50_discards_stale_render(monkeypatch, switch):
    user = "synthetic-b50"
    active = ["p"]
    replies = []

    async def generate(*args):
        if switch:
            active[0] = "q"
        else:
            b50.remote.bump_selection_version(user)
        return b"stale"

    async def finish(message):
        replies.append(message)

    monkeypatch.setattr(gdaccount, "owner", lambda *_: user)
    monkeypatch.setattr(gdaccount, "gdb50", SimpleNamespace(finish=finish))
    monkeypatch.setattr(b50.remote, "selected", SimpleNamespace(
        read_only=False, lookup=lambda _: active[0]
    ))
    monkeypatch.setattr(b50, "profile", lambda *_: ({101}, {}))
    monkeypatch.setattr(b50, "generate", generate)
    monkeypatch.setattr(gdaccount, "send_image", lambda *_: pytest.fail("stale image"))
    await gdaccount.handle_gdb50("bot", "group")
    assert replies == ["错误：用户在中途修改了档案"]


async def test_b50_group_image(monkeypatch, charts):
    rows, _ = charts
    rows[1] = {"name": "Clubstep", "difficulty": "Easy", "rating": 2.8}
    rows[2] = {"name": "Theory" * 12, "difficulty": "Easy", "rating": 3}
    sent = []

    async def fetch(k):
        if k == 1:
            raise OSError
        return b"bad image"

    async def send(bot, event, image):
        sent.append((bot, event, image))

    monkeypatch.setattr(b50.thumbnail, "fetch_thumbnail", fetch)
    monkeypatch.setattr(gdaccount, "owner", lambda bot, event: "test")
    monkeypatch.setattr(
        b50.remote,
        "selected",
        SimpleNamespace(read_only=False, lookup=lambda key: None),
    )
    local = {
        "account": {"username": "Demo"},
        "stats": {"stars": 0},
        "levels": {
            "official:14": {"completed": True},
            "official:18": {"completed": True},
        },
    }
    monkeypatch.setattr(
        b50.store,
        "profiles",
        SimpleNamespace(read_only=False, lookup=lambda key: local),
    )
    monkeypatch.setattr(
        b50.gdapi, "get_user_by_name", lambda name: SimpleNamespace(acc_bird=4, moons=5)
    )
    monkeypatch.setattr(gdaccount, "send_image", send)
    await gdaccount.handle_gdb50("bot", "group")
    assert sent[0][:2] == ("bot", "group")
    with Image.open(BytesIO(sent[0][2])) as image:
        assert image.width == 1600
        assert image.height == b50.render.__globals__["compute_height"](2, 0)
        assert image.height < 1000
        image.load()
    assert isinstance(await b50.generate(set(), {}), str)
    assert isinstance(await b50.generate({999}, {}), str)


def test_synced_profile_fills_only_missing_fields(monkeypatch):
    monkeypatch.setattr(
        b50.remote, "selected", SimpleNamespace(read_only=False, lookup=lambda key: "p")
    )

    def request(owner, action, profile):
        if action == "completed":
            return {"profile": profile, "online": [99], "official": [14]}
        return {
            "profile": profile,
            "username": "Demo",
            "stats": {"stars": 0},
            "icons": {"cube": 3},
            "manualHardest": None,
        }

    monkeypatch.setattr(b50.remote, "request", request)
    completed, header = b50.profile("test", None)
    assert completed == {1, 99}
    user = SimpleNamespace(
        stars=55, moons=1, demons_count=4, acc_icon=5, acc_ship=6, color=0
    )
    monkeypatch.setattr(b50.gdapi, "get_user_by_name", lambda name: user)
    player = b50.supplement(header)
    assert player["stats"] == {"stars": 0, "moons": 1, "demons": 4}
    assert player["icons"]["cube"] == 3
    assert player["icons"]["ship"] == 6
    assert player["icons"]["color1"] == 0


def test_synced_complete_wire_icons_skip_network(monkeypatch):
    full_icons = {
        form.key: idx + 1 for idx, form in enumerate(b50.FORMS)
    }
    full_icons.update(color=19, color2=12, color3=51, glow=True)
    header = {
        "username": "yeshengxiaozu",
        "account_id": 123,
        "stats": {"stars": 100, "moons": 20, "demons": 5},
        "icons": full_icons,
    }

    def fail_fetch(*args, **kwargs):
        raise AssertionError("Should not query online profile when wire icons are complete")

    monkeypatch.setattr(b50.gdapi, "get_user_by_name", fail_fetch)
    monkeypatch.setattr(b50.gdapi, "get_user_info", fail_fetch)
    player = b50.supplement(header)
    assert player["icons"]["color1"] == 19
    assert player["icons"]["color2"] == 12
    assert player["icons"]["glowColor"] == 51
    assert player["icons"]["glow"] is True


def test_b50_dynamic_height_scales_with_rows():
    from xiaozu_bot.plugins.gdaccount.render import b50_render

    full_old = [
        b50.Entry(100 + i, f"Old {i}", "Easy", None, 2.0) for i in range(35)
    ]
    full_new = [
        b50.Entry(b50.FIRST_22 + i, f"New {i}", "Medium", None, 6.0) for i in range(15)
    ]
    player = {"username": "Demo", "stats": {"stars": 100, "moons": 20, "demons": 50}, "icons": {}}

    sparse_jpg = b50_render.render(full_old[:3], [], 0, {}, player)
    full_jpg = b50_render.render(full_old, full_new, 1, {}, player)
    assert sparse_jpg.startswith(b"\xff\xd8\xff")
    assert full_jpg.startswith(b"\xff\xd8\xff")
    with Image.open(BytesIO(sparse_jpg)) as sparse_img, Image.open(BytesIO(full_jpg)) as full_img:
        assert sparse_img.width == 1600 and full_img.width == 1600
        assert sparse_img.height == b50_render.compute_height(3, 0)
        assert full_img.height == b50_render.compute_height(35, 15)
        assert sparse_img.height < full_img.height
