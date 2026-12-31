import pytest
from datetime import datetime, timezone, timedelta
from app import create_app
from app.extensions import db
from app.models import User, Application, APIKeyMetadata, KeyRotationLog, ExpiryAlert, AuditLog, SystemSetting
from app.services.expiry_service import check_and_update_expiry_statuses
from app.services.rotation_service import sanitize_and_mask_key_identifier, perform_key_rotation

@pytest.fixture
def app():
    app = create_app('testing')
    
    with app.app_context():
        db.create_all()
        # Seed test admin & viewer
        admin = User(username='test_admin', email='admin@test.com', role='Admin')
        admin.set_password('AdminPass123')
        viewer = User(username='test_viewer', email='viewer@test.com', role='Viewer')
        viewer.set_password('ViewerPass123')
        db.session.add_all([admin, viewer])
        
        # Seed test app & key
        test_app = Application(
            name='Test AI App',
            owner_team='QA Team',
            contact_email='qa@test.com',
            environment='Production'
        )
        db.session.add(test_app)
        db.session.commit()
        
        test_key = APIKeyMetadata(
            name='Test OpenAI Key',
            provider='OpenAI',
            key_identifier='sk-proj-...99aa',
            environment='prod',
            openai_project='proj_test_core',
            allowed_models='gpt-4o, gpt-4o-mini',
            application_id=test_app.id,
            owner_name='Test Lead',
            owner_email='qa@test.com',
            team='QA Team',
            rotation_interval_days=90,
            last_rotated_at=datetime.now(timezone.utc),
            next_rotation_at=datetime.now(timezone.utc) + timedelta(days=90),
            expires_at=datetime.now(timezone.utc) + timedelta(days=5), # within critical 7d threshold
            status='Active'
        )
        db.session.add(test_key)
        db.session.commit()
        
    yield app
    
    with app.app_context():
        db.session.remove()
        db.drop_all()

@pytest.fixture
def test_client(app):
    return app.test_client()

def login(client, username, password):
    return client.post('/login', data={'username': username, 'password': password}, follow_redirects=True)

def logout(client):
    return client.get('/logout', follow_redirects=True)

def test_login_success(test_client):
    res = login(test_client, 'test_admin', 'AdminPass123')
    assert res.status_code == 200
    assert b'AI Key Dashboard' in res.data
    assert b'test_admin' in res.data

def test_login_invalid_password(test_client):
    res = login(test_client, 'test_admin', 'WrongPassword!')
    assert res.status_code == 200
    assert b'Invalid username or password' in res.data

def test_unauthenticated_redirect(test_client):
    res = test_client.get('/dashboard', follow_redirects=False)
    assert res.status_code == 302
    assert '/login' in res.headers['Location']

def test_role_authorization_viewer_blocked_from_admin_pages(test_client):
    login(test_client, 'test_viewer', 'ViewerPass123')
    
    # Try accessing admin users
    res = test_client.get('/admin/users', follow_redirects=True)
    assert res.status_code == 200
    assert b'Admin access is required' in res.data
    
    # Try accessing settings
    res = test_client.get('/admin/settings', follow_redirects=True)
    assert res.status_code == 200
    assert b'Admin access is required' in res.data

    # Try accessing key rotation (removed from viewer)
    res = test_client.get('/rotation', follow_redirects=True)
    assert res.status_code == 200
    assert b'Admin access is required' in res.data

    # Viewer sees Get Daily Report and NO Key Rotation or Recent Activities / Audit Logs
    dash = test_client.get('/dashboard')
    assert b'Get Daily Report' in dash.data
    assert b'--&gt;' in dash.data or b'-->' in dash.data
    assert b'Key Rotation' not in dash.data
    assert b'Recent Activities' not in dash.data
    assert b'Audit Logs' not in dash.data

    # Viewer blocked from Audit Logs and CSV export
    audit_res = test_client.get('/audit', follow_redirects=True)
    assert b'Admin access is required' in audit_res.data
    audit_export_res = test_client.get('/audit/export', follow_redirects=True)
    assert b'Admin access is required' in audit_export_res.data

    detail = test_client.get('/api-keys/1')
    assert b'Rotation History' not in detail.data
    assert b'Record Rotation' not in detail.data

    # Viewer blocked from Database and Email Monitoring tabs
    db_res = test_client.get('/admin/database', follow_redirects=True)
    assert b'Admin access is required' in db_res.data
    em_res = test_client.get('/admin/email-monitoring', follow_redirects=True)
    assert b'Admin access is required' in em_res.data

def test_role_authorization_admin_allowed(test_client):
    login(test_client, 'test_admin', 'AdminPass123')
    
    res = test_client.get('/admin/users')
    assert res.status_code == 200
    assert b'User Management' in res.data
    
    res = test_client.get('/admin/settings')
    assert res.status_code == 200
    assert b'System Governance Settings' in res.data

    res = test_client.get('/admin/database')
    assert res.status_code == 200
    assert b'Database Access Protected' in res.data

    # Wrong password rejected
    bad_unlock = test_client.post('/admin/database/unlock', data={'db_password': 'WrongPassword'}, follow_redirects=True)
    assert b'Incorrect database password' in bad_unlock.data

    # Unlock with valid database password
    unlock_res = test_client.post('/admin/database/unlock', data={'db_password': 'DbAdmin@2026'}, follow_redirects=True)
    assert unlock_res.status_code == 200
    assert b'Database Explorer' in unlock_res.data
    assert b'api_key_metadata' in unlock_res.data

    # Test edit row in database
    edit_res = test_client.post('/admin/database/edit', data={
        'table': 'api_key_metadata',
        'pk_col': 'id',
        'pk_val': '1',
        'col_owner_name': 'Updated DB Owner'
    }, follow_redirects=True)
    assert edit_res.status_code == 200
    assert b'Updated DB Owner' in edit_res.data

    # Test delete row in database
    del_res = test_client.post('/admin/database/delete', data={
        'table': 'api_key_metadata',
        'pk_col': 'id',
        'pk_val': '1'
    }, follow_redirects=True)
    assert del_res.status_code == 200
    assert b'deleted from' in del_res.data

def test_masking_security_never_stores_raw_keys(test_client):
    raw_key = "sk-proj-1234567890abcdef1234567890abcdef1234"
    masked = sanitize_and_mask_key_identifier(raw_key, 'OpenAI')
    assert "..." in masked
    assert masked == "sk-proj...1234"
    assert raw_key not in masked

def test_api_key_creation_admin(test_client, app):
    login(test_client, 'test_admin', 'AdminPass123')
    
    data = {
        'application_name': 'New Input App',
        'environment': 'UAT',
        'provider': 'Claude',
        'provider_key_id': 'key_ant_secret_99',
        'workspace_id': 'wrkspc_secret_01',
        'name': 'New Claude Key',
        'owner_name': 'Siddharth Verma',
        'allowed_models': 'claude-3-5-sonnet'
    }
    res = test_client.post('/api-keys/new', data=data, follow_redirects=True)
    assert res.status_code == 200
    assert b'New Claude Key' in res.data
    assert b'key_ant_secret_99' in res.data
    assert b'wrkspc_secret_01' in res.data
    
    with app.app_context():
        created = APIKeyMetadata.query.filter_by(name='New Claude Key').first()
        assert created is not None
        assert created.provider_key_id.startswith('gAAAAA')
        assert created.workspace_id.startswith('gAAAAA')
        assert created.decrypted_key_id == 'key_ant_secret_99'
        assert created.decrypted_workspace_id == 'wrkspc_secret_01'

def test_key_rotation_flow(test_client, app):
    login(test_client, 'test_admin', 'AdminPass123')
    
    # Rotate key #1
    rot_data = {
        'new_key_identifier': 'key_new_instant_8888',
        'reason': 'Instant test rotation',
        'notes': 'Verified immediately'
    }
    res = test_client.post('/rotation/1/rotate', data=rot_data, follow_redirects=True)
    assert res.status_code == 200
    assert b'rotated immediately' in res.data
    
    # Verify in DB within app context
    with app.app_context():
        key = db.session.get(APIKeyMetadata, 1)
        assert key.decrypted_key_id == 'key_new_instant_8888'
        assert key.provider_key_id.startswith('gAAAAA')
        assert key.next_rotation_at is None
        assert key.status == 'Active'
        assert key.days_until_expiry >= 29
        assert key.rotations.count() >= 1

def test_expiry_alerts_scan(test_client, app):
    # Key #1 has expires_at in 5 days, critical threshold is 7 days
    with app.app_context():
        result = check_and_update_expiry_statuses()
        assert result['new_alerts'] >= 1
        
        key = db.session.get(APIKeyMetadata, 1)
        assert key.status == 'Expiring Soon'
    
    # Check alert page via test client
    login(test_client, 'test_viewer', 'ViewerPass123')
    res = test_client.get('/alerts')
    assert res.status_code == 200
    assert b'Critical' in res.data

def test_audit_logs_and_csv_export(test_client):
    login(test_client, 'test_admin', 'AdminPass123')
    
    res = test_client.get('/audit')
    assert res.status_code == 200
    assert b'Audit Logs' in res.data

    # Verify all other redesigned pages return 200 OK
    for path in ['/dashboard', '/api-keys', '/api-keys/new', '/applications', '/rotation', '/alerts', '/admin/database', '/admin/settings', '/admin/email-monitoring']:
        page_res = test_client.get(path)
        assert page_res.status_code == 200, f"Failed on {path}"
    
    # CSV export
    csv_res = test_client.get('/audit/export')
    assert csv_res.status_code == 200
    assert csv_res.mimetype == 'text/csv'
    assert b'Timestamp (UTC)' in csv_res.data

    # Date-range filter on audit logs
    today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    filtered = test_client.get(f'/audit?date_from={today_str}&date_to={today_str}')
    assert filtered.status_code == 200
    assert b'USER_LOGIN' in filtered.data


def test_change_password_and_smtp_alert(test_client, app, monkeypatch):
    login(test_client, 'test_viewer', 'ViewerPass123')

    # Change password
    pw_res = test_client.post('/change-password', data={
        'current_password': 'ViewerPass123',
        'new_password': 'NewViewerPass99',
        'confirm_password': 'NewViewerPass99'
    }, follow_redirects=True)
    assert pw_res.status_code == 200
    assert b'password has been updated' in pw_res.data

    # Test SMTP email sending using .env / app.config with mocked SMTP
    sent_messages = []

    class DummySMTP:
        def __init__(self, host, port, timeout=15):
            self.host = host
            self.port = port
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def starttls(self):
            pass
        def login(self, user, password):
            assert user == 'alerts@test.com'
            assert password == 'secret-pw'
        def sendmail(self, from_addr, to_addrs, msg):
            sent_messages.append((from_addr, to_addrs, msg))

    import smtplib
    monkeypatch.setattr(smtplib, 'SMTP', DummySMTP)

    app.config['SMTP_HOST'] = 'smtp.test.com'
    app.config['SMTP_PORT'] = 587
    app.config['SMTP_USE_TLS'] = True
    app.config['SMTP_USER'] = 'alerts@test.com'
    app.config['SMTP_PASSWORD'] = 'secret-pw'
    app.config['SMTP_FROM_EMAIL'] = 'alerts@test.com'
    app.config['ALERT_RECIPIENT_EMAILS'] = 'ops@test.com'

    with app.app_context():
        ExpiryAlert.query.delete()
        db.session.commit()
        result = check_and_update_expiry_statuses()
        assert result['new_alerts'] >= 1
        assert len(sent_messages) == 1
        assert 'Test OpenAI Key' in sent_messages[0][2]

        # Test daily 10:30 AM IST reminder routine (sends once per IST day)
        from app.services.expiry_service import send_daily_expiry_reminders
        sent_messages.clear()
        count1 = send_daily_expiry_reminders()
        assert count1 == 1
        assert len(sent_messages) == 1
        # Calling again on the same IST day should not duplicate
        count2 = send_daily_expiry_reminders()
        assert count2 == 0
        assert len(sent_messages) == 1


def test_custom_404_page(test_client):
    res = test_client.get('/nonexistent-vault-route')
    assert res.status_code == 404
    assert b'Page Not Found' in res.data
    assert b'Go to Sign In' in res.data

    login(test_client, 'test_viewer', 'ViewerPass123')
    auth_res = test_client.get('/another-missing-page')
    assert auth_res.status_code == 404
    assert b'Back to Dashboard' in auth_res.data


def test_bulk_operations_and_csv_import_export(test_client, app):
    import io
    login(test_client, 'test_admin', 'AdminPass123')

    # CSV Import
    csv_body = (
        "name,application,environment,provider,owner_name,team,allowed_models,expires_at\n"
        "BulkKey_One,BulkApp,Production,OpenAI,Alice,Platform,gpt-4o,2027-01-15\n"
        "BulkKey_Two,BulkApp,UAT,Google,Bob,AI Ops,gemini-2.5-flash,none\n"
    )
    res_import = test_client.post(
        '/api-keys/import-csv',
        data={'csv_file': (io.BytesIO(csv_body.encode('utf-8')), 'keys.csv')},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    assert res_import.status_code == 200
    assert b'Imported 2 API key(s) successfully' in res_import.data

    with app.app_context():
        k1 = APIKeyMetadata.query.filter_by(name='BulkKey_One').first()
        k2 = APIKeyMetadata.query.filter_by(name='BulkKey_Two').first()
        assert k1 is not None and k2 is not None
        ids = [str(k1.id), str(k2.id)]

    # Bulk Assign Owner/Team
    res_owner = test_client.post(
        '/api-keys/bulk-update',
        data={
            'key_ids': ids,
            'bulk_action': 'assign_owner',
            'bulk_owner_name': 'Sharan',
            'bulk_team': 'Core AI',
        },
        follow_redirects=True,
    )
    assert res_owner.status_code == 200
    assert b'Bulk assigned owner/team' in res_owner.data

    # Bulk Update Expiry
    res_exp = test_client.post(
        '/api-keys/bulk-update',
        data={
            'key_ids': ids,
            'bulk_action': 'update_expiry',
            'bulk_expires_at': '2027-02-20',
        },
        follow_redirects=True,
    )
    assert res_exp.status_code == 200
    assert b'Bulk updated expiry date to 2027-02-20' in res_exp.data

    # CSV Export
    res_export = test_client.get(f"/api-keys/export-csv?ids={','.join(ids)}")
    assert res_export.status_code == 200
    assert b'BulkKey_One' in res_export.data
    assert b'Sharan' in res_export.data


def test_key_lifecycle_timeline_and_usage_summary(test_client, app):
    from datetime import date
    from app.models import LangfuseUsageHistory
    login(test_client, 'test_admin', 'AdminPass123')

    with app.app_context():
        key = APIKeyMetadata.query.first()
        assert key is not None
        db.session.add(LangfuseUsageHistory(
            key_id=key.id,
            application_id=key.application_id,
            usage_date=date(2026, 12, 20),
            window='1d',
            spend=0.05,
            severity='OK',
        ))
        db.session.add(LangfuseUsageHistory(
            key_id=key.id,
            application_id=key.application_id,
            usage_date=date(2026, 12, 21),
            window='1d',
            spend=0.50,
            severity='ALERT',
        ))
        db.session.commit()
        key_id = key.id

    res = test_client.get(f'/api-keys/{key_id}')
    assert res.status_code == 200
    assert b'Key Lifecycle &amp; Usage Timeline' in res.data
    assert b'API Key Registered' in res.data
    assert b'Spend Spike on 2026-12-21' in res.data


def test_langfuse_mom_comparison(test_client, app):
    from datetime import date
    from app.models import LangfuseUsageHistory
    login(test_client, 'test_admin', 'AdminPass123')

    with app.app_context():
        key = APIKeyMetadata.query.first()
        assert key is not None
        db.session.add(LangfuseUsageHistory(
            key_id=key.id,
            application_id=key.application_id,
            usage_date=date(2026, 11, 15),
            window='1d',
            spend=1.00,
            severity='OK',
        ))
        db.session.add(LangfuseUsageHistory(
            key_id=key.id,
            application_id=key.application_id,
            usage_date=date(2026, 12, 15),
            window='1d',
            spend=1.50,
            severity='OK',
        ))
        db.session.commit()

    res = test_client.get('/langfuse/dashboard?month=2026-12')
    assert res.status_code == 200
    assert b'Month-over-Month Comparison (2026-12 vs 2026-11)' in res.data
    assert b'momComparisonChart' in res.data
    assert b'btnRange6M' in res.data
    assert b'2026-07' in res.data


def test_quick_search_command_palette_api(test_client):
    login(test_client, 'test_viewer', 'ViewerPass123')
    res = test_client.get('/api/quick-search?q=Langfuse')
    assert res.status_code == 200
    payload = res.get_json()
    assert 'pages' in payload
    assert 'keys' in payload
    assert 'applications' in payload
    assert 'providers' in payload
    assert any('Langfuse' in p['title'] for p in payload['pages'])
    # Viewer should not see admin-only pages
    res_admin_page = test_client.get('/api/quick-search?q=User Management').get_json()
    assert not any(p['title'] == 'User Management' for p in res_admin_page['pages'])


def test_langfuse_usage_csv_and_pdf_export_with_filters(test_client, app):
    from datetime import date
    from app.models import LangfuseUsageHistory
    login(test_client, 'test_admin', 'AdminPass123')

    with app.app_context():
        key = APIKeyMetadata.query.first()
        assert key is not None
        db.session.add(LangfuseUsageHistory(
            key_id=key.id,
            application_id=key.application_id,
            usage_date=date(2026, 12, 22),
            window='1d',
            spend=0.42,
            severity='OK',
        ))
        db.session.commit()
        app_id = key.application_id
        provider = key.provider

    csv_res = test_client.get(
        f'/langfuse/dashboard/export?format=csv&month=2026-12&day=2026-12-22&application_id={app_id}&provider={provider}'
    )
    assert csv_res.status_code == 200
    assert csv_res.mimetype == 'text/csv'
    assert b'2026-12-22' in csv_res.data
    assert b'0.42' in csv_res.data

    pdf_res = test_client.get(
        f'/langfuse/dashboard/export?format=pdf&month=2026-12&day=2026-12-22&application_id={app_id}&provider={provider}'
    )
    assert pdf_res.status_code == 200
    assert pdf_res.mimetype == 'application/pdf'
    assert pdf_res.data.startswith(b'%PDF-1.4')
    assert b'%%EOF' in pdf_res.data


def test_bugfix_regressions_window_days_key_delete_and_open_redirect(test_client, app):
    from datetime import date
    from unittest.mock import patch
    from app.models import LangfuseUsageHistory
    from app.services.langfuse_metrics_service import WINDOW_DAYS, fetch_langfuse_spend

    assert WINDOW_DAYS['7d'] == 7
    assert WINDOW_DAYS['30d'] == 30

    # Ensure 7d window fetch does not raise NameError
    with patch('urllib.request.urlopen') as mock_open:
        mock_open.return_value.__enter__.return_value.read.return_value = b'{"data": []}'
        ok, res = fetch_langfuse_spend('pk-lf-x', 'sk-lf-x', window='7d')
        assert ok is True
        assert res['window'] == '7d'

    # Ensure login ignores protocol-relative open redirect //evil.com
    res_login = test_client.post(
        '/login?next=//evil.com',
        data={'username': 'test_admin', 'password': 'AdminPass123'},
        follow_redirects=False,
    )
    assert res_login.status_code == 302
    assert 'evil.com' not in res_login.headers.get('Location', '')

    # Ensure deleting an API key with LangfuseUsageHistory succeeds cleanly
    with app.app_context():
        k = APIKeyMetadata(name='TempDeleteKey', provider='OpenAI', environment='UAT', owner_name='Tester')
        db.session.add(k)
        db.session.flush()
        db.session.add(LangfuseUsageHistory(
            key_id=k.id,
            usage_date=date(2026, 12, 28),
            window='1d',
            spend=0.12,
            severity='OK',
        ))
        db.session.commit()
        del_id = k.id

    del_res = test_client.post(f'/api-keys/{del_id}/delete', follow_redirects=True)
    assert del_res.status_code == 200
    assert b'deleted' in del_res.data


def test_langfuse_model_token_latency_sync_and_dashboard(test_client, app):
    from datetime import date, datetime, timezone
    from unittest.mock import patch
    from app.models import LangfuseModelUsage, LangfuseUsageHistory
    from app.services.crypto_service import encrypt_value
    from app.services.langfuse_metrics_service import backfill_langfuse_history, sync_key_usage

    login(test_client, 'test_admin', 'AdminPass123')

    with app.app_context():
        k = APIKeyMetadata(
            name='ModelTest_Prod',
            provider='OpenAI',
            environment='Production',
            owner_name='Tester',
            langfuse_public_key=encrypt_value('pk-lf-model'),
            langfuse_secret_key=encrypt_value('sk-lf-model'),
            langfuse_window='1d',
            status='Active',
        )
        db.session.add(k)
        db.session.commit()
        key_id = k.id

        mock_rows = [{
            'providedModelName': 'gpt-4o',
            'sum_totalCost': 0.25,
            'count_count': 42,
            'sum_inputTokens': 12000,
            'sum_outputTokens': 3500,
            'sum_totalTokens': 15500,
            'avg_latency': 1.45,
        }]
        with patch('app.services.langfuse_metrics_service._fetch_raw_metrics_rows', return_value=(True, mock_rows)):
            ok, info = sync_key_usage(k)
            assert ok is True
            assert info['calls_count'] == 42
            assert info['total_tokens'] == 15500

        # Backfill preserves existing manual spend while adding model breakdown
        manual_day = date(2026, 12, 21)
        db.session.add(LangfuseUsageHistory(
            key_id=key_id,
            usage_date=manual_day,
            window='1d',
            spend=1.23,
            severity='OK',
        ))
        db.session.commit()

        backfill_rows = [{
            'time_dimension': '2026-12-21T00:00:00Z',
            'providedModelName': 'gpt-4o-mini',
            'sum_totalCost': 0.0,
            'count_count': 10,
            'sum_inputTokens': 500,
            'sum_outputTokens': 200,
            'sum_totalTokens': 700,
            'avg_latency': 0.8,
        }]
        with patch('app.services.langfuse_metrics_service._fetch_raw_metrics_rows', return_value=(True, backfill_rows)):
            bf = backfill_langfuse_history(days=30)
            assert bf['days_updated'] >= 1
            hist = LangfuseUsageHistory.query.filter_by(key_id=key_id, usage_date=manual_day).first()
            assert hist.spend == 1.23
            assert hist.calls_count == 10
            assert LangfuseModelUsage.query.filter_by(key_id=key_id, model_name='gpt-4o-mini').first() is not None

    today_month = datetime.now(timezone.utc).strftime('%Y-%m')
    dash = test_client.get(f'/langfuse/dashboard?month={today_month}')
    assert dash.status_code == 200
    assert b'Top Models by Spend' in dash.data
    assert b'gpt-4o' in dash.data


def test_provider_credit_runway_and_alerts(test_client, app):
    from datetime import date, timedelta
    from unittest.mock import patch
    from app.models import APIKeyMetadata, Application, LangfuseUsageHistory, ProviderCredit
    from app.services.provider_credit_service import (
        calculate_provider_runway,
        check_and_send_low_credit_alerts,
    )

    login(test_client, 'test_admin', 'AdminPass123')

    with app.app_context():
        app_collabr = Application(name='CollabrTest', owner_team='Platform')
        app_alfred = Application(name='AlfredTest', owner_team='Platform')
        db.session.add_all([app_collabr, app_alfred])
        db.session.flush()

        key_collabr = APIKeyMetadata(
            name='CollabrGeminiKey',
            provider='Google',
            environment='Production',
            owner_name='Tester',
            application_id=app_collabr.id,
            status='Active',
        )
        key_alfred = APIKeyMetadata(
            name='AlfredGeminiKey',
            provider='Google',
            environment='Production',
            owner_name='Tester',
            application_id=app_alfred.id,
            status='Active',
        )
        db.session.add_all([key_collabr, key_alfred])
        db.session.flush()

        today = date.today()
        # Collabr spends $2/day, Alfred spends $1/day (last 7 days)
        for i in range(7):
            d = today - timedelta(days=i)
            db.session.add(LangfuseUsageHistory(
                key_id=key_collabr.id, application_id=app_collabr.id,
                usage_date=d, window='1d', spend=2.0, severity='OK',
            ))
            db.session.add(LangfuseUsageHistory(
                key_id=key_alfred.id, application_id=app_alfred.id,
                usage_date=d, window='1d', spend=1.0, severity='OK',
            ))
        db.session.commit()
        collabr_id = app_collabr.id
        alfred_id = app_alfred.id

    with patch('app.services.provider_credit_service._fetch_live_usd_to_inr', return_value=85.0):
        as_of = (today - timedelta(days=4)).isoformat()  # 5 days
        # Account 1: Collabr Gemini in USD ($20 - 5*$2 = $10 left, $2/day -> 5d left)
        resp = test_client.post('/langfuse/provider-credit', data={
            'provider_name': 'Google',
            'account_name': 'Collabr Gemini',
            'currency': 'USD',
            'application_ids': [str(collabr_id)],
            'current_balance_usd': '20.00',
            'as_of_date': as_of,
            'low_balance_threshold_usd': '5.00',
            'low_days_threshold': '7',
            'action': 'save',
        }, follow_redirects=True)
        assert resp.status_code == 200
        assert b'Saved Collabr Gemini balance' in resp.data

        # Account 2: Alfred Gemini in INR (₹1000 - 5*$1*85 = ₹575 left, ₹85/day)
        resp_inr = test_client.post('/langfuse/provider-credit', data={
            'provider_name': 'Google',
            'account_name': 'Alfred Gemini',
            'currency': 'INR',
            'usd_to_inr_rate': '85.0',
            'application_ids': [str(alfred_id)],
            'current_balance_usd': '1000.00',
            'as_of_date': as_of,
            'low_balance_threshold_usd': '200.00',
            'low_days_threshold': '7',
            'action': 'save',
        }, follow_redirects=True)
        assert resp_inr.status_code == 200
        assert b'Alfred Gemini' in resp_inr.data

        with app.app_context():
            pc_usd = ProviderCredit.query.filter_by(account_name='Collabr Gemini').first()
            pc_inr = ProviderCredit.query.filter_by(account_name='Alfred Gemini').first()
            assert pc_usd is not None and pc_inr is not None

            info_usd = calculate_provider_runway(pc_usd, today=today, live_usd_to_inr=85.0)
            assert abs(info_usd['remaining_usd'] - 10.0) < 1e-6
            assert info_usd['runway_days'] == 5
            assert info_usd['status'] == 'Low'

            info_inr = calculate_provider_runway(pc_inr, today=today, live_usd_to_inr=85.0)
            assert info_inr['currency'] == 'INR'
            assert abs(info_inr['remaining_usd'] - 575.0) < 1e-6
            assert abs(info_inr['avg_daily_burn'] - 85.0) < 1e-6
            assert info_inr['runway_days'] == 6

            with patch('app.services.email_service.send_provider_credit_alert_email', return_value=(True, 'Sent')) as mock_mail:
                sent_1 = check_and_send_low_credit_alerts(cooldown_hours=24, today=today)
                sent_2 = check_and_send_low_credit_alerts(cooldown_hours=24, today=today)
                assert sent_1 == 2
                assert sent_2 == 0
                assert mock_mail.call_count == 2

            pc_usd_id = pc_usd.id
            pc_inr_id = pc_inr.id

        # Quick top-up +$10 on Collabr Gemini
        topup_resp = test_client.post('/langfuse/provider-credit', data={
            'credit_id': str(pc_usd_id),
            'provider_name': 'Google',
            'topup_amount_usd': '10.00',
            'action': 'topup',
        }, follow_redirects=True)
        assert topup_resp.status_code == 200
        assert b'Added +$10.00' in topup_resp.data

        dash = test_client.get('/langfuse/dashboard')
        assert dash.status_code == 200
        assert b'Collabr Gemini' in dash.data
        assert b'Alfred Gemini' in dash.data

        # Delete both accounts
        for cid in (pc_usd_id, pc_inr_id):
            del_resp = test_client.post('/langfuse/provider-credit', data={
                'credit_id': str(cid),
                'action': 'delete',
            }, follow_redirects=True)
            assert del_resp.status_code == 200

        with app.app_context():
            assert ProviderCredit.query.filter_by(provider_name='Google').count() == 0


def test_elevenlabs_subscription_sync_and_dashboard(test_client, app):
    from unittest.mock import MagicMock, patch
    from app.services.elevenlabs_service import get_elevenlabs_snapshot

    login(test_client, 'test_admin', 'AdminPass123')
    app.config['ELEVENLABS_API_KEY'] = 'xi-test-key-123'

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        'tier': 'creator',
        'status': 'active',
        'character_count': 25000,
        'character_limit': 100000,
        'next_character_count_reset_unix': 1800000000,
    }

    with patch('app.services.elevenlabs_service.requests.get', return_value=mock_resp):
        resp = test_client.post('/langfuse/elevenlabs/sync', follow_redirects=True)
        assert resp.status_code == 200
        assert b'Synced ElevenLabs subscription' in resp.data
        assert b'ElevenLabs Subscription' in resp.data
        assert b'Creator' in resp.data
        assert b'75,000' in resp.data

    with app.app_context():
        snap = get_elevenlabs_snapshot(auto_fetch_if_missing=False)
        assert snap['has_data'] is True
        assert snap['remaining_characters'] == 75000
        assert snap['used_pct'] == 25.0
        assert snap['health_status'] == 'Healthy'

    app.config['ELEVENLABS_API_KEY'] = ''
