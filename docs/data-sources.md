# 資料源清單與健康度驗證

本文件列出系統使用的所有外部資料源、用途、是否需要憑證、以及失敗時的 fallback。
可用 `uv run stock-validate` 一鍵做健康度檢查 (見最後一節；**省略 `--root` 才是對正式 `data/` 的安全預設**)。

> 三層驗證概念：**link** 連結有填且格式正確 → **http** 能抓到有效內容 → **parse** 解析後可被流程使用。

## 公開資料源 (免憑證)

| 資料源 | 端點 / URL | 用途 | 憑證 | 失敗 fallback |
|--------|-----------|------|:----:|--------------|
| **公司基本資料 (上市)** | `openapi.twse.com.tw/v1/opendata/t187ap03_L` | 名稱/簡稱/**產業別**/上市日 → 持股分類 | 否 | 每日快取 `data/meta/company_info.json`；舊快取 |
| **公司基本資料 (上櫃)** | `tpex.org.tw/openapi/v1/mopsfin_t187ap03_O` | 同上 (上櫃) | 否 | 同上 |
| 月營收 (上市) | `openapi.twse.com.tw/v1/opendata/t187ap05_L` | 基本面月營收 YoY/MoM | 否 | 本地 cache；上櫃另抓 TPEx |
| 月營收 (上櫃) | `tpex.org.tw/openapi/v1/mopsfin_t187ap05_O` | 同上 (上櫃) | 否 | 本地 cache |
| 月營收更正重抓 | `mopsov.twse.com.tw/nas/t21/{sii,otc}/t21sc03_{民國年}_{月}.csv`（與回補同一份全市場彙總檔） | 公司事後更正的舊月份（OpenAPI 只有最新一個月，更正不會回到資料庫；例：6472 的 2026-10） | 否 | 每日收集的一步（`bot.financial_history.refresh_revenue_corrections`）：每月 12 日起（申報期限 10 日加兩天緩衝）第一次執行時重抓前兩個月，上市、上櫃各一個請求，共 4 個；只覆寫資料庫已有而且數字不同的列，資料庫沒有的公司不新增。每個申報期只做一次，標記檔 `data/daily_research/revenue-refresh.json`；失敗不影響收集的 `complete`，下一輪只重試沒做完的 |
| 估值 PER/PBR/殖利率 (上市) | `openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL` | 估值面 | 否 | 本地 cache |
| 估值 (上櫃) | `tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis` | 估值面 (上櫃) | 否 | 本地 cache |
| **股利分派 (上市)** | `openapi.twse.com.tw/v1/opendata/t187ap45_L` | 現金/股票股利 (依股利年度彙總) | 否 | 舊端點 `t187ap46_L_ex` 已失效；本地 history 累積舊年度 |
| **股利分派 (上櫃)** | `mopsfin.twse.com.tw/opendata/t187ap45_O.csv` | 股利 (上櫃 CSV) | 否 | 本地 cache |
| 除權息結果（歷年現金股利） | TWSE `TWT49U`／TPEx `exDailyQ`（`bot.ex_rights`） | 回測除權息調整；低價股「近 5 年配現金股利年數」（#61，除息日年份；「息」「權息」算有配） | 否 | 可指定區間，一次查五年；上市「權息」列拆不出現金金額（存 NULL）。`--start/--end` 回補時原始回應登錄為 `twse_ex_rights`／`tpex_ex_rights`；每日收集更新今年（回測名單＋低價股名單） |
| 季報 EPS/三率 | `openapi.twse.com.tw/v1/opendata/t187ap06_L_*` (+ TPEx) | EPS、毛利率/營益率/淨利率（只有最新一季，累計值轉單季） | 否 | 本地 cache `data/fundamentals/<ticker>/quarterlies_raw.json`。營收只認「營業收入」欄（一般業、保險業）；「其他業」那張表（`*_mim`：1409、1718、2207、2905）的欄名是「收入」「支出」，以完整欄名對應成營收（沒有毛利、營業利益，只算得出淨利率）；銀行、金控、證券的「淨收益」「收益」不當營收 |
| 歷史月營收／季報（回補） | `mopsov.twse.com.tw/nas/t21/{sii,otc}/t21sc03_{民國年}_{月}.csv`、`mopsov.twse.com.tw/mops/web/ajax_t163sb04`（POST） | 指定期間的月營收與累計損益表 | 否 | `python -m bot.financial_history`；預設每次請求間隔 3 秒、重試 3 次；原始檔留在 `data/raw/*_history_*` |
| 日 K 線 | TWSE `STOCK_DAY` / TPEx `tradingStock` | 技術面 K 線 | 否 | 本地 SQLite `price_history`；上櫃成交量含盤後定價與零股（見 `bot.price_crosscheck`） |
| 全市場單日行情 | TWSE `MI_INDEX`（`type=ALLBUT0999`）／TPEx 上櫃日報（`afterTrading/otc`） | 日 K 交叉核對（`bot.price_crosscheck`）；低價股流動性名單（`bot.lowprice_universe`，收盤價、20 日均量／最低量／均成交值）；低價股篩選報告的 60 日報酬與 ATR 參考欄位（`bot.lowprice_screen`，未還原除權息） | 否 | 原始回應快取在 `data/cache/market_daily/`，任一市場少於 300 檔不存檔，收盤當天 15:00 前抓的也不存檔（上市成交量約 14:45 後才含盤後零股，#73）；逐檔日 K（`STOCK_DAY`）當天 15:00 前抓到的當天那一列同樣不寫入；全市場日報只用來核對與篩選，不寫 `price_history`。上櫃日報成交量不含盤後定價，比逐檔端點少約 0～25% |
| 全市場收盤均價 | `openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_AVG_ALL` | ADR 溢價算現貨的最後備援 | 否 | 先用全市場單日行情（與 ADR 同一天的收盤），再用 yfinance `.TW` |
| 三大法人籌碼 | TWSE OpenAPI (法人/借券/融資) | 籌碼面 | 否 | 本地 cache |
| 注意股／處置股 | 上市 `twse.com.tw/rwd/zh/announcement/notice`、`/punish`；上櫃 `tpex.org.tw/www/zh-tw/bulletin/attention`、`/disposal`（`bot.trading_alerts`，#63） | 低價股排除價量異常（存 `trading_attention`、`trading_disposal`） | 否 | 可指定區間，一次查完不分頁（回應總數與列數不符就拒收）；沒有文件的網頁 JSON，欄位不符整份拒收。每日收集收最近 14 天（漏收會補）；已有的列不覆寫。`編號` 每天重來，不當鍵。處置區間查詢回傳「處置期間重疊」的公告 |
| 盤中零股行情 | 上市 `twse.com.tw/rwd/zh/afterTrading/TWTC7U`；上櫃 `tpex.org.tw/www/zh-tw/afterTrading/oddQuote`（`bot.odd_lot`，#70） | 小額（零股）交易好不好成交（存 `odd_lot_daily`，單位是股與元） | 否 | 一天一份全市場檔，可指定日期（2021 年初的資料查得到）；沒有文件的網頁 JSON，欄位不符整份拒收。上市用「合計」列核對加總；回應日期不是查詢日就拒收。休市日上市回「沒有符合條件的資料」、上櫃回空表。不含盤後零股；當天 15:00 前不收 |
| 加權指數日資料 | 上市 `twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST`（`bot.market_reference`，#140） | 前一交易日的大盤漲跌幅（存 `taiex_daily`） | 否 | 一次一個月；細節見下方「加權指數與可現股當沖名單」 |
| 可現股當沖名單 | 上市 `twse.com.tw/rwd/zh/dayTrading/TWTB4U`；上櫃 `tpex.org.tw/www/zh-tw/intraday/list`（`bot.market_reference`，#140） | 某代號某天能不能現股當沖、是否暫停先賣後買（存 `day_trade_list`） | 否 | 一天一份；當天的還沒收到時，查詢函式用最近一份並標示 `exact=False` |
| 資產負債表／現金流量 | MOPS 全市場彙總 `mopsov.twse.com.tw/mops/web/ajax_t163sb05`（資產負債表）、`ajax_t163sb20`（現金流量表）（`bot.balance_sheet`，#69） | 每股淨值、負債比、營業現金流（存 `quarterly_balance`，金額仟元） | 否 | 一季一個市場各一份，和綜合損益表彙總 `ajax_t163sb04` 同型；2019Q1 起格式相同。同一頁依產業分成數張表，金融業沒有流動資產／流動負債，合計欄有「總計／總額」兩種寫法。市場、季別、單位不符、公司重複、「資產 ≠ 負債 + 權益」都整份拒收。現金流量是年初至當季累計。兩份都成功才寫入；已有的列不覆寫 |
| 交易狀態快照 | 上市 `openapi.twse.com.tw/v1/exchangeReport/TWT85U`（分盤集合競價）、`TWTAWU`（暫停交易）；上櫃 `tpex.org.tw/openapi/v1/tpex_cmode`（變更交易、分盤、管理股、停止交易等旗標） | 目前是否列管（存 `trading_status_snapshots`） | 否 | 只有當下，沒有歷史，從 2026-12-08 起每天收一次。「全額交割」兩邊都沒有專屬端點，可能含在變更交易裡（未驗證） |
| 集保股權分散 | TDCC OpenData `getOD.ashx?id=1-5` | 個股頁大戶 vs 散戶（`bot.chip_distribution`）；每週全市場存表 `shareholding_distribution`（`bot.shareholding`，#62：股東人數、400／1,000 張以上占比） | 否 | 只有最新一週（資料日期每週五），歷史從 2026-12-04 往後累積，另匯入舊快取 09-11、09-18、09-24 三週（quality_status=cached）。每日收集一天試一次，那一週已收過就不寫。表頭、日期、每檔 17 級與「1～15 級 − 第 16 級 = 第 17 級」都要對，單檔不符只拒收那一檔。沒有瀏覽器標頭會無限轉址。網站個股查詢（`smWeb/qryStock`）可查約一年內各週：低價股名單的歷史週別用它回補（`--backfill-web`，quality_status=web，原始資料每檔一份解析後 JSON 登錄為 `tdcc_shareholding_web`）。網站只在差異數調整不是 0 時列第 16 級，人數空白、正負號與開放資料相反，存檔時換成開放資料的寫法（人數存 0）；同樣要求「1～15 級 − 第 16 級 = 合計」。2026-09-24 那週 5 檔與開放資料逐級比對，只有第 16 級人數不同 |
| **法說會行事曆** | `mopsov.twse.com.tw/mops/web/ajax_t100sb02_1` | 法說會日曆 | 否 | 舊主機 `mops.twse.com.tw` 會被安全性阻擋；可用 `MOPS_HOST` 覆寫主機。月檔 `data/calendar/conferences_<YYYY-MM>.json`：抓取失敗（斷網、非 200、被擋、解析不出來）不寫月檔、不更新 `last_full_refresh_at`，保留舊快取，30 分鐘後才重試；只有 MOPS 明確回「查無資料」才存空月檔。月檔不存在＝資料未取得，不是沒有法說會（`missing_calendar_months`）。多日場次（「116/01/04 至 116/01/05」）取開始日 |
| **法說簡報原文** | MOPS 行事曆 `presentation_url` → `data/mops_downloads/` | `research_ticker` 的 `presentation_block` | 否 | 先讀本地 TXT/HTML/PDF；不足時自動下載近 2 場並抽字；失敗則該段為「(無)」 |
| **量化證據** | 本地 fundamentals / chips / etf_holdings | `research_ticker` 的 `quant_block` | 否 | 基本面先讀 cache，空才補抓；籌碼用傳入或近 5 日；ETF 共識只讀本地持股 |
| **重大訊息（全市場定時收集，#133）** | 即時：`mopsov.twse.com.tw/mops/web/ajax_t05sr01_1`（POST，TYPEK=all，只列當天）；每日彙總：上市 `openapi.twse.com.tw/v1/opendata/t187ap04_L`、上櫃 `www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O`（**隔天才出前一天的公告**，盤中抓不到當天的）；依日期：`mopsov.twse.com.tw/mops/web/ajax_t05st02`（POST，year／month／day，回 D-1 日 17:30 之後到 D 日整天，四種市場別） | 每則公告的發言日期與時間、代號、主旨、條款、說明 → `material_news` | 否 | `bot.material_news`；排程 `material_news`（盤中每 5 分鐘抓即時頁）與 `material_news_full`（每小時，含假日）；細節見下方「重大訊息定時收集」 |
| 重大訊息（個股即時查詢） | 同上的 `t187ap04_L`，加 `mopsov` 個股歷史 `ajax_t05st02` | `ask`、`stock-auto-research --llm-only`、儀表板按鈕用的個股重大訊息清單 | 否 | `bot.mops_scraper.fetch_material_info`；只在這三處被呼叫時逐檔抓，不是定時收集；遇安全性阻擋會明確標記失敗 |
| 新聞 | 鉅亨網 cnyes | 題材/情緒 | 否 | 空清單 |
| 網路搜尋 | DuckDuckGo HTML | 法說/題材研究 | 否 | DDG 目前一律回 HTTP 202 驗證頁；研究流程以 strict 模式偵測，熔斷後略過並在 `WebMaterial.source_status` 與 LLM 素材【來源狀態】標示不可用 |
| 財經 RSS 訂閱 | 啟用中共 88 個來源（`RSS_FEEDS`，`Feed(name, url, region, lang)`；另有 5 個停用、設定保留在 `ALL_RSS_FEEDS`，見下方「停用的 RSS 來源」）：tw/zh 28（Yahoo 奇摩、經濟日報、自由時報、工商時報、MoneyDJ、中央社、科技新報、DIGITIMES、ETtoday、iThome、天下、鉅亨網、風傳媒、INSIDE、TechOrange、公視、遠見）；us/en 30（CNBC、MarketWatch、WSJ、Bloomberg、Seeking Alpha、NYT、Politico、Fed、TechCrunch、EE Times、Axios、Ars Technica、The Verge）；uk/en 11（BBC、FT、Economist、Sky News、Bank of England、The Register、Independent）；eu/en 5（DW、France 24、ECB、Le Monde 英文版）；asia/en 9（Nikkei Asia、SCMP、Focus Taiwan、Taipei Times、Japan Times、Yonhap、CNA 新加坡、Straits Times）；cn/en 5（新華社英文版、環球時報、CGTN 三個分類，皆為官媒） | 個股新聞補料與原文抓取 (DDG 替代來源) | 否 | 單一 feed 失敗不影響其他；各 feed 狀態記於 `source_status['rss:<名稱>']`；中文 feed 以代號/中文名稱比對，英文 feed 以公司英文簡稱字詞邊界比對（無英文簡稱則 `skipped (no english name)`）；抓取為 stream + 8 秒連線/讀取逾時 + 20 秒總時限 + 5MB 上限，快取於 `data/cache/rss/<name>.xml`（TTL 30 分鐘，失敗時退回過期快取並標 `stale cache`）；raw 以 `rss_feed` 保存；中國官媒見下方「官媒來源」，不含俄羅斯官媒 |
| 國際與地緣政治 | 同上 RSS 來源，以 `config/world_watch.json` 的領導人與主題關鍵字篩選 | 個股研究的【國際與地緣政治】區段（`WebMaterial.world_results`，不併入搜尋結果、不抓原文） | 否 | 分數 = 命中領導人數 × 2 + 命中主題數，≥2 才收；共用 RSS 快取；總結記於 `source_status['world']`；**人名與職位會更換，`world_watch.json` 需定期確認** |
| 美股/指數/VIX/ADR | yfinance | 跨市場連動 | 否 | TWSE 收盤 fallback；未安裝則「無資料」 |
| **台指期正逆價差** | `openapi.taifex.com.tw/v1/DailyMarketReportFut` | 期貨領先指標 (正逆價差) | 否 | 抓不到則 macro note 標記、不影響其他分析 |

### 官媒來源（`Feed.stance == "official"`）

使用者 2026-11-16 決定採用新華社、CGTN、環球時報（#25）。它們是中國官方說法，與台股關聯高（出口管制、稀土、反制裁、軍演），但不能當成事實來源，所以處理方式與一般來源不同：

- 素材中每一則都標成 `(來源｜官方立場)`，區段內附一行提醒：要有非官方來源交叉核對才能當成事實引用，否則只能寫成「中國官方表示」。
- 不抓原文。原文進素材後就沒有標示。
- 只收 7 天內、有發布日期的項目。
- 國際與地緣政治管道：保留 5 個名額給官媒（它們的關鍵字分數通常較低，不保留就進不了前 30），上限 8 則；素材中排在一般來源之後。
- 新華社英文版與環球時報自己的 RSS 已停更（新華社停在 2017 年，環球時報停在 2026-10-09），所以改經 Google News 的 `site:` 查詢取最近兩天；連結是 Google News 的轉址。CGTN 用官方 RSS。新華社中文 RSS 停在 2022 年，沒有採用。
- 同一則官方消息常同時出現在多個官媒，目前沒有跨來源去重。
- 俄羅斯官媒（TASS、RT）不採用：關聯低、可信度低。

### 停用的 RSS 來源

設定還在 `web_search.py` 的來源清單裡，只是列入 `DISABLED_RSS_FEEDS`（名稱 → 原因與日期）：不抓取，
RSS 存檔、來源驗證與新鮮度檢查的來源數與失敗數都不算它們。要恢復時把 `DISABLED_RSS_FEEDS` 的那一行刪掉。

| 來源 | 停用日期 | 原因 |
|------|----------|------|
| `guardian_business`、`guardian_world`（Guardian） | 2026-12-11 | 長期被對方拒絕（HTTP 403） |
| `euronews_business`（Euronews） | 2026-12-11 | 長期被對方拒絕（HTTP 403） |
| `nasdaq_markets`（Nasdaq） | 2026-12-23 | 12-17 起每次都連線逾時（讀取 8 秒無回應，換瀏覽器 UA 也一樣）；每 5 分鐘的收集每次白等 8 秒 |
| `politico_eu`（Politico Europe） | 2026-12-24 | 12-23 17:18 起每次都被對方拒絕（HTTP 403）；美國版 `politico` 不受影響 |

### 未採用的 RSS 來源（2026-11-16 實測）

列在這裡是為了不要重複嘗試；狀況改變時再測。

| 來源 | 結果 |
|------|------|
| 商業周刊 | `/rss`、`/feed`、`/rss/latest`、舊 `cmsapi` 端點都是 404 或連不上；FeedBurner 的同名 feed 不是 XML。找不到公開 RSS。 |
| 數位時代 | 官方 `/rss`、`/feed` 都是 404；FeedBurner 的 `bnext` 還在，但最新一則是 2009 年。 |
| 今周刊 | `/rss`、`/feed` 回傳的不是 XML。 |
| 財訊 | `/rss` 可解析，但最新一則停在 2026-06-05。 |
| 聯合新聞網產經（`udn.com/rssfeed/news/2/6644`） | 回 20 則但標題全空、日期為 1970。經濟日報的 feed 已在清單內。 |
| 中時新聞網 | `/rss/realtimenews*.xml`、`/rss/money.xml` 都是 404。 |
| Reuters | 已無公開 RSS（舊 `feeds.reuters.com` 連不上，其餘 404）。 |
| AP | 官方 hub RSS 回 403；第三方鏡像不採用。 |
| Kyodo News、Barron's、Yahoo Finance（美國） | 測過的網址都是 404；Yahoo 的個別代號 feed 只回 1 則。 |
| Telegraph | 402（付費牆）。 |
| CNN Business | feed 還在，但最新一則是 2018 年。 |
| Semiconductor Engineering | 內容可用，但用專案抓取器（讀取逾時 8 秒）連續兩次逾時，會拖慢每次抓取，暫不採用。 |
| Korea Herald | 兩次實測一次成功、一次連線失敗，不穩定，暫不採用。 |
| NHK、Handelsblatt | 可用，但內容是日文／德文，目前只比對中文與英文。 |

Focus Taiwan 的正確來源是中央社的 FeedBurner（`rsscna/engnews`）；Taipei Times 是 `/xml/index.rss`；Japan Times 的 `/feed/` 現在可抓（先前回 403）。

### Macro 時間與來源判定

macro 快照的 `asof_date` 是快照／抓取日期，不等於每一筆行情的觀測日期。
指數、ADR、台股現貨與 USDTWD 會各自保存 `source_date`；ADR 溢價若跨市場
日期未對齊，結果仍可供參考，但會在 `notes` 標示日期差異。台股現貨若退回
TWSE `STOCK_DAY_AVG_ALL` 且回應未提供可可靠確認的觀測日，系統會保留空白，
不以抓取時間冒充市場日期。

重大訊息 OpenAPI 的「有效回應但沒有該股票」與「HTTP／JSON 失敗」也會分開
記錄：前者是 `openapi_valid=true` 且 `openapi_count=0`，後者保留
`openapi_valid=false` 與 `openapi_error`，不會把來源故障當成沒有重大訊息。

### 重大訊息定時收集（#133，`bot.material_news`）

2026-12-23 實測各端點（同一時間比對）：

| 來源名稱（`source_documents.source`） | 端點 | 內容 | 什麼時候有資料 |
|---|---|---|---|
| `material_news_realtime` | MOPS 即時重大訊息 `ajax_t05sr01_1` | 當天全部公告（上市、上櫃、興櫃、公開發行同一頁）；沒有市場別與說明全文 | 公告後幾分鐘內（15:02 的公告 15:06 已列出）；隔天就不在這一頁 |
| `material_news_twse_openapi` | 上市 OpenAPI `t187ap04_L` | 前一天的上市公告，含說明全文 | 隔天清晨（實測 Last-Modified 05:24）；出表日期＝今天、發言日期＝昨天 |
| `material_news_tpex_openapi` | 上櫃 OpenAPI `mopsfin_t187ap04_O` | 前一天的上櫃公告，含說明全文；欄位名是 `SecuritiesCompanyCode`、`CompanyName`、`Date` | 同上 |
| `material_news_mops_daily` | MOPS 依日期 `ajax_t05st02` | 查 D 日回 D-1 日 17:30 之後到 D 日整天，四種市場別、含說明全文；可查任意日期 | 隨時；12-22 這天上市 163 則、上櫃 69 則，和兩個 OpenAPI 完全相同 |

- **盤中只有即時頁看得到當天的公告**；兩個 OpenAPI 隔天才有，不能拿來做盤中判斷。
- 每則公告一列存 `material_news`：`ticker`、`announced_at`（台灣時間 `YYYY-MM-DDTHH:MM:SS`）、`subject`、`market`
  （`twse`／`tpex`／`emerging`／`public`；只從即時頁收到時是空字串，隔天由 OpenAPI 或依日期頁補上）、`clause`、`fact_date`、
  `description`、`source`（第一個收到的來源）、`sources`（收到過的所有來源）、`first_seen_at`（第一次收到的時間）、
  `source_record_id`（原始回應在 `source_documents` 的編號）。
- 主鍵是（代號、發言時間、主旨指紋）。同一則公告在各來源的主旨只差在換行、HTML 字元參照（`&#12198;`）與康熙部首字，
  指紋先正規化再算，所以三個來源收到同一則只會有一列（12-23 實測：即時頁 51 則隔一分鐘用依日期頁重收，51 則全部併入、沒有多出列）。
- 回應裡沒有這個來源還沒寫過的公告時，不登錄原始回應也不寫資料庫；盤中每 5 分鐘抓一次不會讓 `source_documents` 一直長。
- 查詢函式（只讀資料庫、不連網）：

  ```python
  from bot.material_news import material_news_since_prev_close

  check = material_news_since_prev_close(
      ticker,                 # 代號，例如 "2330"
      at=None,                # datetime；預設現在。沒有時區的當成台灣時間
      root=None,              # 專案根目錄（讀 data/stock.db 與 data/material_news/status.json）
      db_path=None,           # 直接指定資料庫檔時用
      close_time=dt.time(13, 30),
      holidays=(),            # 國定休市日；專案沒有休市日曆，連假後第一天要由呼叫端給，否則只跳過週末
  )
  check.has_news            # 前一個交易日收盤之後到 at 為止有沒有公告
  check.items               # 由新到舊的清單，每筆有 announced_at、subject、market、clause、description、sources、first_seen_at
  check.window_start        # 起算時間（前一個交易日 13:30）
  check.last_collected_at   # 即時來源最近一次成功收集的時間；空字串＝從沒收過
  ```

  `at` 之後才公告的不會回傳。`has_news=False` 不一定代表沒有公告：`last_collected_at` 是空的或離 `at` 很遠時是資料沒有在收，
  呼叫端要自己分開處理。回測過去的日子時，`first_seen_at` 可以用來排除「公告時間在 `at` 之前、但當時其實還沒收到」的列（回補進來的都是這種）。

### 加權指數與可現股當沖名單（#140，`bot.market_reference`）

2026-12-23 實測：

| 來源名稱（`source_documents.source`） | 端點 | 內容 | 什麼時候有資料 |
|---|---|---|---|
| `twse_taiex_daily` | `twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST?date=YYYYMMDD` | 該月每個交易日的開高低收；民國年日期、數字有千分位 | 17:55 已有當天的收盤；可查到民國 88 年 1 月 5 日。OpenAPI 的 `indicesReport/MI_5MINS_HIST` 只有本月，不用 |
| `twse_day_trade_list` | `twse.com.tw/rwd/zh/dayTrading/TWTB4U?date=YYYYMMDD&selectType=All` | 上市可現股當沖的證券；註記 `Y`＝暫停先賣後買 | 17:55 已有當天的名單（成交統計當晚才補）；**查還沒公布的日期會回前一份名單**，程式核對回應的 `date` |
| `tpex_day_trade_list` | `tpex.org.tw/www/zh-tw/intraday/list?date=YYYY/MM/DD` | 上櫃可現股當沖的證券；註記 `＊`＝暫停先賣後買；`disposalData` 是當天臨時變更交易、暫停現股當沖的證券 | 17:55 已有當天的名單；網頁寫明資料從民國 103 年 1 月 6 日開始；還沒公布的日期回空表 |

- **當天的名單開盤前拿不拿得到**：上市很可能可以。同一份名單的 OpenAPI（`exchangeReport/TWTB4U`）檔案時間是 12-23 05:22，
  內容日期就是 12-23，代號與註記和收盤後的網頁版完全相同。上櫃的 OpenAPI（`tpex_securities`）檔案時間是 16:08，看不出開盤前有沒有。
  上面兩個網頁端點在開盤前的回應還沒有實測。
- 排程只在收盤後跑，所以**盤中查當天時用的是前一個交易日的名單**（`exact=False`）。名單每天只變動幾檔（12-01 到 12-23 上市多 11 檔、少 5 檔），
  但暫停先賣後買的註記每天都有進出，用前一天的近似時不要太相信 `sell_first_suspended`。
- 名單上的都可以現股當沖；暫停先賣後買的仍可先買後賣。不在名單上＝不可以。
- 上市的回應沒有「當天臨時變更交易」的清單，這類上市證券會被當成可以當沖。
- 每個市場少於 `MIN_ROWS`（上市 500、上櫃 300）檔視為不完整、整份拒收；制度剛上路的年份名單比較短，要回補得先調低。
- 查詢函式（只讀資料庫、不連網）：

  ```python
  from bot.market_reference import day_trade_status, day_trade_statuses, taiex_prev_close

  taiex = taiex_prev_close(
      day,                    # date、datetime 或 "YYYY-MM-DD"；只用 day 之前的資料
      root=None,              # 專案根目錄（讀 data/stock.db）
      db_path=None,           # 直接指定資料庫檔時用
      max_age_days=14,        # 最近一筆比這更舊就回 None
  )                           # 沒有資料回 None
  taiex.trade_date, taiex.close, taiex.prev_trade_date, taiex.prev_close
  taiex.change_pct            # 百分比，跌 3.61% 是 -3.61；沒有再前一天的資料時是 None
  taiex.gap_weekdays          # trade_date 與 day 之間缺幾個工作日；大於 0 是遇到休市或漏收

  status = day_trade_status(day, ticker, root=None, db_path=None, max_age_days=14)
  status.eligible             # True 可以、False 不可以、None 沒有資料
  status.sell_first_suspended # 暫停先賣後買
  status.exact                # False＝當天的名單還沒收到，用 status.list_date 那天的近似
  status.reason               # listed／altered_trading／not_listed／no_data
  status.market, status.list_date

  day_trade_statuses(day, tickers, ...)   # 一次查多檔，回傳 {代號: DayTradeStatus}
  ```

  `max_age_days=0` 只認當天的名單。只收到一個市場時，不在名單上的代號回 `None`，不會當成不可以。

> **產業分類 (持股分析「未分類」修復)**：上述公司基本資料的「產業別」原始格式是**數字代碼**
> (例如 `24`=半導體業)，由 `bot/company_info.py` 的 `INDUSTRY_CODE_MAP` 轉成中文後寫入
> 本地 `stock_info`。持股分析頁查 DB 缺名稱/產業時會**自動補抓**；亦可手動全市場補齊：
>
> ```bash
> uv run stock-company-update            # 只補缺漏 (保留人工分類，如 散熱 / PCB / ABF)
> uv run stock-company-update --all       # 以官方資料全覆寫
> uv run stock-company-update --refresh   # 強制重抓來源 (略過當日快取)
> ```
>
> `stock-scheduler` 也會以 `SCHEDULER_COMPANY_INTERVAL_MIN` (預設一天一次) 自動補齊。
> ETF/基金不在公司清單，會標記為「ETF / 基金」而非「未分類」。

## 主動式 ETF 持股

| 來源 | URL 樣式 | 適用 | 失敗 fallback |
|------|---------|------|--------------|
| etfinfo.tw | `etfinfo.tw/etf/{symbol}/holdings` | 目前 27 檔主動式 ETF；Nuxt payload／完整表先做 deterministic parse | 頁面契約改版時保留 raw，才允許受控 LLM fallback |
| MoneyDJ ETF | `moneydj.com/etf/x/basic/basic0007.xdjhtm?etfid={symbol}.tw` | 使用者覆寫來源時的 fallback；前十大摘要不可當完整持股 | 標記 `source_incomplete_top_n`，保留 raw 且禁止 LLM 假補全 |

## 共同基金持股（納入共識追蹤）

| 來源 | URL 樣式 | 適用 | 解析方式 |
|------|---------|------|----------|
| MoneyDJ FundDJ | `moneydj.com/funddj/yp/yp013000.djhtm?a=<fund_id>` | **ALI006 安聯台灣科技基金**（`fund_id=acdd04`） | `fund_holdings_parser` 確定性解析 HTML table（免 LLM）；公司名 → 代號走 `company_info.lookup_symbol_by_name` |

> 共同基金不是 ETF，但持股對共識加碼／跟單候選仍有參考價值，故以虛擬代號
> `ALI006` 掛進 `DEFAULT_ACTIVE_ETFS`，快照同樣寫入 `data/etf_holdings/ALI006/`。
> Shioaji 查不到契約時會自動略過報價，不影響持股共識計算。

> **目前狀態（2026-09-19）**：27 檔 ETF 都已能由 etfinfo.tw 的完整 SSR payload
> 產生可重播的 canonical CSV；其中 00404A／00406A 的選擇權／衍生品列保留於 raw，
> 但明確排除於股票持股模型。若未來來源退化成只有前十大，程式會標記
> **`source_incomplete_top_n`**，不把摘要誤當完整快照，也不會交給 LLM 假補全。
> `stock-scheduler` 仍會定期重抓；只有 parser 契約失敗且來源不是已知 top-N 時，才進入
> 受控的 `extract_etf_holdings` fallback，因此目前正常 batch 不需要 `GEMINI_API_KEY`。
> 主動式 ETF 清單也會在完整研究管線啟動時以 `sync_etf_meta_to_db()` 物化到
> `etf_meta`；這些列是 `config://`、`quality_status=unknown` 的設定 metadata，
> 不會被當成外部市場證據，已有 exact 外部資料則不覆蓋。

## 需憑證 / 即時的資料源

| 資料源 | 用途 | 憑證 | 備註 / fallback |
|--------|------|:----:|----------------|
| Shioaji 即時行情/下單 | trade/watch 模式 | `API_KEY`/`SECRET_KEY`(+CA 實單) | 模擬環境 snapshot 常回 0 筆 → 明確回報限制，不假裝可用 |
| TWSE MIS 延遲報價 | report 模式 tick | 否 | 盤中取得 tick；非盤中至少取得前收價並標示限制 |
| Google Sheets / Drive | 多機同步 | Service Account JSON | 未設定則停用；`stock-validate --cloud` 才 live ping |

## 一鍵健康度驗證

```bash
# 安全預設：省略 --root → 暫存資料根（結束後清理），不碰正式 data/
uv run stock-validate
uv run stock-validate --json out.json  # 另存 JSON 摘要
uv run stock-validate --md out.md      # 另存 Markdown 摘要
uv run stock-validate --shioaji        # 額外嘗試 Shioaji 登入/contract/snapshot (需憑證)
uv run stock-validate --mis-seconds 30 # MIS 即時 tick 連續輪詢 30 秒
uv run stock-validate --cloud          # 對 Google Sheets 做 live ping

# 明確 --root：該路徑會傳給收集器，可能寫入 cache / raw / provenance
# （僅在你有意對該樹落地資料時使用；不要誤當成「只讀」）
uv run stock-validate --root C:\path\to\project
```

### `--root` 語意（與實作對齊）

| 呼叫方式 | 資料 root | 副作用 |
|----------|-----------|--------|
| **省略 `--root`** | `tempfile` 暫存目錄，檢查結束後刪除 | 不寫正式 `data/`；設定（`.env` 等）仍讀 **目前工作目錄** |
| **`--root PATH`** | 明確傳入的 `PATH` | 收集器可寫入該 root 下的 **cache / raw / provenance**；設定也讀該 root |

安全／近似只讀驗證請**省略 `--root`**（或指向用完即丟的目錄）。對正式專案樹加 `--root` 不是 read-only。

其他特性：
- **不下單**；雲端 live ping 僅在加 `--cloud` 時打到遠端。
- **不洩漏金鑰**：僅顯示憑證「是否存在 (present=true/false)」，絕不印出金鑰內容。
- **三層輸出**：每項回報 `layer / ok / rows / sample_date / error / note`。
- **誠實標記**：MOPS 安全性阻擋、Shioaji 模擬 0 筆、ETF 新掛牌無持股、MIS 盤後殘留列等，皆以
  `error` / `note` 明確標記，不會被當成「即時資料可用」。
- 結束碼：有「真正失敗 (非警告)」回傳非 0，方便接 CI。
