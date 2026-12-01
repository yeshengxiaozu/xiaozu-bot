"""Export .env values into os.environ without a third-party dependency.

NoneBot reads .env for its own configuration but does not export those values
to os.environ. Plugins read keys with os.getenv(), so the two views disagreed:
the key was in .env while the running bot saw an empty string.
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def load_env(path: str | Path | None = None) -> None:
    """Set KEY=VALUE pairs from a dotenv file, never overwriting existing ones.

    Blank lines, comments and malformed entries are ignored. Values may be
    quoted. A missing file is normal: values can come from the real
    environment instead.
    """
    env_path = Path(path) if path is not None else REPO_ROOT / ".env"
    if not env_path.is_file():
        return

    with env_path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            if not key or not (key[0].isalpha() or key[0] == "_"):
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            os.environ.setdefault(key, value)
