# 企業 MCP 使用者情境驗收

2026-12-04 從 [README](../README.md) 進入[繁中工具指南](BUSINESS_TOOLS.md)，實際操作個人 MCP client 與企業 Dashboard。測試以虛構業務資料模擬首次使用者，由程式扮演各角色。業務驗收依據是畫面或 MCP 回應能否完成工作；本次沒有外部客戶參與或簽核。

## 初次安裝與個人作業

在全新的 Git checkout（`1b1de7b`）與 Python 3.12.16 虛擬環境執行 `uv sync --locked --extra mcp` 成功。用指南內的 CLI 分別查到兩個文書工具與指定的兩個會計工具。個人 client 從專案外的空白目錄啟動已安裝的 stdio server，列出 19 個工具、13 個領域。空白發票被拒絕後，同一個 session 成功完成下列 13 項工作。含退回修正共 **14/14**，已在本次驗收工作樹重跑。

| 模擬使用者 | 交給使用者的工作 | 實際結果 |
| --- | --- | --- |
| 辦公協調員 | 在 08:00–11:00 UTC 規劃 30 分鐘會議，避開 08:50–09:50 | 取得 08:00–08:30、09:50–10:20 兩個選項 |
| 文管人員 | 核對繁中通知由週一改為週五 | 只標記第二行替換，兩版的原文及行尾都保留 |
| 行政承辦 | 主管已簽核，找出申請應由誰接手 | 顯示待財務審核 |
| 人資 | 為 2027-01-02 到職的同仁提前三天準備設備 | IT 任務排在 2026-12-30 |
| 發布工程師 | 彙整含通過、失敗與缺測需求的測試證據 | 第一項需求顯示失敗，第二項未覆蓋，整體無法通過 |
| 合約管理員 | 核對截至 12 月 4 日尚未完成的 12 月 2 日通知 | 提醒逾期兩天，保留第 7(b) 條及負責單位「採購」 |
| 客服主管 | 排序今天到期的重大案件與昨天到期的低優先案件 | 重大案件排第一，低優先案件標逾期，承辦人有兩件 |
| 應付帳款人員 | 驗算三件單價 USD 25、有 10% 折扣與 5% 稅率的報價 | 折扣 USD 7.50、稅額 USD 3.38、應付 USD 70.88 |
| 採購 | 比較五個單位的含運報價，其中一家要求整箱採購 | 供應商 B 的 USD 5.75 優於 A 的 USD 6.10 |
| 庫存規劃員 | 考慮預留、在途與包裝量，算出交期內補貨量 | 缺八個，實際建議訂三包共九個 |
| 物流調度 | 將七件庫存依交期分配給兩張訂單 | 先到期訂單收到三件，另一張分得四件，缺一件 |
| 生產規劃員 | 為四組套件展開螺栓需求，計入庫存和在途 | 毛需求 12、缺六個，需購兩包共八個 |
| 業務營運 | 兩案各 USD 100，成交率分別為 25% 和 60% | 原始總額 USD 200，加權為 USD 85 |

案例的[業務輸入與預期輸出](../tests/fixtures/business_uat.json)分開保存，可直接比較實測結果。

## 公司工作交接

以真正的 Chromium 操作 Dashboard。申請人、MCP 管理員、獨立核准主管與不同租戶的使用者各有獨立瀏覽器環境及憑證。測試在同一台機器啟動 Agent API、獨立 worker、RAGs API、stdio MCP 服務與 SQLite 帳本。工具註冊、選取、填單、查詢、核准與結果核對均從畫面完成。測試器只用唯讀 API 等待 worker 進入指定狀態，再從畫面讀取結果。**六個任務全部通過**。

| 角色與任務 | 畫面與業務結果 |
| --- | --- |
| 1. 新同仁第一次載入工具 | 清單為空，畫面建議聯絡管理員。切換至 MCP 連線區可找到要交給管理員的 subject |
| 2. 管理員授予日常工作權限 | 建立及發現兩個連線，將入庫、餘額及政策搜尋分別授權給新同仁。新同仁重新整理後即看見三個工具 |
| 3. 倉管修正填單並送審 | 無效 JSON 得到輸入提示且未取得工作流編號。改填 MAIN 儲位、PAPER-A4、入庫十包後順利送審。另一筆查詢顯示此時庫存仍為零 |
| 4. 主管核准，倉管複查 | 主管在自己的瀏覽器貼上工作流 ID，按 **Refresh status**，核對 SKU、儲位及數量，按畫面提示的步驟 ID 核准。倉管看到執行完成，重新查詢結存十包 |
| 5. 同仁查公司政策 | 輸入工作階段逾時問題，從政策文件 `session-policy` 的引用讀到閒置 30 分鐘的原文及對應片段 |
| 6. 另一租戶同仁查看該收貨編號 | Dashboard 顯示 `Workflow not found`，沒有收貨結果 |

首次試用時，主管必須從工作流的 JSON 找出待核准步驟，原本指南也沒有交代該填哪個 ID。本次修正後，**Refresh status** 直接列出等候核准的步驟；本例的 `execute` 可在 **Approval step ID** 選取。另可觀察到目前欄位與錯誤訊息為英文，業務參數使用 JSON；本次有驗證輸入錯誤後能繼續填單，沒有量測一般員工的閱讀或學習時間。

## 重跑方式

個人版只需要 `mcp` extra。企業版依 [README 測試環境說明](../README.md#run-unit-and-integration-gates) 安裝含 RAGs 的兩服務測試環境，再安裝 Chromium。每次重跑都會建立新的測試資料。

```bash
uv run --no-sync python tests/e2e_business_uat.py --client personal \
  --report reports/testing/business-personal-uat.json

uv run --no-sync python -m playwright install --with-deps chromium
uv run --no-sync python tests/e2e_business_uat.py --client dashboard \
  --report reports/testing/business-dashboard-uat.json \
  --artifacts reports/testing/business-uat-screenshots
```

本次本機 Playwright 1.62 搭配 Chromium 152.0.7977.0，透過 `--browser-executable` 指定可執行檔。CI 使用專案鎖定的 Playwright 瀏覽器。JSON 逐項記錄觀察值與通過條件；瀏覽器執行可另輸出遮蔽 API 憑證的入庫核准及政策引用畫面。[驗收程式](../tests/e2e_business_uat.py)
