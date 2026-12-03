"""Re-match stored official injury rows to the players table.

Run from the repository root, the same way as the cache ingest script::

    python -m backend.scripts.rematch_injury_reports --dry-run
    python -m backend.scripts.rematch_injury_reports

That module path is the one command. It works in the repository root.
It does not import when the working directory is ``backend/``.

The catalog is loaded once. ``--dry-run`` prints one line per season
with counts by ``match_method`` and writes nothing. A second run without
``--dry-run`` changes nothing. The only injury columns written are
``bdl_player_id`` and ``match_method``. A stored player id is kept when
this pass would clear it, and the season line then includes ``kept=N``.
A row whose method is ``held`` stays held. The printout is counts, not
names. The database URL is never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from urllib.parse import urlsplit

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.dsn import redact_secrets  # noqa: E402


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.rematch_injury_reports",
        description=(
            "Re-match stored injury-report rows. "
            "Run from the repository root."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print per-season counts by match_method; write nothing",
    )
    return parser


async def _run(*, dry_run: bool) -> int:
    import asyncpg

    from app.services.injury_report_match import (
        catalog_from_database,
        format_rematch_counts,
        rematch_injury_rows,
    )
    from app.settings import settings

    dsn = settings.database_url
    try:
        conn = await asyncpg.connect(dsn, timeout=10)
    except Exception as exc:
        password = urlsplit(dsn).password or ""
        print(redact_secrets(str(exc), (password,)), file=sys.stderr)
        return 1
    try:
        catalog = await catalog_from_database(conn, "nba")
        report = await rematch_injury_rows(
            conn, league="nba", catalog=catalog, dry_run=dry_run
        )
    finally:
        await conn.close()
    print(f"dry_run={str(dry_run).lower()} updated={report.updated}")
    print(format_rematch_counts(report.counts, report.kept))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse ``argv`` and re-match stored rows. Returns a process exit code.

    0 means the pass finished. 1 means the database connection failed.
    ``--dry-run`` returns 0 and does not update.
    """
    args = _parser().parse_args(argv)
    return asyncio.run(_run(dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
