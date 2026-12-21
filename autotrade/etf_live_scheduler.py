"""삼성전자 최초 순매수 방향 ETF 전략 연결. 주문은 etf_execution이 단독 관리."""
import asyncio
import json
import os
import time
from datetime import datetime

from etf_execution import reconcile_etf
from etf_state import load_state, save_state
from etf_strategy import replay_first_history, first_direction
from telegram_log import log, send_message
from etf_fill_notice import flush
from kospi200_ma60 import fetch_slope
from gap_filter import regime_gap


class EtfLiveScheduler:
    def __init__(self):
        self.reset_day()

    def reset_day(self):
        old_task = getattr(self, "ma60_task", None)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        self.ma60_task = None
        self.ma60 = None
        self.ma60_attempt = float("-inf")
        self.ready = False
        self.mode_change_blocked = False
        self.last_order_check = 0.0
        self.last_close_check = 0.0
        self.last_logged_status = None
        self.last_quote_wait_logged = None
        self.gap_wait_warned = False

    def prepare_ma60(self, token, now):
        day = now.strftime("%Y%m%d")
        if self.ma60_task is not None and self.ma60_task.done():
            try:
                record = self.ma60_task.result()
                if record["day"] == day:
                    self.ma60 = record
                    print("[KOSPI200 MA60]", record)
                    log("ETF_MA60_" + record["slope"])
            except Exception as exc:
                print("[KOSPI200 MA60] 조회 실패:", exc)
                log("★ETF_MA60_DATA")
            self.ma60_task = None
        if (self.ma60 is None and self.ma60_task is None
                and time.monotonic() - self.ma60_attempt >= 60):
            self.ma60_attempt = time.monotonic()
            self.ma60_task = asyncio.create_task(asyncio.to_thread(fetch_slope, token, now.date()))

    def initialize(self, rows, now):
        # 과거 이력의 실제 마지막 시각까지 재생해 신호 기준점을 복원한다.
        cutoff = now.strftime("%H%M%S")
        before = load_state()
        pos, count, last_time, net = replay_first_history(
            rows, trading_date=now.strftime("%Y%m%d"), cutoff_time=cutoff)
        state = load_state()
        same_day = before.get("date") == now.strftime("%Y%m%d")
        # 구버전의 당일 주문 계획은 최초진입 모드였을 때만 승계한다.
        if same_day and not (before.get("first_only_version") == 1 or before.get("execution_dc20_enabled") is False):
            self.mode_change_blocked = True
            print("[ETF] 구버전 장중 전환: 신규 주문 차단, 마감 청산 유지")
        if not same_day:
            state.update(gap_decision=None, gap_target=None, gap_signal_armed=False,
                         signal_target=None, signal_prices={}, signal_initial_entry=False,
                         pending_quote_target=None, pending_quote_required=None,
                         opening_notice_pending=False, opening_notice_blocked=False)
        if same_day and not before.get("gap_decision") and (before.get("active_stage") or before.get("signal_target")):
            # 기존 당일 주문 방향은 배포로 바꾸지 않는다.
            state["gap_decision"] = {"legacy": True}
            state["gap_target"] = before.get("active_target") or before.get("signal_target") or before.get("first_position")
            state["gap_signal_armed"] = True
        if not self.mode_change_blocked:
            state["first_only_version"] = 1
        for key in ("execution_dc20_enabled", "virtual_position", "virtual_high", "virtual_low", "dc_daily_high", "dc_daily_low"):
            state.pop(key, None)
        save_state(state)
        self.ready = True
        print(f"[ETF 최초 방향 복원] {pos}, {count}건, 마지막={last_time}, 순매수={net}")
        # 복원한 최초 방향은 갭과 최신 호가가 확보된 뒤에만 사용한다.

    @staticmethod
    def _execution_target(state):
        return state.get("gap_target") or "NONE"

    @staticmethod
    def _flow(now):
        try:
            with open(os.path.join(os.path.dirname(__file__), "program_flow_live.json"), encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") != now.strftime("%Y%m%d") or data.get("stock_code") != "005930" or data.get("unit") != "백만원":
                return None
            tm = str(data.get("current_time") or "")
            if len(tm) != 6 or not tm.isdigit():
                return None
            dt = datetime.strptime(now.strftime("%Y%m%d") + tm, "%Y%m%d%H%M%S")
            age = (now - dt).total_seconds()
            if not 0 <= age <= 30:
                return None
            return tm, int(data["current_net_amount"])
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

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
        flow = self._flow(now)
        if flow:
            tm, net = flow
            state = load_state()
            if state.get("date") == now.strftime("%Y%m%d") and tm > str(state.get("last_flow_time") or ""):
                previous = state.get("first_position", "NONE")
                state.update(last_flow_time=tm, current_net_amount=net)
                target = first_direction(net) if previous == "NONE" else previous
                if target != previous:
                    state["first_position"] = target
                save_state(state)

        # 지수 시가 확인 전에는 어떤 ETF 신규 주문도 만들지 않는다.
        state = load_state()
        day = now.strftime("%Y%m%d")
        if state.get("date") == day and not state.get("gap_decision"):
            gap = getattr(websocket, "kospi200_gap", {}).get(day)
            if gap is not None:
                gap = regime_gap(gap, self.ma60 if self.ma60 and self.ma60.get("day") == day else None)
            if gap is not None:
                state["gap_decision"] = gap
                save_state(state)
                log(f"GAP_{float(gap['gap_pct']):+.2f}% / " +
                    ({"INVERSE": "D", "KODEX200": "U"}.get(gap["override"], "FIRST")))
            elif now.strftime("%H%M%S") >= "090100" and not self.gap_wait_warned:
                self.gap_wait_warned = True
                log("★ETF_MA60_WAIT" if getattr(websocket, "kospi200_gap", {}).get(day) is not None else "★ETF_GAP_WAIT")
        if (state.get("date") == day and state.get("gap_decision")
                and state.get("first_position") in ("KODEX200", "INVERSE")
                and not state.get("gap_signal_armed") and not self.mode_change_blocked):
            target = state["gap_decision"].get("override") or state.get("first_position")
            if target in ("KODEX200", "INVERSE"):
                state.update(gap_target=target, gap_signal_armed=True)
                quotes = self._capture_quotes(websocket, (target,))
                state.update(signal_target=target if quotes else None,
                             signal_prices=quotes or {}, signal_initial_entry=True,
                             pending_quote_required=[target] if not quotes else None,
                             pending_quote_target=target if not quotes else None)
                symbol = "U" if target == "KODEX200" else "D"
                if quotes:
                    log(f"{now:%H:%M:%S} / {symbol}_B_{quotes[target]['bid']:,}")
                else:
                    state.update(opening_notice_pending=False, opening_notice_blocked=False)
                    log(f"{now:%H:%M:%S} / {symbol}_B_호가없음")
                save_state(state)
                self.last_order_check = 0.0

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
                        log(f"{now:%H:%M:%S} / {symbol}_B_{quotes[pending]['bid']:,}")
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
            if state.get("opening_notice_pending"):
                if status == "LEAD_PRIORITY":
                    state["opening_notice_blocked"] = True
                    save_state(state)
                if state.get("opening_notice_blocked") and websocket is not None:
                    code = "069500" if target == "KODEX200" else "114800"
                    opening = getattr(websocket, "etf_open", {}).get((now.strftime("%Y%m%d"), code))
                    if opening:
                        price, tm = opening
                        clock = f"{tm[:2]}:{tm[2:4]}:{tm[4:6]}"
                        symbol = "U" if target == "KODEX200" else "D"
                        if await asyncio.to_thread(send_message, f"{clock} / {symbol}_B_{price:,}"):
                            state["opening_notice_pending"] = False
                            save_state(state)
                elif status == "BUY_SUBMITTED":
                    state["opening_notice_pending"] = False
                    save_state(state)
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
