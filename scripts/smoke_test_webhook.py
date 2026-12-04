"""部署後煙霧測試：確認 webhook 部署後真的能啟動。

送一個簽章錯誤的請求，預期回 400（Invalid signature）。能回 400 代表：
  - Lambda 啟動成功，所有模組都 import 得到（Layer 沒掛、缺模組會回 5xx）
  - 從 Parameter Store 讀到了 LINE channel secret（讀不到會回 5xx）
不需要任何金鑰，不會呼叫 LLM，也不會回覆 LINE。

用法（CI 部署後執行）：
    python scripts/smoke_test_webhook.py https://xxxx.execute-api.ap-east-2.amazonaws.com/webhook
"""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request

EXPECTED_STATUS = 400
ATTEMPTS = 5            # 剛部署完可能遇到冷啟動或 API Gateway 尚未就緒，重試幾次
RETRY_DELAY_SECONDS = 3
TIMEOUT_SECONDS = 20


def probe(url: str) -> int:
    """送一個簽章錯誤的 LINE webhook 請求，回傳 HTTP 狀態碼。"""
    request = urllib.request.Request(
        url,
        data=b'{"destination":"smoke-test","events":[]}',
        method="POST",
        headers={"Content-Type": "application/json", "X-Line-Signature": "smoke-test-invalid-signature"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not argv[1].startswith("https://"):
        print("用法：python scripts/smoke_test_webhook.py <WebhookUrl>")
        return 2
    url = argv[1]
    status = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            status = probe(url)
        except (urllib.error.URLError, TimeoutError) as error:
            print(f"第 {attempt} 次：連線失敗（{type(error).__name__}）")
        else:
            print(f"第 {attempt} 次：HTTP {status}")
            if status == EXPECTED_STATUS:
                print("煙霧測試通過：webhook 啟動成功並完成簽章驗證")
                return 0
        if attempt < ATTEMPTS:
            time.sleep(RETRY_DELAY_SECONDS)
    print(f"煙霧測試失敗：預期 HTTP {EXPECTED_STATUS}，最後一次是 {status}。請到 CloudWatch 看 webhook 的 log")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
