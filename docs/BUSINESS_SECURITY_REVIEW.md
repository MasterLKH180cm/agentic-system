# 企業 MCP 資安審查紀錄

2026-12-04，以倉管員、請購人、審批人及租戶管理員的可見權限檢查 Agentic 執行面。起始版本為 `1b1de7b`，搭配 RAGs `cafc2da`。方法包括靜態追蹤、正常角色操作、設定驗證、合成資料回歸及鎖檔公告比對。執行範圍為測試環境，正式部署的網路、主機權限和備份需由其維運團隊查核。

## 本輪發現與處理

| 發現 | 影響及已實作修復 | 回歸驗證 |
| --- | --- | --- |
| 受管 MCP bridge 接受遠端明文 HTTP | 操作員把 `AGENT_URL` 設為一般遠端 HTTP 時，bridge 會帶 requester bearer 發出請求。現在會在建立 HTTP 用戶端前驗證目的地。遠端服務須使用 HTTPS，本機可用 `localhost` 或 loopback IP 的 HTTP，HTTPS 支援反向代理的路徑前綴。 | 驗證開發機位址和 HTTPS 設定。對不適用的地址確認尚未建立 HTTP client，錯誤文字不包含輸入值。[實作](../agentic/mcp_server.py) · [測試](../tests/test_features_mcp.py) |
| bridge 的工作流驗證錯誤會帶入送件內容 | 表單超出工作流限制時，Pydantic 診斷可能將業務步驟帶回 MCP 主機的工具歷史。現在只回傳固定的工作流欄位或大小錯誤。 | 送出超長的合成季報草稿，確認錯誤訊息未帶草稿，並確認工作流未送件。[測試](../tests/test_features_mcp.py) |
| 核准事件缺少決策者 | 服務原已驗證獨立 approver，但事件只保存 `reason_provided`。新核准與駁回事件在狀態變更的同一交易記下已驗證的 `approver_subject`。既有事件沿用原始紀錄。憑證型身分記其衍生識別，OIDC 使用已驗證的 subject。 | requester 提交的決策被拒，獨立 approver 各執行一次核准與駁回。查詢事件時可辨識決策者，重送也只有一筆決策。事件負載未含原始憑證或原因全文。[API](../agentic/api.py) · [持久化](../agentic/store.py) · [測試](../tests/test_mcp_runtime_integration.py) |

## 依信任邊界核對

| 邊界 | 程式與驗證結論 |
| --- | --- |
| 操作員、租戶管理員、requester | 操作員固定 stdio 可執行檔、參數、環境及租戶白名單。租戶管理員從該清單建立連線並給予逐工具授權。requester 的執行目錄同時檢查 tenant、subject、連線和工具授權。重新 discovery 清除舊 grants。派送前以目前 revision、schema 與 target 指紋再驗證。已派出的呼叫可能完成。[管理與派送](../agentic/mcp_management.py) · [角色及撤銷測試](../tests/test_mcp_api.py) |
| 真實營運寫入 | 帳本五種工具中，三種寫入都要求獨立 approver。worker 執行前檢查核准狀態，agent loop 排除具副作用或要求核准的工具。操作會在指定租戶內以排他寫入交易檢查數量、採購狀態與重送指紋，再一起提交變更及回執。[worker 工具檢查](../agentic/tools.py) · [帳本](../agentic/business_journal.py) · [帳本隔離與交易測試](../tests/test_business_journal.py) |
| 本機 stdio 與檔案 | 個人預設只提供 19 種無狀態工具。帳本路徑和租戶由擁有主機權限的操作員設定，公用工具參數僅接受業務欄位。SQLite 查詢使用參數綁定並包含租戶條件，新建檔案要求模式 0600。能直接啟動 stdio 且可存取帳本的主機帳號位於信任範圍內。`agentic/operation_id` 是重送識別，獨立核准由 Agentic 工作流服務執行。持久卷、原有檔案及其備份的存取權由部署維護。[主機輸入及選取](../agentic/business_mcp.py) · [部署指引](BUSINESS_TOOLS.md) |
| 輸入、結果與診斷 | 託管工具以本機 JSON Schema 驗證，控制結構深度、節點數、輸入／結果與傳輸位元組上限。MCP 結果保留外部工具的來源標記。受管 SDK 診斷經遮蔽，stdio 子程序 stderr 捨棄。正常工具輸出仍可能包含使用者提交的內容。[框架](../agentic/mcp_transport.py) · [診斷測試](../tests/test_mcp_diagnostics_integration.py) |
| 工作流資料與讀取權 | 工作流參數、結果及當時的獲准工具規格是持久化業務資料。查工作流與事件按租戶、workflow:read 和 namespace 條件授權，同一租戶的共用 namespace 可由具該範圍讀權的人員讀取。部門敏感資料需使用有對應讀取限制的 namespace。營運 SQLite 回執保存成功操作的結果，以支援重試。組織自行設定卷加密、備份保存及刪除週期。[讀取授權](../agentic/auth.py) · [工作流儲存](../agentic/store.py) |
| 公司知識庫 | RAGs 使用獨立租戶的 reader 身分，Agentic 僅轉交已核准的 target 呼叫。知識工具的來源引用可供人工核對。RAGs 權限配置和企業工具授權各自需要管理。[兩服務流程](../tests/e2e_business_tools.py) · [管理設定](MCP_MANAGEMENT.md) |

## 已知套件公告

下表為**起始版本**鎖檔的實測快照。uv 0.13.9 以 Python 3.12、Linux x86_64 的套件及版本向 OSV 查詢。總覽包含可選 extras 與開發依賴。基礎 MCP 欄位只含各專案基礎依賴及 MCP extra。數字是公告筆數，同一套件可以對應多筆公告。

| 鎖檔 | 全部鎖定選項 | 基礎＋MCP |
| --- | --- | --- |
| Agentic `1b1de7b` | 檢查 71 個套件，0 筆公告 | 檢查 33 個，0 筆公告 |
| RAGs `cafc2da` | 檢查 110 個套件，49 筆公告。Pillow 12.3.0 有 43 筆，Transformers 4.57.6 有 6 筆 | 檢查 38 個，0 筆公告 |

RAGs 基礎 MCP 安裝不會安裝 Pillow 與 Transformers。受影響版本來自選用的影像與模型功能。Pillow 的 43 筆公告均列 13.0.0 為修復版。Transformers 的 6 筆中有 4 筆列出修復版本，另 2 筆未提供修復版。公告比對不代表運行中的服務已載入對應程式路徑，掃描結論也僅及於查詢當時 OSV 已收錄的 Python 公告。

在每個專案根目錄可重跑全部鎖定選項，或只比對部署所用的 extras。以下指令會保留該專案的基礎依賴及 MCP，其他選項從 pyproject 動態取得。

```bash
uv audit --locked --python-version 3.12 --python-platform x86_64-unknown-linux-gnu
python3 - <<'PY'
import subprocess
import tomllib
from pathlib import Path

extras = tomllib.loads(Path("pyproject.toml").read_text())["project"]["optional-dependencies"]
command = ["uv", "audit", "--locked", "--python-version", "3.12",
           "--python-platform", "x86_64-unknown-linux-gnu", "--no-dev"]
for option in extras:
    if option != "mcp":
        command.extend(["--no-extra", option])
subprocess.run(command, check=True)
PY
```

依賴掃描方法見 [uv audit](https://docs.astral.sh/uv/reference/cli/#uv-audit)。stdio 與 HTTP 的授權邊界可參閱 [MCP 授權規格](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)。

## 靜態掃描與控制測試

Ruff 0.17.6 的 S 規則掃描四個企業工具模組，以及五個 MCP 管理、傳輸、診斷與 bridge 模組。這九個檔案共 0 筆診斷。上方的角色權限與交易審查另以程式路徑及實際控制測試判讀。

```bash
.venv/bin/ruff check --select S agentic/business_{journal,mcp,office,operations}.py \
  agentic/mcp_{api,management,server,transport,diagnostics}.py
```

```bash
.venv/bin/python -m pytest -q --require-no-skips \
  tests/test_features_mcp.py tests/test_business_journal.py tests/test_business_mcp.py \
  tests/test_mcp_api.py tests/test_mcp_diagnostics_integration.py tests/test_mcp_runtime_integration.py
```

本輪上述 95 個測試通過，0 個跳過。測試環境另回報 1 筆 Starlette TestClient 的相依套件棄用提示。測試使用虛構的租戶、憑證、文件與採購資料。範圍包括實際 stdio、暫存 SQLite 和本機 HTTP。此紀錄未評估正式第三方 ERP、作業系統映像或真實企業資料。
