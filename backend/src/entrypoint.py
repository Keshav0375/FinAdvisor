from __future__ import annotations

import argparse
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path

import structlog
import uvicorn
from alembic import command
from alembic.config import Config
from pydantic import ValidationError

from src.config import Settings
from src.db.migration_guard import REFUSE_UNVERSIONED_ATTR, UnversionedSchemaError
from src.observability.logging import configure_logging

log = structlog.get_logger()

BACKEND_DIR = Path(__file__).resolve().parent.parent
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"

# Exit codes: argparse already uses 2 for a bad command line.
EXIT_OK = 0
EXIT_FAILED = 1

# Bind address inside a container; the platform decides what can reach the port.
API_HOST = "0.0.0.0"  # nosec B104


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m src.entrypoint")
    commands = parser.add_subparsers(dest="command", required=True, metavar="{api,jobs}")
    commands.add_parser("api", help="serve the HTTP API (API_WORKERS uvicorn processes)")
    jobs = commands.add_parser("jobs", help="run a one-off job")
    job_names = jobs.add_subparsers(dest="job", required=True, metavar="{migrate}")
    job_names.add_parser("migrate", help="apply database migrations up to head")
    return parser


def failure_fields(exc: Exception) -> dict[str, str | int | None]:
    """What a failed migration may log. No message and no statement: both can hold the SCRAM
    verifier of a role (a syntax error quotes the token near it)."""
    sqlstate = getattr(getattr(exc, "orig", exc), "sqlstate", None)  # `orig`: SQLAlchemy wraps
    frames = [
        (frame.f_globals["revision"], line)
        for frame, line in traceback.walk_tb(exc.__traceback__)
        if {"revision", "down_revision"} <= frame.f_globals.keys()
    ]
    # For a database error the line in upgrade() names the step; the deepest is a shared helper.
    revision, line = frames[0 if sqlstate else -1] if frames else (None, None)
    return {
        "error_type": type(exc).__name__,
        "sqlstate": sqlstate,
        "revision": revision,
        "line": line,
    }


def config_errors(exc: ValidationError) -> list[dict[str, str]]:
    """Field names and error types only: the error text can echo the rejected input value."""
    return [
        {"field": ".".join(str(part) for part in error["loc"]) or "settings", "type": error["type"]}
        for error in exc.errors(include_input=False, include_url=False, include_context=False)
    ]


def run_api(settings: Settings) -> int:
    uvicorn.run(
        "src.main:app",
        host=API_HOST,
        port=settings.port,
        workers=settings.api_workers,
        timeout_keep_alive=305,  # above the ALB idle timeout of 300 s
    )
    return EXIT_OK


def run_migrate(settings: Settings) -> int:
    config = Config(str(ALEMBIC_INI))
    config.attributes[REFUSE_UNVERSIONED_ATTR] = True
    try:
        command.upgrade(config, "head")
    except UnversionedSchemaError as exc:
        log.error("migrate_refused", reason=str(exc), database=settings.db_name)
        return EXIT_FAILED
    except Exception as exc:  # any failure must end the job non-zero without leaking a secret
        log.error(
            "migrate_failed",
            **failure_fields(exc),
            host=settings.db_host,
            port=settings.db_port,
            database=settings.db_name,
        )
        return EXIT_FAILED
    log.info("migrate_done", database=settings.db_name)
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(json_output=True)
    try:
        settings = Settings()
    except ValidationError as exc:
        log.error("config_invalid", errors=config_errors(exc))
        return EXIT_FAILED
    if args.command == "api":
        return run_api(settings)
    return run_migrate(settings)


if __name__ == "__main__":
    sys.exit(main())
