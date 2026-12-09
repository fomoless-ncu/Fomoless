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
LAYER_MODULES = (
    "__init__.py",
    "models.py",
    "privacy.py",
    "tagging.py",             # infer_tags()：Portal adapter 與 webhook 的否定詞共用
    "import_portal.py",       # convert_items()、upsert_events()
    "adapters/__init__.py",
    "adapters/portal.py",     # from_portal_crawler()
)


def build_layer(artifacts_dir: Path) -> Path:
    """把白名單模組複製到 artifacts_dir/python/shared/，回傳套件目錄。"""
    source = Path(__file__).resolve().parent
    package = Path(artifacts_dir) / "python" / "shared"
    for relative in LAYER_MODULES:
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    return package


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("用法：python build_layer.py ARTIFACTS_DIR")
    build_layer(Path(sys.argv[1]))
