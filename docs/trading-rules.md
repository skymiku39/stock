# 自動買賣規則說明

## 策略類型總覽

`STRATEGY_TYPE` 決定實際執行的進場邏輯（預設 `configurable`）：

| 值 | 類別 | 進場特色 |
|----|------|----------|
| `configurable`（預設） | ConfigurableStrategy | env 驅動漲幅區間 + LLM 進場閘門 + 回落買回 |
| `etf_follow` | EtfFollowStrategy | ETF 共識訊號 + 漲幅 -1%~4% |
| `smile_curve` | SmileCurveStrategy | 跌幅分階買進、回到標準價、整個部位以平均成本扣費稅後有淨利才全部送限價賣單；目前僅支援模擬 |

> 舊值 `default` 會自動對應為 `configurable`（向後相容）。

**當沖出場規則**（停損、移動停利、收盤全出、AI 標籤授權）由 `BaseStrategy._evaluate_standard_exits()` 共用。微笑策略保留批次部位，不套用當沖收盤強平；出場採平均成本法：價格回到標準價時，整個部位（所有批次）扣手續費與證交稅後淨利 > 0 才一次全部賣出並重設標準價，否則一批都不賣（盤中與回測一致）。

**微笑護欄**：全部持倉以最新價計的未實現淨損益 <= `-SMILE_MAX_UNREALIZED_LOSS_PCT`%（預設 20）× 資金上限時停止買進並拉 Kill Switch（賣出仍照平均成本規則；回測記錄 `halted_date`，之後不再買）；`SMILE_MAX_BOTTOM_DCA_DAYS`（預設 20）限制每輪跌破最深階後的每日加碼天數。兩者設 0 即停用/不限。模擬策略同時尊重 `data/.kill_switch`。

**微笑標準價跟漲與單檔停損（2026-11-11，盤中、日 K 引擎、組合回測一致）**：

- `SMILE_TRAILING_REFERENCE`（預設 true）：該檔空手時，價格創新高就把標準價上移到新高；持倉期間不動。用 `SMILE_REFERENCE_PRICES` 固定標準價的代號不跟漲。
- `SMILE_SYMBOL_STOP_LOSS_PCT`（預設 25，0 停用）：單檔部位扣費稅後的未實現淨損達持倉成本的這個比例，就把整個部位賣出並停用該檔，之後不再買進，要人工重新啟用（見 [operations.md](operations.md) 4.7）。盤中以現價送限價賣單，回測在次日開盤成交。這是微笑方案唯一會認賠的規則；它不會拉 Kill Switch，其他代號照常運作。
- `SMILE_MAX_SYMBOL_FUND_PCT`（預設 0 不限）：單檔持倉成本不得超過資金上限的這個比例。
- 預設 25% 只在六檔 2020–2026 的試算中表現較好，15% 的結果相反，尚未用足夠多的標的驗證。

**微笑停利、持有期限與再進場冷卻（2026-11-16，#31，盤中、日 K 引擎、組合回測一致）**：

新設定的預設值都等於「停用」，不設定時行為與之前完全相同。要用哪組數值由 #19 的比較決定；下面的暫定值只是比較的起點。

- `SMILE_TAKE_PROFIT_PCT`（預設 0）：大於 0 時，出場條件改成「整個部位扣費稅後的淨利達持倉成本的這個比例」，不必等價格回到標準價。暫定比較 0、5、8。
- `SMILE_MAX_HOLD_DAYS`（預設 0 停用，暫定 90）：從該輪第一批成交日起算的日曆天數，到期就把整個部位賣出，不論賺賠。出清後只重設標準價，不停用該檔。回測在滿期當天收盤發訊號、次日開盤成交，所以實際持有天數會比設定多 1 到數天。
- `SMILE_REENTRY_COOLDOWN_DAYS`（預設 0 停用，暫定 20）：到期出場且這一輪是認賠時，這麼多日曆天內該檔不買。獲利出場不受限。冷卻期存在 `smile_state.json` 的 `cooldown_until`，重啟後仍有效。
- `SMILE_BOTTOM_DCA_ENABLED`（預設 true）：設成 false 就不做跌破最深階後的每日加碼。
- `SMILE_MIN_FIRST_TIER_PCT`（預設 0 不檢查，暫定 3）：`SMILE_BUY_TIERS` 的第一階小於這個跌幅就拒絕啟動。暫定階梯是 `3:1,6:2,10:3`。為什麼：第一階太淺時，回到標準價的淨利只有約 0.4%，要極高的勝率才打得平（見 [swing-strategy-design.md](swing-strategy-design.md) 第一節）。
- 檢查順序：停利（或回到標準價且有淨利）→ 單檔停損 → 持有到期 → 買進。停損與到期是強制出場，回測不要求次日開盤仍有淨利。

**微笑依權益調整部位（複利，2026-11-16，#32，盤中、日 K 引擎、組合回測一致）**：

兩個設定預設都是 0（停用），不設定時行為與之前相同。

- 權益 = `SMILE_INITIAL_FUND` + 累計已實現淨損益。未實現損益不算，所以帳面獲利不會放大部位，認賠後部位會自動縮小。所有代號共用同一個權益。
- 有效資金上限 = min(`MAX_FUND`, 權益)。`MAX_FUND` 仍是硬上限，RiskGuard 的語意不變；複利要超過它，必須手動調高 `MAX_FUND`。浮虧護欄與單檔資金上限的百分比也改以這個有效上限為基準。
- `SMILE_UNIT_EQUITY_PCT` 大於 0 時，每階金額 = 權益 × 這個比例 × 該階倍數，股數向下取整（不再用 `SMILE_BASE_LOT`）。整張模式下金額不足一張就不買，所以複利實際上要搭配零股（`USE_ODD_LOT=true`）才有意義。只設這一項、沒設 `SMILE_INITIAL_FUND` 視為未啟用。
- 單位比例要和單檔上限對得上：例如單檔上限 20%、階梯倍數合計 6（`3:1,6:2,10:3`）時約 3.3%。`MAX_LOT_PER_SYMBOL`（單檔股數上限）與盤中的 `ODD_LOT_MAX_SHARES` 仍然有效，部位變大後要一併檢查。
- 盤中把累計已實現損益存在 `smile_state.json` 的 `_account.realized_pnl_twd`，重啟後接續。刪除狀態檔會讓權益回到起始資金。
- 回測的起始現金是 `SMILE_INITIAL_FUND`（未設定時是 `MAX_FUND`），報酬率也以它為分母。

**微笑時事與即時情緒（2026-11-18，只在盤中生效）**：

兩個功能預設都停用；不設定時盤中行為與之前完全相同，也完全不讀新聞檔。**此規則只在盤中生效，日 K 引擎與組合回測沒有（歷史新聞不存在，無法回測），證據只能來自模擬盤的實際紀錄。** 下列門檻都是暫定值，未經驗證。

- 情緒賣出（`SMILE_MOOD_SELL_ENABLED`，預設 false）：持倉「整個部位以實際送出的限價賣出、扣手續費與證交稅後淨利 > 0」（且達 `SMILE_MOOD_MIN_PROFIT_PCT`，預設 0＝淨利 > 0 即可；設了則須 >= 持倉成本的該 %），而且市場悲觀時，整個部位以現價限價賣出，不必等價格回到標準價。絕不因時事認賠賣出。檢查位置在停利之後、標準價判斷之前。出清後走一般獲利出場（重設標準價，不停用、不冷卻），委託原因標為 `smile_mood`。
- 壞消息擋買（`SMILE_NEWS_BLOCK_ENABLED`，預設 false）：RSS 存檔中標記為該檔（`related_tickers`）、且標題含公司層級壞消息詞（掏空、背信、財報不實、下市、全額交割、跳票、遭搜索、起訴、fraud、delisting 等）的項目存在時，不買該檔。只擋買進，不觸發賣出。
- 市場悲觀的判定：新聞悲觀＝視窗內（`SMILE_NEWS_WINDOW_HOURS`，預設 24）含悲觀詞的標題至少 `SMILE_MOOD_NEWS_MIN_NEGATIVE`（10）則，且 (悲觀−樂觀)/(悲觀+樂觀) >= `SMILE_MOOD_NEWS_SCORE`（0.3）；新聞存檔超過 `SMILE_NEWS_MAX_AGE_MINUTES`（90）分鐘沒更新或沒有，視為無法判斷。股價悲觀＝市場即時漲跌幅 <= −`SMILE_MOOD_MARKET_DROP_PCT`（1.5）%，市場漲跌幅用 0050 的（最新價/前收 − 1），監控清單沒有 0050 時取各代號的中位數。`SMILE_MOOD_REQUIRE`：`both`（預設，兩者都須成立，無法判斷視為不悲觀）、`any`、`news`、`price`。
- 新聞來源只有本機 `data/news/rss_<date>.json`（今天與昨天），只比對標題關鍵字，官媒立場的項目排除；不連網、不呼叫 LLM。關鍵字清單在 `src/bot/smile_sentiment.py`。新聞最多每 60 秒重讀一次，股價每個 tick 重算。
- 決策紀錄：每次情緒賣出送單、以及每檔每天第一次被壞消息擋買，寫一行 JSON 到 `smile_mood_log.jsonl`（模擬模式在 `data/simulation/data/`），內容含時間、代號、動作、價格、情緒或壞消息與佐證標題，同時記一行 warning log。
- 情緒分數每日紀錄（與是否啟用情緒賣出無關，只記錄不交易）：排程在平日 09:30、13:00 各算一次，追加到 `data/smile_mood/daily.jsonl`（同日同時段覆蓋），含新聞負面則數、分數、0050 漲跌幅、各門檻是否達到、both／news／price 下是否悲觀。累積幾週後執行 `python -m bot.smile_mood_log --root . --summary`，看各指標分位數與現行門檻會觸發幾天，再決定門檻。`SCHEDULER_SMILE_MOOD_LOG_ENABLED=false` 可停用。

## 模擬買賣驗證

不修改 `.env`、不解除正式交易封存的啟動方式：

```powershell
uv run stock-bot --simulate --strategy configurable
uv run stock-bot --simulate --strategy smile_curve
```

`--simulate` 強制本次使用 `trade + simulation=true`、零股、手動 `SYMBOLS` 清單；微笑策略每階基礎數量為 100 股，仍受本金、單檔與單筆上限約束。兩種指令都是持續監控行情的前景程序；不會修改設定或建立背景排程。微笑策略拒絕正式連線，普通股票與 0050 可用，其餘 ETF 尚未提供商品規則。股票與 0050 的升降單位、0050 賣出稅率依[證交所 ETF 交易規則](https://www.twse.com.tw/zh/products/securities/etf/overview/rules.html)區分。

模擬交易的風控、成交 CSV 與微笑批次狀態位於 `data/simulation/data/`，不混入正式成交紀錄。分階狀態以實際成交回報推進，部分成交保留掛單及剩餘資金保留額；同筆回報不重複入帳，重啟會對帳並恢復零股持倉。微笑賣單使用限價，但限價也可能未成交。

可重複執行的驗收指令：

```powershell
uv run python -m bot.simulation_check --backend local
uv run python -m bot.simulation_check --backend shioaji --timeout 60
```

`local` 不連網，替換撮合端並保留真正的策略、SjBroker 委託建構、SDK Order/Trade、成交事件、風控和 CSV 路徑；以固定行情驗證一般與微笑策略、2330/0050 零股及 0050 整張買賣。它證明應用程式流程，不能當作券商成交驗收。

`shioaji` 強制模擬連線，僅測 0050 一張，買進成交且回報入帳後才允許賣出；只有買賣都成交、回報完成且券商與程式持倉歸零才回報 `passed`。若已有 0050 模擬持倉則停止，不混入測試。券商文件仍標示[模擬環境不支援零股](https://sinotrade.github.io/tutor/simulation/)，所以券商驗收使用整張。逾時只撤本次尚未成交的委託，結果存至 `work/simulation-*/result.json`；`PreSubmitted`、權限不足、僅送單成功均不算通過。若成交後的出場未完成，報告會保留未平倉數量，需先處理該模擬持倉再重跑。

微笑回測頁面預設讀取最新本機日 K，也可選固定歷史快照重現舊結果。可調零股與每階數量；資料庫以唯讀開啟，不自動補抓資料。頁面回測不會向券商送單。

`scripts/run_simulation_acceptance.ps1` 是同一個券商模擬驗收的隱藏視窗包裝，固定 0050 一張、每階段最多 60 秒，輸出至 `work/simulation-broker-opening-時間/`。它不會啟動持續交易服務，`-CheckOnly` 僅檢查入口。

---

## 做多當沖核心原則（BaseStrategy 共用）

| 原則 | 說明 |
|------|------|
| 僅做多 | 只買現股、賣出數量不得超過持倉；不做融券做空 |
| 含費損益 | `STOP_LOSS_PCT` / `TAKE_PROFIT_PCT` / `TRAILING_STOP_PCT` 皆以**扣手續費+當沖稅後淨利 %** 判斷 |
| 漲停潛力 | LLM 快取 `limit_up_potential=true` 時，**不觸發**移動停利回撤賣出 |
| 收盤清倉 | 13:15 後背景 Thread 嘗試市價全出，不留隔夜（見下方例外） |

交易成本公式（[`src/bot/trade_cost.py`](../src/bot/trade_cost.py)）：

```
買進成本 = 成交金額 × (1 + 0.1425% × 折扣) + 最低手續費
賣出入帳 = 成交金額 × (1 - 0.1425% × 折扣 - 0.15% 當沖稅) - 最低手續費
淨利 % = (賣出入帳 - 買進成本) / 買進成本 × 100
```

相關 `.env`：`BROKER_FEE_DISCOUNT`、`BROKER_MIN_FEE`、`DAY_TRADE_TAX_RATE`。

### 淨利 PnL 計算（停損 / 移動停利皆用此公式）

程式透過 `position_net_pnl_pct()` 計算，**不是**毛報酬 `(現價-均價)/均價`：

```
淨利(%) = position_net_pnl_pct(均價, 現價, 張數, 單位, settings)
```

含手續費與當沖稅後，實際觸發停損的價格會比毛報酬估算略低（約 0.3~0.5% 差距）。

## 時間軸

```
08:30          09:00         09:30                   13:15     13:30
  │              │             │                       │         │
  ├──盤前準備──┤├──進場窗口──┤├────持倉監控期────────┤├──收盤──┤
  │              │             │                       │         │
  取得前日收盤    開盤           停止首次進場            全出場    收盤
  訂閱行情                     (ENTER_CUTOFF_TIME)    (EXIT_TIME)
```

ConfigurableStrategy 的回落買回窗口延伸至 `EXIT_TIME` 前。

---

## 一、ConfigurableStrategy（預設，`STRATEGY_TYPE=configurable`）

### 額外能力

| 功能 | 說明 |
|------|------|
| env 漲幅區間 | `MIN_PCT_CHG_ON_ENTRY`、`MAX_PCT_CHG_ON_ENTRY`、`BUY_ENTRY_TARGETS` |
| LLM 進場閘門 | `LLM_GATE_ENABLED=true` 時須通過情緒/當沖分數 |
| 回落買回 | `ALLOW_SAME_DAY_REENTRY=true` 且淨利 ≥ `REBUY_TARGET_NET_PCT` |
| LLM 負向出場 | `LLM_EXIT_ON_NEGATIVE=true` 時 sentiment 轉負可觸發賣出 |

### 進場：首次

- 時間 < `ENTER_CUTOFF_TIME`
- `in_entry_range(symbol, pct_chg)` — 預設 1% < 漲幅 < 5%（`entry_rules.py`）
- 通過 `llm_gate.allow_entry()`（若啟用）

### 進場：回落買回

- 時間 < `EXIT_TIME`（比首次進場窗口更長）
- 現價 < 上次賣出價，且買回→以賣出價平倉的淨利 ≥ `REBUY_TARGET_NET_PCT`（預設 2%）
- 受 `PER_SYMBOL_DAILY_MAX_ORDERS`、`REENTRY_COOLDOWN_SECONDS` 限制

### 張數計算

使用 `_calc_quantity()`，**含手續費**；支援零股模式 `USE_ODD_LOT=true`。

---

## 二、EtfFollowStrategy（`STRATEGY_TYPE=etf_follow`）

- 須有 ETF 共識訊號（新建倉 ≥ `ETF_MIN_CONSENSUS_NEW`、加碼 ≥ `ETF_MIN_CONSENSUS_ADD`）
- 漲幅：`-1% < pct_chg < ETF_MAX_PCT_CHG_ON_ENTRY`（預設 4%）
- 張數依共識強度可 boost×2；資金上限用 `effective_fund_cap()`（含手續費）
- **LLM 進場閘（刻意預設關閉）**：跟單以共識訊號為主，**預設不經** `llm_gate.allow_entry()`。
  若要與 `ConfigurableStrategy` 對齊，設 `ETF_FOLLOW_LLM_GATE=true`（且通常同時啟用 `LLM_GATE_ENABLED=true`）。

---

## 三、出場規則（BaseStrategy 共用）

### 4.0 出場授權與 AI 標籤

| 條件 | 說明 |
|------|------|
| AI 買進標籤 | 買單 `custom_field=AIBUY` → 部位 `owner_tag=AI`；非 AI 部位不會被自動賣出 |
| 使用者指定門檻 | `SELL_PROFIT_TARGETS=2330:8,0050:5.5` 設定後，該檔須達門檻才允許自動賣出 |

> **⚠️ SELL_PROFIT_TARGETS 風險**：有設定的股票，**未達標時停損、移動停利、收盤全出皆會被擋下**，可能保留隔夜部位。當沖請謹慎使用，或確保門檻低於停損線。

> **⚠️ LLM 賣出閘門**：`LLM_SELL_GATE_ENABLED=true` 時，AI 偏多可擋下移動停利；收盤全出預設由 `LLM_SELL_GATE_BYPASS_CLOSE=true` 略過（見參數表）。停損由 `LLM_SELL_GATE_BYPASS_STOP_LOSS=true`（預設）略過。

### 4.1 固定停損

| 項目 | 值 |
|------|-----|
| 觸發條件 | 淨利 PnL ≤ `STOP_LOSS_PCT`（預設 -3%） |
| 下單方式 | 市價 IOC 賣出 |
| 備註標記 | `sl` |

### 4.2 移動停利 (Trailing Stop)

**階段 1 — 獲利門檻**：淨利 PnL 須先達 `TAKE_PROFIT_PCT`（預設 6%）。

**階段 2 — 回撤出場**：追蹤淨利高點（high watermark），當 `(peak - current) >= TRAILING_STOP_PCT`（預設 2%）時觸發。

| 條件 | 說明 |
|------|------|
| 淨利 ≥ 門檻 | 追蹤期間 peak ≥ `TAKE_PROFIT_PCT` |
| 回撤 ≥ 閾值 | `peak - current >= TRAILING_STOP_PCT`（淨利 % 點差，非價格 %） |
| 漲停潛力 | `limit_up_potential=true` 時不觸發 |

### 4.3 收盤全出場

| 項目 | 值 |
|------|-----|
| 觸發條件 | 當前時間 >= `EXIT_TIME`（預設 13:15） |
| 下單方式 | 市價 IOC 賣出 |
| 備註標記 | `close` |
| 執行方式 | 獨立背景 Thread，每秒檢查 |

若全部被 `SELL_PROFIT_TARGETS` 或 LLM 賣出閘門擋下，策略會記錄警告並**保留部位**，不再強制清倉。

---

## 五、RiskGuard 閘門（所有買單必經）

不論策略類型，實際買單須通過 `RiskGuard.check_entry()`：

| 規則 | 說明 |
|------|------|
| Kill Switch | `data/.kill_switch` 存在 → 拒絕進場 |
| 黑名單 / 手動持股 | `BLACKLIST_SYMBOLS`、`MANUAL_HOLD_SYMBOLS` |
| 漲幅上限 | `MAX_PCT_CHG_ON_ENTRY > 0` 時，`abs(pct_chg)` 超過上限拒絕（含跌幅過大） |
| 下單頻率 | `DAILY_MAX_ORDERS`、`PER_SYMBOL_DAILY_MAX_ORDERS` |
| 再進場冷卻 | `REENTRY_COOLDOWN_SECONDS > 0` 時，平倉後 N 秒內拒絕（**優先於**策略層 `ALLOW_SAME_DAY_REENTRY`） |
| 損失熔斷 | `DAILY_MAX_LOSS_TWD` / `DAILY_MAX_LOSS_PCT` — **僅計已實現損益**，觸發後自動拉 Kill Switch |
| 資金 / 餘額 | `effective_fund_cap()`、`CHECK_ACCOUNT_BALANCE` |

出場 `check_exit()` 永遠允許（平倉優先）。

---

## 六、防護機制

### 6.1 防重複下單

每個 symbol 有 `pending_orders` 清單；有待成交委託時不送新單。

### 6.2 進場鎖

`_enter_placed` 防止重複送單；平倉後清除。ConfigurableStrategy 支援回落買回（見 §二）。

### 6.3 資金上限（同時曝險）

`_fund_used` 追蹤**同時占用額度**：買進時 `+= buy_cash_required`（含手續費），賣出時 `-= buy_cash_required(成本價, 賣出數量)`；完全平倉後應歸零（無其他持倉時）。`RiskGuard` 與策略共用 `effective_fund_cap()`；trade 模式送單後另有 `pending_exposure` 暫扣，成交或取消後釋放。狀態持久化於 `data/risk_state_*.json`。

狀態檔讀不出來時 fail closed：今日狀態檔存在但讀不出來，或今日還沒有狀態檔而最近一個前一日狀態檔存在但讀不出來（隔夜持倉成本不明），都會拉 Kill Switch、原檔另存 `.corrupt`、記 ERROR；出場不受影響。前一日狀態檔不存在是正常情況，不拉。確認與解除見 [operations.md](operations.md) 4.8。

### 6.4 委託狀態輪詢

獨立 Thread 每 3 秒清理已完成 pending orders。

微笑策略的未成交限價單超過 `SMILE_ORDER_TIMEOUT_SECONDS`（預設 120，0 停用）會送取消。取消請求成功送出後不重送；送出失敗才重試，每次至少隔 15 秒，最多 3 次。3 次都失敗：記 ERROR、發一則通知，不拉 Kill Switch；那張委託還掛著，該檔當天不再送買單或賣單，要到券商端手動取消（見 [operations.md](operations.md) 4.9）。

### 6.5 啟動安全檢查（trade 模式）

比對券商庫存與本工具 AI 紀錄；異常 → Kill Switch。`MANUAL_HOLD_SYMBOLS` 可排除手動持股。

---

## 七、設定參數一覽

| 參數 | 預設值 | 影響 |
|------|--------|------|
| `STRATEGY_TYPE` | `configurable` | 策略類型（見總覽表；`default` 自動對應 `configurable`） |
| `ENTER_CUTOFF_TIME` | 09:30 | 首次進場窗口結束 |
| `EXIT_TIME` | 13:15 | 全出場時間 |
| `STOP_LOSS_PCT` | -3.0 | 固定停損（淨利 %） |
| `TAKE_PROFIT_PCT` | 6.0 | 移動停利啟動門檻（淨利 %） |
| `TRAILING_STOP_PCT` | 2.0 | 淨利高點回撤出場（% 點差） |
| `SELL_PROFIT_TARGETS` | 空 | 每檔賣出門檻；**未達標會擋停損/收盤** |
| `DAILY_FUND_BUDGET` | 0 | 每日曝險上限；>0 優先於 MAX_FUND |
| `MAX_FUND` | 500,000 | 總可用資金 |
| `ALLOW_SAME_DAY_REENTRY` | true | 策略層允許當日再進（受冷卻限制） |
| `REENTRY_COOLDOWN_SECONDS` | 0 | RiskGuard 再進場冷卻（秒） |
| `REBUY_TARGET_NET_PCT` | 2.0 | 回落買回淨利門檻（ConfigurableStrategy） |
| `LLM_GATE_ENABLED` | false | LLM 進場閘門（ConfigurableStrategy） |
| `ETF_FOLLOW_LLM_GATE` | false | EtfFollow 亦套用 LLM 進場閘（通常搭配上一項） |
| `LLM_SELL_GATE_ENABLED` | false | 賣出前 AI 分析 |
| `LLM_SELL_GATE_BYPASS_STOP_LOSS` | true | 停損略過 AI 賣出閘門 |
| `LLM_SELL_GATE_BYPASS_CLOSE` | true | 收盤全出略過 AI 賣出閘門 |
| `MAX_LOT_PER_SYMBOL` | 2 | 每檔最大張數 |
| `MAX_PCT_CHG_ON_ENTRY` | 0 | RiskGuard 漲跌幅上限（0=不檢查） |
| `MANUAL_HOLD_SYMBOLS` | 空 | 手動持股，永不自動交易 |

> **簡報 / 評分建議值**：`prompts/intraday_brief.yaml` 與 `scoring.py` 的當沖停損 -1% / 停利 +2% 僅供人工參考，**不會**被 bot 自動執行。Bot 預設為停損 -3%、移動停利 6%/2%。

---

## 八、自訂策略

繼承 `BaseStrategy` 並實作 `on_tick()` 即可替換買賣邏輯：

```python
from bot.strategy import BaseStrategy

class MyCustomStrategy(BaseStrategy):
    def on_tick(self, tick) -> None:
        # 你的策略邏輯 ...
        pass
```

BaseStrategy 提供部位管理、防重複下單、收盤出場、交易紀錄、通知等功能。
