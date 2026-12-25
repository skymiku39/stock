# 日常運維手冊

Windows 常駐排程與 Task Scheduler 設定請見 [automation-plan.md](automation-plan.md)；本手冊其餘章節列出日常人工操作與 log 檢查。

排程任務的執行上限由 `SCHEDULER_JOB_TIMEOUT_SECONDS` 設定，預設 3600 秒且必須大於 0。
逾時會終止該任務的子行程樹、釋放任務鎖並記錄 exit code 124；完成前已提交的資料不會自動回滾。
盤中長駐 monitor 有獨立啟停生命週期，不套用這個單次任務上限。

Dashboard 背景任務另由 `DASHBOARD_TASK_TIMEOUT_SECONDS` 限制，預設 3600 秒且必須大於 0。
每個任務在獨立子程序執行；逾時會先終止該程序樹，再將任務標記 `timed_out` 並繼續佇列。
可在任務中心查看原因及手動重試，不會自動重跑 LLM。服務正常關閉會終止執行中的工作並標記
`interrupted`；服務意外退出時，工作程序透過父程序連線中斷停止，狀態由心跳租約恢復。
已提交的資料不會回滾，外部服務可能已處理請求；重試前請先確認結果。
各任務程序的輸出保存在 `logs/dashboard_tasks/<task-id>.log`。
若無法確認程序終止，任務會標記 `termination_failed` 並阻擋後續執行，重新啟動也不會解除。
此時先由維護者依錯誤中的 PID 確認程序樹已停止，再修復該任務狀態；不要直接重試或清空佇列。

`data/scheduler_status.json` 的 `heartbeat_at` 只表示排程器存活。檢查實際成果請看
`jobs.<任務>.state`、`exit_code`、`started_at`、`finished_at`、`last_success_at` 與 `log_path`。
狀態分為 `running`、`succeeded`、`failed`、`timed_out`、`interrupted`、`dry_run`，以及
`research`／`collection`／`daily_inputs` 專用的 `busy`、`blocked`、`partial`；
啟動時若發現上次仍為 running，會標記 interrupted。dry-run 不更新真正的成功時間。

結束碼與重試（`jobs.<任務>.error` 會寫原因，同一行也寫在該次的工作日誌結尾）：

- `0` 成功，連續失敗次數歸零。
- `4` busy：另一個行程持有同一個鎖（`error` 會寫是哪個鎖、排程器看到誰正在跑）。不算失敗，60 秒後再試。
  `research` 執行期間每小時的 `collection` 都會是 busy，屬正常。
- `3` blocked／partial：模型被擋或當天還沒做完。不算失敗、不歸零；`research` 依
  `data/daily_research/<日期>/status.json` 的 `next_retry_epoch` 等待，沒有就等一個正常間隔。
- `124` 逾時；其他非零為失敗，`error` 會附上工作日誌最後一行輸出（通常是例外訊息）。
  失敗後每 `SCHEDULER_FAILURE_RETRY_SECONDS`（預設 300 秒）重試，最多
  `SCHEDULER_FAILURE_MAX_RETRIES`（預設 2）次，之後回到正常間隔；一天一次的工作在時段內每 5 分鐘重試。

**哪些變更要重啟排程器才生效：** 每個工作都另開程序，所以工作本身的程式與它讀的 `.env`
（例如 `LLM_PROVIDER`）下一輪就是新的；模型恢復探測也會跟著 `.env` 換提供者。但排程器自己的
**工作清單、是否啟用、間隔、時間窗、逾時與重試設定**只在啟動時讀一次，`scheduler.py`、`config.py`
的修改也一樣。狀態檔的 `config.env_changed_since_start` 與資料新鮮度檢查的「排程器需要重啟」
（系統匣也會顯示）會標示這種情況。

「排程器需要重啟」只在兩種情況警告：`.env` 的修改時間晚於排程器啟動時間（只看時間，不讀內容），
或排程器程序**自己已經載入**的 `bot.*` 模組檔案內容有變。排程器會把實際載入的模組與載入當下的指紋寫在
狀態檔的 `runtime.loaded`（延遲載入的模組也會補上）；舊版排程器沒有這一欄時，改用固定的六個檔案
（`scheduler.py`、`config.py`、`job_process.py`、`runtime_state.py`、`model_recovery.py`、`watch_control.py`）。
其他變更不警告：文件與測試不在比對範圍；排程器沒有載入的程式、`scripts/*.ps1`、`prompts/*.yaml` 有變時，
新鮮度檢查只多一行資訊「排程器啟動後的程式變更」（各工作另開程序，下一輪就會用到）。

### 看門狗（`bot.scheduler_watchdog`）

工作排程器每 2 分鐘執行一次，檢查排程器與本機的 Codex app-server，必要時重啟；結果寫在
`data/watchdog_status.json`，重啟紀錄在 `log/watchdog-events.jsonl`。只看不動手：

```powershell
.venv\Scripts\python.exe -m bot.scheduler_watchdog --root C:\skymiku\stock --observe-only
```

- **Codex 只在 `LLM_PROVIDER=codex_app_server` 時檢查。** 看門狗每次執行都重新讀 `.env`；提供者是
  `claude`、`gemini_gateway`、`gemini` 時，`services.model.status` 是 `skipped`、`reason` 寫「未使用，略過」，
  不探測、不啟動也不重啟 Codex，Codex 沒在跑也不會讓整體狀態變成 `degraded`。`.env` 讀不出設定時照舊檢查 Codex。
- **`unidentified`（無法辨識）不是「程序不存在」。** 手動在一般權限的終端機執行時，常讀不到排程器程序的
  命令列（`observation.unreadable_processes` 是讀不到的同名程序數）。這時如果該服務的排程工作仍在執行中，
  或狀態檔記錄的 pid 就是其中一個讀不到的程序，狀態是 `unidentified`：不建議啟動、不重啟、不動用重啟額度，
  `stock_service_control.ps1 -Action start` 也會拒絕。確定找不到程序（`alive=false` 且沒有 `unidentified`）才會啟動。
  整體 `status`：全部正常或略過是 `ok`；只有無法辨識、沒有確定的異常是 `unidentified`；其餘是 `degraded`。
  結束碼只有 `ok`、`maintenance` 是 0。
- **異常通知（#137）。** 檢查與重啟之後，服務狀態是 `recovering`（正在啟動或重啟）、`cooldown`、`blocked` 這類確定的異常時送 Telegram 與 Discord；`starting`、`suspect`、`waiting_for_job`、`unidentified` 是過渡或無法確定的狀態，不發也不算恢復。第一次進入異常、同一段異常裡第一次進入 `cooldown`、第一次進入 `blocked` 時各送一則；
  服務一直起不來時 `recovering` 與 `cooldown` 輪流出現，不重複送。持續異常每 24 小時提醒一次，通知過的服務回到正常時送一則恢復。
  頻道逐一送，任一頻道送到就先寫下紀錄（算已通知）；已用滿約 20 秒就不再送其餘頻道，下一次通知由沒輪到的頻道先送。
  所有頻道都沒送到時下一輪再送。通知紀錄在
  `data/watchdog_notify.json`，日誌在 `log/watchdog-notify_*.log`。手動測試加 `--no-notify` 就不送；
  `--observe-only` 與維護模式本來就不送。

**不要在主工作目錄 `C:\skymiku\stock` 切換分支或做開發。** 排程器執行的就是這個目錄上的程式，
工作跑到一半被換掉程式會載入到混用的模組（2026-12-10 02:18 的 `research` 因此以
`ModuleNotFoundError` 結束）。開發一律在 git worktree 進行；要更新主工作目錄時，先確認
`scheduler_status.json` 沒有 `running` 的工作（盯盤除外）。排程器會在每個工作開始與結束時記下
git HEAD，途中改變時在日誌與 `jobs.<任務>.code_changed_during_run`、`error` 標示。

## 零、研究系統整合體檢（唯讀）

交易用 `stock-preflight` 與研究系統的整合體檢是兩個不同入口。每天啟動研究或
排程前，先在專案根目錄執行：

```powershell
cd C:\skymiku\stock
uv run stock-system-preflight --root C:\skymiku\stock --json
uv run stock-system-preflight --root C:\skymiku\stock --imports
```

此檢查不抓外網、不呼叫 Gemini、不執行 Google Sheets 同步、不寫入 SQLite，也不會
觸發下單。它會確認 SQLite integrity、raw archive hash、research／evidence
provenance、FTS 索引，以及 Gemini／Google Sheets 是否已配置。`GEMINI_API_KEY`
或 Google 憑證缺少時是可預期的 `info`；本地核心的完整性錯誤才是 `fail`。

若出現 `research_semantic_partial` 或 `source_runs_without_raw_manifest`，這代表
既有資料仍有明確標示的歷史限制，不可依 URL、標題或相似度猜補來源；回答層應維持
exact-only 與「我不確定」閘門。即時筆數請以當次 `stock-data-audit --json` 為準，
勿沿用其他文件中的歷史 4／43 快照。

若 Windows 上已有舊版 Dashboard 正在執行、導致 `uv run` 無法更新 `.venv\Scripts`
入口檔，使用等價的模組入口（`python -m bot.system_preflight` 也會轉到同一個入口）：

```powershell
uv run --no-sync python -m bot.system_preflight_cli --root C:\skymiku\stock --json
```

不加 `--skip-audit` 時會做完整資料稽核（逐檔核對 raw hash）：正式資料空閒時數分鐘，有其他行程寫入
資料庫時可能到 40 分鐘（2026-12-10 實測）。稽核期間每個階段開始與結束各往 stderr 印一行
（`[稽核] <階段>：開始`、`[稽核] <階段>：完成（N 秒）`），可以看出進行到哪裡、哪一段慢；
`stock-data-audit` 也一樣。最終報告（含 `--json` 的 stdout）與結束碼不變。只想快速確認記憶、模型與
同步設定時加 `--skip-audit`（約半分鐘）。

SQLite 完整性檢查分兩級。日常預檢（`stock-data-audit`、`stock-system-preflight` 不加 `--skip-audit`、
排程器經預檢呼叫的稽核）預設只跑 `PRAGMA quick_check`，耗時遠低於完整檢查；它不檢查索引與資料表
內容是否一致。完整的 `PRAGMA integrity_check` 只在加 `--full-integrity` 時執行（兩個指令都支援），
建議每週離峰跑一次：

```powershell
uv run --no-sync stock-data-audit --root C:\skymiku\stock --full-integrity --json
uv run --no-sync stock-system-preflight --root C:\skymiku\stock --full-integrity --json
```

兩者判定方式相同（回傳單列 `ok` 為通過）。報告的 `database.integrity.sqlite.check` 會標明
這次跑的是 `quick_check` 還是 `integrity_check`。

## 〇・一、研究衍生鏈隔離（預設 dry-run）

已知錯誤的 research／evidence／claim 衍生鏈可用 `stock-research-quarantine`
標記為不可引用。此入口**不會刪除** raw archive 或關聯列，也**不會**依 URL、標題或
相似度猜測 provenance；只接受明確的 `source_document_id`。

```powershell
# 預設唯讀 dry-run（不寫入）
uv run stock-research-quarantine --root C:\skymiku\stock

# 列出已隔離鏈（唯讀，含受影響 ID）
uv run stock-research-quarantine --root C:\skymiku\stock --list

# 預覽單一來源會影響哪些 ID（仍不寫入）
uv run stock-research-quarantine --root C:\skymiku\stock `
  --source-document-id <exact-source-document-id>

# 實際隔離：必須同時提供具體 source_document_id 與 reason；先備份再執行
uv run stock-db-backup --root C:\skymiku\stock --json
uv run stock-research-quarantine --root C:\skymiku\stock `
  --source-document-id <exact-source-document-id> `
  --reason "說明為何隔離" `
  --apply
```

缺少 `--source-document-id` 時，`--apply` 會被拒絕（exit code 2）。此命令與交易／
下單路徑無關，請勿對正式庫直接 `--apply` 除非已確認 exact ID 與備份。

## 〇・二、LLM 執行與輸入證據

使用唯讀稽核查看目前分類：

```powershell
uv run --no-sync stock-data-audit --root C:\skymiku\stock --json
```

`database.llm_run_provenance.counts` 區分 `linked`、`partial`、
`successful_without_evidence`、`failed`、`not_required`、
`legacy_unresolved` 與 `unassessed`；`by_task` 另外保留任務種類、
執行狀態及各類筆數。失敗呼叫與明確登錄的 `query_plan` 不列為成功分析缺證據；
沒有新版 metadata 的舊紀錄維持未判定，仍缺連結時繼續列入缺口。
稽核會重查資料表的實際連結，不直接相信當時保存的 `linked` 標記。

新 JSONL 的 `call_id` 識別一次呼叫；run metadata 的 `pipeline_run_id`
只用於批次分組。相同秒數、相同 prompt 或相同 pipeline 的呼叫不會互相覆寫。
舊 JSONL 保持原有識別方式；重播新版紀錄會使用相同 call ID。

`research_ticker` 在模型呼叫之前登錄來源，再讓 JSONL、分析歷史和 run
保存相同輸入 ID；登錄失敗會略過模型呼叫。run metadata 的
`input_evidence` 保存預期、已連結及未解析的 ID。這只代表輸入來源的關聯；
`linked` 不代表所有輸入都有官方 raw，也不代表模型的結論已驗證。

呼叫日誌與 `stock-provenance-backfill --apply` 的結果預設不可發布，
回填的 claims 保持 `unverified`。回填只接受輸入 metadata 明確列出的 ID，
不把模型輸出自稱的引用當成輸入證明。Ask 通過既有回答驗證後，必須將 run、
全部引用、output 與 claims 一併提交，才會留下可發布結果；任何寫入失敗都回滾。
JSONL 保留於 `log/llm_calls/`，可供後續重播。

正式歷史資料不會因程式升級而自動重寫。需要回填時先備份，在資料副本驗證
結果；沒有原始輸入證明的內容維持未驗證，不能靠猜測補造證據 ID。

## 〇・三、每日資料收集與新鮮度檢查

排程啟用 `SCHEDULER_DAILY_ALL_ENABLED` 時有三個相關工作：

| 工作 | 間隔 | 需要模型 | 內容 |
|---|---|---|---|
| `daily_inputs` | 5 分鐘 | 否 | 鉅亨新聞（日快取累積）、RSS 存檔、主要追蹤與擴充名單的日 K、新鮮度檢查 |
| `collection` | 60 分鐘 | 否 | ETF 持股、籌碼、官方財務（月營收、本益比、季報、股利）；當天收集完成後直接結束 |
| `research` | 依設定 | 是 | 個股研究；模型額度被擋時排程不會啟動它 |

**擴充名單**是追蹤的 ETF 本身、各 ETF 最新一期的台股持股，加上 `config/backtest_universe.json`。
`daily_inputs` 以主要追蹤標的（`.env` 的 `SYMBOLS` 與觀察清單）最新的來源日為目標日，
已到目標日的不連線；落後的逐檔抓，每輪最多 240 秒，沒抓完下一輪接續。
結果在 `data/daily_research/<日期>/daily-inputs.json` 的 `extended`：

- `pending`：還沒輪到，下一輪會抓。
- `behind`：抓過但來源日仍較舊（停牌、下市），同一個目標日不重抓。
- `failed`：同一個目標日已失敗的標的與原因；每檔最多試三次。
- `retired`：最新日 K 比目標日舊 90 天以上的標的（下市、長期停牌），不會每天重抓，也不算失敗；
  恢復交易時由 `history_fetch` 補回。

海外持股（例如 `NVDA US`）沒有 TWSE／TPEx 來源，不在擴充名單內，籌碼也不抓。

**收集完成的判斷**在 `data/daily_research/<日期>/status.json`：`collection_complete` 與
`official_complete` 都是 true，當天就不再重跑收集管線（約 20 分鐘）。管線的 warnings 分兩種：

- 代表沒收到資料的（例如台股代號在全市場有資料的日子查不到籌碼、台指期只拿到快取），
  會讓 `collection_complete` 維持 false，下一輪重試。
- 資料已取得、只需註明限制的，另外列在 `collection_advisory_warnings`，不影響完成：
  各來源觀測日不同（台股白天時美股與 ADR 只到前一個交易日、匯率已是當天），以及
  個股在回顧期間少了幾天籌碼（例如停牌）。籌碼的預期天數以全市場實際有資料的日數為準，
  當天盤後才公布的籌碼不算缺漏。

新鮮度檢查的「每日收集」一項會列出今天尚未完成的原因。
新納入的標的先只有近一個月日 K；較早的歷史由 `history_fetch` 佇列補：佇列跑完後每天會把
擴充名單併入一次，並依「月份由近到遠、同一個月內逐檔」的順序回補。

只想補資料、不想動用模型時：

```powershell
.venv\Scripts\python.exe -m bot.daily_research --root C:\skymiku\stock --collect-only
```

注意：排程器是常駐程序，`collection` 這類**新增的工作**要重啟排程器後才會出現；
既有工作的程式改動則在下一次執行時就生效，因為每次都是另開程序。

**模型輸出被拒收的每日上限**：模型的輸出沒通過驗證（`rejected_output`，例如
`observation is not an exact source field`）時，同一檔、同一份輸入（同一個輸入指紋）一天最多送模型
2 次（`verified_research_batch.REJECTED_OUTPUT_DAILY_LIMIT`）；一輪內的立即重試（`--max-attempts`，預設 2）
也算次數，所以第一輪用完 2 次後當天就停，隔天或資料更新（輸入指紋改變）後重新計數。

- 另有不分輸入的總上限（2026-12-23）：同一檔當天各份輸入合計被拒收 4 次
  （`TICKER_REJECTED_DAILY_LIMIT`）就停到隔天，原因寫「…；當天不同輸入合計已拒收 N 次，停到隔天」，
  日誌是 `Skip <代號>: output rejected N times today across inputs ...`。
  為什麼：0050 的輸入每一輪都不同，上面的上限數不到——2026-12-21 它被拒收 42 次
  （都是 `stored evidence does not match the original model input`），當天 96 次模型呼叫裡 40 次是它重送。
  根因同一天也修了：存檔的證據摘錄截到 2,000 字後會去掉結尾空白，驗證端沒有，
  持股明細第 2,000 個字剛好是空白的那幾天（12-19、12-21）就整天對不上。總上限留著當保險。
- 次數記在輸出目錄的 `rejected-output-counts.json`（每日研究是
  `data\daily_research\<日期>\verified\rejected-output-counts.json`），鍵是日期＋標的＋輸入指紋。
  檔案損毀時當成 0 次並在工作日誌印 `WARNING ... rejected-output counts restart from 0`。
- 已達上限的標的在 `status.json` 的 `results` 仍是 `rejected_output`，另有 `capped: true`、
  `rejected_today` 與原因「…；當天已拒收 N 次，停到隔天」；每日研究的 `status.json` 另列在
  `rejected_capped`，`summary.txt` 與通知摘要多一行「N 檔當天拒收已達上限」。它們仍算在「待完成」裡
  （沒有產出），當天的結果維持 partial。
- 每次略過在工作日誌留一行 `Skip <代號>: output rejected N times today ...`。
- 剩下沒完成的都已達上限時，這一輪不建立模型連線、不呼叫模型，結束碼是 `3`（partial，不算失敗、
  不觸發 300 秒的失敗重試）。排程器仍照正常間隔（預設 30 分鐘）再跑 `research`，才接得到之後更新的資料，
  但那些標的不會再送模型。
- 確定要在當天重送（例如改了提示詞）時，刪掉該輸出目錄的 `rejected-output-counts.json` 再跑
  （拒收與下面的失敗次數會一起歸零）。

**模型呼叫失敗的每日上限**：整批被模型拒答、輸出在 `max_tokens` 被截斷、或執行例外（`failed`）時，
同一檔、同一份輸入一天最多失敗 3 次（`verified_research_batch.FAILED_OUTPUT_DAILY_LIMIT`），之後停到隔天
或資料更新。做法與拒收上限相同，差別只有：

- 失敗通常是整批（最多 8 檔）一起發生，該批每一檔各計一次。一輪內的立即重試也算，所以第一輪用掉 2 次、
  下一輪第 3 次失敗後停住。
- 次數記在同一個 `rejected-output-counts.json`、同一筆紀錄的 `failed_count`（另有 `last_failed_reason`、
  `last_failed_at`）；沒有這個欄位的舊檔照樣讀得進來，當成 0 次。
- 已達上限的標的在 `results` 仍是 `failed`，另有 `capped: true`、`failed_today` 與原因
  「…；當天已失敗 N 次，停到隔天」；每日研究的 `status.json` 列在 `failed_capped`，`summary.txt` 與通知摘要
  多一行「N 檔當天失敗（拒答、截斷或執行例外）已達上限」。略過時工作日誌留一行
  `Skip <代號>: model call failed N times today ...`。
- 剩下沒完成的都已達上限（拒收或失敗）時，同樣不建立模型連線、不呼叫模型，結束碼 `3`。
- 不計入的情況：模型被擋（`blocked`），以及送模型之前就被本機資料庫的寫入鎖擋下
  （`database is locked`，結果標 `failed`、`local_busy: true`，日誌
  `Batch NNN: local database busy before the model call ...`）。後者沒有花費，照結束碼 `2` 重試；
  2026-12-23 01:17 就有兩批這樣失敗。已經送出模型之後才出錯的仍然計入。
  模型已經回覆、但把這次呼叫寫進資料庫時被鎖住，會多試 4 次（`llm_log.MIRROR_LOCK_RETRIES`，日誌
  `LLM analysis mirror 遇到資料庫鎖，重試`）；都失敗才會出現 `successful model evidence links missing` 的拒收。
  要查是誰握著鎖：在同一時間各工作的日誌找 `write transaction held the database for`
  （`StockDB.transaction` 握超過 15 秒就會記，含行程編號與呼叫端）。
- **模型被擋（`blocked`：服務不可用、限流、餘額或帳單問題、熔斷）不計入**，那不是這份輸入的問題；
  沒設定模型（`model unavailable`）也不計入。

`research` 工作的逾時是 `SCHEDULER_RESEARCH_TIMEOUT_SECONDS`（預設 14400 秒＝4 小時；完整一輪四百多檔、
五十幾批，加上收集會超過 2 小時）。這個設定只管 `research`，其他工作仍用 `SCHEDULER_JOB_TIMEOUT_SECONDS`。
`.env` 若已經寫了舊值 `7200`，要自己改掉，預設值才會生效。
重啟之前，`daily_inputs` 會在當天的收集還沒完成、且 90 分鐘內沒有任何收集嘗試時代跑一次
`--collect-only`，所以不重啟也不會停更，只是那一輪 `daily_inputs` 會多花十幾分鐘。

**RSS 存檔**寫在 `data/news/rss_<日期>.json`，依網址去重、累積當天看過的項目；
每個來源的狀態在同一個檔案的 `feeds`。停用的來源（`web_search.DISABLED_RSS_FEEDS`，2026-12-11 起是
Guardian 兩個與 Euronews 一個，長期回 403；2026-12-23 起加上 Nasdaq 一個，連線逾時；2026-12-24 起加上 Politico Europe，回 403）不抓，也不計入 `feeds_total`、`feeds_failed` 與新鮮度檢查；
設定仍保留，恢復方式見 [data-sources.md](data-sources.md) 的「停用的 RSS 來源」。手動執行：

```powershell
.venv\Scripts\python.exe -m bot.rss_archive --root C:\skymiku\stock
```

**新鮮度檢查**直接看資料本身的最新日期，不看工作有沒有回報成功：

```powershell
.venv\Scripts\python.exe -m bot.data_freshness --root C:\skymiku\stock
```

結束碼 0 全部正常、1 有警告、2 有落後。每輪 `daily_inputs` 也會把結果寫到
`data/freshness_status.json`，並附在當天的 `summary.txt`。假日無法從資料判斷，
所以落後一個工作日只算警告。

「排程工作」一項除了列出上次沒成功的工作，也會看每個啟用中的工作多久沒有成功
（工作清單與間隔取自排程器照目前 `.env` 會建立的工作）：超過門檻就警告，訊息寫出工作名與最後成功時間。
為什麼：研究曾經兩個月沒有成功，但檢查時工作剛好在執行中，所以一直顯示正常。

- 每天都跑的工作（`research`、`daily_inputs`、`collection`、`company`、`fmp_fundamentals` 等）：
  超過 max(3 天, 間隔的 3 倍) 沒有成功。
- 只在平日跑的工作（每日一次的時段工作、有時間窗或只在盤中跑的）：門檻放寬到 10 天。
  長假時電腦常整段關機（最長連假約 9 天），不能一開機就誤報。
- 啟用後從來沒有成功過：排程器連續執行超過同一個門檻才警告。舊版排程器的狀態檔沒有啟動時間，這時不判斷，
  重啟排程器後才有。
- 已經因為上次沒成功而列出的工作不重複列；14 天以上沒有執行、視為已停用的工作照舊只列名稱。
- 電腦關機超過門檻後剛開機，在各工作重新成功一次之前會看到這個警告，屬正常。

**磁碟空間**（2026-12-23 新增）：資料所在磁碟剩不到 20 GB 警告、不到 5 GB 算落後。
為什麼：資料庫、raw 與 tick 存檔都在同一顆磁碟，寫滿時每個工作都會失敗；
2026-12-23 只剩約 26 GB、tick 名單剛加到 181 檔，卻沒有任何檢查會提醒。

**日 K 交叉核對**用交易所的全市場單日行情（另一個端點）核對資料庫同一天的日 K，
開高低收必須完全相同；每輪 `daily_inputs` 會對目標日自動執行，也可以手動指定日期：

```powershell
.venv\Scripts\python.exe -m bot.price_crosscheck --root C:\skymiku\stock --date 2026-11-16
```

結束碼 0 全部一致、1 名單內有標的尚未入庫或全市場日報沒有該代號、2 有價格不符。
結果在 `data/price_crosscheck/<日期>.json`。

**低價股流動性名單**（#59）用同一份全市場日報快取，列出收盤低於 30 元的普通股，並標出
是否通過流動性門檻（20 日均量 ≥ 1,000 張，且 20 天每天都有成交）。不寫資料庫，也還沒加進排程器，
要手動執行：

```powershell
.venv\Scripts\python.exe -m bot.lowprice_universe --root C:\skymiku\stock
```

- 預設日期是資料庫日 K 的最新日期，可用 `--date YYYY-MM-DD` 指定；該日必須已在快取裡。
- 會先把 `data/cache/market_daily/` 往回補到 `--sessions`（預設 60）個交易日：每次請求間隔 3 秒，
  單次最多 `--max-requests`（預設 60）次，沒補完下次接續；往回最多走 150 個日曆天。
  休市日記在 `data/lowprice_universe/non_trading_days.json`，之後不再問。`--no-fetch` 只用現有快取。
- 門檻可調：`--max-price`、`--min-avg-lots`、`--window`。
- 輸出 `data/lowprice_universe/<日期>.json` 與 `latest.json`：參數、使用的交易日、各關檔數，以及每檔的
  收盤價、20 日均量、20 日最低量、20 日均成交值、有成交的天數、沒通過的原因
  （`avg_volume`、`not_traded_every_day`、`insufficient_sessions`）。某天沒有該檔的行情算成交量 0。
- 上櫃日報的成交量不含盤後定價與零股，比資料庫的上櫃成交量少一些，門檻對上櫃略偏嚴格。

**注意股與處置股**（#63）每日收集會自動收最近 14 天與當天的交易狀態快照。回補區間、輸出名單分布：

```powershell
.venv\Scripts\python.exe -m bot.trading_alerts --root C:\skymiku\stock --start 2026-06-01 --end 2026-12-08
.venv\Scripts\python.exe -m bot.trading_alerts --root C:\skymiku\stock --no-fetch --report data\lowprice_universe\latest.json --days 183 --output data\lowprice_universe\trading_alerts_report.json
```

查詢函式：`disposals_on(db, 代號, 日期)` 某日是否在處置期間；`attention_days(db, 代號, 迄日, 天數)` 近 N 個日曆天被列注意股的天數。

**通知送到哪裡、怎麼查有沒有送出**：會送 Telegram 與 Discord 的有美股隔夜重點（08:00）、每日研究摘要（#83）、盯盤提醒、系統異常通知（#135，見 4.4.4）。
隔夜重點各頻道的結果在 `data\overnight_brief\latest.json` 的 `notify_results`（`ok`／`failed`／`skipped`）；早上失敗的頻道會在 08:50 那次補送一次；08:00 那次整個沒跑時，08:50 那次會發第一則（見「〇・七、美股隔夜重點」）。
每日研究跑完會送一則進度摘要（完成幾檔、待完成、原因），分「模型無法使用／部分完成／全部完成」三級，每級一天最多一則，
結果在 `data\daily_research\<日期>
otify.json`；不想送就加 `--no-notify`。兩者成功與失敗都會寫進 `log\`（搜尋「已送出」「沒送出的頻道」）。
**盤中零股每日行情**（#70）每日收集會自動收最近 7 天裡還沒收到的交易日（一天一次；當天 15:00 後才收）。
單位是股與元，只含盤中零股（09:00–13:30），不含盤後零股；存 `odd_lot_daily`，已有的列不覆寫。回補區間、輸出名單的零股均量分布：

```powershell
.venv\Scripts\python.exe -m bot.odd_lot --root C:\skymiku\stock --start 2026-09-01 --end 2026-12-09
.venv\Scripts\python.exe -m bot.odd_lot --root C:\skymiku\stock --no-fetch --report data\lowprice_universe\latest.json --as-of 2026-12-09 --output data\lowprice_universe\odd_lot_report.json
```

查詢函式：`averages(db, 代號清單, 迄日, 交易日數)` 每檔的零股日均成交股數、金額、有成交的天數。篩選報告（`bot.lowprice_screen`）的「零股日均(股)」欄用它，只當參考、不是門檻。

**全市場重大訊息**（#133，`bot.material_news`；只收資料、不下單）由排程器的兩個工作收集，不屬於每日收集管線：

| 工作 | 什麼時候跑 | 內容 |
|---|---|---|
| `material_news` | 平日 08:30–13:35，每 `SCHEDULER_MATERIAL_NEWS_INTERVAL_MIN` 分鐘（預設 5） | 抓一次 MOPS 即時重大訊息頁（一次請求），當天的新公告寫進 `material_news` |
| `material_news_full` | 每天整天（含假日），每 `SCHEDULER_MATERIAL_NEWS_FULL_INTERVAL_MIN` 分鐘（預設 60） | 即時頁＋上市、上櫃 OpenAPI（今天這一版收過就跳過）＋最近 7 天裡還沒補過的日期各查一次 MOPS 依日期頁 |

- 為什麼盤中是 5 分鐘：公告要幾分鐘才會出現在即時頁，抓得更密拿不到更新的資料，而 MOPS 對密集請求會回安全性阻擋頁；5 分鐘一天約 60 次請求。
- 為什麼完整收集每小時、含假日：兩個 OpenAPI 隔天才出前一天的公告；公告高峰在收盤後 17:30–22:00，即時頁只列當天，
  要在當天結束前抓到才不會漏。電腦關機漏掉的日子，開機後下一次完整收集會用依日期頁補回最近 7 天。
- 逾時：收集程式自己一輪最多 120 秒（`--deadline-seconds`），沒做完的日期留到下一輪；排程器另有 300 秒的上限。
- 失敗：各來源互不影響，成功的照常寫入；有任何來源失敗時結束碼是 1，排程器照一般工作重試
  （`SCHEDULER_FAILURE_RETRY_SECONDS`、`SCHEDULER_FAILURE_MAX_RETRIES`）。被 MOPS 擋下、欄位改了、不是預期的頁面都算失敗，不會當成「沒有公告」。
- 狀態在 `data\material_news\status.json`：每個來源的 `last_ok_at`、`last_error`、`latest_announced_at`，以及補過的日期 `daily_done`。
- 新鮮度檢查的「重大訊息（全市場）」：最新公告日落後 1 個工作日警告、3 個工作日算落後（交易日 10 點前不要求有當天的公告）；
  即時來源盤中超過 3 個間隔（15 分鐘）、其他時間超過 3 小時沒有成功也會警告。`stock-validate` 的「重大訊息累積」檢查資料庫是否在累積。
- 停用：`SCHEDULER_MATERIAL_NEWS_INTERVAL_MIN=0`（兩個工作都停）；只停完整收集用 `SCHEDULER_MATERIAL_NEWS_FULL_INTERVAL_MIN=0`。改完要重啟排程器。

手動執行、回補一段日期（每天一次請求、請求之間停 3 秒）、查某一檔：

```powershell
.venv\Scripts\python.exe -m bot.material_news --root C:\skymiku\stock --mode full
.venv\Scripts\python.exe -m bot.material_news --root C:\skymiku\stock --mode backfill --start 2026-10-21 --end 2026-12-22
.venv\Scripts\python.exe -m bot.material_news --root C:\skymiku\stock --query 2330 --at 2026-12-23T10:15:00
```

查詢函式 `material_news_since_prev_close(代號, 時間, root=...)` 回傳「當天或前一個交易日收盤後」有沒有重大訊息與清單，簽名與欄位在 `docs/data-sources.md` 的「重大訊息定時收集」。

**加權指數日資料與可現股當沖名單**（#140，`bot.market_reference`；只收資料、不下單）由排程器的 `market_reference` 工作收集，
平日 18:00–23:00 之間跑一次（`SCHEDULER_MARKET_REFERENCE_TIME`、`SCHEDULER_MARKET_REFERENCE_END_TIME`）：

- 內容：本月的加權指數（上個月還沒收完整就一起收）寫進 `taiex_daily`；最近 7 天裡缺的上市、上櫃名單寫進 `day_trade_list`。
  平常一天 3 次請求，請求之間停 3 秒；已收齊的日期不連線，重跑不會多出列。
- 失敗：單一月份或單日單市場失敗不影響其他；有任何失敗時結束碼是 1，時段內每 5 分鐘重試。
  今天有名單但加權指數還沒有今天的收盤，或加權指數有那一天、名單卻是空的，都算沒收齊。休市日兩邊都沒有資料，算正常。
- 15:00 前手動執行時不收當天的指數；當天的名單照收，15:00 後再跑會重收一次。
- 狀態在 `data\market_reference\status.json`：最近一次的結果、錯誤，以及整月收完的月份 `taiex_months_done`。
- 新鮮度檢查的「加權指數日資料」「可現股當沖名單（上市／上櫃）」：落後 2 個工作日警告、4 個工作日算落後。
- 停用：`SCHEDULER_MARKET_REFERENCE_ENABLED=false`。改完要重啟排程器。

手動執行、回補（起訖可以寫 `YYYY-MM` 或 `YYYY-MM-DD`；指數一個月一次請求、名單一個交易日兩次）、查詢：

```powershell
.venv\Scripts\python.exe -m bot.market_reference --root C:\skymiku\stock
.venv\Scripts\python.exe -m bot.market_reference --root C:\skymiku\stock --mode backfill --only taiex --start 2026-11 --end 2026-12
.venv\Scripts\python.exe -m bot.market_reference --root C:\skymiku\stock --mode backfill --start 2026-12-01 --end 2026-12-23
.venv\Scripts\python.exe -m bot.market_reference --root C:\skymiku\stock --query 2330 --date 2026-12-24
```

指數要從需要的第一天的前一個月開始補，否則第一個交易日沒有前一天可以算漲跌幅。
查詢函式 `taiex_prev_close(日期)` 與 `day_trade_status(日期, 代號)` 的簽名與欄位在 `docs/data-sources.md` 的「加權指數與可現股當沖名單」。

**資產負債表與現金流量**（#69）每日收集會自動收「最新已知的一季」（法定期限隔天起；資料庫已有就不連線）。
來源是公開資訊觀測站的全市場彙總（資產負債表 `ajax_t163sb05`、現金流量表 `ajax_t163sb20`），存 `quarterly_balance`，
不動 `quarterly_report`。金額單位仟元；現金流量是年初至當季累計；已有的列不覆寫。回補區間、看名單的涵蓋情形：

```powershell
.venv\Scripts\python.exe -m bot.balance_sheet --root C:\skymiku\stock --start 2023Q4 --end 2026Q3
.venv\Scripts\python.exe -m bot.balance_sheet --root C:\skymiku\stock --no-fetch --start 2024Q4 --end 2026Q3 --coverage data\lowprice_universe\latest.json
.venv\Scripts\python.exe -m bot.balance_sheet --root C:\skymiku\stock --start 2026Q3 --end 2026Q3 --refresh
```

第三個指令重新下載那一季，補上期限後才申報的公司（既有列仍不覆寫）。查詢函式：`snapshot(db, 代號清單, 季別)`
回傳每股淨值、負債比與近四季營業現金流。篩選報告（`bot.lowprice_screen`）的「每股淨值」「負債比%」「營業現金流(百萬)」
三欄用它，只當參考、不是門檻；金融業的負債比本來就高，報表上標 *。標 * 的條件是報表格式為金融業
（`quarterly_balance.statement_type`），或 `stock_info.industry` 屬金融保險／證券：證券商的資產負債表有
「流動資產」欄、格式被判成一般業（2855、6005、6024、5864、6015、6016、6020、6021、6023、6026），所以另外
看產業別；資料庫的 `statement_type` 不改，篩選結果的 `reference.financial_industry` 記這個判斷。

**集保戶股權分散表**（#62）每日收集會自動收（一天一次，同一週不重複寫）。手動收最新一週、
匯入舊快取、輸出名單的股東人數與大戶占比分布：

```powershell
.venv\Scripts\python.exe -m bot.shareholding --root C:\skymiku\stock --import-cache --report data\lowprice_universe\latest.json --output data\lowprice_universe\shareholding_report.json
```

歷史週別從集保網站個股查詢補（一檔一週一次，每次先取新的表單驗證碼；770 檔約 3.6 萬次、12 小時）。
只補比資料庫最新全市場週更早的週；每查完一檔才寫入，中斷後重跑會跳過已存的週，失敗的週下次再查。
`--status` 每查完一檔更新進度：

```powershell
.venv\Scripts\python.exe -m bot.shareholding --root C:\skymiku\stock --no-fetch --backfill-web data\lowprice_universe\latest.json --pause 1.0 --status work\shareholding_backfill\status.json
```

**低價股歷年現金股利**（#61）用除權息結果表一次查一段區間（每個市場一次請求），只存名單內的標的，
已有的事件不覆寫；`--summary` 輸出每檔每年有沒有配現金股利與每股現金（上市「權息」列為 null）：

```powershell
.venv\Scripts\python.exe -m bot.ex_rights --root C:\skymiku\stock --symbols-file data\lowprice_universe\latest.json --start 2021-01-01 --end 2025-12-31 --keep-existing --summary data\lowprice_universe\cash_dividend_years.json
```

**歷史月營收與季報回補**（`bot.financial_history`）從 MOPS 的全市場檔回補指定期間；已登錄的原始檔
直接重用，不會重複下載。代號可用 `--symbols 2002,2845` 或 `--symbols-file`（`data/lowprice_universe/latest.json`
取所有列，或純文字一行一個代號）。`--allow-missing` 把「該公司該期沒有資料」（上市前、下市後）
記在輸出的 `missing`，不算進 `errors`，結束碼只反映請求與解析有沒有失敗。`--keep-existing` 讓資料庫
已有的公司期別保持原樣（記在 `kept`，`data/fundamentals` 既有期別也不動），只補缺的；不加時會用歷史檔的值
重寫既有列：

```powershell
.venv\Scripts\python.exe -m bot.financial_history --root C:\skymiku\stock --symbols-file data\lowprice_universe\latest.json --start 2019-01 --end 2026-10 --allow-missing --keep-existing --output work\lowprice-financial-backfill\result-real.json
```

寫正式庫前先在副本（`work/<工作>/root/`）跑一次，逐筆確認既有資料不變；本機不留備份，
寫回前要確認雲端備份是新的。

**月營收更正重抓**（每日收集的一步，`daily-inputs.json` 的 `revenue_refresh`）：公司事後更正舊月份的營收時，
每日流程（OpenAPI 只有最新一個月）不會更新。每月 12 日起（申報期限 10 日加兩天緩衝，和新鮮度檢查的月營收
規則同一個常數 `data_freshness.REVENUE_DUE_DAY`）第一次執行時，重新下載前兩個月的 MOPS 全市場彙總檔
（上市、上櫃各一個，共 4 個請求，不用舊快取），只覆寫資料庫已有而且營收、累計營收、年增、月增、累計年增
任一欄不同的列；資料庫沒有的公司不新增。同一個申報期做完就不再連線，標記檔
`data/daily_research/revenue-refresh.json`（`cycle`、`done`、`changes`：每筆覆寫的代號、月份、舊值、新值）；
某個月某個市場失敗時 `status` 是 `failed`，不影響收集的 `complete`，下一輪只重試沒做完的。覆寫筆數與前 10 筆
寫在日誌（`revenue_refresh`）和當天的 `summary.txt`。新鮮度檢查沒有這一步的項目。要重做同一期就刪掉標記檔；
更早的月份（超過前兩個月）用上面的回補指令加 `--refresh`（不加 `--keep-existing`）。

**「其他業」季營收補值**：2026-12-11 起季報解析才認「其他業」表的「收入」欄，1409、1718、2207、2905 已入庫的
季別營收是空的。用回補指令重寫這四檔的季報（不加 `--keep-existing` 才會覆寫既有列；已登錄的歷史頁直接重用，
不必加 `--refresh`；同期間的月營收也會用歷史檔重寫一次）：

```powershell
.venv\Scripts\python.exe -m bot.financial_history --root C:\skymiku\stock --symbols 1409,1718,2207,2905 --start 2019-01 --end 2026-09 --quarterly-end 2026Q3 --allow-missing --output work\mim-revenue-backfill\result.json
```

**低價股篩選報告**（#64）把價格、流動性、股權集中度、財務四組門檻套在 `data/lowprice_universe/latest.json`
上，只讀資料庫，輸出 `data/lowprice_screen/latest.md`、`latest.json` 與當日檔。門檻在
`config/lowprice_screen.json`（`null` 代表只當參考）。每項結果是 pass／fail／insufficient：歷史太短或缺某月、
某季是「資料不足」，不算通過也不算沒通過。名單換日後若有新進的代號，先替整份名單補除權息（同時重寫
`cash_dividend_years.json`，篩選用它判斷哪些代號的股利歷史已經回補過）與月營收、季報，再跑篩選：

```powershell
.venv\Scripts\python.exe -m bot.lowprice_universe --root C:\skymiku\stock --no-fetch
.venv\Scripts\python.exe -m bot.ex_rights --root C:\skymiku\stock --symbols-file data\lowprice_universe\latest.json --start 2021-01-01 --end 2025-12-31 --keep-existing --summary data\lowprice_universe\cash_dividend_years.json
.venv\Scripts\python.exe -m bot.financial_history --root C:\skymiku\stock --symbols-file data\lowprice_universe\latest.json --start 2019-01 --end 2026-10 --allow-missing --keep-existing
.venv\Scripts\python.exe -m bot.lowprice_screen --root C:\skymiku\stock
```

**低價股名單**（#65）：篩選結果由使用者看過後，併進 `config/lowprice_universe.json` 再提交（不會自動覆蓋）。
已在名單上的標的保留加入日期與加入時的數值，只更新 `latest`；不再通過的標成 `status: not_passing`，
仍然收日 K 與除權息，要不要移除由使用者決定。名單內的標的會併入每日收集的擴充名單
（`extended_price_symbols`）、除權息每日更新與 `history_fetch` 的佇列（佇列跑完一輪、隔天併入，起點 2020-01）。
`factor_research` 的 etf 名單不含這份名單。

```powershell
.venv\Scripts\python.exe -m bot.lowprice_screen --root C:\skymiku\stock --export-universe config\lowprice_universe.json --include-insufficient
```

新加入、還沒有日 K 的標的用 `kline_backfill` 一次補到 2019 年（每檔每月一次請求，結束時檢查既有資料逐筆不變）。
已有日 K 的標的只補缺的年份（用 `--end` 限定），避免重抓既有月份：

```powershell
.venv\Scripts\python.exe -m bot.kline_backfill --root C:\skymiku\stock --universe work\lowprice-kline\new.json --start 2019-01-01 --delay 3 --report work\lowprice-kline\report-new.json
```

**低價股因子報告與策略**（#66）用全市場日報快取（`data/cache/market_daily`，2019 起）每天重算「當時」的
低價股名單，不用今天的名單回推。快取要先補齊（`lowprice_universe --history-start`，只補快取、不寫名單），
曾經入選的股票要有除權息事件（#68 的配息條件要往前 5 年，事件從 2014 起）與月營收、季報。報告與回測
都只讀資料：

```powershell
.venv\Scripts\python.exe -m bot.lowprice_universe --root C:\skymiku\stock --history-start 2019-01-01 --date 2026-12-08 --max-requests 6000
.venv\Scripts\python.exe -m bot.lowprice_factor --root C:\skymiku\stock
.venv\Scripts\python.exe -m bot.lowprice_strategy --root C:\skymiku\stock --output docs\reports\lowprice-strategy.md --json work\lowprice-strategy\result.json
```

`lowprice_factor` 輸出 `docs/reports/factor-research-lowprice.md` 與 `work/lowprice-factor/results.json`；
`lowprice_strategy` 跑參數決定段、驗證段一次與隨機進場 200 次（約一小時），`--train-only` 只跑決定段。
規則與參數已凍結（2026-12-09），重跑只是重現，不能改參數。

**前瞻追蹤**把 #19 選定的兩組參數凍結，只用 2026-11-01 之後的行情記帳（詳見
`src/bot/forward_tracker.py` 開頭的說明）。之後陸續加入選股策略 C2、大跌分批加碼、低價股策略
（`lowprice`、`lowprice_lt`，名單與價格來自全市場日報快取，每次重算約多 10 秒），以及營收年增率規則（`revgrowth`，見下）。資料日前進時自動重算，結果在
`data/forward_tracking/latest.md`；手動重算：

```powershell
.venv\Scripts\python.exe -m bot.forward_tracker --root C:\skymiku\stock --force
```

**營收年增率規則**（#89，`bot.revenue_rule`）是前瞻追蹤裡的 `revgrowth`：最近一期已公告的月營收年增率在名單內排名前 40% 且為正才進場，
名單凍結在 `config/revenue_rule_universe.json`（不含 ETF 與 2330）。只讀資料庫、只跑回測，報告在 `docs/reports/revenue-rule.md`。
規則與參數已凍結（2026-12-10），重跑只是重現：

```powershell
.venv\Scripts\python.exe -m bot.revenue_rule --root C:\skymiku\stock --output docs\reports\revenue-rule.md --json work\revenue-rule\result.json
```

**個股大跌分類**（#90，`bot.crash_classify`）把個股大跌分成「大盤一起跌」與「個股自己跌」，統計之後 5／10／20／60 日的報酬。
只做研究：唯讀開啟資料庫，不改任何策略、不下單。輸出 `work/crash-classification/results.json` 與 `tables.md`，
整理後的報告在 `docs/reports/crash-classification.md`：

```powershell
.venv\Scripts\python.exe -m bot.crash_classify --root C:\skymiku\stock
```

**現價查詢**（`bot.quotes`）是各處查現價共用的一層：依用途分三級（`live` 5 秒、`watch` 60 秒、`browse` 5 分鐘內不重查），
所有行程共用 `data/quotes/cache.json`，對證交所 MIS 自我節流（一次最多 50 檔、兩次請求至少隔 2 秒，失敗退避 30～600 秒）。
後備順序是 MIS → 富果（有 `FUGLE_API_KEY` 才用）→ 資料庫最近一個交易日的收盤價。每筆報價帶來源、報價時間、年齡與品質：
`live`（盤中、夠新）、`indicative`（試撮時段，不是成交價）、`delayed`（盤中但超過 5 分鐘）、`close`（收盤後或後備的收盤價）、`none`。
儀表板「今日當沖即時追蹤」的「報價狀態」欄就是這個品質（試撮／過期／收盤價／無報價／中間價）。只讀公開資料，不登入券商。
永豐串流（`bot.quote_stream`，只訂閱行情不下單；排程器平日只在 08:30～13:30 之間啟動它，帶 `--until 13:35`，已在跑的會跑到 13:35）在跑且 `config/quote_stream.json` 的 `serve_quotes` 為 true 時，
報價層會先用串流的報價；查串流狀態用 `python -m bot.quote_stream --root C:\skymiku\stock --status`，tick 存在 `data/ticks/<日期>/`。
當沖模擬盤（`bot.daytrade_paper`，#105）讀的就是這些 tick 存檔：`.env` 設 `SCHEDULER_DAYTRADE_PAPER_ENABLED=true`（預設 false）
而且 `config/daytrade_paper.json` 存在時，排程器平日 08:50～13:40 常駐一個行程，只在內部記帳、不登入券商、不送委託，
紀錄寫在 `data/daytrade_paper/`；串流沒有在跑的日子它沒有 tick 可讀，當天不會結算。改開關後要重啟排程器。
查狀態用 `python -m bot.daytrade_paper status --root C:\skymiku\stock`，說明見 [daytrade-paper.md](daytrade-paper.md)。
設計緣由見 [quote-strategy.md](quote-strategy.md)。手動查：

```powershell
.venv\Scripts\python.exe -m bot.quotes --root C:\skymiku\stock 2330 1514
.venv\Scripts\python.exe -m bot.quotes --root C:\skymiku\stock --tier live --check 2330
```

`--odd-lot` 查盤中零股的報價，`--no-fallback` 只用 MIS，`--check` 同時查富果並列出兩個來源的價差。

**全市場掃描**（儀表板「盤中強弱排行」、「熱門個股期貨」頁下方的約 10 元成交熱度、`stock-watch-snapshot`）不經過上面那一層，
自己分批打 MIS：一批 45 檔，但每個請求送出前要和現價查詢排同一列跨行程的時槽（兩個請求至少隔 2 秒；
社群回報的上限是 5 秒 3 次），掃描自己另有 1.7 秒的下限。約 1,990 檔一次掃描約 90～100 秒；
兩個掃描同時跑、或掃描中別處也在查價時，大家輪流送，合計速率不變，只是各自變慢。
掃描等自己的間隔時不佔時槽，別的查價會排在它前面（最多等一個時槽）。節流檔讀寫失敗時掃描只靠自己的間隔，
日誌會有一則「MIS 跨行程節流沒辦法登記」的警告。連續 3 批失敗就停，並和現價查詢共用退避；
掃描途中別的行程登記了退避也會停，結果標成不完整。盯盤（`smile_watch`）自己的報價請求還不在這一列裡。
儀表板不會自動重掃：排行要按「搜尋市場」；成交熱度快取的是整份掃描結果（5 分鐘），
改價格區間、檔數、排除 DR 只是重新篩選同一份結果，不會重掃，頁面上有上次掃描時間，要新的報價按「重新掃描」。
`SCHEDULER_WATCH_SNAPSHOT_INTERVAL_MIN`（預設 0＝停用）最少 5 分鐘：設成 1～4 時排程器一律用 5
（`config.WATCH_SNAPSHOT_MIN_INTERVAL_MIN`），並在啟動時的排程器日誌記一次警告。

儀表板「台股行事曆」頁開啟與重新整理時只讀本機快取（`data\calendar\`），不連網，頁面上的「各來源上次更新時間」
列出法說會、上市／上櫃除權息、全球科技事件、國際展覽各自的更新時間；沒有本機資料的來源標成「尚未取得」
（資料未取得，不代表沒有事件）。要最新資料按「連網更新資料」，按一次更新一次（MOPS、證交所、櫃買與多個科技活動網頁）。
排程器每天的行事曆更新、「LLM 法說分析」頁的 24 小時檢查（失敗後 30 分鐘才重試）都不受影響。

隔夜重點各頻道的結果在 `data\overnight_brief\latest.json` 的 `notify_results`（`ok`／`failed`／`skipped`）；早上失敗的頻道會在 08:50 那次補送完整的一則（早上全部頻道都失敗時也會補；當天之後每次執行都只補還沒送到的頻道）。
本機通知停用時記 `skipped`，不算送出。
08:00 那次整個沒跑（電腦當時沒開，當天的 `runs` 沒有 `morning`）而且當天還沒有任何頻道送出過時，08:50 那次會發第一則完整的通知。
每日研究跑完會送一則進度摘要（完成幾檔、待完成、原因），分「模型無法使用／部分完成／全部完成」三級，每級一天最多一則；
只有一個頻道失敗時，之後同一級的執行只對那個頻道補送，最多 3 次。
結果在 `data\daily_research\<日期>\notify.json`；不想送就加 `--no-notify`。兩者成功與失敗都會寫進 `log\`（搜尋「已送出」「沒送出的頻道」）。

---

## 〇・四、實際持股的微笑盯盤（只提醒、不下單）

微笑策略只認模擬帳戶的部位。要用微笑規則盯券商帳戶裡的實際持股，用：

```powershell
.venv\Scripts\python.exe -m bot.smile_watch --symbol 1514 --reference 105
```

- **排程**：`config/smile_watch.json` 存在時，排程器會有 `smile_watch` 工作（平日 09:00～13:30，
  執行 `--config config/smile_watch.json --max-minutes 50`；每輪 50 分鐘正常結束、下一分鐘再啟動，
  避開 `scheduler_job_timeout_seconds`）。`SCHEDULER_SMILE_WATCH_ENABLED=false` 可停用。
  改名單不用重啟排程器（下一輪就會讀到）；第一次新增名單檔才要重啟。盤中這個工作幾乎一直是
  running，重啟排程器前「沒有工作在執行」的檢查可以不算它（重啟時它會跟著排程器結束，新排程器約 1 分鐘內重新啟動）。
- 名單格式：`{"targets": [{"symbol": "1514", "reference": 105}]}`；每筆可加 `stop_loss_pct`
  （覆寫 `SMILE_SYMBOL_STOP_LOSS_PCT`）與 `holding`（`"4@85.65"`，手動給張數與均價、不讀券商）。
- 啟動時與之後每 30 分鐘唯讀查詢一次券商實際庫存（只登入與列出持股），整個部位視為一批、
  成本用券商的均價。名單內的標的沒有庫存時不盯，之後買進會在下一次查詢時開始盯。
  查詢在獨立的子行程做（`python -m bot.broker_query`，查完就結束，最多等 120 秒），
  盯盤行程本身不登入券商；日誌出現「券商查詢子行程…」就是這一步的結果。
- 每 20 秒輪詢公開資訊觀測站的報價（成交價優先，這一輪沒有成交價時用委買委賣中間價）；
  手動執行時 13:30 自動結束。假日沒有當日報價，不會有任何判斷。
  中間價的買賣價差超過 2 檔（冷門股常見）時不拿來判斷，改向富果要一次成交價；富果沒設定（沒有 `FUGLE_API_KEY`）、
  查詢失敗或沒有當日成交價時，這一輪這一檔不判斷，日誌會記「只有委買委賣中間價…買賣價差 N 檔…這一輪不判斷」，
  其他檔照常。試算撮合的報價同樣不觸發提醒。`--once` 手動檢查不套用這兩個判斷。
- 訊號：`take_profit`（回到標準價且整個部位有淨利，或達 `SMILE_TAKE_PROFIT_PCT`）、
  `breakeven`（部位轉為淨利）、`stop_loss`（達 `SMILE_SYMBOL_STOP_LOSS_PCT`，可用
  `--stop-loss-pct` 覆寫）、`stop_near`（距停損價 3% 以內）、`add_buy`（跌幅已達階梯且張數低於
  `MAX_LOT_PER_SYMBOL`）。同一個訊號每個交易日只提醒一次。
- 輸出在 `data/smile_watch/`：`status-<代號>.json`（最新狀態）、`alerts.jsonl`（每次提醒）、
  `state.json`（當天已提醒的訊號）。提醒會跳本機通知（見下方）；有設定 Telegram、Discord 私訊另外推播（各通道互不影響）。
  兩個通道各自送，任何一邊出錯都不影響另一邊。
- **持股開盤跳空**（`open_gap`）：當天第一筆成交（MIS 開盤價 `o`；沒有 `o` 時用當天第一次拿到的
  成交價 `z`，不用委買委賣中間價）相對昨收的漲跌幅，絕對值達門檻就提醒一次，每檔每天最多一次，
  之後盤中的漲跌不再判斷。門檻是名單檔的選配欄位 `"open_gap_alert_pct": 3`（缺欄位用 3，`0` 停用）。
  涵蓋名單內有庫存的標的，以及 `data/smile_watch/holdings.json` 裡名單外的持股（同一次 MIS 請求，
  只讀不寫這個檔）。通知範例：`持股開盤跳空 1514：開高 +3.2%｜第一筆成交 108.36｜昨收 105.00（開盤價）`。
- **本機通知**（`bot/local_notify.py`，`LOCAL_NOTIFY_ENABLED=false` 可停用）：在這台電腦跳 Windows
  桌面通知，不經外部服務、不用額外套件。做法和 Hello Streamer 用的 winotify 相同，通知上的程式名稱是
  「股票研究 Stock Lab」（要關閉或調整，在 Windows 設定 → 系統 → 通知裡找這個名稱）。排程器的程序在工作階段 0（S4U），從那裡發的通知不會出現在
  桌面，所以背景程序只把通知寫進 `data/notifications/pending/`，再觸發排程工作
  「SkyMiku Stock Local Notify」（以互動方式登入）到桌面上顯示。這個工作要先註冊一次：
  `powershell -ExecutionPolicy Bypass -File scripts\install_local_notify_task.ps1`（加 `-Remove` 移除；
  不需要系統管理員）。沒註冊時通知留在佇列、log 會有一則警告；排隊超過 12 小時的不再跳出。
  沒有登入桌面時不會顯示，下次登入時補跳。檢查：`python -m bot.local_notify --status`；
  測試：`--test "標題\n內文"`（直接顯示）、`--queue-test "標題\n內文"`（走排隊與排程工作）。
  紀錄在 `data/notifications/history.jsonl`。Windows 的「請勿打擾」開啟時通知只會進通知中心。
- 程式不建立也不送出任何委託，買賣由使用者自己操作。沒有逐批成交紀錄，所以不知道已經買過
  哪幾階；也沒有「時事＋即時股價」的情緒賣出判斷。

---

## 〇・五、ETF 關注名單（主動式＋大型被動式）

從 ETF 持股收斂出比較需要關注的股票。每輪 `daily_inputs` 會自動重算，也可以手動執行：

```powershell
.venv\Scripts\python.exe -m bot.etf_focus --print
```

- 輸出在 `data/etf_focus/`：`latest.md`（報告）、`latest.json`、`<持股日期>.json`（每天留一份，
  之後才有歷史可以檢驗這份名單有沒有用）。
- **被動式 ETF 名單**在 `config/passive_etfs.json`（目前 0050、0056、00878、00919、00940、00713）。
  加一筆 `{"symbol": "代號", "name": "名稱"}` 即可，持股來源預設用 etfinfo.tw；改名單不用重啟排程器。
  名單內的 ETF 會一起抓持股、它們和持股的日 K 也併入每日收集的擴充名單。006208 和 0050 追蹤同一個
  指數，列入會重複計數；00929 的持股頁解析不到完整持股。
- 主動式與被動式**分開計數**：被動式照指數規則選股，只當背景資訊。跟單策略、共識訊號、研究焦點
  （`load_active_etfs`）仍只看主動式；持股收集、每日日 K、新鮮度檢查、關注名單用 `load_tracked_etfs`。
- 只納入台股權重合計 ≥ 50% 的 ETF。加減碼用股數比較（約 28 天前的那一期），並扣掉整檔 ETF 的
  規模變化（兩期共同持股的股數比值中位數），扣掉後變動超過 ±5% 才算。
- 標籤：共識核心（一半以上的主動式持有）、主動加碼／主動減碼（淨加碼家數達主動式的 20%、至少 3 家）、
  被動納入／被動剔除（比較期間指數調整）。門檻是暫定值，寫在 `bot/etf_focus.py` 開頭。
- 這是關注名單，不是買賣訊號：持股快照從 2026-09 才開始累積，沒有足夠歷史可以驗證。

### 自己的持股也併入每日收集

每日收集的擴充名單除了 ETF 與 ETF 持股，還包含使用者實際持有或曾經持有的股票（`bot/held_symbols.py`），
兩個來源取聯集、只增不減：

- `config/held_symbols.json`：手動維護，`{"symbols": ["1514"]}`。想固定追蹤的股票加在這裡。
- **成本認定 `sell_latest_first_since`**（名單內每檔可選，例：`"2026-11-23"`）：券商賣出時一律扣最舊的
  一筆買進，帳面均價會往近期買價靠攏。設了這個日期後，這天起的賣出改認定為賣掉「賣出當天以前、最近
  買進」的那筆，均價、損益兩平與停損價都照這個認定算（`bot/lot_view.py`）。兩種認定的已實現加未實現
  總和相同，只是分法不同。資料來自券商的逐筆庫存與已實現損益明細（唯讀查詢）；對不起來或查詢失敗時
  沿用券商帳面均價並寫警告。明細在 `data/smile_watch/lots-<代號>.json`，系統匣會標出兩種均價。
  限制：只有日期沒有時間，同一天先賣後買會被當成賣掉當天買的；只處理整張。
- `data/held_symbols_seen.json`：微笑盯盤每次讀券商庫存時，把查到的所有持股（含不在盯盤名單的、零股）
  自動記下。賣掉後仍留著；要移除就手動刪掉那一筆。盯盤沒在跑（沒有 `config/smile_watch.json`）時
  不會自動記錄，新買的股票要手動加。

---

## 〇・六、系統匣（前台顯示與管理）

```powershell
.venv\Scripts\pythonw.exe -m bot.tray          # 不帶主控台視窗；加 --show 啟動後直接開主視窗
```

- 要在登入的桌面執行，同一個桌面只會有一份。它是前台：只讀背景工作寫好的狀態檔，不登入券商、
  不下單；排程器照舊在背景執行，關掉系統匣不影響資料收集。
- **圖示**：深藍圓角方塊加白色 S（造型同 Hello Streamer），外框顏色代表狀態：綠＝正常、黃＝有警告、紅＝有問題（排程器超過 3 分鐘沒有心跳、或新鮮度檢查有失敗）、
  灰＝讀不到狀態。每 15 秒更新。Windows 預設把新圖示收在工作列的「^」裡，拖到工作列上才會常駐顯示。
- **左鍵**：主視窗（持股損益與距停損、要注意的檢查項目、最近通知、ETF 關注名單摘要）。外觀對齊
  Hello Streamer（customtkinter 深色主題、同一組配色）。它是一般視窗，工作列看得到、可以最小化。
- **持股**：列出券商回報的全部庫存（含零股與不在盯盤名單的）。盯盤中的顯示即時損益、損益兩平與停損；
  其餘的只有券商那次查詢當下的價格與損益，查詢時間寫在卡片最下面。來源是
  `data/smile_watch/holdings.json`，由微笑盯盤每次讀券商庫存時重寫（盤中約每 30 分鐘；盤外不更新，
  要立刻更新可執行 `python -m bot.smile_watch --config config/smile_watch.json --once`）。
- **按視窗的 X**：預設收進系統匣，程式繼續執行，從圖示再點開。視窗右上的「關閉時最小化到系統匣」
  開關關掉後，按 X 會結束系統匣程式（背景排程不受影響）。設定存在 `data/tray/settings.json`。
- **右鍵**：開啟儀表板、ETF 關注名單、前瞻追蹤、今日摘要、通知與盯盤提醒紀錄、log 資料夾，以及下面的「管理」。
- **儀表板**：沒在執行時由系統匣啟動（127.0.0.1:8501，紀錄在 `log/tray_dashboard.log`），再用 Edge 的
  應用程式模式開獨立視窗；選單另有連結可用預設瀏覽器開。由系統匣啟動的儀表板會在系統匣結束時一起關。
- **管理**（右鍵選單的「管理」子選單；主視窗最下面的「管理」卡片有同樣的按鈕）。管理動作由系統匣的
  Tk 執行緒觸發，耗時的放背景執行緒，同時只跑一個，結果用本機通知回報：
  - **立即收集一次**：依序跑 `bot.daily_collection` 與 `bot.daily_research --collect-only`，輸出附加到
    `log/tray_collect.log`。背景的 `daily_inputs`／`collection`／`research` 正在跑時拒絕；兩個指令回
    結束碼 4（背景已有人在收集）時視為略過。
  - **排程器 → 啟動／停止／重啟**：用 PowerShell 對 Windows 排程工作「SkyMiku Stock Daily Scheduler」
    做 `Start-`／`Stop-ScheduledTask`，停止時等排程器程序（`scheduler_status.json` 的 pid）結束，
    最多 30 秒。停止與重啟會先跳確認視窗；**有工作正在執行（盯盤除外）時拒絕**，避免打斷收集或研究。
    盯盤不算在內（盤中整段都在跑），所以盤中重啟會讓盯盤中斷到下一分鐘被重新啟動。
    排程器啟動的工作子行程（`smile_watch`、`quote_stream`、`research`、`daily_inputs`…，連同它們再起的子孫）
    都在排程器持有的 Windows job object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）裡：排程器一結束——包括
    `Stop-ScheduledTask` 強制結束、信號處理程式來不及跑——OS 就把它們一併結束，不會留下舊的盯盤或串流
    跟新排程器派送的重複執行。所以盤中重啟時盯盤與永豐串流會中斷約 1 分鐘，新排程器啟動後照原本邏輯重新派送；
    狀態檔裡原本 `running` 的工作會標成 `interrupted`。放進 job 失敗（例如外層 job 不允許巢狀）時排程器日誌記一次
    警告「無法放進 job object」，子行程照常執行，但排程器結束時不會跟著結束（退回舊行為）。
    只有排程器啟動的工作在 job 內；系統匣、儀表板啟動的程序與 `SCHEDULER_SUPERVISE_MONITOR` 的監測子行程不受影響。
  - **盯盤（實際持股提醒）**：點一下切換啟用／暫停（打勾＝啟用）。暫停後排程器不再啟動盯盤、執行中的
    盯盤下一輪就結束，**停損與獲利訊號都不會判斷**，直到恢復；暫停時圖示變黃。`--once` 手動查詢不受影響。
  - **盯盤通知 → 暫停 1 小時／暫停到今天結束／恢復通知**：期間盯盤照常判斷、照常寫
    `alerts.jsonl` 與狀態檔，但不送 Telegram、本機通知與 Discord（日誌留一筆「盯盤通知暫停中，未送出」）。
    **暫停期間的提醒恢復後不會補發**。到期自動恢復。
  - **Kill Switch**（打勾＝已拉起）：同儀表板的做法，正式與模擬兩邊的旗標檔一起建立／移除；拉起與解除
    都會先確認。拉起時圖示變黃。
  - **登入時自動啟動**（打勾＝已啟用）：在目前使用者的 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
    寫一個值 `StockLabTray`（`pythonw.exe -m bot.tray --root <專案根目錄>`），不需要系統管理員。
    關掉的方法：取消選單的勾，或到「工作管理員 → 啟動應用程式」停用，或刪除該登錄值。
  - 盯盤與通知的暫停開關存在 `data/control/watch_control.json`
    （`{"watch_paused": bool, "notify_paused_until": "ISO 時間"}`）；檔案壞掉或讀不到一律視為沒有暫停，
    不會讓盯盤或通知停掉。
- 相依：`pystray`、`customtkinter`（2026-11-20 新增）。狀態來源見 `bot/tray/status.py` 開頭。

---

## 〇・七、美股隔夜重點

每個平日 08:00 產生一次、08:50 再更新一次，內容是美股行情、台指期夜盤、隔夜美國新聞的候選清單，以及模型整理的重點。

- 模型摘要：用 `.env` 設定的模型（`LLM_PROVIDER`）把行情、夜盤與前 30 則候選新聞整理成一句總結、3～5 個重點（標利多／利空／中性、相關台股、來源連結）與開盤前觀察。當天已有成功的摘要就沿用，不會再呼叫一次。加 `--no-model` 可以不呼叫模型。
- 模型不能用時，`summary.status` 是 `unavailable`，`summary.note` 會寫實際原因（例：「設定的模型 gpt-6-sol 不在這個 Codex 帳號目前可用的清單，要改 .env 的 CODEX_APP_SERVER_MODEL」、額度用完到什麼時候、登入失效），通知裡也會顯示這句話，並改列規則篩選的焦點新聞。
- 通知內容：Discord 是一張卡片（指數、台股 ADR 與折溢價、科技股強弱、夜盤、匯率、重點或焦點新聞）加一張圖（隔夜漲跌幅橫條、近 22 個交易日走勢），圖另存 `data/overnight_brief/<日期>.png`；卡片送不出去時退回純文字。Telegram 是同內容的長版文字。本機通知維持四行短版。顏色依台股習慣：紅漲、綠跌。
- 08:00 那則送出時還沒有摘要、08:50 才產生的話，會在 Discord 與 Telegram 補送一則只有摘要的訊息（一天最多一次，`summary_notified_at` 記錄）。

```powershell
uv run --offline --no-sync python -m bot.overnight_brief --root . --slot morning
```

- `--slot morning` 是 08:00 版，當天第一次會跳一則本機通知；`--slot preopen` 是開盤前更新，不發新的通知，只補送（早上沒送到的頻道、晚到的模型摘要）。加 `--no-notify` 可以完全不通知。
- 例外：`morning` 當天整個沒跑（08:00～08:49 電腦沒開，`runs` 裡沒有 `morning`）、而且當天還沒有任何頻道送出過時，`preopen` 那次會當成第一則來發，內容與 `morning` 發的相同（本機、Telegram、Discord 都送）。`morning` 只要跑過，不論有沒有送成功（包含加了 `--no-notify`），`preopen` 就只走上面的補送，不會多發一則。
- 部分行情抓不到（某個指數或個股來源沒有回應）時，`warnings` 會多一條「美股行情缺少：<名稱>…」（超過 4 個只列前 4 個加總數），缺的名稱另記在 `market.missing`。這條排在其他警告之後：本機通知的「注意」只顯示第一則警告，Telegram 長文與 Discord 卡片的「注意」區顯示前 3 則，這條被擠到第 4 則之後時會另外補上。全部指數都抓不到時是「行情取得失敗」，不會再列這條。
- 輸出在 `data/overnight_brief/<日期>.json` 與 `latest.json`。同一天重跑會覆寫內容，`runs` 保留每次產生的時間。
- 看的地方：系統匣視窗的「美股隔夜」卡片（行情與提醒），儀表板「美股隔夜重點」頁（完整行情、候選新聞與連結）。
- 新聞範圍：前一個平日 21:00 到產生當下，只取美國來源、排除官媒。來源是每日 RSS 存檔，所以**前提是電腦整晚開著**；連續兩小時以上沒有收到任何新項目時，檔案的 `warnings` 會寫出是哪一段。
- 行情每次都重新抓（不沿用當天的快取）。為什麼：當天的行情快取可能是美股盤中抓的，不是收盤。重抓也會更新 `data/macro/` 當天的快取。
- 候選新聞是規則篩選（同一件事越多家報導排越前面），是交給模型的前置步驟，不是重要性判斷。同一件事可能被拆成好幾則。
- 排程設定：`SCHEDULER_OVERNIGHT_BRIEF_ENABLED`（預設 true）與 `SCHEDULER_OVERNIGHT_BRIEF_TIME`、`_END_TIME`、`_UPDATE_TIME`、`_UPDATE_END_TIME`。台股休市日不會另外判斷，平日都會產生。
- 台指期夜盤：每次產生時一併抓 TAIFEX MIS 的盤後行情（`bot.night_futures`），寫進 `night_futures` 欄位、通知多一行、系統匣與儀表板也會顯示；同時存到 `data/night_futures/<夜盤開始日>.json` 與 `latest.json`，原始回應登錄為 `taifex_mis_night`。連不上或對方故障（5xx）時隔 60 秒再試、最多兩次；網站要求人工驗證（403）時不重試也不繞過，通知寫明原因。富果的期貨行情用現有金鑰會被拒（2026-12-25 實測 403），不能當備援。
  - 為什麼不用期交所 OpenAPI 的日報：日報收盤後才更新，夜盤那一列記在夜盤結束後那個交易日，早上 08:00 還拿不到昨晚的夜盤。
  - 日期：檔名與 `session_date` 是夜盤「開始」那天（例：11-24 15:00～11-25 05:00 記為 11-24），`for_trading_day` 是它對應的下一個交易日（排除週末與 `config/market_holidays.json` 列的休市日）。漲跌幅相對前一個日盤的結算價；`vs_spot_close_pct` 相對加權指數前一日收盤，含正逆價差。
  - 單獨執行：`uv run --offline --no-sync python -m bot.night_futures --root .`（`--json` 印完整紀錄，`--no-save` 不寫 `data/night_futures/`）。夜盤進行中執行也可以，`closed` 會是 false。
  - 夜盤目前只供參考，不進任何交易規則，也沒有歷史資料可回測（從 2026-11-25 起每天累積）。

## 一、每日操作流程

### 盤前（08:00 ~ 09:00）

1. **確認環境**
   ```powershell
   cd C:\skymiku\stock
   ```

2. **檢查 .env 設定**
   - 確認 `RUN_MODE`：預設為 `watch`（看盤不下單）；`report` 公開延遲資料報表；`trade` 需明確設定（當沖實單預設封存）
   - 確認 `SYMBOLS` 是否需要更新（今天要監控哪些股票）
   - `trade` 模式才需要確認 `SIMULATION` 設定（`true` = 模擬，`false` = 實單）

3. **啟動機器人**
   ```powershell
   uv run stock-bot
   ```

   不使用 Shioaji API 的報表模式：
   ```powershell
   $env:RUN_MODE="report"; $env:SYMBOLS="2330,0050"; uv run stock-bot
   ```

   使用 Shioaji 行情但不下單的看盤模式（與預設相同，可省略）：
   ```powershell
   $env:RUN_MODE="watch"; uv run stock-bot
   ```

4. **確認啟動成功**

   正常啟動的 log 順序（範例為 `run_mode=watch`）：
   ```
   [INFO] main: === Stock Bot 啟動 ===
   [INFO] main: 組態載入完成 (run_mode=watch, market_source=shioaji, simulation=true)
   ```

   交易／券商連線層另用 `stock-preflight`；研究／資料完整性請用
   `stock-system-preflight` 與只讀 `stock-data-audit`（見上方「零」節），
   不要把歷史驗證快照當成目前計數。

5. **確認 Telegram 通知**

   如有設定 Telegram，你會收到啟動通知。

### 盤中（09:00 ~ 13:30）

- 機器人自動運行，不需手動介入
- 可透過終端 log 或 Telegram 即時監控狀態
- 重要事件（買進、賣出、停損）都會自動通知

### 收盤後（13:30 ~）

1. **確認機器人結束**

   正常結束的 log：
   ```
   [INFO] strategy: 所有部位已清空，策略結束
   [INFO] recorder: 交易紀錄已匯出: data/trades_2026-05-12.csv
   [INFO] main: 交易摘要:
   成交筆數: 4
   買進金額: 600,000
   賣出金額: 618,000
   商品: 2330, 0050
   [INFO] main: === Stock Bot 結束 ===
   ```

2. **檢查交易紀錄**
   - `trade` 模式 CSV 檔案位於 `data/trades_YYYY-MM-DD.csv`
   - 欄位: datetime, symbol, action, price, quantity, ordno, custom_field, amount
   - `watch/report` 模式位於 `data/reports/signals_YYYY-MM-DD.csv` 與 `report_YYYY-MM-DD.csv`

3. **檢查 log 檔案**
   - Log 位於 `log/` 目錄
   - 每個模組有獨立的 log 檔：`main_2026-05-12.log`、`broker_2026-05-12.log` 等

## 二、手動停止

### 正常停止

按 `Ctrl+C`，系統會：
1. 收到 SIGINT 信號
2. 呼叫 `strategy.stop()`
3. 匯出交易紀錄
4. 發送 Telegram 停機通知
5. 登出 Shioaji
6. 結束程式

### 強制停止

如果 `Ctrl+C` 無回應，按第二次 `Ctrl+C` 強制終止。

**注意**: 強制終止不會匯出交易紀錄，但 log 檔仍然可查。

## 三、Log 檢查指南

### Log 位置

```
log/
  main_2026-05-12.log      ← 主程式流程
  broker_2026-05-12.log    ← 連線、訂閱、下單
  strategy_2026-05-12.log  ← 策略判斷、部位變化
  recorder_2026-05-12.log  ← 紀錄匯出
  notifier_2026-05-12.log  ← 通知發送
```

### 重要 log 訊息

| Log 內容 | 意義 |
|----------|------|
| `[進場] 2330 漲幅 2.5%` | 觸發進場條件 |
| `成交回報: Buy 2330 2 張 @ 600.00` | 買入成交 |
| `[停損] 2330 PnL=-3.5%` | 觸發停損 |
| `[移動停利] 2330 PnL=6.2% 高點=636.00 回撤=2.1%` | 觸發移動停利 |
| `全出場: 2330 2 張 (市價 IOC)` | 收盤清倉 |
| `[虛擬買入] 2330 600.00 x 1` | watch/report 模式產生 `would-buy` 訊號 |
| `[虛擬賣出] 2330 610.00 x 1` | watch/report 模式產生 `would-sell` 訊號 |
| `嘗試重連 (1/10)` | 行情斷線，開始重連 |
| `重連成功!` | 重連成功 |
| `已達重連上限` | 重連失敗，需人工處理 |

> **持倉用詞**：策略 log 用「部位」；券商 API 用「庫存」；`PositionInfo` 稱「持倉」；投組分析用「持股」。對照見 [glossary.md](glossary.md)。

### 過濾特定 log

```powershell
# 只看進出場相關
Select-String -Path "log\strategy_*.log" -Pattern "\[進場\]|\[停損\]|\[移動停利\]|全出場|成交回報"

# 只看錯誤
Select-String -Path "log\*.log" -Pattern "ERROR|EXCEPTION|失敗"

# 只看特定股票
Select-String -Path "log\strategy_*.log" -Pattern "2330"
```

## 四、異常處理

### 4.1 登入失敗

**症狀**: `登入失敗` 錯誤，程式直接結束

**排查步驟**:
1. 確認 `.env` 中 `API_KEY` 和 `SECRET_KEY` 是否正確
2. 確認 API 權限是否已在 iLeader 開通
3. 確認網路連線正常
4. 確認 Shioaji 服務狀態: https://www.sinotrade.com.tw/

### 4.2 行情斷線

**症狀**: Log 出現 `嘗試重連`

**系統行為**: 自動進行指數退避重連（5s → 10s → 20s → ... → 120s，最多 10 次）

**成功**: Log 顯示 `重連成功!`，系統自動恢復

**失敗**: Log 顯示 `已達重連上限 (10 次)，放棄重連`
- 手動停止程式（`Ctrl+C`）
- 確認網路連線
- 重新啟動

### 4.3 下單失敗

**症狀**: Log 出現 `下單失敗` 或 `委託失敗`

**常見原因**:
- 憑證過期或未啟用 → 重新下載憑證
- 資金不足 → 檢查帳戶餘額
- 合約不存在 → 確認股票代碼
- 已超過漲跌幅限制 → 正常行為，不需處理

### 4.4 Telegram 通知失敗

**症狀**: Log 出現 `Telegram 發送失敗`

**排查步驟**:
1. 確認 `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID` 正確
2. 確認 Bot 沒有被停用
3. Telegram 通知失敗不影響交易，可忽略。程式已處理的情況：超過 4096 字會截短；HTML 解析失敗
   （內容含未跳脫的 `<`、`&`）改用純文字重送；被限流且等待 5 秒內、5xx、或連線建立失敗時重試一次。
   背景送出（交易通知、盯盤提醒）遇到限流、5xx、連線或逾時而沒送到時，依序等 30 秒、2 分鐘、5 分鐘各補送一次
   （開頭是「（補送，原訂 HH:MM）」），三次都失敗記一行 `Telegram 補送 3 次後仍沒送到，放棄`；
   token 無效、chat not found 不補送；行程結束時還沒補送的會遺失。交易通知在 Discord 有設定時也會送 Discord（見 4.4.1）
4. 用測試指令確認：`uv run python -m bot.notifier --test "測試訊息"`（不會印 token）
5. 美股隔夜重點（早上那次，`--slot morning`，沒加 `--no-notify`）會同時發本機通知與 Telegram；
   兩個通道互不影響，只要任一個送出就會寫入 `notified_at`。preopen 那次不發新的，只補送早上沒送到的頻道。
6. 還沒有 Bot：在 Telegram 找 `@BotFather` 發 `/newbot` 取得 token，對 Bot 發訊息後開
   `https://api.telegram.org/bot<TOKEN>/getUpdates` 找 `chat.id`，填入 `.env`（細節見 `docs/setup.md` Step 4）

### 4.4.1a Discord 聊天室互動（指令與提問）

排程器的 `discord_chat` 工作全天托管 `python -m bot.discord_chat`（有 `DISCORD_BOT_TOKEN`、`SCHEDULER_DISCORD_CHAT_ENABLED=true` 才排）。
只讀本機資料，不登入券商、不下單；不需要開 Message Content 特權。

**各頻道的面板**（`bot.discord_panel.ROOMS`）：每個頻道各有一則釘選的面板，按鈕依用途不同。連上時自動放好；內容改版就地更新，不會重貼。
點按鈕就能查，需要股票時跳出輸入框，結果只有點的人看得到；查完一檔，下面的按鈕可以接著看同一檔的報價、公告、研究。

| 頻道（設定） | 面板的按鈕 |
| :-- | :-- |
| `DISCORD_CHANNEL_IDS`（隔夜重點） | 報價、個股、研究、問 AI、公告、隔夜重點 |
| `DISCORD_CHANNEL_INTRADAY`、`DISCORD_TRADE_CHANNEL_IDS` | 報價、公告、庫存、暫停與恢復提醒 |
| `DISCORD_CHANNEL_ANALYSIS` | 研究、個股、隔夜重點、問 AI、今日流程 |
| `DISCORD_CHANNEL_COLLECTION` | 今天抓取結果、抓不到的來源、公告、今日流程 |
| `DISCORD_CHANNEL_SYSTEM` | 系統狀態、今天工作總表、今日流程、通知紀錄、抓不到的來源、頻道管理 |
| 機器人建立的「股票查詢」；身兼多種用途的頻道；只設定了主要頻道時 | 全部 |
| 機器人建立的「ai問答」 | 問 AI |

`DISCORD_CHANNEL_DEV` 不放面板。每個面板都有「使用說明」。其他頻道要放就在那裡用 `/面板`；被刪掉的面板不會自動重放。
沒有釘選權限（Pin Messages）時照樣放，只是不釘選。位置記在 `data/discord_chat/panel.json`。

**看流程**（`bot.discord_ops`，只讀狀態檔，不開資料庫、不呼叫模型，研究在跑時也能點）：
今日流程（蒐集 → 檢核 → AI 分析 → 通知 → 聊天室，加上目前的系統異常）、今天抓取結果、抓不到的來源、今天工作總表（和每晚 21:30 同一份，只是現在就算）、通知紀錄。

**AI 問答是一段一段的對話**（`bot.discord_conversation`）：
- 在頻道裡問，機器人開一個討論串回答；「ai問答」頻道是公開討論串，其他頻道是只有你（和伺服器管理員）看得到的私人討論串。
  在頻道裡 @機器人 提問時，問題本來就公開，所以從那則訊息開公開討論串。
  需要「建立公開討論串」「建立私人討論串」「在討論串中傳送訊息」；沒有權限時直接回在原地。
- 在討論串裡按「繼續問」或 @機器人 就能接著問（例如「那聯電呢」）。私訊是另一段對話，直接打字即可。不同的討論串、頻道互不相干。
- 接續時只把前三題的「問題」交給模型補成一句完整的問題（提示詞 `chat_followup`，多一次很短的呼叫），再重新查資料；上一題的回答與數字不帶過去。
  補出來的句子多了前文沒有的數字就不採用。看起來完整的問題不補。私訊與頻道隔一小時算新話題，或用「新話題」。
- `data/discord_chat/conversations/` 只存問題與時間，30 天沒動就清掉。
- 回答裡的大金額換成億元或萬元、百分比留兩位小數；問題裡寫「千元」或「完整」時照資料原文。
- 問個股的營收、財報、估值、技術面、籌碼時直接用正式資料表；問新聞、公告或沒指定股票時要另外搜尋證據索引，會慢很多。
- （選用）討論串裡直接打字也能接著問：Developer Portal → Bot → 開 Message Content Intent。不用改設定，機器人十分鐘內會發現並自己重連。
  開了之後 Discord 會把頻道訊息內容都傳給機器人，但程式只看自己開的討論串裡、有提問權限的人打的字，其他一律不看不記。

**連線狀態**：每分鐘寫一次 `data/discord_chat/status.json`。排程器顯示執行中、但 15 分鐘沒有心跳回音時，系統異常通知會多一項「聊天機器人沒有連上 Discord」。

**頻道管理**（`bot.discord_channels`）：擁有者用 `/頻道管理` 或面板按鈕建立、改名、刪除頻道。機器人只動自己建立的（名單在 `data/discord_chat/channels.json`；
刪掉這個檔案，機器人就不再認得那些頻道），刪除要選了再確認一次。機器人的身分組要有「管理頻道」，釘選要有「釘選訊息」；不要給「管理員」。
建議的分類與頻道在程式的 `PLAN`；本機也能執行：`python -m bot.discord_channels --check`（只看不改）、`--setup`（建立缺少的）。

| 指令 | 誰能用 | 內容 |
| :-- | :-- | :-- |
| `/報價`、`/個股`、`/公告`、`/研究`、`/隔夜重點`、`/抓取`、`/來源`、`/說明` | 頻道裡的人 | 讀本機已有的資料（報價會查公開行情），不呼叫付費模型 |
| `/問`、`/新話題`、@機器人加問題、私訊問題 | 擁有者與 `DISCORD_ASK_USER_IDS` | 走 `bot.ask`，會呼叫付費模型；全部人合計每天最多 `DISCORD_ASK_DAILY_LIMIT` 次（預設 0＝不限），一次提問最多三次模型呼叫 |
| `/庫存`、`/狀態`、`/流程`、`/總表`、`/通知紀錄`、`/暫停通知`、`/恢復通知`、`/面板`、`/頻道管理` | 擁有者（`DISCORD_USER_ID` 的第一個人） | 回覆只有本人看得到；在頻道裡用 @ 問會被要求改用斜線指令 |

- @機器人或私訊只打代號（`2330`）等於 `/個股`，打 `報價 2330` 等於同名指令，打 `help`、`選單` 或只 @機器人會列出說明與按鈕，其他文字當成 AI 提問。
- 先在本機看回答、不連 Discord：`python -m bot.discord_chat --preview "報價 2330"`（提問一樣會花費）。
- 程式檔或 `.env` 改變後，行程會在閒置時自己結束，一分鐘內用新的重新啟動，不必重啟排程器。日誌在 `log/discord_chat_<日期>.log`。
- 整理最近出現過的「找不到」與錯誤（只讀、不呼叫模型）：`python -m bot.discord_problems --root . --hours 24`，列出機器人的警告與查無結果、沒有答案的 AI 提問、通知裡提到失敗的那幾行。
- 錯誤提示一律寫「原因」和「處理」（`bot.problem_notes`）：Discord 送出通知前，每一項錯誤下面補一行「↳ 原因：…。處理：…。」；同一則裡同樣的說明只寫一次，放不下就不加，不會擠掉原文；認不出來的錯誤寫「還沒查出來」。機器人答不出來時也會寫缺什麼資料、為什麼。新的錯誤種類加在 `_RULES`。
- 修好一個使用者看得到的錯誤，就在 `config/problem_fixes.json` 加一筆（問題、原因、修正），當晚的工作總表會列在「最近處理好的錯誤」，每筆只講一次。
- 「最新」的定義：日資料是最近一個交易日的那一份、營收與季報是最近一期已公布的，不是「24 小時內抓到的」，所以週末與休市日也答得出來；交易日 18:00 前問「今天、目前、即時、剛剛」而今天的資料還沒進來時，不拿前一天的充數。
- 大盤、美股指數、重大訊息都查本機資料，不需要開即時來源（`STOCK_ASK_LIVE`）。
- 金融保險業的季報欄位修正前，`/研究` 不顯示那些公司的報告（`FINANCIAL_NOTE`）；修好後要拿掉這個限制。

### 4.4.1 Discord 通知（私訊與伺服器頻道）

盯盤提醒、美股隔夜重點（morning 那次）、每日研究摘要、系統異常通知（4.4.4）、看門狗通知會同時送 Discord；模擬盤的交易通知（啟動、買進、賣出、收盤、錯誤、進場被風控擋下等，#136）也會。目的地有兩種，可以並用：
`DISCORD_USER_ID`（私訊對象）與 `DISCORD_CHANNEL_IDS`（伺服器頻道，頻道裡的人都看得到），兩者都能用逗號分隔填多個。
沒設定 `DISCORD_BOT_TOKEN`，或兩種目的地都沒填，就略過。
`DISCORD_CHANNEL_IDS` 的頻道只會收到美股隔夜重點（與測試訊息）；盯盤提醒（券商實際庫存）、每日研究摘要、系統異常與看門狗通知只私訊 `DISCORD_USER_ID` 的第一個人
（其他私訊對象收不到這些；`DISCORD_USER_ID` 沒填時這些內容不經 Discord 送出。之後要加第二個私訊對象，要排在自己的 ID 後面）。
模擬盤的交易事件私訊同一個人，另外送到 `DISCORD_TRADE_CHANNEL_IDS`（可多個；留空就只私訊；想和隔夜重點同一個頻道就填同一個 ID）。

**通知下面的快捷按鈕**：聊天機器人在線上時，認得的通知下面附一排按鈕（對照表 `bot.discord_panel.QUICK`），例如系統異常附「系統狀態」「今天工作總表」、
盯盤提醒附那一檔的報價與公告。機器人不在線上就不附；Discord 不接受按鈕（HTTP 400）時拿掉按鈕重送，通知不會因此漏掉。

**依工作類別分頻道（選用）**：下面五個設定各填一個（或多個，逗號分隔）頻道 ID，那一類通知就在私訊擁有者之外加送到該頻道；留空＝那一類只私訊。頻道裡的人都看得到內容。

| 設定 | 內容 |
| :-- | :-- |
| `DISCORD_CHANNEL_INTRADAY` | 模擬盤交易事件（只在 `SIMULATION=true`；和 `DISCORD_TRADE_CHANNEL_IDS` 並用）。券商實際庫存的盯盤提醒不送頻道 |
| `DISCORD_CHANNEL_COLLECTION` | 每日資料收集結果與抓不到的來源（收集完成就送，和研究摘要分開；一天最多兩則：沒收完整、收完整各一則；只送頻道、不私訊） |
| `DISCORD_CHANNEL_ANALYSIS` | 每日研究摘要；研究暫停時改成每天一則「暫停中」（只送頻道） |
| `DISCORD_CHANNEL_SYSTEM` | 系統異常、看門狗、每日工作總表（只送頻道） |
| `DISCORD_CHANNEL_DEV` | 開發與測試結果：`python -m bot.discord_notify --test "<摘要>" --category dev` |

頻道 ID 可以用機器人自己查（`GET /users/@me/guilds`、`GET /guilds/<id>/channels`），不必開 Discord 的開發者模式。改 `.env` 後，盯盤、排程器這類長時間執行的行程要重啟才會讀到；每日研究、系統異常通知每一輪都是新行程，下一輪就生效。
`SIMULATION=false`（真實委託）時交易事件一律只私訊，不看這個設定。
送出成功時記一行 `Discord 已送出：<第一行>（送到：私訊 N 個、頻道 M 個）`（卡片是 `Discord 已送出（卡片…）：<標題>（送到：…）`），
數量只算實際送到的目的地。
同一則訊息每個目的地各送一次、互不影響；有任何一個送到就算送出（不會整批重送，已收到的人不會收到第二則），
沒送到的記一行 `Discord 沒送到的目的地（共 N 個，送到 M 個）：頻道 <ID>`。
失敗只記 `Discord 發送失敗：HTTP …`（連線例外記 `Discord 發送例外：<例外類別>`），不影響本機通知、Telegram 與盯盤。日誌不記 token。
被限流且等待 5 秒內、5xx、或連線建立失敗（斷線、DNS、連線逾時）時重試一次；讀取逾時不重試（對方可能已收到，重送會重複）。
盯盤提醒另外有背景補送（#134）：因為限流、5xx 或連線問題沒送到的目的地，依序等 30 秒、2 分鐘、5 分鐘各補送一次，
只補沒送到的目的地，補送的那一則開頭是「（補送，原訂 HH:MM）」。三次都失敗記一行 `Discord 補送 3 次後仍有 N 個目的地沒送到，放棄：<第一行>`。
權限不足、token 無效這類重送也不會好的失敗不補送。補送只在盯盤行程內，行程結束（例如重啟排程器）時還沒補送的會遺失。
隔夜重點與每日研究摘要不走這條，各自在下一次執行時補送。

設定（只需做一次）：
1. 到 Discord Developer Portal（`https://discord.com/developers/applications`）按 New Application，取個名字。
2. 左側 Bot → Reset Token，複製 token 貼到 `.env` 的 `DISCORD_BOT_TOKEN`。不用開任何 Privileged Gateway Intents。
3. 左側 OAuth2 → URL Generator：Scopes 勾 `bot`（權限不用勾），用產生的網址把 bot 加進**你自己的伺服器**
   （沒有就在 Discord 按「＋」建一個只有你的伺服器）。bot 必須和你在同一個伺服器才能私訊你。
4. 那個伺服器的「隱私設定」要開「允許來自伺服器成員的私人訊息」。
5. Discord 設定 → 進階 → 開「開發者模式」，在自己的頭像按右鍵 →「複製使用者 ID」，貼到 `DISCORD_USER_ID`。
6. 測試：`uv run python -m bot.discord_notify --test "測試訊息"`。回「Discord 已送出」就完成；
   失敗看 `log/notifier_*.log`：代碼 50007 是 bot 沒和你在同一個伺服器或私訊被關，HTTP 401 是 token 錯。
7. 盯盤與隔夜重點在下一次啟動時讀到新設定，不用重啟排程器。

要發到伺服器頻道（給其他人看）：
1. 把 bot 加進那個伺服器：Developer Portal → OAuth2 → URL Generator，Scopes 勾 `bot`，Bot Permissions 勾
   View Channels、Send Messages、Embed Links、Attach Files，用產生的網址選伺服器（要有該伺服器的「管理伺服器」權限）。
   bot 不能自己用 `discord.gg` 邀請連結加入。
2. 頻道如果是私人頻道，或對 @everyone 關了傳送訊息，在頻道的權限設定裡把 bot（或它的身分組）加進來並允許上面四項。
3. 在頻道上按右鍵 →「複製頻道 ID」，填到 `.env` 的 `DISCORD_CHANNEL_IDS`（多個用逗號分隔）。
4. 用第 6 步的指令測試（每個目的地都會收到一則）。代碼 50001 是 bot 不在那個伺服器或看不到頻道，50013 是權限不足，
   10003 是頻道 ID 錯。
5. 要讓別的伺服器也收到：把頻道設成公告頻道，對方按「追蹤」即可，程式不用改。

### 4.4.2 Gemini 網頁閘道（LLM 提供者）

`LLM_PROVIDER=gemini_gateway` 時，研究、簡報、問答改送到 NAS 上的 gemini-browser-gateway
（走 Google One 訂閱額度，不另計費）。程式在 `src/bot/gemini_gateway.py`。

- 熔斷與排隊沿用 `data/llm_availability.json`（和 Codex 同一套）：同時間只送一個請求；失敗後暫停，
  之後每 5 分鐘做一次健康檢查（不耗用額度），恢復就解除。換提供者後舊的「被擋」狀態不會沿用。
- 訊息超過 `GEMINI_GATEWAY_ATTACH_THRESHOLD_CHARS`（預設 90000）時，整份 prompt 改成文字附件
  `prompt.md`，訊息只放一句指令。**附件要閘道部署 `feat/attachments-request-log` 之後才支援**（2026-11-30 NAS 上是 0.2.0，還沒有）；
  部署前超過門檻的任務（例如 `daily_brief`）不能用，模型可能只收到那句指令。
- 每次請求帶 `client.app=stock-bot`、`task=<prompt_id>`、`ref=<股票代號>`，可在閘道的請求紀錄查。
- 日誌與狀態檔不記 token。

設定（只需做一次）：
1. 在 NAS 的閘道建立使用者 `stock-bot`、產生 token（閘道的管理指令，見該專案 README）。
2. `.env` 填 `GEMINI_GATEWAY_URL=http://<NAS 的 Tailscale 位址>:8816`、`GEMINI_GATEWAY_TOKEN=<token>`。
3. 檢查連線與 token（不耗用額度）：`uv run python -m bot.gemini_gateway`，要看到「健康檢查：可用」。
4. 實際送一則（用掉一次每日額度）：`uv run python -m bot.gemini_gateway --test "用一句話自我介紹"`。
5. 都正常後把 `.env` 的 `LLM_PROVIDER` 改成 `gemini_gateway`，重啟排程器。

常見失敗：`gateway token rejected`＝token 錯或使用者被停用；`gateway not ready or Google login expired`
＝NAS 上的 Google 登入失效，要到閘道重新登入；`gateway unreachable`＝Tailscale 沒連上。

### 4.4.3 Claude API（LLM 提供者，計費）

`LLM_PROVIDER=claude` 時，研究、簡報、問答與美股隔夜重點的模型摘要都改走 Claude API（Anthropic 官方 SDK，`bot/claude_client.py`）。

- **這是計費 API**：每次模型呼叫都會從 Claude Console 的餘額扣款。花費看 Console 的 Usage；每次呼叫的輸入／輸出 token 數記在該次執行紀錄（`llm_runs.metadata_json` 的 `usage`、`llm_analysis_history` 的 `tokens_in`／`tokens_out`），當天的呼叫次數與 token 加總寫在 `data/daily_research/<日期>/summary.txt` 的「模型用量」一行與 `status.json` 的 `llm_usage`。預設只有 token 數；要看估計金額，照下一點設定價格。
- **估計金額（選用）**：在 `.env` 填每百萬 token 的美元價格，`LLM_PRICE_INPUT_PER_MTOK`（輸入）、`LLM_PRICE_OUTPUT_PER_MTOK`（輸出）、`LLM_PRICE_CACHE_WRITE_PER_MTOK`（快取寫入）、`LLM_PRICE_CACHE_READ_PER_MTOK`（快取讀取）。程式沒有內建任何價格：依你用的模型到供應商的定價頁查，換模型或供應商調價後要自己更新。設定後，`summary.txt` 的「模型用量」一行、每日研究通知、`status.json` 的 `llm_usage.estimated_cost_usd`，以及儀表板側欄「診斷資訊」的今日 LLM 統計，都會多出「估計約 US$X.XX」；四項都留空時和以前一樣只顯示 token，不會出現金額或警告。限制：
- **各模型分開計價（`LLM_PRICE_BY_MODEL`）**：研究預設用 Haiku、模型輸出不合格才升級到主模型，兩者單價差四十倍，只填上面一組價格會估錯。格式是 `模型=輸入/輸出[/快取寫入[/快取讀取]]`，逗號隔開，例如 `LLM_PRICE_BY_MODEL=claude-haiku-5-5=0.1/0.5,claude-opus-5-5=4/20`；沒列到的模型用上面四個基本價格，兩邊都沒有價格的模型有呼叫時整筆不估（少算一個模型的總額會被當真）。寫錯的項目略過並記警告。`status.json` 的 `llm_usage` 多出 `priced_by_model`（各模型的呼叫數與 token）與 `cost_by_model`（兩個以上模型時）。
- **每日花費提醒（`LLM_DAILY_COST_ALERT_USD`）**：當天 Claude 呼叫的估計金額達到這個數字時，`summary.txt` 與每日研究通知多一句「注意：當天模型花費…已達提醒門檻」，新鮮度檢查多一項「模型花費」（警告），系統異常通知（`health_notify`）照既有規則發到系統頻道（連續兩次檢查都在才發，隔天金額歸零時送恢復）。空白或 0＝不提醒，也不列這一項；要先設定價格才估得出金額。這只是提醒，不會停止呼叫模型。限制：只算有寫進 `llm_runs` 的呼叫，隔夜重點（`overnight_brief_summary` 直接呼叫模型）目前不在內。
  - 這是估計，不是帳單。實際花費以 Claude Console 的 Usage 為準。
  - 輸入價與輸出價都要填才會估。當天有快取 token 而對應的快取價沒填時，整天不估（不會拿輸入價代替）；沒有快取 token 時快取價可以不填。
  - 只算 Claude 的呼叫（實際回答的模型名稱以 `claude` 開頭、而且有用量紀錄）。Codex（訂閱）、Gemini 閘道沒有 token 用量；Gemini SDK 有 token 但單價不同，都不算進金額。
  - 只有一組價格。當天換過模型、或拒答後援改由另一個模型回答時，那些呼叫也用同一組價格算，金額會有誤差。
  - 價格只在顯示時套用，沒有存進執行紀錄：改了價格後，重新產生的當天摘要會用新價格；`status.json` 裡已寫入的數字不會回頭重算。
  - API 在產生內容前就失敗的呼叫沒有用量紀錄，不在金額內；長輸入加價等計費規則沒有納入。經 Message Batches 送出的呼叫（`usage.processing` 是 `batch`）以半價計算，見下面「每日研究改用 Message Batches」。
- 預設模型 `claude-opus-5-5`、努力度 `high`（`CLAUDE_API_MODEL`、`CLAUDE_API_EFFORT`）。想省錢先調低努力度（`medium`、`low`），再考慮換 `claude-sonnet-5-5` 或 `claude-haiku-5-5`。
- 變數名稱用 `CLAUDE_API_*`，不是 `CLAUDE_*`。為什麼：Claude Code 自己會設 `CLAUDE_EFFORT` 這類環境變數，同名會蓋掉 `.env` 的值。
- 沿用 Codex、閘道同一套熔斷與排隊（`data/llm_availability.json`）：同時只有一個模型呼叫；失敗後 30 分鐘內不再呼叫（排程器每 5 分鐘做一次不計費的健康檢查，通過就提早恢復）。例外：拒答只算那一則輸入失敗，不會暫停其他模型工作。
- **餘額或帳單問題不做提早恢復**：健康檢查不計費、看不到餘額，通過了也不代表能用。這一類（HTTP 402、`billing_error`，或 400／403 且訊息提到 credit balance／billing；錯誤以 `billing:` 開頭、`error_kind` 是 `billing`）熔斷 60 分鐘（`model_availability.BILLING_BLOCK_SECONDS`），期間排程器不探測，滿 60 分鐘才再實際呼叫一次。`data/llm_availability.json` 的 `reason` 以「餘額或帳單問題，需要人工處理」開頭，新鮮度檢查的「模型服務」與美股隔夜重點的未產生原因都會顯示。儲值或修好付款方式後，最慢 60 分鐘內自動恢復。限流（429）、過載（529）、金鑰無效（401）的行為不變。
- **輸出被截斷**（`stop_reason=max_tokens`）不算呼叫失敗，但內容不完整：研究批次整批不採用（計入上面的失敗上限）、簡報不進快取；問答在結果加警告「模型輸出因長度上限被截斷，內容不完整」並標 `truncated: true`；盤中檢視與隔日觀察的 brief 在文末附同一則警告（隔日觀察另記進 `errors`，盤中檢視記在 JSON 的 `warnings`）；隔日觀察的 radar 解析不出 JSON 時，錯誤會寫明是截斷。
- 執行紀錄 `llm_runs.started_at` 是用結束時間減掉耗時回推的（2026-12-11 起的新紀錄；之前的紀錄 `started_at` 等於 `finished_at`）。
- 拒答後援預設開啟（`CLAUDE_API_REFUSAL_FALLBACK=true`）：主模型因安全分類拒答時，API 在同一次呼叫內改用後援模型，實際回答的模型記在 metadata 的 `model`。
- 日誌與狀態檔不記金鑰。

**資料沒變就沿用前一份報告（`RESEARCH_REUSE_UNCHANGED_DAYS`，預設 90；0＝停用）**：每日研究送模型前，先拿今天收集到的資料和這一檔最近一份報告當時的輸入比對。只差在出表日期、每日估值列（本益比、殖利率、股價淨值比）的數值、來源檔識別碼時，視為沒有新的財務資料：直接沿用那份報告，不送模型。月營收、季報、股利、SEC 財報任何一個欄位不同，或估值從沒有變成有，都照常重送。
- 沿用的報告保留原本的 `input`、`input_receipt`、`generated_at`（稽核仍對回當時送出的內容），另外多一個 `carried_forward`：`checked_at`（今天檢查的時間）、`from_generated_at`、`current_valuation`（今天的估值列，沒有經過模型）。摘要文字裡的估值數字是報告產生那天的，要看今天的估值讀 `current_valuation`。
- `status.json` 的 `carried_forward` 是當天沿用的檔數，`summary.txt` 也會寫一行；各檔結果有 `carried_forward: true` 與 `carried_from`。
- 一份報告從模型產生那天起最多沿用設定的天數，超過就重送一次。舊報告找不到、或它引用的原始檔已經不在（稽核不過）時也會重送。
- 來源：`data/verified_research_cache/` 裡今天以前、年齡上限內各天的報告，從新的往回比對，最多比 6 份不同的報告（沿用的副本和原件算同一份）。不只看最近一份的原因：每月營收更正重抓那天、或某個官方來源當天沒抓到時，輸入會暫時多幾列或少幾列，隔天回到原樣時要能對回更早那一份。
- 只有每日研究會沿用（`daily_research` 傳 `--reuse-unchanged`，而且要有 `--execute`）。`auto_research` 與手動執行 `verified_research_batch` 一律照常送模型。
- 檢查時本機資料庫讀不到（被別的工作鎖住）：那一檔這一輪不送模型、不計入每日失敗上限，結果是 `failed`、`local_busy: true`，下一輪再檢查。
- 已知限制：櫃買估值列裡的每股股利（`DividendPerShare`）跟著估值列一起不比對，股利改變要靠股利表那一列反映；每月營收更正重抓那天國內標的仍會重送一次；當天所有標的都沿用、沒有任何一檔要送時，不會去收尾前一天還沒結束的 Message Batch（要有至少一檔要送才會執行那段）。

**研究專用模型與自動升級（`RESEARCH_CLAUDE_MODEL`，預設 `claude-haiku-5-5`；空白＝不分級）**：`verified_research_batch`（每日研究、`auto_research`、手動執行都算）第一次送出用這個模型；同一檔當天因為模型的輸出不合格（`validate_report` 拒收、拒答、截斷）被擋過之後的重送改用 `CLAUDE_API_MODEL`。只在 `LLM_PROVIDER=claude` 時有效；簡報、問答、隔夜重點等其他任務不受影響，仍用 `CLAUDE_API_MODEL`。
- 原因：這個工作是照抄來源數字加寫摘要，寫完由程式逐字驗證。2026-12-24 抽 50 檔試跑，Haiku 5.5 全數通過驗證，摘要裡的數字對得回來源的比例（99.4%）和 Opus（98.7%）相當，價格是四十分之一。
- 升級看的是當天的拒收／失敗計數檔（`rejected-output-counts.json`）裡各筆的 `model_fault`，所以隔天又從便宜的模型開始。日誌會印 `Escalating N tickers whose model output was rejected or unusable to <模型>`。
- 不升級的情況：送出前來源變動、本機執行例外、來源稽核（`verify_saved`）對不上、資料庫被鎖。這些換模型也不會好；失敗是整批一起記，2026-12-24 以前的規則會因為一次本機問題把整批 8 檔送去貴四十倍的模型。它們仍照原本的每日上限計次與重試，只是重試留在研究專用模型。
- `RESEARCH_CLAUDE_EFFORT`（預設空白＝沿用 `CLAUDE_API_EFFORT`）：研究專用模型另外的 effort。2026-12-24 實測 Haiku 在 `high` 下 2 檔輸出 27,423 tokens，8 檔一批有機會撞 `CLAUDE_API_MAX_TOKENS` 被截斷（截斷會升級）。要調低之前先抽樣確認驗證通過率與摘要數字對得回來源的比例沒有變差；目前沒有量過 `medium`／`low`。
- 實際用的模型記在各筆呼叫紀錄的 `model`；兩個模型的熔斷狀態共用 `data/llm_availability.json` 一筆（設定鍵含模型名稱），其中一個被限流或餘額不足時，同一輪另一個也不再試。
- 開了 Message Batches 時，批次用研究專用模型；升級的重送一律同步。
- 要回到全部用 Opus：`.env` 設 `RESEARCH_CLAUDE_MODEL=`（空白）。
- 已知限制：驗證只檢查結構與 observations 是否逐字對得上來源，不檢查摘要文字的品質；Haiku 的摘要比較長、照欄位逐項寫。

**每日研究改用 Message Batches（選用，#125）**：`CLAUDE_API_BATCH=true` 時，每日研究當天的第一輪改用 Message Batches API 送出（價格是同步呼叫的一半；一般一小時內完成，最長可能 24 小時）。預設關閉；關閉時行為和以前完全相同。
- 只有每日研究（`python -m bot.daily_research`，每日全追蹤模式下排程的 `research` 工作就是它；會傳 `--message-batch` 給 `verified_research_batch`）、`LLM_PROVIDER=claude`、而且當天還沒有送出或取回過批次時才走批次。`auto_research`、手動執行 `verified_research_batch` 一律同步（它們之後沒有人來輪詢，送出的批次會沒人取回）。拒收、失敗的重送和其他任務（簡報、問答、隔夜重點）也維持同步呼叫。
- 送出：照舊為每批（8 檔）建立輸入收據，所有批次合成一個 Message Batch（`custom_id` 是 `vr-<attempt_id>-<批次號>`），請求參數和同步呼叫相同（模型、`max_tokens`、adaptive thinking、努力度），但沒有拒答後援（批次不接受 `fallbacks`）。狀態寫在 `data/daily_research/<日期>/verified/pending-batch.json`（批次 ID、每個 `custom_id` 對應的標的、輸入指紋、收據、prompt 雜湊、送出時間）。
- 等待：批次還沒結束時研究回 3，`status.json` 的 `phase`／`outcome` 是 `waiting_batch`、`next_retry_epoch` 是下次查詢時間（`CLAUDE_API_BATCH_POLL_SECONDS`，預設 600 秒）；排程器的研究工作顯示 `waiting`，到時間就回來查，不必等滿 `SCHEDULER_DAILY_ALL_INTERVAL_MIN`。這段期間不送研究摘要通知。
- 取回：結果依 `custom_id` 對應，驗證、計次、寫報告與同步路徑相同；執行紀錄（JSONL、`llm_runs`）格式不變，`usage` 多 `processing: "batch"` 與 `batch_id`，`latency_ms` 是送出到取回的時間。拒答的那一批立刻改走同步（有後援）重送一次；`invalid_request` 計一次失敗；伺服器錯誤、過期不計次，留給下一輪同步重送；等待期間輸入資料變了的標的也改走同步。
- 截止時間 `CLAUDE_API_BATCH_DEADLINE`（台北時間，預設 07:30）：這個時間之後不再送出批次（當天整天走同步）；已送出而還沒結束的批次會被取消，已完成的結果照常採用（取消前完成的部分照樣計費），被取消的改走同步。取消一定要成功才會改走同步：取消或查詢失敗時每分鐘重試，不會讓批次繼續計費的同時又用同步付一次。取消成功後 15 分鐘還沒結束，就先改走同步（`abandoned`），但保留批次 ID：之後批次結束時，還沒完成的標的仍會採用它已完成的結果。
- 取回途中中斷：已處理的 `custom_id` 記在狀態檔的 `processed`，下一輪不會重記執行紀錄、重複計次。
- 建立批次時關掉 SDK 的自動重試（建立沒有冪等鍵，自動重送可能建出兩個批次）。逾時、連線錯誤、5xx、429 都當成「不確定有沒有建立」，下一輪先用 `batches.list` 確認；只有其他 4xx 才確定失敗，當輪改走同步。
- 跨午夜：每一輪都會看前一天的 `pending-batch.json`，直到它變成終態：前一天還沒結束的批次直接取消（結果不採用，因為報告只收當天的），狀態改成 `closed_next_day`；API 暫時失敗就下一輪再試。前一天停在 `submitting`／`lookup_failed` 的，用同一套 `batches.list` 確認，確認是自己的才取消；找不到或無法確認就記一行警告並標成 `closed_next_day`，不再重查。
- 已送出的批次連續 3 輪查詢／取回都遇到確定性錯誤（4xx，例如換了 workspace 的金鑰而回 404）：日誌記一行 `ERROR`，標成 `abandoned`（保留批次 ID），剩下的標的改走同步。逾時、5xx 等暫時性錯誤仍照「取消成功前不走同步」的規則。
- 狀態檔遺失或送出時連線中斷：先用 `batches.list` 找當天的批次，不會直接重送。已結束的批次看 `custom_id` 前綴確認；還在處理的看不到 `custom_id`，有送出前的紀錄時比對建立時間與請求數，完全沒有紀錄時保守地當成自己的繼續等（這種批次在截止時間不會被取消，到時直接改走同步）。對應的標的從輸入收據找回。
- 送出時遇到餘額、額度或金鑰問題，和同步呼叫一樣熔斷（`data/llm_availability.json`），研究標成 `blocked`。

設定（只需做一次）：
1. 到 Claude Console 建立 API 金鑰，自己貼進 `.env`：`ANTHROPIC_API_KEY=<金鑰>`。
2. 檢查金鑰與模型（不產生內容、不計費）：`uv run python -m bot.claude_client`，要看到「健康檢查：可用」。
3. 實際送一則（會計費，幾美分以內）：`uv run python -m bot.claude_client --test "用一句話自我介紹"`。
4. 都正常後把 `.env` 的 `LLM_PROVIDER` 改成 `claude`，重啟排程器。

常見失敗：`authentication`＝金鑰無效；`billing: HTTP 400 … credit balance is too low`＝餘額用完（要到 Console 儲值，60 分鐘後才會再試）；`model not found`＝這把金鑰不能用設定的模型；`rate limit`＝被限流，稍後自動重試。

### 4.4.4 系統異常主動通知（#135）

排程器每 15 分鐘執行一次 `bot.health_notify`，把系統異常送到 Telegram 與 Discord（Discord 只私訊擁有者，見 4.4.1）。
它只讀狀態檔與資料新鮮度檢查的結果，不呼叫模型。

會通知的異常：
- 排程工作 `failed` 或 `timed_out`（每個工作一項，附原因前 160 字，例如 `database is locked`）。不在目前排程設定裡、或 14 天以上沒有動靜的工作視為已停用：不通知，通知過的也直接移除、不發恢復。
- 太久沒有成功的工作（狀態可能一直是 `running`、`busy`、`partial`）：一般工作 3 天、只在平日跑的 10 天，間隔長的是間隔的 3 倍。已經因為失敗通知的工作不重複列。
- 資料新鮮度檢查（`python -m bot.data_freshness`）裡狀態是「落後」的項目，例如排程器心跳停止、日 K 落後。
- 「磁碟空間」（低於 20 GB）與「模型服務」（被擋）到警告就通知。

什麼時候發：
- 同一項異常連續兩次檢查都在才發；一直都在的異常最慢約 30 分鐘會發。工作失敗後自動重試成功的不會發。
- 工作失敗後，下一次檢查時剛好在重試（`running`）或是 `busy`、`interrupted`、`blocked`：這一輪不發、紀錄留著，之後的檢查再看到失敗才發，所以會超過 30 分鐘。中間成功過就重新計算。
- 發過的不重複；超過 24 小時還在，每 24 小時再提醒一次（列在「仍未解決」）。
- 發過的異常解決時發一則「系統恢復」。工作要到 `succeeded`、`partial` 或 `waiting` 才算恢復；重試中（`running`）、`busy`、`interrupted`、`blocked` 不算。「太久沒有成功」要真的成功（`succeeded`）才算。
- `scheduler_status.json` 一時讀不到時，那一輪不判斷任何工作，紀錄原樣保留。
- 所有頻道都沒送到時不記成已通知，下一輪再送。

訊息範例：

```
系統異常｜10:20
新異常：
- 工作 research：failed（exit_code=1：database is locked）
- 磁碟空間：資料所在磁碟剩 18.2 GB（低於 20 GB）；請清出空間…
明細：python -m bot.data_freshness 或儀表板。
```

**通知完整性**（`bot.notify_audit`、`bot.notify_outbox`；由同一個工作每 15 分鐘順便做，不另開排程工作）：

- 該跑卻沒跑：每日一次的工作過了時段 10 分鐘仍沒有成功；有時段的間隔工作開始後沒動靜；全天的間隔工作超過 2 小時（或 3 倍間隔）沒再執行。
  失敗的由上面的異常通知發，暫停中、週末、排程器還沒載入的新工作不算。
- 該發卻沒發：美股隔夜重點 09:10、資料抓取結果 10:00、每日研究結果（或暫停說明）12:00 之前沒有送到 Discord。排程器啟動不到 2 小時、或工作還在跑時先不判斷。
- 上面兩項同樣連續兩次看到才發、同一天同一件事一則，補上之後送一則恢復；隔天換新的一組，不會誤報恢復。
- 沒送到的目的地（部分頻道失敗、Telegram 成功但 Discord 失敗、盯盤與模擬盤交易的背景補送仍失敗）存在 `data/notify_outbox/`，
  每 15 分鐘補送，只補沒送到的，開頭標「補送，原訂 HH:MM」；12 小時仍送不到就移到 `failed/` 並列在總表。隔夜重點兩個時段都沒送到時也會補送。
- 每天 `NOTIFY_DAILY_REPORT_TIME`（預設 21:30）送一則「每日工作總表」到系統狀態頻道（沒設定頻道才私訊）：每個工作成功、失敗、沒執行或暫停，
  各通知有沒有送達，哪些資料來源抓不到。當晚沒送成，隔天補送。各工作成功時不另外發，避免洗版。
- 每則 Discord 通知的全文與結果記在 `data/notify_sent/<日期>.jsonl`。
- 這個檢查自己停掉超過一小時（排程器正常）時由看門狗通知。
- 只看不送：`python -m bot.notify_audit --root C:\skymiku\stock [--date 2026-12-24]`。

- 狀態檔：`data/health_notify/state.json`（刪掉它等於全部重新偵測，現有的異常會再通知一次）。日誌：`log/scheduler_health_notify_*.log`。
- 先看會送什麼、不送出也不寫狀態：`.venv\Scripts\python.exe -m bot.health_notify --root C:\skymiku\stock --dry-run`
  （第一次看到的異常只記錄不發，所以狀態檔還沒有紀錄時 `--dry-run` 會顯示「沒有要送出的訊息」）。
- 關閉：`.env` 設 `SCHEDULER_HEALTH_NOTIFY_ENABLED=false`；間隔用 `SCHEDULER_HEALTH_NOTIFY_INTERVAL_MIN`（`<=0` 停用，1～4 當成 5）。兩者都要重啟排程器才生效。
- 限制：這個工作由排程器執行，排程器自己停掉時由看門狗通知（#137，見「看門狗」一節）；深夜也會發，沒有靜音時段；
  連假期間資料落後（新鮮度檢查只排除週末）會被當成異常通知一次，之後每 24 小時提醒。

### 4.5 程式當掉（未正常出場）

如果程式意外終止，可能有未平倉的部位：
1. 立即登入券商 App 或 iLeader
2. 手動檢查持倉
3. 手動平倉（當沖策略不應留隔夜）
4. 檢查 log 定位問題原因

### 4.6 微笑策略狀態檔損毀

啟動時若出現 `smile_state.json 損毀` 的 RuntimeError（策略不會自動重置，fail closed）：
1. 確認路徑：`data/simulation/data/smile_state.json`（訊息內也會列出絕對路徑）。
2. 可從同目錄 `smile_state.json.bak` 還原（最後一次成功寫入前的版本）：複製 `.bak` 覆蓋主檔後重啟。
3. 若確定沒有微笑持倉與未結委託，可刪除主檔，讓策略重建標準價。
4. 重啟後確認持倉與微笑批次對帳通過。

### 4.7 微笑策略單檔停損後重新啟用

單檔停損（`SMILE_SYMBOL_STOP_LOSS_PCT`）出清後，該檔在 `smile_state.json` 會記成 `"disabled": true`，啟動時 log 也會提示。策略不會自動恢復買進。要重新啟用：

1. 停止微笑策略，確認該檔沒有持倉與未結委託。
2. 備份 `data/simulation/data/smile_state.json`。
3. 把該代號的 `"disabled"` 改成 `false`；若要從目前價格重新起算，同時把 `"reference"` 改成 `0`。
4. 重啟後確認 log 不再出現該檔的停用提示。

### 4.8 風控狀態檔讀不出來（自動拉 Kill Switch）

風控狀態每天一個檔：正式 `data/risk_state_<日期>.json`，模擬 `data/simulation/data/risk_state_<日期>.json`。
策略啟動（或儀表板載入風控狀態）時遇到下面兩種情況會拉起 Kill Switch，只擋新進場，出場照常：

| 情況 | Log（ERROR） | 旗標檔 `.kill_switch` 內的 `reason` | 不知道的事 |
|------|------|------|------|
| 今日狀態檔存在但讀不出來 | `讀取風控狀態失敗（<路徑>），已拉起 Kill Switch` | `risk_state_unreadable` | 今天已下幾單、已實現損益多少 |
| 今日還沒有狀態檔，而最近一個前一日狀態檔存在但讀不出來 | `讀取前一日風控狀態失敗（<路徑>），隔夜持倉成本不明，已拉起 Kill Switch` | `prior_risk_state_unreadable` | 隔夜持倉的取得成本與股數 |

前一日狀態檔不存在（前一天沒交易）是正常情況，不會拉 Kill Switch。

怎麼確認：
1. 看 Kill Switch 旗標檔（同目錄的 `.kill_switch`）的 `reason`，以及 `log/` 當天的上述 ERROR。
2. 讀不出來的原檔會另存一份 `risk_state_<日期>.json.corrupt`（同目錄），打開看壞在哪裡。

怎麼解除：
1. 停止策略程式。
2. 對照券商端：今日狀態檔壞掉時，確認今天的委託筆數與已實現損益沒有超過每日上限；前一日狀態檔壞掉時，確認有沒有隔夜持倉。
3. 前一日狀態檔壞掉、而且有隔夜持倉：先把該檔修成合法 JSON，`position_costs`（各檔含手續費的取得成本）與
   `position_shares`（各檔股數）的代號要一致。沒修就解除的話，隔夜持倉成本不會帶入今天。
4. 從儀表板或系統匣解除 Kill Switch。不要只刪旗標檔：解除會順便寫出今日狀態檔，之後才不會再被同一個壞檔擋住。
5. 重新啟動策略程式（執行中的程式不會自己解除）。解除今日狀態檔損毀後，當日下單次數與已實現損益從 0 起算。

### 4.9 逾時取消委託失敗

微笑策略的未成交限價單超過 `SMILE_ORDER_TIMEOUT_SECONDS`（預設 120 秒，0 停用）會送取消。取消請求成功送出後不重送；
送出失敗（券商回錯或連線例外）才重試，每次至少隔 15 秒，最多 3 次（含第一次）。

**症狀**：Log 出現 ERROR `逾時取消委託連續 3 次失敗，不再重試: <代號> <買賣別>`，並發一則同內容的 Telegram 通知（有設定時）。

這時那張委託還掛著，該檔當天不會再送買單或賣單（含停損）。不會拉 Kill Switch，其他代號照常。處理：
1. 到券商端手動取消那張委託；有需要就手動出場。
2. 券商端取消後，程式下一次輪詢（約 3 秒）看到委託已取消就會放行該檔，不用重啟。

### 4.10 `database is locked`（寫入鎖競爭）

`data/stock.db` 是 WAL 模式的 SQLite：讀取不受寫入影響，但同一時間只有一個行程能寫。排程器的子行程、
儀表板與手動指令都會寫它。等待寫入的一方最多等 30 秒（`busy_timeout`），等不到就回 `database is locked`。

寫入鎖沒有排隊：等待方每 100 毫秒試一次，寫入方若一筆接一筆寫、交易之間只隔幾十微秒，等待方幾乎撞不進去
（2026-12-10 00:25–01:28 整批具體化跑一小時，同時段的 `daily_inputs` 連續失敗）。現在由共用的資料庫層處理：

- `StockDB.transaction()` 在最外層交易提交之後記帳；同一個行程連續握有寫入鎖累積滿 2 秒，就停 0.25 秒
  讓其他行程寫入（`src/bot/db_write_pacer.py` 的 `WRITER_YIELD_EVERY_SECONDS`／`WRITER_YIELD_SECONDS`）。
  兩筆交易之間本來就隔了 0.2 秒以上（抓資料、解析）會重新累計，所以偶爾寫一筆的行程不會被拖慢。
- 只在交易邊界讓出，不會在交易中間提交；巢狀交易（savepoint）不讓出。所有經過 `StockDB` 的寫入都適用，
  批次不必各自呼叫。整批連續寫入因此最多慢約一成（每 2.25 秒停 0.25 秒）。
- 管不到的情況：**單一交易本身握鎖超過 30 秒**（讓出只發生在提交之後），以及不經 `StockDB`、自己開
  `sqlite3` 連線寫入的程式。新寫的批次請用一筆資料（一天、一檔、一份文件）一個交易，不要整批包成一個。

還是出現時怎麼查：

1. 看是哪個步驟回報的、當時還有誰在寫：`data/scheduler_status.json` 各工作的 `started_at`／`finished_at`
   與 `log_path`，以及有沒有人手動在跑回補指令。兩邊都是寫入方才會互卡；唯讀的檢查不會。
2. 錯誤是**立刻**出現（沒有等 30 秒）的話，不是等待逾時，而是交易先讀後寫時快照過期
   （`SQLITE_BUSY_SNAPSHOT`，訊息同樣是 `database is locked`）。修法是該處改用
   `db.transaction(immediate=True)`，不是調整讓出或逾時。
3. 等滿 30 秒才失敗：找出握鎖的那個行程在做什麼，多半是單一大交易或不經 `StockDB` 的寫入。等它跑完後
   重跑失敗的步驟。
4. `busy_timeout` 維持 30 秒：讓出之後等待方通常 2～3 秒內就能寫入，再調長只會讓真正卡住時更晚才知道。
5. 全市場財務資料實體化（月營收、估值、季報、股利）的每一筆切片被鎖時會就地再試 3 次、每次隔 2 秒
   （`fundamentals_research_batch.LOCK_RETRIES`）。為什麼：每日研究把「實體化有任何一筆失敗」當成官方資料
   沒收齊，下一輪會重抓四個全市場端點、整批重新實體化（十幾分鐘的連續寫入），幾筆被鎖就會變成一整天反覆重跑
   （2026-12-18 就是這樣）。其他原因的失敗不重試。
6. **2026-12-23 查到的握鎖來源：結構初始化裡的全文索引筆數檢查。** 每個新行程第一次開資料庫都會跑
   `_run_schema_init`（握著寫入鎖），裡面用 `SELECT COUNT(*) FROM research_chunks_fts`／`memory_items_fts`
   確認索引筆數；FTS5 的這種數法會把整張 content 影子表讀一遍（正式資料庫合計約 2 GB）。磁碟快取是熱的時候
   1.5 秒，冷的時候實測 41 秒，超過 30 秒的 busy_timeout，別的行程就報 `database is locked`。排程每 6 分鐘
   就有新行程，所以 12 月有 46 個工作日誌中鎖。現在改數 `<表>_docsize` 影子表（每筆文件一列，合計 12 MB，
   列數相同），熱快取下整個初始化 0.06 秒。之後新增啟動時的檢查，不要對 FTS 表或大表做 `COUNT(*)`、全表掃描。

## 五、定期維護

### 每週

- 檢查 `log/` 目錄大小；沒開自動清理時手動清理過舊的 log（見「六、清理命令」）
- 檢查 `data/` 目錄，備份交易紀錄
- 備份本地 SQLite：`uv run stock-db-backup`（預設保留最近 14 份於 `data/backups/`）；
  從其他工作目錄執行時使用 `uv run stock-db-backup --root C:\\skymiku\\stock --json`
- 回顧本週交易績效

### 每月

- 更新依賴套件: `uv sync --upgrade`
- 檢查 Shioaji SDK 是否有新版本
- 統計月度績效指標（勝率、盈虧比、期望值）
- 評估是否需要調整策略參數

### 不定期

- 電子憑證到期前重新申請
- API Key 如有安全疑慮，重新產生
- 檢查 `.gitignore` 是否涵蓋所有敏感檔案
- raw 登錄恢復預覽（`stock-source-recovery`，細節見 [source-registration-recovery.md](source-registration-recovery.md)）：
  預設不驗證「已登錄且已確認」收據的 raw hash（資料庫已有同一份文件與確認紀錄者直接歸為 `registered`），
  預覽輸出的 `registered_hash_check` 會寫 `skipped`；raw 正確性交給資料稽核（`stock-data-audit`）。
  要完整驗證加 `--verify-registered`（已登錄的也重算 hash，較慢，輸出為 `verified`）。
  未登錄或狀態不明的收據一律照舊重算 hash；`--apply` 前仍會重新驗證每一份待套用的 raw。

## 六、清理命令

### 舊日誌

`bot.log_cleanup` 刪除 `log/`（含子目錄）裡超過指定天數沒修改的檔案；目錄留著，不跟隨符號連結與
junction，使用中或沒有權限的檔案略過。`log/llm_calls/` 整個不清理（完整 prompt 與回應，保留供重播；資料庫只有摘要）。
預設 `LOG_RETENTION_DAYS=0`，不清理（`<=0` 都是停用）。`--root` 底下沒有 `src/bot` 時拒絕執行，結束碼 2。

1. 先看會刪多少（不刪任何檔案）：
   `uv run python -m bot.log_cleanup --root . --days 30 --dry-run`
2. 確認數量後在 `.env` 設 `LOG_RETENTION_DAYS=30`，重啟排程器才生效；之後排程工作 `log_cleanup`
   每天執行一次。
3. 要立刻清一次就拿掉 `--dry-run`。刪掉的檔案無法復原。

備用的手動指令（只清 `log/` 最上層的 `*.log`）與其他清理：

```powershell
# 清理 30 天前的 log
Get-ChildItem log\*.log | Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } | Remove-Item

# 備份交易紀錄
Copy-Item data\*.csv backup\

# 清理 Python 快取
Get-ChildItem -Recurse __pycache__ | Remove-Item -Recurse -Force
```
