"""Create the database and a starting Guru and Fellow.

    python scripts/seed.py                       # generates passwords and prints them
    python scripts/seed.py --guru-pass ... --fellow-pass ...

Safe to re-run: existing usernames are left alone rather than overwritten.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import sqlite3
import sys
from pathlib import Path

# The app package lives under src/ so that the Cloudflare bundler,
# which only ships files beneath the entry point, picks it up.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app import config  # noqa: E402

config.load_env()

from app import auth, db  # noqa: E402


async def ensure_user(username: str, password: str, role: str) -> str:
    existing = await db.get_user_by_username(username)
    if existing is not None:
        return f"  {username:10} {role:7} already exists - left untouched"
    try:
        await db.create_user(username, auth.hash_password(password), role)
    except sqlite3.IntegrityError:
        return f"  {username:10} {role:7} already exists - left untouched"
    return f"  {username:10} {role:7} created with password: {password}"


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guru", default="guru")
    parser.add_argument("--fellow", default="fellow")
    parser.add_argument("--guru-pass", default=None)
    parser.add_argument("--fellow-pass", default=None)
    args = parser.parse_args()

    await db.init_db()
    print(f"Database ready at {db.db_path()}")

    guru_pass = args.guru_pass or secrets.token_urlsafe(12)
    fellow_pass = args.fellow_pass or secrets.token_urlsafe(12)

    print(await ensure_user(args.guru, guru_pass, "guru"))
    print(await ensure_user(args.fellow, fellow_pass, "fellow"))
    print("\nWrite these down now - passwords are stored only as scrypt hashes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
