"""ATR opening-gap strategy; execution remains in etf_execution."""
import asyncio
import json
import time

from etf_execution import reconcile_etf
from etf_state import load_state, save_state
from telegram_log import log
from etf_fill_notice import flush
from kospi200_atr20 import fetch_atr
from gap_filter import atr_gap, entry_notice


class EtfLiveScheduler:
    def __init__(self):
        self.reset_day()

    def reset_day(self):
        old_task = getattr(self, "atr20_task", None)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        self.atr20_task = None
        self.atr20 = None
        self.atr20_attempt = float("-inf")
        self.ready = False
        self.mode_change_blocked = False
        self.last_order_check = 0.0
        self.last_close_check = 0.0
        self.last_logged_status = None
        self.last_quote_wait_logged = None
        self.gap_wait_warned = False

    def prepare_atr20(self, token, now):
        day = now.strftime("%Y%m%d")
        if self.atr20_task is not None and self.atr20_task.done():
            try:
                record = self.atr20_task.result()
                if record["day"] == day:
                    self.atr20 = record
                    print("[KOSPI200 ATR20]", record)
            except Exception as exc:
                print("[KOSPI200 ATR20] 조회 실패:", exc)
            self.atr20_task = None
        if (self.atr20 is None and self.atr20_task is None
                and time.monotonic() - self.atr20_attempt >= 60):
            self.atr20_attempt = time.monotonic()
            self.atr20_task = asyncio.create_task(asyncio.to_thread(fetch_atr, token, now.date()))

    def initialize(self, now):
        from etf_state import default_state
        state = load_state()
        day = now.strftime("%Y%m%d")
        if state.get("date") != day:
            lead_exit = state.get("lead_sell_completed_date")
            state = default_state()
            state.update(date=day, atr_version=1, lead_sell_completed_date=lead_exit)
            save_state(state)
        elif state.get("atr_version") != 1:
            self.mode_change_blocked = True
            print("[ETF] 장중 전략 전환 차단; 기존 청산 유지")
        self.ready = True

    @staticmethod
    def _execution_target(state):
        return state.get("gap_target") or "NONE"

    @staticmethod
    def _capture_quotes(websocket, required=("KODEX200", "INVERSE")):
        if websocket is None or not getattr(websocket, "connected", False):
            return None
        prices = {}
        for target, code in (("KODEX200", "069500"), ("INVERSE", "114800")):
            if target not in required:
                continue
            q = websocket.get_etf_quote(code, max_age_seconds=3)
            if not q:
                return None
            bid = int(q.get("best_bid") or 0)
            ask = int(q.get("best_ask") or 0)
            if bid <= 0 or ask <= 0:
                return None
            prices[target] = {"bid": bid, "ask": ask}
        return prices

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
        state = load_state()
        day = now.strftime("%Y%m%d")
        if state.get("date") == day and not state.get("gap_decision"):
            raw = getattr(websocket, "kospi200_gap", {}).get(day)
            record = self.atr20 if self.atr20 and self.atr20.get("day") == day else None
            gap = atr_gap(raw, record) if raw else None
            if raw and record and gap is None:
                self.atr20 = None  # retry if REST previous close disagrees with live index
            if gap is not None:
                state.update(gap_decision=gap, gap_target=gap["override"], gap_signal_armed=True)
                target = gap["override"]
                if target == "NONE":
                    log(f"{now:%H:%M:%S} / +0.00 / NO_TRADE")
                else:
                    quotes = self._capture_quotes(websocket, (target,))
                    state.update(signal_target=target if quotes else None,
                                 signal_prices=quotes or {}, signal_initial_entry=True,
                                 pending_quote_required=[target] if not quotes else None,
                                 pending_quote_target=target if not quotes else None)
                    if quotes:
                        log(entry_notice(state,target,quotes[target]['bid'],now))
                save_state(state)
                self.last_order_check = 0.0
            elif now.strftime("%H%M%S") >= "090100" and not self.gap_wait_warned:
                self.gap_wait_warned = True
                log("★ETF_ATR20_WAIT" if raw else "★ETF_GAP_WAIT")

        # 최초 신호의 호가가 없으면 유효한 호가를 기다린다.
        state = load_state()
        pending = state.get("pending_quote_target")
        if pending in ("KODEX200", "INVERSE"):
            if self._execution_target(state) != pending:
                state["pending_quote_target"] = None
                state["pending_quote_required"] = None
                save_state(state)
            elif state.get("signal_target") != pending:
                required = state.get("pending_quote_required") or (pending,)
                quotes = self._capture_quotes(websocket, required)
                if quotes:
                    state["signal_target"] = pending
                    state["signal_prices"] = quotes
                    state["pending_quote_target"] = None
                    state["pending_quote_required"] = None
                    save_state(state)
                    if state.get("signal_initial_entry") and not quotes[pending].get("opening_expected") and not state.get("opening_notice_blocked"):
                        symbol = "U" if pending == "KODEX200" else "D"
                        log(entry_notice(state,pending,quotes[pending]["bid"],now))
                    self.last_order_check = 0.0
                    print(f"[ETF 지연 호가 확보] {pending}, 매수호가={quotes[pending]['bid']}, 주문 재개")

        if self.mode_change_blocked:
            return

        # 주문 진행 상태는 수급 이벤트가 없어도 계좌/미체결 조회로 갱신한다.
        urgent = (websocket is not None and any(
            day == now.strftime("%Y%m%d") for day, code in websocket.etf_stop_hits)
            and load_state().get("stop_day") != now.strftime("%Y%m%d"))
        if not urgent and time.monotonic() - self.last_order_check < 2.0:
            return
        self.last_order_check = time.monotonic()
        state = load_state()
        target = self._execution_target(state)
        if state.get("active_stage") and state.get("active_target") != target:
            print("[ETF] 기존 주문 계획과 최초 방향 불일치: 장중 주문 보류")
            return
        try:
            status = await asyncio.to_thread(reconcile_etf, token, websocket, target)
            state = load_state()
            await asyncio.to_thread(flush)
            if status != self.last_logged_status:
                print(f"[ETF 주문 상태] {status}")
                self.last_logged_status = status
            if status in ("BUY_SUBMITTED", "SELL_SUBMITTED", "BUY_FAILED", "SELL_FAILED"):
                print(f"ETF_{status}")
        except json.JSONDecodeError as exc:
            # 응답 파싱 실패 시 이번 조회를 중단하고 다음 주기에 계좌/미체결을 재확인한다.
            # 일시적인 JSON 오류는 콘솔에만 기록한다.
            print(f"[ETF 주문 처리 JSON 오류 / 재조회 대기] {exc}")
        except Exception as exc:
            print(f"[ETF 주문 처리 오류] {exc}")
            log(f"★ETF_RECONCILE_{type(exc).__name__}")

    async def close(self, token, websocket):
        if time.monotonic() - self.last_close_check < 2.0:
            return
        self.last_close_check = time.monotonic()
        try:
            status = await asyncio.to_thread(reconcile_etf, token, websocket, "NONE", closing=True)
            await asyncio.to_thread(flush)
            if status != self.last_logged_status:
                print(f"[ETF 15:20 청산] {status}")
                self.last_logged_status = status
            if status in ("CLOSING_SELL_SUBMITTED", "CLOSING_SELL_FAILED", "CANCEL_REQUESTED"):
                print(f"ETF_{status}")
        except Exception as exc:
            print(f"[ETF 청산 처리 오류] {exc}")
            log(f"★ETF_CLOSING_{type(exc).__name__}")
