import hashlib
import hmac
from flask import Blueprint, current_app, jsonify, request
from app.extensions import csrf
from app.services.email_service import send_langfuse_alert_email

webhooks_bp = Blueprint('webhooks', __name__, url_prefix='/webhooks')


def _verify_langfuse_signature(payload: bytes, signature_header: str, secret: str) -> bool:
    """Verify HMAC-SHA256 signature from Langfuse (supports raw hex, sha256=<hex>, or t=<ts>,v1=<hex>)."""
    if not signature_header or not secret:
        return False

    sig = signature_header.strip()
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
            expected_v1 = hmac.new(secret_bytes, signed_payload, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected_v1, v1_sig)

    if sig.startswith('sha256='):
        sig = sig.split('=', 1)[1].strip()

    expected = hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


@webhooks_bp.route('/langfuse', methods=['POST'])
@csrf.exempt
def langfuse_webhook():
    """Receive Langfuse limit/alert webhooks, verify HMAC signature, and send alert email."""
    payload = request.get_data()
    signature = request.headers.get('x-langfuse-signature', '')
    secret = current_app.config.get('LANGFUSE_WEBHOOK_SECRET', '')

    if not signature or not secret:
        return jsonify({'error': 'Unauthorized'}), 401

    if not _verify_langfuse_signature(payload, signature, secret):
        return jsonify({'error': 'Invalid signature'}), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON payload'}), 400

    success, message = send_langfuse_alert_email(data)
    if not success:
        current_app.logger.error(f"Langfuse webhook email dispatch failed: {message}")
        return jsonify({'status': 'error', 'message': message}), 500

    return jsonify({'status': 'success', 'message': message}), 200
