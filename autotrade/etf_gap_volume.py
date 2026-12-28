"""Frozen gap/volume strategy. REST index prices use 100x integer units."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
import tempfile
from pathlib import Path
import requests
from kiwoom_rest import post as kiwoom_post
from a_config import REST_HOST

VERSION = 3
VOLUME_THRESHOLD = Decimal('1.20')
UP, DOWN, NONE, WAIT = 'KODEX200', 'INVERSE', 'NONE', 'WAIT_TOUCH'


def positive(value, zero=False):
    n = abs(Decimal(str(value).strip().replace(',', '')))
    if not n.is_finite() or (not zero and n <= 0):
        raise ValueError('invalid numeric field')
    return n


def pages(token, api, payload, key, *, deadline=None):
    headers = {'Content-Type':'application/json;charset=UTF-8', 'authorization':f'Bearer {token}', 'api-id':api, 'cont-yn':'N','next-key':''}
    seen = set()
    for _ in range(20):
        if deadline is not None and datetime.now() >= deadline:
            raise TimeoutError("ETF history preparation deadline")
        r = kiwoom_post(f'{REST_HOST}/api/dostk/chart', headers=headers, json=payload, timeout=10, not_after=deadline)
        r.raise_for_status()
        b = r.json()
        if str(b.get('return_code')) != '0' or str(b.get('inds_cd','201')) != '201' or not isinstance(b.get(key),list):
            raise ValueError(f'invalid {api} response')
        yield b[key]
        nxt = r.headers.get('next-key','').strip()
        if r.headers.get('cont-yn','N').upper() != 'Y':
            return
        if not nxt or nxt in seen:
            raise ValueError('invalid continuation')
        seen.add(nxt)
        headers.update({'cont-yn':'Y','next-key':nxt})


def daily_bars(rows, cutoff):
    bars = {}
    for r in rows:
        day = str(r['dt']); datetime.strptime(day,'%Y%m%d')
        if day >= cutoff: continue
        pair = (positive(r['open_pric']),positive(r['cur_prc']))
        if day in bars and bars[day] != pair: raise ValueError('conflicting daily bars')
        bars[day] = pair
    return bars


def minute_bar(r):
    ts = str(r['cntr_tm']); datetime.strptime(ts,'%Y%m%d%H%M%S')
    o,h,l,c = (positive(r[k]) for k in ('open_pric','high_pric','low_pric','cur_prc'))
    v = positive(r['trde_qty'],zero=True)
    if not l <= min(o,c) <= max(o,c) <= h: raise ValueError('invalid minute OHLC')
    return ts, (o,h,l,c,v)


def history_record(daily, first, trading_day):
    days = sorted(daily)[-11:]
    if len(days) != 11 or (trading_day-datetime.strptime(days[-1],'%Y%m%d').date()).days > 7:
        raise ValueError('missing/stale daily history')
    vols = []
    for day in days[1:]:
        ts, bar = first[day]
        if (ts[:8] != day or not '090000' <= ts[8:] <= '163000'
                or ts[-2:] != '00' or bar[0] != daily[day][0]):
            raise ValueError('first minute/daily open mismatch')
        vols.append(bar[4])
    gap = sum(abs(daily[b][0]-daily[a][1]) for a,b in zip(days,days[1:]))/10
    vol = sum(vols)/10
    if gap <= 0 or vol <= 0: raise ValueError('zero historical mean')
    return dict(day=trading_day.strftime('%Y%m%d'), last_date=days[-1], last_close=str(daily[days[-1]][1]), mean_gap=str(gap), mean_volume=str(vol), dates=days[1:])


# Store outside the git checkout so restart.sh cannot remove the cache.
CACHE_PATH = Path.home() / '.cache' / 'autotrading' / 'etf_gap_volume_history.json'


def _read_cache():
    try:
        data = json.loads(CACHE_PATH.read_text(encoding='utf-8'))
        if data.get('schema') != 1 or data.get('host') != REST_HOST:
            return {}, {}, None
        daily, first = {}, {}
        for day, item in data['daily'].items():
            datetime.strptime(day, '%Y%m%d')
            o, c = map(positive, item)
            daily[day] = (o, c)
        for day, item in data['first'].items():
            ts, values = item
            bar = tuple(positive(v, zero=i == 4) for i, v in enumerate(values))
            if (day in daily and len(bar) == 5 and ts[:8] == day
                    and '090000' <= ts[8:] <= '163000' and ts[-2:] == '00'
                    and bar[0] == daily[day][0]
                    and bar[2] <= min(bar[0], bar[3]) <= max(bar[0], bar[3]) <= bar[1]):
                datetime.strptime(ts, '%Y%m%d%H%M%S')
                first[day] = (ts, bar)
        return daily, first, data.get('verified_day')
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        return {}, {}, None


def _write_cache(daily, first, verified_day=None):
    # Retain a small rolling window of completed, validated bars only.
    days = sorted(daily)[-30:]
    data = dict(schema=1, host=REST_HOST, verified_day=verified_day,
                daily={d: list(map(str, daily[d])) for d in days},
                first={d: [first[d][0], list(map(str, first[d][1]))] for d in days if d in first})
    tmp = None
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=CACHE_PATH.parent, delete=False) as f:
            tmp = f.name
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CACHE_PATH)
    except OSError as exc:
        print('[ETF history cache write failure]', exc)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def load_cached_history(trading_day):
    daily, first, verified = _read_cache()
    cutoff = trading_day.strftime('%Y%m%d')
    if verified != cutoff or any(d >= cutoff for d in daily):
        return None
    try:
        return history_record(daily, first, trading_day)
    except (ValueError, KeyError, ArithmeticError):
        return None


def fetch_history(token, trading_day, *, deadline=None):
    cutoff = trading_day.strftime('%Y%m%d'); base = (trading_day-timedelta(days=1)).strftime('%Y%m%d')
    old_daily, old_first, _ = _read_cache()
    daily = {}
    # Confirm current trading dates and prices every new day, including holidays.
    for rows in pages(token,'ka20006',{'inds_cd':'201','base_dt':base},'inds_dt_pole_qry', deadline=deadline):
        for day,bar in daily_bars(rows,cutoff).items():
            if day in daily and daily[day]!=bar: raise ValueError('conflicting daily bars')
            daily[day]=bar
        if len(daily)>=11: break
    if len(daily)<11:
        raise ValueError('missing daily history')
    wanted=set(sorted(daily)[-10:])
    first={d: old_first[d] for d in wanted if d in old_first and old_daily.get(d)==daily[d]}
    missing=wanted-first.keys()
    if missing:
        candidates={}
        for rows in pages(token,'ka20005',{'inds_cd':'201','tic_scope':'1','base_dt':base},'inds_min_pole_qry', deadline=deadline):
            stamps=[]
            for r in rows:
                ts=str(r['cntr_tm']); datetime.strptime(ts,'%Y%m%d%H%M%S')
                stamps.append(ts)
                day=ts[:8]
                if day not in missing or ts[8:]<'090000' or ts[8:]>'163000': continue
                old=candidates.get(day)
                # Only earliest candidate is needed; closing settlement records
                # need not be valid OHLC for the first-minute calculation.
                if old is None or ts<old[0]: candidates[day]=(ts,r)
                elif ts==old[0] and r!=old[1]: raise ValueError('conflicting minute')
            if not stamps: continue
            oldest=min(stamps)[:8]
            for day in list(missing):
                if oldest < day and day in candidates:
                    ts,bar=minute_bar(candidates[day][1])
                    if ts[-2:]!='00' or bar[0]!=daily[day][0]:
                        raise ValueError('first minute/daily open mismatch')
                    first[day]=(ts,bar)
                    missing.remove(day)
            # Persist proven complete sessions even if a later page is limited.
            _write_cache(daily,first)
            if not missing: break
    if missing: raise ValueError('incomplete historical minute coverage')
    record=history_record(daily,first,trading_day)
    _write_cache(daily,first,cutoff)
    return record


def _opening_rows(token, day, opening_time, *, deadline=None):
    """Prove chart coverage back to the preceding session before using bars."""
    bars = {}; covered = False
    kwargs = {'deadline': deadline} if deadline is not None else {}
    for rows in pages(token,'ka20005',{'inds_cd':'201','tic_scope':'1','base_dt':day},'inds_min_pole_qry', **kwargs):
        for r in rows:
            ts = str(r['cntr_tm']); datetime.strptime(ts,'%Y%m%d%H%M%S')
            if ts[:8] < day:
                covered = True
            if ts[:8] != day or ts[8:] < opening_time:
                continue
            if ts[-2:] != '00':
                raise ValueError('invalid minute timestamp')
            if ts in bars and bars[ts] != r:
                raise ValueError('conflicting minute')
            bars[ts] = r
        if covered:
            break
    return bars if covered else {}


def fetch_first_minute(token, day, opening_time, *, deadline=None):
    """A later minute confirms the actual earliest bar is complete."""
    bars = _opening_rows(token, day, opening_time, deadline=deadline)
    if len(bars) < 2:
        return None
    ts, bar = minute_bar(bars[min(bars)])
    return ts, tuple(str(n) for n in bar)


def fetch_retest_bars(token, day, opening_time, *, deadline=None):
    """Recover the original observation window, never a later candle.

    Require a subsequent timestamp to confirm the second bar is complete;
    a missing second minute is unknown, not a confirmed no-trade.
    """
    bars = _opening_rows(token, day, opening_time, deadline=deadline)
    if len(bars) < 3:
        return None
    first = min(bars)
    start, end = minute_window(first)
    second = start.strftime('%Y%m%d%H%M%S')
    if second not in bars or not any(ts >= end.strftime('%Y%m%d%H%M%S') for ts in bars):
        return None
    _, a = minute_bar(bars[first]); _, b = minute_bar(bars[second])
    return first, tuple(map(str,a)), second, tuple(map(str,b))


def retest_bar_target(first, second):
    o, _, _, c, _ = map(Decimal, first)
    _, h, l, _, _ = map(Decimal, second)
    if c < o and h >= o: return UP
    if c > o and l <= o: return DOWN
    return NONE


def minute_window(first_ts):
    start = datetime.strptime(first_ts, '%Y%m%d%H%M%S') + timedelta(minutes=1)
    return start, start + timedelta(minutes=1)


def decide(history, first, raw_gap):
    o,h,l,c,v=map(Decimal,first)
    previous=Decimal(history['last_close'])
    # 0J may use decimal index points or integer hundredths.
    wp,wo=Decimal(raw_gap['previous']),Decimal(raw_gap['opening'])
    if wp==previous: scale=Decimal(1)
    elif wp*100==previous: scale=Decimal(100)
    else: raise ValueError('live previous close mismatch')
    if wo*scale!=o: raise ValueError('live opening mismatch')
    ratio=(o-previous)/Decimal(history['mean_gap']); g=abs(ratio)
    rv=v/Decimal(history['mean_volume']); low=rv<VOLUME_THRESHOLD
    if ratio==0: target=NONE
    elif ratio>0: target=DOWN if 1<=g<2 else UP
    elif g<1: target=WAIT if low and c!=o else (NONE if low else DOWN)
    elif g<2: target=UP if low else DOWN
    else: target=DOWN
    return dict(ratio=str(ratio), relative_volume=str(rv), opening=str(wo), first_close=str(c/scale), override=target, mean_gap=history['mean_gap'], mean_volume=history['mean_volume'])


def touch_target(decision, price):
    o,c,p=(Decimal(str(x)) for x in (decision['opening'],decision['first_close'],price))
    if c<o and p>=o: return UP
    if c>o and p<=o: return DOWN
    return NONE
