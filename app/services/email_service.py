import html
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


def send_expiry_digest_email(items, trigger_type='Expiry Alert'):
    """
    Sends ONE consolidated danger-red HTML email containing all expiring/expired keys.
    items: list of (key, alert_type, days_left) tuples.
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
    for key, alert_type, days_left in items:
        dl = int(days_left)
        formatted_items.append({
            'key': key,
            'alert_type': alert_type,
            'days_left': max(0, dl),
            'is_expired': days_left <= 0,
        })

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
        subject = f"[URGENT] {len(formatted_items)} AI Keys Expiring / Expired - Immediate Action Required"
        log_key_id = None
        log_key_name = f"{len(formatted_items)} Keys Digest"

    html_body = render_template(
        'emails/expiry_alert.html',
        items=formatted_items,
        key=first_key,
        alert_type=first['alert_type'],
        days_left=first['days_left'],
        is_expired=first['is_expired'],
        total_keys_count=total_keys_count,
        expiring_keys_count=expiring_keys_count
    )

    lines = [f"AI Key Manager Alert ({expiring_keys_count} Expiring / {total_keys_count} Total Keys):"]
    for idx, it in enumerate(formatted_items, start=1):
        k = it['key']
        exp_str = k.expires_at.strftime('%Y-%m-%d') if k.expires_at else 'N/A'
        status_str = 'Expired' if it['is_expired'] else f"{it['days_left']}d left"
        lines.append(
            f"{idx}. {k.name} | App: {k.application.name if k.application else 'Standalone'} | "
            f"Env: {k.environment} | Provider: {k.provider} | Owner: {k.owner_name} | "
            f"Models: {k.allowed_models or 'All'} | {status_str} (Expiry: {exp_str})"
        )
    text_body = "\n".join(lines)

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


def send_langfuse_alert_email(data):
    """Formats a Langfuse webhook payload into an alert email and dispatches it via send_smtp_email."""
    event = str(data.get('event') or data.get('type') or 'Langfuse Alert').strip()
    project_obj = data.get('project') if isinstance(data.get('project'), dict) else {}
    project_name = str(
        data.get('projectName')
        or project_obj.get('name')
        or data.get('projectId')
        or 'Langfuse Project'
    ).strip()

    limit = data.get('limit')
    usage = data.get('currentUsage') if data.get('currentUsage') is not None else data.get('usage')
    alert_message = str(data.get('message') or 'A Langfuse usage or limit alert was triggered.').strip()

    subject = f"[Langfuse Alert] {project_name} - {event}"

    details_rows = [
        f"<tr><td style='padding:6px 12px;font-weight:600;color:#475569;'>Project</td><td style='padding:6px 12px;'>{html.escape(project_name)}</td></tr>",
        f"<tr><td style='padding:6px 12px;font-weight:600;color:#475569;'>Event</td><td style='padding:6px 12px;'>{html.escape(event)}</td></tr>",
    ]
    text_lines = [
        f"Langfuse Alert: {project_name} - {event}",
        f"Message: {alert_message}",
    ]

    if usage is not None:
        details_rows.append(
            f"<tr><td style='padding:6px 12px;font-weight:600;color:#475569;'>Current Usage</td><td style='padding:6px 12px;'>{html.escape(str(usage))}</td></tr>"
        )
        text_lines.append(f"Current Usage: {usage}")

    if limit is not None:
        details_rows.append(
            f"<tr><td style='padding:6px 12px;font-weight:600;color:#475569;'>Limit</td><td style='padding:6px 12px;'>{html.escape(str(limit))}</td></tr>"
        )
        text_lines.append(f"Limit: {limit}")

    details_rows.append(
        f"<tr><td style='padding:6px 12px;font-weight:600;color:#475569;'>Message</td><td style='padding:6px 12px;'>{html.escape(alert_message)}</td></tr>"
    )

    html_body = (
        "<div style='font-family:Inter,Arial,sans-serif;max-width:600px;margin:0 auto;border:1px solid #E2E8F0;border-radius:10px;overflow:hidden;'>"
        "<div style='background:#0B0F0C;color:#FFFFFF;padding:16px 20px;border-bottom:3px solid #4A943E;'>"
        f"<h2 style='margin:0;font-size:18px;'>Langfuse Alert: {html.escape(project_name)}</h2>"
        "</div>"
        "<div style='padding:16px 20px;background:#FFFFFF;'>"
        "<table style='width:100%;border-collapse:collapse;font-size:14px;'>"
        + "".join(details_rows)
        + "</table>"
        "</div>"
        "</div>"
    )
    text_body = "\n".join(text_lines)

    return send_smtp_email(
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        key_name=project_name,
        trigger_type='Langfuse Alert',
    )
