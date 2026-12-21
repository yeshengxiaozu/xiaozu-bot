"""Updater job for the complete GDDL local snapshot."""

from ...api import gddl_store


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
