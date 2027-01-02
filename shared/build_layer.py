"""把 shared/ 的共用模組打包成 Lambda Layer（SharedPythonLayer）。

由 shared/Makefile 在 `sam build` 時呼叫；也可以在本機直接執行檢查產物：
    python shared/build_layer.py /tmp/layer-out

只複製白名單內的純 Python 模組，輸出成 Lambda 會自動加進 sys.path 的
python/shared/ 結構，函式內就能 `from shared.models import Event`。
不打包測試資料（sample_events.json）、seed 腳本與本機設定；
pydantic 由各函式自己的 requirements.txt 安裝（含 C 擴充，要依 arm64 打包）。
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

# 新增要給 Lambda 用的共用模組時，加進這份清單（路徑相對於 shared/）
# 本 Layer 包含 llm_tagging 的匯入協調與驗證程式；其 llm.* 相依模組
# 由 ActivityTaggingLayer 提供，SDK 則由 ingest/requirements.txt 安裝。
# 只複製檔案、不在建置時 import，讓 webhook 掛載共用 Layer 時不必同時載入補標供應商。
LAYER_MODULES = (
    "__init__.py",
    "models.py",
    "privacy.py",
    "tagging.py",  # infer_tags()：Portal adapter 與 webhook 的否定詞共用
    "line_login.py",  # 驗證 LINE ID token
    "users.py",  # 使用者與訂閱資料表
    "import_portal.py",  # convert_items()、upsert_events()
    "llm_tagging.py",  # 匯入時補標與驗證（供應商程式由 ActivityTaggingLayer 提供）
    "adapters/__init__.py",
    "adapters/portal.py",  # from_portal_crawler()
)


def build_layer(artifacts_dir: Path) -> Path:
    """把白名單模組複製到 artifacts_dir/python/shared/，回傳套件目錄。"""
    source = Path(__file__).resolve().parent
    package = Path(artifacts_dir) / "python" / "shared"
    for relative in LAYER_MODULES:
        # 逐一建立子目錄，保留 adapters 等套件結構；不整包複製 shared，避免夾帶測試資料。
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    return package


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("用法：python build_layer.py ARTIFACTS_DIR")
    build_layer(Path(sys.argv[1]))
