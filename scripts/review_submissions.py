"""審核主辦方投稿的指令，審核網頁（frontend/review/）打不開時的備案。用自己的 AWS 權限執行。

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

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend" / "submission")]

from review import Places, approve, event_fields, load_for_review, poster_link
from store import SubmissionError, SubmissionStore

from shared.models import now_taipei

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


def kind(item: dict) -> str:
    if item.get("cancel"):
        return "（申請取消）"
    return "（修改已發布的活動）" if item.get("published") else "（重新送審）" if item.get("review_note") else ""


def show(item: dict, s3, outputs: dict[str, str]) -> None:
    print(
        f"編號　　{item['submission_id']}\n狀態　　{item['state']}{kind(item)}\n投稿者　{printable(item['submitter_email'])}"
    )
    print(f"版本　　{item.get('version', '還沒送審')}")
    if item.get("review_note"):
        print(f"上次退回原因　{printable(item['review_note'])}")
    for key, value in event_fields(item["event"], item.get("sessions") or []).items():
        print(f"{key}：{printable(value)}")
    if url := poster_link(s3, item, outputs["SubmissionBucketName"]):
        print(f"海報（10 分鐘內有效）：{url}")


def run(args: argparse.Namespace, store: SubmissionStore, s3, outputs: dict[str, str]) -> None:
    if args.command == "list":
        items = store.list_submitted()
        for item in items:
            again = kind(item)
            title = printable(item["event"]["title"])
            print(f"{item['submission_id']}  {item['event']['start_at'][:16]}  {title}{again}")
        print(f"共 {len(items)} 份待審核")
        return
    if args.command == "show":
        show(store.get(args.submission_id), s3, outputs)
        return
    item = load_for_review(store, args.submission_id, args.version)
    if args.command == "approve":
        places = Places(
            outputs["EventsTableName"],
            outputs["SubmissionBucketName"],
            outputs["IngestBucketName"],
            outputs["FrontendUrl"],
        )
        event = approve(store, s3, item, places, args.reviewer, now_taipei())
        if item.get("poster_key") and not event.poster_key:
            print("海報已過期，這次發布不含海報")
        print(
            f"{'已取消' if item.get('cancel') else '已發布'}：{event.info_url}\n請寄信通知：{printable(item['submitter_email'])}"
        )
    else:
        store.reject(item, args.reason, now_taipei(), reviewer=args.reviewer)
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

    args.reviewer = boto3.client("sts").get_caller_identity()["Arn"].rsplit("/", 1)[-1]  # 記錄是誰審的
    outputs = stack_outputs(args.stage)
    table = boto3.resource("dynamodb", region_name=REGION).Table(outputs["SubmissionsTableName"])
    s3 = boto3.client("s3", region_name=REGION, endpoint_url=f"https://s3.{REGION}.amazonaws.com")
    try:
        run(args, SubmissionStore(table), s3, outputs)
    except SubmissionError as exc:
        raise SystemExit(exc.message) from None


if __name__ == "__main__":
    main()
