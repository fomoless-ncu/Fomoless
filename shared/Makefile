# sam build 會在建置容器裡執行這個 target，名稱必須是 build-<template.yaml 的 Layer logical ID>
# ARTIFACTS_DIR 由 SAM 帶入，是 Layer 的輸出目錄
.PHONY: build-SharedPythonLayer
build-SharedPythonLayer:
	python3 build_layer.py "$(ARTIFACTS_DIR)"
