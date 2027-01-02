"""審核主辦方投稿（#49）。用自己的 AWS 權限執行，核准後活動才會寫進活動表、學生才查得到。

    python scripts/review_submissions.py list
    python scripts/review_submissions.py show <submission_id>
    python scripts/review_submissions.py approve <submission_id> --version <show 印出的版本>
    python scripts/review_submissions.py reject <submission_id> --version <版本> --reason "時間不完整"

預設操作 dev，正式環境加 --stage prod。審核完要自己寄信通知投稿者，指令會印出 email。
"""

import argparse
import sys
import unicodedata
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend" / "submission")]

from store import SubmissionError, SubmissionStore

from shared.models import Event, now_taipei

REGION = "ap-east-2"


def stack_outputs(stage: str) -> dict[str, str]:
    stack = boto3.client("cloudformation", region_name=REGION).describe_stacks(StackName=f"fomoless-{stage}")
    return {o["OutputKey"]: o["OutputValue"] for o in stack["Stacks"][0]["Outputs"]}


def printable(value) -> str:
    """投稿內容可能藏終端機控制碼或文字方向字元，用來偽造畫面；一律顯示成編碼，換行則縮排。"""
    lines = str(value).splitlines()
    clean = (
        "".join(c.encode("unicode_escape").decode() if unicodedata.category(c)[0] == "C" else c for c in line)
        for line in lines
    )
    return "\n    ".join(clean)


def copy_poster(s3, item: dict, outputs: dict[str, str]) -> str | None:
    """海報搬到永久保存的 posters/；投稿 bucket 的檔案會自動刪除。"""
    source = item.get("poster_key")
    if not source:
        return None
    target = f"posters/{source.rsplit('/', 1)[-1]}"  # LINE 卡片只認這一層的檔案（activity_flex.py）
    try:
        s3.copy_object(
            Bucket=outputs["IngestBucketName"],
            Key=target,
            CopySource={"Bucket": outputs["SubmissionBucketName"], "Key": source},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("NoSuchKey", "404"):
            raise
        print("海報已過期，這次發布不含海報")
        return None
    return target


def show(item: dict, s3, outputs: dict[str, str]) -> None:
    print(f"編號　　{item['submission_id']}\n狀態　　{item['state']}\n投稿者　{printable(item['submitter_email'])}")
    print(f"版本　　{item.get('version', '還沒送審')}")
    if item.get("review_note"):
        print(f"上次退回原因　{printable(item['review_note'])}")
    event = Event.from_dynamo_item(item["event"])
    hidden = {
        "event_id",
        "source",
        "status",
        "created_at",
        "updated_at",
        "month",
        "categories",
        "is_full",
        "registration_status",
    }
    for key, value in event.model_dump(mode="json", exclude=hidden, exclude_none=True).items():
        if value not in ([], {}):
            print(f"{key}：{printable(value)}")
    if item.get("poster_key"):
        url = s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": outputs["SubmissionBucketName"], "Key": item["poster_key"]},
            ExpiresIn=600,
        )
        print(f"海報（10 分鐘內有效）：{url}")


def run(args: argparse.Namespace, store: SubmissionStore, s3, outputs: dict[str, str]) -> None:
    if args.command == "list":
        items = store.list_submitted()
        for item in items:
            again = "（重新送審）" if item.get("review_note") else ""
            title = printable(item["event"]["title"])
            print(f"{item['submission_id']}  {item['event']['start_at'][:16]}  {title}{again}")
        print(f"共 {len(items)} 份待審核")
        return
    item = store.get(args.submission_id)
    if args.command == "show":
        show(item, s3, outputs)
        return
    if item["state"] != "submitted":
        raise SubmissionError(409, "invalid_state", f"這份投稿是 {item['state']}，不是待審核")
    if item["version"] != args.version:
        raise SubmissionError(409, "stale_version", "主辦方重新送審過，內容可能不同，請先用 show 再看一次")
    if args.command == "approve":
        event = store.approve(
            item,
            outputs["EventsTableName"],
            now_taipei(),
            info_url=f"{outputs['FrontendUrl']}/events/#event/{item['event']['event_id']}",
            poster_key=copy_poster(s3, item, outputs),
        )
        print(f"已發布：{event.info_url}\n請寄信通知：{printable(item['submitter_email'])}")
    else:
        store.reject(item, args.reason, now_taipei())
        print(f"已退回。請寄信通知：{printable(item['submitter_email'])}")


def main() -> None:
    parser = argparse.ArgumentParser(description="審核主辦方投稿")
    parser.add_argument("--stage", choices=["dev", "prod"], default="dev")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="列出待審核的投稿")
    for name in ("show", "approve", "reject"):
        command = commands.add_parser(name)
        command.add_argument("submission_id")
        if name != "show":
            command.add_argument("--version", required=True, help="show 印出的版本，確認審核的是看過的內容")
        if name == "reject":
            command.add_argument("--reason", required=True)
    args = parser.parse_args()

    outputs = stack_outputs(args.stage)
    table = boto3.resource("dynamodb", region_name=REGION).Table(outputs["SubmissionsTableName"])
    s3 = boto3.client("s3", region_name=REGION, endpoint_url=f"https://s3.{REGION}.amazonaws.com")
    try:
        run(args, SubmissionStore(table), s3, outputs)
    except SubmissionError as exc:
        raise SystemExit(exc.message) from None


if __name__ == "__main__":
    main()
