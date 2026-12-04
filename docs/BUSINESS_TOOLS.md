# 企業工作用 MCP 工具

要在公司流程中使用工具，請用自己的 requester 身分開啟 Agentic Dashboard，在 **New workflow → Execution → Call an authorized MCP tool** 選取 **Load my tools**。選擇工具後，頁面會顯示用途、參數格式、範例和審批要求。第一次部署的團隊請先完成下方的「註冊公司工具」。

Agentic 內建 **19 個無狀態工具**，用輸入資料計算、比較或產生草稿。啟用營運帳本後，可再使用 **5 個倉儲與 ERP 工具**，實際讀寫本機資料。公司知識庫則使用 RAGs 的兩個 MCP 工具，保留使用者所屬租戶的文件權限及引用。工具資料來源、連線和授權可分開管理。

## 工具目錄

| 工作領域（CLI domain） | 工具名稱 | 使用者提供什麼、取得什麼 |
| --- | --- | --- |
| 日常辦公 `office` | `calendar_find_slots`、`meeting_minutes` | 合併所有人的忙碌時段，找出指定 UTC 日期內各段空檔最早可開會的時間。將決議、待辦、負責人、到期日整理成會議紀錄。 |
| 文書 `documents` | `draft_correspondence`、`compare_document_versions` | 依收件人、段落、署名產出繁中或英文書信草稿。比對兩版文字，回傳保留換行的逐段修改及精確行號範圍。 |
| 行政 `administration` | `approval_readiness` | 比對必審角色與目前決議，列出待回覆及退件角色，供承辦人追蹤。 |
| 人資 `hr` | `onboarding_schedule` | 將到職前後的日曆天偏移、負責人和任務換算成日期與清單。 |
| 軟體開發 `software` | `release_notes`、`acceptance_coverage` | 按異動類別整理含 PR／issue 編號的發布說明。將測試證據映射到需求，列出失敗、阻塞、通過和未覆蓋項目。 |
| 法務作業 `legal` | `contract_deadlines` | 按承辦人輸入的合約條款、責任人、到期日和完成狀態，計算剩餘天數與逾期項目。期限依據由承辦人核對原約後提供。 |
| 客服 `service` | `service_queue` | 依急迫性、目標日與工單 ID 排序，標記逾期並統計各承辦人案件數。 |
| 會計 `accounting` | `calculate_invoice_totals`、`check_journal_balance`、`age_receivables` | 依輸入稅率／折扣逐項計算發票。檢查單一幣別的借貸差額及科目小計。按指定基準日彙整應收帳款帳齡。 |
| 採購 `procurement` | `match_purchase_documents`、`compare_supplier_offers` | 按 SKU 比對採購、收貨與發票數量／單價差異。將最低採購量、整包數量及運費納入供應商報價比較。 |
| 倉儲 `warehouse` | `plan_stock_reorder` | 依現有量、預留、在途、交期需求與安全存量，回傳缺口與向上取整包的補貨量。 |
| 物流 `logistics` | `allocate_order_stock` | 將單一 SKU 的可用量分配給訂單，按到期日及訂單編號排序，列出缺貨數量。 |
| ERP／生產 `erp` | `plan_material_requirements` | 展開一層 BOM，依每件用料、產量、庫存、在途和包裝倍數，計算各料件毛需求與建議訂購量。 |
| 業務 `sales` | `forecast_sales_pipeline` | 依輸入商機金額、階段與成交機率，彙總名目與機率加權金額。 |

金額欄位 `*_minor` 為同一幣別的最小貨幣單位整數，如 USD 的 1250 表示 12.50 美元。`*_bps` 為基點，100 表示 1%。發票折扣及稅額按單項四捨五入，稅率由呼叫者輸入。商務日期使用 `YYYY-MM-DD`。大部分會計、採購與物料工具每次可處理 1–24 項，完整欄位與邊界可在使用者介面的 schema 查看。[營運計算實作](../agentic/business_operations.py) · [辦公與軟體工具實作](../agentic/business_office.py)

### 啟用營運帳本後的工具

| 工作 | 工具名稱 | 效果與輸出 |
| --- | --- | --- |
| 入出庫 `warehouse` | `warehouse_record_movement` | **需獨立核准**。對指定 SKU／儲位以整數數量登記 receipt 或 issue，回傳異動後庫存。庫存不足時拒絕出庫。 |
| 查庫存 `warehouse` | `warehouse_stock_balance` | 讀取指定 SKU／儲位的現存量。 |
| 建立請購 `erp` | `erp_create_purchase_request` | **需獨立核准**。以租戶內唯一請購編號建立 SKU、數量及需求部門，初始狀態為 `requested`。 |
| 查請購 `erp` | `erp_purchase_request_status` | 依請購編號查詢狀態；查無資料會回傳 `found: false`。 |
| 更新請購 `erp` | `erp_update_purchase_status` | **需獨立核准**。`requested` 可轉 `ordered` 或 `cancelled`；`ordered` 可轉 `received` 或 `cancelled`。傳入的 `expected_status` 必須仍有效。 |

帳本把採購進度和庫存異動當作兩件事。收貨人先確認實收數量與儲位，再呼叫入庫工具。將請購標為 `received` 只會更新請購狀態。這組工具的持久化目的地是操作員設定的 SQLite 資料庫。第三方 ERP、行事曆、郵件或工單平台需要另行配置相應服務的 MCP target。[帳本實作](../agentic/business_journal.py) · [外部服務註冊](MCP_MANAGEMENT.md)

## 個人使用：在 MCP client 直接使用無狀態工具

在 Agentic 專案根目錄安裝 MCP extra，並列出特定領域的工具與可執行範例：

```bash
uv sync --locked --extra mcp
.venv/bin/python -m agentic.business_mcp catalog --domain documents
.venv/bin/python -m agentic.business_mcp catalog --tools calculate_invoice_totals,check_journal_balance
```

既有部署請在其原有的 sync 指令保留各個 extras。個人 MCP client 可將 stdio server 設成虛擬環境 Python 的絕對路徑，arguments 分別填入下列項目；路徑請換成剛安裝的環境。

```json
{
  "mcpServers": {
    "office": {
      "command": "/opt/agentic/.venv/bin/python",
      "args": ["-m", "agentic.business_mcp", "serve", "--domain", "office", "--domain", "documents"]
    }
  }
}
```

重新載入 client 後列出工具，選擇 `compare_document_versions`。以下 arguments 會回傳一段 `replace`，含兩版的第一行原文與範圍 `[0, 1]`。個人 stdio 程序使用啟動者的作業系統身分；公司共用帳本與公司知識庫請走下方的 Agentic 受管流程。

```json
{"previous":"Ship Monday.\n","revised":"Ship Friday.\n"}
```

## 註冊公司工具

### 操作員：產生核准清單

Agent API 與 worker 兩邊都需要安裝同一版 Agentic 與 MCP extra，使用可執行 Python 的相同絕對路徑。以下為租戶 `acme` 產生一組帳務、文書和庫存工具，供 UI、REST 和 MCP client 共用。若只需無狀態工具，省略 `--database` 並選擇上表的工具即可。

```bash
# 以服務帳號準備此主機上的私有資料目錄
install -d -m 0700 /srv/agentic/business/acme
.venv/bin/python -m agentic.business_mcp target \
  --tenant acme \
  --tools compare_document_versions,calculate_invoice_totals,warehouse_record_movement,warehouse_stock_balance \
  --database /srv/agentic/business/acme/journal.sqlite \
  --python /opt/agentic/.venv/bin/python > business-target.json
```

也可以用 `--domain accounting --domain procurement` 一次選取多個領域。`target` 產出的 JSON 使用 `business` 作為 target ID。請將它合併進現有 `AGENT_MCP_TARGETS_JSON`，每個租戶使用獨立 ID，例如 `acme-business` 和 `beta-business`，保留已有的 RAG 與其他連線。即使按 domain 選取，產生的設定也會固定當次選中的工具名稱。每個帳本 target 的 `allowed_tenants` 只列一個租戶，且必須等於其程序參數 `--tenant`。以下範例讀取已載入的現有設定，發現同名項目時停止：

```bash
umask 077
.venv/bin/python - <<'PY' > mcp-targets.merged.json
import json, os
from pathlib import Path

existing = json.loads(os.environ.get("AGENT_MCP_TARGETS_JSON") or "{}")
if "acme-business" in existing:
    raise SystemExit("acme-business 已存在，請比較版本後再更新")
existing["acme-business"] = json.loads(Path("business-target.json").read_text())["business"]
print(json.dumps(existing, ensure_ascii=False))
PY
```

在原有部署的設定管理程序中，把 `mcp-targets.merged.json` 的內容設為 API 和 worker 的 `AGENT_MCP_TARGETS_JSON`，重新啟動兩者。若使用 Compose，主機上的變數或檔案必須明確傳入兩個服務，並確認執行檔在容器內的實際路徑。多容器共用帳本時，將同一主機上的持久化磁碟區掛載到兩者相同的路徑，限制服務帳號和操作員才能存取。帳本支援單一主機上可共享 SQLite 檔案鎖的部署；跨主機請設定具有獨立資料服務的 ERP MCP target。每個租戶使用獨立帳本目錄。

工具集合、啟動參數或服務身分變更後，請檢視 target 的 `config_version`，並同步重啟 API 與 worker。連線授權、工具啟停與撤銷使用資料庫 revision，儲存後即生效。[設定與重載行為](MCP_MANAGEMENT.md)

### 租戶管理員：授權給實際使用者

1. 確認 `mcp_client` 功能已啟用。使用者以 requester credential 呼叫 `GET /mcp/capabilities`，取得自己的 `subject`。
2. 使用該租戶的 MCP 管理憑證登入 Dashboard，選 **MCP connections & permissions → Load MCP connections → New connection**。選擇操作員核准的 target，為連線命名（下例使用 `acme-office`），加入 requester 的 subject。
3. 儲存後，選 **Test connection & discover tools**。檢視各工具的 schema 和讀寫效果，啟用實際需要的項目，在每個工具的 allowed subjects 加入該 requester，然後啟用連線並儲存。重新 discovery 會清除原工具授權，須重新檢查與啟用。
4. 用 requester credential 開啟 **New workflow → Call an authorized MCP tool → Load my tools**，核對可見清單、選工具、填寫工作目標、調整範例 JSON，再送出。需核准的步驟由另一個具 approver 權限的身分核准。行政用 `approval_readiness` 提供的是進度清單，執行權限由 Agentic 的審批 API 決定。

停用連線或撤銷工具後，已排隊的舊 revision 將失效。查不到工具時檢查 requester 的 tenant／subject、連線授權、逐工具授權、連線啟用狀態及最新 discovery。每個工作流最多 32 個可使用的工具 binding，可針對部門或角色縮小授權。[管理 API 與角色](MCP_MANAGEMENT.md)

## 公司使用：UI、HTTP 或 MCP client

**HTTP。** 以下假設已完成上述 `acme-office` 連線，用 API 使用者設定好的 `AGENT_URL` 與 `AGENT_API_KEY`。先查詢該身分的實際工具，接著送出計算發票的工作流：

```bash
curl --fail-with-body -sS -H "Authorization: Bearer $AGENT_API_KEY" \
  "$AGENT_URL/mcp/bindings"
curl --fail-with-body -sS -H "Authorization: Bearer $AGENT_API_KEY" \
  -H 'Content-Type: application/json' -X POST "$AGENT_URL/workflows" --data-binary @- <<'JSON'
{
  "goal": "核對桌墊報價的折扣、稅額與總額",
  "idempotency_key": "quote-review-1042-v1",
  "steps": [{
    "id": "invoice", "tool": "mcp.call",
    "args": {
      "connection_id": "acme-office", "tool": "calculate_invoice_totals",
      "arguments": {"currency": "USD", "lines": [
        {"description":"Desk mat","quantity":3,"unit_price_minor":2500,"discount_bps":1000,"tax_bps":500}
      ]}
    }
  }]
}
JSON
```

依回傳的工作流 ID 查 `GET /workflows/{id}`。此例 3 件商品共 7500 美分，折扣 750 美分，折後 6750 美分，5% 稅額四捨五入為 338 美分，合計 **7088 美分**。使用相同 idempotency key 重送同一筆請求可取得同一個工作流；獨立的新操作請使用新的 key。

**MCP client。** 將公司的 Agentic requester credential 與 `AGENT_URL` 配置於 client 的受保護環境。以安裝 Agentic 的 Python 啟動 `-m agentic.mcp_server --business`。呼叫 `list_my_tools` 取得已授權的連線與 input schema，再以 `submit_tool_workflow` 提交連線、工具、arguments 及這筆業務操作專用的 `idempotency_key`，最後以 `get_workflow_status` 查詢非同步結果。需核准的寫入一樣由獨立 approver 審查。[MCP client 配置範例](../README.md#mcp-clients)

例如在 MCP client 呼叫 `submit_tool_workflow`：

```json
{
  "connection_id": "acme-office",
  "tool": "compare_document_versions",
  "arguments": {"previous": "Ship Monday.\n", "revised": "Ship Friday.\n"},
  "idempotency_key": "shipping-note-review-v1"
}
```

**入庫與審批。** 在 UI 選 `warehouse_record_movement`，填入下列 arguments，以 requester 送出後，將回傳的 **Workflow ID** 交給核准者。核准者用自己的憑證開啟 **Inspect a workflow**，填入 ID 並按 **Refresh status**，核對工具名稱、儲位、SKU 和數量。在 **Approval step ID** 選取或輸入顯示為待核准的步驟（Dashboard 送出的單一工具為 `execute`），再按 **Approve step** 或 **Reject step**。執行完成後用 `warehouse_stock_balance` 查相同 SKU／儲位；若原庫存為 0，結存應為 10。

```json
{"sku":"PAPER-A4","location":"MAIN","movement":"receipt","quantity":10}
```

同一工作流步驟重試時，帳本會在同一交易內依 operation ID 核對輸入並回傳原結果。對同一張收貨憑證另開一個全新工作流，構成另一筆異動；業務方應為同一邏輯提交重用 idempotency key。Agentic 會傳遞租戶設定與操作識別所需的上下文，使用者填寫業務欄位即可。

## 公司內部知識庫

將現有的 RAGs MCP server 註冊為另一個受管 target，每個租戶各用一把專屬 `mcp_reader` 憑證。讓管理員在獨立的知識庫連線開啟 `list_knowledge_documents` 與 `search_knowledge`，然後將連線與這兩個工具授權給需要的 requester。[知識庫 target 設定範例](MCP_MANAGEMENT.md#the-companion-rags-stdio-server) · [RAGs 權限與操作指南](https://github.com/MasterLKH180cm/RAGs/blob/master/docs/MCP_MANAGEMENT.md)

例如要依公司政策處理請購，使用者先在 UI 選知識庫的 `search_knowledge`，輸入以下 arguments，保留找到的文件引用及原文。承辦人依原文確認簽核角色，再將角色與已取得的決議帶入 `approval_readiness`。若需要建立正式請購，改選已授權的 `erp_create_purchase_request` 並送審。引用可追溯到 RAGs 文件，請購進度則儲存在選定的營運帳本。

```json
{"question":"購買辦公設備需要哪個部門核准？","mode":"sparse","top_k":3,"generate":false}
```
