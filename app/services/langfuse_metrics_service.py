import base64
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger('internalapikms.scheduler')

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

WINDOW_DAYS = {
    '1d': 1,
    '7d': 7,
    '30d': 30,
}


PROVIDER_MODEL_PREFIXES = {
    'openai': ('gpt-', 'o1', 'o3', 'o4', 'text-embedding-', 'omni-moderation', 'whisper', 'tts-', 'dall-e'),
    'google': ('gemini-', 'gemma-', 'veo-', 'lyria-', 'deep-research'),
    'claude': ('claude-',),
    'kling': ('kling-', 'kling/'),
    'seedance': ('seedance-', 'dreamina-'),
    'fal ai': ('fal-', 'fal/', 'flux', 'kling-', 'kling/', 'dreamina', 'seedance'),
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
    if any(m.startswith(p) for p in prefixes):
        return True

    # Fallback: match observation names like 'seo-insights-openai', 'seo-insights-gemini', 'seo-insights-claude'
    prov_lower = (provider or '').strip().lower()
    if prov_lower == 'openai' and 'openai' in m:
        return True
    if prov_lower == 'google' and ('gemini' in m or 'google' in m):
        return True
    if prov_lower == 'claude' and ('claude' in m or 'anthropic' in m):
        return True
    if prov_lower == 'fal ai' and ('fal' in m or 'kling' in m):
        return True
    return False


def _fetch_observations_fallback_rows(public_key: str, secret_key: str, base: str, start: datetime, end: datetime, creds: str):
    """Fallback to /api/public/v2/observations when /metrics hits 429 rate limit."""
    from_str = start.strftime('%Y-%m-%dT%H:%M:%SZ')
    to_str = end.strftime('%Y-%m-%dT%H:%M:%SZ')
    by_model = {}
    cursor = None

    for _ in range(20):
        params = {
            'fields': 'core,basic,usage,model',
            'limit': '100',
            'fromStartTime': from_str,
            'toStartTime': to_str,
        }
        if cursor:
            params['cursor'] = cursor
        url = f"{base}/api/public/v2/observations?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={'Authorization': f'Basic {creds}', 'Accept': 'application/json'},
            method='GET',
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            return False, f'Langfuse API error ({exc.code}): {body[:180]}'
        except Exception as exc:
            return False, f'Langfuse connection failed: {exc}'

        for obs in payload.get('data', []):
            if not isinstance(obs, dict):
                continue
            cost = obs.get('totalCost')
            if cost is None:
                continue
            try:
                cost_val = float(cost)
            except (TypeError, ValueError):
                continue
            model_key = obs.get('providedModelName') or obs.get('model') or obs.get('name') or ''
            by_model[model_key] = by_model.get(model_key, 0.0) + cost_val

        meta = payload.get('meta') if isinstance(payload, dict) else {}
        cursor = meta.get('cursor') or meta.get('nextCursor') if isinstance(meta, dict) else None
        if not cursor:
            break

    rows = [{'providedModelName': m, 'sum_totalCost': c} for m, c in by_model.items()]
    return True, rows


def _fetch_raw_metrics_rows(public_key: str, secret_key: str, host: str = 'https://cloud.langfuse.com', window: str = '1d', group_by_model: bool = True):
    """Call Langfuse Public Metrics API v2 once and return raw data rows."""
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

    query_obj = {
        'view': 'observations',
        'metrics': [{'measure': 'totalCost', 'aggregation': 'sum'}],
        'fromTimestamp': start.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'toTimestamp': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    if group_by_model:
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
        if exc.code == 429:
            return _fetch_observations_fallback_rows(public_key, secret_key, base, start, now, creds)
        body = exc.read().decode('utf-8', errors='ignore')
        return False, f'Langfuse API error ({exc.code}): {body[:180]}'
    except Exception as exc:
        return False, f'Langfuse connection failed: {exc}'

    rows = payload.get('data') if isinstance(payload, dict) else []
    return True, (rows if isinstance(rows, list) else [])


def _sum_rows_for_key(rows, filter_by_model: bool, provider: str = '', allowed_models: str = '', include_unmatched: bool = True) -> float:
    total_cost = 0.0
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
    return float(total_cost)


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
    filter_by_model = bool(provider or (allowed_models and allowed_models.strip().lower() != 'all'))
    ok, rows_or_err = _fetch_raw_metrics_rows(
        public_key=public_key,
        secret_key=secret_key,
        host=host,
        window=window,
        group_by_model=filter_by_model,
    )
    if not ok:
        return False, rows_or_err

    total_cost = _sum_rows_for_key(rows_or_err, filter_by_model, provider, allowed_models, include_unmatched)
    return True, {'total_cost': total_cost, 'window': window}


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


def sync_key_usage(key_obj, metrics_cache=None):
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

    pk = key_obj.decrypted_langfuse_public_key
    sk = key_obj.decrypted_langfuse_secret_key
    host = key_obj.langfuse_host or 'https://cloud.langfuse.com'
    window = key_obj.langfuse_window or '1d'
    cache_key = (pk, host, window)

    if metrics_cache is not None and cache_key in metrics_cache:
        ok, rows_or_err = metrics_cache[cache_key]
        if not ok:
            return False, rows_or_err
        spend = _sum_rows_for_key(
            rows_or_err,
            True,
            key_obj.provider or '',
            key_obj.allowed_models or '',
            include_unmatched=(sibling_count <= 1),
        )
    else:
        ok, rows_or_err = _fetch_raw_metrics_rows(
            public_key=pk,
            secret_key=sk,
            host=host,
            window=window,
            group_by_model=True,
        )
        if metrics_cache is not None:
            metrics_cache[cache_key] = (ok, rows_or_err)
        if not ok:
            return False, rows_or_err
        spend = _sum_rows_for_key(
            rows_or_err,
            True,
            key_obj.provider or '',
            key_obj.allowed_models or '',
            include_unmatched=(sibling_count <= 1),
        )

    severity = compute_severity(key_obj, spend)
    key_obj.langfuse_last_spend = spend
    key_obj.langfuse_last_severity = severity
    key_obj.langfuse_last_synced_at = datetime.now(timezone.utc)
    record_usage_history(key_obj, spend, severity)
    _maybe_send_backend_alert(key_obj, spend, severity, window)
    db.session.commit()
    return True, {'spend': spend, 'severity': severity, 'window': window}


def sync_all_langfuse_keys():
    """Scheduled background sync for all active keys, deduplicating API calls per Langfuse project."""
    from app.models import APIKeyMetadata

    keys = APIKeyMetadata.query.filter(APIKeyMetadata.status != 'Revoked').all()
    metrics_cache = {}
    synced = 0
    failed = 0
    for key_obj in keys:
        if key_obj.langfuse_public_key and key_obj.langfuse_secret_key:
            ok, result = sync_key_usage(key_obj, metrics_cache=metrics_cache)
            if ok:
                synced += 1
            else:
                failed += 1
                logger.warning(f"Langfuse sync failed for key '{key_obj.name}' ({key_obj.environment}): {result}")
    logger.info(f"Langfuse batch sync summary: synced={synced}, failed={failed}")
    return synced
