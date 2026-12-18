"""Shared start-up for the office scripts in ``scripts/``.

Every script works on the local test database unless it is given ``--live``,
and says which database it is using before it does anything. The live one is
only reached deliberately, with the production settings, so a script run to try
something out at a desk cannot write into real timesheets.
"""

from __future__ import annotations

import argparse

from flask import Flask

LIVE_HELP = (
    "Use the LIVE database, with the production settings from .env (real "
    "SECRET_KEY and KIOSK_TOKEN, and PAYROLL_KEY, required). Without it the "
    "local test database is used."
)


def add_live_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--live", action="store_true", help=LIVE_HELP)


def config_name(live: bool) -> str:
    return "production" if live else "development"


def script_app(live: bool) -> Flask:
    """Build the app for a script and print which database it will touch."""
    from . import create_app
    from .config import describe_database

    app = create_app(config_name(live))
    label = describe_database(app.config["SQLALCHEMY_DATABASE_URI"])
    if live:
        print(f"LIVE: using the {label}.")
    else:
        print(f"Using the {label}. Add --live to use the live database.")
    return app
