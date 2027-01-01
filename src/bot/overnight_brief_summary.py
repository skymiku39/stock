"""美股隔夜重點的模型摘要：把行情、夜盤與候選新聞交給模型，回傳 summary 區段。

給 `overnight_brief.build_brief(summarize=...)` 用。模型不可用時不拋例外，回傳
status=unavailable 並在 note 寫出實際原因（額度、模型不在清單、未設定…），不再只寫「尚未可用」。

summary 結構（顯示端讀；既有欄位名不可改，只能加）：
    status      ok / unavailable / failed / pending_model
    headline    一句話總結
    points      [{"text", "impact"（利多／利空／中性）, "tw"（台股族群或代號）, "urls"}]
    outlook     對今天台股開盤的觀察（不是買賣建議）
    model, generated_at, note
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any, Callable, Optional

from bot.runtime_state import read_json

PROMPT_CANDIDATES = 30
MAX_POINTS = 5
IMPACTS = ("利多", "利空", "中性")
_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")

PROMPT_HEAD = """你是台股投資人的盤前助理。以下是昨晚美股收盤行情、台指期夜盤，以及規則篩出的隔夜美國新聞候選（同一件事越多家報導排越前）。
請用繁體中文（台灣用語）整理出對今天台股最有參考價值的重點。

規則：
- 只能根據下面提供的資料，不要補充資料裡沒有的數字或事件。
- 不給買賣建議，不預測漲跌幅。
- 新聞標題裡的價位是報導當時的，不是收盤價。提到油價、指數、匯率的價位時只能用【美股收盤】與【油價收盤】的數字；上面沒有的就不要寫價位。
- 與台股無關的政治、娛樂、個人理財文章不要選。
- 每個重點要說明「發生什麼事」以及「和台股哪個族群或哪幾檔有關」。

只輸出一個 JSON 物件，不要加任何說明或程式碼框：
{"headline": "一句話總結昨晚美股（40 字內）",
 "points": [{"text": "重點（70 字內）", "impact": "利多|利空|中性", "tw": ["相關的台股族群或台股代號（不要填美股代號），最多 3 個"], "refs": [候選新聞編號]}],
 "outlook": "今天台股開盤前值得留意的事（90 字內）"}
points 給 3 到 5 個，依重要性排序。
"""


def _pct(v: Any) -> str:
    return f"{v:+.2f}%" if isinstance(v, (int, float)) and not isinstance(v, bool) else "-"


OIL_FUTURES = (("BZ=F", "布蘭特原油"), ("CL=F", "西德州原油"))
_OIL_WORDS = re.compile(r"油價|原油|布蘭特|布倫特|西德州|西德克薩斯|WTI|Brent", re.I)
_OIL_PRICE = re.compile(r"(\d{2,3}(?:\.\d+)?)\s*美元")
OIL_TOLERANCE = 0.005


def fetch_oil_closes(expected_date: str, *, yf_module: Any = None) -> list:
    """布蘭特與西德州在 expected_date（美股那一天）的收盤；日線沒有那一天就不列，不拿別天的代替。"""
    from bot.market_macro import _finite_number, _import_yf, _index_date, previous_us_session

    yf = yf_module or _import_yf()
    if yf is None or not expected_date:
        return []
    before = previous_us_session(dt.date.fromisoformat(expected_date)).isoformat()
    out = []
    for symbol, name in OIL_FUTURES:
        try:
            hist = yf.Ticker(symbol).history(period="10d", auto_adjust=False)
            closes = {_index_date(i): float(c) for i, c in zip(hist.index, hist["Close"]) if _finite_number(c)}
        except Exception:  # noqa: BLE001 - 油價抓不到不能讓摘要失敗
            continue
        close, prev = closes.get(expected_date), closes.get(before)
        if close:
            out.append({"name": name, "close": close, "date": expected_date,
                        "pct_change": (close / prev - 1) * 100 if prev else None})
    return out


def check_oil_prices(text: str, oil: list) -> str:
    """句子提到油價又寫出和收盤價不同的美元價位時，在句尾補上實際收盤。

    目前沒有接上（見 ``overnight_brief.main``）：2026-12-25 以為摘要的「油價守在每桶90美元上方」寫錯，
    其實是 Yahoo 連續合約換月，查到的 88.22 是次月合約，近月收 90.80，摘要是對的。
    """
    if not oil or not _OIL_WORDS.search(text or ""):
        return text
    prices = [float(p) for p in _OIL_PRICE.findall(text)]
    if not any(all(abs(p - row["close"]) > row["close"] * OIL_TOLERANCE for row in oil) for p in prices):
        return text
    closes = "、".join(f"{row['name']} {row['close']:.2f} 美元" for row in oil)
    return f"{text.rstrip('。')}（{oil[0]['date'][5:]} 實際收盤：{closes}）"


def build_prompt(brief: dict) -> tuple[str, list]:
    """回傳 (prompt, 交給模型的候選清單)；編號從 1 起，對應清單順序。"""
    market = brief.get("market") or {}
    lines = [PROMPT_HEAD]
    if brief.get("tw_closed"):
        nxt = brief.get("tw_next_session") or ""
        lines += [f"【注意】今天台股休市{f'，下一個交易日是 {nxt}' if nxt else ''}。"
                  "不要寫「今天開盤」；要提開盤影響時，寫明是下一個交易日。", ""]
    lines.append("【美股收盤】")
    for row in (market.get("indices") or []) + (market.get("stocks") or []):
        lines.append(f"- {row.get('name') or row.get('symbol')}（{row.get('symbol')}）"
                     f"{row.get('price', 0):,.2f}，{_pct(row.get('pct_change'))}")
    for adr in market.get("adr_premiums") or []:
        lines.append(f"- {adr.get('adr_symbol')} ADR 對台股 {adr.get('tw_ticker')} 溢價 "
                     f"{_pct(adr.get('premium_pct'))}")
    if market.get("usdtwd"):
        lines.append(f"- 美元兌新台幣 {market['usdtwd']:.3f}")
    night = brief.get("night_futures") or {}
    front = night.get("front") or {}
    if night.get("status") == "ok" and front.get("last") is not None:
        lines += ["", "【台指期夜盤】",
                  f"- 收 {front['last']:,.0f}，{_pct(front.get('pct_change'))}，"
                  f"高 {front.get('high')}、低 {front.get('low')}，"
                  f"相對前一交易日現貨收盤 {_pct(front.get('vs_spot_close_pct'))}"]
    oil = brief.get("oil") or []
    if oil:
        lines += ["", "【油價收盤】", *(f"- {row['name']}（{row['date']}）每桶 {row['close']:.2f} 美元，"
                                      f"{_pct(row['pct_change'])}" for row in oil)]
    candidates = list((brief.get("news") or {}).get("candidates") or [])[:PROMPT_CANDIDATES]
    lines += ["", "【候選新聞】"]
    for i, c in enumerate(candidates, 1):
        extra = []
        if c.get("source_count"):
            extra.append(f"{c['source_count']} 家報導")
        if c.get("topics"):
            extra.append("主題：" + "、".join(c["topics"]))
        if c.get("related_tickers"):
            extra.append("台股：" + "、".join(map(str, c["related_tickers"])))
        if c.get("us_tickers"):
            extra.append("美股：" + "、".join(map(str, c["us_tickers"][:6])))
        lines.append(f"{i}. {c.get('title', '')}" + (f"（{'；'.join(extra)}）" if extra else ""))
        desc = re.sub(r"\s+", " ", str(c.get("desc") or "")).strip()
        if desc:
            lines.append(f"   {desc[:240]}")
    return "\n".join(lines), candidates


def parse_response(text: str, candidates: list) -> dict:
    """把模型回覆解析成 headline／points／outlook；格式不對就拋 ValueError。"""
    raw = _FENCE.sub("", str(text).strip()).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型回覆不是 JSON")
    data = json.loads(raw[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("模型回覆不是 JSON 物件")
    points = []
    for p in data.get("points") or []:
        if not isinstance(p, dict) or not str(p.get("text") or "").strip():
            continue
        urls = []
        for ref in p.get("refs") or []:
            try:
                url = candidates[int(ref) - 1].get("url")
            except (ValueError, TypeError, IndexError):
                continue
            if int(ref) >= 1 and url and url not in urls:
                urls.append(url)
        impact = str(p.get("impact") or "").strip()
        points.append({
            "text": str(p["text"]).strip(),
            "impact": impact if impact in IMPACTS else "中性",
            "tw": [str(t).strip() for t in (p.get("tw") or []) if str(t).strip()][:3],
            "urls": urls[:3],
        })
    if not points:
        raise ValueError("模型回覆沒有任何重點")
    return {"headline": str(data.get("headline") or "").strip(),
            "points": points[:MAX_POINTS],
            "outlook": str(data.get("outlook") or "").strip()}


def unavailable_reason(meta: dict, settings: Any, root: Path) -> str:
    """把模型呼叫失敗的 metadata 翻成看得懂、知道要怎麼處理的一句話。"""
    provider = str(getattr(settings, "llm_provider", ""))
    if not getattr(settings, "llm_enabled", False):
        if provider == "claude":
            return "LLM_PROVIDER=claude 但 .env 沒有 ANTHROPIC_API_KEY"
        return "沒有設定可用的模型（LLM_PROVIDER 與對應的網址或金鑰）"
    state = read_json(Path(root) / "data" / "llm_availability.json", {})
    health = state.get("health") if isinstance(state, dict) else None
    health = health if isinstance(health, dict) else {}
    if provider == "codex_app_server" and health:
        model = getattr(settings, "codex_app_server_model", "")
        effort = getattr(settings, "codex_app_server_effort", "")
        if not health.get("reachable", True):
            return "連不到 Codex App Server（本機服務沒有在跑）"
        if not health.get("authenticated", True):
            return "Codex 登入已失效，需要重新登入"
        if health.get("quota_blocked"):
            retry = health.get("next_retry_epoch")
            when = (dt.datetime.fromtimestamp(retry, dt.timezone(dt.timedelta(hours=8))).strftime("%m-%d %H:%M")
                    if isinstance(retry, (int, float)) else "未知時間")
            return f"Codex 額度用完，預計 {when} 之後恢復"
        if health.get("model_supported") is False:
            return (f"設定的模型 {model} 不在這個 Codex 帳號目前可用的清單，"
                    "要改 .env 的 CODEX_APP_SERVER_MODEL")
        if health.get("effort_supported") is False:
            return f"模型 {model} 不支援努力度 {effort}，要改 .env 的 CODEX_APP_SERVER_EFFORT"
    error = str(meta.get("error") or "").strip()
    if provider == "claude":
        reason = str(health.get("error") or state.get("reason") or error) if isinstance(state, dict) else error
        low = reason.lower()
        if "authentication" in low:
            return "Claude API 金鑰無效，要更新 .env 的 ANTHROPIC_API_KEY"
        if (isinstance(state, dict) and state.get("error_kind") == "billing") or "billing" in low \
                or "餘額或帳單" in reason:
            return "Claude API 餘額或帳單問題，需要人工處理（到 Console 儲值、更新付款方式或換金鑰）"
        if "credit balance" in low or "quota" in low:
            return "Claude API 餘額用完，要到 Console 儲值或換金鑰"
        if "rate limit" in low:
            return "Claude API 被限流，稍後會自動重試"
        if health.get("model_supported") is False:
            return (f"這把金鑰不能用模型 {getattr(settings, 'claude_api_model', '')}，"
                    "要改 .env 的 CLAUDE_API_MODEL")
    if meta.get("error_kind") == "busy":
        return "另一個模型工作正在執行，這次先跳過（08:50 會再試一次）"
    return f"模型呼叫失敗：{error}" if error else "模型沒有回覆內容"


def _empty(status: str, note: str, model: str = "") -> dict:
    return {"status": status, "headline": "", "points": [], "outlook": "", "model": model,
            "generated_at": "", "note": note}


def model_summarizer(root: Path, *, settings: Any = None, client: Any = None,
                     now: Optional[Callable[[], dt.datetime]] = None,
                     oil_loader: Optional[Callable[[str], list]] = None) -> Callable[[dict], dict]:
    """回傳給 build_brief 用的 summarize(brief)。client 須有 enabled、model、generate_raw。"""
    root = Path(root)

    def summarize(brief: dict) -> dict:
        nonlocal settings, client
        if settings is None:
            from bot.config import Settings
            settings = Settings()
        if client is None:
            from bot.llm_analyzer import GeminiClient
            client = GeminiClient(settings=settings, root=root)
        model = str(getattr(client, "model", "") or "")
        if not (brief.get("news") or {}).get("candidates"):
            return _empty("unavailable", "視窗內沒有候選新聞，沒有東西可以摘要", model)
        if not getattr(client, "enabled", False):
            return _empty("unavailable", unavailable_reason({}, settings, root), model)
        # 用這份重點裡美股行情的實際日期，休市日才不會對錯天
        date = max((str(r.get("source_date") or "") for r in (brief.get("market") or {}).get("indices") or []
                    if r.get("symbol") != "^VIX"), default="")
        oil = oil_loader(date) if oil_loader and date else []
        prompt, candidates = build_prompt({**brief, "oil": oil})
        text, meta = client.generate_raw(prompt, task="overnight_brief", ref=str(brief.get("date", "")))
        meta = meta if isinstance(meta, dict) else {}
        if not text:
            return _empty("unavailable", unavailable_reason(meta, settings, root), model)
        try:
            parsed = parse_response(text, candidates)
        except ValueError as exc:
            return _empty("failed", f"模型有回覆但格式不對：{exc}", model)
        for key in ("headline", "outlook"):
            parsed[key] = check_oil_prices(parsed[key], oil)
        for point in parsed["points"]:
            point["text"] = check_oil_prices(point["text"], oil)
        if now is not None:
            at = now()
        else:
            from bot.utils import now_tw
            at = now_tw()
        return {"status": "ok", **parsed, "model": str(meta.get("model") or model),
                "generated_at": at.isoformat(timespec="seconds"), "note": ""}

    return summarize
