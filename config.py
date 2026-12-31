import os
from datetime import timedelta
from urllib.parse import quote_plus
from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
load_dotenv(os.path.join(BASE_DIR, '.env'))

class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY', 'ai-key-manager-super-secure-key-2026-prod-fallback')
    ELEVENLABS_API_KEY = os.environ.get('ELEVENLABS_API_KEY', '').strip()
    
    # SQLite Database location: backend/instance or instance/
    INSTANCE_DIR = os.path.join(BASE_DIR, 'instance')
    os.makedirs(INSTANCE_DIR, exist_ok=True)
    _raw_db_url = os.environ.get('DATABASE_URL', '').strip()
    if not _raw_db_url:
        _db_host = os.environ.get('DB_HOST', '').strip()
        _db_name = os.environ.get('DB_NAME', '').strip()
        _db_user = os.environ.get('DB_USER', '').strip()
        _db_pass = os.environ.get('DB_PASSWORD', '')
        if _db_host or _db_name or _db_user:
            _db_engine = os.environ.get('DB_ENGINE', 'mysql').strip().lower()
            _db_port = os.environ.get('DB_PORT', '5432' if _db_engine.startswith('postg') else '3306').strip()
            _scheme = 'postgresql+psycopg2' if _db_engine.startswith('postg') else 'mysql+pymysql'
            _auth = f"{quote_plus(_db_user)}:{quote_plus(_db_pass)}@" if _db_user else ''
            _raw_db_url = f"{_scheme}://{_auth}{_db_host or 'localhost'}:{_db_port}/{_db_name}"
    if _raw_db_url.startswith('postgres://'):
        _raw_db_url = _raw_db_url.replace('postgres://', 'postgresql+psycopg2://', 1)
    elif _raw_db_url.startswith('postgresql://'):
        _raw_db_url = _raw_db_url.replace('postgresql://', 'postgresql+psycopg2://', 1)
    elif _raw_db_url.startswith('mysql://'):
        _raw_db_url = _raw_db_url.replace('mysql://', 'mysql+pymysql://', 1)
    SQLALCHEMY_DATABASE_URI = _raw_db_url or f"sqlite:///{os.path.join(INSTANCE_DIR, 'ai_key_manager.db')}"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    if SQLALCHEMY_DATABASE_URI.startswith('postgresql'):
        SQLALCHEMY_ENGINE_OPTIONS = {
            'pool_pre_ping': True,
            'pool_recycle': 180,
            'pool_use_lifo': True,
            'connect_args': {
                'keepalives': 1,
                'keepalives_idle': 30,
                'keepalives_interval': 10,
                'keepalives_count': 5,
            },
        }
    elif SQLALCHEMY_DATABASE_URI.startswith('mysql'):
        SQLALCHEMY_ENGINE_OPTIONS = {
            'pool_pre_ping': True,
            'pool_recycle': 180,
            'pool_use_lifo': True,
            'connect_args': {
                'charset': 'utf8mb4',
            },
        }
    else:
        SQLALCHEMY_ENGINE_OPTIONS = {}
    
    # Session security
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    
    # Application Info
    APP_NAME = "AI Key Manager"
    APP_VERSION = "1.0.0"

    # SMTP Email Configuration (loaded strictly from .env / environment)
    SMTP_HOST = os.environ.get('SMTP_HOST', '')
    SMTP_PORT = int(os.environ.get('SMTP_PORT', 587))
    SMTP_USE_TLS = os.environ.get('SMTP_USE_TLS', 'true').lower() in ('true', '1', 'yes')
    SMTP_USER = os.environ.get('SMTP_USER', '')
    SMTP_PASSWORD = os.environ.get('SMTP_PASSWORD', '')
    SMTP_FROM_EMAIL = os.environ.get('SMTP_FROM_EMAIL', os.environ.get('SMTP_USER', ''))
    BREVO_API_KEY = os.environ.get('BREVO_API_KEY', '')
    BREVO_SENDER_EMAIL = os.environ.get('BREVO_SENDER_EMAIL', os.environ.get('SMTP_FROM_EMAIL', os.environ.get('SMTP_USER', '')))
    BREVO_SENDER_NAME = os.environ.get('BREVO_SENDER_NAME', 'AI Key Manager')
    ALERT_RECIPIENT_EMAILS = os.environ.get('ALERT_RECIPIENT_EMAILS', '')
    LANGFUSE_WEBHOOK_SECRET = os.environ.get('LANGFUSE_WEBHOOK_SECRET', '')
    APP_BASE_URL = os.environ.get('APP_BASE_URL', 'http://127.0.0.1:5001')
    DATABASE_ACCESS_PASSWORD = os.environ.get('DATABASE_ACCESS_PASSWORD', 'DbAdmin@2026')

class DevelopmentConfig(Config):
    DEBUG = True

class ProductionConfig(Config):
    DEBUG = False

class TestingConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    SQLALCHEMY_ENGINE_OPTIONS = {}
    SMTP_HOST = ''
    SMTP_USER = ''
    SMTP_PASSWORD = ''
    BREVO_API_KEY = ''
    BREVO_SENDER_EMAIL = ''
    ALERT_RECIPIENT_EMAILS = ''
    LANGFUSE_WEBHOOK_SECRET = ''

config_by_name = {
    'development': DevelopmentConfig,
    'production': ProductionConfig,
    'testing': TestingConfig,
    'default': DevelopmentConfig
}
