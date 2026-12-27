from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from xiaozu_bot.utils.env import load_env

if TYPE_CHECKING:
    import pytest


def test_loads_values_from_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("GOOGLE_SHEETS_API_KEY=from-file\n", encoding="utf-8")
    monkeypatch.delenv("GOOGLE_SHEETS_API_KEY", raising=False)

    load_env(env)

    assert os.environ["GOOGLE_SHEETS_API_KEY"] == "from-file"


def test_existing_environment_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit export must override the file, including an empty value."""
    env = tmp_path / ".env"
    env.write_text("GOOGLE_SHEETS_API_KEY=from-file\n", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_SHEETS_API_KEY", "from-shell")

    load_env(env)

    assert os.environ["GOOGLE_SHEETS_API_KEY"] == "from-shell"


def test_missing_file_is_not_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GOOGLE_SHEETS_API_KEY", raising=False)

    load_env(tmp_path / "nope.env")

    assert "GOOGLE_SHEETS_API_KEY" not in os.environ


def test_comments_and_malformed_lines_are_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n\nNO_EQUALS\n=missing-key\nexport GDDL_API_KEY=exported\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("GDDL_API_KEY", raising=False)

    load_env(env)

    assert os.environ["GDDL_API_KEY"] == "exported"
    assert "NO_EQUALS" not in os.environ
    assert "" not in os.environ


def test_quoted_values_are_unwrapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("QQ_BOTS=''\nNAME=\"quoted\"\n", encoding="utf-8")
    monkeypatch.delenv("QQ_BOTS", raising=False)
    monkeypatch.delenv("NAME", raising=False)

    load_env(env)

    assert os.environ["QQ_BOTS"] == ""
    assert os.environ["NAME"] == "quoted"


def test_only_selected_keys_are_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NoneBot settings must stay out of os.environ; only plugin keys go there."""
    env = tmp_path / ".env"
    env.write_text(
        "GOOGLE_SHEETS_API_KEY=from-file\nQQ_BOTS=''\n", encoding="utf-8"
    )
    monkeypatch.delenv("GOOGLE_SHEETS_API_KEY", raising=False)
    monkeypatch.delenv("QQ_BOTS", raising=False)

    load_env(env, keys=("GOOGLE_SHEETS_API_KEY",))

    assert os.environ["GOOGLE_SHEETS_API_KEY"] == "from-file"
    assert "QQ_BOTS" not in os.environ


def test_plugin_env_keys_exports_gdapi_name_search_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GDAPI_NAME_SEARCH_ENABLED is exported when loading plugin env keys."""
    from xiaozu_bot.utils.env import PLUGIN_ENV_KEYS

    env = tmp_path / ".env"
    env.write_text("GDAPI_NAME_SEARCH_ENABLED=true\n", encoding="utf-8")
    monkeypatch.delenv("GDAPI_NAME_SEARCH_ENABLED", raising=False)

    load_env(env, keys=PLUGIN_ENV_KEYS)

    assert os.environ["GDAPI_NAME_SEARCH_ENABLED"] == "true"
