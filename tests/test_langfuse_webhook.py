import hashlib
import hmac
import json
from unittest.mock import patch
import pytest
from app import create_app
from app.extensions import db


@pytest.fixture
def webhook_app():
    app = create_app('testing')
    app.config['WTF_CSRF_ENABLED'] = True  # Verify @csrf.exempt works even with CSRF enabled
    app.config['LANGFUSE_WEBHOOK_SECRET'] = 'lf-whsec_test_secret_123'
    app.config['SMTP_HOST'] = 'smtp.example.com'
    app.config['SMTP_USER'] = 'alerts@example.com'
    app.config['SMTP_PASSWORD'] = 'secret'
    app.config['ALERT_RECIPIENT_EMAILS'] = 'team@example.com'

    with app.app_context():
        db.create_all()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(webhook_app):
    return webhook_app.test_client()


def _sign_raw(payload: bytes, secret: str) -> str:
    return hmac.new(secret.encode('utf-8'), payload, hashlib.sha256).hexdigest()


def _sign_timestamped(payload: bytes, secret: str, timestamp: str = '1700000000') -> str:
    signed = f"{timestamp}.".encode('utf-8') + payload
    v1 = hmac.new(secret.encode('utf-8'), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={v1}"


def test_langfuse_webhook_missing_signature(client):
    res = client.post('/webhooks/langfuse', data=b'{"event":"limit"}', content_type='application/json')
    assert res.status_code == 401
    assert res.get_json()['error'] == 'Unauthorized'


def test_langfuse_webhook_missing_secret(webhook_app, client):
    webhook_app.config['LANGFUSE_WEBHOOK_SECRET'] = ''
    res = client.post(
        '/webhooks/langfuse',
        data=b'{"event":"limit"}',
        headers={'x-langfuse-signature': 'abc'},
        content_type='application/json',
    )
    assert res.status_code == 401
    assert res.get_json()['error'] == 'Unauthorized'


def test_langfuse_webhook_invalid_signature(client):
    res = client.post(
        '/webhooks/langfuse',
        data=b'{"event":"limit"}',
        headers={'x-langfuse-signature': 'invalid_sig'},
        content_type='application/json',
    )
    assert res.status_code == 401
    assert res.get_json()['error'] == 'Invalid signature'


def test_langfuse_webhook_invalid_json(webhook_app, client):
    payload = b'not-valid-json'
    sig = _sign_raw(payload, webhook_app.config['LANGFUSE_WEBHOOK_SECRET'])
    res = client.post(
        '/webhooks/langfuse',
        data=payload,
        headers={'x-langfuse-signature': sig},
        content_type='application/json',
    )
    assert res.status_code == 400
    assert res.get_json()['error'] == 'Invalid JSON payload'


def test_langfuse_webhook_valid_raw_signature_sends_email(webhook_app, client):
    body = {
        'event': 'daily_limit_exceeded',
        'projectName': 'Prod Chatbot',
        'limit': 10.0,
        'currentUsage': 10.42,
        'message': 'Daily cost threshold exceeded',
    }
    payload = json.dumps(body).encode('utf-8')
    sig = _sign_raw(payload, webhook_app.config['LANGFUSE_WEBHOOK_SECRET'])

    with patch('app.services.email_service.send_smtp_email', return_value=(True, 'Email sent to team@example.com')) as mock_send:
        res = client.post(
            '/webhooks/langfuse',
            data=payload,
            headers={'x-langfuse-signature': sig},
            content_type='application/json',
        )

    assert res.status_code == 200
    assert res.get_json()['status'] == 'success'
    mock_send.assert_called_once()
    kwargs = mock_send.call_args.kwargs
    assert 'Prod Chatbot' in kwargs['subject']
    assert 'daily_limit_exceeded' in kwargs['subject']
    assert kwargs['trigger_type'] == 'Langfuse Alert'


def test_langfuse_webhook_valid_timestamped_signature(webhook_app, client):
    body = {'event': 'budget_alert', 'project': {'name': 'Internal RAG'}, 'usage': 25.0}
    payload = json.dumps(body).encode('utf-8')
    sig = _sign_timestamped(payload, webhook_app.config['LANGFUSE_WEBHOOK_SECRET'])

    with patch('app.services.email_service.send_smtp_email', return_value=(True, 'Email sent')) as mock_send:
        res = client.post(
            '/webhooks/langfuse',
            data=payload,
            headers={'x-langfuse-signature': sig},
            content_type='application/json',
        )

    assert res.status_code == 200
    assert res.get_json()['status'] == 'success'
    mock_send.assert_called_once()
    assert 'Internal RAG' in mock_send.call_args.kwargs['subject']


def test_langfuse_webhook_email_failure_returns_500(webhook_app, client):
    payload = json.dumps({'event': 'daily_limit_exceeded'}).encode('utf-8')
    sig = _sign_raw(payload, webhook_app.config['LANGFUSE_WEBHOOK_SECRET'])

    with patch('app.services.email_service.send_smtp_email', return_value=(False, 'SMTP auth failed')):
        res = client.post(
            '/webhooks/langfuse',
            data=payload,
            headers={'x-langfuse-signature': sig},
            content_type='application/json',
        )

    assert res.status_code == 500
    assert res.get_json()['status'] == 'error'
    assert 'SMTP auth failed' in res.get_json()['message']
