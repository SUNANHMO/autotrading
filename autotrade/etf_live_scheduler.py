"""Gap/volume and second-minute opening retest; execution stays separate."""
import asyncio
import json
import time

from etf_execution import reconcile_etf
from etf_state import load_state, save_state
from telegram_log import log
from etf_fill_notice import flush
from etf_gap_volume import (VERSION, WAIT, NONE, decide, touch_target, fetch_history, fetch_first_minute, minute_window, load_cached_history)
from kiwoom_rest import cooldown_remaining
from a_config import shift_time
from datetime import datetime


class EtfLiveScheduler:
    def __init__(self):
        self.reset_day()

    def reset_day(self):
        for name in ('history_task','first_task'):
            task = getattr(self, name, None)
            if task is not None and not task.done(): task.cancel()
        self.history_task = self.first_task = None
        self.history = self.first = None
        self.history_attempt = self.first_attempt = float('-inf')
        self.ready = False
        self.mode_change_blocked = False
        self.last_order_check = self.last_close_check = 0.0
        self.last_logged_status = None
        self.gap_wait_warned = False
        self.history_failures = 0
        self.cache_checked = False
        self.history_warned = False
        self.next_order_check = 0.0
        self.last_notice_flush = 0.0
        self.next_close_check = 0.0
        self.lead_exit_seen = None

    def prepare_history(self, token, now):
        day = now.strftime('%Y%m%d')
        deadline = datetime.strptime(day + shift_time('08:55:00',compact=True), '%Y%m%d%H%M%S')
        if not self.cache_checked:
            self.cache_checked = True
            self.history = load_cached_history(now.date())
            if self.history:
                print('[ETF history cache hit]', self.history)
        if self.history_task is not None and self.history_task.done():
            try:
                record = self.history_task.result()
                if record['day'] == day:
                    self.history = record
                    self.history_failures = 0
                    print('[ETF 평균갭/거래량10]', record)
            except Exception as exc:
                self.history_failures += 1
                print('[ETF history failure]', type(exc).__name__, str(exc))
            self.history_task = None
            self.history_attempt = time.monotonic()
        if self.history is not None:
            return
        if now >= deadline:
            if not self.history_warned:
                self.history_warned = True
                print('[ETF history unavailable] 장전 준비 실패; 신규 진입 차단')
                asyncio.create_task(asyncio.to_thread(log,'★ETF_HISTORY_NOT_READY'))
            return
        # Failed history retries: 60, 120, 240, 480, max 600 seconds.
        delay = min(600, 60 * 2 ** min(max(0,self.history_failures-1),4))
        if self.history_task is None and cooldown_remaining() <= 0 and time.monotonic()-self.history_attempt >= delay:
            self.history_attempt = time.monotonic()
            self.history_task = asyncio.create_task(asyncio.to_thread(fetch_history, token, now.date(), deadline=deadline))

    def initialize(self, now):
        from etf_state import default_state
        state = load_state(); day = now.strftime('%Y%m%d')
        if state.get('date') != day:
            lead_exit = state.get('lead_sell_completed_date')
            state = default_state()
            state.update(date=day, strategy_version=VERSION, lead_sell_completed_date=lead_exit)
            save_state(state)
        elif state.get('strategy_version') != VERSION:
            self.mode_change_blocked = True
            print('[ETF] 장중 전략 변경 차단; 기존 청산 유지')
        self.ready = True

    def _poll_first(self, token, day, now):
        if self.first_task is not None and self.first_task.done():
            try: self.first = self.first_task.result()
            except Exception as exc: print('[ETF first minute failure]', type(exc).__name__, str(exc))
            self.first_task = None
        # Avoid hammering REST all day on a holiday or prolonged opening delay.
        scheduled = datetime.strptime(day + shift_time('09:00:00',compact=True), '%Y%m%d%H%M%S')
        interval = 2 if (now-scheduled).total_seconds() < 300 else 10
        if self.first is None and self.first_task is None and cooldown_remaining() <= 0 and time.monotonic()-self.first_attempt >= interval:
            self.first_attempt = time.monotonic()
            self.first_task = asyncio.create_task(asyncio.to_thread(fetch_first_minute,token,day,shift_time('09:00:00',compact=True)))

    def _finalize(self, state, target, websocket, now, *, retest=False):
        state.update(gap_target=target, gap_signal_armed=True, entry_kind='retest' if retest else 'normal',
                     entry_quote_side='ask' if retest else 'bid', decision_final=True)
        # Freeze only the direction; execution reads the live quote once,
        # after account/lead checks and immediately before buying-power lookup.
        state.update(signal_target=target if target != NONE else None,
                     signal_prices={}, signal_initial_entry=True,
                     pending_quote_target=None, pending_quote_required=None)
        save_state(state)
        if target == NONE:
            asyncio.create_task(asyncio.to_thread(log,f'{now:%H:%M:%S} / ETF_NO_TRADE'))
        self.last_order_check = 0.0
        self.next_order_check = 0.0

    @staticmethod
    def _execution_target(state):
        return (state.get("gap_target") or "NONE") if state.get("decision_final") else "NONE"

    async def tick(self, token, websocket, now):
        if not self.ready:
            return
        if self.mode_change_blocked:
            # Existing holdings can still be stopped; no new entries.
            if time.monotonic() - self.last_order_check >= 2:
                self.last_order_check = time.monotonic()
                await asyncio.to_thread(reconcile_etf, token, websocket, "NONE")
                await asyncio.to_thread(flush)
            return
        if websocket is not None:
            websocket.etf_stop_enabled = False
        state = load_state()
        day = now.strftime('%Y%m%d')
        if state.get('date') != day or state.get('strategy_version') != VERSION:
            return
        if not state.get('decision_final'):
            scheduled = shift_time('09:01:00',compact=True)
            if now.strftime('%H%M%S') < scheduled:
                return
            if not state.get('gap_decision'):
                raw = getattr(websocket,'kospi200_gap',{}).get(day)
                # No index opening event yet (holiday, opening delay, disconnected).
                if not raw:
                    return
                if not (self.history and self.history['day']==day):
                    state['gap_decision']={'ratio':'0','reason':'history unavailable before entry window'}
                    self._finalize(state,NONE,websocket,now)
                    return
                # A delayed opening still needs one completed actual minute.
                observed = getattr(websocket,'kospi200_first_tick',{}).get(day)
                if observed and len(observed) >= 4:
                    earliest_start, _ = minute_window(day + observed[:4] + '00')
                    if now < earliest_start:
                        return
                self._poll_first(token,day,now)
                if not self.first:
                    return
                first_ts, first_bar = self.first
                start, end = minute_window(first_ts)
                state['first_minute_ts'] = first_ts
                # A live tick in an earlier minute means REST may have omitted
                # the real first bar. Do not silently shift the strategy window.
                observed = getattr(websocket,'kospi200_first_tick',{}).get(day)
                if observed and observed[:4] < first_ts[8:12]:
                    state['gap_decision']={'ratio':'0','reason':'earlier live index tick than REST first minute'}
                    self._finalize(state,NONE,websocket,now)
                    return
                if now >= end:
                    state['gap_decision']={'ratio':'0','reason':'first minute confirmed after second-minute deadline'}
                    self._finalize(state,NONE,websocket,now)
                    return
                if now < start:
                    return
                if not (self.history and self.history['day']==day):
                    return
                try:
                    record = decide(self.history,first_bar,raw)
                except (ValueError,ArithmeticError) as exc:
                    print('[ETF decision rejected]',exc)
                    state['gap_decision']={'ratio':'0','reason':str(exc)}
                    self._finalize(state,NONE,websocket,now)
                    return
                state['gap_decision']=record
                print('[ETF GAP VOLUME]',first_ts,record)
                if record['override'] != WAIT:
                    self._finalize(state,record['override'],websocket,now)
                else:
                    state.update(gap_target=NONE, gap_signal_armed=False)
                    save_state(state)
            if not state.get('decision_final') and (state.get('gap_decision') or {}).get('override')==WAIT:
                first_ts = state.get('first_minute_ts')
                if not first_ts:
                    self._finalize(state,NONE,websocket,now)
                    return
                start, end = minute_window(first_ts)
                if now >= end:
                    self._finalize(state,NONE,websocket,now)
                elif now >= start and getattr(websocket,'connected',False):
                    ticks = getattr(websocket,'kospi200_ticks',{}).get(day,())
                    start_clock, end_clock = start.strftime('%H%M%S'), end.strftime('%H%M%S')
                    for tick in tuple(ticks):
                        if not (start_clock <= tick[0] < end_clock and tick[0] <= now.strftime('%H%M%S')
                                and 0<=time.monotonic()-tick[2]<=3):
                            continue
                        target=touch_target(state['gap_decision'],tick[1])
                        if target!=NONE:
                            state['touch_time']=tick[0]
                            self._finalize(state,target,websocket,now,retest=True)
                            break
            if not state.get('decision_final'):
                return

        # Valid signals stay fixed even if the ETF opens late or a lead stock
        # must be liquidated first. Only signal formation is window-limited.
        # 주문 진행 상태는 수급 이벤트가 없어도 계좌/미체결 조회로 갱신한다.
        stamp = time.monotonic()
        state = load_state()
        target = self._execution_target(state)
        lead_exit = state.get('lead_sell_completed_date')
        if self.last_logged_status == 'LEAD_PRIORITY' and lead_exit == day and lead_exit != self.lead_exit_seen:
            self.next_order_check = 0.0
        self.lead_exit_seen = lead_exit
        idle = (self.last_logged_status in ('NO_SIGNAL','ALIGNED','BUY_COMPLETED','ENTRY_ALREADY_ATTEMPTED')
                or (target == NONE and self.last_logged_status == 'LEAD_PRIORITY'
                    and not state.get('active_stage') and not state.get('cancel_requested')))
        waiting = stamp < self.next_order_check and self.last_order_check != 0
        if idle or waiting or cooldown_remaining() > 0:
            # Fill notifications do not require Kiwoom REST. Do not delay a new order.
            if stamp-self.last_notice_flush >= 2:
                self.last_notice_flush = stamp
                await asyncio.to_thread(flush)
            return
        self.last_order_check = stamp
        if state.get("active_stage") and state.get("active_target") != target:
            print("[ETF] 기존 주문 계획과 최초 방향 불일치: 장중 주문 보류")
            return
        try:
            status = await asyncio.to_thread(reconcile_etf, token, websocket, target)
            state = load_state()
            # Poll only when useful; give pending orders and blocked accounts room.
            interval = {'WAIT_ACCOUNT':30, 'WAIT_FILL':15, 'WAIT_BUY_CONFIRMATION':15,
                        'WAIT_BUY_POWER':30, 'LEAD_PRIORITY':5, 'WAIT_LEAD_HOLDING':5,
                        'WAIT_LIVE_QUOTE':5, 'BUY_SUBMITTED':5, 'BUY_FAILED':15}.get(status, 5)
            self.next_order_check = time.monotonic() + interval
            self.last_notice_flush = time.monotonic()
            await asyncio.to_thread(flush)
            if status != self.last_logged_status:
                print(f"[ETF 주문 상태] {status}")
                self.last_logged_status = status
            if status in ("BUY_SUBMITTED", "SELL_SUBMITTED", "BUY_FAILED", "SELL_FAILED"):
                print(f"ETF_{status}")
        except json.JSONDecodeError as exc:
            # 응답 파싱 실패 시 이번 조회를 중단하고 다음 주기에 계좌/미체결을 재확인한다.
            # 일시적인 JSON 오류는 콘솔에만 기록한다.
            self.next_order_check = time.monotonic() + 30
            print(f"[ETF 주문 처리 JSON 오류 / 재조회 대기] {exc}")
        except Exception as exc:
            self.next_order_check = time.monotonic() + 30
            print(f"[ETF 주문 처리 오류] {exc}")
            log(f"★ETF_RECONCILE_{type(exc).__name__}")

    async def close(self, token, websocket):
        stamp = time.monotonic()
        if stamp < self.next_close_check or cooldown_remaining() > 0:
            if stamp-self.last_notice_flush >= 2:
                self.last_notice_flush = stamp
                await asyncio.to_thread(flush)
            return
        self.last_close_check = stamp
        self.next_close_check = stamp + 5
        try:
            status = await asyncio.to_thread(reconcile_etf, token, websocket, "NONE", closing=True)
            self.last_notice_flush = time.monotonic()
            await asyncio.to_thread(flush)
            self.next_close_check = time.monotonic() + (15 if status in ('WAIT_ACCOUNT','WAIT_CLOSING_FILL') else 30 if status=='CLOSING_FLAT' else 3)
            if status != self.last_logged_status:
                print(f"[ETF 15:20 청산] {status}")
                self.last_logged_status = status
            if status in ("CLOSING_SELL_SUBMITTED", "CLOSING_SELL_FAILED", "CANCEL_REQUESTED"):
                print(f"ETF_{status}")
        except Exception as exc:
            print(f"[ETF 청산 처리 오류] {exc}")
            log(f"★ETF_CLOSING_{type(exc).__name__}")
