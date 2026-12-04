# Agentic System 技術規格清單

本清單盤點 **`agentic-system-platform 0.5.0`** 的實作，更新日期為
**2026-12-04**。模型名稱與版本代表程式目前提供的預設值或部署配方，
不代表供應商最新產品或模型品質推薦。每節連結到實作與操作文件；
歷史測試與模型測量保留各自的來源版本及範圍。

Agentic System 是工作流的執行服務，RAGs 是獨立的知識服務。前者負責
規劃、工具、狀態與審批；後者負責文件、embedding、tokenizer、檢索與來源證據。
完整的知識服務清單見
[RAGs 技術規格](https://github.com/MasterLKH180cm/RAGs/blob/master/docs/TECHNICAL_INVENTORY.md)。

## 導覽

- [平台與服務邊界](#平台與服務邊界)
- [模型與生成](#模型與生成)
- [Embedding 與 tokenizer](#embedding-與-tokenizer)
- [MCP 與 tool calling](#mcp-與-tool-calling)
- [工作流與持久化執行](#工作流與持久化執行)
- [記憶與證據](#記憶與證據)
- [認證、權限與審批](#認證權限與審批)
- [介面、事件與觀測](#介面事件與觀測)
- [執行限制](#執行限制)
- [部署與選用套件](#部署與選用套件)
- [驗證與品質邊界](#驗證與品質邊界)

## 平台與服務邊界

| 項目 | 已實作規格 | 原始碼／說明 |
| --- | --- | --- |
| 套件與語言 | `agentic-system-platform 0.5.0`；Python ≥3.11；開發環境指定 Python 3.12 | [pyproject.toml](../pyproject.toml)、[.python-version](../.python-version) |
| Web／資料契約 | FastAPI、Uvicorn、Pydantic 2、HTTPX；JSON Schema 使用 `jsonschema`；JWT 使用 PyJWT | [依賴宣告](../pyproject.toml)、[API](../agentic/api.py)、[schemas](../agentic/schemas.py) |
| 建置與依賴 | Hatchling、`uv.lock`；開發及 CI 使用 locked dependency workflow | [uv.lock](../uv.lock)、[環境指南](UV_WORKFLOW_REVIEW.md) |
| API 與 worker | API 驗證並持久化提交；獨立 worker claim、執行、checkpoint 與完成步驟 | [api.py](../agentic/api.py)、[worker.py](../agentic/worker.py) |
| 知識服務 | 固定 RAG endpoint；每個 tenant 使用不同的 RAG credential；Agentic 不保存 RAG 向量索引 | [config.py](../agentic/config.py)、[tools.py](../agentic/tools.py) |
| 預設 Compose | PostgreSQL 17／pgvector 0.8.7、Agent API、worker、RAGs 共四個服務；兩個應用使用分開的資料庫與非 superuser 角色 | [compose.yaml](../compose.yaml)、[架構](ARCHITECTURE.md) |
| 本機開發 | 未指定 PostgreSQL DSN 時可明確使用 SQLite；已選 PostgreSQL 發生連線錯誤不會切換 SQLite | [設定解析](../agentic/config.py)、[store](../agentic/store.py) |

## 模型與生成

### Provider 與模型選擇

| 選項 | 實際行為 | 預設／配方模型 | 條件與邊界 |
| --- | --- | --- | --- |
| `offline` | 確定性的算術或檢索計畫；擷取式 synthesis | 無外部生成模型 | 預設；可執行未配置付費模型的本機工作流 |
| `openai` | OpenAI-compatible `POST /chat/completions` | `gpt-4.1-mini` | 可配置 model ID、base URL 與 credential；相容端點需遵守回應契約 |
| `anthropic` | Anthropic `POST /messages` | `claude-sonnet-4-5` | 獨立 adapter；驗證文字／reasoning blocks 與結束原因 |
| `inkling` | Hosted Tinker 的 OpenAI-compatible preset | `thinkingmachines/Inkling-2-Mini` | 使用 `TINKER_API_KEY`；preset 的 reasoning effort 為 `high` |
| `routed` | `/capabilities` 的有效 provider 名稱 | 由明確 routes 決定 | 當預設 `offline` 搭配 `AGENT_MODEL_ROUTES_JSON` 時產生；不能直接設為 `AGENT_MODEL_PROVIDER` |
| Route preset `inkling-local` | 獨立執行的本機 OpenAI-compatible 模型伺服器 | `thinkingmachines/Inkling-2-Mini` | 預設 endpoint `http://127.0.0.1:8080/v1`；部署模型伺服器仍需另外完成 |
| LiteLLM overlay | 外部 generation proxy；應用保留自己的權限與計費檢查 | `gateway/inkling-2-mini-iq4nl-v1`；另有 `gateway/qwen3-1.7b-q8_0-v1` 配方 | 鎖定 LiteLLM 1.110.2；不是額外 native adapter，也不自動證明所有上游模型可用 |

實作來源：[provider 與 route 設定](../agentic/config.py)、
[傳輸及回應驗證](../agentic/model.py)、[LiteLLM 部署](LITELLM.md)、
[proxy 版本鎖定](../deploy/litellm/runtime.json)、[Qwen 配方](../compose.qwen.yaml)。
實際 `ModelRoute.provider` 只有 **`openai`、`anthropic` 兩種 adapter**。

### 路由、結構化輸出與預算

| 能力 | 契約 |
| --- | --- |
| 路由設定 | `AGENT_MODEL_ROUTES_JSON` 接受 1–8 條有序 routes；用途為 `planning`、`synthesis`、`evaluation`；每條設定模型、endpoint、credential 環境變數、價格及能力 |
| Fallback | 只在 transport failure、HTTP 429 或 5xx 時往下一條 route；認證錯誤、無效 JSON、截斷輸出與內容驗證錯誤不觸發 fallback |
| 評估用途 | route schema 保留 `evaluation` 用途；目前內建 evidence/arithmetic evaluator 是程式驗證，未使用 LLM judge |
| 輸出參數 | OpenAI-compatible 預設 `max_completion_tokens`，可明確改為 `max_tokens`；`inkling-local` preset 使用 `max_tokens`；Anthropic 使用 `max_tokens` |
| Reasoning | OpenAI-compatible route 可明確配置支援的 effort 名稱或 0–0.99 的有限數值；供應商是否接受該值仍取決於所選模型 |
| JSON Schema | OpenAI-compatible route 可宣告 `supports_json_schema: true`；傳送 `response_format` 並在本機再驗證；使用該能力時所有候選 routes 必須明確支援 |
| Schema 邊界 | 限制 schema 大小、節點、深度與展開量；只接受受限的本地 reference；不下載外部 schema |
| 文字回應 | 驗證 outer JSON、choices/content blocks、正常結束與 usage；拒絕截斷、重複 JSON key、非有限數值、意外 tool/function calls |
| Token 預算 | 發送前保留 system、完整 JSON prompt/schema、UTF-8 bytes 與 framing、輸出額度；使用保守估算，不宣稱模型 tokenizer 精準計數 |
| Usage 結算 | 有效 provider usage 取代保留額度；遺失、錯誤、timeout 或取消時保留保守費用；Anthropic cache input counters 納入輸入計數 |
| 金額預算 | route 需明確提供 input/output 單價；設定金額上限而缺價格時拒絕保留；未知成本不當成零成本 |
| 成本範圍 | Agentic 的 model budget 覆蓋自己的 planning／synthesis；RAGs 及其他外部服務費用是獨立邊界 |
| 本機免認證 | `auth_mode: none` 只允許 OpenAI-compatible literal loopback IP endpoint；禁止同時配置 API key 或 `api_key_env`，不讀取 ambient provider credentials |
| HTTP 安全與期限 | 固定 operator endpoint、禁止 redirect、停用 ambient proxy／CA；可明確指定經驗證的 CA bundle；同一 elapsed deadline 覆蓋所有 routes 與 response body |

來源：[ModelRoute](../agentic/config.py)、[ModelGateway](../agentic/model.py)、
[usage reservation](../agentic/store.py)、[planner](../agentic/planner.py)、
[runtime evaluator](../agentic/runtime.py)、[provider 修正記錄](PROVIDER_APPROVAL_REVIEW.md)。

## Embedding 與 tokenizer

Embedding 與 tokenizer 由 **RAGs** 配置。Agent API／worker 沒有另一份
embedding catalog，也不會把 RAG 的 tokenizer 設定當成自身預算計數器。

| RAGs 能力 | 數量與內容 | 操作入口 |
| --- | --- | --- |
| Embedding providers | 6 種：`local`、`fastembed`、`sentence_transformers`、`openai`、`ollama`、`router` | [完整技術清單](https://github.com/MasterLKH180cm/RAGs/blob/master/docs/TECHNICAL_INVENTORY.md) |
| Embedding presets | 22 項，包含 offline hash、gateway alias，以及 BGE、E5、MiniLM、MPNet、Jina、Nomic、Qwen3、OpenAI、Ollama 等選項；並非 22 個不同的訓練模型 | `rags models list`、`rags models show PRESET` |
| Tokenizer backends | 5 種：`unicode`、`utf8_bytes`、`tiktoken`、`huggingface`、`sentencepiece` | `rags tokenizers list` |
| Tokenizer choices | 8 項：Unicode、UTF-8 bytes、4 個 tiktoken encodings、本機 Hugging Face tokenizer JSON、本機 SentencePiece model | `rags configure` 的互動選單或參數模式 |
| 各自設定用途 | 文件 chunking、generation context packing、自訂 embedding 完整輸入預算分別配置 | [模型選擇指南](https://github.com/MasterLKH180cm/RAGs/blob/master/docs/MODEL_SELECTION.md) |
| 友善選擇介面 | CLI 可列出、搜尋條件、檢視 preset、互動選擇與自訂 model ID；RAG Admin 提供選擇及指令預覽 | Admin 不直接改動伺服器 runtime 設定 |
| 全堆疊傳遞 | Compose 只把 embedding model/revision/dimensions/prefixes/input types/auth/window 與 tokenizer 設定送入 RAG service | [本專案配置步驟](../README.md#choose-an-embedding-model-and-tokenizer)、[compose.yaml](../compose.yaml) |

選用 trained encoders 需安裝對應 RAG extras 並準備模型；列出 catalog
不代表已下載或測試每一個模型。更換 embedding identity 或 tokenizer 需依
RAG 文件進行 restart／reindex；不能混用不同向量空間。CLI 產生的 model overlay
供 RAG CLI loader 使用；全堆疊的 Docker Compose 請依上方配置步驟轉入自己的
Compose 設定，勿直接假設兩者的 env parser 相同。

## MCP 與 tool calling

### MCP server

本專案提供 **stdio MCP bridge**，名稱 `agentic-workflows`，執行入口為
`python -m agentic.mcp_server`。它使用既有 Agent API credential 呼叫 HTTP API；
API 與 worker 仍需獨立運行。可用工具數量會依能力／feature permissions 縮減。

| MCP 工具 | 呼叫範圍 | 限制 |
| --- | --- | --- |
| `start_research_workflow(goal)` | `POST /workflows`，提交目標 | 只接受 goal；進階 steps／policy／idempotency 等參數走 REST；不核准 side effects |
| `get_workflow_status(workflow_id)` | `GET /workflows/{id}` | 只讀 workflow、結果與 citations |
| `get_workflow_events(workflow_id)` | `GET /workflows/{id}/events` | 讀取持久化事件；不是事件訂閱工具 |
| `list_my_tools()` | 選用 `--business`，讀取 `GET /mcp/bindings` | 僅回傳目前身分獲准的連線、工具、schema 及審批需求 |
| `submit_tool_workflow(connection_id, tool, arguments, idempotency_key)` | 選用 `--business`，向 `POST /workflows` 提交單步工作流 | 使用既有 `mcp.call`、工作流去重、獨立審批與執行前後的即時權限檢查 |

Bridge 在啟動時及每次呼叫時檢查 remote capabilities。此 inbound server 仍只提供
stdio，不提供 HTTP／SSE MCP server transport。Outbound client 另由以下管理層處理。
來源：[mcp_server.py](../agentic/mcp_server.py)、[MCP 使用方式](../README.md#mcp-clients)。

### 企業業務工具

`python -m agentic.business_mcp catalog` 列出工具名稱、用途與 JSON arguments 範例。
`serve` 啟動 stdio 服務，`target --tenant <tenant>` 產生 API／worker 的核准設定。
使用者可在 Dashboard 的 **Call an authorized MCP tool** 中選取獲准的工具，直接檢視
schema、調整範例並提交工作流。核准者可從工作流狀態取得待核准步驟 ID，新的核准或駁回事件會記錄核准者身分。[工具清單與操作](BUSINESS_TOOLS.md) · [測試矩陣與壓測數據](BUSINESS_ACCEPTANCE.md)

| 範圍 | 數量與使用契約 |
| --- | --- |
| 日常辦公、文書、行政、人資、軟體、法務、客服 | 10 個無狀態工具，依來件中的時間、文字、條款與測試證據產生可檢查的結果；[實作](../agentic/business_office.py) |
| 會計、採購、倉儲、物流、ERP、銷售 | 9 個無狀態工具，涵蓋發票、借貸平衡、帳齡、採購三方核對、報價、補貨、分配、BOM、業務預測；[實作](../agentic/business_operations.py) |
| 倉儲／ERP 營運帳本 | 選用的 5 個 SQLite 工具中，2 個可查詢、3 個寫入須獨立核准；租戶由操作員綁定，同一工作流步驟的重試以 operation ID 去重；[實作](../agentic/business_journal.py) |
| 公司知識庫 | 使用 RAGs 既有 `search_knowledge`、`list_knowledge_documents`，每個租戶的專用 `mcp_reader` 憑證限定存取來源；[註冊說明](MCP_MANAGEMENT.md#the-companion-rags-stdio-server) |

### 外部 MCP 連線管理

Agentic 負責 MCP 連線、工具授權與執行；RAGs 保留知識服務分工，可作為已核准的
stdio MCP source。Operator 以 `AGENT_MCP_TARGETS_JSON` 設定固定 endpoint／command、
credential environment references、允許 tenants，以及逐工具的 read-only／idempotent
契約。Tenant 管理員只能選擇已核准 target，不能從 UI／HTTP 安裝任意執行程式或 URL。

| 能力 | 實作與邊界 |
| --- | --- |
| Transport | Stdio 與 Streamable HTTP client；短生命週期 session；遠端 HTTPS 驗證、禁止 redirect／ambient proxy；HTTP 僅限 development/test literal loopback |
| Management API／UI | 連線新增、編輯、停用、刪除、測試與 discovery、工具權限、原子 config import／export、metadata audit |
| 權限 | `mcp:read`、`mcp:manage`、`mcp:use`；明確 `mcp_admin` 角色，不自帶 requester／approver 權限；connection 與 tool subject allowlists 取交集 |
| 預設 | 新連線及工具 grant 預設停用；空 subject list 拒絕全部；`*` 仍限同 tenant 且具有 `mcp:use` |
| Tool policy | read-only／idempotency 由 operator attestation 決定；MCP annotations 不授權；非冪等工具不可啟用；effectful tool 強制獨立 approval |
| Hot reload | DB connection／grant／catalog 更新即用新 revision；API／worker 每次呼叫重查；舊 queued／resumed call 拒絕；已送出效果無法撤回，舊 response 不採納 |
| Restart | Target endpoint／executable、credential environment、角色與 feature bootstrap 設定需 API／worker 一起重啟；upstream identity／scope／service contract 改變須增加 target `config_version` 或換 ID |
| Revision | 寫入以 `expected_revision` 做交易內比較；衝突回 409；刪除留下 tombstone；discovery 清空 grants，換 target 同時清空 catalog |
| Schema 驗證 | 128 筆 process-local LRU，只重用完整 canonical schema 的合約檢查；每個 arguments／result 仍驗證。只接受 canonical `#/$defs/…` 參照，runtime registry 不載入外部資源 |
| 快取與權限 | 不快取 tenant／subject／connection grants、credentials 或 payload；每次 snapshot 內才共用 target fingerprint，呼叫前後的 live revision／grant 重查不變 |
| Config | `/mcp/import` 原子套用指定 entries，未列出者保留；`/mcp/export` 不含 credentials／target executable config；不以啟動匯入覆蓋 UI |
| 上限 | 32 targets、32 active tenant connections、64 discovered tools／8 pages、每 run 32 authorized bindings；schema 8 KiB、arguments 16 KiB、result 64 KiB；操作 timeout 0.1–60 秒 |

來源：[管理核心](../agentic/mcp_management.py)、[API](../agentic/mcp_api.py)、
[持久層](../agentic/store.py)、[完整使用指南](MCP_MANAGEMENT.md)、[規格](MCP_MANAGEMENT_SPEC.md)。

### 模型規劃與工具執行

Agentic 的路徑是 **模型產生 JSON plan → schema／權限驗證 → 持久化 DAG →
worker 執行 typed tool**。文字 adapter 明確拒絕 OpenAI `tool_calls`／
`function_call`；這個 execution plane 未提供原生 function-call response loop。
RAGs 的 native Agent 另有 OpenAI-compatible function calling，規格見
[RAGs 清單](https://github.com/MasterLKH180cm/RAGs/blob/master/docs/TECHNICAL_INVENTORY.md)。

| 公開工具 | 功能 | 權限／效果邊界 |
| --- | --- | --- |
| `rag.search` | 呼叫固定 RAG endpoint 的文件 `/query`；`generate: false`；保留 typed admission／refusal | 每個 tenant 的 RAG key；不搜尋獨立 Collections API；question、mode、top-k、structured filter 受 schema 限制 |
| `model.summarize` | 彙整 dependency evidence；offline 時擷取，online 時使用 synthesis route | 沒有可用證據時直接拒答，不發出 model reservation |
| `math.calculate` | 有界 AST 算術，支援 `+ - * / % **` 與括號 | 不執行任意 Python；限制長度、深度、冪與結果 |
| `data.merge` | 合併依賴結果 | 保留 evidence／refusal 語意，不能藉合併把拒絕來源重新認定為可信 |
| `memory.search` | tenant／namespace 內的 lexical recall | 受 namespace 與 feature policy 限制；不是向量 memory |
| `artifact.publish` | 將依賴結果保存為 content-addressed JSON artifact | 必須取得獨立 approver 核准；寫入指定 local／S3 store，不等於公開發文或外部傳訊 |
| `mcp.call` | 以 connection ID、remote tool 與 JSON arguments 呼叫已授權外部工具 | 保存並重驗 revision／target fingerprint／JSON schema／subject grants；effect 強制 approval；remote data 不可偽裝可信 RAG outcome |

另有 **2 個內部步驟**：`agent.run`、`workflow.plan`。HTTP 使用者不能直接提交，
workflow definitions 不能巢狀插入；它們也不出現在公開 tool listing。
所有工具參數在 submission、planning 與 execution 再驗證，未知欄位被拒絕。
註冊 Python handler 是受信任程式碼的行為，不能透過 registry metadata 安裝程式。
外部 MCP 工具使用固定 `mcp.call` dispatcher，不把 remote schema 當作新 Python code。
來源：[tools.py](../agentic/tools.py)、[schemas.py](../agentic/schemas.py)、
[planner.py](../agentic/planner.py)。

## 工作流與持久化執行

| 項目 | 已實作契約 |
| --- | --- |
| 執行模式 | `dag` 與 `agent_loop`；預設為 DAG |
| DAG | 明確 steps、tool args、dependencies；拒絕重複 ID、未知依賴與 cycles；ready steps 可依 worker concurrency 平行執行 |
| Agent loop | 有界 plan → execute → evaluate → replan；保存 round、plan、cursor、observations、evaluation 與 final result；loop 內 substeps 依序執行 |
| 定義版本 | agents／workflows／policies 的 immutable versions；run 保存解析後的 definition 與 policy snapshot，後續註冊不修改既有 run |
| 權限交集 | operator limits、policy、agent、namespace／identity 與 feature snapshot 只能收窄權限；worker 再與目前 operator features 取交集 |
| Idempotency | 相同 key 與 payload 返回原 run；相同 key、不同內容返回 HTTP 409 |
| Claim／lease | 保存 lease token、到期時間、attempt 與絕對 deadline；heartbeat 續租；checkpoint／完成／失敗須持有有效 fencing token |
| Retry／recovery | exception retries 與 expired lease 都消耗 attempt budget；重領步驟不重設絕對 deadline |
| Cancellation | 取消後不允許新 claim 或過期 worker 的後續 commit；偵測到失去 lease 時取消本機 coroutine；已發出的外部請求可能已發生 |
| PostgreSQL | bounded connection pool、repeatable-read snapshots、tenant/run locks、`FOR UPDATE SKIP LOCKED`；legacy advisory-lock bridge 保留混用版本協調 |
| SQLite | transactional single-writer claim；適用共用本機 volume 的開發程序 |
| 投遞保證 | **At least once**；工具回應與 checkpoint 之間崩潰可能重複呼叫，外部效果必須冪等；不是 exactly once 或 deterministic history replay |

來源：[控制平面](../agentic/control.py)、[store](../agentic/store.py)、
[PostgreSQL adapter](../agentic/postgres.py)、[worker](../agentic/worker.py)、
[runtime](../agentic/runtime.py)、[非同步 persistence](../agentic/async_io.py)、
[架構與 recovery 詳解](ARCHITECTURE.md)。

## 記憶與證據

| 項目 | 規格與限制 | 來源 |
| --- | --- | --- |
| Memory | tenant＋namespace 隔離、CRUD、可選 TTL、metadata 與 source-run provenance；詞彙重疊排名，最多回傳 10 筆 | [memory.py](../agentic/memory.py)、[schemas.py](../agentic/schemas.py) |
| RAG admission | `compatibility` 或 `calibrated_required`；required 模式保存允許 profile IDs、驗證 calibrated decision／score／threshold；malformed typed response 不退回 legacy | [admission.py](../agentic/admission.py)、[control.py](../agentic/control.py) |
| Refusal 傳遞 | 無可用證據保持 typed refusal；被拒絕來源在 merge、synthesis、checkpoint／resume 中持續隔離 | [evidence.py](../agentic/evidence.py)、[runtime.py](../agentic/runtime.py) |
| Structured evidence | 驗證 aggregate 與來源 dataset scope；合法的數值零不當成缺值 | [admission.py](../agentic/admission.py) |
| Evidence packing | 以完整 JSON objects 打包；保留 system/schema 與輸出額度，不切斷 JSON 逃逸序列以塞入預算 | [planner.py](../agentic/planner.py)、[evidence.py](../agentic/evidence.py) |
| Synthesis | 驗證有限的 outcome、answer／text、cited IDs、refusal reason；來源 ID 必須在已授權集合內 | [tools.py](../agentic/tools.py)、[evidence.py](../agentic/evidence.py) |
| Evaluator | 檢查 source identity、citation、詞彙／數字支持；算術路徑重新計算 expression；仍是有界 heuristic，不能證明普遍語意正確 | [runtime.py](../agentic/runtime.py) |

詳見 [證據與拒答](../README.md#evidence-decisions-and-refusal)。Memory 不自動具備
embedding、長文知識 ingestion 或來源事實驗證；這些能力不能由名稱推論。

## 認證、權限與審批

| 能力 | 契約 |
| --- | --- |
| API keys | bearer credential 映射 tenant；requester 與 approver 使用互斥 credential；production key 長度至少 24 characters |
| JWT／JWKS | 驗證簽章、issuer、audience、`exp`、`iat`、`sub`；tenant 必須已配置；支援明確 allowlist 中的 RS256／384／512、ES256／384，預設 RS256 |
| Roles | `reader`、`requester`、`approver`、`mcp_admin`；同一 principal 不可同時持有 requester／approver；scope 只會縮小角色權限；MCP admin 不自帶 workflow 權限 |
| Namespace | identity attributes、policy 與 run snapshot 限制 memory namespaces；使用者不能藉 payload 改 tenant 或 provider endpoint |
| Approval | `approved` 與 step approval requirement 只接受實際 boolean；API／store 雙重驗證，核准者 subject 與 requester 分離 |
| Rate limit | 預設每分鐘 600 requests；SQLite atomic fixed window，或選用 Redis；多程序使用共同 limiter store |
| Signed hook | HMAC-SHA256 簽章 `timestamp.raw_body`；5 分鐘 timestamp window、持久化 replay receipt、logical idempotency |
| Provider secrets | 環境變數或同名 `_FILE` 二擇一；路由驗證先於 credential loading；選用本機免認證不帶 ambient key |
| 記錄 | events、usage、telemetry 限制欄位並避免 provider secrets／原始模型內容進入觀測資訊；不宣稱 tamper-evident audit ledger |

來源：[auth.py](../agentic/auth.py)、[config.py](../agentic/config.py)、
[approval API](../agentic/api.py)、[store](../agentic/store.py)、
[hooks](../agentic/interfaces.py)、[事件與狀態](../agentic/store.py)、
[provider／approval review](PROVIDER_APPROVAL_REVIEW.md)。

## 介面、事件與觀測

| 介面／能力 | 目前行為 |
| --- | --- |
| REST／API docs | 提交、檢視、取消、審批 workflows；definitions registry、memory、usage、artifacts、MCP connection registry 與 capabilities；OpenAPI docs 可由 operator 停用 |
| Web UI | 工作流提交／狀態／事件／審批及 MCP 連線／工具 grant 管理、config import／export；credentials 與 tenant data 只留頁面記憶體；切換身分清除資料並拒收舊回應 |
| SSE | 持久化 workflow event IDs；支援 `Last-Event-ID` 或 `after` reconnect；連線最多 60 秒，重新驗證 credential；不提供 LLM token streaming |
| MCP | Inbound 基本 3 個 stdio bridge tools 與 `--business` 選用 2 個；outbound stdio／Streamable HTTP 限核准 targets／tenant grants；兩方向使用獨立 feature permissions |
| Webhooks | 已配置 tenant 的簽章提交入口；非通用 outbound notification system |
| OTLP | 選用 OpenTelemetry SDK 的 HTTP traces／metrics exporter；需 telemetry extra、endpoint 與 `AGENT_TELEMETRY_ENABLED=1` |
| Telemetry data | allowlisted attributes；run／step ID 留在 traces，不放進 metrics 高基數 labels；記錄 operations、duration 與狀態 |
| Durable events／usage | 可由 REST、UI、SSE、MCP 檢視執行結果；不等於完整外部服務帳單或不可竄改稽核 |

來源：[interfaces.py](../agentic/interfaces.py)、[api.py](../agentic/api.py)、
[UI](../agentic/static/index.html)、[telemetry.py](../agentic/telemetry.py)。

共有 **19 個 feature permissions**：`dag`、`agent_loop`、`ui`、`api_docs`、`sse`、
`webhooks`、`mcp`、`mcp_client`、`registry`、`memory`、`artifacts`、`approvals`、`rag_search`、
`synthesis`、`math`、`merge`、`model_generation`、`model_fallback`、`telemetry`。
宣告預設為 true，profile 可以關閉；permission enabled 仍需安裝依賴、配置 provider
與通過授權。關閉 approvals 不會授權 artifact effect；telemetry permission 為 true
也不代表 exporter 已啟用。來源：[features.py](../agentic/features.py)。

## 執行限制

以下是目前程式的預設／hard bounds；run／policy 設定只能在 operator 上限內收窄。
秒數均為 seconds，bytes 與 characters 分別標示。

| 項目 | 預設 | 允許上限／範圍 | 來源 |
| --- | --- | --- | --- |
| Worker 並行 | 4 | 1–16 | [config](../agentic/config.py) |
| 全服務非終態 runs | 1,000 | 與每租戶上限一同在提交交易內檢查。相同冪等鍵可取回原工作 | [排隊與容量](QUEUE_OPERATIONS.md) |
| 派工 | 每類輪流服務租戶，預設偏好 1 個互動槽 | 有批次等候時，連續 3 次互動派工後給批次一輪。執行中的步驟保留其租約 | [排程規格](QUEUE_SCHEDULER_SPEC.md) |
| 每 tenant 非終態 runs | 100 | 1–10,000；包含 queued、running、waiting approval | [config](../agentic/config.py)、[store](../agentic/store.py) |
| 明確 DAG | 未提供時由 planner 產生 | 24 steps；每 step 16 dependencies | [schemas](../agentic/schemas.py) |
| Model-generated plan | 依目標產生 | 1–8 steps | [planner](../agentic/planner.py) |
| Agent rounds | 3 | 1–5 | [schemas](../agentic/schemas.py) |
| Attempts | 3 | 1–10 | [config](../agentic/config.py) |
| Lease | 180 s | 0.1–3,600 s | [config](../agentic/config.py) |
| Heartbeat | `min(30, lease / 4)` s | 大於 0 且小於 lease / 3 | [config](../agentic/config.py) |
| Step deadline | 300 s | 0.1–3,600 s；重試不重設 | [config](../agentic/config.py)、[store](../agentic/store.py) |
| Model call deadline | 90 s | 0.1–360 s，涵蓋所有 fallback routes | [config](../agentic/config.py)、[model](../agentic/model.py) |
| RAG call deadline | 180 s | 1–360 s | [config](../agentic/config.py) |
| Run model budget | 12,000 | 1–200,000 accounting token units | [config](../agentic/config.py)、[schemas](../agentic/schemas.py) |
| 每次 model output | 1,000 tokens | 1–8,000 | [config](../agentic/config.py) |
| Run 金額上限 | 未設定 | 設定時大於 0 且 ≤1,000 USD；需 route pricing | [schemas](../agentic/schemas.py)、[store](../agentic/store.py) |
| Workflow goal | 必填 | 3–2,000 characters | [schemas](../agentic/schemas.py) |
| Memory | TTL 可省略 | content 16,000 characters；serialized metadata 4,000 characters；TTL ≤31,536,000 s | [schemas](../agentic/schemas.py) |
| Memory query | limit 5 | query ≤2,000 characters；limit 1–10 | [memory](../agentic/memory.py) |
| Artifact | local store | JSON body ≤100,000 bytes；SHA-256 content identity | [storage](../agentic/storage_adapters.py) |
| HTTP request body | 512,000 bytes | 接收 deadline 30 s | [API middleware](../agentic/api.py)、[body limits](../agentic/limits.py) |
| Hook body | — | 128,000 bytes；另受 HTTP receive deadline 約束 | [interfaces](../agentic/interfaces.py) |
| Model transport | — | request／response 各 ≤1,000,000 bytes；text response ≤32,000 characters | [model](../agentic/model.py) |
| PostgreSQL pool | 4 connections | checkout timeout 5 s；max waiting 32；pool size 0 可選直接連線 | [pgpool](../agentic/pgpool.py) |
| Rate limit | 600／minute | 1–100,000／minute | [auth](../agentic/auth.py) |

## 部署與選用套件

| 選用項目 | 安裝／啟用條件 | 邊界 |
| --- | --- | --- |
| `mcp` extra | `mcp>=1.19,<2` | stdio bridge 需可達的 Agent API |
| `postgres` extra | Psycopg 3／pool；明確 PostgreSQL DSN | Agent schema 不保存 RAG vectors；不自動匯入舊 SQLite 歷史 |
| `storage` extra | boto3＋Redis；各自 endpoint／credentials／設定 | S3 保存 artifact；Redis 只作 rate limiting，不是工作排程 queue |
| `telemetry` extra | OpenTelemetry API／SDK／OTLP HTTP exporter | exporter opt-in；不自動宣稱所有第三方呼叫都被 instrumentation |
| `dev` extra | pytest、pytest-cov、pytest-asyncio、Ruff、PyYAML | 依 `uv.lock` 安裝並使用現有測試 gate |
| `e2e` extra | Playwright 1.62.0 與瀏覽器 runtime | 驗證實際 UI；不代表一般工具可任意操作瀏覽器 |
| LiteLLM | 獨立 Compose overlay／process、資料庫、TLS、service keys | 預設關閉 proxy retries、fallback、cache；應用 gateway 與 proxy 是不同元件 |
| 自架模型 | Inkling／Qwen 的獨立 llama.cpp 配方與固定模型 artifact | 硬體、權重與模型 readiness 需另行準備；不是安裝 Python package 就有本機 LLM |

來源：[依賴宣告](../pyproject.toml)、[部署指南](../README.md#deployment-configuration)、
[Compose](../compose.yaml)、[LiteLLM](LITELLM.md)、
[Inkling](SELF_HOSTED_INKLING_SPEC.md)、[Qwen](QWEN_GATEWAY_SPEC.md)。

## 驗證與品質邊界

本清單是 source inventory，沒有新增模型推論或重算過往品質分數。
當前變更的測試、審查與合併狀態應以對應 PR／CI 的**精確 commit**為準。

| 驗證類型 | 已有證據／gate | 能證明的範圍 |
| --- | --- | --- |
| Core regression | unit／integration／PostgreSQL tests；production coverage floors 85% lines、75% branches，且 selected tests 不得 skip | typed contracts、tenant isolation、durability、approvals、provider behavior；不是通用模型品質 |
| 2026-12-02 完整回歸與最佳化 | [本機測試與量測](OPTIMIZATION_20261202.md)、[完整 cold／warm benchmark](mcp-validation-optimization-20261202.json)；CI 逐次重跑並保存 artifacts | schema 合約快取、mutation／concurrency／eviction、當前權限與兩服務 MCP；CPU microbenchmark 不代表端到端加速 |
| Provider／approval 修正 | [review report](PROVIDER_APPROVAL_REVIEW.md) 與 [原始驗證記錄](testing-results-provider-approval.json) | 報告自身的 source snapshot；1,028 distinct pytest cases、兩服務 HTTP／worker／stdio MCP lifecycle 等歷史結果 |
| 實際服務驗證 | [e2e_v02](../tests/e2e_v02.py)、[e2e_v03](../tests/e2e_v03.py)、[Compose smoke](../scripts/check_compose.py)、[CI](../.github/workflows/ci.yml) | API → worker → RAG → persistence → result 的完整路徑；Compose smoke 會寫入測試資料及重啟服務 |
| Qwen generation，2026-11-23 | RAG generation 與 3 個 Agentic workflows 通過；raw benchmark 192 requests 中 160 通過、32 失敗 | 固定模型／runtime／資料的真實執行；raw contract gate 仍失敗，未允許 speedup 比較 |
| Qwen native admission，2026-11-23 | 21/21 correctness checks；**7/11 quality gates 通過，4 項失敗**；promotion failed | 保留校準門檻與拒答失敗；profile 維持預設關閉，不因 workflow tests 通過而升級品質結論 |

Qwen 測量詳見 [完整結果與來源](QWEN_RESULTS_20261123.md)。Inkling 部署配方與
readiness 檢查不能替代實際推論證據。專案目前也未宣稱通用任意程式 sandbox、
任意 URL／程式碼的 MCP client hub、互動式 MCP OAuth consent、向量 memory、LLM token streaming、external task queue、
priority scheduler、autoscaler、exactly-once 外部效果、可證明語意真實的 evaluator，
或 production throughput／HA／SLA。

維護本清單時，先修改 [規格](TECHNICAL_INVENTORY_SPEC.md)，核對相關實作，
再更新變更 PR 的驗證結果；不要把舊報告的通過數套用到不同 source revision。


### 研究環境相容性

Agentic 的 worker、HTTP 和 MCP 接收 RAGs 的來源、引用與證據判定。模型權重、embedding、tokenizer、證據評分門檻，以及各研究套件的獨立環境由 RAGs 維護。RAGs 對六份鎖檔做套件公告比對；兩專案透過固定 Git commit 的 CI 驗證工作流。[RAGs 研究版本與驗收](https://github.com/MasterLKH180cm/RAGs/blob/master/docs/RESEARCH_REMEDIATION_RESULTS.md) · [跨服務測試](BUSINESS_ACCEPTANCE.md)
