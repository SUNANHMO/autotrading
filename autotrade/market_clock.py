"""KRX session clock from Kiwoom 0s events; never infer the close from the open.
All datetimes are local KST, as in the existing scheduler. No REST calls.
"""
import json
import os
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from trade_state_paths import MODE

PATH = Path(__file__).resolve().with_name(f'market_clock.{MODE}.json')
# This is an entry safety ceiling only, NOT a fallback liquidation time.
ENTRY_SAFETY_CEILING = '15:20:00'


def _clock(value, *, duration=False):
    raw = str(value if value is not None else '').strip()
    if len(raw) != 6 or not raw.isdigit():
        raise ValueError('invalid HHmmss')
    h, m, s = int(raw[:2]), int(raw[2:4]), int(raw[4:])
    if h >= 24 or m >= 60 or s >= 60:
        raise ValueError('invalid HHmmss range')
    return timedelta(hours=h, minutes=m, seconds=s)


@dataclass(frozen=True)
class Session:
    day: str
    expected_open: datetime = None
    opened: datetime = None
    auction: datetime = None
    expected_close: datetime = None
    closed: datetime = None
    last_event: datetime = None
    close_event: datetime = None
    close_conflict: bool = False
    preopen_seen: bool = False

    def entry_deadline(self):
        return min(datetime.strptime(self.day + ' ' + ENTRY_SAFETY_CEILING, '%Y%m%d %H:%M:%S'),
                   self.auction or datetime.max, self.closed or datetime.max)

    def entry_allowed(self, now):
        return bool(self.opened and self.opened <= now < self.entry_deadline()
                    and not self.auction and not self.closed)

    def close_deadline(self):
        # Without a valid countdown, a fresh minute-aligned code 2 is itself
        # a pre-close event, but does not prove the time of final close.
        if self.closed or not self.auction or self.close_conflict:
            return None
        if self.expected_close:
            return self.expected_close
        if self.close_event and self.close_event.second == 0:
            return self.close_event + timedelta(seconds=30)
        return None

    def close_allowed(self, now):
        deadline = self.close_deadline()
        return bool(deadline and self.auction <= now < deadline)

    def end_processing(self):
        # Do not finalize until an actual close event or a verified countdown expires.
        close = self.closed or (None if self.close_conflict else self.expected_close)
        return close + timedelta(minutes=1) if close else None

    def lead_allowed(self, now):
        deadline = self.lead_deadline()
        return bool(deadline and self.last_event and timedelta(0) <= now - self.last_event <= timedelta(seconds=120)
                    and deadline - timedelta(seconds=5) <= now < deadline)

    def lead_submission_allowed(self, now, opening_at):
        # Preserve V7's opening +10-second tolerance only for a buy already
        # initiated from a fresh pre-open event. Never start a late new plan.
        return bool(self.preopen_seen and self.expected_open == opening_at
                    and not self.auction and not self.closed
                    and (not self.opened or self.opened == opening_at)
                    and opening_at - timedelta(seconds=5) <= now < opening_at + timedelta(seconds=10))

    def lead_force_due(self, now):
        return bool(self.expected_close and self.close_allowed(now)
                    and self.expected_close - timedelta(minutes=5) <= now < self.expected_close)

    def lead_deadline(self):
        return self.expected_open if self.preopen_seen and not self.opened and not self.auction and not self.closed else None


class MarketClock:
    def __init__(self, path=PATH):
        self.path = path
        self.lock = threading.RLock()
        self.state = None

    def snapshot(self, now=None):
        now = now or datetime.now()
        day = now.strftime('%Y%m%d')
        with self.lock:
            if self.state is None or self.state.day != day:
                self.state = Session(day)
                try:
                    raw = json.loads(self.path.read_text(encoding='utf-8'))
                    if raw['day'] == day:
                        for k in ('expected_open','opened','auction','expected_close','closed','last_event','close_event'):
                            raw[k] = datetime.fromisoformat(raw[k]) if raw.get(k) else None
                            if raw[k] and raw[k].strftime('%Y%m%d') != day:
                                raise ValueError('cross-day clock cache')
                        self.state = Session(**raw)
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    print('[MARKET CLOCK cache ignored]', type(exc).__name__, flush=True)
            return self.state

    def _save(self, state):
        self.state = state
        try:
            raw = {k: v.isoformat() if isinstance(v, datetime) else v for k,v in vars(state).items()}
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, self.path)
        except OSError as exc:
            print('[MARKET CLOCK cache save failed]', type(exc).__name__, flush=True)

    def ingest(self, values, now=None):
        now = now or datetime.now()
        code = str(values.get('215') or '').strip()
        # 215 can be integer zero; don't lose it with truthiness conversion.
        if values.get('215') == 0: code = '0'
        if code not in ('0','2','3','4','8'):
            return False
        print('[MARKET 0s]', json.dumps({'received':now.isoformat(timespec='seconds'),
              '215':code,'20':values.get('20'),'214':values.get('214')}, ensure_ascii=False), flush=True)
        try:
            event = now.replace(hour=0,minute=0,second=0,microsecond=0) + _clock(values.get('20'))
            if not -5 <= (now-event).total_seconds() <= 90:
                raise ValueError('stale/future market event')
        except (ValueError, TypeError) as exc:
            print('[MARKET CLOCK rejected]', str(exc), flush=True)
            return False
        try:
            remaining = _clock(values.get('214'), duration=True)
        except ValueError:
            remaining = None
        with self.lock:
            st = self.snapshot(now)
            if st.last_event and event < st.last_event:
                return False
            if st.closed:
                return False
            new = st
            if code == '0':
                if st.opened or st.auction or remaining is None or not timedelta(0) < remaining <= timedelta(hours=3):
                    return False
                expected = event + remaining
                if expected.date() != now.date() or not 8 <= expected.hour <= 12:
                    return False
                new = replace(st, expected_open=expected, preopen_seen=True)
            elif code == '3':
                if st.auction or not 8 <= event.hour <= 12:
                    return False
                if st.opened and st.opened != event:
                    return False
                new = replace(st, opened=event, expected_open=event)
            elif code == '2':
                if not 14 <= event.hour <= 18:
                    return False
                expected = event + remaining if remaining is not None and timedelta(0) < remaining <= timedelta(minutes=10) else None
                if expected and expected.date() != now.date():
                    expected = None
                conflict = bool(st.expected_close and expected and abs((st.expected_close-expected).total_seconds()) > 2)
                if st.expected_close and expected and not conflict:
                    expected = st.expected_close
                if conflict:
                    print('[MARKET CLOCK] ★마감 예상시간 불일치; 자동 청산 중단', flush=True)
                new = replace(st, auction=st.auction or (expected-timedelta(minutes=10) if expected else event),
                              expected_close=expected or st.expected_close, close_event=event,
                              close_conflict=st.close_conflict or conflict)
            else: # 4 / 8: no further session orders
                if not 14 <= event.hour <= 20:
                    return False
                new = replace(st, closed=event)
            new = replace(new, last_event=event)
            if new == st:
                return True
            self._save(new)
            for attr, label in [('expected_open','개장 예정'),('opened','개장 확인'),('auction','마감 동시호가'),('expected_close','마감 예정'),('closed','마감 확인')]:
                value = getattr(new,attr)
                if value and value != getattr(st,attr):
                    print(f'[MARKET CLOCK] {label}: {value:%H:%M:%S}', flush=True)
            return True


CLOCK = MarketClock()


def session(now=None):
    return CLOCK.snapshot(now)


def entry_allowed(now=None):
    now = now or datetime.now()
    return session(now).entry_allowed(now)


def close_allowed(now=None):
    now = now or datetime.now()
    return session(now).close_allowed(now)
