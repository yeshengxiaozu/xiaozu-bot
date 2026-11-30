"""Updater job for the complete GDDL local snapshot."""

try:
    from ...api import gddl_store
except ImportError:  # standalone scripts/run_updater.py mode
    import sys
    from importlib import import_module
    from pathlib import Path

    api_dir = Path(__file__).resolve().parents[2] / "api"
    for import_dir in (api_dir.parent, api_dir):
        if str(import_dir) not in sys.path:
            sys.path.insert(0, str(import_dir))
    gddl_store = import_module("gddl_store")


def fetch() -> None:
    """Refresh the published GDDL snapshot (data/gddl_levels.json).

    The snapshot is written straight to data/ instead of data/.staging/:
    the main pipeline publishes about 15 minutes before this ~20 minute scan
    finishes, and nothing publishes afterwards, so a staged file would simply
    be deleted by the next run's clear_staging(). GDDL is one independent
    snapshot that already merges old rows for failed pages, so it does not
    need the batch-publish protocol. Reloading the indexes here keeps search
    in step with the file that was just written.
    """
    if not gddl_store.refresh():
        raise RuntimeError("GDDL snapshot refresh failed")
