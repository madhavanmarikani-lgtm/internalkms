from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from app.auth.decorators import admin_required
from app.extensions import db
from app.models import APIKeyMetadata, Application, LangfuseAlertLog, LangfuseUsageHistory
from app.services.audit_service import log_audit
from app.services.crypto_service import encrypt_value
from app.services.langfuse_metrics_service import WINDOW_LABELS, sync_all_langfuse_keys, sync_key_usage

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
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    total_alerts = LangfuseAlertLog.query.count()
    unack_alerts = LangfuseAlertLog.query.filter_by(is_acknowledged=False).count()
    alerts_today = LangfuseAlertLog.query.filter(LangfuseAlertLog.received_at >= today_start).count()
    configured_keys = sum(
        1
        for k in active_keys
        if k.langfuse_webhook_secret
        or (k.application and k.application.langfuse_webhook_secret)
        or global_secret_set
    )

    # Build per-key webhook cards (covers UAT & Production separately)
    key_cards = []
    for k in active_keys:
        latest_alert = k.langfuse_alerts.order_by(LangfuseAlertLog.received_at.desc()).first()
        key_unack = k.langfuse_alerts.filter_by(is_acknowledged=False).count()
        has_custom = bool(k.langfuse_webhook_secret)
        has_app_secret = bool(k.application and k.application.langfuse_webhook_secret)
        has_api_creds = bool(k.application and k.application.langfuse_public_key and k.application.langfuse_secret_key)
        key_cards.append({
            'key': k,
            'webhook_url': f"{base_url}/webhooks/langfuse/key/{k.id}",
            'has_custom_secret': has_custom,
            'has_any_secret': bool(has_custom or has_app_secret or global_secret_set),
            'has_api_creds': has_api_creds,
            'window_label': WINDOW_LABELS.get(k.langfuse_window or '1d', 'Daily (1d)'),
            'latest_alert': latest_alert,
            'unack_count': key_unack,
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
        total_sp = round(entry['total_spend'], 6)
        monthly_summary.append({
            'key': entry['key'],
            'key_id': entry['key_id'],
            'days_tracked': days_count,
            'total_spend': total_sp,
            'avg_daily': round(total_sp / days_count, 6) if days_count else 0.0,
        })
    monthly_summary.sort(key=lambda x: x['total_spend'], reverse=True)
    monthly_total_spend = round(sum(item['total_spend'] for item in monthly_summary), 6)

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
        generic_webhook_url=f"{base_url}/webhooks/langfuse",
        current_app_filter=app_filter,
        current_env=env_filter,
        current_event=event_filter,
        current_status=status_filter,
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

    if key_obj.application:
        pk = request.form.get('langfuse_public_key', '').strip()
        sk = request.form.get('langfuse_secret_key', '').strip()
        host = request.form.get('langfuse_host', '').strip()
        if pk:
            key_obj.application.langfuse_public_key = encrypt_value(pk)
        if sk:
            key_obj.application.langfuse_secret_key = encrypt_value(sk)
        if host:
            key_obj.application.langfuse_host = host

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
        f"Synced '{key_obj.name}': ${result['spend']:.4f} ({WINDOW_LABELS.get(result['window'], '1d')}) — {result['severity']}.",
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
