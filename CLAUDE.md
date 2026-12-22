# CLAUDE.md

## 工作流程
- 開工先讀 `PROGRESS.md`，再決定做什麼。使用者說「繼續」時，從「進行中 / 下一步」開始。
- 每完成一個階段、或做出重要決策，立即更新 `PROGRESS.md`（決策要附原因）。
- 不要為了回答問題而通讀整個專案：先查 `PROGRESS.md`，不足時才讀相關檔案。

## 專案慣例
- 測試：`uv run --offline --no-sync pytest -q`（全套約 2.5 分鐘，請背景執行或調高 timeout）。
- 保持 `SIMULATION=true`、`RUN_MODE=watch`；不得送出真實委託。
- 開發在 `.claude/worktrees/` 底下的 worktree 做，不在主工作目錄切分支（排程器從主工作目錄執行各工作）。worktree 沒有自己的虛擬環境：測試用 `C:\skymiku\stock\.venv\Scripts\python.exe -m pytest -q`；要執行 `python -m bot.<模組>` 時先把 `PYTHONPATH` 設成該 worktree 的 `src`，否則載入的是主工作目錄的程式（套件以可編輯模式裝在主目錄）。
- 每日研究在跑的時候（`data\scheduler_status.json` 的 `jobs.research.state` 是 `running`，通常是凌晨到清晨），不要在這台機器跑全套測試，也不要對正式資料跑完整稽核、復原預覽這類大量讀 raw 的工具：機器一忙，排程工作握資料庫鎖的時間會拉長，研究會 `database is locked`，已經付費的模型結果可能寫不進去而整批重送（2026-12-23 發生過）。這段時間只跑相關測試，全套交給 GitHub CI（推上 master 或開 PR 時會跑）。
- 提交時逐檔 `git add`，不要 `git add -A`（`work/` 未被忽略）。commit 後直接推送；開 PR 前先經使用者確認（PR 代表完工要合併）。

## 委派規則
- 搜尋、讀大量檔案、跑測試、整理日誌 → 交給 `worker-haiku`。
- 規格明確的程式碼修改、批次重構、補測試 → 交給 `worker-sonnet`。
- 架構決策、需求釐清、與使用者對話 → 留在主對話。
- 委派簡報必須包含：目標、相關檔案、完成標準、不可更動的範圍。
- subagent 定義用全域的（`~/.claude/agents/`）。本專案紅線：不動 `uv.lock` 與依賴、不讀取、不修改、不輸出 `.env` 與憑證的內容（可以執行會用到它們的指令），不改 `data/`；保持 `SIMULATION=true`，不得送出真實委託。
- subagent 的回報只收結論與關鍵證據（路徑:行號）；主對話負責驗證其結果再回報使用者。
