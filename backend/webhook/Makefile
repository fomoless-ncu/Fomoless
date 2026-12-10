# SAM 的自訂 Layer 建置 target 必須叫 build-<資源 logical ID>，
# 這裡對應 template.yaml 的 ActivityTaggingLayer，名稱變更時兩邊須一起調整。
# ARTIFACTS_DIR 由 SAM 注入；引號保護含空白的路徑，實際白名單與輸出結構由 Python 腳本管理。
# target 只複製純 Python 模組，供應商 SDK 另由 ingest 的 requirements.txt 安裝。
.PHONY: build-ActivityTaggingLayer
build-ActivityTaggingLayer:
	python3 build_tagging_layer.py "$(ARTIFACTS_DIR)"
