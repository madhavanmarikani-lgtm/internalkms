import csv
import io
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from app.auth.decorators import admin_required
from app.extensions import db
from app.models import APIKeyMetadata, Application, LangfuseAlertLog, LangfuseModelUsage, LangfuseUsageHistory, ProviderCredit, ProviderCreditApplication, SystemSetting
from app.services.audit_service import log_audit
from app.services.crypto_service import encrypt_value
from app.services.langfuse_metrics_service import WINDOW_LABELS, format_usd, sync_all_langfuse_keys, sync_key_usage
from app.services.pdf_service import build_usage_report_pdf
from app.services.elevenlabs_service import get_elevenlabs_snapshot, sync_elevenlabs_subscription
from app.services.provider_credit_service import calculate_provider_runway, get_all_provider_runways, get_usd_to_inr_rate
from app.services.scheduler_service import get_next_langfuse_sync_time

langfuse_bp = Blueprint('langfuse', __name__, url_prefix='/langfuse')


@langfuse_bp.route('', methods=['GET'])
@login_required
def index():
    app_filter = request.args.get('application_id', '').strip()
    env_filter = request.args.get('environment', '').strip()
    event_filter = request.args.get('event', '').strip()
    status_filter = request.args.get('status', 'all').strip()  # 'all', 'unack', 'acked'

    applications = Application.query.order_by(Application.name.asc()).all()
    keys_query = APIKeyMetadata.query.filter(APIKeyMetadata.status != 'Revoked')
    if app_filter and app_filter.isdigit():
        keys_query = keys_query.filter(APIKeyMetadata.application_id == int(app_filter))
    if env_filter:
        keys_query = keys_query.filter(APIKeyMetadata.environment == env_filter)
    active_keys = keys_query.order_by(APIKeyMetadata.name.asc()).all()

    global_secret_set = bool(current_app.config.get('LANGFUSE_WEBHOOK_SECRET'))
    configured_base = (current_app.config.get('APP_BASE_URL') or '').strip().rstrip('/')
    if configured_base and '127.0.0.1' not in configured_base and 'localhost' not in configured_base:
        base_url = configured_base
    else:
        proto = request.headers.get('X-Forwarded-Proto', request.scheme).split(',')[0].strip()
        host = request.headers.get('X-Forwarded-Host', request.host).split(',')[0].strip()
        base_url = f"{proto}://{host}".rstrip('/')

    now = datetime.now(timezone.utc)
    today_start = now.astimezone(ZoneInfo('Asia/Kolkata')).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    sync_interval_hours = int(SystemSetting.get_value('langfuse_sync_interval_hours', '4') or 4)

    total_alerts = LangfuseAlertLog.query.count()
    unack_alerts = LangfuseAlertLog.query.filter_by(is_acknowledged=False).count()
    alerts_today = LangfuseAlertLog.query.filter(LangfuseAlertLog.received_at >= today_start).count()
    configured_keys = sum(
        1
        for k in active_keys
        if (k.langfuse_public_key and k.langfuse_secret_key)
        or k.langfuse_webhook_secret
        or (k.application and k.application.langfuse_webhook_secret)
        or global_secret_set
    )

    # Build per-key webhook cards (covers UAT & Production separately)
    scheduler_next_sync = get_next_langfuse_sync_time()
    key_cards = []
    for k in active_keys:
        latest_alert = k.langfuse_alerts.order_by(LangfuseAlertLog.received_at.desc()).first()
        key_unack = k.langfuse_alerts.filter_by(is_acknowledged=False).count()
        has_custom = bool(k.langfuse_webhook_secret)
        has_app_secret = bool(k.application and k.application.langfuse_webhook_secret)
        has_api_creds = bool(k.langfuse_public_key and k.langfuse_secret_key)
        next_sync_at = scheduler_next_sync if has_api_creds else None

        key_cards.append({
            'key': k,
            'webhook_url': f"{base_url}/webhooks/langfuse/key/{k.id}",
            'has_custom_secret': has_custom,
            'has_any_secret': bool(has_custom or has_app_secret or global_secret_set),
            'has_api_creds': has_api_creds,
            'window_label': WINDOW_LABELS.get(k.langfuse_window or '1d', 'Daily (1d)'),
            'latest_alert': latest_alert,
            'unack_count': key_unack,
            'next_sync_at': next_sync_at,
        })

    query = LangfuseAlertLog.query
    if app_filter and app_filter.isdigit():
        query = query.filter(LangfuseAlertLog.application_id == int(app_filter))
    if event_filter:
        query = query.filter(LangfuseAlertLog.event == event_filter)
    if status_filter == 'unack':
        query = query.filter_by(is_acknowledged=False)
    elif status_filter == 'acked':
        query = query.filter_by(is_acknowledged=True)

    alerts = query.order_by(LangfuseAlertLog.received_at.desc()).limit(200).all()
    events = [r[0] for r in LangfuseAlertLog.query.with_entities(LangfuseAlertLog.event).distinct().all()]

    history_query = LangfuseUsageHistory.query
    if app_filter and app_filter.isdigit():
        history_query = history_query.filter(LangfuseUsageHistory.application_id == int(app_filter))
    usage_history = history_query.order_by(
        LangfuseUsageHistory.usage_date.desc(),
        LangfuseUsageHistory.synced_at.desc(),
    ).limit(100).all()

    # Monthly spend calculation from Daily (1d) usage history
    ist_today = now.astimezone(ZoneInfo('Asia/Kolkata')).date()
    default_month = ist_today.strftime('%Y-%m')
    month_filter = request.args.get('month', default_month).strip() or default_month
    try:
        sel_year, sel_month = map(int, month_filter.split('-'))
        month_start = date(sel_year, sel_month, 1)
    except (ValueError, TypeError):
        month_filter = default_month
        sel_year, sel_month = ist_today.year, ist_today.month
        month_start = date(sel_year, sel_month, 1)
    next_month_start = date(sel_year + 1, 1, 1) if sel_month == 12 else date(sel_year, sel_month + 1, 1)

    all_dates = [r[0] for r in LangfuseUsageHistory.query.with_entities(LangfuseUsageHistory.usage_date).distinct().all()]
    month_set = {d.strftime('%Y-%m') for d in all_dates if d}
    month_set.add(default_month)
    month_set.add(month_filter)
    available_months = sorted(month_set, reverse=True)

    month_rows = (
        LangfuseUsageHistory.query
        .filter(
            LangfuseUsageHistory.window == '1d',
            LangfuseUsageHistory.usage_date >= month_start,
            LangfuseUsageHistory.usage_date < next_month_start,
        )
    )
    if app_filter and app_filter.isdigit():
        month_rows = month_rows.filter(LangfuseUsageHistory.application_id == int(app_filter))

    monthly_agg = {}
    for row in month_rows.all():
        if env_filter and row.key_metadata and row.key_metadata.environment != env_filter:
            continue
        entry = monthly_agg.setdefault(row.key_id, {
            'key': row.key_metadata,
            'key_id': row.key_id,
            'days': set(),
            'total_spend': 0.0,
        })
        entry['days'].add(row.usage_date)
        entry['total_spend'] += float(row.spend or 0.0)

    monthly_summary = []
    for entry in monthly_agg.values():
        days_count = len(entry['days'])
        total_sp = float(entry['total_spend'])
        monthly_summary.append({
            'key': entry['key'],
            'key_id': entry['key_id'],
            'days_tracked': days_count,
            'total_spend': total_sp,
            'avg_daily': (total_sp / days_count) if days_count else 0.0,
        })
    monthly_summary.sort(key=lambda x: x['total_spend'], reverse=True)
    monthly_total_spend = sum(item['total_spend'] for item in monthly_summary)

    return render_template(
        'langfuse/index.html',
        key_cards=key_cards,
        applications=applications,
        alerts=alerts,
        usage_history=usage_history,
        monthly_summary=monthly_summary,
        monthly_total_spend=monthly_total_spend,
        available_months=available_months,
        current_month=month_filter,
        events=events,
        total_alerts=total_alerts,
        unack_alerts=unack_alerts,
        alerts_today=alerts_today,
        configured_keys=configured_keys,
        total_keys=len(active_keys),
        global_secret_set=global_secret_set,
        window_labels=WINDOW_LABELS,
        sync_interval_hours=sync_interval_hours,
        generic_webhook_url=f"{base_url}/webhooks/langfuse",
        current_app_filter=app_filter,
        current_env=env_filter,
        current_event=event_filter,
        current_status=status_filter,
    )


def _build_langfuse_dashboard_context(month_filter='', day_filter='', app_filter='', provider_filter=''):
    now = datetime.now(timezone.utc)
    ist_today = now.astimezone(ZoneInfo('Asia/Kolkata')).date()
    default_month = ist_today.strftime('%Y-%m')
    month_filter = (month_filter or default_month).strip() or default_month
    try:
        sel_year, sel_month = map(int, month_filter.split('-'))
        month_start = date(sel_year, sel_month, 1)
    except (ValueError, TypeError):
        month_filter = default_month
        sel_year, sel_month = ist_today.year, ist_today.month
        month_start = date(sel_year, sel_month, 1)
    next_month_start = date(sel_year + 1, 1, 1) if sel_month == 12 else date(sel_year, sel_month + 1, 1)

    all_dates = [r[0] for r in LangfuseUsageHistory.query.with_entities(LangfuseUsageHistory.usage_date).distinct().all()]
    month_set = {d.strftime('%Y-%m') for d in all_dates if d}
    month_set.add(default_month)
    month_set.add(month_filter)
    available_months = sorted(month_set, reverse=True)

    day_filter = (day_filter or '').strip()
    available_days = sorted({
        d.strftime('%Y-%m-%d')
        for d in all_dates
        if d and d >= month_start and d < next_month_start
    }, reverse=True)
    if day_filter and day_filter not in available_days:
        day_filter = ''

    app_filter = (app_filter or '').strip()
    provider_filter = (provider_filter or '').strip()

    all_applications = Application.query.order_by(Application.name.asc()).all()
    all_active_keys = APIKeyMetadata.query.filter(APIKeyMetadata.status != 'Revoked').order_by(APIKeyMetadata.name.asc()).all()
    available_providers = sorted({k.provider for k in all_active_keys if k.provider})

    applications = [
        a for a in all_applications
        if not (app_filter and app_filter.isdigit() and a.id != int(app_filter))
    ]
    active_keys = [
        k for k in all_active_keys
        if (not (app_filter and app_filter.isdigit()) or k.application_id == int(app_filter))
        and (not provider_filter or k.provider == provider_filter)
    ]
    allowed_key_ids = {k.id for k in active_keys}

    month_rows_all = (
        LangfuseUsageHistory.query
        .filter(
            LangfuseUsageHistory.window == '1d',
            LangfuseUsageHistory.usage_date >= month_start,
            LangfuseUsageHistory.usage_date < next_month_start,
        )
        .order_by(LangfuseUsageHistory.usage_date.desc())
        .all()
    )
    month_rows = [r for r in month_rows_all if r.key_id in allowed_key_ids]

    # Daily spend trend always uses full filtered month_rows
    daily_totals = {}
    for row in month_rows:
        d_str = row.usage_date.strftime('%Y-%m-%d')
        daily_totals[d_str] = daily_totals.get(d_str, 0.0) + float(row.spend or 0.0)
    daily_trend_labels = sorted(daily_totals.keys())
    daily_trend_values = [float(daily_totals[d]) for d in daily_trend_labels]

    # Filter rows by selected day if day_filter is active
    filtered_rows = [
        r for r in month_rows
        if not day_filter or r.usage_date.strftime('%Y-%m-%d') == day_filter
    ]

    rows_by_key = {}
    for row in filtered_rows:
        rows_by_key.setdefault(row.key_id, []).append(row)

    keys_by_app = {}
    for k in active_keys:
        keys_by_app.setdefault(k.application_id, []).append(k)

    # Previous month range for Month-over-Month (MoM) comparison
    prev_month_start = date(sel_year - 1, 12, 1) if sel_month == 1 else date(sel_year, sel_month - 1, 1)
    prev_month_str = prev_month_start.strftime('%Y-%m')
    prev_month_rows = (
        LangfuseUsageHistory.query
        .filter(
            LangfuseUsageHistory.window == '1d',
            LangfuseUsageHistory.usage_date >= prev_month_start,
            LangfuseUsageHistory.usage_date < month_start,
        )
        .all()
    )
    prev_spend_by_key = {}
    for prow in prev_month_rows:
        if prow.key_id in allowed_key_ids:
            prev_spend_by_key[prow.key_id] = prev_spend_by_key.get(prow.key_id, 0.0) + float(prow.spend or 0.0)

    def _calc_mom_pct(curr_val, prev_val):
        if prev_val and prev_val > 0:
            return round(((curr_val - prev_val) / prev_val) * 100.0, 1)
        return None

    # Query model-wise usage rows for the selected month/day/app/provider
    model_rows_q = LangfuseModelUsage.query.filter(
        LangfuseModelUsage.usage_date >= month_start,
        LangfuseModelUsage.usage_date < next_month_start,
    )
    if day_filter:
        try:
            day_dt = datetime.strptime(day_filter, '%Y-%m-%d').date()
            model_rows_q = model_rows_q.filter(LangfuseModelUsage.usage_date == day_dt)
        except ValueError:
            pass
    model_rows_all = [mr for mr in model_rows_q.all() if mr.key_id in allowed_key_ids]

    key_provider_map = {k.id: (k.provider or 'Unknown') for k in active_keys}
    model_agg = {}
    models_by_key = {}
    for mr in model_rows_all:
        sp_m = float(mr.spend or 0.0)
        calls_m = int(mr.calls_count or 0)
        in_m = int(mr.input_tokens or 0)
        out_m = int(mr.output_tokens or 0)
        tok_m = int(mr.total_tokens or 0)
        lat_m = mr.avg_latency_sec

        # Per-key model breakdown
        km_entry = models_by_key.setdefault(mr.key_id, {}).setdefault(mr.model_name, {
            'model_name': mr.model_name,
            'calls_count': 0,
            'total_tokens': 0,
            'spend': 0.0,
        })
        km_entry['calls_count'] += calls_m
        km_entry['total_tokens'] += tok_m
        km_entry['spend'] += sp_m

        # Global Top Models aggregation
        gm = model_agg.setdefault(mr.model_name, {
            'model_name': mr.model_name,
            'provider': key_provider_map.get(mr.key_id, 'Unknown'),
            'calls_count': 0,
            'input_tokens': 0,
            'output_tokens': 0,
            'total_tokens': 0,
            'spend': 0.0,
            'lat_sum': 0.0,
            'lat_w': 0,
        })
        gm['calls_count'] += calls_m
        gm['input_tokens'] += in_m
        gm['output_tokens'] += out_m
        gm['total_tokens'] += tok_m
        gm['spend'] += sp_m
        if lat_m is not None:
            w = calls_m if calls_m > 0 else 1
            gm['lat_sum'] += float(lat_m) * w
            gm['lat_w'] += w

    model_summary = []
    for gm in model_agg.values():
        model_summary.append({
            'model_name': gm['model_name'],
            'provider': gm['provider'],
            'calls_count': gm['calls_count'],
            'input_tokens': gm['input_tokens'],
            'output_tokens': gm['output_tokens'],
            'total_tokens': gm['total_tokens'],
            'spend': float(gm['spend']),
            'avg_latency_sec': round(gm['lat_sum'] / gm['lat_w'], 2) if gm['lat_w'] > 0 else None,
        })
    model_summary.sort(key=lambda x: x['spend'], reverse=True)

    app_cards = []
    grand_total_spend = 0.0
    prev_grand_total_spend = 0.0
    total_synced_keys = 0
    grand_total_calls = 0
    grand_total_tokens = 0
    grand_lat_sum = 0.0
    grand_lat_w = 0

    for app_obj in applications:
        app_keys = keys_by_app.get(app_obj.id, [])
        if not app_keys:
            continue
        key_items = []
        app_total_spend = 0.0
        app_prev_spend = 0.0
        for k in app_keys:
            daily_rows = rows_by_key.get(k.id, [])
            key_monthly_spend = sum(float(r.spend or 0.0) for r in daily_rows)
            key_prev_spend = float(prev_spend_by_key.get(k.id, 0.0))
            key_calls = sum(int(getattr(r, 'calls_count', 0) or 0) for r in daily_rows)
            key_tokens = sum(int(getattr(r, 'total_tokens', 0) or 0) for r in daily_rows)

            k_lat_sum = 0.0
            k_lat_w = 0
            for r in daily_rows:
                rlat = getattr(r, 'avg_latency_sec', None)
                if rlat is not None:
                    rc = int(getattr(r, 'calls_count', 0) or 0)
                    rw = rc if rc > 0 else 1
                    k_lat_sum += float(rlat) * rw
                    k_lat_w += rw
            key_avg_lat = round(k_lat_sum / k_lat_w, 2) if k_lat_w > 0 else None

            grand_total_calls += key_calls
            grand_total_tokens += key_tokens
            grand_lat_sum += k_lat_sum
            grand_lat_w += k_lat_w

            key_models = sorted(
                models_by_key.get(k.id, {}).values(),
                key=lambda x: x['spend'],
                reverse=True,
            )

            app_total_spend += key_monthly_spend
            app_prev_spend += key_prev_spend
            if daily_rows:
                total_synced_keys += 1
            key_items.append({
                'key': k,
                'monthly_spend': key_monthly_spend,
                'prev_spend': key_prev_spend,
                'mom_pct': _calc_mom_pct(key_monthly_spend, key_prev_spend),
                'calls_count': key_calls,
                'total_tokens': key_tokens,
                'avg_latency_sec': key_avg_lat,
                'model_breakdown': key_models,
                'days_tracked': len(daily_rows),
                'daily_rows': daily_rows,
                'last_rotated': k.last_rotated_at.strftime('%Y-%m-%d') if k.last_rotated_at else 'Never',
                'expires_at': k.expires_at.strftime('%Y-%m-%d') if k.expires_at else '—',
                'days_left': k.days_until_expiry,
            })

        app_total_spend = float(app_total_spend)
        app_prev_spend = float(app_prev_spend)
        grand_total_spend += app_total_spend
        prev_grand_total_spend += app_prev_spend
        app_cards.append({
            'app': app_obj,
            'total_spend': app_total_spend,
            'prev_spend': app_prev_spend,
            'mom_pct': _calc_mom_pct(app_total_spend, app_prev_spend),
            'key_items': key_items,
            'key_count': len(key_items),
        })

    app_cards.sort(key=lambda x: x['total_spend'], reverse=True)
    grand_total_spend = float(grand_total_spend)
    prev_grand_total_spend = float(prev_grand_total_spend)
    mom_total_pct = _calc_mom_pct(grand_total_spend, prev_grand_total_spend)

    # Provider-wise monthly spend summary
    provider_agg = {}
    for k in active_keys:
        prov_name = k.provider or 'Unknown'
        p_entry = provider_agg.setdefault(prov_name, {
            'provider': prov_name,
            'key_count': 0,
            'synced_keys': 0,
            'total_spend': 0.0,
            'prev_spend': 0.0,
        })
        p_entry['key_count'] += 1
        p_entry['prev_spend'] += float(prev_spend_by_key.get(k.id, 0.0))
        daily_rows = rows_by_key.get(k.id, [])
        if daily_rows:
            p_entry['synced_keys'] += 1
            p_entry['total_spend'] += sum(float(r.spend or 0.0) for r in daily_rows)

    live_usd_to_inr = get_usd_to_inr_rate()
    provider_runways = get_all_provider_runways(live_usd_to_inr=live_usd_to_inr)
    provider_apps_map = {}
    for k in all_active_keys:
        if k.provider and k.application:
            provider_apps_map.setdefault(k.provider, {})[k.application.id] = k.application.name
    provider_apps_options = {
        prov: [{'id': aid, 'name': aname} for aid, aname in sorted(apps_d.items(), key=lambda x: x[1].lower())]
        for prov, apps_d in provider_apps_map.items()
    }

    provider_summary = []
    for p_entry in provider_agg.values():
        sp = float(p_entry['total_spend'])
        prev_sp = float(p_entry['prev_spend'])
        pct = (sp / grand_total_spend * 100.0) if grand_total_spend > 0 else 0.0
        provider_summary.append({
            'provider': p_entry['provider'],
            'key_count': p_entry['key_count'],
            'synced_keys': p_entry['synced_keys'],
            'total_spend': sp,
            'prev_spend': prev_sp,
            'mom_pct': _calc_mom_pct(sp, prev_sp),
            'share_pct': round(pct, 1),
            'accounts': provider_runways.get(p_entry['provider'], []),
        })
    provider_summary.sort(key=lambda x: x['total_spend'], reverse=True)

    app_chart_labels = [item['app'].name for item in app_cards if item['total_spend'] > 0]
    app_chart_values = [float(item['total_spend']) for item in app_cards if item['total_spend'] > 0]
    mom_app_items = [item for item in app_cards if item['total_spend'] > 0 or item['prev_spend'] > 0][:10]
    mom_chart_labels = [item['app'].name for item in mom_app_items]
    mom_chart_current = [float(item['total_spend']) for item in mom_app_items]
    mom_chart_prev = [float(item['prev_spend']) for item in mom_app_items]

    # 6-month multi-month trend (oldest -> current selected month)
    six_month_labels = []
    cur_y, cur_m = sel_year, sel_month
    for _ in range(6):
        six_month_labels.append(f"{cur_y:04d}-{cur_m:02d}")
        if cur_m == 1:
            cur_y -= 1
            cur_m = 12
        else:
            cur_m -= 1
    six_month_labels.reverse()
    six_y, six_m = map(int, six_month_labels[0].split('-'))
    six_month_start = date(six_y, six_m, 1)

    six_rows = (
        LangfuseUsageHistory.query
        .filter(
            LangfuseUsageHistory.window == '1d',
            LangfuseUsageHistory.usage_date >= six_month_start,
            LangfuseUsageHistory.usage_date < next_month_start,
        )
        .all()
    )
    app_name_lookup = {a.id: a.name for a in all_applications}
    key_app_lookup = {k.id: app_name_lookup.get(k.application_id, 'Standalone') for k in active_keys}
    six_by_app_month = {}
    app_six_totals = {}
    for sr in six_rows:
        if sr.key_id not in allowed_key_ids:
            continue
        m_key = sr.usage_date.strftime('%Y-%m')
        a_name = app_name_lookup.get(sr.application_id) or key_app_lookup.get(sr.key_id, 'Standalone')
        sp_val = float(sr.spend or 0.0)
        six_by_app_month.setdefault(a_name, {})[m_key] = six_by_app_month.get(a_name, {}).get(m_key, 0.0) + sp_val
        app_six_totals[a_name] = app_six_totals.get(a_name, 0.0) + sp_val

    top_six_apps = [name for name, tot in sorted(app_six_totals.items(), key=lambda x: x[1], reverse=True) if tot > 0][:6]
    other_apps = [name for name in app_six_totals if name not in top_six_apps]
    six_month_datasets = []
    for a_name in top_six_apps:
        six_month_datasets.append({
            'label': a_name,
            'data': [float(six_by_app_month.get(a_name, {}).get(m_lbl, 0.0)) for m_lbl in six_month_labels],
        })
    if other_apps:
        six_month_datasets.append({
            'label': 'Other',
            'data': [
                sum(float(six_by_app_month.get(oa, {}).get(m_lbl, 0.0)) for oa in other_apps)
                for m_lbl in six_month_labels
            ],
        })

    sync_interval_hours = int(SystemSetting.get_value('langfuse_sync_interval_hours', '4') or 4)

    return {
        'all_applications': all_applications,
        'available_providers': available_providers,
        'app_cards': app_cards,
        'provider_summary': provider_summary,
        'filtered_rows': filtered_rows,
        'daily_trend_labels': daily_trend_labels,
        'daily_trend_values': daily_trend_values,
        'app_chart_labels': app_chart_labels,
        'app_chart_values': app_chart_values,
        'mom_chart_labels': mom_chart_labels,
        'mom_chart_current': mom_chart_current,
        'mom_chart_prev': mom_chart_prev,
        'six_month_labels': six_month_labels,
        'six_month_datasets': six_month_datasets,
        'grand_total_spend': grand_total_spend,
        'prev_grand_total_spend': prev_grand_total_spend,
        'mom_total_pct': mom_total_pct,
        'prev_month': prev_month_str,
        'grand_total_calls': grand_total_calls,
        'grand_total_tokens': grand_total_tokens,
        'grand_avg_latency_sec': round(grand_lat_sum / grand_lat_w, 2) if grand_lat_w > 0 else None,
        'model_summary': model_summary,
        'total_apps': len(app_cards),
        'total_keys': len(active_keys),
        'total_synced_keys': total_synced_keys,
        'available_months': available_months,
        'current_month': month_filter,
        'available_days': available_days,
        'current_day': day_filter,
        'current_app': app_filter,
        'current_provider': provider_filter,
        'sync_interval_hours': sync_interval_hours,
        'today_iso': datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).date().isoformat(),
        'live_usd_to_inr': live_usd_to_inr,
        'provider_apps_options': provider_apps_options,
        'elevenlabs_info': get_elevenlabs_snapshot(auto_fetch_if_missing=True),
    }


@langfuse_bp.route('/elevenlabs/sync', methods=['POST'])
@login_required
@admin_required
def sync_elevenlabs():
    ok, res = sync_elevenlabs_subscription()
    if ok:
        log_audit(
            'ElevenLabs Synced',
            'ElevenLabsSubscription',
            details=f"Tier={res.get('tier')}, used={res.get('character_count')}/{res.get('character_limit')}",
        )
        flash('Synced ElevenLabs subscription & widget usage.', 'success')
    else:
        flash(f'ElevenLabs sync failed: {res}', 'danger')
    return redirect(url_for('langfuse.dashboard'))


@langfuse_bp.route('/provider-credit', methods=['POST'])
@login_required
@admin_required
def save_provider_credit():
    credit_id_raw = (request.form.get('credit_id') or '').strip()
    provider_name = (request.form.get('provider_name') or '').strip()
    account_name = (request.form.get('account_name') or 'Default Account').strip()[:100] or 'Default Account'
    currency = (request.form.get('currency') or 'USD').strip().upper()
    if currency not in ('USD', 'INR'):
        currency = 'USD'
    action = (request.form.get('action') or 'save').strip()

    existing = None
    if credit_id_raw.isdigit():
        existing = ProviderCredit.query.get(int(credit_id_raw))
        if existing and not provider_name:
            provider_name = existing.provider_name

    if not provider_name:
        flash('Provider name is required.', 'danger')
        return redirect(url_for('langfuse.dashboard'))

    if action == 'delete':
        if existing:
            acc_label = f"{existing.provider_name} ({existing.account_name})"
            db.session.delete(existing)
            log_audit(
                'Provider Credit Removed',
                'ProviderCredit',
                resource_id=existing.id,
                details=f'Removed billing account {acc_label}',
            )
            db.session.commit()
            flash(f'Removed billing account {acc_label}.', 'info')
        return redirect(url_for('langfuse.dashboard'))

    today_ist = datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).date()

    if action == 'topup':
        try:
            topup_amount = float(request.form.get('topup_amount_usd') or 0.0)
        except (TypeError, ValueError):
            flash('Please enter a valid top-up amount.', 'danger')
            return redirect(url_for('langfuse.dashboard'))

        if topup_amount <= 0:
            flash('Top-up amount must be greater than 0.', 'danger')
            return redirect(url_for('langfuse.dashboard'))

        if existing:
            prev_base = float(
                existing.current_balance_usd
                if existing.current_balance_usd is not None
                else (existing.credit_amount_usd or 0.0)
            )
            new_base = round(prev_base + topup_amount, 6)
            existing.credit_amount_usd = new_base
            existing.current_balance_usd = new_base
            existing.last_alert_sent_at = None
            existing.updated_by_id = current_user.id
            runway_info = calculate_provider_runway(existing, today=today_ist)
            sym = runway_info['currency_symbol']
            new_rem_str = runway_info['formatted_remaining']
        else:
            existing = ProviderCredit(
                provider_name=provider_name,
                account_name=account_name,
                currency=currency,
                credit_amount_usd=topup_amount,
                current_balance_usd=topup_amount,
                as_of_date=today_ist,
                updated_by_id=current_user.id,
            )
            db.session.add(existing)
            sym = '₹' if currency == 'INR' else '$'
            new_rem_str = f"{sym}{topup_amount:.2f}"

        db.session.flush()
        log_audit(
            'Provider Credit Topped Up',
            'ProviderCredit',
            resource_id=existing.id,
            details=f'Added +{sym}{topup_amount:.2f} to {provider_name} ({existing.account_name}); remaining={new_rem_str}',
        )
        db.session.commit()
        flash(f'Added +{sym}{topup_amount:.2f} to {existing.account_name}. Remaining balance: {new_rem_str}.', 'success')
        return redirect(url_for('langfuse.dashboard'))

    try:
        raw_current_bal = (request.form.get('current_balance_usd') or request.form.get('credit_amount_usd') or '').strip()
        current_balance = float(raw_current_bal)
        low_balance = float(request.form.get('low_balance_threshold_usd') or 5.0)
        low_days = int(request.form.get('low_days_threshold') or 7)
        as_of_str = (request.form.get('as_of_date') or '').strip()
        as_of_date = date.fromisoformat(as_of_str) if as_of_str else today_ist
        raw_fx = (request.form.get('usd_to_inr_rate') or '').strip()
        custom_fx = float(raw_fx) if (currency == 'INR' and raw_fx) else None
    except (TypeError, ValueError):
        flash('Please enter valid numeric values and a valid As-of Date.', 'danger')
        return redirect(url_for('langfuse.dashboard'))

    if current_balance < 0 or low_balance < 0 or low_days < 0 or (custom_fx is not None and custom_fx <= 0):
        flash('Balance, thresholds, and FX rate must be valid non-negative numbers.', 'danger')
        return redirect(url_for('langfuse.dashboard'))

    notes = (request.form.get('notes') or '').strip()[:255]
    selected_app_ids = []
    for aid_str in request.form.getlist('application_ids'):
        if aid_str.strip().isdigit():
            selected_app_ids.append(int(aid_str.strip()))

    if existing:
        existing.account_name = account_name
        existing.currency = currency
        existing.usd_to_inr_rate = custom_fx
        existing.credit_amount_usd = current_balance
        existing.current_balance_usd = current_balance
        existing.as_of_date = as_of_date
        existing.low_balance_threshold_usd = low_balance
        existing.low_days_threshold = low_days
        existing.notes = notes
        existing.last_alert_sent_at = None
        existing.updated_by_id = current_user.id
        ProviderCreditApplication.query.filter_by(credit_id=existing.id).delete()
    else:
        existing = ProviderCredit(
            provider_name=provider_name,
            account_name=account_name,
            currency=currency,
            usd_to_inr_rate=custom_fx,
            credit_amount_usd=current_balance,
            current_balance_usd=current_balance,
            as_of_date=as_of_date,
            low_balance_threshold_usd=low_balance,
            low_days_threshold=low_days,
            notes=notes,
            updated_by_id=current_user.id,
        )
        db.session.add(existing)
        db.session.flush()

    for aid in set(selected_app_ids):
        db.session.add(ProviderCreditApplication(credit_id=existing.id, application_id=aid))

    sym = '₹' if currency == 'INR' else '$'
    log_audit(
        'Provider Credit Updated',
        'ProviderCredit',
        resource_id=existing.id,
        details=f'Saved {provider_name} ({account_name}): {sym}{current_balance:.2f} {currency} as of {as_of_date}',
    )
    db.session.commit()
    flash(f'Saved {account_name} balance ({sym}{current_balance:.2f} {currency}).', 'success')
    return redirect(url_for('langfuse.dashboard'))


@langfuse_bp.route('/dashboard', methods=['GET'])
@login_required
def dashboard():
    ctx = _build_langfuse_dashboard_context(
        month_filter=request.args.get('month', ''),
        day_filter=request.args.get('day', ''),
        app_filter=request.args.get('application_id', ''),
        provider_filter=request.args.get('provider', ''),
    )
    return render_template('langfuse/dashboard.html', **ctx)


@langfuse_bp.route('/dashboard/export', methods=['GET'])
@login_required
def export_dashboard():
    export_format = (request.args.get('format') or 'csv').strip().lower()
    ctx = _build_langfuse_dashboard_context(
        month_filter=request.args.get('month', ''),
        day_filter=request.args.get('day', ''),
        app_filter=request.args.get('application_id', ''),
        provider_filter=request.args.get('provider', ''),
    )
    period_label = ctx['current_day'] or ctx['current_month']
    app_name_label = 'All Applications'
    if ctx['current_app'] and ctx['current_app'].isdigit():
        matched_app = next((a for a in ctx['all_applications'] if a.id == int(ctx['current_app'])), None)
        if matched_app:
            app_name_label = matched_app.name
    provider_label = ctx['current_provider'] or 'All Providers'

    app_name_by_id = {a.id: a.name for a in ctx['all_applications']}

    if export_format == 'pdf':
        provider_pdf_rows = [
            {
                'provider': ps['provider'],
                'key_count': ps['key_count'],
                'synced_keys': ps['synced_keys'],
                'share_pct': ps['share_pct'],
                'spend_str': format_usd(ps['total_spend']),
            }
            for ps in ctx['provider_summary']
        ]
        detail_pdf_rows = [
            {
                'date': r.usage_date.strftime('%Y-%m-%d'),
                'application': app_name_by_id.get(r.application_id) or (r.key_metadata.application.name if (r.key_metadata and r.key_metadata.application) else 'Standalone'),
                'key_name': r.key_metadata.name if r.key_metadata else f"Key #{r.key_id}",
                'provider': r.key_metadata.provider if r.key_metadata else '-',
                'severity': r.severity or 'OK',
                'spend_str': format_usd(r.spend or 0.0),
            }
            for r in ctx['filtered_rows']
        ]
        pdf_bytes = build_usage_report_pdf(
            title=f"Langfuse Spend Report ({period_label})",
            subtitle=f"Generated at {datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).strftime('%Y-%m-%d %I:%M %p IST')}",
            filter_summary=f"Month={ctx['current_month']} | Day={ctx['current_day'] or 'All'} | App={app_name_label} | Provider={provider_label}",
            total_spend_str=format_usd(ctx['grand_total_spend']),
            provider_rows=provider_pdf_rows,
            detail_rows=detail_pdf_rows,
        )
        filename = f"langfuse_usage_{period_label}.pdf"
        return Response(
            pdf_bytes,
            mimetype='application/pdf',
            headers={'Content-Disposition': f'attachment; filename="{filename}"'},
        )

    # Default: CSV export
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        'usage_date', 'application', 'key_name', 'environment', 'provider',
        'daily_spend_usd', 'calls_count', 'input_tokens', 'output_tokens', 'total_tokens', 'avg_latency_sec',
        'alert_limit_usd', 'severity', 'synced_at_utc'
    ])
    for r in ctx['filtered_rows']:
        writer.writerow([
            r.usage_date.strftime('%Y-%m-%d'),
            app_name_by_id.get(r.application_id) or (r.key_metadata.application.name if (r.key_metadata and r.key_metadata.application) else 'Standalone'),
            r.key_metadata.name if r.key_metadata else f"Key #{r.key_id}",
            r.key_metadata.environment if r.key_metadata else '',
            r.key_metadata.provider if r.key_metadata else '',
            format_usd(r.spend or 0.0).lstrip('$'),
            int(getattr(r, 'calls_count', 0) or 0),
            int(getattr(r, 'input_tokens', 0) or 0),
            int(getattr(r, 'output_tokens', 0) or 0),
            int(getattr(r, 'total_tokens', 0) or 0),
            getattr(r, 'avg_latency_sec', '') if getattr(r, 'avg_latency_sec', None) is not None else '',
            format_usd(r.alert_limit).lstrip('$') if r.alert_limit is not None else '',
            r.severity or 'OK',
            r.synced_at.strftime('%Y-%m-%d %H:%M:%S') if r.synced_at else '',
        ])
    filename = f"langfuse_usage_{period_label}.csv"
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@langfuse_bp.route('/keys/<int:key_id>/secret', methods=['POST'])
@login_required
@admin_required
def update_key_secret(key_id):
    key_obj = db.get_or_404(APIKeyMetadata, key_id)
    secret = request.form.get('langfuse_webhook_secret', '').strip()

    key_obj.langfuse_webhook_secret = encrypt_value(secret) if secret else None
    db.session.commit()

    log_audit(
        action='LANGFUSE_SECRET_UPDATED',
        resource_type='APIKey',
        resource_id=key_obj.id,
        details=f"{'Updated' if secret else 'Cleared'} Langfuse webhook secret for key '{key_obj.name}' ({key_obj.environment})",
        user=current_user,
    )
    flash(
        f"Langfuse webhook secret {'saved' if secret else 'cleared'} for '{key_obj.name}' ({key_obj.environment}).",
        'success' if secret else 'info',
    )
    return redirect(url_for('langfuse.index'))


@langfuse_bp.route('/keys/<int:key_id>/monitor', methods=['POST'])
@login_required
@admin_required
def update_key_monitor(key_id):
    key_obj = db.get_or_404(APIKeyMetadata, key_id)

    def _parse_float(raw):
        val = (raw or '').strip()
        if not val:
            return None
        try:
            return float(val)
        except ValueError:
            return None

    key_obj.langfuse_warning_limit = _parse_float(request.form.get('langfuse_warning_limit'))
    key_obj.langfuse_alert_limit = _parse_float(request.form.get('langfuse_alert_limit'))
    window = request.form.get('langfuse_window', '1d').strip()
    key_obj.langfuse_window = window if window in WINDOW_LABELS else '1d'
    key_obj.langfuse_alerts_enabled = bool(request.form.get('langfuse_alerts_enabled'))

    pk = request.form.get('langfuse_public_key', '').strip()
    sk = request.form.get('langfuse_secret_key', '').strip()
    host = request.form.get('langfuse_host', '').strip()
    if pk:
        key_obj.langfuse_public_key = encrypt_value(pk)
    if sk:
        key_obj.langfuse_secret_key = encrypt_value(sk)
    if host:
        key_obj.langfuse_host = host

    # Sync today's IST usage history row (if present) with the newly saved limits & severity
    today_ist = datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).date()
    today_row = LangfuseUsageHistory.query.filter_by(
        key_id=key_obj.id,
        usage_date=today_ist,
        window=key_obj.langfuse_window,
    ).first()
    if today_row:
        from app.services.langfuse_metrics_service import compute_severity
        today_row.warning_limit = key_obj.langfuse_warning_limit
        today_row.alert_limit = key_obj.langfuse_alert_limit
        today_row.severity = compute_severity(key_obj, today_row.spend)
        key_obj.langfuse_last_severity = today_row.severity

    db.session.commit()
    log_audit(
        action='LANGFUSE_MONITOR_UPDATED',
        resource_type='APIKey',
        resource_id=key_obj.id,
        details=f"Updated Langfuse monitor limits for '{key_obj.name}' ({key_obj.environment}): warn={key_obj.langfuse_warning_limit}, alert={key_obj.langfuse_alert_limit}, window={key_obj.langfuse_window}",
        user=current_user,
    )
    flash(f"Langfuse monitor policy saved for '{key_obj.name}' ({key_obj.environment}).", 'success')
    return redirect(url_for('langfuse.index'))


@langfuse_bp.route('/keys/<int:key_id>/sync', methods=['POST'])
@login_required
def sync_key_spend(key_id):
    key_obj = db.get_or_404(APIKeyMetadata, key_id)
    ok, result = sync_key_usage(key_obj)
    if not ok:
        flash(f"Sync failed for '{key_obj.name}': {result}", 'warning')
        return redirect(url_for('langfuse.index'))

    flash(
        f"Synced '{key_obj.name}': {format_usd(result['spend'])} ({WINDOW_LABELS.get(result['window'], '1d')}) — {result['severity']}.",
        'success',
    )
    return redirect(url_for('langfuse.index'))


@langfuse_bp.route('/sync-all', methods=['POST'])
@login_required
def sync_all_spend():
    count = sync_all_langfuse_keys()
    flash(f"Auto-synced live spend for {count} key(s) and updated daily usage history.", 'success' if count else 'info')
    return redirect(url_for('langfuse.index'))


@langfuse_bp.route('/apps/<int:app_id>/secret', methods=['POST'])
@login_required
@admin_required
def update_app_secret(app_id):
    app_obj = db.get_or_404(Application, app_id)
    secret = request.form.get('langfuse_webhook_secret', '').strip()

    app_obj.langfuse_webhook_secret = encrypt_value(secret) if secret else None
    db.session.commit()

    log_audit(
        action='LANGFUSE_SECRET_UPDATED',
        resource_type='Application',
        resource_id=app_obj.id,
        details=f"{'Updated' if secret else 'Cleared'} Langfuse webhook secret for '{app_obj.name}'",
        user=current_user,
    )
    flash(
        f"Langfuse webhook secret {'saved' if secret else 'cleared'} for '{app_obj.name}'.",
        'success' if secret else 'info',
    )
    return redirect(url_for('langfuse.index'))


@langfuse_bp.route('/alerts/<int:alert_id>/acknowledge', methods=['POST'])
@login_required
def acknowledge_alert(alert_id):
    alert = db.get_or_404(LangfuseAlertLog, alert_id)
    alert.is_acknowledged = True
    alert.acknowledged_by = current_user.username
    alert.acknowledged_at = datetime.now(timezone.utc)
    db.session.commit()

    log_audit(
        action='LANGFUSE_ALERT_ACKNOWLEDGED',
        resource_type='LangfuseAlert',
        resource_id=alert.id,
        details=f"Acknowledged Langfuse alert '{alert.project_name} - {alert.event}'",
        user=current_user,
    )
    flash('Langfuse alert acknowledged.', 'info')
    return redirect(request.referrer or url_for('langfuse.index'))
