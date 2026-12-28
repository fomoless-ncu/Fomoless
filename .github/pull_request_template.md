Closes #

<!-- 上面填這個 PR 完成的 issue 編號，合併到 develop 後 issue 會自動關閉。
     一個 PR 完成多個 issue：Closes #12, Closes #13（每個都要寫 Closes）。
     只做了一部分、不想關 issue：改成 Refs #12。
     規則與審查清單見 AGENTS.md。 -->

## 摘要


## 變更
- 

## 怎麼驗證的
<!-- 跑了哪些指令、實際結果是什麼（例如測試數量、實際回覆、實測數字）。不要只寫「應該可以」。 -->


## 影響範圍
<!-- 有沒有動到共用檔案（app.py、shared/models.py、template.yaml、llm/factory.py）？會不會影響其他 PR 或 issue？沒有就寫「無」。 -->


## 測試
- [ ] `pytest`
- [ ] `cfn-lint template.yaml`（有改 template.yaml 才需要）
- [ ] 沒有把金鑰、`env.json`、完整爬蟲 JSON 加進 commit
- [ ] 新增環境變數或參數時，已同步 `template.yaml`、`env.json.example`、文件
- [ ] webhook 用到新的 `shared` 模組時，已加進 `shared/build_layer.py` 白名單
