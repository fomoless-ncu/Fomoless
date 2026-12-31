"""投稿通知（#114）：新投稿通知審核者（SNS），審核結果寄給主辦方（SES）。

通知失敗不影響投稿或審核：這裡不丟例外，只記錯誤類型，結果交給呼叫端顯示。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Literal

import boto3
from botocore.config import Config

logger = logging.getLogger()

EmailStatus = Literal["sent", "failed", "off"]  # off：還沒設定寄件者
QUICK = Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2})


def notify_reviewers() -> None:
    """通知訂閱主題的人去審核頁。不放投稿內容：投稿不用登入，任何人都能寫。"""
    try:
        boto3.client("sns", config=QUICK).publish(
            TopicArn=os.environ["REVIEW_TOPIC_ARN"],
            Subject="FomoLess: new submission to review",  # SNS 的主旨只能用英數字
            Message=f"有一份新的活動投稿等待審核：\n{os.environ['FRONTEND_URL']}/review/",
        )
    except Exception as exc:
        logger.error("Reviewer notification failed: %s", type(exc).__name__)


def _send(to: str, subject: str, text: str) -> EmailStatus:
    sender = os.environ.get("SUBMISSION_EMAIL_SENDER", "")
    if not sender:
        return "off"
    try:
        boto3.client("sesv2", config=QUICK).send_email(
            FromEmailAddress=sender,
            Destination={"ToAddresses": [to]},
            Content={"Simple": {"Subject": {"Data": subject}, "Body": {"Text": {"Data": text}}}},
        )
    except Exception as exc:
        logger.error("Result email failed: %s", type(exc).__name__)
        return "failed"
    return "sent"


def email_approved(to: str, title: str, info_url: str) -> EmailStatus:
    title = " ".join(title.split())  # 主旨不能換行
    return _send(
        to,
        f"活動已發布：{title}",
        f"你投稿的「{title}」已經通過審核，學生現在看得到了。\n\n活動頁：{info_url}\n\nFomoLess 團隊",
    )


def email_cancelled(to: str, title: str, info_url: str) -> EmailStatus:
    title = " ".join(title.split())
    return _send(
        to,
        f"活動已取消：{title}",
        f"「{title}」已經從活動列表拿掉，學生打開活動頁會看到「已取消」。\n\n活動頁：{info_url}\n\nFomoLess 團隊",
    )


def email_rejected(item: dict, reason: str) -> EmailStatus:
    """不放標題：收件地址沒驗證過，不能讓人把廣告寫進標題、再借退回信寄給別人。"""
    when = datetime.fromisoformat(item["submitted_at"]).strftime("%Y/%m/%d %H:%M")
    what = "活動投稿還不能發布"
    if item.get("published"):  # 改到一半或申請取消被退回，線上的活動沒有變
        what = ("取消申請" if item.get("cancel") else "修改") + "沒有通過，線上的活動維持原樣"
    return _send(
        item["submitter_email"],
        "活動投稿需要修改",
        f"你在 {when} 送審的{what}，原因：\n\n{reason}\n\n"
        "請用專屬連結，或當初投稿的瀏覽器打開投稿頁，修改後重新送審：\n"
        f"{os.environ['FRONTEND_URL']}/host-submission/\n\nFomoLess 團隊",
    )
