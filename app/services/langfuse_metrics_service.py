import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

def format_usd(value) -> str:
    """Format a USD float accurately without rounding away significant decimals (min 2 decimal places)."""
    if value is None:
        return '—'
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{num:.10f}".rstrip('0')
    if '.' in text:
        int_part, dec_part = text.split('.', 1)
        if len(dec_part) < 2:
            dec_part = dec_part.ljust(2, '0')
        return f"${int_part}.{dec_part}"
    return f"${text}.00"

WINDOW_LABELS = {
    '1d': 'Daily (1d)',
    '7d': 'Weekly (7d)',
    '30d': 'Monthly (30d)',
}


PROVIDER_MODEL_PREFIXES = {
    'openai': ('gpt-', 'o1', 'o3', 'o4', 'text-embedding-', 'omni-moderation', 'whisper', 'tts-', 'dall-e'),
    'google': ('gemini-', 'gemma-', 'veo-', 'lyria-', 'deep-research'),
    'claude': ('claude-',),
    'kling': ('kling-',),
    'seedance': ('seedance-', 'dreamina-'),
    'fal ai': ('fal-', 'flux'),
}


def _model_matches_key(model_name: str, provider: str = '', allowed_models: str = '') -> bool:
    """Return True if a Langfuse observation's model name belongs to this key's provider or allowed_models."""
    m = (model_name or '').strip().lower()
    if not m:
        return False

    if allowed_models and allowed_models.strip().lower() != 'all':
        allowed = [item.strip().lower() for item in allowed_models.split(',') if item.strip()]
        if any(m == a or m.startswith(a) or a.startswith(m) for a in allowed):
            return True

    prefixes = PROVIDER_MODEL_PREFIXES.get((provider or '').strip().lower(), ())
    return any(m.startswith(p) for p in prefixes)


def fetch_langfuse_spend(
    public_key: str,
    secret_key: str,
    host: str = 'https://cloud.langfuse.com',
    window: str = '1d',
    provider: str = '',
    allowed_models: str = '',
    include_unmatched: bool = True,
):
    """Fetch total observation cost ($) from Langfuse Public Metrics API v2, optionally filtered by provider/models."""
    if not public_key or not secret_key:
        return False, 'Langfuse Public Key and Secret Key are required.'

    base = (host or 'https://cloud.langfuse.com').strip().rstrip('/')
    now = datetime.now(timezone.utc)
    if window == '1d':
        # Reset daily spend at midnight IST so Daily (1d) reflects today's usage cleanly
        ist_now = now.astimezone(ZoneInfo('Asia/Kolkata'))
        start = ist_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    else:
        days = WINDOW_DAYS.get(window, 1)
        start = now - timedelta(days=days)

    filter_by_model = bool(provider or (allowed_models and allowed_models.strip().lower() != 'all'))
    query_obj = {
        'view': 'observations',
        'metrics': [{'measure': 'totalCost', 'aggregation': 'sum'}],
        'fromTimestamp': start.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'toTimestamp': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    if filter_by_model:
        query_obj['dimensions'] = [{'field': 'providedModelName'}]

    url = f"{base}/api/public/v2/metrics?query={urllib.parse.quote(json.dumps(query_obj))}"

    creds = base64.b64encode(f"{public_key}:{secret_key}".encode('utf-8')).decode('ascii')
    req = urllib.request.Request(
        url,
        headers={
            'Authorization': f'Basic {creds}',
            'Accept': 'application/json',
        },
        method='GET',
    )

    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='ignore')
        return False, f'Langfuse API error ({exc.code}): {body[:180]}'
    except Exception as exc:
        return False, f'Langfuse connection failed: {exc}'

    total_cost = 0.0
    rows = payload.get('data') if isinstance(payload, dict) else []
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            model_name = row.get('providedModelName') or row.get('model') or ''
            if filter_by_model:
                if model_name:
                    if not _model_matches_key(model_name, provider, allowed_models):
                        continue
                elif not include_unmatched:
                    continue
            val = row.get('sum_totalCost') or row.get('totalCost_sum') or row.get('totalCost') or 0
            try:
                total_cost += float(val)
            except (TypeError, ValueError):
                pass

    return True, {'total_cost': float(total_cost), 'window': window}


def compute_severity(key_obj, spend: float) -> str:
    """Compute OK / WARNING / ALERT severity from a key's configured limits."""
    if key_obj.langfuse_alert_limit is not None and spend >= key_obj.langfuse_alert_limit:
        return 'ALERT'
    if key_obj.langfuse_warning_limit is not None and spend >= key_obj.langfuse_warning_limit:
        return 'WARNING'
    return 'OK'


def record_usage_history(key_obj, spend: float, severity: str):
    """Upsert today's IST usage snapshot for a key into LangfuseUsageHistory."""
    from app.extensions import db
    from app.models import LangfuseUsageHistory

    now_utc = datetime.now(timezone.utc)
    today_ist = now_utc.astimezone(ZoneInfo('Asia/Kolkata')).date()
    window = key_obj.langfuse_window or '1d'

    row = LangfuseUsageHistory.query.filter_by(
        key_id=key_obj.id,
        usage_date=today_ist,
        window=window,
    ).first()

    if not row:
        row = LangfuseUsageHistory(
            key_id=key_obj.id,
            application_id=key_obj.application_id,
            usage_date=today_ist,
            window=window,
        )
        db.session.add(row)

    row.spend = float(spend)
    row.warning_limit = key_obj.langfuse_warning_limit
    row.alert_limit = key_obj.langfuse_alert_limit
    row.severity = severity
    row.synced_at = now_utc
    return row


def _maybe_send_backend_alert(key_obj, spend: float, severity: str, window: str):
    """Send a deduplicated backend alert email when spend crosses WARNING or ALERT threshold."""
    if not getattr(key_obj, 'langfuse_alerts_enabled', True) or severity not in ('WARNING', 'ALERT'):
        return False

    from app.extensions import db
    from app.models import LangfuseAlertLog
    from app.services.email_service import send_langfuse_alert_email

    ist_now = datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Kolkata'))
    day_start_utc = ist_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    event_label = f"auto-monitor ({severity})"

    # Deduplicate: max 1 email per (key, IST day, severity)
    already_sent = (
        LangfuseAlertLog.query
        .filter(
            LangfuseAlertLog.key_id == key_obj.id,
            LangfuseAlertLog.event == event_label,
            LangfuseAlertLog.email_status == 'Sent',
            LangfuseAlertLog.received_at >= day_start_utc,
        )
        .first()
    )
    if already_sent:
        return False

    limit_val = key_obj.langfuse_alert_limit if severity == 'ALERT' else key_obj.langfuse_warning_limit
    window_label = WINDOW_LABELS.get(window, window)
    spend_str = format_usd(spend)
    limit_str = format_usd(limit_val)
    project_label = f"{key_obj.name} ({key_obj.environment})"
    msg = (
        f"{project_label} reached {spend_str} ({window_label}), crossing the configured "
        f"{severity} threshold of {limit_str}."
    )

    payload = {
        'type': 'auto-monitor',
        'event': event_label,
        'severity': severity,
        'projectName': project_label,
        'currentUsage': spend_str,
        'limit': limit_str,
        'title': f"[{severity}] {key_obj.name} - {window_label} Limit",
        'message': msg,
    }
    success, email_msg = send_langfuse_alert_email(payload)

    alert_log = LangfuseAlertLog(
        application_id=key_obj.application_id,
        key_id=key_obj.id,
        project_name=project_label,
        event=event_label,
        current_usage=spend_str,
        limit_value=limit_str,
        message=msg,
        raw_payload=json.dumps(payload, indent=2),
        email_status='Sent' if success else 'Failed',
        email_error=None if success else email_msg,
    )
    db.session.add(alert_log)
    return success


def sync_key_usage(key_obj):
    """Sync live spend for a single key, splitting multi-LLM Langfuse projects by provider/allowed_models."""
    from app.extensions import db
    from app.models import APIKeyMetadata

    if not key_obj.langfuse_public_key or not key_obj.langfuse_secret_key:
        return False, 'Langfuse Public & Secret API keys are not configured for this key.'

    # Check if multiple active keys share this app+environment (multi-LLM project)
    sibling_count = 1
    if key_obj.application_id:
        sibling_count = APIKeyMetadata.query.filter(
            APIKeyMetadata.application_id == key_obj.application_id,
            APIKeyMetadata.environment == key_obj.environment,
            APIKeyMetadata.status != 'Revoked',
        ).count()

    window = key_obj.langfuse_window or '1d'
    ok, result = fetch_langfuse_spend(
        public_key=key_obj.decrypted_langfuse_public_key,
        secret_key=key_obj.decrypted_langfuse_secret_key,
        host=key_obj.langfuse_host or 'https://cloud.langfuse.com',
        window=window,
        provider=key_obj.provider or '',
        allowed_models=key_obj.allowed_models or '',
        include_unmatched=(sibling_count <= 1),
    )
    if not ok:
        return False, result

    spend = result['total_cost']
    severity = compute_severity(key_obj, spend)
    key_obj.langfuse_last_spend = spend
    key_obj.langfuse_last_severity = severity
    key_obj.langfuse_last_synced_at = datetime.now(timezone.utc)
    record_usage_history(key_obj, spend, severity)
    _maybe_send_backend_alert(key_obj, spend, severity, window)
    db.session.commit()
    return True, {'spend': spend, 'severity': severity, 'window': window}


def sync_all_langfuse_keys():
    """Scheduled background sync for all active keys with Langfuse API credentials."""
    from app.models import APIKeyMetadata

    keys = APIKeyMetadata.query.filter(APIKeyMetadata.status != 'Revoked').all()
    synced = 0
    for key_obj in keys:
        if key_obj.langfuse_public_key and key_obj.langfuse_secret_key:
            ok, _ = sync_key_usage(key_obj)
            if ok:
                synced += 1
    return synced
