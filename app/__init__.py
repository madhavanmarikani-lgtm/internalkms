import logging
import os
from datetime import datetime
from logging.handlers import RotatingFileHandler
from zoneinfo import ZoneInfo
from flask import Flask
from config import config_by_name
from app.extensions import db, login_manager, migrate, csrf


class _ISTFormatter(logging.Formatter):
    """Format log timestamps in IST (Asia/Kolkata)."""
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=ZoneInfo('Asia/Kolkata'))
        return dt.strftime(datefmt or '%Y-%m-%d %I:%M:%S %p IST')


def _configure_logging(app):
    """Configure rotating app.log and scheduler.log files in <BASE_DIR>/logs."""
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    logs_dir = os.path.join(base_dir, 'logs')
    os.makedirs(logs_dir, exist_ok=True)

    formatter = _ISTFormatter('%(asctime)s | %(levelname)s | %(name)s | %(message)s')

    app_log_path = os.path.join(logs_dir, 'app.log')
    if not any(isinstance(h, RotatingFileHandler) and getattr(h, 'baseFilename', None) == app_log_path for h in app.logger.handlers):
        app_handler = RotatingFileHandler(app_log_path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding='utf-8')
        app_handler.setLevel(logging.INFO)
        app_handler.setFormatter(formatter)
        app.logger.addHandler(app_handler)
        app.logger.setLevel(logging.INFO)

    sched_logger = logging.getLogger('internalapikms.scheduler')
    sched_log_path = os.path.join(logs_dir, 'scheduler.log')
    if not any(isinstance(h, RotatingFileHandler) and getattr(h, 'baseFilename', None) == sched_log_path for h in sched_logger.handlers):
        sched_handler = RotatingFileHandler(sched_log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8')
        sched_handler.setLevel(logging.INFO)
        sched_handler.setFormatter(formatter)
        sched_logger.addHandler(sched_handler)
        sched_logger.addHandler(app_handler) if 'app_handler' in locals() else None
        sched_logger.setLevel(logging.INFO)

    aps_logger = logging.getLogger('apscheduler')
    if not any(isinstance(h, RotatingFileHandler) and getattr(h, 'baseFilename', None) == sched_log_path for h in aps_logger.handlers):
        aps_handler = RotatingFileHandler(sched_log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8')
        aps_handler.setLevel(logging.INFO)
        aps_handler.setFormatter(formatter)
        aps_logger.addHandler(aps_handler)
        aps_logger.setLevel(logging.INFO)

    app.logger.info(f"Application initialized (config={os.environ.get('FLASK_CONFIG', 'default')})")

def ensure_schema_columns():
    """Safely add new optional columns to existing SQLite databases."""
    from sqlalchemy import inspect, text
    inspector = inspect(db.engine)
    if inspector.has_table('applications'):
        cols = {c['name'] for c in inspector.get_columns('applications')}
        if 'server_provider' not in cols:
            db.session.execute(text('ALTER TABLE applications ADD COLUMN server_provider VARCHAR(80)'))
            db.session.commit()
        if 'langfuse_webhook_secret' not in cols:
            db.session.execute(text('ALTER TABLE applications ADD COLUMN langfuse_webhook_secret TEXT'))
            db.session.commit()
        if 'langfuse_public_key' not in cols:
            db.session.execute(text('ALTER TABLE applications ADD COLUMN langfuse_public_key TEXT'))
            db.session.commit()
        if 'langfuse_secret_key' not in cols:
            db.session.execute(text('ALTER TABLE applications ADD COLUMN langfuse_secret_key TEXT'))
            db.session.commit()
        if 'langfuse_host' not in cols:
            db.session.execute(text('ALTER TABLE applications ADD COLUMN langfuse_host VARCHAR(255)'))
            db.session.commit()
    if inspector.has_table('api_key_metadata'):
        key_cols = {c['name'] for c in inspector.get_columns('api_key_metadata')}
        if 'langfuse_webhook_secret' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_webhook_secret TEXT'))
            db.session.commit()
        if 'langfuse_warning_limit' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_warning_limit FLOAT'))
            db.session.commit()
        if 'langfuse_alert_limit' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_alert_limit FLOAT'))
            db.session.commit()
        if 'langfuse_window' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_window VARCHAR(30)'))
            db.session.commit()
        if 'langfuse_last_severity' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_last_severity VARCHAR(20)'))
            db.session.commit()
        if 'langfuse_last_spend' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_last_spend FLOAT'))
            db.session.commit()
        if 'langfuse_last_synced_at' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_last_synced_at TIMESTAMP'))
            db.session.commit()
        if 'langfuse_public_key' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_public_key TEXT'))
            db.session.commit()
        if 'langfuse_secret_key' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_secret_key TEXT'))
            db.session.commit()
        if 'langfuse_host' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_host VARCHAR(255)'))
            db.session.commit()
        if 'langfuse_alerts_enabled' not in key_cols:
            db.session.execute(text('ALTER TABLE api_key_metadata ADD COLUMN langfuse_alerts_enabled BOOLEAN NOT NULL DEFAULT TRUE'))
            db.session.commit()
    if inspector.has_table('ai_providers'):
        prov_cols = {c['name'] for c in inspector.get_columns('ai_providers')}
        if 'show_project_name' not in prov_cols:
            db.session.execute(text('ALTER TABLE ai_providers ADD COLUMN show_project_name BOOLEAN NOT NULL DEFAULT TRUE'))
            db.session.commit()
        if 'show_key_id' not in prov_cols:
            db.session.execute(text('ALTER TABLE ai_providers ADD COLUMN show_key_id BOOLEAN NOT NULL DEFAULT TRUE'))
            db.session.commit()
        if 'show_workspace_id' not in prov_cols:
            db.session.execute(text('ALTER TABLE ai_providers ADD COLUMN show_workspace_id BOOLEAN NOT NULL DEFAULT FALSE'))
            db.session.commit()
    if inspector.has_table('langfuse_alert_logs'):
        lf_cols = {c['name'] for c in inspector.get_columns('langfuse_alert_logs')}
        if 'key_id' not in lf_cols:
            db.session.execute(text('ALTER TABLE langfuse_alert_logs ADD COLUMN key_id INTEGER'))
            db.session.commit()
    if inspector.has_table('provider_credits'):
        pc_cols = {c['name'] for c in inspector.get_columns('provider_credits')}
        if 'current_balance_usd' not in pc_cols:
            db.session.execute(text('ALTER TABLE provider_credits ADD COLUMN current_balance_usd FLOAT'))
            db.session.commit()
        if 'account_name' not in pc_cols:
            db.session.execute(text("ALTER TABLE provider_credits ADD COLUMN account_name VARCHAR(100) NOT NULL DEFAULT 'Default Account'"))
            db.session.commit()
        if 'currency' not in pc_cols:
            db.session.execute(text("ALTER TABLE provider_credits ADD COLUMN currency VARCHAR(10) NOT NULL DEFAULT 'USD'"))
            db.session.commit()
        if 'usd_to_inr_rate' not in pc_cols:
            db.session.execute(text('ALTER TABLE provider_credits ADD COLUMN usd_to_inr_rate FLOAT'))
            db.session.commit()
        # Drop old unique index on provider_name if present so multiple accounts per provider work
        for idx in inspector.get_indexes('provider_credits'):
            if idx.get('unique') and idx.get('column_names') == ['provider_name']:
                idx_name = idx.get('name')
                if idx_name:
                    try:
                        db.session.execute(text(f'DROP INDEX {idx_name} ON provider_credits'))
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        try:
                            db.session.execute(text(f'DROP INDEX IF EXISTS {idx_name}'))
                            db.session.commit()
                        except Exception:
                            db.session.rollback()
    if inspector.has_table('langfuse_usage_history'):
        hist_cols = {c['name'] for c in inspector.get_columns('langfuse_usage_history')}
        for col_name, col_def in (
            ('calls_count', 'INTEGER NOT NULL DEFAULT 0'),
            ('input_tokens', 'INTEGER NOT NULL DEFAULT 0'),
            ('output_tokens', 'INTEGER NOT NULL DEFAULT 0'),
            ('total_tokens', 'INTEGER NOT NULL DEFAULT 0'),
            ('avg_latency_sec', 'FLOAT'),
        ):
            if col_name not in hist_cols:
                db.session.execute(text(f'ALTER TABLE langfuse_usage_history ADD COLUMN {col_name} {col_def}'))
                db.session.commit()


def create_app(config_name=None):
    if not config_name:
        config_name = os.environ.get('FLASK_CONFIG', 'default')
        
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(config_by_name[config_name])

    if not app.config.get('TESTING'):
        _configure_logging(app)
    
    # Ensure the instance folder exists
    try:
        os.makedirs(app.instance_path, exist_ok=True)
    except OSError:
        pass
        
    # Initialize extensions
    db.init_app(app)
    login_manager.init_app(app)
    migrate.init_app(app, db)
    csrf.init_app(app)
    
    # Register blueprints
    from app.auth.routes import auth_bp
    from app.dashboard.routes import dashboard_bp
    from app.api_keys.routes import api_keys_bp
    from app.applications.routes import applications_bp
    from app.rotation.routes import rotation_bp
    from app.alerts.routes import alerts_bp
    from app.audit.routes import audit_bp
    from app.admin.routes import admin_bp
    from app.webhooks.routes import webhooks_bp
    from app.langfuse.routes import langfuse_bp
    
    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(api_keys_bp)
    app.register_blueprint(applications_bp)
    app.register_blueprint(rotation_bp)
    app.register_blueprint(alerts_bp)
    app.register_blueprint(audit_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(webhooks_bp)
    app.register_blueprint(langfuse_bp)

    @app.template_filter('usd')
    def usd_filter(value):
        from app.services.langfuse_metrics_service import format_usd
        return format_usd(value)

    @app.template_filter('compact_num')
    def compact_num_filter(value):
        try:
            n = int(value or 0)
        except (TypeError, ValueError):
            return '0'
        if n >= 1_000_000:
            return f"{n / 1_000_000:.2f}M".rstrip('0').rstrip('.')
        if n >= 1_000:
            return f"{n / 1_000:.1f}K".rstrip('0').rstrip('.')
        return f"{n:,}"

    @app.template_filter('ist')
    def ist_filter(value):
        if not value:
            return 'Never'
        from datetime import timezone
        from zoneinfo import ZoneInfo
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo('Asia/Kolkata')).strftime('%Y-%m-%d %I:%M %p IST')

    @app.errorhandler(404)
    def page_not_found(error):
        from flask import render_template
        return render_template('errors/404.html'), 404

    # Start daily 10:30 AM IST reminder scheduler
    from app.services.scheduler_service import init_scheduler
    init_scheduler(app)

    if not app.config.get('TESTING'):
        with app.app_context():
            try:
                db.create_all()
                ensure_schema_columns()
                from app.models import User
                if not User.query.first():
                    from seed import ensure_default_users
                    ensure_default_users()
                from app.services.catalog_service import ensure_default_catalog
                ensure_default_catalog()
            except Exception as exc:
                app.logger.warning(f"Startup DB initialization note: {exc}")
            finally:
                db.session.remove()
                db.engine.dispose()
    
    # Context processor to inject system name, unread alert count, and daily report keys
    @app.context_processor
    def inject_global_data():
        from app.models import SystemSetting, ExpiryAlert, APIKeyMetadata, LangfuseAlertLog
        from flask_login import current_user
        app_name = SystemSetting.get_value('app_title', 'AI Key Manager')
        unack_alerts = 0
        unack_langfuse = 0
        daily_report_keys = []
        if current_user and current_user.is_authenticated:
            try:
                unack_alerts = ExpiryAlert.query.filter_by(is_acknowledged=False).count()
                unack_langfuse = LangfuseAlertLog.query.filter_by(is_acknowledged=False).count()
                daily_report_keys = APIKeyMetadata.query.order_by(APIKeyMetadata.updated_at.desc()).all()
            except Exception:
                unack_alerts = 0
                unack_langfuse = 0
                daily_report_keys = []
        return dict(
            global_app_title=app_name,
            global_unack_alerts=unack_alerts,
            global_unack_langfuse=unack_langfuse,
            global_daily_report_keys=daily_report_keys
        )
        
    return app
