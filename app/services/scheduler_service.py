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


def get_sync_interval_hours(default=4) -> int:
    try:
        from app.models import SystemSetting
        val = int(SystemSetting.get_value('langfuse_sync_interval_hours', str(default)) or default)
        return max(1, min(24, val))
    except Exception:
        return default


def get_next_langfuse_sync_time():
    """Return the next scheduled Langfuse sync datetime (UTC), or None if scheduler is not active."""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        times = []
        for job_id in ('hourly_langfuse_spend_sync', 'daily_eod_langfuse_spend_snapshot'):
            job = _scheduler.get_job(job_id)
            if job is not None and job.next_run_time is not None:
                times.append(job.next_run_time)
        if times:
            return min(times)
    return None


def reschedule_langfuse_sync(hours: int):
    """Update the Langfuse auto-sync interval live if scheduler is running."""
    global _scheduler
    safe_hours = max(1, min(24, int(hours or 4)))
    if _scheduler is not None and _scheduler.running:
        job = _scheduler.get_job('hourly_langfuse_spend_sync')
        if job is not None:
            _scheduler.reschedule_job(
                'hourly_langfuse_spend_sync',
                trigger=IntervalTrigger(hours=safe_hours),
            )
    return safe_hours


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

    sync_hours = 4
    with app.app_context():
        sync_hours = get_sync_interval_hours(4)

    _scheduler = BackgroundScheduler(timezone=ZoneInfo('Asia/Kolkata'))
    _scheduler.add_job(
        func=_daily_job,
        trigger=CronTrigger(hour=10, minute=30, timezone=ZoneInfo('Asia/Kolkata')),
        id='daily_1030am_ist_expiry_reminder',
        replace_existing=True
    )
    _scheduler.add_job(
        func=_langfuse_sync_job,
        trigger=IntervalTrigger(hours=sync_hours),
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
