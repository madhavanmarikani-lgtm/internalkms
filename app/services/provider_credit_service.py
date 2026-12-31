import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from sqlalchemy import func

from app.extensions import db
from app.models import APIKeyMetadata, LangfuseUsageHistory, ProviderCredit, SystemSetting

logger = logging.getLogger(__name__)
IST = ZoneInfo('Asia/Kolkata')
DEFAULT_USD_TO_INR = 85.0
FX_CACHE_HOURS = 6


def _today_ist():
    return datetime.now(timezone.utc).astimezone(IST).date()


def format_currency(amount, currency='USD'):
    val = float(amount or 0.0)
    sym = '₹' if (currency or 'USD').upper() == 'INR' else '$'
    if 0 < abs(val) < 0.01:
        return f"{sym}{val:.4f}"
    return f"{sym}{val:,.2f}"


def _fetch_live_usd_to_inr():
    """Fetch live USD -> INR rate from public exchange-rate APIs with short timeout."""
    endpoints = (
        ('https://open.er-api.com/v6/latest/USD', lambda d: d.get('rates', {}).get('INR')),
        ('https://api.frankfurter.app/latest?from=USD&to=INR', lambda d: d.get('rates', {}).get('INR')),
    )
    for url, extractor in endpoints:
        try:
            resp = requests.get(url, timeout=4)
            if resp.status_code == 200:
                rate = extractor(resp.json())
                if rate and float(rate) > 0:
                    return round(float(rate), 4)
        except Exception as exc:
            logger.debug(f"FX fetch failed for {url}: {exc}")
    return None


def get_usd_to_inr_rate(force_refresh=False):
    """Return cached live USD -> INR exchange rate, refreshing every FX_CACHE_HOURS."""
    cached_str = SystemSetting.get_value('usd_to_inr_rate', '')
    updated_str = SystemSetting.get_value('usd_to_inr_updated_at', '')

    cached_rate = None
    try:
        if cached_str:
            cached_rate = float(cached_str)
    except (TypeError, ValueError):
        cached_rate = None

    needs_refresh = force_refresh or cached_rate is None
    if not needs_refresh and updated_str:
        try:
            updated_dt = datetime.fromisoformat(updated_str)
            if updated_dt.tzinfo is None:
                updated_dt = updated_dt.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - updated_dt) >= timedelta(hours=FX_CACHE_HOURS):
                needs_refresh = True
        except ValueError:
            needs_refresh = True
    elif not updated_str:
        needs_refresh = True

    if needs_refresh:
        live_rate = _fetch_live_usd_to_inr()
        if live_rate:
            SystemSetting.set_value('usd_to_inr_rate', str(live_rate))
            SystemSetting.set_value('usd_to_inr_updated_at', datetime.now(timezone.utc).isoformat())
            return live_rate

    return cached_rate if (cached_rate and cached_rate > 0) else DEFAULT_USD_TO_INR


def calculate_provider_runway(credit_row, today=None, live_usd_to_inr=None):
    """Compute remaining balance, daily burn rate, runway days, and status for a billing account."""
    if today is None:
        today = _today_ist()

    provider_name = credit_row.provider_name
    as_of_date = credit_row.as_of_date
    currency = (credit_row.currency or 'USD').upper()
    currency_symbol = '₹' if currency == 'INR' else '$'

    if currency == 'INR':
        if credit_row.usd_to_inr_rate and float(credit_row.usd_to_inr_rate) > 0:
            fx_rate = float(credit_row.usd_to_inr_rate)
        else:
            fx_rate = float(live_usd_to_inr or get_usd_to_inr_rate())
    else:
        fx_rate = 1.0

    mapped_apps = [m.application for m in credit_row.application_mappings if m.application is not None]
    mapped_app_ids = [a.id for a in mapped_apps]
    mapped_app_names = sorted([a.name for a in mapped_apps])

    base_filters = [
        APIKeyMetadata.status != 'Revoked',
        APIKeyMetadata.provider == provider_name,
    ]
    if mapped_app_ids:
        base_filters.append(APIKeyMetadata.application_id.in_(mapped_app_ids))

    # Total USD spend recorded for this account from as_of_date onwards
    spend_since_as_of_usd = (
        db.session.query(func.coalesce(func.sum(LangfuseUsageHistory.spend), 0.0))
        .join(APIKeyMetadata, LangfuseUsageHistory.key_id == APIKeyMetadata.id)
        .filter(*base_filters, LangfuseUsageHistory.usage_date >= as_of_date)
        .scalar()
    )
    spend_since_as_of = float(spend_since_as_of_usd or 0.0) * fx_rate

    base_balance = float(
        credit_row.current_balance_usd
        if credit_row.current_balance_usd is not None
        else (credit_row.credit_amount_usd or 0.0)
    )
    remaining_balance = max(0.0, base_balance - spend_since_as_of)

    # 7-day rolling burn rate (today - 6 days .. today)
    burn_start = today - timedelta(days=6)
    recent_7d_spend_usd = (
        db.session.query(func.coalesce(func.sum(LangfuseUsageHistory.spend), 0.0))
        .join(APIKeyMetadata, LangfuseUsageHistory.key_id == APIKeyMetadata.id)
        .filter(
            *base_filters,
            LangfuseUsageHistory.usage_date >= burn_start,
            LangfuseUsageHistory.usage_date <= today,
        )
        .scalar()
    )
    recent_7d_spend = float(recent_7d_spend_usd or 0.0) * fx_rate
    burn_window = '7d'
    avg_daily_burn = recent_7d_spend / 7.0

    # Fallback to 30-day active window average if last 7 days had 0 spend
    if avg_daily_burn <= 0.0:
        start_30d = today - timedelta(days=29)
        row_30d = (
            db.session.query(
                func.coalesce(func.sum(LangfuseUsageHistory.spend), 0.0),
                func.min(LangfuseUsageHistory.usage_date),
            )
            .join(APIKeyMetadata, LangfuseUsageHistory.key_id == APIKeyMetadata.id)
            .filter(
                *base_filters,
                LangfuseUsageHistory.usage_date >= start_30d,
                LangfuseUsageHistory.usage_date <= today,
                LangfuseUsageHistory.spend > 0,
            )
            .first()
        )
        spend_30d = float((row_30d[0] if row_30d else 0.0) or 0.0) * fx_rate
        first_30d_date = row_30d[1] if row_30d else None
        if spend_30d > 0.0 and first_30d_date is not None:
            active_span_days = max(1, (today - first_30d_date).days + 1)
            avg_daily_burn = spend_30d / float(active_span_days)
            burn_window = f'{active_span_days}d'

    if remaining_balance <= 0.0:
        runway_days = 0
    elif avg_daily_burn > 0.0:
        runway_days = int(remaining_balance / avg_daily_burn)
    else:
        runway_days = None

    low_bal = float(credit_row.low_balance_threshold_usd or 0.0)
    low_days = int(credit_row.low_days_threshold or 0)

    if remaining_balance <= 0.0:
        status = 'Exhausted'
    elif (low_bal > 0 and remaining_balance <= low_bal) or (runway_days is not None and runway_days <= 3):
        status = 'Critical'
    elif runway_days is not None and low_days > 0 and runway_days <= low_days:
        status = 'Low'
    else:
        status = 'Healthy'

    return {
        'id': credit_row.id,
        'provider_name': provider_name,
        'account_name': credit_row.account_name or 'Default Account',
        'currency': currency,
        'currency_symbol': currency_symbol,
        'fx_rate': fx_rate,
        'custom_fx_rate': credit_row.usd_to_inr_rate,
        'mapped_app_ids': mapped_app_ids,
        'mapped_app_names': mapped_app_names,
        'credit_amount_usd': base_balance,
        'current_balance_usd': base_balance,
        'as_of_date': as_of_date,
        'spend_since_as_of': spend_since_as_of,
        'remaining_usd': remaining_balance,
        'formatted_remaining': format_currency(remaining_balance, currency),
        'avg_daily_burn': avg_daily_burn,
        'formatted_burn': format_currency(avg_daily_burn, currency),
        'burn_window': burn_window,
        'runway_days': runway_days,
        'low_balance_threshold_usd': low_bal,
        'low_days_threshold': low_days,
        'status': status,
        'notes': credit_row.notes or '',
        'updated_at': credit_row.updated_at,
    }


def get_all_provider_runways(today=None, live_usd_to_inr=None):
    """Return a dict mapping provider_name -> list of runway summary dicts."""
    if live_usd_to_inr is None:
        live_usd_to_inr = get_usd_to_inr_rate()
    credits = ProviderCredit.query.order_by(ProviderCredit.id.asc()).all()
    grouped = {}
    for c in credits:
        grouped.setdefault(c.provider_name, []).append(
            calculate_provider_runway(c, today=today, live_usd_to_inr=live_usd_to_inr)
        )
    return grouped


def check_and_send_low_credit_alerts(cooldown_hours=24, today=None):
    """Check all tracked billing accounts and send an email alert for Critical/Exhausted/Low runway."""
    from app.services.email_service import send_provider_credit_alert_email

    now_utc = datetime.now(timezone.utc)
    live_rate = get_usd_to_inr_rate()
    credits = ProviderCredit.query.all()
    alerts_sent = 0

    for credit_row in credits:
        info = calculate_provider_runway(credit_row, today=today, live_usd_to_inr=live_rate)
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
            logger.info(
                f"Sent provider credit alert for {credit_row.provider_name} ({credit_row.account_name}): status={info['status']}"
            )
        else:
            logger.warning(
                f"Failed to send provider credit alert for {credit_row.provider_name} ({credit_row.account_name}): {msg}"
            )

    return alerts_sent
