import json
import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from flask import current_app

from app.models import SystemSetting

logger = logging.getLogger(__name__)
IST = ZoneInfo('Asia/Kolkata')
ELEVENLABS_SUBSCRIPTION_URL = 'https://api.elevenlabs.io/v1/user/subscription'


def is_elevenlabs_configured():
    key = current_app.config.get('ELEVENLABS_API_KEY') or os.environ.get('ELEVENLABS_API_KEY', '')
    return bool((key or '').strip())


def _get_api_key():
    key = current_app.config.get('ELEVENLABS_API_KEY') or os.environ.get('ELEVENLABS_API_KEY', '')
    return (key or '').strip()


def sync_elevenlabs_subscription():
    """Fetch current ElevenLabs subscription / widget character usage and cache in SystemSetting."""
    api_key = _get_api_key()
    if not api_key:
        return False, 'ELEVENLABS_API_KEY is not configured in .env'

    try:
        resp = requests.get(
            ELEVENLABS_SUBSCRIPTION_URL,
            headers={'xi-api-key': api_key, 'Accept': 'application/json'},
            timeout=8,
        )
        if resp.status_code != 200:
            msg = f'HTTP {resp.status_code}: {resp.text[:200]}'
            logger.warning(f"ElevenLabs sync failed: {msg}")
            return False, msg

        data = resp.json() or {}
        char_count = int(data.get('character_count') or 0)
        char_limit = int(data.get('character_limit') or 0)
        reset_unix = data.get('next_character_count_reset_unix')
        tier = str(data.get('tier') or 'unknown').replace('_', ' ').title()
        sub_status = str(data.get('status') or 'active').replace('_', ' ').title()

        snapshot = {
            'tier': tier,
            'subscription_status': sub_status,
            'character_count': char_count,
            'character_limit': char_limit,
            'next_reset_unix': int(reset_unix) if reset_unix else None,
            'synced_at': datetime.now(timezone.utc).isoformat(),
        }
        SystemSetting.set_value('elevenlabs_subscription_snapshot', json.dumps(snapshot))
        logger.info(
            f"Synced ElevenLabs subscription: tier={tier}, used={char_count}/{char_limit}"
        )
        return True, snapshot
    except Exception as exc:
        logger.exception("Error syncing ElevenLabs subscription")
        return False, str(exc)


def get_elevenlabs_snapshot(auto_fetch_if_missing=True):
    """Return formatted ElevenLabs usage snapshot for dashboard display."""
    configured = is_elevenlabs_configured()
    raw = SystemSetting.get_value('elevenlabs_subscription_snapshot', '')

    if not raw and configured and auto_fetch_if_missing:
        ok, res = sync_elevenlabs_subscription()
        if ok and isinstance(res, dict):
            raw = json.dumps(res)

    if not raw:
        return {
            'configured': configured,
            'has_data': False,
        }

    try:
        snap = json.loads(raw)
    except (TypeError, ValueError):
        return {
            'configured': configured,
            'has_data': False,
        }

    char_count = int(snap.get('character_count') or 0)
    char_limit = int(snap.get('character_limit') or 0)
    remaining = max(0, char_limit - char_count)
    used_pct = round((char_count / char_limit) * 100.0, 1) if char_limit > 0 else 0.0
    remaining_pct = max(0.0, round(100.0 - used_pct, 1))

    reset_unix = snap.get('next_reset_unix')
    reset_ist = None
    if reset_unix:
        try:
            reset_ist = (
                datetime.fromtimestamp(int(reset_unix), tz=timezone.utc)
                .astimezone(IST)
                .strftime('%Y-%m-%d %H:%M IST')
            )
        except Exception:
            reset_ist = None

    synced_at_ist = None
    if snap.get('synced_at'):
        try:
            sdt = datetime.fromisoformat(snap['synced_at'])
            if sdt.tzinfo is None:
                sdt = sdt.replace(tzinfo=timezone.utc)
            synced_at_ist = sdt.astimezone(IST).strftime('%Y-%m-%d %H:%M IST')
        except Exception:
            synced_at_ist = None

    if char_limit > 0 and remaining <= 0:
        health_status = 'Exhausted'
    elif used_pct >= 90.0:
        health_status = 'Critical'
    elif used_pct >= 75.0:
        health_status = 'Low'
    else:
        health_status = 'Healthy'

    return {
        'configured': configured,
        'has_data': True,
        'tier': snap.get('tier') or 'Unknown',
        'subscription_status': snap.get('subscription_status') or 'Active',
        'character_count': char_count,
        'character_limit': char_limit,
        'remaining_characters': remaining,
        'used_pct': used_pct,
        'remaining_pct': remaining_pct,
        'reset_ist': reset_ist,
        'synced_at_ist': synced_at_ist,
        'health_status': health_status,
    }
