"""Independent durable fill journal; never changes execution state."""
import os
import sqlite3
import threading
from datetime import datetime
from telegram_log import send_message

DB = os.path.join(os.path.dirname(__file__), 'etf_fill_notice.sqlite3')
_lock = threading.RLock()

def _db():
    db = sqlite3.connect(DB, timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS tracked (day TEXT, code TEXT, no TEXT, kind TEXT, qty INTEGER, sent INTEGER DEFAULT 0, PRIMARY KEY(day,code,no))')
    db.execute('CREATE TABLE IF NOT EXISTS fills (day TEXT, code TEXT, no TEXT, fid TEXT, price INTEGER, qty INTEGER, remaining INTEGER, PRIMARY KEY(day,code,no,fid))')
    return db

def _key(code, no):
    return datetime.now().strftime('%Y%m%d'), code, str(no).strip().lstrip('0') or '0'

def track(code, no, kind, qty):
    with _lock, _db() as db:
        db.execute('INSERT OR IGNORE INTO tracked(day,code,no,kind,qty) VALUES(?,?,?,?,?)', (*_key(code,no),kind,qty))

def record(code, no, fid, price, qty, remaining):
    if not no or not fid or price <= 0 or qty <= 0 or remaining < 0:
        return
    with _lock, _db() as db:
        db.execute('INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?,?,?)', (*_key(code,no),str(fid),price,qty,remaining))

def flush():
    with _lock, _db() as db:
        for day,code,no,kind,ordered in db.execute('SELECT day,code,no,kind,qty FROM tracked WHERE sent=0').fetchall():
            key = (day,code,no)
            qty,amount,remaining = db.execute('SELECT SUM(qty),SUM(qty*price),MIN(remaining) FROM fills WHERE day=? AND code=? AND no=?',key).fetchone()
            if qty != ordered or remaining != 0:
                continue
            symbol = 'U' if code == '069500' else 'D'
            if send_message(f'{kind} / {symbol} / 최종 체결 평균가 {amount/qty:,.2f}원 / {qty:,}주'):
                db.execute('UPDATE tracked SET sent=1 WHERE day=? AND code=? AND no=?',key)
                db.commit()
