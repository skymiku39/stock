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

- MIS 的解析有四份（`market_source`、`market_movers`、`price_band_heat`、`resource_adapters`），沒有共用的節流與快取；全市場掃描的批次間隔只有 0.12～0.15 秒。
- 過期只看「報價日期是不是今天」，沒有看年齡；試撮時段的價格、收盤殘留的價格都會被當成現價。完整的規則只存在於 `validate_sources`，正式路徑沒用到。
- 後備只有盯盤的「MIS → 富果」一條。
- `market_movers` 把 0 元的委買委賣當成價格（2026-12-10 已修）。
- 券商串流只在交易／看盤模式使用，訂閱數沒有上限檢查。

## 策略

1. **分級**：`live`（持倉、接近觸發價，5 秒內）、`watch`（觀察名單，60 秒內）、`browse`（瀏覽與問答，5 分鐘內）。`plan_tiers()` 把標的分級，一檔只算最高的那一級。
2. **共用快取**：所有行程讀寫同一個 `data/quotes/cache.json`。有效期內不重查；兩個時間點之間沒有交易時段時（收盤後到隔天開盤前、週末）報價不會變，也不重查。
3. **自我節流**：一次請求最多 50 檔、兩次請求至少間隔 2 秒（跨行程）。失敗或空回應就退避 30 → 60 → 120 → 300 → 600 秒，退避期間不打 MIS。
4. **後備順序**：MIS → 富果（有金鑰才用）→ 資料庫最近一個交易日的收盤價。
5. **品質標記**：每筆報價帶來源、報價時間、年齡與 `quality`——`live`（盤中且 5 分鐘內）、`indicative`（08:30–09:00、13:25–13:30 的試撮價，不能拿來觸發買賣）、`delayed`（盤中但太舊）、`close`（收盤價）、`none`（沒有可用價格；只有單邊委買或委賣也算）。另有 `stale`、`is_trial`、`at_limit`（漲停／跌停）。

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

## 還沒做

- 盯盤（`smile_watch`）、問答的即時報價、情緒紀錄還沒搬；每搬一個都要在盤中實測。
- 全市場掃描（漲跌排行、價格帶熱度）的批次間隔只有 0.12～0.15 秒，遠高於社群回報的上限；放慢後一次掃描約 80 秒，要不要改需要決定。
- 秒級報價改用永豐串流訂閱（不輪詢），並加上訂閱數上限檢查。
- 興櫃。
