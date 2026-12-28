"""產生活動頁的假資料 frontend/events/sample-events.js。

來源是 shared/sample_events.json，經過活動 API 一樣的轉換（events_api.to_public：白名單欄位＋
registration_state），所以假資料的格式跟 GET /events/{event_id} 回傳的一模一樣。
本機直接雙擊 index.html 時讀不到 JSON 檔（瀏覽器擋 file://），所以存成 .js。

報名狀態用固定的「假資料現在時間」SAMPLE_NOW 計算，不然假資料的日期都過了、全部變成已截止。

改了 shared/sample_events.json 或 events_api.py 之後重跑：
    python scripts/build_frontend_sample.py
tests/test_frontend_events.py 會檢查這個檔案有沒有跟著更新。
"""

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend" / "webhook")]

import events_api  # noqa: E402

SOURCE = ROOT / "shared" / "sample_events.json"
TARGET = ROOT / "frontend" / "events" / "sample-events.js"
SAMPLE_NOW = "2026-11-09T09:00:00+08:00"


def build() -> str:
    now = datetime.fromisoformat(SAMPLE_NOW)
    events = [events_api.to_public(e, now) for e in json.loads(SOURCE.read_text(encoding="utf-8"))]
    events.sort(key=lambda e: e["start_at"])
    data = {"now": SAMPLE_NOW, "events": events}
    return (
        "// 自動產生，不要手動改：python scripts/build_frontend_sample.py\n"
        "// 來源 shared/sample_events.json，格式同活動 API 的 GET /events/{event_id}（含 description）。\n"
        f"window.FOMO_SAMPLE = {json.dumps(data, ensure_ascii=False, indent=1)};\n"
    )


if __name__ == "__main__":
    TARGET.write_text(build(), encoding="utf-8", newline="\n")
    print(f"wrote {TARGET.relative_to(ROOT)}")
