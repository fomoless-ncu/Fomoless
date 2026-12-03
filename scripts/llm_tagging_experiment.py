"""第一階段離線實驗腳本：規則＋LLM 活動自動貼標籤、抽樣與人工標註評估。

用法（在 repo 根目錄執行）：
    # 1. 跑離線實驗（預設使用 Azure OpenAI，只針對規則沒貼到類型標籤的場次呼叫 LLM）
    python -X utf8 scripts/llm_tagging_experiment.py run crawler/output/portal_activities_2026-12-03.json \
        --provider azure \
        --output crawler/output/llm_tagging_results.csv

    # 2. 抽 30 筆給人工標註（保留多樣性，避免同一活動重複場次佔滿樣本）
    python -X utf8 scripts/llm_tagging_experiment.py sample crawler/output/llm_tagging_results.csv \
        --source-json crawler/output/portal_activities_2026-12-03.json \
        --output crawler/output/manual_annotation_30.csv \
        --size 30

    # 3. 人工填完 manual_tags 後，計算 precision / recall 與常見誤判
    python -X utf8 scripts/llm_tagging_experiment.py eval crawler/output/manual_annotation_30.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend" / "webhook") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend" / "webhook"))

from llm.activity_tagging import (  # noqa: E402
    ActivityTagger,
    LLM_ALLOWED_TAG_SET,
    MergedTaggingResult,
    build_tagging_input_from_event,
    has_type_tag,
    merge_and_validate_tags,
    normalize_text,
)
from llm.factory import create_activity_tagger  # noqa: E402
from shared.adapters.portal import from_portal_crawler  # noqa: E402
from shared.import_portal import load_items  # noqa: E402
from shared.models import Category, Event, TAG_CATALOG  # noqa: E402
from shared.privacy import redact_pii  # noqa: E402

logger = logging.getLogger(__name__)

# 公開定價參考（USD / 1M tokens），用於每週成本估算：
# - Azure OpenAI gpt-5-mini Standard: input $0.25 / 1M, output $2.00 / 1M
# - Gemini 3.1 Flash-Lite: input $0.10 / 1M, output $0.40 / 1M (參考值)
DEFAULT_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "azure": (0.25, 2.00),
    "gemini": (0.10, 0.40),
}

RESULT_FIELDNAMES = [
    "event_id",
    "activity_id",
    "session_id",
    "title",
    "rule_tags",
    "llm_called",
    "llm_tags",
    "final_tags",
    "evidences",
    "dropped",
    "input_tokens",
    "output_tokens",
    "latency_ms",
    "error",
]

SAMPLE_FIELDNAMES = [
    "event_id",
    "activity_id",
    "session_id",
    "title",
    "host",
    "description_preview",
    "rule_tags",
    "llm_tags",
    "final_tags",
    "evidences",
    "manual_tags",
    "notes",
]


def load_dotenv_defaults(path: str | Path) -> None:
    """從 .env 補齊尚未設定的環境變數，不覆寫既有的環境變數。"""
    env_path = Path(path)
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def env_get_secret(secret_name: str) -> str:
    """離線實驗用金鑰讀取：對應 .env / 環境變數。"""
    mapping = {
        "azure-openai-api-key": "AZURE_OPENAI_API_KEY",
        "gemini-api-key": "GEMINI_API_KEY",
    }
    env_key = mapping.get(secret_name, secret_name.upper().replace("-", "_"))
    value = os.getenv(env_key, "").strip()
    if not value:
        raise ValueError(f"缺少金鑰環境變數：{env_key}")
    return value


def convert_items_with_raw(items: list[dict[str, Any]]) -> tuple[list[tuple[Event, dict[str, Any]]], int]:
    """將爬蟲原始 JSON 轉為 (Event, raw_item)，同時遮蔽 description 個資並按 event_id 去重。"""
    by_id: dict[str, tuple[Event, dict[str, Any]]] = {}
    skipped = 0
    for idx, item in enumerate(items, start=1):
        try:
            if not isinstance(item, dict):
                raise TypeError(f"預期 dict，實際為 {type(item).__name__}")
            event = from_portal_crawler(item)
            event = event.model_copy(update={"description": redact_pii(event.description)})
        except Exception as exc:
            logger.warning("第 %d 筆轉換失敗，跳過：%s", idx, exc)
            skipped += 1
            continue
        if event.event_id in by_id:
            skipped += 1
        by_id[event.event_id] = (event, item)
    return list(by_id.values()), skipped


def format_tags(tags: list[str]) -> str:
    return "、".join(tags)


def parse_tags(raw: str | None) -> list[str]:
    """解析以頓號、逗號、分號或空白分隔的標籤字串。"""
    if not raw or not raw.strip():
        return []
    parts = re.split(r"[、,，;；|\n]+", raw.strip())
    return list(dict.fromkeys(p.strip() for p in parts if p.strip()))


def filter_type_tags(tags: list[str]) -> list[str]:
    """只保留非學習護照的 TAG_CATALOG 類型標籤（供評估一致率用）。"""
    return [t for t in tags if t in TAG_CATALOG and TAG_CATALOG[t] != Category.CREDIT_HOURS]


def format_evidences(merged: MergedTaggingResult) -> str:
    return " | ".join(f"{item.tag}:「{item.evidence}」" for item in merged.added)


def format_dropped(merged: MergedTaggingResult) -> str:
    return " | ".join(
        f"{item.tag}({item.reason}):「{item.evidence}」" for item in merged.dropped
    )


@dataclass
class ExperimentSummary:
    total_sessions: int
    total_activities: int
    rule_no_type_sessions: int
    final_no_type_sessions: int
    rule_no_type_activities: int
    final_no_type_activities: int
    llm_called: int
    llm_succeeded: int
    llm_failed: int
    llm_added_tags_total: int
    llm_dropped_tags_total: int
    dropped_by_reason: dict[str, int]
    total_input_tokens: int
    total_output_tokens: int
    total_latency_ms: int


def run_experiment(
    items: list[dict[str, Any]],
    *,
    tagger: ActivityTagger | None,
    tag_all: bool = False,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], ExperimentSummary]:
    """執行「先規則、後 LLM」離線實驗，回傳逐筆結果列與摘要統計。"""
    pairs, _skipped = convert_items_with_raw(items)
    if limit is not None:
        pairs = pairs[:limit]

    rows: list[dict[str, Any]] = []
    dropped_counter: Counter[str] = Counter()
    llm_called = 0
    llm_succeeded = 0
    llm_failed = 0
    llm_added_total = 0
    llm_dropped_total = 0
    total_in_tokens = 0
    total_out_tokens = 0
    total_latency_ms = 0

    activity_rule_has_type: dict[str, bool] = {}
    activity_final_has_type: dict[str, bool] = {}
    rule_no_type_sessions = 0
    final_no_type_sessions = 0

    for idx, (event, raw_item) in enumerate(pairs, start=1):
        rule_tags = list(event.tags)
        rule_has = has_type_tag(rule_tags)
        if not rule_has:
            rule_no_type_sessions += 1

        act_key = event.activity_id or event.event_id
        activity_rule_has_type[act_key] = activity_rule_has_type.get(act_key, False) or rule_has

        should_call = (not rule_has or tag_all) and tagger is not None
        llm_tags: list[str] = []
        final_tags = list(rule_tags)
        evidences_str = ""
        dropped_str = ""
        in_tok = 0
        out_tok = 0
        latency_ms = 0
        error_str = ""

        if should_call:
            llm_called += 1
            request = build_tagging_input_from_event(event, raw_item=raw_item)
            started = time.perf_counter()
            try:
                raw_output = tagger.tag(request)
                latency_ms = int((time.perf_counter() - started) * 1000)
                usage = getattr(tagger, "last_usage", None)
                if usage is not None:
                    in_tok = usage.input_tokens
                    out_tok = usage.output_tokens
                merged = merge_and_validate_tags(request, raw_output)
                llm_tags = merged.llm_tags
                final_tags = merged.final_tags
                evidences_str = format_evidences(merged)
                dropped_str = format_dropped(merged)
                llm_succeeded += 1
                llm_added_total += len(merged.added)
                llm_dropped_total += len(merged.dropped)
                for d in merged.dropped:
                    dropped_counter[d.reason] += 1
            except Exception as exc:
                latency_ms = int((time.perf_counter() - started) * 1000)
                llm_failed += 1
                error_str = f"{type(exc).__name__}: {exc}"
                logger.warning("[%d/%d] LLM 貼標籤失敗 (%s)：%s", idx, len(pairs), event.event_id, error_str)

            total_in_tokens += in_tok
            total_out_tokens += out_tok
            total_latency_ms += latency_ms

        final_has = has_type_tag(final_tags)
        if not final_has:
            final_no_type_sessions += 1
        activity_final_has_type[act_key] = activity_final_has_type.get(act_key, False) or final_has

        rows.append(
            {
                "event_id": event.event_id,
                "activity_id": event.activity_id or "",
                "session_id": event.session_id or "",
                "title": event.title,
                "rule_tags": format_tags(rule_tags),
                "llm_called": "yes" if should_call else "no",
                "llm_tags": format_tags(llm_tags),
                "final_tags": format_tags(final_tags),
                "evidences": evidences_str,
                "dropped": dropped_str,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "latency_ms": latency_ms,
                "error": error_str,
            }
        )

    summary = ExperimentSummary(
        total_sessions=len(pairs),
        total_activities=len(activity_rule_has_type),
        rule_no_type_sessions=rule_no_type_sessions,
        final_no_type_sessions=final_no_type_sessions,
        rule_no_type_activities=sum(1 for has in activity_rule_has_type.values() if not has),
        final_no_type_activities=sum(1 for has in activity_final_has_type.values() if not has),
        llm_called=llm_called,
        llm_succeeded=llm_succeeded,
        llm_failed=llm_failed,
        llm_added_tags_total=llm_added_total,
        llm_dropped_tags_total=llm_dropped_total,
        dropped_by_reason=dict(dropped_counter),
        total_input_tokens=total_in_tokens,
        total_output_tokens=total_out_tokens,
        total_latency_ms=total_latency_ms,
    )
    return rows, summary


def write_csv(path: str | Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path: str | Path) -> list[dict[str, str]]:
    with Path(path).open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def estimate_weekly_cost(
    summary: ExperimentSummary,
    *,
    provider: str = "azure",
    weekly_activities: int = 60,
    usd_to_twd: float = 32.0,
) -> dict[str, float]:
    """依實測平均 token 與規則未覆蓋比例，估算每週約 60 個活動的 LLM 成本。"""
    in_price, out_price = DEFAULT_PRICING_USD_PER_1M.get(provider, (0.25, 2.00))
    if summary.llm_succeeded == 0 or summary.total_sessions == 0:
        return {
            "avg_input_tokens": 0.0,
            "avg_output_tokens": 0.0,
            "untagged_ratio": 0.0,
            "expected_llm_calls_per_week": 0.0,
            "cost_per_call_usd": 0.0,
            "weekly_cost_usd": 0.0,
            "weekly_cost_twd": 0.0,
            "weekly_cost_all_usd": 0.0,
            "weekly_cost_all_twd": 0.0,
        }

    avg_in = summary.total_input_tokens / summary.llm_succeeded
    avg_out = summary.total_output_tokens / summary.llm_succeeded
    untagged_ratio = summary.rule_no_type_sessions / summary.total_sessions
    expected_calls = weekly_activities * untagged_ratio

    cost_per_call_usd = (avg_in * in_price + avg_out * out_price) / 1_000_000
    weekly_usd = expected_calls * cost_per_call_usd
    weekly_all_usd = weekly_activities * cost_per_call_usd
    return {
        "avg_input_tokens": avg_in,
        "avg_output_tokens": avg_out,
        "untagged_ratio": untagged_ratio,
        "expected_llm_calls_per_week": expected_calls,
        "cost_per_call_usd": cost_per_call_usd,
        "weekly_cost_usd": weekly_usd,
        "weekly_cost_twd": weekly_usd * usd_to_twd,
        "weekly_cost_all_usd": weekly_all_usd,
        "weekly_cost_all_twd": weekly_all_usd * usd_to_twd,
    }


def build_annotation_sample(
    result_rows: list[dict[str, str]],
    *,
    raw_items: list[dict[str, Any]] | None = None,
    size: int = 30,
    seed: int = 42,
    max_per_activity: int = 2,
) -> list[dict[str, str]]:
    """抽出可供人工標註的樣本，優先涵蓋不同活動（避免同活動多場次佔滿樣本）。"""
    preview_by_id: dict[str, tuple[str, str]] = {}
    if raw_items:
        pairs, _ = convert_items_with_raw(raw_items)
        for ev, raw in pairs:
            raw_fields = raw.get("raw_fields") or {}
            session_desc = raw_fields.get("場次說明") if isinstance(raw_fields, dict) else ""
            body_parts = [ev.description or ""]
            if session_desc and normalize_text(session_desc) != normalize_text(ev.description):
                body_parts.append(redact_pii(session_desc) or "")
            preview = normalize_text(" / ".join(p for p in body_parts if p))[:240]
            preview_by_id[ev.event_id] = (ev.host, preview)

    rng = random.Random(seed)
    shuffled = list(result_rows)
    rng.shuffle(shuffled)

    # 先放「每個 activity_id 最多 max_per_activity 筆」，優先取 llm_called=yes 再補其他
    shuffled.sort(key=lambda r: 0 if r.get("llm_called") == "yes" else 1)

    selected: list[dict[str, str]] = []
    overflow: list[dict[str, str]] = []
    per_activity: Counter[str] = Counter()

    for row in shuffled:
        act_key = row.get("activity_id") or row.get("event_id", "")
        if per_activity[act_key] < max_per_activity:
            selected.append(row)
            per_activity[act_key] += 1
        else:
            overflow.append(row)

    chosen = selected[:size]
    if len(chosen) < size:
        chosen.extend(overflow[: size - len(chosen)])

    # 依 event_id / activity_id 排序方便人工閱讀
    chosen.sort(key=lambda r: (r.get("activity_id", ""), r.get("session_id", "")))

    sample_rows: list[dict[str, str]] = []
    for row in chosen:
        host, preview = preview_by_id.get(row["event_id"], ("", ""))
        sample_rows.append(
            {
                "event_id": row["event_id"],
                "activity_id": row.get("activity_id", ""),
                "session_id": row.get("session_id", ""),
                "title": row.get("title", ""),
                "host": host,
                "description_preview": preview,
                "rule_tags": row.get("rule_tags", ""),
                "llm_tags": row.get("llm_tags", ""),
                "final_tags": row.get("final_tags", ""),
                "evidences": row.get("evidences", ""),
                "manual_tags": "",
                "notes": "",
            }
        )
    return sample_rows


@dataclass
class EvalMetrics:
    evaluated_rows: int
    tp: int
    fp: int
    fn: int
    micro_precision: float
    micro_recall: float
    micro_f1: float
    exact_match_rate: float
    per_tag: dict[str, dict[str, float | int]]
    mismatches: list[dict[str, Any]]


def evaluate_annotations(
    rows: list[dict[str, str]],
    *,
    pred_column: str = "final_tags",
    gold_column: str = "manual_tags",
    only_llm_called: bool = False,
) -> EvalMetrics:
    """比較模型／系統輸出標籤與人工標準答案，計算 micro P/R/F1、逐標籤指標與誤判清單。

    注意：評估時一律排除學習護照標籤（Category.CREDIT_HOURS），聚焦類型標籤。
    """
    tp = fp = fn = 0
    exact_matches = 0
    evaluated = 0
    tag_tp: Counter[str] = Counter()
    tag_fp: Counter[str] = Counter()
    tag_fn: Counter[str] = Counter()
    mismatches: list[dict[str, Any]] = []

    for row in rows:
        raw_gold = row.get(gold_column)
        # 允許人工以「無」或「-」明確標記該活動無類型標籤；完全空白則視為尚未標註而略過
        if raw_gold is None or raw_gold.strip() == "":
            continue
        if only_llm_called:
            if "llm_called" in row:
                if row.get("llm_called") != "yes":
                    continue
            elif has_type_tag(parse_tags(row.get("rule_tags", ""))):
                continue

        evaluated += 1
        gold_clean = [] if raw_gold.strip() in {"無", "-", "NONE", "none", "[]"} else parse_tags(raw_gold)
        gold_set = set(filter_type_tags(gold_clean))
        pred_set = set(filter_type_tags(parse_tags(row.get(pred_column, ""))))

        matched = gold_set & pred_set
        false_pos = pred_set - gold_set
        false_neg = gold_set - pred_set

        tp += len(matched)
        fp += len(false_pos)
        fn += len(false_neg)

        for t in matched:
            tag_tp[t] += 1
        for t in false_pos:
            tag_fp[t] += 1
        for t in false_neg:
            tag_fn[t] += 1

        if gold_set == pred_set:
            exact_matches += 1
        else:
            mismatches.append(
                {
                    "event_id": row.get("event_id", ""),
                    "title": row.get("title", ""),
                    "gold": sorted(gold_set),
                    "pred": sorted(pred_set),
                    "false_positives": sorted(false_pos),
                    "false_negatives": sorted(false_neg),
                }
            )

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    exact_rate = exact_matches / evaluated if evaluated > 0 else 0.0

    per_tag: dict[str, dict[str, float | int]] = {}
    all_tags = sorted(set(tag_tp) | set(tag_fp) | set(tag_fn))
    for tag in all_tags:
        t_tp, t_fp, t_fn = tag_tp[tag], tag_fp[tag], tag_fn[tag]
        t_p = t_tp / (t_tp + t_fp) if (t_tp + t_fp) > 0 else 0.0
        t_r = t_tp / (t_tp + t_fn) if (t_tp + t_fn) > 0 else 0.0
        per_tag[tag] = {
            "tp": t_tp,
            "fp": t_fp,
            "fn": t_fn,
            "precision": round(t_p, 4),
            "recall": round(t_r, 4),
        }

    return EvalMetrics(
        evaluated_rows=evaluated,
        tp=tp,
        fp=fp,
        fn=fn,
        micro_precision=precision,
        micro_recall=recall,
        micro_f1=f1,
        exact_match_rate=exact_rate,
        per_tag=per_tag,
        mismatches=mismatches,
    )


def _cmd_run(args: argparse.Namespace) -> int:
    load_dotenv_defaults(args.env_file)
    items = load_items(args.json_path)

    tagger: ActivityTagger | None = None
    if not args.dry_run:
        tagger = create_activity_tagger(
            env_get_secret,
            provider=args.provider,
            timeout=args.timeout,
        )

    rows, summary = run_experiment(
        items,
        tagger=tagger,
        tag_all=args.all,
        limit=args.limit,
    )

    if args.output:
        write_csv(args.output, RESULT_FIELDNAMES, rows)
        print(f"已輸出 CSV：{args.output}（{len(rows)} 筆）")

    cost = estimate_weekly_cost(summary, provider=args.provider)
    s_total = max(summary.total_sessions, 1)
    a_total = max(summary.total_activities, 1)

    print("\n=== 離線實驗摘要 ===")
    print(f"總場次：{summary.total_sessions}（不重複活動：{summary.total_activities}）")
    print(
        f"無類型標籤（場次層級）：只用規則 {summary.rule_no_type_sessions}/{summary.total_sessions} "
        f"({summary.rule_no_type_sessions / s_total:.1%}) → "
        f"規則＋LLM {summary.final_no_type_sessions}/{summary.total_sessions} "
        f"({summary.final_no_type_sessions / s_total:.1%})"
    )
    print(
        f"無類型標籤（活動層級）：只用規則 {summary.rule_no_type_activities}/{summary.total_activities} "
        f"({summary.rule_no_type_activities / a_total:.1%}) → "
        f"規則＋LLM {summary.final_no_type_activities}/{summary.total_activities} "
        f"({summary.final_no_type_activities / a_total:.1%})"
    )
    print(
        f"LLM 呼叫：{summary.llm_called} 次（成功 {summary.llm_succeeded}、失敗 {summary.llm_failed}）；"
        f"新增標籤 {summary.llm_added_tags_total} 個、規則過濾丟棄 {summary.llm_dropped_tags_total} 個"
    )
    if summary.dropped_by_reason:
        print(f"丟棄原因分布：{json.dumps(summary.dropped_by_reason, ensure_ascii=False)}")
    if summary.llm_succeeded:
        avg_ms = summary.total_latency_ms / summary.llm_succeeded
        print(
            f"Token 用量：總輸入 {summary.total_input_tokens}、總輸出 {summary.total_output_tokens} "
            f"（平均每場 {cost['avg_input_tokens']:.1f} in / {cost['avg_output_tokens']:.1f} out，耗時 {avg_ms:.0f} ms）"
        )
        print(
            f"每週成本估算（60 場，依規則未覆蓋率 {cost['untagged_ratio']:.1%} ≈ {cost['expected_llm_calls_per_week']:.1f} 次呼叫）："
            f"US${cost['weekly_cost_usd']:.4f}（約 NT${cost['weekly_cost_twd']:.2f}）；"
            f"若全量 60 場皆呼叫：US${cost['weekly_cost_all_usd']:.4f}（約 NT${cost['weekly_cost_all_twd']:.2f}）"
        )
    return 0


def _cmd_sample(args: argparse.Namespace) -> int:
    result_rows = read_csv(args.results_csv)
    raw_items = load_items(args.source_json) if args.source_json else None
    sample_rows = build_annotation_sample(
        result_rows,
        raw_items=raw_items,
        size=args.size,
        seed=args.seed,
        max_per_activity=args.max_per_activity,
    )
    write_csv(args.output, SAMPLE_FIELDNAMES, sample_rows)
    print(
        f"已產出人工標註抽樣表：{args.output}（共 {len(sample_rows)} 筆，"
        f"涵蓋 {len({r['activity_id'] or r['event_id'] for r in sample_rows})} 個不重複活動）"
    )
    print("標註說明：請於 manual_tags 填入正確的 TAG_CATALOG 類型標籤（頓號或逗號分隔；若確定無類型請填「無」）。")
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    rows = read_csv(args.annotation_csv)
    eval_specs = [
        ("規則（只用關鍵字，全體樣本）", "rule_tags", False),
        ("規則＋LLM（全體樣本）", "final_tags", False),
        ("LLM 補標（僅針對規則未覆蓋、實際呼叫 LLM 的場次）", "llm_tags", True),
    ]
    for label, col, only_llm in eval_specs:
        metrics = evaluate_annotations(
            rows,
            pred_column=col,
            gold_column=args.gold_column,
            only_llm_called=only_llm,
        )
        print(f"\n=== {label}（已標註 {metrics.evaluated_rows} 筆）===")
        print(
            f"Micro Precision: {metrics.micro_precision:.1%} | "
            f"Recall: {metrics.micro_recall:.1%} | "
            f"F1: {metrics.micro_f1:.1%} | "
            f"Exact Match: {metrics.exact_match_rate:.1%} "
            f"(TP={metrics.tp}, FP={metrics.fp}, FN={metrics.fn})"
        )
        if col in {"final_tags", "llm_tags"} and metrics.mismatches:
            print("差異範例：")
            for item in metrics.mismatches[:15]:
                print(
                    f"  - {item['title'][:40]} | 人工={item['gold']} | 系統={item['pred']} "
                    f"| FP={item['false_positives']} FN={item['false_negatives']}"
                )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="FomoLess 活動 LLM 貼標籤離線實驗工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="對爬蟲 JSON 執行規則＋LLM 貼標籤並輸出 CSV")
    p_run.add_argument("json_path", help="爬蟲輸出的 JSON 檔案路徑")
    p_run.add_argument("--provider", default="azure", choices=["azure", "gemini"], help="LLM 供應商（預設 azure）")
    p_run.add_argument("--output", default="crawler/output/llm_tagging_results.csv", help="輸出 CSV 路徑")
    p_run.add_argument("--env-file", default=".env", help="本機 .env 檔案路徑（預設 .env）")
    p_run.add_argument("--timeout", type=float, default=30.0, help="單次 API 逾時秒數（預設 30）")
    p_run.add_argument("--all", action="store_true", help="對所有場次呼叫 LLM（預設只對無類型標籤的場次呼叫）")
    p_run.add_argument("--limit", type=int, default=None, help="只跑前 N 筆（測試用）")
    p_run.add_argument("--dry-run", action="store_true", help="只跑關鍵字規則基線，不呼叫 LLM")
    p_run.set_defaults(func=_cmd_run)

    p_sample = sub.add_parser("sample", help="從實驗 CSV 抽出人工標註樣本表（預設 30 筆）")
    p_sample.add_argument("results_csv", help="run 產出的結果 CSV")
    p_sample.add_argument("--source-json", default=None, help="原始爬蟲 JSON（用來帶入去個資的活動摘要）")
    p_sample.add_argument("--output", default="crawler/output/manual_annotation_30.csv", help="抽樣 CSV 路徑")
    p_sample.add_argument("--size", type=int, default=30, help="抽樣筆數（預設 30）")
    p_sample.add_argument("--seed", type=int, default=42, help="隨機種子（預設 42）")
    p_sample.add_argument("--max-per-activity", type=int, default=2, help="同一活動最多抽幾場（預設 2）")
    p_sample.set_defaults(func=_cmd_sample)

    p_eval = sub.add_parser("eval", help="依人工標註 CSV 計算 precision / recall 與常見誤判")
    p_eval.add_argument("annotation_csv", help="已填入 manual_tags 的抽樣 CSV")
    p_eval.add_argument("--gold-column", default="manual_tags", help="人工標準答案欄位名（預設 manual_tags）")
    p_eval.set_defaults(func=_cmd_eval)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
