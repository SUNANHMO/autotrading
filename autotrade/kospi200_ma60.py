"""Previous completed KOSPI200 daily bars; no current-day close."""
from kospi_ma20_filter import _fetch_previous_closes


def fetch_slope(token, trading_day):
    rows = _fetch_previous_closes(token, trading_day, index_code='201', count=61)
    closes = [close for _, close in rows]
    delta = closes[0] - closes[60]
    return {'day': trading_day.strftime('%Y%m%d'), 'last_date': rows[0][0],
            'last_close': closes[0], 'ma60': sum(closes[:60])/6000,
            'previous_ma60': sum(closes[1:61])/6000,
            'slope': 'UP' if delta > 0 else 'DOWN' if delta < 0 else 'FLAT'}
