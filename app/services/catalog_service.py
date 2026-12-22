from app.extensions import db
from app.models import AIModel, AIProvider

DEFAULT_PROVIDER_MODELS = {
    'OpenAI': [
        'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6.1-terra', 'gpt-6-luna', 'gpt-6-astra',
        'gpt-6.1-sol', 'gpt-6-sol', 'gpt-5.6-sol', 'gpt-5.6-terra', 'gpt-5.6-luna',
        'gpt-5.5', 'gpt-5.5-pro', 'gpt-5.4', 'gpt-5.4-pro', 'gpt-5.4-mini',
        'gpt-5.2', 'gpt-5.2-pro', 'gpt-image-2.6-sunburst', 'gpt-image-2.6-flare',
        'gpt-image-2.5-sunburst', 'gpt-image-2.5-flare', 'gpt-live-1.1', 'gpt-live-1',
        'gpt-realtime-2.1', 'gpt-realtime-2.1-mini', 'gpt-realtime-2', 'gpt-realtime-1.5',
        'gpt-realtime-translate', 'gpt-live-transcribe', 'gpt-realtime-whisper',
        'gpt-audio-1.5', 'gpt-transcribe', 'text-embedding-3-large',
        'text-embedding-3-small', 'text-embedding-ada-002', 'omni-moderation-latest',
        'gpt-oss-120b', 'gpt-oss-20b', 'gpt-6-cyber', 'gpt-5.6-cyber', 'gpt-rosalind',
        'gpt-4o', 'gpt-4o-mini', 'gpt-4o-mini-tts', 'gpt-4o-mini-transcribe',
        'gpt-4.1', 'gpt-4.1-mini', 'gpt-4.1-nano', 'gpt-4-turbo', 'gpt-4',
        'gpt-3.5-turbo', 'gpt-5-mini', 'gpt-5-nano', 'o1', 'o1-pro', 'o3', 'o3-mini', 'o4-mini',
    ],
    'Google': [
        'gemini-4-argon', 'gemini-4-hydrogen', 'gemini-4-neon', 'gemini-4-carbon',
        'gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-3.6-flash', 'gemini-3.5-flash',
        'gemini-3.5-flash-lite', 'gemini-3.1-pro-preview', 'gemini-3.1-flash-lite',
        'gemini-3-flash-preview', 'gemini-nano-banana-2.1', 'gemini-3.1-flash-image',
        'gemini-3.1-flash-lite-image', 'gemini-3-pro-image', 'gemini-2.5-flash-image',
        'veo-3.1-generate-preview', 'veo-3.1-fast-generate-preview', 'veo-3.1-lite-generate-preview',
        'gemini-3.8-flash-tts', 'gemini-3.8-flash-lite-tts', 'gemini-3.5-transcribe',
        'gemini-3.5-transcribe-live', 'gemini-3.5-live-translate-preview',
        'gemini-3.1-flash-tts-preview', 'gemini-3.8-live', 'gemini-3.8-live-extended-thinking',
        'gemini-3.1-flash-live-preview', 'gemini-embedding-2', 'gemini-embedding-2-preview',
        'gemini-embedding-001', 'gemma-4-26b-a4b-it', 'gemma-4-31b-it',
        'gemini-robotics-er-2-preview', 'deep-research-preview-04-2026',
        'deep-research-pro-preview-12-2025', 'lyria-3-clip-preview', 'lyria-3-pro-preview',
    ],
    'Claude': [
        'claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5', 'claude-fable-5-2',
        'claude-opus-5', 'claude-sonnet-5', 'claude-fable-5-1', 'claude-fable-5',
        'claude-mythos-5-2', 'claude-mythos-5-1', 'claude-mythos-5', 'claude-opus-4-8',
        'claude-opus-4-7', 'claude-opus-4-6', 'claude-opus-4-5-20251101', 'claude-sonnet-4-6',
        'claude-sonnet-4-5-20250929', 'claude-haiku-4-5-20251001', 'claude-opus-4-1',
        'claude-opus-4-0', 'claude-sonnet-4-0', 'claude-3-7-sonnet-20250219',
        'claude-3-5-sonnet-20241022', 'claude-3-5-haiku-20241022', 'claude-3-haiku-20240307',
    ],
    'Kling': [
        'kling-4.0', 'kling-4.0-flash', 'kling-v3', 'kling-3.0-turbo',
        'kling-v3-omni', 'kling-video-o1', 'kling-v2-6', 'kling-v2-5-turbo',
    ],
    'Seedance': [
        'dreamina-seedance-2-5-260628', 'dreamina-seedance-2-5-flash-261115',
        'dreamina-seedance-2-0-260128', 'dreamina-seedance-2-0-fast-260128',
        'dreamina-seedance-2-0-mini-260615', 'seedance-1-0-pro-250528',
        'seedance-1-0-pro-fast-251015',
    ],
}


DEFAULT_PROVIDER_FIELDS = {
    'OpenAI': (True, True, False),
    'Google': (True, False, False),
    'Claude': (False, True, True),
    'Kling': (True, False, False),
    'Seedance': (True, False, False),
}


def ensure_default_catalog():
    """Seed default AI providers and models if ai_providers table is empty."""
    if AIProvider.query.first():
        return
    for provider_name, models in DEFAULT_PROVIDER_MODELS.items():
        proj, key_id, ws = DEFAULT_PROVIDER_FIELDS.get(provider_name, (True, True, False))
        provider = AIProvider(
            name=provider_name,
            show_project_name=proj,
            show_key_id=key_id,
            show_workspace_id=ws,
            is_active=True,
        )
        db.session.add(provider)
        db.session.flush()
        for model_name in models:
            db.session.add(AIModel(provider_id=provider.id, name=model_name, is_active=True))
    db.session.commit()


def get_active_providers():
    """Return sorted list of active AI provider names, seeding defaults if needed."""
    ensure_default_catalog()
    providers = AIProvider.query.filter_by(is_active=True).order_by(AIProvider.id.asc()).all()
    return [p.name for p in providers]


def get_provider_models_map():
    """Return mapping of active provider name -> list of active model names."""
    ensure_default_catalog()
    providers = AIProvider.query.filter_by(is_active=True).order_by(AIProvider.id.asc()).all()
    result = {}
    for p in providers:
        active_models = (
            AIModel.query.filter_by(provider_id=p.id, is_active=True)
            .order_by(AIModel.id.asc())
            .all()
        )
        result[p.name] = [m.name for m in active_models]
    return result


def get_provider_fields_map():
    """Return mapping of active provider name -> identifier field visibility flags."""
    ensure_default_catalog()
    providers = AIProvider.query.filter_by(is_active=True).order_by(AIProvider.id.asc()).all()
    return {
        p.name: {
            'project': bool(p.show_project_name),
            'key_id': bool(p.show_key_id),
            'workspace': bool(p.show_workspace_id),
        }
        for p in providers
    }
