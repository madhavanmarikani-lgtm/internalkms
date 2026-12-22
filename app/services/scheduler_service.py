import atexit
import os
from zoneinfo import ZoneInfo
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

_scheduler = None
_shutdown_registered = False


def _shutdown_scheduler():
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass


def init_scheduler(app):
    """
    Starts the APScheduler BackgroundScheduler to send daily expiry reminders
    every day at 10:30 AM IST (Asia/Kolkata).
    Guarded against Flask's debug reloader double-start.
    """
    global _scheduler, _shutdown_registered
    if app.config.get('TESTING'):
        return None

    # Prevent duplicate scheduler when Flask debug reloader spawns parent + child processes
    if app.debug and os.environ.get('WERKZEUG_RUN_MAIN') != 'true':
        return None

    if _scheduler is not None and _scheduler.running:
        return _scheduler

    def _daily_job():
        with app.app_context():
            from app.services.expiry_service import send_daily_expiry_reminders
            send_daily_expiry_reminders()

    def _langfuse_sync_job():
        with app.app_context():
            from app.services.langfuse_metrics_service import sync_all_langfuse_keys
            sync_all_langfuse_keys()

    _scheduler = BackgroundScheduler(timezone=ZoneInfo('Asia/Kolkata'))
    _scheduler.add_job(
        func=_daily_job,
        trigger=CronTrigger(hour=10, minute=30, timezone=ZoneInfo('Asia/Kolkata')),
        id='daily_1030am_ist_expiry_reminder',
        replace_existing=True
    )
    _scheduler.add_job(
        func=_langfuse_sync_job,
        trigger=IntervalTrigger(minutes=10),
        id='hourly_langfuse_spend_sync',
        replace_existing=True
    )
    _scheduler.add_job(
        func=_langfuse_sync_job,
        trigger=CronTrigger(hour=23, minute=55, timezone=ZoneInfo('Asia/Kolkata')),
        id='daily_eod_langfuse_spend_snapshot',
        replace_existing=True
    )
    _scheduler.start()
    if not _shutdown_registered:
        atexit.register(_shutdown_scheduler)
        _shutdown_registered = True
    return _scheduler
