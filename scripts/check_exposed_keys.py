#!/usr/bin/env python3
"""Check tracked text for common key literals without printing their values."""

import re
import subprocess
from pathlib import Path

PATTERNS = (
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    (
        "GDDL key literal",
        re.compile(r"(?i)\b(?:apikey|gddl_api_key)\s*[=:]\s*['\"]([a-f0-9]{64})['\"]"),
    ),
)


def main() -> int:
    paths = subprocess.check_output(["git", "ls-files", "-z"]).split(b"\0")
    found = False
    for raw in paths:
        if not raw:
            continue
        path = Path(raw.decode("utf-8"))
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeError, OSError):
            continue
        for label, pattern in PATTERNS:
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                print(f"{path}:{line}: possible {label}; value redacted")
                found = True
    return int(found)


if __name__ == "__main__":
    raise SystemExit(main())
