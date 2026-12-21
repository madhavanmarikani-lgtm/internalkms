import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

WINDOW_DAYS = {
    '1d': 1,
    '7d': 7,
    '30d': 30,
}

WINDOW_LABELS = {
    '1d': 'Daily (1d)',
    '7d': 'Weekly (7d)',
    '30d': 'Monthly (30d)',
}


def fetch_langfuse_spend(public_key: str, secret_key: str, host: str = 'https://cloud.langfuse.com', window: str = '1d'):
    """Fetch total observation cost ($) from Langfuse Public Metrics API v2 for the given window."""
    if not public_key or not secret_key:
        return False, 'Langfuse Public Key and Secret Key are required.'

    base = (host or 'https://cloud.langfuse.com').strip().rstrip('/')
    days = WINDOW_DAYS.get(window, 1)
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)

    query_obj = {
        'view': 'observations',
        'metrics': [{'measure': 'totalCost', 'aggregation': 'sum'}],
        'fromTimestamp': start.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'toTimestamp': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    url = f"{base}/api/public/v2/metrics?query={urllib.parse.quote(json.dumps(query_obj))}"

    creds = base64.b64encode(f"{public_key}:{secret_key}".encode('utf-8')).decode('ascii')
    req = urllib.request.Request(
        url,
        headers={
            'Authorization': f'Basic {creds}',
            'Accept': 'application/json',
        },
        method='GET',
    )

    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='ignore')
        return False, f'Langfuse API error ({exc.code}): {body[:180]}'
    except Exception as exc:
        return False, f'Langfuse connection failed: {exc}'

    total_cost = 0.0
    rows = payload.get('data') if isinstance(payload, dict) else []
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict):
                val = row.get('sum_totalCost') or row.get('totalCost_sum') or row.get('totalCost') or 0
                try:
                    total_cost += float(val)
                except (TypeError, ValueError):
                    pass

    return True, {'total_cost': round(total_cost, 6), 'window': window}
