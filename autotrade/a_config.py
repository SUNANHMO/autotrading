# 키움 REST API 설정
IS_MOCK = True  # 모의투자 : True / 실전투자 : False

DEBUG_LOG = False  # 상세 진단 콘솔 출력
ORDER_LOG_BACKUPS = 7

if IS_MOCK:
	REST_HOST = "https://mockapi.kiwoom.com" # 모의투자
	WS_URL = "wss://mockapi.kiwoom.com:10000/api/dostk/websocket"
	ACCOUNT_NO = "8130274111"
	APP_KEY = "k5Az_Pee3pTKXJW0AhzOPeKAYYbVDzXyMsj0j3dnq5E"
	SECRET_KEY = "e9p3cUHG7qPJnLur4gVVGg29ILNRKQtGVRNWnHkInaE"
else:
	REST_HOST = "https://api.kiwoom.com" # 실전투자
	WS_URL = "wss://api.kiwoom.com:10000/api/dostk/websocket"
	ACCOUNT_NO = "6618028811"
	APP_KEY = "PObxSf_yWNbRgWVlM7fzRkwbgE-bfjcETJyT4HYmPJ4"
	SECRET_KEY = "490D2XhJt3_mIhX4VuXu_pZLnlhQE3Z0fWK0LzuBU-E"
	
BUY_RATIO = 2.48  # 2.5배 미수 대신 수수료/오차 고려
BUY_PRICE_BUFFER_RATE = 0.01 # 예) 1.0 = 예상체결가 + 1%
TAKE_PROFIT_RATE = 0.05   # (익절) +5%
STOP_LOSS_RATE = -0.04	# (손절) -4%, 부호는 무시됨(abs 사용)

TELEGRAM_TOKEN = "8932924634:AAESjWOelv4d8Leotu4eIycKH1hWAEVWPL0"
TELEGRAM_CHAT_ID = "7887391551"

TEST_DATE = None # 테스트 날짜 : 운영 시 None 사용

# KRX 개장/마감은 market_clock.py의 0s 실시간 이벤트로 관리한다.

# 주도주 신규 매수: 수동 비상 차단 및 KOSPI 전일 20일선 필터
LEAD_TRADING_ENABLED = True
LEAD_KOSPI_MA20_ENABLED = True


from datetime import datetime, timedelta

def relative_time(adjusted_base, seconds=0, *, compact=False):
    """고정 준비 시각에 상대 초만 더한다."""
    dt = datetime.strptime(adjusted_base, "%H:%M:%S") + timedelta(seconds=seconds)
    return dt.strftime("%H%M%S" if compact else "%H:%M:%S")

# 장전 준비 및 수급 보관 범위 기본값 (매매 시각 아님)
TOKEN_TIME = "07:00:00"
SEARCH_TIME = "07:30:00"
NXT_TAKE_PROFIT_TIME = "08:00:00"
KRX_TAKE_PROFIT_TIME = "08:30:00"
CANCEL_TAKE_PROFIT_TIME = "15:31:00" #"15:31:00"

#Health체크타임
MORNING_CHECK_TIME = "06:55:00"

ETF_FLOW_MAX_AGE_SECONDS = 30
