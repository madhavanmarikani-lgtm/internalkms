import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy import func

from app.extensions import db
from app.models import APIKeyMetadata, LangfuseUsageHistory, ProviderCredit

logger = logging.getLogger(__name__)
IST = ZoneInfo('Asia/Kolkata')


def _today_ist():
    return datetime.now(timezone.utc).astimezone(IST).date()


def calculate_provider_runway(credit_row, today=None):
    """Compute remaining balance, 7-day daily burn rate, estimated runway days, and health status."""
    if today is None:
        today = _today_ist()

    provider_name = credit_row.provider_name
    as_of_date = credit_row.as_of_date

    # Total spend recorded for this provider from as_of_date onwards
    spend_since_as_of = (
        db.session.query(func.coalesce(func.sum(LangfuseUsageHistory.spend), 0.0))
        .join(APIKeyMetadata, LangfuseUsageHistory.key_id == APIKeyMetadata.id)
        .filter(
            APIKeyMetadata.status != 'Revoked',
            APIKeyMetadata.provider == provider_name,
            LangfuseUsageHistory.usage_date >= as_of_date,
        )
        .scalar()
    )
    spend_since_as_of = float(spend_since_as_of or 0.0)

    initial_credit = float(credit_row.credit_amount_usd or 0.0)
    base_balance = (
        float(credit_row.current_balance_usd)
        if credit_row.current_balance_usd is not None
        else initial_credit
    )
    raw_remaining = base_balance - spend_since_as_of
    remaining_usd = max(0.0, raw_remaining)
    if initial_credit > 0:
        remaining_pct = min(100.0, max(0.0, round((remaining_usd / initial_credit) * 100.0, 1)))
        used_pct = round(100.0 - remaining_pct, 1)
    else:
        remaining_pct = 0.0
        used_pct = 100.0

    # 7-day rolling burn rate (today - 6 days .. today)
    burn_start = today - timedelta(days=6)
    recent_7d_spend = (
        db.session.query(func.coalesce(func.sum(LangfuseUsageHistory.spend), 0.0))
        .join(APIKeyMetadata, LangfuseUsageHistory.key_id == APIKeyMetadata.id)
        .filter(
            APIKeyMetadata.status != 'Revoked',
            APIKeyMetadata.provider == provider_name,
            LangfuseUsageHistory.usage_date >= burn_start,
            LangfuseUsageHistory.usage_date <= today,
        )
        .scalar()
    )
    recent_7d_spend = float(recent_7d_spend or 0.0)
    burn_window = '7d'
    avg_daily_burn = recent_7d_spend / 7.0

    # Fallback to 30-day active window average if last 7 days had $0 spend
    if avg_daily_burn <= 0.0:
        start_30d = today - timedelta(days=29)
        row_30d = (
            db.session.query(
                func.coalesce(func.sum(LangfuseUsageHistory.spend), 0.0),
                func.min(LangfuseUsageHistory.usage_date),
            )
            .join(APIKeyMetadata, LangfuseUsageHistory.key_id == APIKeyMetadata.id)
            .filter(
                APIKeyMetadata.status != 'Revoked',
                APIKeyMetadata.provider == provider_name,
                LangfuseUsageHistory.usage_date >= start_30d,
                LangfuseUsageHistory.usage_date <= today,
                LangfuseUsageHistory.spend > 0,
            )
            .first()
        )
        spend_30d = float((row_30d[0] if row_30d else 0.0) or 0.0)
        first_30d_date = row_30d[1] if row_30d else None
        if spend_30d > 0.0 and first_30d_date is not None:
            active_span_days = max(1, (today - first_30d_date).days + 1)
            avg_daily_burn = spend_30d / float(active_span_days)
            burn_window = f'{active_span_days}d'

    if remaining_usd <= 0.0:
        runway_days = 0
    elif avg_daily_burn > 0.0:
        runway_days = int(remaining_usd / avg_daily_burn)
    else:
        runway_days = None  # No recent spend to project burn rate

    low_bal = float(credit_row.low_balance_threshold_usd or 0.0)
    low_days = int(credit_row.low_days_threshold or 0)

    if remaining_usd <= 0.0:
        status = 'Exhausted'
    elif (low_bal > 0 and remaining_usd <= low_bal) or (runway_days is not None and runway_days <= 3):
        status = 'Critical'
    elif runway_days is not None and low_days > 0 and runway_days <= low_days:
        status = 'Low'
    else:
        status = 'Healthy'

    return {
        'id': credit_row.id,
        'provider_name': provider_name,
        'credit_amount_usd': initial_credit,
        'current_balance_usd': base_balance,
        'as_of_date': as_of_date,
        'spend_since_as_of': spend_since_as_of,
        'remaining_usd': remaining_usd,
        'remaining_pct': remaining_pct,
        'used_pct': used_pct,
        'avg_daily_burn': avg_daily_burn,
        'burn_window': burn_window,
        'runway_days': runway_days,
        'low_balance_threshold_usd': low_bal,
        'low_days_threshold': low_days,
        'status': status,
        'notes': credit_row.notes or '',
        'updated_at': credit_row.updated_at,
    }


def get_all_provider_runways(today=None):
    """Return a dict mapping provider_name -> runway summary dict for all tracked providers."""
    credits = ProviderCredit.query.all()
    return {c.provider_name: calculate_provider_runway(c, today=today) for c in credits}


def check_and_send_low_credit_alerts(cooldown_hours=24, today=None):
    """Check all tracked providers and send an email alert for any Critical/Exhausted/Low runway."""
    from app.services.email_service import send_provider_credit_alert_email

    now_utc = datetime.now(timezone.utc)
    credits = ProviderCredit.query.all()
    alerts_sent = 0

    for credit_row in credits:
        info = calculate_provider_runway(credit_row, today=today)
        if info['status'] not in ('Exhausted', 'Critical', 'Low'):
            continue

        if credit_row.last_alert_sent_at:
            last_sent = credit_row.last_alert_sent_at
            if last_sent.tzinfo is None:
                last_sent = last_sent.replace(tzinfo=timezone.utc)
            if (now_utc - last_sent) < timedelta(hours=cooldown_hours):
                continue

        ok, msg = send_provider_credit_alert_email(info)
        if ok:
            credit_row.last_alert_sent_at = now_utc
            db.session.commit()
            alerts_sent += 1
            logger.info(f"Sent provider credit alert for {credit_row.provider_name}: status={info['status']}")
        else:
            logger.warning(f"Failed to send provider credit alert for {credit_row.provider_name}: {msg}")

    return alerts_sent
