#!/usr/bin/env python3
"""Kiwoom REST read-only 1-minute collector. Run beside a_config.py after hours.
SQLite checkpoints per page; CSV export even on partial failure. No order API.
"""
import argparse
import csv
import json
import sqlite3
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

TARGETS = {'201': ('KOSPI200', 'ka20005', 'inds_min_pole_qry'),
           '069500': ('KODEX200', 'ka10080', 'stk_min_pole_chart_qry'),
           '114800': ('KODEX_INVERSE', 'ka10080', 'stk_min_pole_chart_qry'),
           '005930': ('SAMSUNG', 'ka10080', 'stk_min_pole_chart_qry'),
           '000660': ('SK_HYNIX', 'ka10080', 'stk_min_pole_chart_qry')}
KST = ZoneInfo('Asia/Seoul')
FIELDS = ('open_pric', 'high_pric', 'low_pric', 'cur_prc', 'trde_qty')


def number(v):
    n = abs(Decimal(str(v).replace(',', '').strip()))
    if not n.is_finite():
        raise ValueError('nonfinite number')
    return format(n, 'f')


def parse(row):
    ts = str(row['cntr_tm']).strip()
    datetime.strptime(ts, '%Y%m%d%H%M%S')
    if len(ts) != 14:
        raise ValueError('invalid timestamp')
    vals = tuple(number(row[k]) for k in FIELDS)
    o,h,l,c,v = map(Decimal, vals)
    if not (0 < l <= min(o,c) <= max(o,c) <= h):
        raise ValueError('invalid OHLC')
    # Not a measured turnover: only a close*volume proxy for individual securities.
    return ts, *vals, json.dumps(row, ensure_ascii=False, separators=(',', ':'))


class Client:
    def __init__(self, delay):
        import requests
        from a_config import REST_HOST, APP_KEY, SECRET_KEY
        self.requests = requests
        self.session = requests.Session()
        self.host = REST_HOST.rstrip('/')
        self.key = APP_KEY
        self.secret = SECRET_KEY
        self.delay = delay
        self.token = None

    def authenticate(self):
        r = self.session.post(self.host + '/oauth2/token', json={
            'grant_type':'client_credentials', 'appkey':self.key,
            'secretkey':self.secret}, timeout=20)
        r.raise_for_status()
        self.token = r.json().get('token')
        if not self.token:
            raise RuntimeError('token issuance failed (check credentials)')

    def page(self, api, payload, cursor):
        for attempt in range(5):
            time.sleep(self.delay if attempt == 0 else max(self.delay, 2**attempt))
            try:
                if not self.token:
                    self.authenticate()
                r = self.session.post(self.host + '/api/dostk/chart', json=payload,
                    headers={'Content-Type':'application/json;charset=UTF-8',
                             'authorization':'Bearer '+self.token, 'api-id':api,
                             'cont-yn':'Y' if cursor else 'N', 'next-key':cursor}, timeout=30)
                if r.status_code == 401:
                    self.token = None
                    continue
                if r.status_code == 429 or r.status_code >= 500:
                    continue
                r.raise_for_status()
                body = r.json()
                if str(body.get('return_code')) != '0':
                    raise RuntimeError(f'{api}: {body.get("return_code")} {body.get("return_msg", "")}')
                more = r.headers.get('cont-yn','N').upper() == 'Y'
                nxt = r.headers.get('next-key','').strip()
                if more and not nxt:
                    raise RuntimeError('continuation key missing')
                return body, nxt if more else ''
            except (self.requests.Timeout, self.requests.ConnectionError):
                continue
        raise RuntimeError(f'{api}: retries exhausted')


def init_db(path):
    db = sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''CREATE TABLE IF NOT EXISTS bars (
       code TEXT, ts TEXT, open TEXT, high TEXT, low TEXT, close TEXT,
       volume TEXT, raw TEXT, PRIMARY KEY(code,ts));
       CREATE TABLE IF NOT EXISTS progress (
       code TEXT PRIMARY KEY, start TEXT, end TEXT, cursor TEXT,
       oldest TEXT, status TEXT, pages INTEGER);''')
    return db


def collect(db, client, code, start, end, max_pages, restart=False):
    name, api, key = TARGETS[code]
    state = db.execute('SELECT start,end,cursor,oldest,status,pages FROM progress WHERE code=?',(code,)).fetchone()
    if state and state[:2] != (start,end):
        raise RuntimeError('date range changed: use a separate --out directory')
    if state and state[4] == 'complete' and not restart:
        print(f'{name}: already complete', flush=True)
        return
    # Restart replays from the original anchor, retaining all bars; safe if cursors expired.
    cursor, oldest, pages = (state[2],state[3],state[5]) if state and not restart else ('','',0)
    payload = {'tic_scope':'1','base_dt':end}
    if code == '201':
        payload['inds_cd'] = code
    else:
        payload.update(stk_cd=code,upd_stkpc_tp='0')
    seen = set()
    for _ in range(max_pages):
        body, nxt = client.page(api,payload,cursor)
        if key not in body or not isinstance(body[key],list):
            raise RuntimeError(f'{api}: expected response list {key} missing')
        retcode = body.get('inds_cd' if code=='201' else 'stk_cd')
        if retcode and str(retcode).strip() != code:
            raise RuntimeError('response code mismatch')
        rows = [parse(r) for r in body[key]]
        if not rows:
            with db:
                db.execute('INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?,?)', (code,start,end,'',oldest,'exhausted',pages))
            return
        page_old = min(r[0] for r in rows)
        if oldest and page_old >= oldest:
            raise RuntimeError('no older bars returned; try --restart or inspect API')
        if nxt and (nxt == cursor or nxt in seen):
            raise RuntimeError('repeated continuation key')
        seen.add(nxt)
        pages += 1
        eligible = [r for r in rows if start <= r[0][:8] <= end]
        # Keep raw KRX bars including auction timestamps, no assumed 390-row filter.
        with db:
            for row in eligible:
                prior = db.execute('SELECT open,high,low,close,volume FROM bars WHERE code=? AND ts=?',(code,row[0])).fetchone()
                if prior and tuple(map(Decimal,prior)) != tuple(map(Decimal,row[1:6])):
                    raise RuntimeError(f'conflicting duplicate {code} {row[0]}')
                db.execute('INSERT OR IGNORE INTO bars VALUES(?,?,?,?,?,?,?,?)',(code,*row))
            status = 'complete' if page_old[:8] < start else ('exhausted' if not nxt else 'running')
            db.execute('INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?,?)',(code,start,end,nxt,page_old,status,pages))
        oldest = page_old
        cursor = nxt
        if pages % 10 == 0 or status != 'running':
            print(f'{name}: pages={pages} oldest={oldest} status={status}',flush=True)
        if status != 'running':
            return
    print(f'{name}: page limit reached; rerun to continue',flush=True)


def export(db, out, code):
    name = TARGETS[code][0]
    path = out / f'{name}_1min.csv'
    tmp = path.with_suffix('.tmp')
    with tmp.open('w',newline='',encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['date','time','open','high','low','close','volume','turnover_proxy','raw_json'])
        for ts,o,h,l,c,v,raw in db.execute('SELECT ts,open,high,low,close,volume,raw FROM bars WHERE code=? ORDER BY ts',(code,)):
            w.writerow([ts[:8],ts[8:],o,h,l,c,v,format(Decimal(c)*Decimal(v),'f') if code!='201' else '',raw])
    tmp.replace(path)
    counts = db.execute('SELECT substr(ts,1,8),count(*),min(substr(ts,9)),max(substr(ts,9)) FROM bars WHERE code=? GROUP BY substr(ts,1,8) ORDER BY 1',(code,)).fetchall()
    with (out/f'{name}_coverage.csv').open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.writer(f); w.writerow(['date','bars','first_time','last_time']); w.writerows(counts)
    print(f'{name}: {len(counts)} days / {sum(r[1] for r in counts)} bars / {counts[0][0] if counts else "-"} ~ {counts[-1][0] if counts else "-"}',flush=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--start',default='20250101')
    p.add_argument('--end',default='20261223')
    p.add_argument('--codes',nargs='+',choices=TARGETS,default=list(TARGETS))
    p.add_argument('--out',type=Path,default=Path(__file__).resolve().parent/'minute_data')
    p.add_argument('--delay',type=float,default=0.5)
    p.add_argument('--max-pages',type=int,default=3000,help='per symbol, per run')
    p.add_argument('--restart',action='store_true',help='replay from original end date if cursor expired')
    p.add_argument('--export-only',action='store_true')
    p.add_argument('--allow-market-hours',action='store_true')
    a=p.parse_args()
    for s in (a.start,a.end):
        if len(s)!=8: p.error('dates must be YYYYMMDD')
        datetime.strptime(s,'%Y%m%d')
    if a.start>a.end or a.delay<0.2 or a.max_pages<1: p.error('invalid dates/delay/page count')
    now=datetime.now(KST)
    if not a.export_only and not a.allow_market_hours and now.weekday()<5 and '0800'<=now.strftime('%H%M')<'1800':
        p.error('run after market hours (18:00 KST or later)')
    a.out.mkdir(parents=True,exist_ok=True)
    # Linux process lock prevents concurrent use of the same checkpoint database.
    import fcntl
    with (a.out/'collector.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: p.error('another collector is running in this directory')
        db=init_db(a.out/'minutes.sqlite3')
        failed=False
        try:
            client=None if a.export_only else Client(a.delay)
            for code in a.codes:
                try:
                    if client: collect(db,client,code,a.start,a.end,a.max_pages,a.restart)
                except Exception as exc:
                    failed=True; print(f'{code}: ERROR {exc}',flush=True)
                finally:
                    export(db,a.out,code)
            for row in db.execute('SELECT code,status,pages,oldest FROM progress ORDER BY code'):
                print(*row,flush=True)
        finally: db.close()
        if failed: raise SystemExit(1)

if __name__=='__main__': main()
