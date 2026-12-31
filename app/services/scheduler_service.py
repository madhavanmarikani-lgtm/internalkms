import atexit
import logging
import os
import sys
from zoneinfo import ZoneInfo
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

logger = logging.getLogger('internalapikms.scheduler')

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
    """Return the next scheduled Langfuse sync datetime (IST-aligned CronTrigger)."""
    global _scheduler
    from datetime import datetime
    ist_tz = ZoneInfo('Asia/Kolkata')
    ist_now = datetime.now(ist_tz)

    job_triggers = {
        'hourly_langfuse_spend_sync': _build_langfuse_sync_trigger(get_sync_interval_hours(4)),
        'daily_eod_langfuse_spend_snapshot': CronTrigger(hour=23, minute=55, timezone=ist_tz),
    }

    candidates = []
    for job_id, trigger in job_triggers.items():
        next_dt = None
        if _scheduler is not None and _scheduler.running:
            job = _scheduler.get_job(job_id)
            if job is not None and job.next_run_time is not None:
                nrt = job.next_run_time if job.next_run_time.tzinfo else job.next_run_time.replace(tzinfo=ist_tz)
                if nrt.astimezone(ist_tz) > ist_now:
                    next_dt = nrt
        if next_dt is None:
            next_dt = trigger.get_next_fire_time(None, ist_now)
        if next_dt is not None:
            candidates.append(next_dt)

    return min(candidates) if candidates else None


def _build_langfuse_sync_trigger(hours: int):
    """Build a fixed IST clock-aligned CronTrigger so Render restarts never shift sync times."""
    safe_hours = max(1, min(24, int(hours or 4)))
    hour_expr = '0' if safe_hours >= 24 else f'*/{safe_hours}'
    return CronTrigger(hour=hour_expr, minute=0, timezone=ZoneInfo('Asia/Kolkata'))


def reschedule_langfuse_sync(hours: int):
    """Update the Langfuse auto-sync interval live if scheduler is running."""
    global _scheduler
    safe_hours = max(1, min(24, int(hours or 4)))
    if _scheduler is not None and _scheduler.running:
        job = _scheduler.get_job('hourly_langfuse_spend_sync')
        if job is not None:
            _scheduler.reschedule_job(
                'hourly_langfuse_spend_sync',
                trigger=_build_langfuse_sync_trigger(safe_hours),
            )
            logger.info(f"Rescheduled Langfuse auto-sync interval to every {safe_hours} hour(s)")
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

    # Prevent duplicate scheduler ONLY when Flask's dev reloader spawns parent + child processes
    is_gunicorn = bool(sys.argv and 'gunicorn' in sys.argv[0].lower())
    if not is_gunicorn and app.debug and os.environ.get('WERKZEUG_RUN_MAIN') != 'true':
        return None

    if _scheduler is not None and _scheduler.running:
        return _scheduler

    def _daily_job():
        logger.info("Running scheduled job: daily_1030am_ist_expiry_reminder")
        try:
            with app.app_context():
                from app.services.expiry_service import send_daily_expiry_reminders
                sent = send_daily_expiry_reminders()
                logger.info(f"Completed daily_1030am_ist_expiry_reminder (emails_sent={sent})")
        except Exception:
            logger.exception("Error in daily_1030am_ist_expiry_reminder")

    def _langfuse_sync_job():
        logger.info("Running scheduled job: langfuse_spend_sync")
        try:
            with app.app_context():
                from app.services.langfuse_metrics_service import sync_all_langfuse_keys
                synced = sync_all_langfuse_keys()
                logger.info(f"Completed langfuse_spend_sync (keys_synced={synced})")
        except Exception:
            logger.exception("Error in langfuse_spend_sync")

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
        trigger=_build_langfuse_sync_trigger(sync_hours),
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
    jobs_info = ', '.join(f"{j.id}={j.next_run_time}" for j in _scheduler.get_jobs())
    logger.info(f"APScheduler started (sync_interval={sync_hours}h): {jobs_info}")
    if not _shutdown_registered:
        atexit.register(_shutdown_scheduler)
        _shutdown_registered = True
    return _scheduler
