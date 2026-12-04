# 企業 MCP 測試與使用者驗收

本輪以 2026 年 12 月 4 日的兩個專案版本為起點，從 README 建立全新環境，用合成單據覆核實際操作。首次使用者的任務與答案由測試人員預先設定，透過 stdio 與 Chromium 執行。角色為模擬身分，正式客戶簽核與生產環境容量仍須在各自部署驗證。[驗收規格](BUSINESS_ACCEPTANCE_SPEC.md) · [模擬使用者任務與實際輸出](BUSINESS_MOCK_UAT.md) · [資安分析](BUSINESS_SECURITY_REVIEW.md)

| 測試層 | 本機觀察 | 如何核對 |
| --- | --- | --- |
| 單元、整合 | Agentic 的 805 項 unit、548 項核心 integration 通過，行覆蓋率 91.74%、分支覆蓋率 86.21%。RAGs 修補後有 1,915 項 unit、914 項核心 integration 通過。四個分組均禁止跳過。Agentic CI 另以 PostgreSQL、Redis 與 S3 相容服務通過 22 項外部整合測試 | PR 的 inventory、JUnit、coverage 與外部儲存 job |
| 企業 MCP 端到端 | 7/7。實際註冊工具、庫存核准、ERP 請購、移除權限與重試。Agentic、RAGs、worker 分程序 | `tests/e2e_business_tools.py` |
| 受管知識庫、故障恢復 | 9/9 知識庫檢查與 6/6 恢復檢查。覆核來源、租戶隔離、工作程序重啟、逾時與事件續傳 | `tests/e2e_managed_rag_mcp.py`、`tests/e2e_resilience.py` |
| 既有瀏覽器回歸 | 真實 Chromium 的工作流檢查 12/12，MCP 管理與權限檢查 14/14 | `tests/e2e_browser.py`、`tests/e2e_mcp_browser.py` |
| 模擬使用者驗收 | 個人 stdio 14/14；Dashboard 6/6。四個瀏覽器身分各自持有憑證。核准前庫存 0，核准後 10，跨租戶查詢無法取得單據 | [任務與重現方式](BUSINESS_MOCK_UAT.md) |
| 資安 | 檢查信任邊界與資料流，透過公開介面測試授權、核准和租戶隔離；對 Python 鎖檔比對套件公告 | [發現、修正與限制](BUSINESS_SECURITY_REVIEW.md) |

CI 的七個 companion checkout 固定使用同一個 [RAGs 程式版本](https://github.com/MasterLKH180cm/RAGs/commit/c5e4eaa36df43702a2d992cc51feb69f5f5e6940)，涵蓋憑證傳輸、影像與模型套件、CRAG 實際權重與新 Qwen profile。

## 知識庫模型升級

使用相同固定權重、更新後的 Transformers 與獨立校準的 Qwen profile 經 RAG HTTP、Agent worker 和兩側 MCP 實際跑了兩題。有文件依據的案例得分 22.875，工作流成功；缺少必要欄位的案例得分 −9.75，在校準門檻 10.75 下回傳證據不足，沒有呼叫文字生成。模型合成端使用本機 HTTP 測試服務。[跨專案測試](../tests/e2e_admission_v03.py)

RAGs 另外重跑 32 題獨立保留集。在 16 題可回答題目中保留 15 題，在 16 題不可回答題目中正確拒答 9 題；只靠語意比對的 8 題保留 7 題。拒答及語意保留皆未達事先訂定的門檻，新 profile 維持選用。[RAGs 保留集實測](https://github.com/MasterLKH180cm/RAGs/blob/master/reports/admission-holdout-qwen-t5.json)

### 後續修復複驗

在門檻 13.5 的 grounded-v1 profile 上重跑兩服務。可答題得分 27.625，工作流完成，引用對應原始來源。資料缺少必要欄位的案例得分 −11.5，Agent 工作流記錄證據不足，文字合成呼叫次數為零。兩例均核對 REST、SSE 和兩側 MCP 的最終結果。[兩服務原始報告](../reports/admission-grounded-v1-http.json)

同一工作樹的單元與本機整合測試通過 1,353 項，0 跳過。企業工具 7 項、受管知識工具 9 項、個人 MCP 情境 14 項與 Chromium 企業流程 6 項全數通過。兩個 worker 處理 24 次提交，完成 12 個唯一工作流，HTTP 與工作流錯誤均為零。帳本壓測以 1、4、8 個程序總計呼叫 3,756 次，各組寫入回執、庫存與請購狀態均與預期一致。情境使用合成資料，由自動化扮演使用者與主管。[當次複驗與壓測原始數據](../reports/business-remediation-acceptance-20261204.json)

## 工作流併發

8 個並行提交客戶端向本機 Agent API 送出 12 筆不同補貨要求，每筆帶相同 idempotency key 重送一次。兩個獨立 worker 透過 stdio MCP 執行。24 次 HTTP 提交均成功，工作流清單恰有 12 筆，各 SKU 的補貨數量、包裝數與完成狀態全部符合預期。[負載測試](../tests/e2e_business_load.py) · [實測資料](../reports/business-workflow-load-20261204.json)

| 指標 | p50 | p95 | 最大 |
| --- | ---: | ---: | ---: |
| HTTP 接單 | 42.14 ms | 85.38 ms | 136.15 ms |
| 首次提交至觀察到完成，含佇列與輪詢 | 2.123 s | 3.384 s | 3.384 s |

整批從開始送單至觀察到最後完成為 3.505 秒。上述數值來自共享 Linux 主機，執行期間另有回歸測試。樣本為一批 12 筆，p95 接近最慢一筆。

## SQLite 帳本壓力

每一組使用相同的亂數種子、全新的磁碟資料庫、兩個租戶，在相同 SKU 與儲位交錯入庫、出庫、查詢、建單及轉換請購狀態。每組共 770 筆邏輯操作，其中 482 筆寫入各重送一次，得到 1,252 次工具呼叫。三組合計 3,756 次呼叫、零錯誤、零對帳差異。[壓測程式](../scripts/stress_business_journal.py) · [原始數據與環境](../reports/business-journal-stress-20261204.json)

| 工作程序 | 呼叫／秒 | p50 | p95 | p99 | 最大 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 4,004 | 0.177 ms | 0.283 ms | 0.360 ms | 0.736 ms |
| 4 | 3,402 | 0.185 ms | 3.394 ms | 18.596 ms | 104.864 ms |
| 8 | 3,123 | 0.207 ms | 8.566 ms | 34.189 ms | 82.164 ms |

每組均有 482 筆唯一寫入回執。兩個租戶期末各為 384、433 件，96 張請購單中 72 張收貨、24 張取消。資料表、每張回執、每筆請購狀態和 SQLite 完整性檢查均通過。此測量只含工具與帳本，排隊、HTTP 與 stdio 傳輸的成本另見上方工作流數據。增加並行寫入程序時，本次吞吐下降且尾端延遲上升。

## 重跑

從 README 的雙專案測試環境啟動，安裝 MCP、開發與瀏覽器相依套件。CI 會保存 JSON、JUnit、覆蓋率與模擬使用者驗收截圖。執行下列指令可取得自己環境的負載與功能結果。

```bash
mkdir -p reports/testing
python -m pytest -q -m unit --require-no-skips
python -m pytest -q -m 'integration and not external' --require-no-skips
python tests/e2e_business_tools.py --report reports/testing/business-mcp.json
python tests/e2e_business_load.py --report reports/testing/business-workflow-load.json
python scripts/stress_business_journal.py --output reports/testing/business-journal-stress.json
python tests/e2e_business_uat.py --client personal --report reports/testing/business-personal-uat.json
python tests/e2e_business_uat.py --client dashboard --report reports/testing/business-dashboard-uat.json --artifacts reports/testing/business-uat-screenshots
```
