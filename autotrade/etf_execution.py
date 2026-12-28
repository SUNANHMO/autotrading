"""ETF 실제 계좌를 최초 방향에 맞추는 단순 실행 엔진.

지정가 주문은 호가를 추격하지 않는다. 체결 가정은 전략 시뮬레이션용이며,
실계좌에서는 잔고/미체결을 확인한 후 다음 주문을 낸다.
"""
from datetime import datetime
from telegram_log import log
from gap_filter import entry_notice
from d_account import get_account, _parse_holdings
from c2_program import get_etf_unfilled_orders
from f_order import (etf_buy, etf_market_sell,
                     etf_cancel_order, get_etf_buy_qty)
from etf_state import load_state, save_state
from e_state import load_state as load_lead_state
from etf_fill_notice import track
from etf_gap_volume import VERSION
from a_config import MONITOR_END_TIME

def _track_notice(code, number, kind, qty):
    try:
        track(code, number, kind, qty)
    except Exception as exc:
        print("[ETF 체결 알림 등록 오류]", exc)

CODES = {"KODEX200": "069500", "INVERSE": "114800"}


def _account_qty(token, *, closing=False, websocket=None):
    account = get_account(token)
    if not isinstance(account, dict) or not isinstance(account.get("stk_acnt_evlt_prst"), list):
        return None
    holdings = _parse_holdings(account)
    if websocket is not None:
        day = datetime.now().strftime("%Y%m%d")
        for h in holdings:
            if h["code"] in CODES.values() and h["buy_price"] > 0:
                key = (day, h["code"])
                if key not in websocket.etf_buy_fills:
                    websocket.etf_stop_basis[key] = h["buy_price"]
    # 재시작 직후 주도주 상태 파일이 비어 있어도 실제 주도주 보유를 우선한다.
    if not closing and any(h["code"] not in CODES.values() for h in holdings):
        return "LEAD_HOLDING"
    return {code: next((h["qty"] for h in holdings if h["code"] == code), 0)
            for code in CODES.values()}


def _quote(websocket, code):
    if websocket is None or not getattr(websocket, "connected", False):
        return None
    q = websocket.get_etf_quote(code, max_age_seconds=3)
    if not q or (datetime.now().strftime("%Y%m%d"), code) not in getattr(websocket,"etf_traded",set()):
        return None
    bid, ask = int(q.get("best_bid") or 0), int(q.get("best_ask") or 0)
    return (bid, ask) if 0 < bid <= ask else None



def _notify_virtual_entry(state, websocket, target, day):
    """주도주 우선으로 대기할 때 확정된 ETF 신호의 참고 호가만 1회 알린다."""
    if (state.get("strategy_version") != VERSION or state.get("date") != day
            or not state.get("decision_final") or state.get("gap_target") != target
            or not state.get("gap_decision") or target not in CODES
            or state.get("entry_attempted") or state.get("virtual_entry_notice_date") == day):
        return
    quote = _quote(websocket, CODES[target])
    if quote is None:
        return  # ETF 거래 시작 및 유효 호가를 기다린다.
    price = quote[1] if state.get("entry_quote_side") == "ask" else quote[0]
    message = entry_notice(state, target, price, datetime.now())
    # 재시작 후에도 중복 알림을 막는다. 실제 주문 가격에는 사용하지 않는다.
    state["virtual_entry_notice_date"] = day
    save_state(state)
    log(message)


def reconcile_etf(token, websocket, target, *, lead_priority=False, closing=False):
    """한 번 호출할 때 최대 한 건의 신규 주문/취소 요청만 실행한다."""
    if target not in ("NONE", *CODES):
        return "INVALID_TARGET"
    state = load_state()
    day = datetime.now().strftime("%Y%m%d")
    if not closing and target in CODES and (state.get("closing_started") or datetime.now().strftime("%H:%M:%S") >= MONITOR_END_TIME):
        return "ENTRY_WINDOW_CLOSED"
    qty = _account_qty(token, closing=closing, websocket=websocket)
    if websocket is not None and state.get("strategy_version") not in (2, VERSION) and state.get("stop_day") != day:
        hits = [(code, websocket.etf_stop_hits[(day, code)]) for code in CODES.values()
                if (day, code) in websocket.etf_stop_hits]
        if hits:
            code, price = hits[0]
            state.update(stop_day=day, stop_code=code, stop_price=price)
            save_state(state)
            log(f"{datetime.now():%H:%M:%S} / {'U' if code == '069500' else 'D'}_STOP_{price:,}")
    stopped = state.get("strategy_version") not in (2, VERSION) and state.get("stop_day") == day
    closing = closing or stopped
    if qty is None:
        return "WAIT_ACCOUNT"
    orders = get_etf_unfilled_orders(token)
    if orders is None:
        return "WAIT_ACCOUNT"
    if not closing and (qty == "LEAD_HOLDING" or (state.get("strategy_version") in (2, VERSION) and load_lead_state().get("buy_order_no"))):
        # 주도주 보유를 확인한 경우, 이후 전량 매도 시 ETF 재진입을 허용한다.
        if not state.get("etf_waiting_for_lead_exit"):
            state["etf_waiting_for_lead_exit"] = True
            save_state(state)
        _notify_virtual_entry(state, websocket, target, day)
        return "LEAD_PRIORITY"
    if qty == "LEAD_HOLDING":
        return "WAIT_LEAD_HOLDING"
    # 15:20 이후: 모든 ETF 미체결 주문의 취소 완료를 확인한 뒤 시장가 청산한다.
    # 한 번의 호출에서 주문 요청은 최대 한 건만 실행한다.
    if closing:
        # 장중 전환 계획은 마감 시 폐기한다.
        if state.get("active_stage"):
            state.update(active_target=None, active_sell_code=None,
                         active_sell_price=None, active_buy_price=None, active_stage=None,
                         active_buy_order_no=None)
            save_state(state)

        if orders:
            # 이번 청산 단계에서 직접 제출한 시장가 매도는 중복 취소/재주문하지 않는다.
            closing_no = str(state.get("closing_order_no") or "")
            if closing_no and any(str(o.get("ord_no") or "") == closing_no for o in orders):
                return "WAIT_CLOSING_FILL"
            pending_no = str(state.get("pending_order_no") or "")
            if state.get("cancel_requested") and pending_no:
                if any(str(o.get("ord_no") or "") == pending_no for o in orders):
                    return "WAIT_CANCEL"
                # 취소 대상 주문이 미체결 목록에서 사라졌음: 다음 주문을 처리한다.
                state.update(cancel_requested=False, pending_order_no=None)
                save_state(state)
                return "RECHECK_AFTER_CANCEL"
            elif state.get("cancel_requested"):
                state.update(cancel_requested=False, pending_order_no=None)
                save_state(state)

            for order in orders:
                code = str(order.get("stk_cd") or "").removeprefix("A").strip()
                number = str(order.get("ord_no") or "").strip()
                if code not in CODES.values() or not number:
                    # 알 수 없는 주문은 임의로 취소하거나 건너뛰지 않는다.
                    return "WAIT_ORDER_DETAILS"
                result = etf_cancel_order(token, code, number)
                if result is None:
                    return "WAIT_CANCEL_REQUEST"
                state.update(cancel_requested=True, pending_order_no=number)
                save_state(state)
                return "CANCEL_REQUESTED"

        # 미체결 목록이 비어 있으면 과거 주문번호 때문에 청산을 막지 않는다.
        if state.get("cancel_requested") or state.get("pending_order_no"):
            state.update(cancel_requested=False, pending_order_no=None)
            save_state(state)
            return "RECHECK_AFTER_CANCEL"
        if state.get("closing_order_no") or state.get("closing_code"):
            state.update(closing_order_no=None, closing_code=None)
            save_state(state)

        for code, held in qty.items():
            if held > 0:
                number = etf_market_sell(token, code, held)
                if number:
                    state.update(closing_order_no=str(number), closing_code=code)
                    save_state(state)
                    _track_notice(code, number, "손절 매도" if stopped else "마감 매도", held)
                return "CLOSING_SELL_SUBMITTED" if number else "CLOSING_SELL_FAILED"
        return "CLOSING_FLAT"

    # 취소 접수와 완료는 구분한다. 목록에서 사라진 뒤에도 다음 호출에서
    # 잔고와 최초 방향을 다시 조회하고 주문한다.
    if state.get("cancel_requested"):
        pending_no = str(state.get("pending_order_no") or "").strip()
        if not pending_no or any(str(o.get("ord_no") or "").strip() == pending_no
                                 for o in orders):
            return "WAIT_CANCEL"
        state.update(cancel_requested=False, pending_order_no=None,
                     active_target=None, active_sell_code=None,
                     active_sell_price=None, active_buy_price=None,
                     active_stage=None, active_buy_order_no=None)
        save_state(state)
        return "RECHECK_AFTER_CANCEL"

    if orders:
        return "WAIT_FILL"
    if target in CODES and any(held > 0 for code, held in qty.items() if code != CODES[target]):
        return "WAIT_OPPOSITE_HOLDING"
    stage = state.get("active_stage")
    if stage:
        if stage != "BUY" or state.get("active_target") != target or target not in CODES:
            return "WAIT_LEGACY_PLAN"
        code = CODES[target]
        if qty[code] > 0:
            state.update(active_target=None, active_buy_price=None, active_stage=None,
                         active_buy_order_no=None)
            save_state(state)
            return "BUY_COMPLETED"
        # v3 never resubmits an already attempted order merely because
        # account/order visibility is temporarily delayed.
        if state.get("strategy_version") == VERSION:
            return "WAIT_BUY_CONFIRMATION"
        price = int(state.get("active_buy_price") or 0)
        if price <= 0:
            return "WAIT_SIGNAL_PRICE"
        buy_qty = get_etf_buy_qty(token, code, price)
        if buy_qty <= 0:
            return "WAIT_BUY_POWER"
        number = etf_buy(token, code, buy_qty, price)
        if number:
            state["active_buy_order_no"] = str(number)
            save_state(state)
            kind = "동시호가 매수" if (state.get("signal_prices", {}).get(target) or {}).get("opening_expected") else "일반 매수"
            _track_notice(code, number, kind, buy_qty)
        return "BUY_SUBMITTED" if number else "BUY_FAILED"

    if lead_priority or target == "NONE":
        if lead_priority:
            _notify_virtual_entry(state, websocket, target, day)
        return "LEAD_PRIORITY" if lead_priority else "NO_SIGNAL"
    desired = CODES[target]
    if qty[desired] > 0 and all(qty[c] == 0 for c in CODES.values() if c != desired):
        if state.get("etf_waiting_for_lead_exit"):
            state["etf_waiting_for_lead_exit"] = False
            save_state(state)
        return "ALIGNED"

    if state.get("strategy_version") == VERSION and state.get("entry_attempted"):
        return "ENTRY_ALREADY_ATTEMPTED"

    # 계좌/주도주/미체결 검사 완료 후 현재 호가를 한 번만 읽는다.
    # 같은 가격으로 주문 가능 수량을 조회하고 즉시 주문한다.
    # 조회 중 호가가 변해도 가격/수량 재계산 또는 추격하지 않는다.
    quote = _quote(websocket, desired)
    if quote is None:
        return "WAIT_LIVE_QUOTE"
    side = state.get("entry_quote_side", "bid")
    buy_price = quote[1] if side == "ask" else quote[0]
    buy_qty = get_etf_buy_qty(token, desired, buy_price)
    if buy_qty <= 0:
        return "WAIT_BUY_POWER"
    if datetime.now().strftime("%H:%M:%S") >= MONITOR_END_TIME:
        return "ENTRY_WINDOW_CLOSED"
    # 주문 응답 유실 시 중복 전송을 막기 위해 시도 전에 계획을 기록한다.
    # 명시적/불명확한 주문 실패도 자동 재주문하지 않는다.
    state.update(active_target=target, active_sell_code=None,
                 active_sell_price=None, active_buy_price=buy_price,
                 active_stage="BUY", active_buy_order_no=None, entry_attempted=True,
                 signal_target=target, signal_prices={target:{"bid":quote[0], "ask":quote[1]}})
    save_state(state)
    number = etf_buy(token, desired, buy_qty, buy_price)
    if number:
        state.update(active_buy_order_no=str(number), etf_waiting_for_lead_exit=False)
        save_state(state)
        symbol = "U" if target == "KODEX200" else "D"
        _track_notice(desired, number, "일반 매수", buy_qty)
        log(entry_notice(state,target,buy_price,datetime.now()) if state.get("gap_decision") else f"{datetime.now():%H:%M:%S} / {symbol}_B_{buy_price:,}")
    return "BUY_SUBMITTED" if number else "BUY_FAILED"
