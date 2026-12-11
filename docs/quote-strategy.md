# 現價查詢策略

2026-12-10 整理。目的：查現價不再各做各的，改成一個入口（`bot.quotes`），依用途決定要多新、用哪個來源、被擋時怎麼辦。

## 其他程式與服務怎麼做（調查結果）

| 對象 | 做法 | 對我們的意義 |
|---|---|---|
| twstock | 直接打證交所 MIS `getStockInfo.jsp`，多檔用 `\|` 串接；沒有節流、沒有快取，失敗立即重試 3 次。README 寫「每 5 秒 3 個請求，超過會被封」 | 立即重試是反例；上限數字來自社群，不是官方 |
| node-twstock | 同一個端點，零股改打 `getOddInfo.jsp`；內建節流，預設每 5 秒 1 個請求 | 客戶端要自帶節流 |
| 永豐 Shioaji（官方文件） | `snapshots` 一次最多 500 檔，與 ticks、kbars 共用「10 秒 50 次」，超限停 1 分鐘；文件明寫快照不是即時行情來源，盤中要用訂閱。訂閱上限 200 個、不耗流量；tick 帶 `simtrade` 試撮旗標 | 要秒級就用訂閱，不要輪詢快照 |
| 富果 Fugle（官方文件） | 免費方案 REST 每分鐘 60 次、WebSocket 5 個訂閱；回傳有 `isTrial`、`isClose` | 只夠當後備與抽查 |
| 富邦新一代 API | 日內每分鐘 300 次；WebSocket 一條連線 300 個訂閱；超限回 429、等 1 分鐘 | 超限的後果都是「停用一段時間」 |
| FinMind | 即時快照只給付費方案；大量錯誤請求會封 IP | 不納入即時層 |
| yfinance | 台股延遲 20 分鐘 | 不適合盯盤 |
| 證交所／櫃買 OpenAPI | 只有收盤後資料 | 只能當收盤價來源 |
| Interactive Brokers | 訂閱數（market data lines）是有限額度，滿了要先退訂 | 訂閱額度要留給最重要的標的 |

證交所網站使用條款禁止以自動程式大量下載，沒有訂頻率。所以原則是：能不查就不查，查就一次查完。

沒查到的：元大、群益的公開限制；MIS 一次請求的檔數上限（只有社群的小量實測）；MIS 試撮欄位的可靠說明。

來源：twstock `realtime.py` 與 README、node-twstock、sinotrade.github.io（`tutor/limit`、`market_data/snapshot`、`market_data/streaming/stocks`）、developer.fugle.tw（`docs/pricing`、`docs/data/http-api/intraday/quote`）、fbs.com.tw `TradeAPI/docs/market-data/rate-limit`、finmind.github.io、twse.com.tw `zh/terms/use.html`、interactivebrokers.github.io `tws-api/market_data.html`。

## 我們原本的問題（盤點結果）

- MIS 的解析有四份（`market_source`、`market_movers`、`price_band_heat`、`resource_adapters`），沒有共用的節流與快取；全市場掃描的批次間隔只有 0.12～0.15 秒（2026-12-10 已改為 1.7 秒、2026-12-11 起再排跨行程的時槽，見策略第 3 點）。
- 過期只看「報價日期是不是今天」，沒有看年齡；試撮時段的價格、收盤殘留的價格都會被當成現價。完整的規則只存在於 `validate_sources`，正式路徑沒用到。
- 後備只有盯盤的「MIS → 富果」一條。
- `market_movers` 把 0 元的委買委賣當成價格（2026-12-10 已修）。
- 券商串流只在交易／看盤模式使用，訂閱數沒有上限檢查（2026-12-10 已加：`SjBroker` 與 `observed_stream.capture_stream` 到 200 個就不再訂，並寫清楚的錯誤）。

## 策略

1. **分級**：`live`（持倉、接近觸發價，5 秒內）、`watch`（觀察名單，60 秒內）、`browse`（瀏覽與問答，5 分鐘內）。`plan_tiers()` 把標的分級，一檔只算最高的那一級。
2. **共用快取**：所有行程讀寫同一個 `data/quotes/cache.json`。有效期內不重查；兩個時間點之間沒有交易時段時（收盤後到隔天開盤前、週末）報價不會變，也不重查。
   - 跨過開盤（09:00）、收盤前試撮（13:25）、收盤（13:30）的快取不沿用：試撮價不能被當成現價或收盤價。
   - 快取檔壞掉、時間格式錯、快取時間在未來（時鐘被調過）都當成沒有快取，重查後覆蓋。
   - 不查行事曆：國定假日的平日當成有開盤，只是多查幾次，拿到的仍是前一個交易日的報價（標成 `close`、`stale`）。
3. **自我節流**：一次請求最多 50 檔、兩次請求至少間隔 2 秒（跨行程）。失敗或空回應就退避 30 → 60 → 120 → 300 → 600 秒，退避期間不打 MIS。
   - 送出前先在檔案鎖裡登記「下一個可以送的時間」，所以多個行程同時查也會排成一列；拿不到鎖時照讀到的狀態等，並記一筆警告。
   - 送出前會再看一次退避狀態：別的行程剛失敗，這邊剩下的批次就不送。
   - MIS 回應正常、只是沒有這檔（代號不存在）不算失敗，不退避；連線失敗、逾時、格式不對才算。
   - 全市場掃描（漲跌排行、價格帶熱度）不經過這一層取價，但共用同一份退避狀態：連續 3 個批次失敗就停止掃描並登記退避，退避期間不掃描。
   - 全市場掃描自己的節奏：兩次請求送出之間至少隔 1.7 秒（`bot.market_movers.SCAN_BATCH_INTERVAL_SEC`，進站的首頁請求也算一次；請求本身花的時間算在間隔裡）。這是單一次掃描的下限。
   - 全市場掃描的每個請求（含首頁）送出前還要排這一層的時槽（`bot.market_movers.SharedMisThrottle` → `QuoteService.claim_mis_slot`，2026-12-11）：兩個掃描同時跑、或掃描中別的行程也經由 `bot.quotes` 查價時，所有請求排成同一列，合計最多每 2 秒一個（5 秒內最多 3 個）。約 1,990 檔、45 個批次，一次掃描約 90～100 秒；同時有別的掃描或查價時更久。
   - 時槽沒有優先權（先登記先送）。掃描不預先佔位：等滿自己的 1.7 秒、真的要送了才登記，所以掃描兩批之間別的行程來查價會排在掃描前面，最多等一個時槽（約 2 秒），掃描往後順延。
   - 節流檔讀寫失敗（鎖拿不到、寫不進去）時，掃描退回只靠自己的 1.7 秒間隔並記一次警告，不會因此失敗。掃描途中別的行程登記了退避，剩下的批次不送、結果標成不完整。
   - 不在這一列裡的：盯盤（`smile_watch`，每 20 秒一個請求）、交易主程式與 `validate_sources` 直接用 `TwsePublicMarketSource`。盯盤和掃描重疊時，偶爾會在同一個 5 秒內多出一個請求（要等盯盤搬進這一層才會消失）。儀表板的掃描結果快取 5 分鐘、不自動更新；`SCHEDULER_WATCH_SNAPSHOT_INTERVAL_MIN` 最少 5 分鐘（設得更小時排程器一律用 5）。
4. **後備順序**：MIS → 富果（有金鑰才用）→ 資料庫最近一個交易日的收盤價。MIS 只有單邊掛單（漲跌停鎖住）也會問富果；富果的報價時間是最後一筆成交的時間，鎖住很久時會標成 `delayed`。
5. **品質標記**：每筆報價帶來源、報價時間、年齡與 `quality`——`live`（盤中且 5 分鐘內）、`indicative`（不能拿來觸發買賣的參考價，見下）、`delayed`（盤中但太舊）、`close`（收盤價）、`none`（沒有可用價格；只有單邊委買或委賣也算）。另有 `stale`、`is_trial`、`at_limit`（漲停／跌停）、`is_trade_price`、`spread_ticks`。
   - `indicative` 有三種來源：(a) 試撮——時鐘在 08:30–09:00、13:25–13:30，或 MIS 自己標了試算（`ts=1`，延後開盤時 09:00 之後也會有）；(b) 盤中的委買委賣中間價，但買賣價差超過 2 檔；(c) 收盤後還只有中間價（整天沒成交）。
   - MIS 只有在最新一筆更新剛好是成交時才給成交價（`z`），其餘時候 `z` 是 `-`，拿到的是委買委賣中間價。大型股也常常如此（12-10 11:19 實測 2002、0050 都是中間價）。價差在 2 檔以內的中間價仍標 `live`，但 `is_trade_price` 是 false；一定要成交價的用途請看這個欄位。
   - MIS 的 `pz` 是試算價不是「上一筆成交價」（12-10 08:31 實測：`z="-"`、`pz` 有值、`ts="1"`）。`price_basis` 仍沿用舊名 `previous_trade`，是否試算看 `mis_trial`／`is_trial`。

```powershell
.venv\Scripts\python.exe -m bot.quotes 2002 1101 6488 --root C:\skymiku\stock --tier watch
```

查零股報價、同時用富果核對：

```powershell
.venv\Scripts\python.exe -m bot.quotes 2002 0050 --root C:\skymiku\stock --odd-lot
.venv\Scripts\python.exe -m bot.quotes 2002 0050 --root C:\skymiku\stock --tier live --check
```

- 零股報價走另一個端點（`getOddInfo.jsp`）、另一份快取，沒有後備；零股 09:10 才第一次撮合。
- `--check` 會一檔一次去查富果（免費方案每分鐘 60 次），只比兩邊都是當日成交價、時間差 60 秒內的；差超過 2 檔記警告。

## 已經改用這一層的程式

- 盤中追蹤表（`bot.intraday_live`）：儀表板、觀察池、盤中建議共用；多了 `quote_quality`、`quote_age_seconds`、`quote_is_trial` 三欄。
- 情緒紀錄的 0050 漲跌幅（`bot.smile_mood_log`，`browse` 級、有後備）：只認當日的報價，休市日記為空。
- 問答的即時報價證據（`resource_adapters.LiveTickerAdapter`，`browse` 級、不用後備）：快取的報價仍帶原本那次回應的 `source_document_id`；MIS 退避中會在警告裡寫明。

## 還沒做

- 盯盤（`smile_watch`）還沒搬（會發提醒，要在盤中觀察一整段才換）；目前只加了兩個判斷：「MIS 標成試算的報價不拿來觸發提醒」，以及「委買委賣中間價的買賣價差超過 2 檔時不拿來觸發提醒，改問富果的成交價；富果沒設定、失敗或沒有當日成交價就略過這一輪」（2026-12-11，`smile_watch.MAX_MID_SPREAD_TICKS`，算法和這一層的 `spread_ticks` 相同）。盯盤自己的請求還不在跨行程的時槽裡。
- 漲跌排行頁的快取鍵仍含排序與檔數（改條件要重新按「搜尋市場」）；價格帶熱度已改成快取整份掃描結果。
- 秒級報價改用永豐串流訂閱（不輪詢）。
- 13:25–13:30 收盤前試撮時 MIS 的 `ts` 是不是 `1` 還沒實測（開盤前已確認）；報價層另外用時鐘判斷，不受影響。
- 興櫃。
