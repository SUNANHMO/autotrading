"""Process-wide Kiwoom REST pacing. No automatic request replay (especially orders)."""
import threading
import time
import requests
from datetime import datetime

MIN_INTERVAL = 1.1  # conservative local setting, not a broker guarantee
_lock = threading.Lock()
_last_start = float('-inf')
_blocked_until = 0.0
_last_limit = float('-inf')
_limit_count = 0


class RateLimitError(requests.HTTPError):
    pass


def cooldown_remaining():
    return max(0.0, _blocked_until - time.monotonic())


def _limited(response):
    if response.status_code == 429:
        return True
    try:
        body = response.json()
    except (ValueError, requests.RequestException):
        return False
    if not isinstance(body, dict):
        return False
    msg = str(body.get('return_msg', ''))
    return str(body.get('return_code')) == '5' and ('1700' in msg or '허용된' in msg or '요청 개수' in msg)


def post(url, *, session=None, not_after=None, permit=None, **kwargs):
    global _last_start, _blocked_until, _last_limit, _limit_count
    kwargs.setdefault('timeout', 10)
    # Serialize actual network calls across scheduler and worker threads.
    # During cooldown fail fast, rather than blocking the trading loop for minutes.
    with _lock:
        now = time.monotonic()
        if now < _blocked_until:
            raise RateLimitError(f'Kiwoom REST cooldown: {_blocked_until-now:.1f}s remaining')
        delay = MIN_INTERVAL - (now - _last_start)
        if delay > 0:
            time.sleep(delay)
        if not_after is not None and datetime.now() >= not_after:
            raise TimeoutError("REST request deadline passed before transmission")
        if permit is not None and not permit():
            raise TimeoutError("REST request market phase changed before transmission")
        _last_start = time.monotonic()
        sender = requests if session is None else session
        response = sender.post(url, **kwargs)
        if _limited(response):
            now = time.monotonic()
            _limit_count = _limit_count + 1 if now - _last_limit < 120 else 1
            _last_limit = now
            wait = min(60, 5 * 2 ** min(_limit_count - 1, 4))
            try:
                wait = max(wait, float(response.headers.get('Retry-After', 0)))
            except (ValueError, TypeError):
                pass
            _blocked_until = now + wait
            api = kwargs.get('headers', {}).get('api-id', 'oauth')
            print(f'[REST LIMIT] {api}: {wait:.1f}s cooldown; no automatic replay', flush=True)
            raise RateLimitError(f'Kiwoom REST limit: {api}; cooldown {wait:.1f}s', response=response)
        return response
