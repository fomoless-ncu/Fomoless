"""只打包匯入所需的 LLM 介面；不包含 webhook、推播、LINE SDK 或設定檔。

由 backend/webhook/Makefile 的 build-ActivityTaggingLayer target 呼叫。
產物放在 python/backend/webhook/llm/，與 shared.llm_tagging 的 import 路徑一致；
Lambda 掛載 Layer 後，python/ 會加入模組搜尋路徑，無需手動修改 sys.path。
此 Layer 只有 Python 原始碼，OpenAI／Gemini SDK 由 ingest 的 requirements.txt 安裝。
"""

from pathlib import Path
import shutil
import sys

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
)


def build_layer(artifacts_dir: Path) -> Path:
    """將白名單模組複製到 SAM 指定的產物目錄，回傳最內層 llm 套件路徑。"""
    source = Path(__file__).resolve().parent / "llm"
    # backend、webhook 父目錄採 namespace package，仍可用完整 dotted path 匯入。
    package = artifacts_dir / "python" / "backend" / "webhook" / "llm"
    package.mkdir(parents=True, exist_ok=True)
    for module in MODULES:
        # copy2 保留檔案 metadata；原始檔仍只有一份，修改第一階段模組會在下次建置同步帶入。
        shutil.copy2(source / module, package / module)
    return package


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: build_tagging_layer.py ARTIFACTS_DIR")
    build_layer(Path(sys.argv[1]))
