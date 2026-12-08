"""
Update a key's created_at, last_rotated_at, expires_at, next_rotation_at,
rotation logs, and status/alerts based on a given creation date.

Usage:
    python scripts/update_key_dates.py --key-id 2 --date 2026-11-27
    python scripts/update_key_dates.py --name happierme --date 2026-11-27
    python scripts/update_key_dates.py --all --date 2026-11-27
"""
import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app
from app.extensions import db
from app.models import APIKeyMetadata, ExpiryAlert, KeyRotationLog
from app.services.audit_service import log_audit
from app.services.expiry_service import check_and_update_expiry_statuses


def update_key_dates(key: APIKeyMetadata, base_dt: datetime, interval_days: int | None = None):
    """Update creation, rotation, expiry dates, rotation logs, and alerts for a single key."""
    days = interval_days if interval_days is not None else (key.rotation_interval_days or 30)
    new_expiry = base_dt + timedelta(days=days)

    key.created_at = base_dt
    key.last_rotated_at = base_dt
    key.next_rotation_at = new_expiry
    key.expires_at = new_expiry
    key.rotation_interval_days = days
    key.updated_at = datetime.now(timezone.utc)

    if key.status != 'Revoked':
        key.status = 'Active'

    # Update associated rotation log timestamps to match the creation/rotation date
    for rot_log in key.rotations.all():
        rot_log.rotation_date = base_dt

    # Clear old unacknowledged expiry alerts so status scan recalculates cleanly
    ExpiryAlert.query.filter_by(key_id=key.id, is_acknowledged=False).delete()

    log_audit(
        action='KEY_DATES_UPDATED',
        resource_type='APIKey',
        resource_id=key.id,
        details=(
            f"Updated dates for '{key.name}' [{key.provider}]: "
            f"created_at & last_rotated_at={base_dt.strftime('%Y-%m-%d')}, "
            f"expires_at & next_rotation_at={new_expiry.strftime('%Y-%m-%d')} ({days}d)"
        ),
    )


def main():
    parser = argparse.ArgumentParser(description='Update API key creation, rotation, and expiry dates.')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--key-id', type=int, help='ID of the API key to update')
    group.add_argument('--name', type=str, help='Exact or partial name of the API key to update')
    group.add_argument('--all', action='store_true', help='Update all API keys in the database')
    parser.add_argument('--date', type=str, default='2026-11-27', help='Creation/rotation date (YYYY-MM-DD)')
    parser.add_argument('--days', type=int, default=None, help='Override expiry/rotation interval days (default: key interval or 30)')
    args = parser.parse_args()

    try:
        base_dt = datetime.strptime(args.date, '%Y-%m-%d').replace(tzinfo=timezone.utc)
    except ValueError:
        print(f"Invalid --date '{args.date}'. Expected format: YYYY-MM-DD")
        sys.exit(1)

    app = create_app('production')
    with app.app_context():
        print(f"Connected DB dialect: {db.engine.dialect.name}")
        if args.key_id is not None:
            key = db.session.get(APIKeyMetadata, args.key_id)
            keys = [key] if key else []
        elif args.name:
            keys = APIKeyMetadata.query.filter(APIKeyMetadata.name.ilike(f"%{args.name}%")).all()
        else:
            keys = APIKeyMetadata.query.all()

        if not keys:
            print('No matching API keys found.')
            sys.exit(1)

        for key in keys:
            update_key_dates(key, base_dt, args.days)

        db.session.commit()
        scan_result = check_and_update_expiry_statuses(send_email=False)

        print(f"Updated {len(keys)} key(s):")
        for key in keys:
            print(
                f"  - #{key.id} {key.name} [{key.provider}]: "
                f"created={key.created_at.strftime('%Y-%m-%d')}, "
                f"last_rotated={key.last_rotated_at.strftime('%Y-%m-%d')}, "
                f"expires={key.expires_at.strftime('%Y-%m-%d')}, "
                f"status={key.status}"
            )
        print(f"Expiry scan: {scan_result}")


if __name__ == '__main__':
    main()
