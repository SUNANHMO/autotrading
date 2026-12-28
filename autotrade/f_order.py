
import math
import json
import re
import threading
import requests
from kiwoom_rest import post as kiwoom_post
from datetime import datetime, timedelta

from telegram_log import log
from ops_log import allow, clear, DEBUG_LOG
from a_config import (BUY_RATIO, TAKE_PROFIT_RATE, REST_HOST, STOP_LOSS_RATE,)
import market_clock
from c2_program import (get_trading_days_passed, get_day_data, parse_amount,)
from e_state import load_state, save_state


# ==========================================================
# 키움 REST API
# ==========================================================

def _request(token, api_id, data, *, not_after=None, permit=None):
	url = REST_HOST + "/api/dostk/ordr"

	headers = {
		"Content-Type": "application/json;charset=UTF-8",
		"authorization": f"Bearer {token}",
		"cont-yn": "N",
		"next-key": "",
		"api-id": api_id,
	}

	response = kiwoom_post(
		url,
		headers=headers,
		json=data,
		timeout=10,
		not_after=not_after,
		permit=permit,
	)

	response.raise_for_status()
	return response.json()


def fn_kt00011(token, data, cont_yn="N", next_key=""):
	url = REST_HOST + "/api/dostk/acnt"

	headers = {
		"Content-Type": "application/json;charset=UTF-8",
		"authorization": f"Bearer {token}",
		"cont-yn": cont_yn,
		"next-key": next_key,
		"api-id": "kt00011",
	}

	response = kiwoom_post(
		url,
		headers=headers,
		json=data,
		timeout=10,
	)

	response.raise_for_status()
	result = response.json()
	if DEBUG_LOG or _buy_power_diagnostic_needed(data, result):
		if DEBUG_LOG or allow(("kt00011", data.get("stk_cd"))):
			_log_kt00011_response(data, result)
	else:
		clear(("kt00011", data.get("stk_cd")))
	return result


def _buy_power_diagnostic_needed(data, result):
	try:
		rate = 20 if data.get("stk_cd") in ("069500", "114800") else 40
		amount = int(str(result.get(f"profa_{rate}ord_alow_amt")).replace(",", ""))
		price = int(str(data.get("uv") or "0"))
		return str(result.get("return_code")) != "0" or amount <= 0 or (price > 0 and amount < price)
	except (AttributeError, TypeError, ValueError):
		return True


def _log_kt00011_response(data, result):
	"""Diagnostic only: preserve raw permitted fields and distinguish missing values."""
	fields = ["return_code", "return_msg", "stk_profa_rt", "profa_rt", "aplc_rt"]
	for rate in (20, 30, 40, 50, 60, 100):
		fields.extend((f"profa_{rate}ord_alow_amt", f"profa_{rate}ord_alowq"))
	fields.extend(("min_ord_alow_amt", "min_ord_alowq", "entr", "repl_amt", "uncla", "ord_pos_repl", "ord_alowa"))
	try:
		record = {
			"time": datetime.now().isoformat(timespec="seconds"),
			"stk_cd": data.get("stk_cd"),
			"uv": data.get("uv"),
		}
		if isinstance(result, dict):
			record["response"] = {key: result[key] for key in fields if key in result}
			record["missing_fields"] = [key for key in fields if key not in result]
		else:
			record["response_type"] = type(result).__name__
		print("[KT00011 응답] " + json.dumps(record, ensure_ascii=False, default=str), flush=True)
	except Exception:
		# Diagnostics must never change order sizing or trigger an API retry.
		pass



# Read-only diagnostics, once per process. Never use these values to size orders.
_account_diag_lock = threading.Lock()
_account_diag_attempted = False


def _mask_account(value):
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    return "*" * (len(digits) - 4) + digits[-4:] if len(digits) >= 8 else "(unavailable)"


def _diagnose_zero_buy_power(token):
    global _account_diag_attempted
    with _account_diag_lock:
        if _account_diag_attempted:
            return
        _account_diag_attempted = True
    requests_to_check = (
        ("ka00001", {}, ("acctNo", "acct_no")),
        ("kt00001", {"qry_tp": "2"}, (
            "entr", "ord_alow_amt", "pymn_alow_amt", "20stk_ord_alow_amt",
            "30stk_ord_alow_amt", "40stk_ord_alow_amt", "50stk_ord_alow_amt",
            "60stk_ord_alow_amt", "100stk_ord_alow_amt", "d1_entra", "d2_entra",
            "ch_uncla", "profa_ch", "repl_amt",
        )),
    )
    for api_id, payload, fields in requests_to_check:
        record = {"time": datetime.now().isoformat(timespec="seconds"),
                  "host": REST_HOST, "request": payload}
        try:
            response = kiwoom_post(
                REST_HOST + "/api/dostk/acnt",
                headers={"Content-Type": "application/json;charset=UTF-8",
                         "authorization": f"Bearer {token}", "cont-yn": "N",
                         "next-key": "", "api-id": api_id},
                json=payload, timeout=10,
            )
            record["http_status"] = response.status_code
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                record["response_type"] = type(result).__name__
            else:
                record["response"] = {}
                if "return_code" in result:
                    record["response"]["return_code"] = result["return_code"]
                if "return_msg" in result:
                    msg = str(result["return_msg"]).replace(token, "[REDACTED]") if token else str(result["return_msg"])
                    record["response"]["return_msg"] = re.sub(r"(?<!\d)\d(?:[ -]?\d){7,}(?!\d)", "[REDACTED]", msg)
                for key in fields:
                    if key in result:
                        record["response"][key] = _mask_account(result[key]) if api_id == "ka00001" else result[key]
                record["missing_fields"] = ([] if any(key in result for key in fields) else list(fields)) if api_id == "ka00001" else [key for key in fields if key not in result]
        except Exception as exc:
            # Do not print raw exception bodies, tokens or account identifiers.
            record["error"] = type(exc).__name__
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is not None:
                record["http_status"] = status
        try:
            print(f"[{api_id.upper()} 응답] " + json.dumps(record, ensure_ascii=False, default=str), flush=True)
        except Exception:
            pass


def fn_kt10000(token, data, cont_yn="N", next_key="", *, not_after=None, permit=None):
	return _request(token, "kt10000", data, not_after=not_after, permit=permit)


def fn_kt10001(token, data, cont_yn="N", next_key="", *, not_after=None, permit=None):
	return _request(token, "kt10001", data, not_after=not_after, permit=permit)


def fn_kt10003(token, data, cont_yn="N", next_key="", *, permit=None):
	return _request(token, "kt10003", data, permit=permit)


# ==========================================================
# 기존 주도주 매수 수량 및 호가
# ==========================================================

def get_buy_qty(token, code, buy_price):
	if buy_price <= 0:
		return 0

	result = fn_kt00011(
		token,
		{
			"stk_cd": code,
			"uv": str(buy_price),
		},
	)

	amount = result.get("profa_40ord_alow_amt")

	if amount is None:
		log("★BUY_QTY")
		print("주문 가능 금액 조회 실패:", result)
		return 0

	order_amount = int(int(amount) * (BUY_RATIO / 2.5))

	return order_amount // buy_price


def get_upper_price(price):
	price = math.ceil(price)

	if price < 2_000:
		unit = 1
	elif price < 5_000:
		unit = 5
	elif price < 20_000:
		unit = 10
	elif price < 50_000:
		unit = 50
	elif price < 200_000:
		unit = 100
	elif price < 500_000:
		unit = 500
	else:
		unit = 1_000

	return math.ceil(price / unit) * unit


# ==========================================================
# 기존 주도주 매수 주문
# ==========================================================

def buy(token, code, buy_price, *, opening_at=None):
	if opening_at is None:
		opening_at = market_clock.session().lead_deadline()
		if not market_clock.session().lead_allowed(datetime.now()):
			opening_at = None
	if not opening_at or not market_clock.session().lead_submission_allowed(datetime.now(), opening_at):
		log("★LEAD_OPEN_TIME_UNAVAILABLE")
		return None
	state = load_state()

	if state.get("holding") and int(state.get("qty") or 0) > 0:
		log("SKIP_BUY_HOLDING")
		return None

	if state.get("buy_order_no"):
		log("SKIP_BUY_ORDER_EXISTS")
		return None

	if buy_price <= 0:
		log("★BUY_PRICE")
		return None

	qty = get_buy_qty(token, code, buy_price)

	if qty <= 0:
		log("★BUY_QTY_ZERO")
		return None

	data = {
		"dmst_stex_tp": "KRX",
		"stk_cd": code,
		"ord_qty": str(qty),
		"ord_uv": str(buy_price),
		"trde_tp": "0",
		"cond_uv": "",
	}

	try:
		result = fn_kt10000(token, data, not_after=opening_at + timedelta(seconds=10),
			permit=lambda: market_clock.session().lead_submission_allowed(datetime.now(), opening_at))

	except Exception as e:
		log(f"★BUY_API_{type(e).__name__}")
		print("매수 주문 API 오류:", e)
		return None

	order_no = result.get("ord_no")

	if not order_no:
		log("★BUY_ORDER")
		print("매수 주문 실패:", result)
		return None

	state["holding"] = False
	state["candidate_code"] = code
	state["code"] = code
	state["buy_order_no"] = order_no
	state["buy_order_qty"] = qty
	state["buy_filled_qty"] = 0
	state["buy_remaining_qty"] = qty
	state["buy_fill_amount"] = 0
	state["position_origin"] = "new"
	state["opening_price"] = 0
	state["opening_high_cancelled"] = False

	save_state(state)

	print(
		f"매수 주문 접수: code={code}, "
		f"qty={qty}, price={buy_price}, "
		f"order_no={order_no}"
	)

	return order_no


# ==========================================================
# 기존 주도주 매수 미체결 잔량 취소
# ==========================================================

def cancel_buy_order(token):
	state = load_state()

	order_no = state.get("buy_order_no")
	code = state.get("candidate_code") or state.get("code")

	if not order_no or not code:
		return None

	data = {
		"dmst_stex_tp": "KRX",
		"orig_ord_no": order_no,
		"stk_cd": code,
		"cncl_qty": "0",
	}

	try:
		result = fn_kt10003(token, data)

	except Exception as e:
		log(f"★BUY_CANCEL_API_{type(e).__name__}")
		print("매수 취소 API 오류:", e)
		return None

	cancel_order_no = result.get("ord_no")

	if not cancel_order_no:
		log("★BUY_CANCEL")
		print("매수 취소 결과 확인 필요:", result)
		return None

	state["buy_order_no"] = None
	state["buy_remaining_qty"] = 0
	state["opening_high_cancelled"] = True

	save_state(state)

	print(
		f"매수 잔량 취소 접수: "
		f"original={order_no}, cancel={cancel_order_no}"
	)

	return cancel_order_no


# ==========================================================
# 기존 주도주 익절 주문
# ==========================================================

def take_profit(token, market):
	state = load_state()

	qty = int(state.get("qty") or 0)

	if not state.get("holding") or qty <= 0:
		return None

	if state.get("take_profit_order_no"):
		print("익절 주문이 이미 등록되어 있습니다.")
		return state["take_profit_order_no"]

	buy_price = int(state.get("buy_price") or 0)

	if buy_price <= 0:
		log("★TP_BUY_PRICE")
		return None

	target_price = get_upper_price(
		buy_price * (1 + TAKE_PROFIT_RATE)
	)

	data = {
		"dmst_stex_tp": market,
		"stk_cd": state["code"],
		"ord_qty": str(qty),
		"ord_uv": str(target_price),
		"trde_tp": "0",
		"cond_uv": "",
	}

	try:
		result = fn_kt10001(token, data)

	except Exception as e:
		log(f"★TP_API_{type(e).__name__}")
		print("익절 주문 API 오류:", e)
		return None

	order_no = result.get("ord_no")

	if not order_no:
		log("★TP_ORDER")
		print("익절 주문 실패:", result)
		return None

	state["take_profit_order_no"] = order_no
	state["profit_market"] = market

	save_state(state)

	print(
		f"익절 주문 접수: code={state['code']}, "
		f"qty={qty}, price={target_price}, market={market}"
	)

	return order_no


def take_profit_nxt(token):
	return take_profit(token, "NXT")


def take_profit_krx(token):
	return take_profit(token, "KRX")


# ==========================================================
# 기존 주도주 익절 주문 취소
# ==========================================================

def cancel_take_profit(token, *, retain_state=False):
	state = load_state()

	order_no = state.get("take_profit_order_no")

	if not order_no:
		return None

	market = state.get("profit_market")

	if not market or not state.get("code"):
		log("★TP_CANCEL_STATE")
		return None

	data = {
		"dmst_stex_tp": market,
		"orig_ord_no": order_no,
		"stk_cd": state["code"],
		"cncl_qty": "0",
	}

	try:
		result = fn_kt10003(token, data)

	except Exception as e:
		log(f"★TP_CANCEL_API_{type(e).__name__}")
		print("익절 취소 API 오류:", e)
		return None

	cancel_order_no = result.get("ord_no")

	if str(result.get("return_code")) != "0" or not cancel_order_no:
		log("★CANCEL")
		print("익절 취소 결과 확인 필요:", result)
		return None

	if not retain_state:
		state["take_profit_order_no"] = None
		state["profit_market"] = None
		save_state(state)

	print(
		f"익절 취소 접수: "
		f"original={order_no}, cancel={cancel_order_no}"
	)

	return cancel_order_no


# ==========================================================
# 기존 주도주 시장가 매도
# ==========================================================

def market_sell(token, *, closing=False):
	state = load_state()

	qty = int(state.get("qty") or 0)

	if not state.get("holding") or qty <= 0:
		return None

	if state.get("take_profit_order_no"):
		cancel_order_no = cancel_take_profit(token)

		if not cancel_order_no:
			log("★CANCEL_SELL_BLOCKED")
			print("익절 취소 확인 실패: 시장가 매도를 중단합니다.")
			return None

	data = {
		"dmst_stex_tp": "KRX",
		"stk_cd": state["code"],
		"ord_qty": str(qty),
		"ord_uv": "",
		"trde_tp": "3",
		"cond_uv": "",
	}

	try:
		result = fn_kt10001(token, data, permit=market_clock.close_allowed if closing else None)

	except Exception as e:
		log(f"★SELL_API_{type(e).__name__}")
		print("시장가 매도 API 오류:", e)
		return None

	order_no = result.get("ord_no")

	if not order_no:
		log("★SELL_ORDER")
		print("시장가 매도 주문 실패:", result)
		return None

	state["sell_order_no"] = order_no

	save_state(state)

	print(
		f"시장가 매도 접수: code={state['code']}, "
		f"qty={qty}, order_no={order_no}"
	)

	return order_no


# ==========================================================
# 기존 주도주 강제 매도 조건
# ==========================================================

def should_force_sell(token):
	state = load_state()

	if not state.get("holding") or int(state.get("qty") or 0) <= 0:
		return False

	buy_date = state.get("buy_date")

	if buy_date:
		days = get_trading_days_passed(
			token,
			buy_date,
			datetime.today().strftime("%Y%m%d"),
		)

		if days is not None and days >= 2:
			print("FORCE SELL : HOLDING DAYS")
			return True

	data = get_day_data(
		token,
		state["code"],
		1,
		datetime.today().strftime("%Y%m%d"),
	)

	if not data:
		return False

	today = data[0]

	high = abs(parse_amount(today["high_pric"]))
	low = abs(parse_amount(today["low_pric"]))

	buy_price = int(state.get("buy_price") or 0)

	if buy_price <= 0:
		return False

	if high >= buy_price * (1 + abs(TAKE_PROFIT_RATE)):
		print("FORCE SELL : TAKE PROFIT MISSED")
		return True

	if low <= buy_price * (1 - abs(STOP_LOSS_RATE)):
		print("FORCE SELL : STOP LOSS MISSED")
		return True

	return False


# ==========================================================
# ETF 전용 주문 함수
# ==========================================================

def get_etf_buy_qty(token, code, best_bid):
	"""
	ETF 20% 증거금 주문 가능 금액을 조회하고
	최우선 매수호가 기준 주문 수량을 계산한다.

	주도주 40% 증거금 계산과 완전히 분리한다.
	"""

	best_bid = int(best_bid or 0)

	if best_bid <= 0:
		log("★ETF_BUY_PRICE")
		return 0

	try:
		result = fn_kt00011(
			token,
			{
				"stk_cd": code,
				"uv": str(best_bid),
			},
		)

		amount = result.get("profa_20ord_alow_amt")

		if amount is None:
			log("★ETF_BUY_AMOUNT")
			print("ETF 20% 주문 가능 금액 조회 실패:", result)
			return 0

		amount = int(
			str(amount).replace(",", "").strip()
		)

		if amount <= 0:
			if allow(("etf_zero", code)):
				log("★ETF_BUY_AMOUNT_ZERO")
			if amount == 0 and str(result.get("return_code")) == "0":
				_diagnose_zero_buy_power(token)
			return 0

		clear(("etf_zero", code))
		qty = amount // best_bid

		print(
			f"[ETF 주문 가능 금액] code={code}, "
			f"amount={amount:,}, bid={best_bid:,}, qty={qty}"
		)

		return qty

	except Exception as e:
		log(f"★ETF_BUY_QTY_{type(e).__name__}")
		print("ETF 매수 수량 계산 오류:", e)
		return 0


def etf_buy(token, code, qty, buy_price):
	"""
	ETF 최우선 매수호가 지정가 매수.
	주문 접수만 반환하며 보유 상태는 체결 이벤트로 확정한다.
	"""

	qty = int(qty or 0)
	buy_price = int(buy_price or 0)

	if qty <= 0 or buy_price <= 0:
		log("★ETF_BUY_INVALID")
		return None

	data = {
		"dmst_stex_tp": "KRX",
		"stk_cd": code,
		"ord_qty": str(qty),
		"ord_uv": str(buy_price),
		"trde_tp": "0",
		"cond_uv": "",
	}

	try:
		deadline = market_clock.session().entry_deadline()
		result = fn_kt10000(token, data, not_after=deadline, permit=market_clock.entry_allowed)

	except Exception as e:
		log(f"★ETF_BUY_API_{type(e).__name__}")
		print("ETF 매수 API 오류:", e)
		return None

	order_no = result.get("ord_no")

	if not order_no:
		log("★ETF_BUY_ORDER")
		print("ETF 매수 주문 실패:", result)
		return None

	print(
		f"[ETF 매수 주문 접수] code={code}, "
		f"qty={qty}, price={buy_price}, order_no={order_no}"
	)

	return order_no


def etf_sell(token, code, qty, sell_price):
	"""
	ETF 최우선 매도호가 지정가 매도.
	"""

	qty = int(qty or 0)
	sell_price = int(sell_price or 0)

	if qty <= 0 or sell_price <= 0:
		log("★ETF_SELL_INVALID")
		return None

	data = {
		"dmst_stex_tp": "KRX",
		"stk_cd": code,
		"ord_qty": str(qty),
		"ord_uv": str(sell_price),
		"trde_tp": "0",
		"cond_uv": "",
	}

	try:
		result = fn_kt10001(token, data)

	except Exception as e:
		log(f"★ETF_SELL_API_{type(e).__name__}")
		print("ETF 매도 API 오류:", e)
		return None

	order_no = result.get("ord_no")

	if not order_no:
		log("★ETF_SELL_ORDER")
		print("ETF 매도 주문 실패:", result)
		return None

	print(
		f"[ETF 매도 주문 접수] code={code}, "
		f"qty={qty}, price={sell_price}, order_no={order_no}"
	)

	return order_no


def etf_market_sell(token, code, qty):
	"""
	ETF 마감 정리용 KRX 시장가 매도.

	0s 마감 동시호가 확인 후에만 전송하며 REST 잠금 안에서도 시간을 재검증한다.
	주문 중복 방지는 ETF 실행 엔진이 관리한다.
	"""

	qty = int(qty or 0)

	if qty <= 0:
		log("★ETF_MARKET_SELL_INVALID")
		return None

	data = {
		"dmst_stex_tp": "KRX",
		"stk_cd": code,
		"ord_qty": str(qty),
		"ord_uv": "",
		"trde_tp": "3",
		"cond_uv": "",
	}

	try:
		result = fn_kt10001(token, data, permit=market_clock.close_allowed)

	except Exception as e:
		log(f"★ETF_MARKET_SELL_API_{type(e).__name__}")
		print("ETF 마감 시장가 매도 API 오류:", e)
		return None

	order_no = result.get("ord_no")

	if not order_no:
		log("★ETF_MARKET_SELL_ORDER")
		print("ETF 마감 시장가 매도 주문 실패:", result)
		return None

	print(
		f"[ETF 마감 시장가 매도 접수] code={code}, "
		f"qty={qty}, order_no={order_no}"
	)

	return order_no

# ------------------------------------------
# ETF 미체결 주문 전량 취소
# ------------------------------------------

def etf_cancel_order(token, code, order_no):
	"""
	ETF 원주문의 미체결 잔량 전체 취소 요청.
	실제 취소 완료가 아닌 취소 요청 접수만 확인한다.
	"""

	if not token or not code or not order_no:
		log("★ETF_CANCEL_INVALID")
		return None

	data = {
		"dmst_stex_tp": "KRX",
		"orig_ord_no": str(order_no),
		"stk_cd": str(code).replace("A", ""),
		"cncl_qty": "0",
	}

	try:
		result = fn_kt10003(token, data, permit=market_clock.close_allowed)

		if not isinstance(result, dict):
			log("★ETF_CANCEL_RESPONSE")
			return None

		if result.get("return_code") not in (0, "0"):
			log(f"★ETF_CANCEL_REQUEST_{result.get('return_code')}")
			print("ETF 취소 요청 실패:", result)
			return None

		log(f"ETF_CANCEL_REQUESTED_{order_no}")
		print(
			f"[ETF 취소 요청 접수] "
			f"code={code}, order_no={order_no}"
		)

		return result

	except Exception as e:
		log(f"★ETF_CANCEL_{type(e).__name__}")
		print("ETF 취소 요청 오류:", e)
		return None


def etf_limit_order(token, side, code, qty, price):
    """최우선 호가 지정가 주문. 자동 정정/재주문 없음."""
    if side == "BUY":
        return etf_buy(token, code, qty, price)
    if side == "SELL":
        return etf_sell(token, code, qty, price)
    raise ValueError("side는 BUY 또는 SELL")
