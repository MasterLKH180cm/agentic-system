# 完整回歸與 MCP 最佳化 — 2026-12-02

本次依照先提交的 [規格](OPTIMIZATION_20261202_SPEC.md)，完成核心回歸、
實際兩服務 MCP 驗證、schema 參照修正及有界快取最佳化。
[測試紀錄與來源雜湊](testing-results-optimization-20261202.json) 保存本機證據；
[完整 benchmark JSON](mcp-validation-optimization-20261202.json) 包含全部樣本、
CPU／wall time、結果 digest、工作量與環境。

此檔記錄實際量測的本機 source snapshot。PostgreSQL、Redis／S3、Chromium、
Compose、LiteLLM 與模型 runtime 的結果，以對應 PR **精確 head commit** 的
[CI](../.github/workflows/ci.yml) artifacts 為準；不同版本的歷史通過數不可移用。

## 修正與設計決定

### 1. Schema 參照與錯誤邊界

原本 schema 安全檢查與 JSON Schema resolver 對 percent-encoded fragment 的
解析不同。本次要求 canonical `#/$defs/…` 本機 JSON pointer，拒絕 percent
encoding 與不完整的 tilde escape；保留標準 `~0`／`~1` 及正確組合的行為。
參照目標必須是 object 或 boolean schema。Runtime validator 另使用明確、
沒有 resource retrieval 的 `referencing.Registry()`，使外部載入不可由參照觸發。

無效 UTF-8、無法解析的參照及不合法 schema 都轉成固定的 MCP contract error。
Canonical JSON 之前檢查原始型別，避免 tuple、非字串 key 或其他 Python value
經序列化轉換後被誤當成合法 schema。直接宣告 `referencing>=0.37,<1`，並更新
lock metadata；已鎖定的套件版本沒有變更。

相關 [26 項本機回歸](../tests/test_mcp_reference_security.py) 完全使用記憶體 fixture；
不開 socket、不連外部服務。測試同時涵蓋 input／output schema、合法 pointer、
錯誤清理，以及 runtime registry 獨立於 admission 的限制。

### 2. 有界 schema 合約快取

[管理核心](../agentic/mcp_management.py) 使用最多 **128 entries** 的 process-local LRU，
key 是完整、有大小限制的 canonical schema，value 只表示該 schema 已通過合約檢查。
失敗結果不保留。每次呼叫仍檢查 JSON 大小／深度／原始型別，並回傳新的 schema copy；
修改輸入或 discovery 回傳內容不能污染另一個呼叫。

每個 arguments／result 仍個別驗證。Tenant、subject、grant、connection、credential、
payload 與遠端 catalog 權威性都不進入這個快取。每次執行仍重查 live grant／revision
及遠端 schema，並於回應後再次確認撤銷狀態。Target fingerprint 僅在**同一次 snapshot**
內計算一次，下一次 snapshot 重新計算。

[10 項快取回歸](../tests/test_mcp_schema_cache.py) 涵蓋 nested mutation、失敗不留存、
128-entry eviction、64 個並行驗證、每個 payload 的驗證、跨 subject／tenant 授權、
warm cache 下撤銷，以及下一次 snapshot 對 target revision 的重新識別。

Hot reload 決策保持不變：DB grants／connections 使用即時 revision；operator
endpoint／executable、credential environment 或 bootstrap 權限變更仍需一起重啟
API／worker。沒有新增權限快取或長生命週期 transport pool。操作方式見
[MCP 管理指南](MCP_MANAGEMENT.md)。

## 實測效能

Baseline 為 `6c16d8968e33b1e9e7cfbf13a706929959beb147`。同一程序及依賴環境，
每個 workload 執行 **7 對交錯 baseline／optimized 樣本**。Cold 會清空 schema
cache；warm 先執行一次相同 workload。Setup、GC、暖身、結果 hashing 與工作量
instrumentation 不在計時區間；每個樣本的完整結果 digest 必須一致。

| Workload | Baseline median | 最佳化 median | 時間比例 | 重複工作量 |
| --- | ---: | ---: | ---: | ---: |
| 16 組 arguments／result，cold | 45.043 ms | 46.462 ms | 0.97× | 32 → 32 |
| 16 組 arguments／result，warm | 44.432 ms | 2.662 ms | 16.69× | 32 → 0 |
| 64 tools／2 共用 schemas，cold | 176.158 ms | 5.587 ms | 31.53× | 128 → 2 |
| 64 tools／2 共用 schemas，warm | 166.874 ms | 2.985 ms | 55.91× | 128 → 0 |
| 64 tools／128 不同 schemas，cold | 167.843 ms | 174.385 ms | 0.96× | 128 → 128 |
| 64 tools／128 不同 schemas，warm | 162.417 ms | 2.985 ms | 54.40× | 128 → 0 |
| 32 bindings 的單次 snapshot | 2.533 ms | 0.395 ms | 6.42× | 32 → 1 |

最後一欄除了 snapshot 為 target fingerprint 次數，其餘皆為 schema admission 次數。

首次驗證 32 個不同 schemas 幾乎沒有加速；128 個不同 schemas 的 cold 差異也很小。
重複 schema 才能省掉完整 admission check；warm distinct workload 剛好佔滿 128 entries，
其他工作負載競爭快取後可能被淘汰。共用 schema catalog 的 cold 樣本也能在同一次
64-tool discovery 中重用前兩次檢查。這些差異均保留在報告中。

這是**單程序、合成資料的 validation／catalog／snapshot CPU 路徑**；catalog 使用
本機 fixture，snapshot 使用記憶體 rows。沒有資料庫、網路、MCP transport、模型推論
或 production throughput 量測，不能將表中倍率解讀成端到端 MCP／Agent 加速。
CI 以結果一致性與邊界決定成功，不以易波動的耗時比率設門檻。

## 核心回歸與實際服務證據

| Gate | 本機結果 | 範圍 |
| --- | --- | --- |
| Core pytest | **1,222 passed；0 failed／errors／skipped** | 712 unit + 510 integration；總 collection 1,244 |
| 未選取案例 | 22 external integration cases | 20 PostgreSQL、1 Redis、1 S3；未計入本機 passed |
| Production coverage | **91.56% lines／85.41% branches** | 全部 28 個 production Python 檔案；85%／75% floors 不變 |
| Managed RAG MCP | **9/9 checks passed** | 真實 RAG HTTP、Agent API、worker、stdio MCP subprocess；SQLite／offline model |
| Static／dependency | 兩組 required Ruff、`uv lock --check --offline`、diff whitespace 檢查通過 | 沒有降低既有 CI 設定或 coverage 門檻 |

本機兩服務測試使用不同 tenant credential 與專用 `mcp_reader`，實際執行 discovery、
`search_knowledge`、`list_knowledge_documents`，確認來源文字及 citation 保留；跨租戶
發現／讀取／執行／結果存取被拒絕。測試暫停 worker、停用連線、再恢復同一 worker，
確認排隊中的舊 revision 被拒絕，且 audit 不保存工具內容。測試沒有 mock tool handler，
並確認所有臨時服務已清理。

本次新增 **47 項 pytest**：26 項參照邊界、10 項快取、11 項 benchmark 合約。
[Benchmark 合約](../tests/test_mcp_validation_benchmark.py) 使用 checkout 的 `HEAD`
驗證 harness，普通 shallow CI 不依賴額外歷史；正式 benchmark 才 fetch 固定 baseline。
完整的 PostgreSQL／storage、lifecycle／resilience、browser、model runtime 與 Compose
等既有 CI gates 全部保留，並另保存 `agentic-mcp-validation-optimization-evidence` artifact。

## 重跑方式

在已安裝 locked dev／MCP dependencies 與 companion RAG 的環境中：

```bash
python -m pytest -q -m 'unit or (integration and not external)' \
  --require-no-skips \
  --test-inventory reports/testing/optimization-final-inventory.json \
  --junitxml reports/testing/optimization-final-junit.xml \
  --cov=agentic --cov-branch --cov-config=pyproject.toml \
  --cov-report=json:reports/testing/optimization-final-coverage.json
python scripts/check_coverage.py \
  --report reports/testing/optimization-final-coverage.json
python tests/e2e_managed_rag_mcp.py \
  --report reports/testing/optimization-final-managed-rag-mcp.json
git fetch --no-tags --depth=1 origin 6c16d8968e33b1e9e7cfbf13a706929959beb147
python scripts/benchmark_mcp_validation.py \
  --baseline-ref 6c16d8968e33b1e9e7cfbf13a706929959beb147 \
  --repetitions 7 \
  --report reports/testing/mcp-validation-optimization.json
```

獨立審查後，benchmark 將每個結果的釋放移到計時區間外，並記錄腳本自身的 SHA-256；
11 項 benchmark 合約重新通過，全部正式樣本亦已重新量測。Production source 未再變動。

正式效能量測應在其他重度測試停止時執行。Benchmark 會執行所指定 Git revision
中的 Python module，只應使用已信任、不可變的 repository commit。


## Chromium response-wait 收尾修正

PR 17 的實際 Chromium job 通過 workflow 12/12 與 MCP management 14/14，但完整
log 同時出現 4 筆 `Response.finished()` 的背景 task 在 browser close 時拋出
`Target closed`。鎖定的 Playwright 實作在 response 已完成後仍保留另一個等待
page/context close 的 task；應用的四個測試呼叫點恰好對應這四筆診斷。

依照追加的 [O-AG-04 規格](OPTIMIZATION_20261202_SPEC.md#o-ag-04-browser-response-wait-cleanup-follow-up)，
四個等待點改用公開的 `Response.body()` 等待完整 finite JSON response，不再建立
該 target-close watcher。這些 response 是刻意延遲的 status／submission／management
回覆，不是 SSE stream；所有 stale identity、view ownership、畫面更新與資源清理
assertions 保留。Production code、Playwright 版本及所有 CI gates 沒有變更，也沒有
隱藏或抑制錯誤訊息。此後續修正的實際 26 項 Chromium checks、完整 log 與其餘 gates
以對應 PR 的 exact-head CI artifacts 為準。
