"""Best-effort operational diagnostics, independent of order execution."""
import json
import logging
from logging.handlers import TimedRotatingFileHandler
import threading
import time
from pathlib import Path
from a_config import DEBUG_LOG, ORDER_LOG_BACKUPS
from trade_state_paths import MODE

_lock = threading.RLock()
_last = {}
_order_logger = None


def allow(key, interval=300):
    with _lock:
        now=time.monotonic()
        if now - _last.get(key,float('-inf')) < interval:
            return False
        _last[key]=now
        return True


def clear(key):
    with _lock:
        _last.pop(key,None)


def order_event(values):
    """Keep masked raw events in rotating mode-specific file, not normal stdout."""
    global _order_logger
    try:
        raw=dict(values)
        if '9201' in raw:
            account=str(raw['9201'] or '')
            raw['9201']='*'*max(0,len(account)-4)+account[-4:] if len(account)>=8 else '[REDACTED]'
        line=json.dumps(raw, ensure_ascii=False, default=str)
        with _lock:
            if _order_logger is None:
                logger=logging.getLogger(f'order_events.{MODE}')
                logger.propagate=False
                logger.setLevel(logging.INFO)
                path=Path(__file__).resolve().with_name(f'order_events.{MODE}.log')
                handler=TimedRotatingFileHandler(path,when='midnight',backupCount=ORDER_LOG_BACKUPS,encoding='utf-8')
                handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
                logger.addHandler(handler)
                _order_logger=logger
            _order_logger.info(line)
        if DEBUG_LOG:
            print('ORDER REAL:',line)
        if str(values.get('913'))=='체결' and str(values.get('902')) not in ('','None') and int(values['902'])==0:
            qty=int(values.get('900') or 0); amount=int(values.get('903') or 0)
            if qty>0 and amount>0:
                print(f"[전량 체결] {values.get('9001')} {values.get('905')} {qty}주 / 평균 {amount/qty:,.2f}원 / 주문 {values.get('9203')}")
    except Exception as exc:
        if allow('order_log_failure'):
            print('[주문 로그 기록 실패]',type(exc).__name__)
