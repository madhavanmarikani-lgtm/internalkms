import json
import smtplib
import urllib.error
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from flask import current_app, render_template


def _is_brevo_configured():
    cfg = current_app.config
    sender = cfg.get('BREVO_SENDER_EMAIL') or cfg.get('SMTP_FROM_EMAIL') or cfg.get('SMTP_USER')
    return bool(cfg.get('BREVO_API_KEY') and sender and get_alert_recipients())


def is_smtp_configured():
    if _is_brevo_configured():
        return True
    cfg = current_app.config
    return bool(
        cfg.get('SMTP_HOST')
        and cfg.get('SMTP_USER')
        and cfg.get('SMTP_PASSWORD')
        and get_alert_recipients()
    )


def get_alert_recipients():
    from app.models import SystemSetting
    db_recipients = SystemSetting.get_value('alert_recipient_emails', '').strip()
    raw = db_recipients if db_recipients else current_app.config.get('ALERT_RECIPIENT_EMAILS', '')
    return [e.strip() for e in raw.split(',') if e.strip()]


def _send_via_brevo(api_key, sender_email, sender_name, to_list, subject, html_body, text_body=None):
    payload = {
        'sender': {'name': sender_name or 'AI Key Manager', 'email': sender_email},
        'to': [{'email': addr} for addr in to_list],
        'subject': subject,
        'htmlContent': html_body,
    }
    if text_body:
        payload['textContent'] = text_body

    req = urllib.request.Request(
        'https://api.brevo.com/v3/smtp/email',
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'accept': 'application/json',
            'api-key': api_key,
            'content-type': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode('utf-8', errors='replace')
        raise RuntimeError(f"Brevo API error ({exc.code}): {err_body}") from exc


def send_smtp_email(subject, html_body, text_body=None, recipients=None, key_id=None, key_name=None, trigger_type='Alert'):
    """
    Sends an email using Brevo HTTPS API (when BREVO_API_KEY is configured) or SMTP
    from .env / app.config and records the attempt in EmailLog.
    Returns (success: bool, message: str).
    """
    from app.extensions import db
    from app.models import EmailLog

    cfg = current_app.config
    brevo_key = cfg.get('BREVO_API_KEY')
    brevo_sender = cfg.get('BREVO_SENDER_EMAIL') or cfg.get('SMTP_FROM_EMAIL') or cfg.get('SMTP_USER')
    brevo_sender_name = cfg.get('BREVO_SENDER_NAME', 'AI Key Manager')

    host = cfg.get('SMTP_HOST')
    port = int(cfg.get('SMTP_PORT', 587))
    use_tls = cfg.get('SMTP_USE_TLS', True)
    user = cfg.get('SMTP_USER')
    password = cfg.get('SMTP_PASSWORD')
    from_email = cfg.get('SMTP_FROM_EMAIL') or user
    to_list = recipients or get_alert_recipients()
    recipients_str = ', '.join(to_list) if to_list else 'None'

    use_brevo = bool(brevo_key and brevo_sender)
    if not to_list or (not use_brevo and (not host or not user or not password)):
        err = 'Email is not configured (set BREVO_API_KEY + BREVO_SENDER_EMAIL or SMTP settings, plus ALERT_RECIPIENT_EMAILS).'
        return False, err

    try:
        if use_brevo:
            _send_via_brevo(brevo_key, brevo_sender, brevo_sender_name, to_list, subject, html_body, text_body)
        else:
            msg = MIMEMultipart('alternative')
            msg['Subject'] = subject
            msg['From'] = f"AI Key Manager <{from_email}>"
            msg['To'] = recipients_str

            if text_body:
                msg.attach(MIMEText(text_body, 'plain', 'utf-8'))
            msg.attach(MIMEText(html_body, 'html', 'utf-8'))

            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=15) as server:
                    server.login(user, password)
                    server.sendmail(from_email, to_list, msg.as_string())
            else:
                with smtplib.SMTP(host, port, timeout=15) as server:
                    if use_tls:
                        server.starttls()
                    server.login(user, password)
                    server.sendmail(from_email, to_list, msg.as_string())

        db.session.add(EmailLog(
            key_id=key_id,
            key_name=key_name,
            recipients=recipients_str,
            subject=subject,
            trigger_type=trigger_type,
            status='Sent'
        ))
        db.session.commit()
        return True, f"Email sent to {recipients_str}"
    except Exception as exc:
        db.session.add(EmailLog(
            key_id=key_id,
            key_name=key_name,
            recipients=recipients_str,
            subject=subject,
            trigger_type=trigger_type,
            status='Failed',
            error_message=str(exc)
        ))
        db.session.commit()
        return False, str(exc)


def _format_and_list(items, sep_pair=' and '):
    items = [i for i in items if i]
    if not items:
        return ''
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]}{sep_pair}{items[1]}"
    return f"{', '.join(items[:-1])}{sep_pair}{items[-1]}"


def _build_owner_summaries(formatted_items):
    """Group expiring keys by owner -> applications (with environments) & providers."""
    owners = {}
    for it in formatted_items:
        k = it['key']
        owner = (getattr(k, 'owner_name', None) or 'Key Owner').strip()
        if owner not in owners:
            owners[owner] = {'apps': {}, 'providers': []}

        app_name = k.application.name if getattr(k, 'application', None) else k.name
        env = (getattr(k, 'environment', None) or '').strip()
        if app_name not in owners[owner]['apps']:
            owners[owner]['apps'][app_name] = []
        if env and env not in owners[owner]['apps'][app_name]:
            owners[owner]['apps'][app_name].append(env)

        prov = (getattr(k, 'provider', None) or '').strip()
        if prov and prov not in owners[owner]['providers']:
            owners[owner]['providers'].append(prov)

    summaries = []
    for owner, info in owners.items():
        app_parts = []
        for app_name, envs in info['apps'].items():
            if envs:
                ordered_envs = sorted(envs, key=lambda e: (0 if e.upper() == 'UAT' else 1, e))
                app_parts.append(f"{app_name} ({' & '.join(ordered_envs)})")
            else:
                app_parts.append(app_name)
        providers_str = _format_and_list(info['providers'], sep_pair=' and ')
        providers_label = f"{providers_str} {'key' if len(info['providers']) == 1 and len(formatted_items) == 1 else 'keys'}" if providers_str else 'AI keys'
        summaries.append({
            'owner': owner,
            'apps_text': ', '.join(app_parts),
            'providers_text': providers_label,
        })
    return summaries


def send_expiry_digest_email(items, trigger_type='Expiry Alert'):
    """
    Sends ONE consolidated danger-red HTML email containing all expiring/expired keys,
    grouped by owner, application/environments, and providers.
    """
    if not items:
        return False, 'No expiring keys to email'
    if not is_smtp_configured():
        return False, 'Email not configured'

    from datetime import datetime, timezone
    from app.models import APIKeyMetadata, SystemSetting

    try:
        total_keys_count = APIKeyMetadata.query.count()
        now = datetime.now(timezone.utc)
        critical_days = int(SystemSetting.get_value('expiry_critical_days', 7))
        expiring_keys_count = 0
        for k in APIKeyMetadata.query.filter(APIKeyMetadata.status != 'Revoked').all():
            if k.expires_at:
                exp = k.expires_at if k.expires_at.tzinfo else k.expires_at.replace(tzinfo=timezone.utc)
                if (exp - now).total_seconds() / 86400.0 <= critical_days:
                    expiring_keys_count += 1
    except Exception:
        total_keys_count = len(items)
        expiring_keys_count = len(items)

    formatted_items = []
    expiry_dates = set()
    for key, alert_type, days_left in items:
        dl = int(days_left)
        if getattr(key, 'expires_at', None):
            expiry_dates.add(key.expires_at.date())
        formatted_items.append({
            'key': key,
            'alert_type': alert_type,
            'days_left': max(0, dl),
            'is_expired': days_left <= 0,
        })

    owner_summaries = _build_owner_summaries(formatted_items)
    common_expiry_dt = next(iter(expiry_dates)) if len(expiry_dates) == 1 else None
    common_expiry_short = common_expiry_dt.strftime('%d %b %Y').lstrip('0') if common_expiry_dt else None
    common_expiry_long = common_expiry_dt.strftime('%d %B %Y').lstrip('0') if common_expiry_dt else None

    first = formatted_items[0]
    first_key = first['key']

    if len(formatted_items) == 1:
        subject = (
            f"[EXPIRED] AI Key '{first_key.name}' ({first_key.environment}) has expired"
            if first['is_expired']
            else f"[URGENT: {first['days_left']}d left] AI Key '{first_key.name}' ({first_key.environment}) expiring soon"
        )
        log_key_id = getattr(first_key, 'id', None)
        log_key_name = getattr(first_key, 'name', None)
    else:
        subject = (
            f"Urgent: Rotate {len(formatted_items)} AI Keys Expiring on {common_expiry_short}"
            if common_expiry_short
            else f"Urgent: Rotate {len(formatted_items)} AI Keys Expiring Soon / Expired"
        )
        log_key_id = None
        log_key_name = f"{len(formatted_items)} Keys Digest"

    app_base_url = current_app.config.get('APP_BASE_URL', 'http://127.0.0.1:5001').rstrip('/')

    html_body = render_template(
        'emails/expiry_alert.html',
        items=formatted_items,
        owner_summaries=owner_summaries,
        common_expiry_short=common_expiry_short,
        common_expiry_long=common_expiry_long,
        key=first_key,
        alert_type=first['alert_type'],
        days_left=first['days_left'],
        is_expired=first['is_expired'],
        total_keys_count=total_keys_count,
        expiring_keys_count=expiring_keys_count,
        app_base_url=app_base_url,
    )

    if len(formatted_items) > 1:
        when_phrase = f"on {common_expiry_long}" if common_expiry_long else "soon"
        lines = [
            "Hi Team,",
            "",
            f"As per the AI Key Manager alert, {len(formatted_items)} of our {total_keys_count} AI keys will expire {when_phrase}. Please rotate the keys under your ownership on priority to avoid any service disruption.",
            "",
        ]
        for s in owner_summaries:
            lines.append(f"{s['owner']} — {s['apps_text']} — {s['providers_text']}.")
            lines.append("")
        lines.extend([
            "Please complete the rotation, update the new keys in the respective environments, verify the applications are working fine, and confirm completion in this thread.",
            "",
            "Kindly treat this as urgent and close it well before the expiry date.",
        ])
        text_body = "\n".join(lines)
    else:
        k = first_key
        exp_str = k.expires_at.strftime('%Y-%m-%d') if k.expires_at else 'N/A'
        status_str = 'Expired' if first['is_expired'] else f"{first['days_left']}d left"
        text_body = (
            f"AI Key Manager Alert ({expiring_keys_count} Expiring / {total_keys_count} Total Keys):\n"
            f"1. {k.name} | App: {k.application.name if k.application else 'Standalone'} | "
            f"Env: {k.environment} | Provider: {k.provider} | Owner: {k.owner_name} | "
            f"Models: {k.allowed_models or 'All'} | {status_str} (Expiry: {exp_str})"
        )

    return send_smtp_email(
        subject,
        html_body,
        text_body=text_body,
        key_id=log_key_id,
        key_name=log_key_name,
        trigger_type=trigger_type
    )


def send_expiry_alert_email(key, alert_type, days_left):
    """Renders and sends an expiry alert email for a single key."""
    return send_expiry_digest_email([(key, alert_type, days_left)], trigger_type=alert_type)


def parse_langfuse_payload(data):
    """Extract normalized alert details from both Langfuse v1 monitor-alert and flat webhook payloads."""
    import re

    payload_obj = data.get('payload') if isinstance(data.get('payload'), dict) else {}
    msg_obj = payload_obj.get('message') if isinstance(payload_obj.get('message'), dict) else {}

    event = str(data.get('event') or data.get('type') or 'Langfuse Alert').strip()
    severity = str(payload_obj.get('severity') or data.get('severity') or '').strip().upper()
    monitor_title = str(msg_obj.get('title') or data.get('title') or '').strip()
    raw_body = str(msg_obj.get('body') or (data.get('message') if isinstance(data.get('message'), str) else '') or '').strip()
    clean_body = re.sub(r'[`*]', '', raw_body).strip()
    permalink = str(payload_obj.get('permalink') or data.get('permalink') or '').strip()

    project_obj = data.get('project') if isinstance(data.get('project'), dict) else {}
    project_name = str(
        data.get('projectName')
        or project_obj.get('name')
        or payload_obj.get('projectId')
        or data.get('projectId')
        or 'Langfuse Project'
    ).strip()

    usage = data.get('currentUsage') if data.get('currentUsage') is not None else data.get('usage')
    limit = data.get('limit')

    if usage is None and clean_body:
        m_usage = re.search(r'=\s*(\$?[0-9.,]+)', clean_body)
        if m_usage:
            usage = m_usage.group(1)
    if limit is None and clean_body:
        m_limit = re.search(r'threshold of\s*(\$?[0-9.,]+)', clean_body, re.IGNORECASE)
        if m_limit:
            limit = m_limit.group(1)

    if not clean_body:
        if severity == 'ALERT':
            clean_body = f"Daily limit reached for {project_name}. Please review usage or rotate/adjust limits."
        elif severity == 'WARNING':
            clean_body = f"{project_name} is approaching its configured Langfuse limit."
        else:
            clean_body = 'A Langfuse usage or limit alert was triggered.'

    return {
        'event': event,
        'severity': severity or ('ALERT' if 'limit' in event.lower() or 'alert' in event.lower() else 'INFO'),
        'monitor_title': monitor_title,
        'project_name': project_name,
        'usage': usage,
        'limit': limit,
        'alert_message': clean_body,
        'permalink': permalink,
    }


def send_langfuse_alert_email(data):
    """Formats a Langfuse webhook payload into a detailed alert email and dispatches it via send_smtp_email."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    parsed = parse_langfuse_payload(data)
    project_name = parsed['project_name']
    event = parsed['event']
    severity = parsed['severity']
    monitor_title = parsed['monitor_title']
    usage = parsed['usage']
    limit = parsed['limit']
    alert_message = parsed['alert_message']
    permalink = parsed['permalink']

    triggered_at = datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).strftime('%Y-%m-%d %H:%M IST')
    app_base_url = current_app.config.get('APP_BASE_URL', 'http://127.0.0.1:5001').rstrip('/')

    event_suffix = f" ({event})" if event and event != 'monitor-alert' else ""
    if severity == 'ALERT':
        headline = f"Daily / Usage Limit Reached for {project_name}"
        subject = f"[Langfuse ALERT] Limit reached for {project_name}{event_suffix}"
    elif severity == 'WARNING':
        headline = f"Approaching Configured Limit for {project_name}"
        subject = f"[Langfuse WARNING] {project_name} approaching limit{event_suffix}"
    elif severity == 'OK':
        headline = f"Resolved: {project_name} is back within limit"
        subject = f"[Langfuse OK] {project_name} back within limit{event_suffix}"
    else:
        headline = f"{project_name} — {event}"
        subject = f"[Langfuse Alert] {project_name} - {event}"

    html_body = render_template(
        'emails/langfuse_alert.html',
        project_name=project_name,
        event=event,
        severity=severity,
        monitor_title=monitor_title,
        headline=headline,
        usage=usage,
        limit=limit,
        alert_message=alert_message,
        permalink=permalink,
        triggered_at=triggered_at,
        app_base_url=app_base_url,
    )

    text_lines = [
        subject,
        headline,
        f"Project / App: {project_name}",
        f"Severity: {severity}",
        f"Event: {event}",
    ]
    if monitor_title:
        text_lines.append(f"Monitor: {monitor_title}")
    if usage is not None:
        text_lines.append(f"Current Usage: {usage}")
    if limit is not None:
        text_lines.append(f"Configured Limit: {limit}")
    text_lines.extend([
        f"Triggered At: {triggered_at}",
        f"Details: {alert_message}",
    ])
    if permalink:
        text_lines.append(f"Langfuse Link: {permalink}")
    text_body = "\n".join(text_lines)

    return send_smtp_email(
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        key_name=project_name,
        trigger_type='Langfuse Alert',
    )


def send_provider_credit_alert_email(info):
    """Send a low-balance / runway warning email for a tracked AI provider billing account."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from app.services.provider_credit_service import format_currency

    provider = info['provider_name']
    account_name = info.get('account_name') or 'Default Account'
    currency = info.get('currency', 'USD')
    status = info['status']
    remaining_str = info.get('formatted_remaining') or format_currency(info['remaining_usd'], currency)
    burn_str = info.get('formatted_burn') or format_currency(info['avg_daily_burn'], currency)
    runway_days = info['runway_days']
    as_of = info['as_of_date']
    mapped_apps = ', '.join(info.get('mapped_app_names') or []) or 'All Provider Keys'

    triggered_at = datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).strftime('%Y-%m-%d %H:%M IST')
    app_base_url = current_app.config.get('APP_BASE_URL', 'http://127.0.0.1:5001').rstrip('/')

    runway_label = f"{runway_days} day(s)" if runway_days is not None else "N/A"
    subject = f"[KMS Credit {status}] {provider} ({account_name}): {remaining_str} remaining ({runway_label} left)"

    badge_color = '#dc2626' if status in ('Exhausted', 'Critical') else '#d97706'
    html_body = (
        f"<div style='font-family:Segoe UI,Arial,sans-serif;max-width:600px;margin:0 auto;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;'>"
        f"<div style='background:#0f172a;color:#fff;padding:18px 24px;'>"
        f"<h2 style='margin:0;font-size:18px;'>Provider Balance Runway Alert</h2>"
        f"<p style='margin:4px 0 0;font-size:13px;color:#cbd5e1;'>{provider} &mdash; {account_name} &bull; {triggered_at}</p>"
        f"</div>"
        f"<div style='padding:22px 24px;background:#fff;color:#1e293b;'>"
        f"<p style='margin:0 0 16px;'>"
        f"<span style='display:inline-block;padding:4px 10px;border-radius:999px;background:{badge_color};color:#fff;font-size:12px;font-weight:600;'>{status}</span>"
        f"</p>"
        f"<table style='width:100%;border-collapse:collapse;font-size:14px;'>"
        f"<tr><td style='padding:8px 0;color:#64748b;'>Provider / Account</td><td style='padding:8px 0;font-weight:600;text-align:right;'>{provider} ({account_name})</td></tr>"
        f"<tr><td style='padding:8px 0;color:#64748b;'>Applications</td><td style='padding:8px 0;text-align:right;'>{mapped_apps}</td></tr>"
        f"<tr><td style='padding:8px 0;color:#64748b;'>Remaining Balance</td><td style='padding:8px 0;font-weight:700;color:{badge_color};text-align:right;'>{remaining_str}</td></tr>"
        f"<tr><td style='padding:8px 0;color:#64748b;'>Avg Burn Rate</td><td style='padding:8px 0;font-weight:600;text-align:right;'>{burn_str} / day</td></tr>"
        f"<tr><td style='padding:8px 0;color:#64748b;'>Estimated Runway</td><td style='padding:8px 0;font-weight:700;text-align:right;'>{runway_label}</td></tr>"
        f"<tr><td style='padding:8px 0;color:#64748b;'>Tracked Since</td><td style='padding:8px 0;text-align:right;'>{as_of}</td></tr>"
        f"</table>"
        f"<div style='margin-top:20px;'>"
        f"<a href='{app_base_url}/langfuse/dashboard' style='display:inline-block;background:#2563eb;color:#fff;text-decoration:none;padding:10px 18px;border-radius:6px;font-size:13px;font-weight:600;'>Open Langfuse Usage Dashboard</a>"
        f"</div>"
        f"</div></div>"
    )

    text_body = (
        f"{subject}\n"
        f"Provider: {provider} ({account_name})\n"
        f"Applications: {mapped_apps}\n"
        f"Status: {status}\n"
        f"Remaining Balance: {remaining_str}\n"
        f"Avg Burn Rate: {burn_str} / day\n"
        f"Estimated Runway: {runway_label}\n"
        f"Tracked Since: {as_of}\n"
        f"Dashboard: {app_base_url}/langfuse/dashboard\n"
    )

    return send_smtp_email(
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        key_name=f"{provider} ({account_name})",
        trigger_type='Provider Credit Alert',
    )
