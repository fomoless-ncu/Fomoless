"""Jev 輸入路由的離線評估：用標好答案的例句實際呼叫 Jev，量準確率、延遲與費用。

會連網路、會花一點錢（50 句約 US$0.001），所以不放在 pytest 裡，拿到金鑰後手動執行：

    # TypeSafe 官方
    JEV_API_KEY=... python scripts/jev_eval.py

    # OpenRouter
    JEV_API_KEY=sk-or-... \\
    JEV_ENDPOINT=https://openrouter.ai/api/alpha/decisions \\
    JEV_MODEL='~typesafe/jev-latest' \\
    python scripts/jev_eval.py

兩種評估一起跑：
    model   每一句都直接問 Jev，看 Jev 本身讀不讀得懂繁體中文
    router  完整路由（規則 → Jev → 退回活動查詢），也就是 webhook 實際的行為

例句在 tests/fixtures/jev_intents.json，可以加新的句子進去。輸出只有統計數字，不印例句以外的內容。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend" / "webhook"))

from llm.jev_router import (
    DEFAULT_JEV_ENDPOINT,
    DEFAULT_JEV_MODEL,
    DEFAULT_MIN_CONFIDENCE,
    INTENTS,
    IntentClassifier,
    JevIntentClassifier,
    route_message,
)

PRICE_PER_MILLION_INPUT_TOKENS = 0.042  # Jev 1.14，官方 models 頁面（輸出 token 免費）


class MeasuredJev(IntentClassifier):
    """包一層 Jev，記錄每次呼叫的延遲與 token 用量。"""

    def __init__(self, jev: JevIntentClassifier):
        self.jev = jev
        self.latencies: list[float] = []
        self.input_tokens: list[int] = []

    def classify(self, text: str) -> tuple[str, float | None]:
        body = json.dumps(self.jev.build_request_body(text), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.jev.endpoint,
            data=body,
            method="POST",
            headers={"Authorization": f"Bearer {self.jev.api_key}", "Content-Type": "application/json"},
        )
        started = time.perf_counter()
        with urllib.request.urlopen(request, timeout=10) as response:  # 評估時放寬逾時，量真實延遲
            payload = json.loads(response.read().decode("utf-8"))
        self.latencies.append(time.perf_counter() - started)
        self.input_tokens.append(int((payload.get("usage") or {}).get("input_tokens") or 0))
        answer = payload["answers"]["intent"]
        confidence = answer.get("confidence")
        return answer["choice"], None if confidence is None else float(confidence)


def report(title: str, labeled: list[dict], predicted: list[str]) -> None:
    correct = sum(item["intent"] == guess for item, guess in zip(labeled, predicted, strict=True))
    print(f"\n## {title}：{correct}/{len(labeled)} 正確（{correct / len(labeled):.0%}）")
    print("答案 \\ 預測".ljust(16) + "".join(intent[:10].ljust(12) for intent in INTENTS))
    pairs = Counter(zip((item["intent"] for item in labeled), predicted, strict=True))
    for actual in INTENTS:
        print(actual.ljust(16) + "".join(str(pairs[(actual, guess)]).ljust(12) for guess in INTENTS))
    wrong = [
        (item["text"], item["intent"], guess)
        for item, guess in zip(labeled, predicted, strict=True)
        if item["intent"] != guess
    ]
    for text, actual, guess in wrong:
        print(f"  ✗ {text}（答案 {actual}，判成 {guess}）")


def main() -> int:
    parser = argparse.ArgumentParser(description="Jev 輸入路由離線評估")
    parser.add_argument("--data", default=str(ROOT / "tests" / "fixtures" / "jev_intents.json"))
    parser.add_argument("--min-confidence", type=float, default=DEFAULT_MIN_CONFIDENCE)
    args = parser.parse_args()

    api_key = os.getenv("JEV_API_KEY", "").strip()
    if not api_key:
        parser.error("請設定環境變數 JEV_API_KEY")
    jev = MeasuredJev(
        JevIntentClassifier(
            api_key=api_key,
            endpoint=os.getenv("JEV_ENDPOINT", "").strip() or DEFAULT_JEV_ENDPOINT,
            model=os.getenv("JEV_MODEL", "").strip() or DEFAULT_JEV_MODEL,
        )
    )
    labeled = json.loads(Path(args.data).read_text(encoding="utf-8"))
    print(f"端點 {jev.jev.endpoint}，模型 {jev.jev.model}，{len(labeled)} 句")

    model_guesses = []
    for item in labeled:
        try:
            model_guesses.append(jev.classify(item["text"])[0])
        except Exception as error:
            model_guesses.append(f"error:{type(error).__name__}")
    report("model：只用 Jev", labeled, model_guesses)

    before = len(jev.latencies)
    routes = [route_message(item["text"], jev, min_confidence=args.min_confidence) for item in labeled]
    report("router：規則 → Jev → 退回活動查詢", labeled, [route.intent for route in routes])
    sources = Counter(route.source for route in routes)
    print(
        f"  判斷來源：規則 {sources['rule']}、Jev {sources['jev']}、退回 {sources['fallback']}"
        f"（實際呼叫 Jev {len(jev.latencies) - before} 次）"
    )

    if jev.latencies:
        ms = sorted(latency * 1000 for latency in jev.latencies)
        p95 = ms[min(len(ms) - 1, round(len(ms) * 0.95) - 1)]
        tokens = statistics.mean(jev.input_tokens)
        print(
            f"\n## 延遲（{len(ms)} 次呼叫）：p50 {statistics.median(ms):.0f} ms、p95 {p95:.0f} ms、最大 {ms[-1]:.0f} ms"
        )
        print(
            f"## 費用：平均 {tokens:.0f} input tokens／次，約 US${tokens * PRICE_PER_MILLION_INPUT_TOKENS / 1e6:.7f}／次"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
