from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from flask import Blueprint, jsonify, render_template, request, url_for
from flask_login import login_required, current_user
from sqlalchemy import func
from app.extensions import db
from app.models import APIKeyMetadata, Application, ExpiryAlert, AuditLog, KeyRotationLog, LangfuseAlertLog, LangfuseUsageHistory
from app.services.catalog_service import get_active_providers
from app.services.expiry_service import check_and_update_expiry_statuses

dashboard_bp = Blueprint('dashboard', __name__)

@dashboard_bp.route('/')
@dashboard_bp.route('/dashboard')
@login_required
def index():
    # Sync expiry statuses on dashboard visit
    check_and_update_expiry_statuses()
    
    total_keys = APIKeyMetadata.query.count()
    active_keys = APIKeyMetadata.query.filter_by(status='Active').count()
    expiring_soon_keys = APIKeyMetadata.query.filter_by(status='Expiring Soon').count()
    expired_keys = APIKeyMetadata.query.filter_by(status='Expired').count()
    revoked_keys = APIKeyMetadata.query.filter_by(status='Revoked').count()
    total_apps = Application.query.count()
    
    unacked_alerts_count = ExpiryAlert.query.filter_by(is_acknowledged=False).count()
    
    # Provider breakdown for Chart.js
    provider_counts = db.session.query(
        APIKeyMetadata.provider, func.count(APIKeyMetadata.id)
    ).group_by(APIKeyMetadata.provider).all()
    
    provider_labels = [p[0] for p in provider_counts]
    provider_data = [p[1] for p in provider_counts]
    
    # Environment breakdown for Chart.js
    env_counts = db.session.query(
        APIKeyMetadata.environment, func.count(APIKeyMetadata.id)
    ).group_by(APIKeyMetadata.environment).all()
    
    env_labels = [e[0] for e in env_counts]
    env_data = [e[1] for e in env_counts]
    
    # Keys due for rotation soon (within 30 days) or overdue
    now = datetime.now(timezone.utc)
    in_7_days = now + timedelta(days=7)
    in_30_days = now + timedelta(days=30)
    
    # 7-day expiring keys
    expiring_7d = APIKeyMetadata.query.filter(
        APIKeyMetadata.status != 'Revoked',
        APIKeyMetadata.expires_at != None,
        APIKeyMetadata.expires_at <= in_7_days,
        APIKeyMetadata.expires_at >= now
    ).order_by(APIKeyMetadata.expires_at.asc()).all()

    # All keys for clean dashboard list
    all_keys = APIKeyMetadata.query.order_by(APIKeyMetadata.created_at.desc()).all()
    
    upcoming_rotations = APIKeyMetadata.query.filter(
        APIKeyMetadata.status != 'Revoked',
        APIKeyMetadata.next_rotation_at != None,
        APIKeyMetadata.next_rotation_at <= in_30_days
    ).order_by(APIKeyMetadata.next_rotation_at.asc()).limit(5).all()
    
    # Critical alerts
    critical_alerts = ExpiryAlert.query.filter_by(is_acknowledged=False).order_by(
        ExpiryAlert.triggered_at.desc()
    ).limit(5).all()
    
    # Recent audit logs (Admin only)
    recent_audits = (
        AuditLog.query.order_by(AuditLog.timestamp.desc()).limit(7).all()
        if current_user.is_admin
        else []
    )
    
    # Monthly budget sum
    budget_sum = db.session.query(func.sum(APIKeyMetadata.monthly_budget_limit)).scalar() or 0.0

    # Current IST month Langfuse Spend & Daily Trend
    ist_today = now.astimezone(ZoneInfo('Asia/Kolkata')).date()
    month_start = date(ist_today.year, ist_today.month, 1)
    next_month_start = date(ist_today.year + 1, 1, 1) if ist_today.month == 12 else date(ist_today.year, ist_today.month + 1, 1)
    prev_month_start = date(ist_today.year - 1, 12, 1) if ist_today.month == 1 else date(ist_today.year, ist_today.month - 1, 1)

    curr_usage_rows = (
        LangfuseUsageHistory.query
        .filter(
            LangfuseUsageHistory.window == '1d',
            LangfuseUsageHistory.usage_date >= month_start,
            LangfuseUsageHistory.usage_date < next_month_start,
        )
        .order_by(LangfuseUsageHistory.usage_date.asc())
        .all()
    )
    prev_usage_total = (
        db.session.query(func.sum(LangfuseUsageHistory.spend))
        .filter(
            LangfuseUsageHistory.window == '1d',
            LangfuseUsageHistory.usage_date >= prev_month_start,
            LangfuseUsageHistory.usage_date < month_start,
        )
        .scalar()
        or 0.0
    )

    daily_spend_map = {}
    app_spend_map = {}
    monthly_spend_total = 0.0
    app_names_by_id = {a.id: a.name for a in Application.query.all()}

    for row in curr_usage_rows:
        sp = float(row.spend or 0.0)
        monthly_spend_total += sp
        d_str = row.usage_date.strftime('%Y-%m-%d')
        daily_spend_map[d_str] = daily_spend_map.get(d_str, 0.0) + sp
        app_id = row.application_id or (row.key_metadata.application_id if row.key_metadata else None)
        app_label = app_names_by_id.get(app_id, 'Standalone')
        app_spend_map[app_label] = app_spend_map.get(app_label, 0.0) + sp

    daily_spend_labels = sorted(daily_spend_map.keys())
    daily_spend_values = [float(daily_spend_map[d]) for d in daily_spend_labels]

    mom_spend_pct = None
    if prev_usage_total and float(prev_usage_total) > 0:
        mom_spend_pct = round(((monthly_spend_total - float(prev_usage_total)) / float(prev_usage_total)) * 100.0, 1)

    top_spending_apps = sorted(
        [
            {
                'name': name,
                'spend': sp,
                'share_pct': round((sp / monthly_spend_total * 100.0), 1) if monthly_spend_total > 0 else 0.0,
            }
            for name, sp in app_spend_map.items()
            if sp > 0
        ],
        key=lambda x: x['spend'],
        reverse=True,
    )[:5]

    recent_langfuse_alerts = LangfuseAlertLog.query.order_by(LangfuseAlertLog.received_at.desc()).limit(5).all()

    return render_template(
        'dashboard.html',
        total_keys=total_keys,
        active_keys=active_keys,
        expiring_soon_keys=expiring_soon_keys,
        expired_keys=expired_keys,
        revoked_keys=revoked_keys,
        total_apps=total_apps,
        unacked_alerts_count=unacked_alerts_count,
        budget_sum=budget_sum,
        provider_labels=provider_labels,
        provider_data=provider_data,
        env_labels=env_labels,
        env_data=env_data,
        upcoming_rotations=upcoming_rotations,
        critical_alerts=critical_alerts,
        recent_audits=recent_audits,
        expiring_7d=expiring_7d,
        all_keys=all_keys,
        current_month=ist_today.strftime('%Y-%m'),
        monthly_spend_total=monthly_spend_total,
        mom_spend_pct=mom_spend_pct,
        daily_spend_labels=daily_spend_labels,
        daily_spend_values=daily_spend_values,
        top_spending_apps=top_spending_apps,
        recent_langfuse_alerts=recent_langfuse_alerts,
    )


@dashboard_bp.route('/api/quick-search', methods=['GET'])
@login_required
def quick_search():
    q = (request.args.get('q') or '').strip()
    q_lower = q.lower()

    all_pages = [
        {'title': 'Dashboard', 'subtitle': 'Overview & key status', 'url': url_for('dashboard.index'), 'icon': 'layout-dashboard', 'admin_only': False},
        {'title': 'API Keys Inventory', 'subtitle': 'Manage & search API keys', 'url': url_for('api_keys.index'), 'icon': 'key-round', 'admin_only': False},
        {'title': 'Applications', 'subtitle': 'Registered apps & environments', 'url': url_for('applications.index'), 'icon': 'layers', 'admin_only': False},
        {'title': 'Key Rotation', 'subtitle': 'Rotate expiring keys', 'url': url_for('rotation.index'), 'icon': 'refresh-cw', 'admin_only': True},
        {'title': 'Expiry Alerts', 'subtitle': 'Upcoming & overdue expiries', 'url': url_for('alerts.index'), 'icon': 'bell-ring', 'admin_only': False},
        {'title': 'Langfuse Usage', 'subtitle': 'Spend dashboard & MoM charts', 'url': url_for('langfuse.dashboard'), 'icon': 'bar-chart-3', 'admin_only': False},
        {'title': 'Langfuse Alerts', 'subtitle': 'Webhooks & daily spend alerts', 'url': url_for('langfuse.index'), 'icon': 'webhook', 'admin_only': False},
        {'title': 'Audit Logs', 'subtitle': 'Security & activity trail', 'url': url_for('audit.index'), 'icon': 'file-text', 'admin_only': True},
        {'title': 'User Management', 'subtitle': 'Manage KMS users & roles', 'url': url_for('admin.users'), 'icon': 'users', 'admin_only': True},
        {'title': 'Email Monitoring', 'subtitle': 'SMTP & alert delivery logs', 'url': url_for('admin.email_monitoring'), 'icon': 'mail', 'admin_only': True},
        {'title': 'Database Browser', 'subtitle': 'Inspect tables & records', 'url': url_for('admin.database'), 'icon': 'database', 'admin_only': True},
        {'title': 'Admin Settings', 'subtitle': 'Sync schedule & system config', 'url': url_for('admin.settings'), 'icon': 'settings', 'admin_only': True},
    ]
    pages = [
        {k: v for k, v in p.items() if k != 'admin_only'}
        for p in all_pages
        if (not p['admin_only'] or current_user.is_admin)
        and (not q_lower or q_lower in p['title'].lower() or q_lower in p['subtitle'].lower())
    ][:6]

    app_q = Application.query
    if q:
        term = f"%{q}%"
        app_q = app_q.filter((Application.name.ilike(term)) | (Application.owner_team.ilike(term)))
    applications = [
        {
            'title': a.name,
            'subtitle': f"{a.environment} • {a.owner_team}",
            'url': url_for('api_keys.index', application_id=a.id),
            'icon': 'layers',
        }
        for a in app_q.order_by(Application.name.asc()).limit(6).all()
    ]

    key_q = APIKeyMetadata.query
    if q:
        term = f"%{q}%"
        key_q = key_q.filter(
            (APIKeyMetadata.name.ilike(term)) |
            (APIKeyMetadata.provider.ilike(term)) |
            (APIKeyMetadata.owner_name.ilike(term)) |
            (APIKeyMetadata.allowed_models.ilike(term))
        )
    keys = [
        {
            'title': k.name,
            'subtitle': f"{k.provider} • {k.environment} • {k.owner_name}",
            'url': url_for('api_keys.detail', key_id=k.id),
            'icon': 'key-round',
        }
        for k in key_q.order_by(APIKeyMetadata.created_at.desc()).limit(8).all()
    ]

    providers = [
        {
            'title': p,
            'subtitle': 'Filter API keys by provider',
            'url': url_for('api_keys.index', provider=p),
            'icon': 'cpu',
        }
        for p in get_active_providers()
        if not q_lower or q_lower in p.lower()
    ][:5]

    return jsonify({
        'pages': pages,
        'applications': applications,
        'keys': keys,
        'providers': providers,
    })
