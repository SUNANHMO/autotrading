"""Gap/volume and second-minute opening retest; execution stays separate."""
import asyncio
import json
import time

from etf_execution import reconcile_etf
from etf_state import load_state, save_state
from telegram_log import log
from ops_log import allow, clear
from etf_fill_notice import flush
from etf_gap_volume import (VERSION, WAIT, NONE, decide, touch_target, fetch_history, fetch_first_minute, minute_window, load_cached_history, fetch_retest_bars, retest_bar_target)
from kiwoom_rest import cooldown_remaining
from a_config import shift_time, MONITOR_END_TIME
from datetime import datetime
from decimal import Decimal


class EtfLiveScheduler:
    def __init__(self):
        self.reset_day()

    def reset_day(self):
        for name in ('history_task','first_task','retest_task'):
            task = getattr(self, name, None)
            if task is not None and not task.done(): task.cancel()
        self.history_task = self.first_task = self.retest_task = None
        self.history = self.first = self.retest = None
        self.history_attempt = self.first_attempt = self.retest_attempt = float('-inf')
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
                print('[ETF history unavailable] 장전 준비 실패; 데이터 복구 계속')
                asyncio.create_task(asyncio.to_thread(log,'★ETF_HISTORY_NOT_READY'))
        close_deadline = datetime.strptime(day + MONITOR_END_TIME.replace(':',''), '%Y%m%d%H%M%S')
        if now >= close_deadline:
            return
        # Failed history retries: 60, 120, 240, 480, max 600 seconds.
        delay = min(600, 60 * 2 ** min(max(0,self.history_failures-1),4))
        if self.history_task is None and cooldown_remaining() <= 0 and time.monotonic()-self.history_attempt >= delay:
            self.history_attempt = time.monotonic()
            self.history_task = asyncio.create_task(asyncio.to_thread(fetch_history, token, now.date(), deadline=close_deadline))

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
        elif self._legacy_data_failure(state):
            # V4/V5 erroneously finalized data failures as NONE. Only reopen
            # known error records, never a genuine NONE or an order attempt.
            reason = state['gap_decision']['reason']
            state.update(decision_final=False, gap_signal_armed=False,
                         gap_target='DATA_ERROR', gap_decision=None,
                         signal_target=None, signal_prices={},
                         decision_status='DATA_ERROR', data_error_reason=reason)
            save_state(state)
            print('[ETF legacy data error reopened]', reason)
        self.ready = True

    @staticmethod
    def _legacy_data_failure(state):
        record = state.get('gap_decision') or {}
        # V4/V5 failure paths store a reason without a strategy override.
        return (state.get('decision_final') and state.get('gap_target') == NONE
                and bool(record.get('reason')) and not record.get('override')
                and state.get('position', NONE) == NONE
                and state.get('first_position', NONE) == NONE
                and not any(state.get(k) for k in ('entry_attempted','active_stage',
                    'active_buy_order_no','pending_order_no','order_no','closing_started',
                    'closing_order_no','qty','filled_qty','cancel_requested')))

    def _data_error(self, state, reason):
        if state.get('decision_status') == 'DATA_ERROR' and state.get('data_error_reason') == reason:
            return
        state.update(decision_status='DATA_ERROR', data_error_reason=reason,
                     gap_target='DATA_ERROR', gap_signal_armed=False, decision_final=False)
        save_state(state)
        print('[ETF DATA_ERROR]', reason)

    def _poll_first(self, token, day, now):
        if self.first_task is not None and self.first_task.done():
            try:
                self.first = self.first_task.result()
                if self.first is not None: clear('first_minute_error')
            except Exception as exc:
                if allow('first_minute_error'): print('[ETF first minute failure]', type(exc).__name__, str(exc))
            self.first_task = None
            self.first_attempt = time.monotonic()
        # Avoid hammering REST all day on a holiday or prolonged opening delay.
        scheduled = datetime.strptime(day + shift_time('09:00:00',compact=True), '%Y%m%d%H%M%S')
        interval = 2 if (now-scheduled).total_seconds() < 300 else 10
        if self.first is None and self.first_task is None and cooldown_remaining() <= 0 and time.monotonic()-self.first_attempt >= interval:
            self.first_attempt = time.monotonic()
            deadline = datetime.strptime(day + MONITOR_END_TIME.replace(':',''), '%Y%m%d%H%M%S')
            self.first_task = asyncio.create_task(asyncio.to_thread(fetch_first_minute,token,day,shift_time('09:00:00',compact=True), deadline=deadline))

    def _poll_retest(self, token, day, now):
        if self.retest_task is not None and self.retest_task.done():
            try:
                self.retest = self.retest_task.result()
                if self.retest is not None: clear('retest_error')
            except Exception as exc:
                if allow('retest_error'): print('[ETF retest recovery failure]', type(exc).__name__, str(exc))
            self.retest_task = None
            self.retest_attempt = time.monotonic()
        if self.retest is None and self.retest_task is None and cooldown_remaining() <= 0 and time.monotonic()-self.retest_attempt >= 10:
            self.retest_attempt = time.monotonic()
            deadline = datetime.strptime(day + MONITOR_END_TIME.replace(':',''), '%Y%m%d%H%M%S')
            self.retest_task = asyncio.create_task(asyncio.to_thread(fetch_retest_bars, token, day, shift_time('09:00:00',compact=True), deadline=deadline))

    def _finalize(self, state, target, websocket, now, *, retest=False, recovered=False):
        state.update(gap_target=target, gap_signal_armed=True, entry_kind='retest' if retest else 'normal',
                     entry_quote_side='ask' if retest else 'bid', decision_final=True,
                     decision_status='FINAL', data_error_reason=None, recovered_signal=recovered)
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
        self.last_logged_status = None

    @staticmethod
    def _execution_target(state):
        return (state.get("gap_target") or "NONE") if state.get("decision_final") else "NONE"

    async def tick(self, token, websocket, now):
        if not self.ready or now.strftime('%H:%M:%S') >= MONITOR_END_TIME:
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
        if state.get('closing_started'):
            return
        if not state.get('decision_final'):
            scheduled = shift_time('09:01:00',compact=True)
            if now.strftime('%H%M%S') < scheduled:
                return
            if not (self.history and self.history['day'] == day):
                self._data_error(state, 'history unavailable; retrying')
                return
            raw = getattr(websocket,'kospi200_gap',{}).get(day)
            if not raw:
                # Preserve the existing independent live opening/previous-close
                # cross-check; the next valid 0J event after reconnect supplies it.
                self._data_error(state, 'live opening unavailable; waiting')
                return
            if not (state.get('gap_decision') or {}).get('override'):
                observed = getattr(websocket,'kospi200_first_tick',{}).get(day)
                # After restart, first observed tick can be much later than the
                # actual opening; only use it to defer within the current minute
                # when it is in the scheduled opening minute or shortly after.
                if observed and len(observed) >= 4 and not self.first:
                    earliest_start, _ = minute_window(day + observed[:4] + '00')
                    scheduled_open = datetime.strptime(day + shift_time('09:00:00',compact=True),'%Y%m%d%H%M%S')
                    if now < earliest_start and (now-scheduled_open).total_seconds() < 120:
                        return
                self._poll_first(token,day,now)
                if not self.first:
                    self._data_error(state, 'first minute not confirmed; retrying')
                    return
                first_ts, first_bar = self.first
                start, end = minute_window(first_ts)
                if observed and observed[:4] < first_ts[8:12]:
                    self.first = None
                    self.first_attempt = time.monotonic()
                    self._data_error(state, 'earlier live index tick than REST first minute')
                    return
                if now < start:
                    return
                try:
                    record = decide(self.history,first_bar,raw)
                except (ValueError,ArithmeticError,KeyError) as exc:
                    self.first = None
                    self.first_attempt = time.monotonic()
                    self._data_error(state, str(exc))
                    return
                state.update(first_minute_ts=first_ts, gap_decision=record,
                             first_minute_bar=list(first_bar), decision_status='PENDING',
                             data_error_reason=None)
                print('[ETF GAP VOLUME]',first_ts,record)
                if record['override'] != WAIT:
                    self._finalize(state,record['override'],websocket,now,recovered=now>=end)
                else:
                    state.update(gap_target=WAIT, gap_signal_armed=False)
                    save_state(state)
            if not state.get('decision_final') and (state.get('gap_decision') or {}).get('override')==WAIT:
                first_ts = state.get('first_minute_ts')
                if not first_ts:
                    state['gap_decision'] = None
                    self._data_error(state, 'missing first minute timestamp; retrying')
                    return
                start, end = minute_window(first_ts)
                if now >= end:
                    # A lack of fresh WS ticks is not proof that no touch occurred.
                    # Read only the confirmed original second minute from REST.
                    self._poll_retest(token,day,now)
                    if not self.retest:
                        self._data_error(state, 'second minute recovery pending')
                        return
                    actual_ts, first_bar, second_ts, second_bar = self.retest
                    try:
                        recovered_record = decide(self.history,first_bar,raw)
                        if (actual_ts != first_ts or second_ts != start.strftime('%Y%m%d%H%M%S')
                                or recovered_record['override'] != state['gap_decision']['override']
                                or any(Decimal(recovered_record[k]) != Decimal(state['gap_decision'][k])
                                       for k in ('ratio','relative_volume','opening','first_close','mean_gap','mean_volume'))
                                or (state.get('first_minute_bar') is not None
                                    and tuple(map(Decimal,first_bar)) != tuple(map(Decimal,state['first_minute_bar'])))):
                            raise ValueError('opening bars disagree with original decision')
                        target = retest_bar_target(first_bar,second_bar)
                    except (ValueError,ArithmeticError,KeyError) as exc:
                        self.first = self.retest = None
                        self.first_attempt = self.retest_attempt = time.monotonic()
                        state['gap_decision'] = None
                        self._data_error(state,str(exc))
                        return
                    state['recovery_second_minute_ts'] = second_ts
                    state['recovery_second_minute_bar'] = list(second_bar)
                    print('[ETF RECOVERED RETEST]', second_ts, target)
                    self._finalize(state,target,websocket,now,retest=target!=NONE,recovered=True)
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
        state = load_state()
        if state.get('date') == datetime.now().strftime('%Y%m%d') and not state.get('closing_started'):
            state['closing_started'] = True
            save_state(state)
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
        except Exception as exc:
            print(f"[ETF 청산 처리 오류] {exc}")
            log(f"★ETF_CLOSING_{type(exc).__name__}")
