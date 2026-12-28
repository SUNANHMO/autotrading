"""Completed daily KOSPI200 bars, simple mean of 10 true ranges."""
from datetime import datetime, timedelta
from decimal import Decimal
import requests
from kiwoom_rest import post as kiwoom_post
from a_config import REST_HOST
from kospi_ma20_filter import _positive_index


def calculate_atr(rows, trading_day):
    cutoff = trading_day.strftime('%Y%m%d')
    bars = {}
    for row in rows:
        day = str(row['dt'])
        datetime.strptime(day, '%Y%m%d')
        if day >= cutoff:
            continue
        c, h, l = (_positive_index(row[k]) for k in ('cur_prc','high_pric','low_pric'))
        if not l <= c <= h:
            raise ValueError('invalid daily OHLC')
        bar = (c,h,l)
        if day in bars and bars[day] != bar:
            raise ValueError('conflicting daily bars')
        bars[day] = bar
    days = sorted(bars)[-11:]
    if len(days) != 11 or (trading_day - datetime.strptime(days[-1], '%Y%m%d').date()).days > 7:
        raise ValueError('missing or stale daily bars')
    tr = []
    for prev, day in zip(days, days[1:]):
        c,h,l = bars[day]
        pc = bars[prev][0]
        tr.append(max(h-l, abs(h-pc), abs(l-pc)))
    atr = Decimal(sum(tr))/10
    if atr <= 0:
        raise ValueError('zero ATR')
    return dict(day=cutoff,last_date=days[-1],last_close=bars[days[-1]][0],atr=str(atr))


def fetch_atr(token, trading_day):
    headers = {'Content-Type':'application/json;charset=UTF-8','authorization':f'Bearer {token}', 'api-id':'ka20006','cont-yn':'N','next-key':''}
    rows, seen = [], set()
    for _ in range(5):
        response = kiwoom_post(f'{REST_HOST}/api/dostk/chart', headers=headers, json={'inds_cd':'201','base_dt':(trading_day-timedelta(days=1)).strftime('%Y%m%d')}, timeout=15)
        response.raise_for_status()
        body = response.json()
        if str(body.get('return_code')) != '0' or str(body.get('inds_cd','201')) != '201' or not isinstance(body.get('inds_dt_pole_qry'),list):
            raise ValueError('invalid ka20006 response')
        rows.extend(body['inds_dt_pole_qry'])
        if len({str(r['dt']) for r in rows if str(r['dt']) < trading_day.strftime('%Y%m%d')}) >= 11:
            break
        key = response.headers.get('next-key','').strip()
        if response.headers.get('cont-yn','N').upper() != 'Y' or not key or key in seen:
            break
        seen.add(key)
        headers.update({'cont-yn':'Y','next-key':key})
    return calculate_atr(rows,trading_day)
