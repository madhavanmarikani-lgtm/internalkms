import csv
import io
from datetime import datetime, timezone, timedelta
from flask import Blueprint, render_template, request, redirect, url_for, flash, Response
from flask_login import login_required, current_user
from app.extensions import db
from app.models import APIKeyMetadata, Application, KeyRotationLog, ExpiryAlert, LangfuseAlertLog, LangfuseModelUsage, LangfuseUsageHistory
from app.auth.decorators import admin_required
from app.services.audit_service import log_audit
from app.services.catalog_service import get_active_providers, get_provider_fields_map, get_provider_models_map
from app.services.crypto_service import encrypt_value

api_keys_bp = Blueprint('api_keys', __name__, url_prefix='/api-keys')

ENVIRONMENTS = ['Production', 'UAT']


def _get_or_create_application(app_name, environment='Production'):
    if not app_name:
        return None
    existing = Application.query.filter(Application.name.ilike(app_name)).first()
    if existing:
        return existing
    new_app = Application(
        name=app_name,
        environment=environment,
        owner_team='Engineering',
        contact_email='',
        status='Active'
    )
    db.session.add(new_app)
    db.session.flush()
    return new_app


@api_keys_bp.route('', methods=['GET'])
@login_required
def index():
    provider_filter = request.args.get('provider', '').strip()
    env_filter = request.args.get('environment', '').strip()
    status_filter = request.args.get('status', '').strip()
    app_filter = request.args.get('application_id', '').strip()
    search_query = request.args.get('q', '').strip()
    
    query = APIKeyMetadata.query
    
    if provider_filter:
        query = query.filter(APIKeyMetadata.provider == provider_filter)
    if env_filter:
        query = query.filter(APIKeyMetadata.environment == env_filter)
    if status_filter:
        query = query.filter(APIKeyMetadata.status == status_filter)
    if app_filter and app_filter.isdigit():
        query = query.filter(APIKeyMetadata.application_id == int(app_filter))
    if search_query:
        term = f"%{search_query}%"
        query = query.filter(
            (APIKeyMetadata.name.ilike(term)) |
            (APIKeyMetadata.owner_name.ilike(term)) |
            (APIKeyMetadata.allowed_models.ilike(term))
        )
        
    keys = query.order_by(APIKeyMetadata.created_at.desc()).all()
    applications = Application.query.order_by(Application.name.asc()).all()
    
    return render_template(
        'api_keys/index.html',
        keys=keys,
        applications=applications,
        providers=get_active_providers(),
        environments=ENVIRONMENTS,
        current_provider=provider_filter,
        current_env=env_filter,
        current_status=status_filter,
        current_app=app_filter,
        search_query=search_query
    )


@api_keys_bp.route('/new', methods=['GET', 'POST'])
@login_required
@admin_required
def create():
    applications = Application.query.order_by(Application.name.asc()).all()
    providers = get_active_providers()
    provider_models_map = get_provider_models_map()
    provider_fields_map = get_provider_fields_map()
    now = datetime.now(timezone.utc)
    default_expiry_date = (now + timedelta(days=30)).strftime('%Y-%m-%d')
    
    if request.method == 'POST':
        app_name = request.form.get('application_name', '').strip()
        environment = request.form.get('environment', 'Production').strip()
        provider = request.form.get('provider', '').strip()
        
        project_name = request.form.get('project_name', '').strip()
        provider_key_id = request.form.get('provider_key_id', '').strip()
        workspace_id = request.form.get('workspace_id', '').strip()
        
        name = request.form.get('name', '').strip()
        owner_name = request.form.get('owner_name', '').strip()
        allowed_models = request.form.get('allowed_models', 'gpt-4o').strip()
        
        # Backend validation
        if not app_name or not name or not provider or not owner_name:
            flash('Please fill in all required fields (Application, Environment, AI Provider, Key Name, Owner).', 'danger')
            return render_template(
                'api_keys/form.html',
                action='Create',
                applications=applications,
                providers=providers,
                provider_models_map=provider_models_map,
                provider_fields_map=provider_fields_map,
                environments=ENVIRONMENTS,
                default_expiry_date=default_expiry_date,
                key=None
            )
            
        app_obj = _get_or_create_application(app_name, environment)
        
        no_expiry = bool(request.form.get('no_expiry'))
        # Expiry date is strictly 30 days from creation date unless Client-Managed (No Expiry)
        expires_at = None if no_expiry else (now + timedelta(days=30))
        next_rotation = None if no_expiry else (now + timedelta(days=30))

        new_key = APIKeyMetadata(
            name=name,
            provider=provider,
            key_identifier='',
            environment=environment,
            application_id=app_obj.id if app_obj else None,
            openai_project=encrypt_value(project_name) if project_name else None,
            provider_key_id=encrypt_value(provider_key_id) if provider_key_id else None,
            workspace_id=encrypt_value(workspace_id) if workspace_id else None,
            owner_name=owner_name,
            owner_email=f"{owner_name.lower().replace(' ', '.')}@company.com",
            team="AI Operations",
            allowed_models=allowed_models or 'All',
            reason=None,
            rotation_interval_days=0 if no_expiry else 30,
            last_rotated_at=now,
            next_rotation_at=next_rotation,
            expires_at=expires_at,
            status='Active'
        )
        
        db.session.add(new_key)
        db.session.commit()
        
        # Log initial creation in rotation history
        init_rotation = KeyRotationLog(
            key_id=new_key.id,
            user_id=current_user.id,
            rotation_date=now,
            previous_identifier=None,
            new_identifier='Encrypted',
            reason='Initial registration',
            status='Completed'
        )
        db.session.add(init_rotation)
        db.session.commit()
        
        log_audit(
            action='KEY_CREATED',
            resource_type='APIKey',
            resource_id=new_key.id,
            details=f"Created API key '{new_key.name}' [{new_key.provider}] for {app_name}",
            user=current_user
        )
        
        exp_note = "Client-Managed (No Expiry)" if no_expiry else f"Expires on {expires_at.strftime('%Y-%m-%d')}"
        flash(f"API Key '{new_key.name}' registered successfully! {exp_note}.", 'success')
        return redirect(url_for('api_keys.index'))
        
    return render_template(
        'api_keys/form.html',
        action='Create',
        applications=applications,
        providers=providers,
        provider_models_map=provider_models_map,
        provider_fields_map=provider_fields_map,
        environments=ENVIRONMENTS,
        default_expiry_date=default_expiry_date,
        key=None
    )


@api_keys_bp.route('/<int:key_id>', methods=['GET'])
@login_required
def detail(key_id):
    key = APIKeyMetadata.query.get_or_404(key_id)
    rotations = key.rotations.order_by(KeyRotationLog.rotation_date.desc()).all()
    alerts = key.alerts.order_by(ExpiryAlert.triggered_at.desc()).all()

    # Daily usage history for this key (newest 30 entries)
    usage_rows = (
        LangfuseUsageHistory.query
        .filter_by(key_id=key.id, window='1d')
        .order_by(LangfuseUsageHistory.usage_date.desc())
        .limit(30)
        .all()
    )
    total_spend_30d = sum(float(u.spend or 0.0) for u in usage_rows)
    avg_daily_spend = (total_spend_30d / len(usage_rows)) if usage_rows else 0.0
    peak_row = max(usage_rows, key=lambda r: float(r.spend or 0.0), default=None)

    usage_summary = {
        'total_spend': total_spend_30d,
        'days_tracked': len(usage_rows),
        'avg_daily': avg_daily_spend,
        'peak_spend': float(peak_row.spend or 0.0) if peak_row else 0.0,
        'peak_date': peak_row.usage_date.strftime('%Y-%m-%d') if peak_row else '-',
    }

    def _as_utc(dt):
        if dt is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    timeline_events = []

    if key.created_at:
        timeline_events.append({
            'timestamp': _as_utc(key.created_at),
            'type': 'Created',
            'badge_class': 'bg-primary-subtle text-primary border-primary-subtle',
            'dot_class': 'bg-primary',
            'icon': 'plus-circle',
            'title': 'API Key Registered',
            'description': f"Registered by {key.owner_name} ({key.provider} • {key.environment})",
        })

    for rot in rotations:
        actor = rot.rotated_by.username if rot.rotated_by else 'System'
        timeline_events.append({
            'timestamp': _as_utc(rot.rotation_date),
            'type': 'Rotated',
            'badge_class': 'bg-success-subtle text-success border-success-subtle',
            'dot_class': 'bg-success',
            'icon': 'refresh-cw',
            'title': 'Key Rotated',
            'description': f"Rotated by {actor} — {rot.reason or 'Scheduled rotation'}",
        })

    for u in usage_rows:
        sp = float(u.spend or 0.0)
        is_spike = (avg_daily_spend > 0 and sp >= max(avg_daily_spend * 2.0, 0.01)) or (u.severity in ('WARNING', 'ALERT'))
        u_dt = datetime(u.usage_date.year, u.usage_date.month, u.usage_date.day, 23, 55, tzinfo=timezone.utc)
        if is_spike:
            timeline_events.append({
                'timestamp': u_dt,
                'type': 'Spend Spike' if u.severity == 'OK' else f'Spend {u.severity}',
                'badge_class': 'bg-danger-subtle text-danger border-danger-subtle' if (u.severity == 'ALERT' or sp >= avg_daily_spend * 2.0) else 'bg-warning-subtle text-warning border-warning-subtle',
                'dot_class': 'bg-danger' if (u.severity == 'ALERT' or sp >= avg_daily_spend * 2.0) else 'bg-warning',
                'icon': 'trending-up',
                'title': f"Spend Spike on {u.usage_date.strftime('%Y-%m-%d')}",
                'description': f"Daily spend ${sp:.6f}".rstrip('0').rstrip('.') + (f" (avg ${avg_daily_spend:.6f})".rstrip('0').rstrip('.') if avg_daily_spend > 0 else ''),
                'spend': sp,
            })
        elif sp > 0:
            timeline_events.append({
                'timestamp': u_dt,
                'type': 'Usage',
                'badge_class': 'bg-info-subtle text-info border-info-subtle',
                'dot_class': 'bg-info',
                'icon': 'activity',
                'title': f"Usage on {u.usage_date.strftime('%Y-%m-%d')}",
                'description': f"Daily spend recorded",
                'spend': sp,
            })

    for al in alerts:
        timeline_events.append({
            'timestamp': _as_utc(al.triggered_at),
            'type': 'Expiry Alert',
            'badge_class': 'bg-warning-subtle text-warning border-warning-subtle',
            'dot_class': 'bg-warning',
            'icon': 'bell-ring',
            'title': f"Expiry Alert ({al.alert_type})",
            'description': f"Status: {'Acknowledged' if al.is_acknowledged else 'Pending acknowledgement'}",
        })

    if key.expires_at and key.status != 'Revoked':
        days_left = key.days_until_expiry
        is_soon = days_left is not None and days_left <= 7
        timeline_events.append({
            'timestamp': _as_utc(key.expires_at),
            'type': 'Expired' if (days_left is not None and days_left < 0) else ('Expiring Soon' if is_soon else 'Scheduled Expiry'),
            'badge_class': 'bg-danger-subtle text-danger border-danger-subtle' if is_soon else 'bg-secondary-subtle text-secondary border-secondary-subtle',
            'dot_class': 'bg-danger' if is_soon else 'bg-secondary',
            'icon': 'clock',
            'title': f"{'Expired' if (days_left is not None and days_left < 0) else 'Expires'} on {key.expires_at.strftime('%Y-%m-%d')}",
            'description': f"{abs(days_left)} day(s) {'ago' if (days_left is not None and days_left < 0) else 'remaining'}" if days_left is not None else 'Expiry scheduled',
        })

    timeline_events.sort(key=lambda e: e['timestamp'], reverse=True)

    return render_template(
        'api_keys/detail.html',
        key=key,
        rotations=rotations,
        alerts=alerts,
        usage_summary=usage_summary,
        timeline_events=timeline_events,
    )


@api_keys_bp.route('/<int:key_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit(key_id):
    key = APIKeyMetadata.query.get_or_404(key_id)
    applications = Application.query.order_by(Application.name.asc()).all()
    providers = get_active_providers()
    provider_models_map = get_provider_models_map()
    provider_fields_map = get_provider_fields_map()
    default_expiry_date = key.expires_at.strftime('%Y-%m-%d') if key.expires_at else ''
    
    if request.method == 'POST':
        app_name = request.form.get('application_name', '').strip()
        if app_name:
            app_obj = _get_or_create_application(app_name, request.form.get('environment', key.environment))
            key.application_id = app_obj.id if app_obj else None
            
        key.environment = request.form.get('environment', key.environment).strip()
        key.provider = request.form.get('provider', key.provider).strip()
        key.name = request.form.get('name', key.name).strip()
        key.owner_name = request.form.get('owner_name', key.owner_name).strip() or key.owner_name
        key.allowed_models = request.form.get('allowed_models', key.allowed_models or 'All').strip()
        key.status = request.form.get('status', key.status)
        
        project_name = request.form.get('project_name', '').strip()
        provider_key_id = request.form.get('provider_key_id', '').strip()
        workspace_id = request.form.get('workspace_id', '').strip()
        
        key.openai_project = encrypt_value(project_name) if project_name else None
        key.provider_key_id = encrypt_value(provider_key_id) if provider_key_id else None
        key.workspace_id = encrypt_value(workspace_id) if workspace_id else None

        no_expiry = bool(request.form.get('no_expiry'))
        if no_expiry:
            key.expires_at = None
            key.next_rotation_at = None
            key.rotation_interval_days = 0
        elif key.expires_at is None:
            now = datetime.now(timezone.utc)
            key.expires_at = now + timedelta(days=30)
            key.next_rotation_at = now + timedelta(days=30)
            key.rotation_interval_days = 30

        db.session.commit()
        
        log_audit(
            action='KEY_UPDATED',
            resource_type='APIKey',
            resource_id=key.id,
            details=f"Updated API key '{key.name}' [{key.provider}]",
            user=current_user
        )
        
        flash(f"API Key '{key.name}' updated successfully.", 'success')
        return redirect(url_for('api_keys.index'))
        
    return render_template(
        'api_keys/form.html',
        action='Edit',
        applications=applications,
        providers=providers,
        provider_models_map=provider_models_map,
        provider_fields_map=provider_fields_map,
        environments=ENVIRONMENTS,
        default_expiry_date=default_expiry_date,
        key=key
    )


@api_keys_bp.route('/<int:key_id>/revoke', methods=['POST'])
@login_required
@admin_required
def revoke(key_id):
    key = APIKeyMetadata.query.get_or_404(key_id)
    key.status = 'Revoked'
    db.session.commit()
    
    log_audit(
        action='KEY_REVOKED',
        resource_type='APIKey',
        resource_id=key.id,
        details=f"Revoked API key '{key.name}' [{key.provider}]",
        user=current_user
    )
    flash(f"API Key '{key.name}' status has been marked as Revoked.", 'warning')
    return redirect(request.referrer or url_for('api_keys.index'))


@api_keys_bp.route('/bulk-update', methods=['POST'])
@login_required
@admin_required
def bulk_update():
    raw_ids = request.form.getlist('key_ids')
    key_ids = [int(k) for k in raw_ids if str(k).strip().isdigit()]
    if not key_ids:
        flash('Please select at least one API key.', 'warning')
        return redirect(url_for('api_keys.index'))

    keys = APIKeyMetadata.query.filter(APIKeyMetadata.id.in_(key_ids)).all()
    if not keys:
        flash('No matching API keys found.', 'warning')
        return redirect(url_for('api_keys.index'))

    bulk_action = request.form.get('bulk_action', '').strip()
    now = datetime.now(timezone.utc)
    updated_count = 0

    if bulk_action == 'update_expiry':
        no_expiry = bool(request.form.get('bulk_no_expiry'))
        expiry_str = request.form.get('bulk_expires_at', '').strip()
        if no_expiry:
            for k in keys:
                k.expires_at = None
                k.next_rotation_at = None
                k.rotation_interval_days = 0
                if k.status in ('Expired', 'Expiring Soon'):
                    k.status = 'Active'
                updated_count += 1
            detail_msg = f"Bulk set {updated_count} key(s) to Client-Managed (No Expiry)"
        else:
            try:
                parsed_date = datetime.strptime(expiry_str, '%Y-%m-%d').replace(tzinfo=timezone.utc)
            except ValueError:
                flash('Please enter a valid expiry date (YYYY-MM-DD).', 'danger')
                return redirect(url_for('api_keys.index'))

            days_diff = (parsed_date.date() - now.date()).days
            for k in keys:
                k.expires_at = parsed_date
                k.next_rotation_at = parsed_date
                if k.rotation_interval_days == 0:
                    k.rotation_interval_days = 30
                if k.status != 'Revoked':
                    if days_diff < 0:
                        k.status = 'Expired'
                    elif days_diff <= 7:
                        k.status = 'Expiring Soon'
                    else:
                        k.status = 'Active'
                updated_count += 1
            detail_msg = f"Bulk updated expiry date to {expiry_str} for {updated_count} key(s)"

    elif bulk_action == 'assign_owner':
        new_owner = request.form.get('bulk_owner_name', '').strip()
        new_team = request.form.get('bulk_team', '').strip()
        if not new_owner and not new_team:
            flash('Provide an Owner Name or Team to assign.', 'warning')
            return redirect(url_for('api_keys.index'))
        for k in keys:
            if new_owner:
                k.owner_name = new_owner
                k.owner_email = f"{new_owner.lower().replace(' ', '.')}@company.com"
            if new_team:
                k.team = new_team
            updated_count += 1
        detail_msg = f"Bulk assigned owner/team ({new_owner or 'unchanged'} / {new_team or 'unchanged'}) for {updated_count} key(s)"

    else:
        flash('Invalid bulk action.', 'danger')
        return redirect(url_for('api_keys.index'))

    db.session.commit()
    log_audit(
        action='KEY_BULK_UPDATED',
        resource_type='APIKey',
        resource_id=None,
        details=detail_msg,
        user=current_user,
    )
    flash(detail_msg + '.', 'success')
    return redirect(url_for('api_keys.index'))


@api_keys_bp.route('/export-csv', methods=['GET'])
@login_required
def export_csv():
    provider_filter = request.args.get('provider', '').strip()
    env_filter = request.args.get('environment', '').strip()
    status_filter = request.args.get('status', '').strip()
    app_filter = request.args.get('application_id', '').strip()
    search_query = request.args.get('q', '').strip()
    ids_raw = request.args.get('ids', '').strip()

    query = APIKeyMetadata.query
    if ids_raw:
        id_list = [int(x) for x in ids_raw.split(',') if x.strip().isdigit()]
        if id_list:
            query = query.filter(APIKeyMetadata.id.in_(id_list))
    if provider_filter:
        query = query.filter(APIKeyMetadata.provider == provider_filter)
    if env_filter:
        query = query.filter(APIKeyMetadata.environment == env_filter)
    if status_filter:
        query = query.filter(APIKeyMetadata.status == status_filter)
    if app_filter and app_filter.isdigit():
        query = query.filter(APIKeyMetadata.application_id == int(app_filter))
    if search_query:
        term = f"%{search_query}%"
        query = query.filter(
            (APIKeyMetadata.name.ilike(term)) |
            (APIKeyMetadata.owner_name.ilike(term)) |
            (APIKeyMetadata.allowed_models.ilike(term))
        )

    keys = query.order_by(APIKeyMetadata.created_at.desc()).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        'id', 'name', 'application', 'environment', 'provider',
        'owner_name', 'owner_email', 'team', 'allowed_models',
        'status', 'expires_at', 'last_rotated_at', 'rotation_interval_days'
    ])
    for k in keys:
        writer.writerow([
            k.id,
            k.name,
            k.application.name if k.application else 'Standalone',
            k.environment,
            k.provider,
            k.owner_name,
            k.owner_email or '',
            k.team or '',
            k.allowed_models or '',
            k.status,
            k.expires_at.strftime('%Y-%m-%d') if k.expires_at else 'none',
            k.last_rotated_at.strftime('%Y-%m-%d') if k.last_rotated_at else '',
            k.rotation_interval_days,
        ])

    filename = f"api_keys_export_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.csv"
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )


@api_keys_bp.route('/import-csv', methods=['POST'])
@login_required
@admin_required
def import_csv():
    file = request.files.get('csv_file')
    if not file or not file.filename:
        flash('Please select a CSV file to import.', 'danger')
        return redirect(url_for('api_keys.index'))

    try:
        raw_text = file.read().decode('utf-8-sig')
    except UnicodeDecodeError:
        flash('CSV file must be UTF-8 encoded.', 'danger')
        return redirect(url_for('api_keys.index'))

    reader = csv.DictReader(io.StringIO(raw_text))
    if not reader.fieldnames:
        flash('CSV file is empty or missing headers.', 'danger')
        return redirect(url_for('api_keys.index'))

    now = datetime.now(timezone.utc)
    created_count = 0
    skipped_count = 0

    for row in reader:
        norm = {(k or '').strip().lower(): (v or '').strip() for k, v in row.items()}
        name = norm.get('name', '')
        provider = norm.get('provider', '')
        app_name = norm.get('application', '') or norm.get('application_name', '')
        owner_name = norm.get('owner_name', '') or norm.get('owner', '')

        if not name or not provider or not owner_name:
            skipped_count += 1
            continue

        environment = norm.get('environment', 'Production') or 'Production'
        if environment not in ENVIRONMENTS:
            environment = 'Production'

        app_obj = _get_or_create_application(app_name, environment) if app_name else None

        exp_raw = norm.get('expires_at', '')
        if exp_raw.lower() in ('none', 'no_expiry', 'client-managed', '-'):
            expires_at = None
            next_rotation = None
            rot_days = 0
        elif exp_raw:
            try:
                expires_at = datetime.strptime(exp_raw, '%Y-%m-%d').replace(tzinfo=timezone.utc)
                next_rotation = expires_at
                rot_days = 30
            except ValueError:
                expires_at = now + timedelta(days=30)
                next_rotation = expires_at
                rot_days = 30
        else:
            expires_at = now + timedelta(days=30)
            next_rotation = expires_at
            rot_days = 30

        new_key = APIKeyMetadata(
            name=name,
            provider=provider,
            key_identifier='',
            environment=environment,
            application_id=app_obj.id if app_obj else None,
            owner_name=owner_name,
            owner_email=norm.get('owner_email', '') or f"{owner_name.lower().replace(' ', '.')}@company.com",
            team=norm.get('team', '') or 'AI Operations',
            allowed_models=norm.get('allowed_models', '') or 'All',
            rotation_interval_days=rot_days,
            last_rotated_at=now,
            next_rotation_at=next_rotation,
            expires_at=expires_at,
            status=norm.get('status', 'Active') or 'Active',
        )
        db.session.add(new_key)
        db.session.flush()
        db.session.add(KeyRotationLog(
            key_id=new_key.id,
            user_id=current_user.id,
            rotation_date=now,
            previous_identifier=None,
            new_identifier='Encrypted',
            reason='Bulk CSV import',
            status='Completed',
        ))
        created_count += 1

    db.session.commit()
    if created_count > 0:
        log_audit(
            action='KEY_BULK_IMPORTED',
            resource_type='APIKey',
            resource_id=None,
            details=f"Bulk imported {created_count} API key(s) from CSV (skipped {skipped_count})",
            user=current_user,
        )
        flash(f"Imported {created_count} API key(s) successfully" + (f" ({skipped_count} row(s) skipped)." if skipped_count else "."), 'success')
    else:
        flash('No valid rows found in CSV. Required columns: name, provider, owner_name.', 'warning')

    return redirect(url_for('api_keys.index'))


@api_keys_bp.route('/<int:key_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete(key_id):
    key = APIKeyMetadata.query.get_or_404(key_id)
    key_name = key.name
    LangfuseModelUsage.query.filter_by(key_id=key.id).delete()
    LangfuseUsageHistory.query.filter_by(key_id=key.id).delete()
    LangfuseAlertLog.query.filter_by(key_id=key.id).update({'key_id': None})
    db.session.delete(key)
    db.session.commit()
    
    log_audit(
        action='KEY_DELETED',
        resource_type='APIKey',
        resource_id=key_id,
        details=f"Deleted API key '{key_name}'",
        user=current_user
    )
    flash(f"API Key '{key_name}' deleted.", 'info')
    return redirect(url_for('api_keys.index'))
