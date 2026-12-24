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


def _extract_csrf(html_bytes: bytes) -> str:
    import re
    m = re.search(rb'name="csrf_token"[^>]*value="([^"]+)"', html_bytes)
    return m.group(1).decode('utf-8') if m else ''


def test_per_app_webhook_and_langfuse_dashboard(webhook_app, client):
    from app.models import APIKeyMetadata, Application, LangfuseAlertLog, User

    with webhook_app.app_context():
        admin = User(username='lf_admin', email='lfadmin@test.com', role='Admin')
        admin.set_password('AdminPass123')
        app_obj = Application(name='Kayal', owner_team='AI Team', environment='Production')
        db.session.add(app_obj)
        db.session.flush()
        key_uat = APIKeyMetadata(
            name='Kayal_UAT',
            provider='OpenAI',
            environment='UAT',
            application_id=app_obj.id,
            owner_name='Madhavan',
            status='Active',
        )
        db.session.add_all([admin, key_uat])
        db.session.commit()
        key_id = key_uat.id

    # Login as admin and set per-key secret via /langfuse UI
    login_page = client.get('/login')
    client.post(
        '/login',
        data={'csrf_token': _extract_csrf(login_page.data), 'username': 'lf_admin', 'password': 'AdminPass123'},
        follow_redirects=True,
    )
    lf_page = client.get('/langfuse')
    set_res = client.post(
        f'/langfuse/keys/{key_id}/secret',
        data={'csrf_token': _extract_csrf(lf_page.data), 'langfuse_webhook_secret': 'lf_key_secret_kayal_uat'},
        follow_redirects=True,
    )
    assert set_res.status_code == 200
    assert b'Custom secret set' in set_res.data

    # Send signed webhook to /webhooks/langfuse/key/<key_id>
    payload = json.dumps({
        'event': 'daily_limit_exceeded',
        'limit': 50.0,
        'currentUsage': 52.5,
        'message': 'Kayal UAT exceeded daily budget',
    }).encode('utf-8')
    sig = _sign_raw(payload, 'lf_key_secret_kayal_uat')

    with patch('app.services.email_service.send_smtp_email', return_value=(True, 'Email sent')) as mock_send:
        wh_res = client.post(
            f'/webhooks/langfuse/key/{key_id}',
            data=payload,
            headers={'x-langfuse-signature': sig},
            content_type='application/json',
        )

    assert wh_res.status_code == 200
    mock_send.assert_called_once()
    assert 'Kayal_UAT' in mock_send.call_args.kwargs['subject']

    # Verify LangfuseAlertLog persisted & visible on /langfuse
    dash_res = client.get('/langfuse')
    assert dash_res.status_code == 200
    assert b'Kayal UAT exceeded daily budget' in dash_res.data

    with webhook_app.app_context():
        log = LangfuseAlertLog.query.filter_by(key_id=key_id).first()
        assert log is not None
        assert log.email_status == 'Sent'
        assert log.is_acknowledged is False
        alert_id = log.id

    # Acknowledge alert
    ack_res = client.post(
        f'/langfuse/alerts/{alert_id}/acknowledge',
        data={'csrf_token': _extract_csrf(dash_res.data)},
        follow_redirects=True,
    )
    assert ack_res.status_code == 200
    with webhook_app.app_context():
        updated = db.session.get(LangfuseAlertLog, alert_id)
        assert updated.is_acknowledged is True


def test_langfuse_monitor_config_sync_and_nested_alert_payload(webhook_app, client):
    from app.models import APIKeyMetadata, Application, User

    with webhook_app.app_context():
        app_obj = Application(name='Tara', environment='UAT', owner_team='AI')
        db.session.add(app_obj)
        db.session.flush()
        key_obj = APIKeyMetadata(
            name='Tara_UAT',
            provider='OpenAI',
            environment='UAT',
            application_id=app_obj.id,
            owner_name='Madhavan',
            status='Active',
        )
        db.session.add(key_obj)
        user = User(username='lf_admin2', email='lf2@example.com', role='Admin', is_active_account=True)
        user.set_password('AdminPass123')
        db.session.add(user)
        db.session.commit()
        key_id = key_obj.id

    login_page = client.get('/login')
    client.post(
        '/login',
        data={'csrf_token': _extract_csrf(login_page.data), 'username': 'lf_admin2', 'password': 'AdminPass123'},
        follow_redirects=True,
    )
    lf_page = client.get('/langfuse')
    csrf_tok = _extract_csrf(lf_page.data)

    # Save monitor limits + API keys
    mon_res = client.post(
        f'/langfuse/keys/{key_id}/monitor',
        data={
            'csrf_token': csrf_tok,
            'langfuse_warning_limit': '1.0',
            'langfuse_alert_limit': '2.0',
            'langfuse_window': '1d',
            'langfuse_public_key': 'pk-lf-test',
            'langfuse_secret_key': 'sk-lf-test',
            'langfuse_host': 'https://cloud.langfuse.com',
            'langfuse_alerts_enabled': 'on',
        },
        follow_redirects=True,
    )
    assert mon_res.status_code == 200
    assert b'$2.00' in mon_res.data
    assert b'Daily (1d)' in mon_res.data

    # Sync live spend using mocked Langfuse Metrics API (exact unrounded decimals)
    with patch('app.services.langfuse_metrics_service._fetch_raw_metrics_rows', return_value=(True, [{'providedModelName': 'gpt-4o', 'sum_totalCost': 0.002933}])):
        sync_res = client.post(
            f'/langfuse/keys/{key_id}/sync',
            data={'csrf_token': _extract_csrf(mon_res.data)},
            follow_redirects=True,
        )
    assert sync_res.status_code == 200
    assert b'$0.002933' in sync_res.data
    assert b'Daily Usage History' in sync_res.data
    assert b'Monthly Spend Summary' in sync_res.data
    assert b'Total: $0.002933' in sync_res.data

    # Verify /langfuse/dashboard renders app accordion, monthly key spend, rotation date, and daily breakdown
    dash_res = client.get('/langfuse/dashboard')
    assert dash_res.status_code == 200
    assert b'Langfuse Usage Dashboard' in dash_res.data
    assert b'Provider-Wise Usage' in dash_res.data
    assert b'Total Usage: $0.002933' in dash_res.data
    assert b'Tara' in dash_res.data
    assert b'Tara_UAT' in dash_res.data
    assert b'$0.002933' in dash_res.data
    assert b'Last Rotated:' in dash_res.data

    with webhook_app.app_context():
        from app.models import LangfuseUsageHistory
        hist = LangfuseUsageHistory.query.filter_by(key_id=key_id).first()
        assert hist is not None
        assert hist.spend == 0.002933
        assert hist.severity == 'OK'

    # Send real Langfuse v1 monitor-alert nested payload
    nested_payload = json.dumps({
        'type': 'monitor-alert',
        'payload': {
            'severity': 'ALERT',
            'permalink': 'https://cloud.langfuse.com/project/p1/alerts/m1',
            'message': {
                'title': '[ALERT] Daily LLM Spending Limit - $2',
                'body': '`sum(observations.totalCost) = $2.15` over the last **1d**\nExceeded threshold of `$2`',
            },
        },
    }).encode('utf-8')
    sig = _sign_timestamped(nested_payload, webhook_app.config['LANGFUSE_WEBHOOK_SECRET'])
    with patch('app.services.email_service.send_smtp_email', return_value=(True, 'Email sent')) as mock_send:
        wh_res = client.post(
            f'/webhooks/langfuse/key/{key_id}',
            data=nested_payload,
            headers={'x-langfuse-signature': sig},
            content_type='application/json',
        )
    assert wh_res.status_code == 200
    assert 'Limit reached for Tara_UAT' in mock_send.call_args.kwargs['subject']
    assert '$2.15' in mock_send.call_args.kwargs['html_body']


def test_admin_provider_and_model_management(webhook_app, client):
    from app.models import User

    with webhook_app.app_context():
        user = User(username='cat_admin', email='cat@example.com', role='Admin', is_active_account=True)
        user.set_password('AdminPass123')
        db.session.add(user)
        db.session.commit()

    login_page = client.get('/login')
    client.post(
        '/login',
        data={'csrf_token': _extract_csrf(login_page.data), 'username': 'cat_admin', 'password': 'AdminPass123'},
        follow_redirects=True,
    )
    settings_page = client.get('/admin/settings')
    assert settings_page.status_code == 200

    add_p = client.post(
        '/admin/settings/providers/add',
        data={
            'csrf_token': _extract_csrf(settings_page.data),
            'provider_name': 'Groq',
            'show_project_name': 'on',
            'show_key_id': 'on',
            'show_workspace_id': 'on',
        },
        follow_redirects=True,
    )
    assert add_p.status_code == 200
    assert b'Groq' in add_p.data

    with webhook_app.app_context():
        from app.models import AIProvider
        groq = AIProvider.query.filter_by(name='Groq').first()
        assert groq is not None
        assert groq.show_project_name is True
        assert groq.show_key_id is True
        assert groq.show_workspace_id is True
        groq_id = groq.id

    # Toggle provider fields
    upd_f = client.post(
        f'/admin/settings/providers/{groq_id}/fields',
        data={'csrf_token': _extract_csrf(add_p.data), 'show_key_id': 'on'},
        follow_redirects=True,
    )
    assert upd_f.status_code == 200
    with webhook_app.app_context():
        from app.models import AIProvider
        groq = db.session.get(AIProvider, groq_id)
        assert groq.show_project_name is False
        assert groq.show_key_id is True
        assert groq.show_workspace_id is False

    add_m = client.post(
        '/admin/settings/models/add',
        data={
            'csrf_token': _extract_csrf(add_p.data),
            'provider_id': str(groq_id),
            'model_name': 'llama-3.3-70b-versatile',
        },
        follow_redirects=True,
    )
    assert add_m.status_code == 200
    assert b'llama-3.3-70b-versatile' in add_m.data

    form_res = client.get('/api-keys/new')
    assert form_res.status_code == 200
    assert b'Groq' in form_res.data
    assert b'llama-3.3-70b-versatile' in form_res.data


def test_multi_llm_langfuse_spend_splitting():
    from app.services.langfuse_metrics_service import fetch_langfuse_spend

    mock_response_data = json.dumps({
        'data': [
            {'providedModelName': 'gpt-4o', 'sum_totalCost': 0.50},
            {'providedModelName': 'text-embedding-3-small', 'sum_totalCost': 0.05},
            {'providedModelName': 'gemini-2.5-flash', 'sum_totalCost': 0.25},
            {'providedModelName': 'claude-sonnet-4-6', 'sum_totalCost': 1.10},
            {'providedModelName': 'kling/v4.5-preview/text-to-video', 'sum_totalCost': 0.984},
        ]
    }).encode('utf-8')

    class _DummyResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return mock_response_data

    with patch('urllib.request.urlopen', return_value=_DummyResp()):
        ok1, res_openai = fetch_langfuse_spend('pk', 'sk', provider='OpenAI', include_unmatched=False)
        ok2, res_google = fetch_langfuse_spend('pk', 'sk', provider='Google', include_unmatched=False)
        ok3, res_claude = fetch_langfuse_spend('pk', 'sk', provider='Claude', include_unmatched=False)
        ok4, res_fal = fetch_langfuse_spend('pk', 'sk', provider='Fal AI', include_unmatched=False)

    assert ok1 and abs(res_openai['total_cost'] - 0.55) < 1e-9
    assert ok2 and abs(res_google['total_cost'] - 0.25) < 1e-9
    assert ok3 and abs(res_claude['total_cost'] - 1.10) < 1e-9
    assert ok4 and abs(res_fal['total_cost'] - 0.984) < 1e-9


def test_backend_auto_alert_email_and_dedup(webhook_app):
    from app.models import APIKeyMetadata, Application, LangfuseAlertLog
    from app.services.crypto_service import encrypt_value
    from app.services.langfuse_metrics_service import sync_key_usage

    with webhook_app.app_context():
        app_obj = Application(name='AutoAlertApp', environment='Production', owner_team='AI')
        db.session.add(app_obj)
        db.session.flush()
        key_obj = APIKeyMetadata(
            name='AutoAlert_Prod',
            provider='OpenAI',
            environment='Production',
            application_id=app_obj.id,
            owner_name='Madhavan',
            status='Active',
            langfuse_warning_limit=1.0,
            langfuse_alert_limit=2.0,
            langfuse_window='1d',
            langfuse_alerts_enabled=True,
            langfuse_public_key=encrypt_value('pk-lf-auto'),
            langfuse_secret_key=encrypt_value('sk-lf-auto'),
        )
        db.session.add(key_obj)
        db.session.commit()

        with patch('app.services.langfuse_metrics_service._fetch_raw_metrics_rows', return_value=(True, [{'providedModelName': 'gpt-4o', 'sum_totalCost': 2.5}])), \
             patch('app.services.email_service.send_smtp_email', return_value=(True, 'Email sent')) as mock_send:
            ok1, res1 = sync_key_usage(key_obj)
            # Second sync on the same day with same ALERT severity must be deduplicated
            ok2, res2 = sync_key_usage(key_obj)

        assert ok1 and res1['severity'] == 'ALERT'
        assert ok2 and res2['severity'] == 'ALERT'
        assert mock_send.call_count == 1
        assert LangfuseAlertLog.query.filter_by(key_id=key_obj.id, event='auto-monitor (ALERT)').count() == 1


def test_client_managed_no_expiry_key(webhook_app, client):
    from app.models import APIKeyMetadata, User
    from app.services.expiry_service import check_and_update_expiry_statuses

    with webhook_app.app_context():
        admin = User(username='cm_admin', email='cm@example.com', role='Admin', is_active_account=True)
        admin.set_password('AdminPass123')
        db.session.add(admin)
        db.session.commit()

    login_page = client.get('/login')
    client.post(
        '/login',
        data={'csrf_token': _extract_csrf(login_page.data), 'username': 'cm_admin', 'password': 'AdminPass123'},
        follow_redirects=True,
    )
    new_page = client.get('/api-keys/new')
    res = client.post(
        '/api-keys/new',
        data={
            'csrf_token': _extract_csrf(new_page.data),
            'application_name': 'Collabr',
            'environment': 'UAT',
            'provider': 'Google',
            'name': 'Collabr_UAT_Google',
            'owner_name': 'Client',
            'allowed_models': 'gemini-3.5-flash-lite',
            'no_expiry': 'on',
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert b'Client-Managed (No Expiry)' in res.data

    with webhook_app.app_context():
        k = APIKeyMetadata.query.filter_by(name='Collabr_UAT_Google').first()
        assert k is not None
        assert k.expires_at is None
        assert k.rotation_interval_days == 0
        # Expiry scan should safely skip keys with no_expiry
        assert check_and_update_expiry_statuses(send_email=False) == {'updated_keys': 0, 'new_alerts': 0}

    assert client.get('/langfuse/dashboard').status_code == 200


def test_metrics_429_falls_back_to_observations():
    import io
    import urllib.error
    from app.services.langfuse_metrics_service import fetch_langfuse_spend

    obs_payload = json.dumps({
        'data': [
            {'name': 'seo-insights-openai', 'model': None, 'totalCost': 0.0023565},
            {'name': 'seo-insights-claude', 'model': None, 'totalCost': 0.02073},
            {'name': 'seo-insights-gemini', 'model': None, 'totalCost': 0.0039483},
        ],
        'meta': {},
    }).encode('utf-8')

    class _DummyObsResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return obs_payload

    def _fake_urlopen(req, timeout=12):
        if '/api/public/v2/metrics' in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 429, 'Rate limit', {}, io.BytesIO(b'{"code":"rate_limited"}'))
        return _DummyObsResp()

    with patch('urllib.request.urlopen', side_effect=_fake_urlopen):
        ok_o, res_o = fetch_langfuse_spend('pk', 'sk', provider='OpenAI', include_unmatched=False)
        ok_c, res_c = fetch_langfuse_spend('pk', 'sk', provider='Claude', include_unmatched=False)
        ok_g, res_g = fetch_langfuse_spend('pk', 'sk', provider='Google', include_unmatched=False)

    assert ok_o and abs(res_o['total_cost'] - 0.0023565) < 1e-9
    assert ok_c and abs(res_c['total_cost'] - 0.02073) < 1e-9
    assert ok_g and abs(res_g['total_cost'] - 0.0039483) < 1e-9


def test_admin_configurable_langfuse_sync_interval(webhook_app, client):
    from app.models import SystemSetting, User

    with webhook_app.app_context():
        admin = User(username='sync_admin', email='sa@example.com', role='Admin', is_active_account=True)
        admin.set_password('AdminPass123')
        db.session.add(admin)
        db.session.commit()

    login_page = client.get('/login')
    client.post(
        '/login',
        data={'csrf_token': _extract_csrf(login_page.data), 'username': 'sync_admin', 'password': 'AdminPass123'},
        follow_redirects=True,
    )
    settings_page = client.get('/admin/settings')
    res = client.post(
        '/admin/settings',
        data={
            'csrf_token': _extract_csrf(settings_page.data),
            'app_title': 'AI Key Manager',
            'expiry_notice_days': '30',
            'expiry_warning_days': '14',
            'expiry_critical_days': '7',
            'alert_recipient_emails': 'ops@example.com',
            'langfuse_sync_interval_hours': '6',
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    with webhook_app.app_context():
        assert SystemSetting.get_value('langfuse_sync_interval_hours') == '6'

    dash = client.get('/langfuse/dashboard')
    assert dash.status_code == 200
    assert b'Every 6 hrs' in dash.data
