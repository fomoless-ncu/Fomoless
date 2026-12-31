"""主動推播一則文字給一個人。會計入官方帳號每月的訊息額度（免費方案 200 則）。"""

import uuid

from linebot.v3.messaging import ApiClient, ApiException, MessagingApi, PushMessageRequest, TextMessage

NAMESPACE = uuid.UUID("6f6d6f6c-6573-7300-8000-000000000000")  # 固定值；改掉會讓當天的重試變成重複推播


class QuotaExceeded(Exception):
    """這個月的推播額度用完，或送得太快；後面的人也送不出去。"""


def push_text(config, line_id: str, text: str, once: str) -> None:
    """送出推播。once 相同就是同一則：LINE 24 小時內只會送一次，重試不會重複。

    暫時失敗（逾時、5xx）會丟出原本的例外，由呼叫端之後重試。
    """
    key = str(uuid.uuid5(NAMESPACE, f"{line_id}|{once}"))
    with ApiClient(config) as client:
        try:
            MessagingApi(client).push_message(
                PushMessageRequest(to=line_id, messages=[TextMessage(text=text)]),
                x_line_retry_key=key,
                _request_timeout=10,
            )
        except ApiException as error:
            if error.status == 409:  # 上一次其實已經送出
                return
            if error.status == 429:
                raise QuotaExceeded from None
            raise
