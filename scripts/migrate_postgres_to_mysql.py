"""
One-time migration script: Copy all tables from Render PostgreSQL to MySQL.

Usage:
    python scripts/migrate_postgres_to_mysql.py \
        --source "postgresql+psycopg2://..." \
        --target "mysql+pymysql://user:pass@localhost:3306/internalkms"

Notes:
- Target MySQL database must already exist (e.g. CREATE DATABASE internalkms CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;).
- Tables are created automatically on target via SQLAlchemy metadata before copying rows.
- Exact primary keys, foreign keys, timestamps, and encrypted strings are preserved.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from sqlalchemy import create_engine, text
from app import create_app
from app.extensions import db


def _normalize_url(url: str) -> str:
    u = (url or '').strip()
    if u.startswith('postgres://'):
        return u.replace('postgres://', 'postgresql+psycopg2://', 1)
    if u.startswith('postgresql://'):
        return u.replace('postgresql://', 'postgresql+psycopg2://', 1)
    if u.startswith('mysql://'):
        return u.replace('mysql://', 'mysql+pymysql://', 1)
    return u


def migrate(source_url: str, target_url: str):
    src_url = _normalize_url(source_url)
    dst_url = _normalize_url(target_url)

    app = create_app('testing')
    src_engine = create_engine(src_url)
    dst_engine = create_engine(dst_url)

    with app.app_context():
        # Create all tables in target MySQL
        db.metadata.create_all(bind=dst_engine)

        # Copy tables in foreign-key dependency order
        ordered_tables = db.metadata.sorted_tables

        with src_engine.connect() as src_conn, dst_engine.begin() as dst_conn:
            if dst_engine.dialect.name == 'mysql':
                dst_conn.execute(text('SET FOREIGN_KEY_CHECKS = 0'))

            try:
                for table in ordered_tables:
                    rows = src_conn.execute(table.select()).mappings().all()
                    if not rows:
                        print(f"[SKIP] {table.name}: 0 rows")
                        continue

                    dst_conn.execute(table.delete())
                    payload = [dict(r) for r in rows]
                    dst_conn.execute(table.insert(), payload)
                    print(f"[OK]   {table.name}: {len(payload)} rows copied")
            finally:
                if dst_engine.dialect.name == 'mysql':
                    dst_conn.execute(text('SET FOREIGN_KEY_CHECKS = 1'))

    print("\nMigration completed successfully!")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Migrate InternalKMS data from PostgreSQL to MySQL')
    parser.add_argument('--source', required=True, help='Source PostgreSQL URL (Render External Database URL)')
    parser.add_argument('--target', required=True, help='Target MySQL URL (mysql+pymysql://user:pass@host:3306/db)')
    args = parser.parse_args()
    migrate(args.source, args.target)
