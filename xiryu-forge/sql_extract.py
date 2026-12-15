"""SQL migration extractor: lowers PostgreSQL & MySQL DDL/DML to `.sqlm` through the native forge.

Lowers real SQL migration scripts (`migrations/*.sql`, single `.sql` files, or `-` stdin)
plus an optional TOML/JSON releases & baseline-schema manifest into the `sql_migration`
(`.sqlm`) DSFL. The extractor itself is `xiryu-forge-rs/src/sql_extract/` (fail-closed);
this module keeps only the public constants, the error class and the forge wrapper.
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from runner import XiryuError


class SqlExtractError(XiryuError):
    """SQL migration extraction error (fail-closed -> CLI exit 2)."""


SUPPORTED_DIALECTS: tuple[str, ...] = ("postgres", "mysql")

SUPPORTED_POLICIES: tuple[str, ...] = (
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
)

MAX_HORIZON = 32


def extract_sql_migration(
    inputs: Sequence[Path | str] | Path | str,
    *,
    dialect: str | None = None,
    releases_path: Path | str | None = None,
    allow_rollback: bool = False,
    horizon: int | None = None,
    checks: Sequence[str] | str | None = None,
) -> str:
    """Lower SQL migration file(s)/directory/stdin (+ optional releases manifest) to `.sqlm`."""
    import rust_bridge

    return rust_bridge.sql_extract_rust(
        inputs,
        dialect=dialect,
        releases_path=releases_path,
        allow_rollback=allow_rollback,
        horizon=horizon,
        checks=checks,
        forge_bin_path=rust_bridge.active_forge_bin(),
    )
