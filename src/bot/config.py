from __future__ import annotations

import datetime
import ipaddress
from typing import Annotated, Dict, List, Literal, Optional, Tuple
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# 觀察快照（watch_snapshot）一次全市場掃描要 75～90 秒；間隔設成 1～2 分鐘會變成幾乎不間斷地掃。
# SCHEDULER_WATCH_SNAPSHOT_INTERVAL_MIN 大於 0 但小於這個值時，排程器一律用這個值。
WATCH_SNAPSHOT_MIN_INTERVAL_MIN = 5


def effective_watch_snapshot_interval_min(configured: int) -> int:
    """觀察快照實際使用的間隔（分鐘）：<=0 停用（回 0），其餘最少 WATCH_SNAPSHOT_MIN_INTERVAL_MIN。"""
    try:
        value = int(configured)
    except (TypeError, ValueError):
        return 0
    return 0 if value <= 0 else max(value, WATCH_SNAPSHOT_MIN_INTERVAL_MIN)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- 執行模式 ---
    run_mode: Literal["trade", "watch", "report"] = "watch"
    # 當沖實單已封存；trade 需 DAY_TRADING_UNFREEZE=true
    day_trading_archived: bool = True
    day_trading_unfreeze: bool = False
    broker_backend: Literal["shioaji"] = "shioaji"
    market_source: Literal["shioaji", "twse_public", ""] = ""
    report_poll_seconds: int = 5
    report_output_dir: str = "data/reports"

    # --- Shioaji 登入 ---
    api_key: str = ""
    secret_key: str = ""

    # --- 電子憑證 ---
    ca_path: str = ""
    ca_password: str = ""
    person_id: str = ""

    # --- 模擬模式 ---
    simulation: bool = True

    # --- 監控股票 (逗號分隔, e.g. "2330,0050,2881") ---
    symbols: Annotated[List[str], NoDecode] = []

    @field_validator("symbols", mode="before")
    @classmethod
    def _parse_symbols(cls, v: object) -> List[str]:
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        return list(v)  # type: ignore[arg-type]

    # --- 監控池四源合併 (watch_symbol_pool) ---
    symbols_auto_merge: bool = True
    symbols_merge_top_n: int = 10          # 每個來源最多取幾檔
    symbols_merge_max_total: int = 24      # 合併後監控上限
    symbols_merge_refresh_min: int = 10    # 盤中刷新間隔 (分鐘)
    symbols_merge_budget_filter: bool = True  # 依 DAILY_FUND_BUDGET 過濾買不起的標的

    # --- 策略時間 ---
    enter_cutoff_time: datetime.time = datetime.time(9, 30)
    exit_time: datetime.time = datetime.time(13, 15)
    # 午盤獲利平倉窗口起點；設定後 [起點, exit_time) 內淨利 > 0 即賣出（不等移動停利 2%）
    profit_exit_start_time: Optional[datetime.time] = None

    @field_validator(
        "enter_cutoff_time",
        "exit_time",
        "profit_exit_start_time",
        "scheduler_intraday_time",
        "scheduler_intraday_end_time",
        "scheduler_nextday_draft_time",
        "scheduler_nextday_draft_end_time",
        "scheduler_nextday_update_time",
        "scheduler_nextday_update_end_time",
        "scheduler_overnight_brief_time",
        "scheduler_overnight_brief_end_time",
        "scheduler_overnight_brief_update_time",
        "scheduler_overnight_brief_update_end_time",
        "scheduler_finmind_crosscheck_time",
        "notify_daily_report_time",
        "scheduler_finmind_crosscheck_end_time",
        "claude_api_batch_deadline",
        mode="before",
    )
    @classmethod
    def _parse_time(cls, v: object) -> Optional[datetime.time]:
        if v in (None, ""):
            return None
        if isinstance(v, datetime.time):
            return v
        if isinstance(v, str):
            parts = v.split(":")
            return datetime.time(int(parts[0]), int(parts[1]))
        raise ValueError(f"Cannot parse time from {v!r}")

    # --- 停損停利 (百分比) ---
    stop_loss_pct: float = -3.0
    take_profit_pct: float = 6.0
    trailing_stop_pct: float = 2.0  # 從最高點回撤此百分比則觸發停利
    sell_profit_targets: Annotated[Dict[str, float], NoDecode] = Field(default_factory=dict)
    # 例: SELL_PROFIT_TARGETS=2330:8,0050:5.5
    # 有設定的股票，AI 部位只有在報酬率達到該門檻後才允許自動賣出。

    @field_validator("sell_profit_targets", mode="before")
    @classmethod
    def _parse_sell_profit_targets(cls, v: object) -> Dict[str, float]:
        if v in (None, ""):
            return {}
        if isinstance(v, dict):
            return {str(k).strip(): float(val) for k, val in v.items() if str(k).strip()}
        if isinstance(v, str):
            out: Dict[str, float] = {}
            for raw_item in v.replace(";", ",").split(","):
                item = raw_item.strip()
                if not item:
                    continue
                if ":" in item:
                    symbol, pct = item.split(":", 1)
                elif "=" in item:
                    symbol, pct = item.split("=", 1)
                else:
                    raise ValueError(
                        "SELL_PROFIT_TARGETS must use SYMBOL:PCT pairs, "
                        f"got {item!r}"
                    )
                symbol = symbol.strip()
                if not symbol:
                    raise ValueError("SELL_PROFIT_TARGETS contains an empty symbol")
                out[symbol] = float(pct.strip())
            return out
        raise ValueError(f"Cannot parse sell_profit_targets from {v!r}")

    # --- 資金控管 (基本) ---
    max_fund: int = 500_000              # 總可用資金上限 (TWD)
    daily_fund_budget: int = 0           # 每日持股預算 (0=沿用 max_fund)，例 10000
    max_lot_per_symbol: int = 2          # 單檔最大持有張數

    # --- 資金控管 (進階風控) ---
    per_order_max_cost_twd: int = 0      # 單筆委託金額上限 (0=不限)，例 100000
    max_open_positions: int = 0          # 同時最多 N 檔在倉 (0=不限)
    daily_max_orders: int = 0            # 當日進場單數上限 (0=不限)
    per_symbol_daily_max_orders: int = 0 # 單檔當日進場上限 (0=不限)
    reentry_cooldown_seconds: int = 0    # 平倉後同檔冷卻秒數 (0=立即可再進)
    allow_same_day_reentry: bool = True  # 同檔當日多次進出（回落買回）
    rebuy_target_net_pct: float = 2.0    # 回落買回目標淨利 %（含手續費+稅）

    # --- 帳戶餘額檢查 (trade 模式進場前) ---
    check_account_balance: bool = True   # 下單前讀 account_balance；讀不到則拒絕進場

    # --- 交易成本 (當沖淨利計算) ---
    broker_fee_discount: float = 0.28    # 手續費折扣倍率，例 0.28 = 28 折
    broker_min_fee: float = 1.0          # 最低手續費（元）
    day_trade_tax_rate: float = 0.0015   # 當沖證交稅率 0.15%

    # --- 進場條件 (configurable 策略) ---
    min_pct_chg_on_entry: float = 1.0    # 全域最低進場漲幅 %
    # 例: BUY_ENTRY_TARGETS=2330:1:5,0050:0.5:3
    buy_entry_targets: Annotated[Dict[str, Tuple[float, float]], NoDecode] = Field(
        default_factory=dict,
    )
    max_pct_chg_on_entry: float = 0.0    # 漲幅超過 N% 不進場 (0=不限)
    min_price: float = 0.0               # 最低股價 (0=不限)，避免低價股
    max_price: float = 0.0               # 最高股價 (0=不限)，避免超高價股
    blacklist_symbols: Annotated[List[str], NoDecode] = []   # 強制不交易的代號
    # 手動長期持股：永不自動監控/交易（併入風控黑名單）
    manual_hold_symbols: Annotated[List[str], NoDecode] = []

    # --- 損失熔斷 ---
    daily_max_loss_twd: int = 0          # 當日實現虧損絕對值上限 (0=不限)
    daily_max_loss_pct: float = 0.0      # 當日虧損占 effective_fund_cap 百分比 (0=不限)
    # 兩者擇較嚴者；觸發後 RiskGuard 會自動拉起 kill switch

    @field_validator("buy_entry_targets", mode="before")
    @classmethod
    def _parse_buy_entry_targets(cls, v: object) -> Dict[str, Tuple[float, float]]:
        if v in (None, ""):
            return {}
        if isinstance(v, dict):
            out: Dict[str, Tuple[float, float]] = {}
            for sym, val in v.items():
                symbol = str(sym).strip()
                if not symbol:
                    continue
                if isinstance(val, (list, tuple)) and len(val) >= 2:
                    out[symbol] = (float(val[0]), float(val[1]))
                else:
                    raise ValueError(
                        f"BUY_ENTRY_TARGETS[{symbol!r}] must be (min_pct, max_pct)"
                    )
            return out
        if isinstance(v, str):
            parsed: Dict[str, Tuple[float, float]] = {}
            for raw_item in v.replace(";", ",").split(","):
                item = raw_item.strip()
                if not item:
                    continue
                parts = item.split(":")
                if len(parts) != 3:
                    raise ValueError(
                        "BUY_ENTRY_TARGETS must use SYMBOL:MIN_PCT:MAX_PCT triples, "
                        f"got {item!r}"
                    )
                symbol, min_pct, max_pct = (p.strip() for p in parts)
                if not symbol:
                    raise ValueError("BUY_ENTRY_TARGETS contains an empty symbol")
                parsed[symbol] = (float(min_pct), float(max_pct))
            return parsed
        raise ValueError(f"Cannot parse buy_entry_targets from {v!r}")

    @field_validator("blacklist_symbols", mode="before")
    @classmethod
    def _parse_blacklist(cls, v: object) -> List[str]:
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        return list(v)  # type: ignore[arg-type]

    @field_validator("manual_hold_symbols", mode="before")
    @classmethod
    def _parse_manual_hold(cls, v: object) -> List[str]:
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        return list(v)  # type: ignore[arg-type]

    # --- 零股 (小額資金) ---
    use_odd_lot: bool = False
    odd_lot_max_shares: int = 999

    # --- LLM 進出場閘門 ---
    llm_gate_enabled: bool = False
    llm_min_sentiment_score: float = 0.2
    llm_min_day_trade_score: float = 62.0
    llm_exit_on_negative: bool = False
    llm_refresh_on_entry: bool = False
    llm_sell_gate_enabled: bool = False
    llm_sell_gate_bypass_stop_loss: bool = True
    llm_sell_gate_bypass_close: bool = True
    llm_sell_gate_bypass_afternoon: bool = True
    llm_refresh_on_exit: bool = True
    llm_sell_min_confidence: float = 0.5
    # ETF 跟單策略預設不經 LLM 進場閘（共識訊號為主）；true 時與 configurable 對齊
    etf_follow_llm_gate: bool = False
    # 盤中定時 + 成交事件觸發：刷新 auto_llm 並產出 intraday_live_review
    llm_intraday_review_enabled: bool = False
    llm_intraday_review_interval_min: int = 60
    # 無持倉時縮短檢討間隔（分鐘）；有持倉時沿用 llm_intraday_review_interval_min
    llm_intraday_review_interval_flat_min: int = 10

    # --- Telegram 通知 (留空則不啟用) ---
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # --- Discord bot（token 加上至少一個目的地才啟用；見 bot/discord_notify.py）---
    discord_bot_token: str = ""
    discord_user_id: str = ""      # 私訊對象的使用者 ID，可用逗號分隔填多個
    discord_channel_ids: str = ""  # 伺服器頻道 ID，可用逗號分隔填多個；頻道裡的人都看得到（只收美股隔夜重點）
    # 模擬盤交易事件另外送的頻道（可多個；留空＝只私訊擁有者）。只在 SIMULATION=true 時使用
    discord_trade_channel_ids: str = ""
    # 依工作類別加送的頻道（各自可多個、用逗號分隔；留空＝那一類只私訊擁有者）。見 bot/discord_notify.py 的 CATEGORIES
    discord_channel_intraday: str = ""    # 盤中提醒：模擬盤交易事件（只在 SIMULATION=true；券商實際庫存的盯盤提醒不送頻道）
    discord_channel_collection: str = ""  # 資料抓取：每日資料收集的結果
    discord_channel_analysis: str = ""    # 資料分析：每日研究摘要（完成檔數、沿用檔數、模型用量）
    discord_channel_system: str = ""      # 系統狀態：系統異常、看門狗
    discord_channel_dev: str = ""         # 開發紀錄：開發與測試結果（python -m bot.discord_notify --category dev）
    # Discord 聊天室互動（bot.discord_chat）：AI 提問會用到付費模型，預設只有擁有者（DISCORD_USER_ID 第一個人）能用
    discord_ask_user_ids: str = ""        # 另外開放提問的使用者 ID，可用逗號分隔填多個
    discord_ask_daily_limit: int = Field(default=0, ge=0)  # 全部人合計每天最多幾次；0＝不限
    # 提問用的 Claude 模型（只在 LLM_PROVIDER=claude 時有效；空白＝用 CLAUDE_API_MODEL）
    discord_ask_claude_model: str = "claude-haiku-5-5"
    # --- 本機通知（Windows 桌面通知，不經外部服務；見 bot/local_notify.py）---
    local_notify_enabled: bool = True

    # --- 微笑曲線策略 (stock-smile-backtest / 規劃中 live) ---
    smile_buy_tiers: str = "1:1,3:2,5:3,8:4"
    smile_base_lot: int = 1
    smile_regular_tax_rate: float = 0.003  # 一般證交稅（非當沖）
    smile_order_timeout_seconds: int = 120  # 未成交限價單逾時取消秒數；0 停用

    @field_validator("smile_order_timeout_seconds")
    @classmethod
    def _validate_smile_order_timeout(cls, v: int) -> int:
        if v < 0:
            raise ValueError("smile_order_timeout_seconds must be >= 0")
        return v

    smile_max_unrealized_loss_pct: float = 20.0  # 全部持倉浮虧 >= 此 % 資金上限即停買並拉 Kill Switch；0 停用
    smile_max_bottom_dca_days: int = 20  # 每輪跌破最深階後每日加碼最多天數；0 不限

    smile_trailing_reference: bool = True  # 空手時標準價跟著新高上移；手動固定標準價的代號不跟
    smile_symbol_stop_loss_pct: float = 25.0  # 單檔部位淨損 >= 持倉成本此 % 即全賣並停用該檔（人工重啟）；0 停用
    smile_max_symbol_fund_pct: float = 0.0  # 單檔持倉成本上限占資金上限 %；0 不限（仍受 MAX_LOT_PER_SYMBOL）
    smile_take_profit_pct: float = 0.0  # 整個部位淨利 >= 持倉成本此 % 即全賣；0＝回到標準價且有淨利才賣
    smile_max_hold_days: int = 0  # 自該輪第一批成交日起算的日曆天數，到期全賣（不論賺賠）；0 停用
    smile_reentry_cooldown_days: int = 0  # 到期認賠出場後，這麼多日曆天內該檔不買；0 停用
    smile_bottom_dca_enabled: bool = True  # 跌破最深階後是否每日加碼
    smile_min_first_tier_pct: float = 0.0  # 階梯第一階跌幅下限 %，小於此值即拒絕啟動；0 不檢查
    smile_initial_fund: int = 0  # 複利的起始資金；權益＝起始資金＋累計已實現損益，資金上限取 min(MAX_FUND, 權益)；0 停用
    smile_unit_equity_pct: float = 0.0  # 每階金額＝權益 × 此 % × 該階倍數；0＝沿用 SMILE_BASE_LOT（需搭配 SMILE_INITIAL_FUND）

    # 時事＋即時股價（只在盤中生效；門檻暫定，未經驗證）
    smile_mood_sell_enabled: bool = False  # 持倉淨利為正且市場悲觀時，整個部位提早獲利了結；絕不因此認賠
    smile_mood_min_profit_pct: float = 0.0  # 情緒賣出時整個部位淨利須 >= 持倉成本此 %；0＝淨利 > 0 即可
    smile_news_block_enabled: bool = False  # 個股近期有公司層級壞消息時不買進（只擋買，不觸發賣出）
    smile_news_window_hours: int = 24  # 只看這麼多小時內的新聞
    smile_news_max_age_minutes: int = 90  # 新聞存檔超過這麼多分鐘沒更新就視為無法判斷
    smile_mood_news_min_negative: int = 10  # 新聞悲觀：含悲觀詞的標題至少幾則
    smile_mood_news_score: float = 0.3  # 新聞悲觀：(悲觀−樂觀)/(悲觀+樂觀) 至少多少
    smile_mood_market_drop_pct: float = 1.5  # 股價悲觀：市場即時跌幅達此 %
    smile_mood_require: Literal["both", "any", "news", "price"] = "both"  # 新聞與股價的判定組合

    @field_validator("smile_max_unrealized_loss_pct", "smile_max_bottom_dca_days",
                     "smile_symbol_stop_loss_pct", "smile_max_symbol_fund_pct",
                     "smile_take_profit_pct", "smile_max_hold_days",
                     "smile_reentry_cooldown_days", "smile_min_first_tier_pct",
                     "smile_initial_fund", "smile_unit_equity_pct",
                     "smile_mood_min_profit_pct", "smile_news_window_hours",
                     "smile_news_max_age_minutes", "smile_mood_news_min_negative",
                     "smile_mood_news_score", "smile_mood_market_drop_pct")
    @classmethod
    def _validate_smile_guards(cls, v):
        if v < 0:
            raise ValueError("smile guard settings must be >= 0")
        return v

    smile_reference_prices: Annotated[Dict[str, float], NoDecode] = Field(
        default_factory=dict,
    )

    @field_validator("smile_reference_prices", mode="before")
    @classmethod
    def _parse_smile_reference_prices(cls, v: object) -> Dict[str, float]:
        if v in (None, ""):
            return {}
        if isinstance(v, dict):
            return {str(k).strip(): float(val) for k, val in v.items() if str(k).strip()}
        if isinstance(v, str):
            parsed: Dict[str, float] = {}
            for raw_item in v.replace(";", ",").split(","):
                item = raw_item.strip()
                if not item:
                    continue
                parts = item.split(":")
                if len(parts) != 2:
                    raise ValueError(
                        "SMILE_REFERENCE_PRICES must use SYMBOL:PRICE pairs, "
                        f"got {item!r}",
                    )
                sym, px = (p.strip() for p in parts)
                if not sym:
                    raise ValueError("SMILE_REFERENCE_PRICES contains an empty symbol")
                parsed[sym] = float(px)
            return parsed
        raise ValueError(f"Cannot parse smile_reference_prices from {v!r}")

    # --- 策略類型 ---
    strategy_type: Literal["etf_follow", "configurable", "smile_curve"] = "configurable"

    @field_validator("strategy_type", mode="before")
    @classmethod
    def _normalize_strategy_type(cls, v: object) -> object:
        if isinstance(v, str) and v.strip().lower() == "default":
            return "configurable"
        return v

    # --- 主動 ETF 跟單參數 ---
    etf_min_consensus_new: int = 2
    etf_min_consensus_add: int = 3
    etf_max_pct_chg_on_entry: float = 4.0

    # --- LLM provider ---
    llm_provider: Literal["gemini", "codex_app_server", "gemini_gateway", "claude"] = "gemini"
    codex_app_server_url: str = "ws://127.0.0.1:4500"
    codex_app_server_model: str = "gpt-6-sol"
    codex_app_server_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] = "max"
    codex_app_server_timeout_seconds: int = Field(default=900, ge=1, le=3600)

    # --- Gemini 網頁閘道（NAS 上的 gemini-browser-gateway；見 bot/gemini_gateway.py）---
    gemini_gateway_url: str = ""
    gemini_gateway_token: str = ""
    gemini_gateway_model: str = ""  # 空白＝閘道為這個使用者設定的預設模型
    gemini_gateway_timeout_seconds: int = Field(default=600, ge=1, le=3600)
    gemini_gateway_attach_threshold_chars: int = Field(default=90000, ge=1000, le=100000)

    # --- Claude API（Anthropic 官方 SDK，計費；見 bot/claude_client.py）---
    anthropic_api_key: str = ""
    claude_api_model: str = "claude-opus-5-5"
    claude_api_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    claude_api_max_tokens: int = Field(default=64000, ge=256, le=128000)
    claude_api_timeout_seconds: int = Field(default=900, ge=1, le=3600)
    # 主模型因安全分類拒答時，由 API 在同一次呼叫內改用後援模型
    claude_api_refusal_fallback: bool = True
    # 每日研究的第一輪改用 Message Batches API（半價，最長可能要等 24 小時；見 bot/claude_batch.py）。
    # 只在 LLM_PROVIDER=claude 時有效；拒收、失敗與拒答的重送仍走同步呼叫。
    claude_api_batch: bool = False
    # 批次還沒結束時，排程器隔多久再來查一次
    claude_api_batch_poll_seconds: int = Field(default=600, ge=60, le=3600)
    # 台北時間；這個時間之後不再送出新的批次，已送出而還沒結束的批次會被取消、剩下的改走同步
    claude_api_batch_deadline: datetime.time = datetime.time(7, 30)
    # 每日研究：某一檔的財務資料和前一份報告相比沒有實質改變（只變了出表日期、每日估值、來源檔識別碼）時，
    # 沿用前一份報告、不送模型；這是那份報告最多可以沿用幾天（從模型產生它的那天起算），0＝停用。
    # 見 bot/verified_research_batch.py 的 carry_forward。
    research_reuse_unchanged_days: int = Field(default=90, ge=0, le=366)
    # 研究（verified_research_batch）第一次送出用的 Claude 模型；同一檔當天因為模型輸出不合格
    # （驗證拒收、拒答、截斷）被擋過之後的重送改用 CLAUDE_API_MODEL。空白＝不分級，全部用 CLAUDE_API_MODEL。只在 LLM_PROVIDER=claude 時有效。
    research_claude_model: str = "claude-haiku-5-5"
    # 研究專用模型的 effort（low／medium／high／xhigh／max）；空白＝沿用 CLAUDE_API_EFFORT。
    # 不認得的值會印警告並沿用 CLAUDE_API_EFFORT（不讓整個設定驗證失敗）。
    research_claude_effort: str = ""

    # --- 模型用量換算金額（美元／每百萬 token；空白＝不估算。只套用在 Claude 的呼叫；見 bot/llm_log.py）---
    # 不給預設值：價格依模型而異、會變動，要自己到供應商的定價頁查。
    llm_price_input_per_mtok: Optional[float] = Field(default=None, ge=0)
    llm_price_output_per_mtok: Optional[float] = Field(default=None, ge=0)
    llm_price_cache_write_per_mtok: Optional[float] = Field(default=None, ge=0)
    llm_price_cache_read_per_mtok: Optional[float] = Field(default=None, ge=0)
    # 各模型自己的價格：模型=輸入/輸出[/快取寫入[/快取讀取]]，逗號隔開；沒列到的模型用上面四個。
    # 例：claude-haiku-5-5=0.1/0.5,claude-opus-5-5=4/20。研究分級後兩個模型單價差四十倍，只有一組價格會估錯。
    llm_price_by_model: str = ""
    # 當天 Claude 呼叫的估計金額達到這個數字就提醒（每日摘要、研究通知、系統異常通知）；空白或 0＝不提醒。
    llm_daily_cost_alert_usd: Optional[float] = Field(default=None, ge=0)

    @field_validator("llm_price_input_per_mtok", "llm_price_output_per_mtok",
                     "llm_price_cache_write_per_mtok", "llm_price_cache_read_per_mtok",
                     "llm_daily_cost_alert_usd", mode="before")
    @classmethod
    def _blank_price_is_unset(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @property
    def llm_enabled(self) -> bool:
        if self.llm_provider == "claude":
            return bool(self.anthropic_api_key.strip() and self.claude_api_model.strip())
        if self.llm_provider == "gemini_gateway":
            parsed = urlparse(self.gemini_gateway_url.strip())
            return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                    and bool(self.gemini_gateway_token.strip()))
        if self.llm_provider == "codex_app_server":
            parsed = urlparse(self.codex_app_server_url.strip())
            if parsed.scheme != "ws" or not parsed.hostname:
                return False
            try:
                port = parsed.port
            except ValueError:
                return False
            if port is None:
                return False
            try:
                loopback = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                loopback = parsed.hostname.lower() == "localhost"
            return bool(loopback and self.codex_app_server_model.strip())
        return bool(self.gemini_api_key.strip())

    # --- Gemini LLM ---
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    # 允許 auto_llm 在無 research_ticker prompt 時退回 analyze_presentation
    auto_llm_allow_legacy: bool = False

    # --- 記憶管理 ---
    # Dashboard 未設定 token 時維持唯讀；實際管理操作仍需明確驗證。
    memory_admin_token: str = ""

    # --- 免費資料來源金鑰（空字串 = 該來源略過；見 docs/free-data-sources-plan.md）---
    finnhub_api_key: str = ""
    fugle_api_key: str = ""
    finmind_token: str = ""
    fmp_api_key: str = ""
    massive_api_key: str = ""
    marketaux_api_token: str = ""
    alphavantage_api_key: str = ""
    # FinMind 交叉核對每次最多送幾次請求（每檔 2 次；免費 600／小時）、每檔多久重查一次
    finmind_crosscheck_max_requests: int = 300
    finmind_crosscheck_recheck_days: int = 7

    # Dashboard 單次背景任務期限，逾時終止工作程序，不自動重試。
    dashboard_task_timeout_seconds: int = Field(default=3600, ge=1)

    # --- 自動化研究管線 ---
    pipeline_chip_lookback_days: int = 5
    pipeline_min_consensus: int = 2
    pipeline_fetch_etf: bool = True
    pipeline_fetch_chips: bool = True
    pipeline_generate_brief: bool = True
    pipeline_fetch_macro: bool = True
    pipeline_generate_us_brief: bool = True

    # --- 背景排程器 (stock-scheduler) ---
    # 讓資料更新與盤中監測「持續自動執行」，不需開著儀表板。
    scheduler_enabled: bool = True
    scheduler_tick_seconds: int = 30          # 主迴圈每隔幾秒檢查一次有無到期任務
    scheduler_job_timeout_seconds: int = Field(default=3600, ge=1)
    # 輕量行情/總經刷新 (不打 LLM，成本低)；<=0 停用
    scheduler_macro_interval_min: int = 30
    scheduler_fundamentals_interval_min: int = 360
    scheduler_fundamentals_args: str = "--limit 3 --stale-days 30 --delay-seconds 30"
    # 完整研究管線 (ETF/籌碼/基本面/法說 + LLM 簡報)；<=0 停用
    scheduler_daily_all_enabled: bool = False
    scheduler_daily_all_interval_min: int = Field(default=30, ge=5)
    scheduler_research_interval_min: int = 240
    # 只管 research（含 daily_all）這個工作；完整一輪（四百多檔、五十幾批，每批兩分鐘以上，加上收集）超過兩小時。
    scheduler_research_timeout_seconds: int = Field(default=14400, ge=1)
    scheduler_failure_retry_seconds: int = Field(default=300, ge=1)
    scheduler_failure_max_retries: int = Field(default=2, ge=0, le=5)
    # 每次排程最多對多少個過期/缺少快取的個股做完整 LLM 研究；<=0 不設上限。
    scheduler_research_max_tickers: int = 12
    # 公司基本資料 (名稱/產業/上市日) 補齊；靜態資料，預設一天一次；<=0 停用
    scheduler_company_interval_min: int = 1440
    # 傳給 stock-auto-research 的額外參數 (例如 "--no-brief" 省 LLM 成本)
    scheduler_research_args: str = ""
    # One-shot LLM report jobs. Kept off by default to avoid surprise token usage.
    scheduler_intraday_enabled: bool = False
    scheduler_intraday_time: datetime.time = datetime.time(8, 30)
    scheduler_intraday_end_time: datetime.time = datetime.time(14, 30)
    scheduler_nextday_draft_enabled: bool = False
    scheduler_nextday_draft_time: datetime.time = datetime.time(14, 0)
    scheduler_nextday_draft_end_time: datetime.time = datetime.time(18, 0)
    scheduler_nextday_update_enabled: bool = False
    scheduler_nextday_update_time: datetime.time = datetime.time(2, 0)
    scheduler_nextday_update_end_time: datetime.time = datetime.time(6, 0)
    # 美股隔夜重點：08:00 第一次、08:50 更新（整理行情與新聞候選，並產生模型摘要；見 bot/overnight_brief.py）
    scheduler_overnight_brief_enabled: bool = True
    scheduler_overnight_brief_time: datetime.time = datetime.time(8, 0)
    scheduler_overnight_brief_end_time: datetime.time = datetime.time(8, 49)
    scheduler_overnight_brief_update_time: datetime.time = datetime.time(8, 50)
    scheduler_overnight_brief_update_end_time: datetime.time = datetime.time(10, 0)
    # FinMind 交叉核對（月營收、損益表 vs. 資料庫）：平日晚上一次，等官方與 FinMind 都更新完；
    # 沒有 FINMIND_TOKEN 時程式自己略過。分批上限見 finmind_crosscheck_max_requests。
    scheduler_finmind_crosscheck_enabled: bool = True
    scheduler_finmind_crosscheck_time: datetime.time = datetime.time(21, 0)
    scheduler_finmind_crosscheck_end_time: datetime.time = datetime.time(23, 30)
    # Massive 美股新聞：在 08:00 與 08:50 隔夜重點之前各收集一次（沒有 MASSIVE_API_KEY 就不排）。
    # 時間用 pydantic 內建解析（"07:50" 可）；每次最多 3 次請求，免費方案每分鐘 5 次。
    scheduler_massive_enabled: bool = True
    scheduler_massive_time: datetime.time = datetime.time(7, 50)
    scheduler_massive_end_time: datetime.time = datetime.time(7, 59)
    scheduler_massive_update_time: datetime.time = datetime.time(8, 40)
    scheduler_massive_update_end_time: datetime.time = datetime.time(8, 49)
    # Marketaux 個股隔夜情緒：在 08:00 隔夜重點之前收集（沒有 MARKETAUX_API_TOKEN 就不排）。
    # 時間用 pydantic 內建解析（"07:40" 可）；每天最多 8 次請求（4 檔 × 2 頁），額度上限 100。
    scheduler_marketaux_enabled: bool = True
    scheduler_marketaux_time: datetime.time = datetime.time(7, 40)
    scheduler_marketaux_end_time: datetime.time = datetime.time(7, 59)
    # True=資料刷新只在台股交易時段 (含盤前盤後緩衝) 與平日執行
    scheduler_market_hours_only: bool = True
    scheduler_run_on_start: bool = True       # 啟動時先立刻跑一輪
    # 盤中自動托管 stock-bot 監測子行程 (開盤啟動、收盤停止)
    scheduler_supervise_monitor: bool = False
    scheduler_monitor_mode: Literal["watch", "report", "trade"] = "watch"
    # 只看不買：約 10 元熱度 + 熱門個股期貨快照 (分鐘)；<=0 停用。
    # 大於 0 時排程器最少用 WATCH_SNAPSHOT_MIN_INTERVAL_MIN 分鐘（見 effective_watch_snapshot_interval_min）。
    scheduler_watch_snapshot_interval_min: int = 0
    # 實際持股的微笑盯盤（只提醒、不下單）；名單在 config/smile_watch.json，檔案不存在就不排
    scheduler_smile_watch_enabled: bool = True
    # 永豐串流行情（只訂閱行情與存 tick、不下單）；設定在 config/quote_stream.json，檔案不存在就不排
    scheduler_quote_stream_enabled: bool = True
    # Discord 聊天室互動（斜線指令、@機器人、私訊；bot.discord_chat）；沒有 DISCORD_BOT_TOKEN 就不排
    scheduler_discord_chat_enabled: bool = True
    # 當沖模擬盤（#105，只在內部記帳、不送委託）；讀串流寫的 tick 存檔。預設關閉，
    # 另外要有 config/daytrade_paper.json 才排
    scheduler_daytrade_paper_enabled: bool = False
    # 微笑情緒分數每日紀錄（只記錄，不影響交易；情緒賣出本身仍由 SMILE_MOOD_SELL_ENABLED 控制）。
    # 平日兩個時段：開盤後新聞與 0050 漲跌已有樣本，以及收盤前（13:25 前報價仍是盤中）。
    scheduler_smile_mood_log_enabled: bool = True
    scheduler_smile_mood_log_time: datetime.time = datetime.time(9, 30)
    scheduler_smile_mood_log_end_time: datetime.time = datetime.time(10, 0)
    scheduler_smile_mood_log_update_time: datetime.time = datetime.time(13, 0)
    scheduler_smile_mood_log_update_end_time: datetime.time = datetime.time(13, 25)
    # 全市場重大訊息（#133，bot.material_news；只收資料、不下單）。兩個工作：
    # material_news：平日 08:30–13:35 每隔這麼多分鐘抓一次 MOPS 即時重大訊息頁（一次請求）；<=0 兩個工作都停用。
    #   預設 5 分鐘：公告後幾分鐘內才會出現在即時頁，抓得更密拿不到更新的資料，
    #   而 MOPS 對密集請求會回安全性阻擋頁；5 分鐘一天約 60 次請求。
    # material_news_full：每天（含假日）每隔這麼多分鐘跑一次完整收集：即時頁＋上市、上櫃 OpenAPI
    #   （隔天才出前一天的公告，今天這一版收過就跳過）＋最近 7 天還沒補過的日期；<=0 停用。
    #   預設 60 分鐘：公告高峰在收盤後 17:30–22:00，即時頁只列當天，每小時一次才不會漏掉深夜的公告。
    scheduler_material_news_interval_min: int = 5
    scheduler_material_news_full_interval_min: int = 60
    # 系統異常主動通知（bot.health_notify）：工作失敗或資料落後時送到 Telegram／Discord。
    # 間隔 <=0 停用；1～4 分鐘當成 5 分鐘。
    scheduler_health_notify_enabled: bool = True
    scheduler_health_notify_interval_min: int = 15
    # 每日工作總表（bot.notify_audit）：每天這個時間之後送一則到 Discord 系統狀態頻道，由上面的檢查順便送。
    # 預設 21:30：晚間的指數（18:00 起）與 FinMind 核對（21:00 起）這時通常都跑完了。
    notify_daily_report_time: datetime.time = datetime.time(21, 30)
    # log/ 底下超過這麼多天沒修改的檔案由 bot.log_cleanup 每天刪除一次；<=0 不清理。
    # 不含 log/llm_calls/（完整的模型呼叫紀錄）。
    # 刪除既有檔案要使用者自己開。
    log_retention_days: int = 0
    # 加權指數日資料與可現股當沖名單（#140，bot.market_reference；只收資料、不下單）：平日收盤後跑一次。
    # 沒收齊時結束碼是 1，時段內每 5 分鐘重試；錯過的日子由下一次執行往回補 7 天。
    scheduler_market_reference_enabled: bool = True
    scheduler_market_reference_time: datetime.time = datetime.time(18, 0)
    scheduler_market_reference_end_time: datetime.time = datetime.time(23, 0)

    # --- 本地股票資料庫 (SQLite) ---
    # 留空 = 預設 data/stock.db；可指向同步資料夾，例如:
    #   STOCK_DB_PATH=G:/My Drive/stock-shared/stock.db
    stock_db_path: str = ""

    # --- 雲端同步 (Google Sheets，多機共用使用者資料用) ---
    # Sheets URL 中 /d/ 後面那串隨機 ID；留空則停用雲端同步。
    google_sheet_id: str = ""
    # Service Account JSON 檔案路徑 (推薦) 或 JSON 字串。
    # 取得方式請見 docs/cloud_sync_setup.md
    google_sa_json_path: str = ""
    # Optional Google Drive Desktop / shared cloud folder used to mirror
    # fetched JSON/CSV/PDF cache files across machines.
    google_cache_dir: str = ""
    # Google Sheets 自動同步間隔 (分鐘)；<=0 停用；由 stock-scheduler 呼叫 stock-cloud-sync
    scheduler_cloud_sync_interval_min: int = 0
    # 慢速補齊歷史日 K (TWSE/yfinance 月別)；<=0 停用；由 stock-scheduler 呼叫 stock-history-fetch
    scheduler_history_fetch_interval_min: int = 60
    # 每批 60 項、間隔 5 秒（約 6 分鐘）。為什麼：2026-11-17 擴充名單併入後佇列有 261 檔 × 83 月，
    # 原本每批 5 項、每天 10 批要一年以上；60 項約 36 天補完，請求速率不變（仍是每 5 秒一次）。
    scheduler_history_fetch_args: str = "--once --batch-size 60 --delay 5"
    # 僅在收盤後時段執行（台股 13:30 收盤，預設 14:00~23:00 每小時一批）
    scheduler_history_fetch_time: datetime.time = datetime.time(14, 0)
    scheduler_history_fetch_end_time: datetime.time = datetime.time(23, 0)

    # FMP 美股財報（docs/free-sources/fmp.md）：排程每隔幾分鐘檢查一次，收集程式自己依
    # fetched_at 判斷本週是否已抓過，已抓過就零請求結束，所以一週實際只抓一輪（14 檔 84 次）。
    scheduler_fmp_enabled: bool = True
    scheduler_fmp_interval_min: int = Field(default=360, ge=30)

    # --- 事件鏈 (Pub/Sub 下游自動觸發) ---
    # true：QuantDataFetchCompleted 後自動跑微笑曲線選股
    event_chain_smile_screen: bool = False

    @field_validator("report_poll_seconds")
    @classmethod
    def _validate_report_poll_seconds(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("report_poll_seconds must be greater than 0")
        return v

    @model_validator(mode="after")
    def _resolve_market_source(self) -> Settings:
        if not self.market_source:
            self.market_source = (  # type: ignore[assignment]
                "twse_public" if self.run_mode == "report" else "shioaji"
            )
        return self

    def effective_fund_cap(self) -> int:
        """實際可用資金上限：daily_fund_budget 優先，否則 max_fund。"""
        if self.daily_fund_budget > 0:
            return self.daily_fund_budget
        return self.max_fund

    @model_validator(mode="after")
    def _validate_mode_requirements(self) -> Settings:
        if self.run_mode in ("trade", "watch") and self.market_source == "twse_public":
            raise ValueError(
                f"run_mode={self.run_mode!r} 需要 Shioaji 行情，"
                "market_source 不可為 'twse_public'"
            )
        if self.run_mode == "report" and self.market_source != "twse_public":
            raise ValueError(
                "run_mode='report' 不登入 Shioaji，market_source 必須為 'twse_public'"
            )
        if self.run_mode == "trade" and not self.api_key:
            pass  # api_key 可由 .env 延後提供，不在此強制檢查
        return self
