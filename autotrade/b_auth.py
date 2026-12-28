import time
import requests
from kiwoom_rest import post as kiwoom_post

from a_config import APP_KEY, SECRET_KEY
from a_config import REST_HOST
from telegram_log import log

def get_token():
	endpoint = "/oauth2/token"
	url = REST_HOST + endpoint
	headers = {"Content-Type": "application/json;charset=UTF-8"}
	params = {
		"grant_type": "client_credentials",
		"appkey": APP_KEY,
		"secretkey": SECRET_KEY}
	while True:
		try:
			response = kiwoom_post(url, headers=headers, json=params, timeout=5)
			result = response.json()
			token = result.get("token")
			if token:
				print("TOKEN") #Access Token 발급 성공
				return token
			log("★TOKEN FALSE") #토큰 발급 실패
			print(result)
		except Exception as e:
			log("★TOKEN ERROR") #토큰 발급 오류
			print(e)
		print("Token Retry 5s") #5초 후 재시도
		time.sleep(5)

if __name__ == "__main__":
	token = get_token()
	print(token)