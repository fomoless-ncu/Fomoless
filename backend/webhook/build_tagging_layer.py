"""只打包匯入所需的 LLM 介面；不包含 webhook、推播、LINE SDK 或設定檔。

由 backend/webhook/Makefile 的 build-ActivityTaggingLayer target 呼叫。
產物放在 python/llm/，匯入名稱和 webhook 內部一樣是 llm.*（同一個檔案只有一個模組名稱）；
Lambda 掛載 Layer 後，python/ 會加入模組搜尋路徑，無需手動修改 sys.path。
此 Layer 只有 Python 原始碼，OpenAI／Gemini SDK 由 ingest 的 requirements.txt 安裝。
"""

import shutil
import sys
from pathlib import Path

# 明確列出依賴，而不是複製整個 webhook 目錄，避免帶入 app.py、推播與本機設定。
# activity_query.py 也必須包含：共用 factory 在模組載入時會 import ActivityQueryParser，
# 即使 ingest 只呼叫 create_activity_tagger()，仍需滿足這個間接相依。
MODULES = (
    "__init__.py",
    "client.py",
    "azure_client.py",
    "gemini_client.py",
    "activity_tagging.py",
    "activity_query.py",
    "factory.py",
    "host_submission.py",  # 投稿 API 也掛這個 Layer，共用同一份 LLM 介面
)


def build_layer(artifacts_dir: Path) -> Path:
    """將白名單模組複製到 SAM 指定的產物目錄，回傳最內層 llm 套件路徑。"""
    source = Path(__file__).resolve().parent / "llm"
    package = artifacts_dir / "python" / "llm"
    package.mkdir(parents=True, exist_ok=True)
    for module in MODULES:
        # copy2 保留檔案 metadata；原始檔仍只有一份，修改第一階段模組會在下次建置同步帶入。
        shutil.copy2(source / module, package / module)
    return package


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: build_tagging_layer.py ARTIFACTS_DIR")
    build_layer(Path(sys.argv[1]))
