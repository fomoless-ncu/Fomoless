"""驗證 LIFF 網頁送來的 LINE ID token，換成可信任的 LINE userId。

網頁自己說的 userId 不能相信，只有 LINE 驗證過的 token 才算數。
API Gateway 內建的 JWT 驗證只支援 RSA 簽章，LINE 用的是 ES256，所以呼叫 LINE 的驗證端點。
"""

from __future__ import annotations

import json
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"
TIMEOUT_SECONDS = 5


class LoginRequired(Exception):
    """沒有登入、token 過期，或不是發給我們的 token。"""


def verify_id_token(id_token: str, channel_id: str) -> str:
    """回傳 LINE userId；token 無效時丟 LoginRequired，連不上 LINE 時丟原本的例外。"""
    if not id_token or not channel_id:
        raise LoginRequired
    data = urlencode({"id_token": id_token, "client_id": channel_id}).encode()
    try:
        with urlopen(Request(VERIFY_URL, data=data), timeout=TIMEOUT_SECONDS) as response:
            return json.load(response)["sub"]
    except HTTPError as exc:
        if exc.code == 400:
            raise LoginRequired from None
        raise


def line_user_id(event: dict, channel_id: str) -> str:
    """從 API Gateway 事件的 Authorization 標頭取出並驗證 token。"""
    scheme, _, token = (event.get("headers") or {}).get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        raise LoginRequired
    return verify_id_token(token.strip(), channel_id)
