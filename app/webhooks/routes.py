import hashlib
import hmac
import json
from flask import Blueprint, current_app, jsonify, request
from app.extensions import csrf, db
from app.models import APIKeyMetadata, Application, LangfuseAlertLog
from app.services.email_service import parse_langfuse_payload, send_langfuse_alert_email

webhooks_bp = Blueprint('webhooks', __name__, url_prefix='/webhooks')


def _verify_single_secret(payload: bytes, sig: str, secret: str) -> bool:
    """Verify HMAC-SHA256 signature against a single secret string."""
    secret_bytes = secret.encode('utf-8')

    if 'v1=' in sig:
        parts = {}
        for item in sig.split(','):
            if '=' in item:
                k, v = item.split('=', 1)
                parts[k.strip()] = v.strip()
        timestamp = parts.get('t')
        v1_sig = parts.get('v1')
        if timestamp and v1_sig:
            signed_payload = f"{timestamp}.".encode('utf-8') + payload
            digest = hmac.new(secret_bytes, signed_payload, hashlib.sha256).digest()
            expected_hex = digest.hex()
            if hmac.compare_digest(expected_hex, v1_sig):
                return True
            import base64
            expected_b64 = base64.b64encode(digest).decode('ascii')
            if hmac.compare_digest(expected_b64, v1_sig):
                return True

    raw_sig = sig.split('=', 1)[1].strip() if sig.startswith('sha256=') else sig
    expected = hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, raw_sig)


def _verify_langfuse_signature(payload: bytes, signature_header: str, secret: str) -> bool:
    """Verify HMAC-SHA256 signature from Langfuse (supports raw hex, sha256=<hex>, or t=<ts>,v1=<hex>)."""
    if not signature_header or not secret:
        return False

    sig = signature_header.strip()
    if _verify_single_secret(payload, sig, secret):
        return True

    # Some Langfuse versions strip the 'lf-whsec_' display prefix before HMAC signing
    if secret.startswith('lf-whsec_'):
        return _verify_single_secret(payload, sig, secret[len('lf-whsec_'):])

    return False


def _handle_langfuse_webhook(target_app=None, target_key=None):
    """Verify signature, persist LangfuseAlertLog, and dispatch alert email."""
    payload = request.get_data()
    signature = request.headers.get('x-langfuse-signature', '')

    global_secret = current_app.config.get('LANGFUSE_WEBHOOK_SECRET', '')
    key_secret = target_key.decrypted_langfuse_secret if target_key else ''
    app_secret = (
        target_app.decrypted_langfuse_secret
        if target_app
        else (target_key.application.decrypted_langfuse_secret if target_key and target_key.application else '')
    )

    candidate_secrets = []
    for sec in (key_secret, app_secret, global_secret):
        if sec and sec not in candidate_secrets:
            candidate_secrets.append(sec)

    matched_key = target_key
    matched_app = target_app or (target_key.application if target_key else None)

    # For generic endpoint (/webhooks/langfuse), match any configured per-key or per-app secret
    if not target_app and not target_key and signature:
        if not any(_verify_langfuse_signature(payload, signature, s) for s in candidate_secrets):
            for key_obj in APIKeyMetadata.query.filter(APIKeyMetadata.langfuse_webhook_secret.isnot(None)).all():
                sec = key_obj.decrypted_langfuse_secret
                if sec and _verify_langfuse_signature(payload, signature, sec):
                    matched_key = key_obj
                    matched_app = key_obj.application
                    candidate_secrets.append(sec)
                    break
            if not matched_key:
                for app_obj in Application.query.filter(Application.langfuse_webhook_secret.isnot(None)).all():
                    sec = app_obj.decrypted_langfuse_secret
                    if sec and _verify_langfuse_signature(payload, signature, sec):
                        matched_app = app_obj
                        candidate_secrets.append(sec)
                        break

    if not signature or not candidate_secrets:
        current_app.logger.warning(
            f"Langfuse webhook 401: missing signature={not signature} or secrets={not candidate_secrets} "
            f"(key_id={target_key.id if target_key else None}, app_id={target_app.id if target_app else None})"
        )
        return jsonify({'error': 'Unauthorized'}), 401

    if not any(_verify_langfuse_signature(payload, signature, s) for s in candidate_secrets):
        current_app.logger.warning(
            f"Langfuse webhook 401 Invalid signature: sig_header={signature[:40]}... "
            f"payload_len={len(payload)} key_id={target_key.id if target_key else None}"
        )
        return jsonify({'error': 'Invalid signature'}), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON payload'}), 400

    # Normalize fields & link Application / Key
    event = str(data.get('event') or data.get('type') or 'Langfuse Alert').strip()
    project_obj = data.get('project') if isinstance(data.get('project'), dict) else {}
    fallback_name = (
        matched_key.name if matched_key
        else (matched_app.name if matched_app else None)
    )
    project_name = str(
        data.get('projectName')
        or project_obj.get('name')
        or fallback_name
        or data.get('projectId')
        or 'Langfuse Project'
    ).strip()

    if not matched_app and project_name:
        matched_app = Application.query.filter(Application.name.ilike(project_name)).first()

    if matched_key and not data.get('projectName') and not project_obj.get('name'):
        data = dict(data)
        data['projectName'] = f"{matched_key.name} ({matched_key.environment})"
    elif matched_app and not data.get('projectName') and not project_obj.get('name'):
        data = dict(data)
        data['projectName'] = matched_app.name

    parsed = parse_langfuse_payload(data)
    usage = parsed['usage']
    limit = parsed['limit']
    alert_message = parsed['alert_message']

    if matched_key:
        from datetime import datetime, timezone
        matched_key.langfuse_last_severity = parsed['severity']
        matched_key.langfuse_last_synced_at = datetime.now(timezone.utc)
        if usage is not None:
            try:
                matched_key.langfuse_last_spend = float(str(usage).replace('$', '').replace(',', '').strip())
            except ValueError:
                pass
        if limit is not None and matched_key.langfuse_alert_limit is None:
            try:
                matched_key.langfuse_alert_limit = float(str(limit).replace('$', '').replace(',', '').strip())
            except ValueError:
                pass
        if matched_key.langfuse_last_spend is not None:
            from app.services.langfuse_metrics_service import record_usage_history
            record_usage_history(matched_key, matched_key.langfuse_last_spend, parsed['severity'])

    success, message = send_langfuse_alert_email(data)

    alert_log = LangfuseAlertLog(
        application_id=matched_app.id if matched_app else None,
        key_id=matched_key.id if matched_key else None,
        project_name=project_name,
        event=f"{event} ({parsed['severity']})" if parsed['severity'] else event,
        current_usage=str(usage) if usage is not None else None,
        limit_value=str(limit) if limit is not None else None,
        message=f"{parsed['monitor_title']} — {alert_message}" if parsed['monitor_title'] else alert_message,
        raw_payload=json.dumps(data, indent=2, default=str),
        email_status='Sent' if success else 'Failed',
        email_error=None if success else message,
    )
    db.session.add(alert_log)
    db.session.commit()

    if not success:
        current_app.logger.error(f"Langfuse webhook email dispatch failed: {message}")
        return jsonify({'status': 'error', 'message': message}), 500

    return jsonify({'status': 'success', 'message': message}), 200


@webhooks_bp.route('/langfuse', methods=['POST'])
@csrf.exempt
def langfuse_webhook():
    """Receive Langfuse limit/alert webhooks, verify HMAC signature, and send alert email."""
    return _handle_langfuse_webhook()


@webhooks_bp.route('/langfuse/<int:app_id>', methods=['POST'])
@csrf.exempt
def langfuse_app_webhook(app_id):
    """Receive Langfuse webhook scoped to a specific Application."""
    target_app = db.session.get(Application, app_id)
    if not target_app:
        return jsonify({'error': 'Application not found'}), 404
    return _handle_langfuse_webhook(target_app=target_app)


@webhooks_bp.route('/langfuse/key/<int:key_id>', methods=['POST'])
@csrf.exempt
def langfuse_key_webhook(key_id):
    """Receive Langfuse webhook scoped to a specific API Key (e.g. Kayal_UAT vs Kayal_Production)."""
    target_key = db.session.get(APIKeyMetadata, key_id)
    if not target_key:
        return jsonify({'error': 'API key not found'}), 404
    return _handle_langfuse_webhook(target_app=target_key.application, target_key=target_key)
