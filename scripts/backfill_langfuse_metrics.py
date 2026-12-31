"""
Backfill historical Langfuse model, token, call, and latency metrics for the past N days.

Usage:
    python scripts/backfill_langfuse_metrics.py --days 30
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from app.services.langfuse_metrics_service import backfill_langfuse_history


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Backfill historical Langfuse model & token metrics')
    parser.add_argument('--days', type=int, default=30, help='Number of past days to backfill (default: 30)')
    args = parser.parse_args()

    app = create_app(os.getenv('FLASK_CONFIG', 'production'))
    with app.app_context():
        res = backfill_langfuse_history(days=args.days)
        print(f"Backfill complete: key-day records updated = {res['days_updated']}")
        if res['errors']:
            print("Errors:")
            for err in res['errors']:
                print(f"  - {err}")
