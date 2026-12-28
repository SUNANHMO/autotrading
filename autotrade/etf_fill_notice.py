"""Independent durable fill journal; never changes execution state."""
import os
import sqlite3
import threading
from datetime import datetime
from telegram_log import send_message

from trade_state_paths import scoped_path
DB = str(scoped_path("etf_fill_notice.sqlite3"))
_lock = threading.RLock()

def _db():
    db = sqlite3.connect(DB, timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS tracked (day TEXT, code TEXT, no TEXT, kind TEXT, qty INTEGER, sent INTEGER DEFAULT 0, PRIMARY KEY(day,code,no))')
    db.execute('CREATE TABLE IF NOT EXISTS fills (day TEXT, code TEXT, no TEXT, fid TEXT, price INTEGER, qty INTEGER, remaining INTEGER, PRIMARY KEY(day,code,no,fid))')
    if 'fill_time' not in {row[1] for row in db.execute('PRAGMA table_info(fills)')}:
        db.execute('ALTER TABLE fills ADD COLUMN fill_time TEXT')
    db.commit()
    return db

def _key(code, no):
    return datetime.now().strftime('%Y%m%d'), code, str(no).strip().lstrip('0') or '0'

def track(code, no, kind, qty):
    with _lock, _db() as db:
        db.execute('INSERT OR IGNORE INTO tracked(day,code,no,kind,qty) VALUES(?,?,?,?,?)', (*_key(code,no),kind,qty))

def record(code, no, fid, price, qty, remaining, fill_time=None):
    if not no or not fid or price <= 0 or qty <= 0 or remaining < 0:
        return
    with _lock, _db() as db:
        db.execute('INSERT OR IGNORE INTO fills(day,code,no,fid,price,qty,remaining,fill_time) VALUES(?,?,?,?,?,?,?,?)', (*_key(code,no),str(fid),price,qty,remaining,str(fill_time or '')))

def flush():
    with _lock, _db() as db:
        for day,code,no,kind,ordered in db.execute('SELECT day,code,no,kind,qty FROM tracked WHERE sent=0').fetchall():
            key = (day,code,no)
            qty,amount,remaining = db.execute('SELECT SUM(qty),SUM(qty*price),MIN(remaining) FROM fills WHERE day=? AND code=? AND no=?',key).fetchone()
            if qty != ordered or remaining != 0:
                continue
            symbol = 'U' if code == '069500' else 'D'
            if kind in ('마감 매도', '손절 매도', '동시호가 매수'):
                row = db.execute('SELECT fill_time FROM fills WHERE day=? AND code=? AND no=? AND remaining=0 ORDER BY fill_time DESC LIMIT 1', key).fetchone()
                tm = str(row[0] or '') if row else ''
                clock = f'{tm[:2]}:{tm[2:4]}:{tm[4:6]}' if len(tm) >= 6 and tm[:6].isdigit() else '체결시간없음'
                side = 'S' if kind in ('마감 매도', '손절 매도') else 'B'
                suffix = ' / OK' if side == 'B' else ''
                sent = send_message(f'{clock} / {symbol}_{side}_{amount/qty:,.0f}{suffix}')
            elif kind == '일반 매수':
                sent = send_message('OK')
            else:
                # 최초 주문가격은 신호 알림으로 이미 전달한다.
                sent = True
            if sent:
                db.execute('UPDATE tracked SET sent=1 WHERE day=? AND code=? AND no=?',key)
                db.commit()
