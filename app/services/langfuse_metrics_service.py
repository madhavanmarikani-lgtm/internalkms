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
            model_key = obs.get('providedModelName') or obs.get('model') or obs.get('name') or 'unknown'
            entry = by_model.setdefault(model_key, {
                'providedModelName': model_key,
                'sum_totalCost': 0.0,
                'count_count': 0,
                'sum_inputTokens': 0,
                'sum_outputTokens': 0,
                'sum_totalTokens': 0,
                'latency_sum': 0.0,
                'latency_n': 0,
            })
            entry['count_count'] += 1
            cost = obs.get('totalCost')
            if cost is not None:
                try:
                    entry['sum_totalCost'] += float(cost)
                except (TypeError, ValueError):
                    pass
            usage_obj = obs.get('usageDetails') if isinstance(obs.get('usageDetails'), dict) else {}
            in_tok = obs.get('inputTokens') or usage_obj.get('input') or 0
            out_tok = obs.get('outputTokens') or usage_obj.get('output') or 0
            tot_tok = obs.get('totalTokens') or usage_obj.get('total') or (int(in_tok or 0) + int(out_tok or 0))
            try:
                entry['sum_inputTokens'] += int(in_tok or 0)
                entry['sum_outputTokens'] += int(out_tok or 0)
                entry['sum_totalTokens'] += int(tot_tok or 0)
            except (TypeError, ValueError):
                pass
            lat = obs.get('latency')
            if lat is not None:
                try:
                    entry['latency_sum'] += float(lat)
                    entry['latency_n'] += 1
                except (TypeError, ValueError):
                    pass

        meta = payload.get('meta') if isinstance(payload, dict) else {}
        cursor = meta.get('cursor') or meta.get('nextCursor') if isinstance(meta, dict) else None
        if not cursor:
            break

    rows = []
    for entry in by_model.values():
        avg_lat = (entry['latency_sum'] / entry['latency_n']) if entry['latency_n'] else None
        rows.append({
            'providedModelName': entry['providedModelName'],
            'sum_totalCost': entry['sum_totalCost'],
            'count_count': entry['count_count'],
            'sum_inputTokens': entry['sum_inputTokens'],
            'sum_outputTokens': entry['sum_outputTokens'],
            'sum_totalTokens': entry['sum_totalTokens'],
            'avg_latency': avg_lat,
        })
    return True, rows


def _fetch_raw_metrics_rows(
    public_key: str,
    secret_key: str,
    host: str = 'https://cloud.langfuse.com',
    window: str = '1d',
    group_by_model: bool = True,
    start_override: datetime = None,
    end_override: datetime = None,
    daily_granularity: bool = False,
):
    """Call Langfuse Public Metrics API v2 once and return raw data rows."""
    if not public_key or not secret_key:
        return False, 'Langfuse Public Key and Secret Key are required.'

    base = (host or 'https://cloud.langfuse.com').strip().rstrip('/')
    now = end_override or datetime.now(timezone.utc)
    if start_override is not None:
        start = start_override
    elif window == '1d':
        # Reset daily spend at midnight IST so Daily (1d) reflects today's usage cleanly
        ist_now = now.astimezone(ZoneInfo('Asia/Kolkata'))
        start = ist_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    else:
        days = WINDOW_DAYS.get(window, 1)
        start = now - timedelta(days=days)

    full_metrics = [
        {'measure': 'totalCost', 'aggregation': 'sum'},
        {'measure': 'count', 'aggregation': 'count'},
        {'measure': 'inputTokens', 'aggregation': 'sum'},
        {'measure': 'outputTokens', 'aggregation': 'sum'},
        {'measure': 'totalTokens', 'aggregation': 'sum'},
        {'measure': 'latency', 'aggregation': 'avg'},
    ]
    basic_metrics = [{'measure': 'totalCost', 'aggregation': 'sum'}]

    def _run_query(metrics_list):
        query_obj = {
            'view': 'observations',
            'metrics': metrics_list,
            'fromTimestamp': start.strftime('%Y-%m-%dT%H:%M:%SZ'),
            'toTimestamp': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
        }
        if group_by_model:
            query_obj['dimensions'] = [{'field': 'providedModelName'}]
        if daily_granularity:
            query_obj['timeDimension'] = {'granularity': 'day'}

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
        return req, creds

    req, creds = _run_query(full_metrics)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            # Fallback to minimal totalCost-only metrics if an older Langfuse instance rejects extra measures
            req_basic, _ = _run_query(basic_metrics)
            try:
                with urllib.request.urlopen(req_basic, timeout=15) as resp:
                    payload = json.loads(resp.read().decode('utf-8'))
            except urllib.error.HTTPError as exc2:
                if exc2.code == 429:
                    return _fetch_observations_fallback_rows(public_key, secret_key, base, start, now, creds)
                body2 = exc2.read().decode('utf-8', errors='ignore')
                return False, f'Langfuse API error ({exc2.code}): {body2[:180]}'
            except Exception as exc2:
                return False, f'Langfuse connection failed: {exc2}'
        elif exc.code == 429:
            return _fetch_observations_fallback_rows(public_key, secret_key, base, start, now, creds)
        else:
            body = exc.read().decode('utf-8', errors='ignore')
            return False, f'Langfuse API error ({exc.code}): {body[:180]}'
    except Exception as exc:
        return False, f'Langfuse connection failed: {exc}'

    rows = payload.get('data') if isinstance(payload, dict) else []
    if not isinstance(rows, list):
        return True, []
    # Langfuse /api/public/v2/metrics returns `latency` in milliseconds; normalize to seconds
    for r in rows:
        if not isinstance(r, dict):
            continue
        for k in ('avg_latency', 'latency_avg'):
            if r.get(k) is not None:
                try:
                    r[k] = float(r[k]) / 1000.0
                except (TypeError, ValueError):
                    pass
    return True, rows


def _num(val, cast=float, default=0):
    if val is None or val == '':
        return default
    try:
        return cast(val)
    except (TypeError, ValueError):
        return default


def _aggregate_rows_for_key(rows, filter_by_model: bool, provider: str = '', allowed_models: str = '', include_unmatched: bool = True) -> dict:
    total_cost = 0.0
    total_calls = 0
    total_in = 0
    total_out = 0
    total_tok = 0
    lat_weighted_sum = 0.0
    lat_weight = 0
    models_map = {}

    for row in rows:
        if not isinstance(row, dict):
            continue
        model_name = (row.get('providedModelName') or row.get('model') or '').strip()
        if filter_by_model:
            if model_name:
                if not _model_matches_key(model_name, provider, allowed_models):
                    continue
            elif not include_unmatched:
                continue

        cost_val = _num(row.get('sum_totalCost') or row.get('totalCost_sum') or row.get('totalCost'), float, 0.0)
        calls_val = _num(row.get('count_count') or row.get('count'), int, 0)
        in_val = _num(row.get('sum_inputTokens') or row.get('inputTokens_sum'), int, 0)
        out_val = _num(row.get('sum_outputTokens') or row.get('outputTokens_sum'), int, 0)
        tok_val = _num(row.get('sum_totalTokens') or row.get('totalTokens_sum'), int, 0) or (in_val + out_val)
        lat_raw = row.get('avg_latency') if row.get('avg_latency') is not None else row.get('latency_avg')
        lat_val = _num(lat_raw, float, None)

        total_cost += cost_val
        total_calls += calls_val
        total_in += in_val
        total_out += out_val
        total_tok += tok_val
        if lat_val is not None:
            w = calls_val if calls_val > 0 else 1
            lat_weighted_sum += lat_val * w
            lat_weight += w

        if model_name:
            m_entry = models_map.setdefault(model_name, {
                'model_name': model_name,
                'calls_count': 0,
                'input_tokens': 0,
                'output_tokens': 0,
                'total_tokens': 0,
                'spend': 0.0,
                'lat_sum': 0.0,
                'lat_w': 0,
            })
            m_entry['spend'] += cost_val
            m_entry['calls_count'] += calls_val
            m_entry['input_tokens'] += in_val
            m_entry['output_tokens'] += out_val
            m_entry['total_tokens'] += tok_val
            if lat_val is not None:
                w = calls_val if calls_val > 0 else 1
                m_entry['lat_sum'] += lat_val * w
                m_entry['lat_w'] += w

    models_list = []
    for m_entry in models_map.values():
        models_list.append({
            'model_name': m_entry['model_name'],
            'calls_count': m_entry['calls_count'],
            'input_tokens': m_entry['input_tokens'],
            'output_tokens': m_entry['output_tokens'],
            'total_tokens': m_entry['total_tokens'],
            'spend': float(m_entry['spend']),
            'avg_latency_sec': round(m_entry['lat_sum'] / m_entry['lat_w'], 3) if m_entry['lat_w'] > 0 else None,
        })

    return {
        'spend': float(total_cost),
        'calls_count': total_calls,
        'input_tokens': total_in,
        'output_tokens': total_out,
        'total_tokens': total_tok,
        'avg_latency_sec': round(lat_weighted_sum / lat_weight, 3) if lat_weight > 0 else None,
        'models': models_list,
    }


def _sum_rows_for_key(rows, filter_by_model: bool, provider: str = '', allowed_models: str = '', include_unmatched: bool = True) -> float:
    return _aggregate_rows_for_key(rows, filter_by_model, provider, allowed_models, include_unmatched)['spend']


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


def record_usage_history(
    key_obj,
    spend: float,
    severity: str,
    calls_count: int = 0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    total_tokens: int = 0,
    avg_latency_sec=None,
    usage_date_override=None,
    preserve_manual_spend: bool = False,
):
    """Upsert IST usage snapshot for a key into LangfuseUsageHistory."""
    from app.extensions import db
    from app.models import LangfuseUsageHistory

    now_utc = datetime.now(timezone.utc)
    target_date = usage_date_override or now_utc.astimezone(ZoneInfo('Asia/Kolkata')).date()
    window = key_obj.langfuse_window or '1d'

    row = LangfuseUsageHistory.query.filter_by(
        key_id=key_obj.id,
        usage_date=target_date,
        window=window,
    ).first()

    if not row:
        row = LangfuseUsageHistory(
            key_id=key_obj.id,
            application_id=key_obj.application_id,
            usage_date=target_date,
            window=window,
            spend=float(spend),
        )
        db.session.add(row)
    elif not (preserve_manual_spend and float(spend or 0.0) == 0.0 and float(row.spend or 0.0) > 0.0):
        row.spend = float(spend)

    row.calls_count = int(calls_count or 0)
    row.input_tokens = int(input_tokens or 0)
    row.output_tokens = int(output_tokens or 0)
    row.total_tokens = int(total_tokens or 0)
    row.avg_latency_sec = avg_latency_sec
    row.warning_limit = key_obj.langfuse_warning_limit
    row.alert_limit = key_obj.langfuse_alert_limit
    row.severity = severity
    row.synced_at = now_utc
    return row


def record_model_usage(key_obj, models_list: list, usage_date_override=None):
    """Upsert daily per-model breakdown rows into LangfuseModelUsage."""
    if not models_list:
        return
    from app.extensions import db
    from app.models import LangfuseModelUsage

    now_utc = datetime.now(timezone.utc)
    target_date = usage_date_override or now_utc.astimezone(ZoneInfo('Asia/Kolkata')).date()

    for m in models_list:
        m_name = (m.get('model_name') or '').strip()[:120]
        if not m_name:
            continue
        row = LangfuseModelUsage.query.filter_by(
            key_id=key_obj.id,
            usage_date=target_date,
            model_name=m_name,
        ).first()
        if not row:
            row = LangfuseModelUsage(
                key_id=key_obj.id,
                application_id=key_obj.application_id,
                usage_date=target_date,
                model_name=m_name,
            )
            db.session.add(row)
        row.calls_count = int(m.get('calls_count') or 0)
        row.input_tokens = int(m.get('input_tokens') or 0)
        row.output_tokens = int(m.get('output_tokens') or 0)
        row.total_tokens = int(m.get('total_tokens') or 0)
        row.avg_latency_sec = m.get('avg_latency_sec')
        row.spend = float(m.get('spend') or 0.0)
        row.synced_at = now_utc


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

    agg = _aggregate_rows_for_key(
        rows_or_err,
        True,
        key_obj.provider or '',
        key_obj.allowed_models or '',
        include_unmatched=(sibling_count <= 1),
    )
    spend = agg['spend']
    severity = compute_severity(key_obj, spend)
    key_obj.langfuse_last_spend = spend
    key_obj.langfuse_last_severity = severity
    key_obj.langfuse_last_synced_at = datetime.now(timezone.utc)
    record_usage_history(
        key_obj,
        spend,
        severity,
        calls_count=agg['calls_count'],
        input_tokens=agg['input_tokens'],
        output_tokens=agg['output_tokens'],
        total_tokens=agg['total_tokens'],
        avg_latency_sec=agg['avg_latency_sec'],
    )
    record_model_usage(key_obj, agg['models'])
    _maybe_send_backend_alert(key_obj, spend, severity, window)
    db.session.commit()
    return True, {
        'spend': spend,
        'severity': severity,
        'window': window,
        'calls_count': agg['calls_count'],
        'total_tokens': agg['total_tokens'],
    }


def backfill_langfuse_history(days: int = 30):
    """
    Backfill historical daily spend, calls, tokens, latency, and per-model breakdown
    for the last `days` days (1 API call per unique Langfuse project using daily granularity).
    Preserves any existing non-zero manual spend entries when Langfuse returns 0.
    """
    from app.extensions import db
    from app.models import APIKeyMetadata

    now = datetime.now(timezone.utc)
    start = now - timedelta(days=max(1, min(90, int(days))))
    keys = APIKeyMetadata.query.filter(APIKeyMetadata.status != 'Revoked').all()
    project_cache = {}
    days_updated = 0
    errors = []

    for key_obj in keys:
        if not key_obj.langfuse_public_key or not key_obj.langfuse_secret_key:
            continue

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
        cache_key = (pk, host)

        if cache_key not in project_cache:
            project_cache[cache_key] = _fetch_raw_metrics_rows(
                public_key=pk,
                secret_key=sk,
                host=host,
                window='1d',
                group_by_model=True,
                start_override=start,
                end_override=now,
                daily_granularity=True,
            )

        ok, rows_or_err = project_cache[cache_key]
        if not ok:
            errors.append(f"{key_obj.name}: {rows_or_err}")
            continue

        rows_by_day = {}
        for r in rows_or_err:
            if not isinstance(r, dict):
                continue
            ts_raw = r.get('time_dimension') or r.get('date') or r.get('timestamp') or ''
            date_part = str(ts_raw)[:10]
            if len(date_part) != 10:
                continue
            try:
                day_obj = datetime.strptime(date_part, '%Y-%m-%d').date()
            except ValueError:
                continue
            rows_by_day.setdefault(day_obj, []).append(r)

        for day_obj, day_rows in rows_by_day.items():
            agg = _aggregate_rows_for_key(
                day_rows,
                True,
                key_obj.provider or '',
                key_obj.allowed_models or '',
                include_unmatched=(sibling_count <= 1),
            )
            if agg['spend'] <= 0 and agg['calls_count'] <= 0 and agg['total_tokens'] <= 0:
                continue
            severity = compute_severity(key_obj, agg['spend'])
            record_usage_history(
                key_obj,
                agg['spend'],
                severity,
                calls_count=agg['calls_count'],
                input_tokens=agg['input_tokens'],
                output_tokens=agg['output_tokens'],
                total_tokens=agg['total_tokens'],
                avg_latency_sec=agg['avg_latency_sec'],
                usage_date_override=day_obj,
                preserve_manual_spend=True,
            )
            record_model_usage(key_obj, agg['models'], usage_date_override=day_obj)
            days_updated += 1

    db.session.commit()
    return {'days_updated': days_updated, 'errors': errors}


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
    try:
        from app.services.provider_credit_service import check_and_send_low_credit_alerts, get_usd_to_inr_rate
        get_usd_to_inr_rate(force_refresh=True)
        check_and_send_low_credit_alerts()
    except Exception:
        logger.exception("Error checking provider credit alerts after Langfuse sync")
    try:
        from app.services.elevenlabs_service import is_elevenlabs_configured, sync_elevenlabs_subscription
        if is_elevenlabs_configured():
            sync_elevenlabs_subscription()
    except Exception:
        logger.exception("Error syncing ElevenLabs subscription during batch sync")
    return synced
