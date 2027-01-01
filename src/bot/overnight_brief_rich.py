"""美股隔夜重點的圖文版：近一個月走勢資料、PNG 圖、Discord 嵌入卡片、長版文字。

全部只讀 brief（`overnight_brief.build_brief` 的輸出），不連網；唯一連網的是 `fetch_trend`，
由 `overnight_brief.main` 注入。顏色依台股習慣：紅漲、綠跌，數字一律帶正負號，不只靠顏色。
"""
from __future__ import annotations

import datetime as dt
import io
from typing import Any, Optional

from bot.problem_notes import annotate

WEEKDAYS = "一二三四五六日"
UP, DOWN, FLAT = "🔴", "🟢", "⚪"
COLOR_UP, COLOR_DOWN, COLOR_FLAT = 0xEB6263, 0x0AAC23, 0x9C9C9C
FIELD_LIMIT = 1024
DESC_LIMIT = 2000
IMPACT_MARK = {"利多": "🔴 利多", "利空": "🟢 利空", "中性": "⚪ 中性"}

INDEX_LABELS = (("^GSPC", "S&P 500"), ("^IXIC", "NASDAQ"), ("^DJI", "道瓊"), ("^SOX", "費半"))
TREND_SERIES = (("^GSPC", "S&P 500", "#338ced"), ("^IXIC", "NASDAQ", "#e76624"),
                ("^SOX", "費半", "#00a888"), ("TSM", "台積電 ADR", "#d28e05"))
TREND_DAYS = 22
DISCLAIMER = "資料：yfinance、期交所、RSS 與新聞 API；僅供參考，不是買賣建議"


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _mark(pct: Any) -> str:
    if not _num(pct) or abs(pct) < 0.005:
        return FLAT
    return UP if pct > 0 else DOWN


def _pct(pct: Any) -> str:
    return f"{pct:+.2f}%" if _num(pct) else "-"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _rows(brief: dict) -> dict:
    market = brief.get("market") or {}
    return {r["symbol"]: r for r in (market.get("indices") or []) + (market.get("stocks") or [])
            if isinstance(r, dict) and r.get("symbol")}


def date_label(brief: dict) -> str:
    try:
        d = dt.date.fromisoformat(str(brief.get("date")))
        closed = "｜台股今日休市" if brief.get("tw_closed") else ""
        return f"{d:%m-%d}（{WEEKDAYS[d.weekday()]}）{closed}"
    except ValueError:
        return str(brief.get("date") or "")


def market_ok(brief: dict) -> bool:
    return (brief.get("market") or {}).get("status") == "ok"


def rule_headline(brief: dict) -> str:
    """沒有模型摘要時的一句話：只陳述數字，不做判斷。"""
    rows = _rows(brief)
    if not market_ok(brief) or "^GSPC" not in rows:
        return "行情暫時取不到"
    parts = [f"{label} {_pct(rows[s]['pct_change'])}"
             for s, label in (("^GSPC", "S&P 500"), ("^IXIC", "NASDAQ"), ("^SOX", "費半"),
                              ("TSM", "台積電 ADR")) if s in rows]
    return "、".join(parts)


def movers(brief: dict, n: int = 3) -> tuple[list, list]:
    """非 ADR 的觀察個股：漲最多與跌最多各 n 檔（只取真的漲、真的跌的）。"""
    stocks = [r for r in (brief.get("market") or {}).get("stocks") or []
              if not r.get("parent_tw_ticker") and _num(r.get("pct_change"))]
    ranked = sorted(stocks, key=lambda r: r["pct_change"], reverse=True)
    gainers = [r for r in ranked if r["pct_change"] > 0][:n]
    losers = [r for r in reversed(ranked) if r["pct_change"] < 0][:n]
    return gainers, losers


def _index_lines(brief: dict) -> list:
    rows = _rows(brief)
    out = [f"{_mark(rows[s]['pct_change'])} **{label}** {rows[s]['price']:,.2f}（{_pct(rows[s]['pct_change'])}）"
           for s, label in INDEX_LABELS if s in rows]
    if "^VIX" in rows:
        vix = rows["^VIX"]
        out.append(f"😨 **VIX** {vix['price']:.2f}（{_pct(vix['pct_change'])}）")
    return out


def _adr_lines(brief: dict) -> list:
    premiums = {a.get("adr_symbol"): a for a in (brief.get("market") or {}).get("adr_premiums") or []}
    out = []
    for r in (brief.get("market") or {}).get("stocks") or []:
        if not r.get("parent_tw_ticker"):
            continue
        line = (f"{_mark(r['pct_change'])} **{r.get('name') or r['symbol']}** "
                f"{r['price']:,.2f}（{_pct(r['pct_change'])}）")
        prem = premiums.get(r["symbol"])
        if prem and _num(prem.get("premium_pct")):
            line += f"｜對 {r['parent_tw_ticker']} 折溢價 {_pct(prem['premium_pct'])}"
        out.append(line)
    return out


def _mover_lines(brief: dict) -> list:
    gainers, losers = movers(brief)
    out = []
    if gainers:
        out.append("漲：" + "、".join(f"{r['symbol']} {_pct(r['pct_change'])}" for r in gainers))
    if losers:
        out.append("跌：" + "、".join(f"{r['symbol']} {_pct(r['pct_change'])}" for r in losers))
    return out


def _night_lines(brief: dict) -> list:
    night = brief.get("night_futures") or {}
    front = night.get("front") or {}
    if night.get("status") != "ok" or not _num(front.get("last")):
        return []
    out = [f"{_mark(front.get('pct_change'))} **{front['last']:,.0f}**（{_pct(front.get('pct_change'))}）"]
    if _num(front.get("high")) and _num(front.get("low")):
        out.append(f"高 {front['high']:,.0f}／低 {front['low']:,.0f}"
                   + (f"｜量 {front['volume']:,.0f} 口" if _num(front.get("volume")) else ""))
    if _num(front.get("vs_spot_close_pct")) and _num(night.get("spot_close")):
        out.append(f"相對前一交易日現貨收盤 {night['spot_close']:,.0f}：{_pct(front['vs_spot_close_pct'])}")
    return out


def _summary(brief: dict) -> dict:
    s = brief.get("summary")
    return s if isinstance(s, dict) else {}


def summary_ok(brief: dict) -> bool:
    s = _summary(brief)
    return s.get("status") == "ok" and bool(s.get("points"))


def _point_lines(brief: dict, *, links: bool) -> list:
    out = []
    for i, p in enumerate(_summary(brief).get("points") or [], 1):
        if not isinstance(p, dict):
            out.append(f"{i}. {p}")
            continue
        line = f"{i}. {IMPACT_MARK.get(p.get('impact'), '')} {p.get('text', '')}".replace("  ", " ")
        if p.get("tw"):
            line += f"\n　相關：{'、'.join(map(str, p['tw']))}"
        if links and p.get("urls"):
            line += "　" + " ".join(f"[來源{n}]({u})" for n, u in enumerate(p["urls"], 1))
        out.append(line)
    return out


def top_news(brief: dict, n: int = 5) -> list:
    """規則排序的前 n 則候選（已歸群去重）；先取和台股或關注主題有關的。"""
    candidates = [c for c in (brief.get("news") or {}).get("candidates") or [] if isinstance(c, dict)]
    relevant = [c for c in candidates if c.get("related_tickers") or c.get("topics")]
    rest = [c for c in candidates if c not in relevant]
    return (relevant + rest)[:n]


def _news_lines(brief: dict, *, links: bool, n: int = 5) -> list:
    out = []
    for c in top_news(brief, n):
        title = _clip(str(c.get("title") or ""), 110)
        tags = list(c.get("topics") or [])[:2] + [str(t) for t in (c.get("related_tickers") or [])[:2]]
        tail = f"（{c.get('source_count', 1)} 家" + (f"｜{'、'.join(tags)}" if tags else "") + "）"
        out.append(f"• [{title}]({c['url']}) {tail}" if links and c.get("url") else f"• {title} {tail}")
    return out


def _fit(lines: list, limit: int = FIELD_LIMIT) -> str:
    """一行一行放，放不下就停，避免把連結切一半。"""
    out, used = [], 0
    for line in lines:
        if used + len(line) + 1 > limit:
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out) or "-"


def _fit_fields(name: str, lines: list, limit: int = FIELD_LIMIT) -> list:
    """一個欄位放不下就接著開「（續）」欄位，不丟掉後面的行（模型重點帶連結時很容易超過上限）。"""
    chunks: list = []
    current: list = []
    used = 0
    for line in lines:
        line = _clip(line, limit)
        if current and used + len(line) + 1 > limit:
            chunks.append(current)
            current, used = [], 0
        current.append(line)
        used += len(line) + 1
    if current:
        chunks.append(current)
    return [{"name": name if i == 0 else f"{name}（續）", "value": "\n".join(chunk), "inline": False}
            for i, chunk in enumerate(chunks)]


WARNINGS_SHOWN = 3


def _warning_lines(brief: dict) -> list:
    """卡片與長文的警告區：前 WARNINGS_SHOWN 則；行情缺漏那則排在最後，被截掉時另外補上。"""
    from bot.overnight_brief import MISSING_QUOTES_PREFIX

    warnings = [str(w) for w in brief.get("warnings") or []]
    shown = warnings[:WARNINGS_SHOWN]
    shown += [w for w in warnings[WARNINGS_SHOWN:] if w.startswith(MISSING_QUOTES_PREFIX)]
    return annotate("\n".join(f"• {_clip(w, 200)}" for w in shown), limit=1000).split("\n") if shown else []


def embed_color(brief: dict) -> int:
    rows = _rows(brief)
    ref = rows.get("^SOX") or rows.get("^IXIC") or rows.get("^GSPC")
    if not market_ok(brief) or not ref or not _num(ref.get("pct_change")):
        return COLOR_FLAT
    if abs(ref["pct_change"]) < 0.005:
        return COLOR_FLAT
    return COLOR_UP if ref["pct_change"] > 0 else COLOR_DOWN


def build_embed(brief: dict, *, image_name: str = "") -> dict:
    """Discord 嵌入卡片（dict）。image_name 有值時附上 attachment://<image_name>。"""
    s = _summary(brief)
    has_summary = summary_ok(brief)
    desc = [f"**{s['headline']}**" if has_summary and s.get("headline") else f"**{rule_headline(brief)}**"]
    if has_summary and s.get("outlook"):
        desc.append(f"👀 {s['outlook']}")
    fields = []

    def add(name: str, lines: list, inline: bool = False) -> None:
        if lines:
            fields.append({"name": name, "value": _fit(lines), "inline": inline})

    if market_ok(brief):
        add("📊 美股指數", _index_lines(brief), True)
        add("🇹🇼 台股 ADR", _adr_lines(brief), True)
        add("💻 科技股強弱", _mover_lines(brief))
    add("🌙 台指期夜盤", _night_lines(brief), True)
    usdtwd = (brief.get("market") or {}).get("usdtwd")
    if market_ok(brief) and _num(usdtwd):
        add("💱 美元兌新台幣", [f"**{usdtwd:.3f}**"], True)
    if has_summary:
        fields.extend(_fit_fields("📝 模型整理的重點", _point_lines(brief, links=True)))
    else:
        note = str(s.get("note") or "模型摘要尚未產生")
        add("📰 焦點新聞（規則篩選，還沒經過模型整理）", _news_lines(brief, links=True))
        add("⚠️ 模型摘要沒有產生", [_clip(note, 300)])
    add("⚠️ 注意", _warning_lines(brief))
    news = brief.get("news") or {}
    footer = (f"視窗內美國新聞 {news.get('items_in_window', 0)} 則、候選 {len(news.get('candidates') or [])} 則｜"
              f"{DISCLAIMER}")
    embed = {
        "title": f"美股隔夜重點｜{date_label(brief)}",
        "description": _clip("\n".join(desc), DESC_LIMIT),
        "color": embed_color(brief),
        "fields": fields[:25],
        "footer": {"text": _clip(footer, 2000)},
    }
    if brief.get("generated_at"):
        embed["timestamp"] = str(brief["generated_at"])
    if image_name:
        embed["image"] = {"url": f"attachment://{image_name}"}
    return embed


def summary_followup_embed(brief: dict) -> dict:
    """早上那則送出時還沒有摘要、之後才產生時補送的卡片。"""
    s = _summary(brief)
    desc = [f"**{s.get('headline') or rule_headline(brief)}**"]
    if s.get("outlook"):
        desc.append(f"👀 {s['outlook']}")
    return {"title": f"美股隔夜重點｜{date_label(brief)}｜模型摘要補送",
            "description": _clip("\n".join(desc), DESC_LIMIT), "color": embed_color(brief),
            "fields": _fit_fields("📝 模型整理的重點", _point_lines(brief, links=True)),
            "footer": {"text": DISCLAIMER}}


def detail_text(brief: dict, *, limit: int = 3800, followup: bool = False) -> str:
    """純文字長版（Telegram 用；也是 Discord 卡片送不出去時的退路）。"""
    s = _summary(brief)
    has_summary = summary_ok(brief)
    title = f"美股隔夜重點｜{date_label(brief)}" + ("｜模型摘要補送" if followup else "")
    lines = [title, s["headline"] if has_summary and s.get("headline") else rule_headline(brief)]
    if has_summary and s.get("outlook"):
        lines.append(f"👀 {s['outlook']}")

    def block(name: str, body: list) -> None:
        if body:
            lines.extend(["", name] + [b.replace("**", "") for b in body])

    if not followup:
        if market_ok(brief):
            block("📊 美股指數", _index_lines(brief))
            block("🇹🇼 台股 ADR", _adr_lines(brief))
            block("💻 科技股強弱", _mover_lines(brief))
            usdtwd = (brief.get("market") or {}).get("usdtwd")
            if _num(usdtwd):
                block("💱 美元兌新台幣", [f"{usdtwd:.3f}"])
        block("🌙 台指期夜盤", _night_lines(brief))
    if has_summary:
        block("📝 模型整理的重點", _point_lines(brief, links=False))
    elif not followup:
        block("📰 焦點新聞（規則篩選，還沒經過模型整理）", _news_lines(brief, links=False))
        block("⚠️ 模型摘要沒有產生", [_clip(str(s.get("note") or "模型摘要尚未產生"), 300)])
    if not followup:
        block("⚠️ 注意", _warning_lines(brief))
    return _clip("\n".join(lines), limit)


# ----------------------------------------------------------------------
# 走勢資料與圖
# ----------------------------------------------------------------------

def fetch_trend(symbols=None, *, days: int = TREND_DAYS, yf_module: Any = None) -> dict:
    """抓各代號近 days 個交易日收盤價：{代號: [{"date", "close"}]}。抓不到的代號略過。"""
    if yf_module is None:
        import yfinance as yf_module  # noqa: PLC0415 - 延後載入
    out: dict = {}
    for symbol in symbols or [s for s, _, _ in TREND_SERIES]:
        try:
            hist = yf_module.Ticker(symbol).history(period="2mo", auto_adjust=False)
            closes = hist["Close"].dropna()
            points = [{"date": idx.date().isoformat(), "close": float(v)}
                      for idx, v in closes.items()][-days:]
        except Exception:  # noqa: BLE001 - 一檔失敗不影響其他
            continue
        if len(points) >= 2:
            out[symbol] = points
    return out


def _font_family() -> list:
    return ["Microsoft JhengHei", "Noto Sans CJK TC", "Noto Sans TC", "PingFang TC", "DejaVu Sans"]


def render_chart(brief: dict) -> Optional[bytes]:
    """左：隔夜漲跌幅橫條；右：近一個月走勢（起點 = 100）。沒有可畫的資料回 None。"""
    if not market_ok(brief):
        return None
    rows = _rows(brief)
    bars = [(label, rows[s]["pct_change"]) for s, label in INDEX_LABELS if s in rows]
    bars += [(r.get("name") if r.get("parent_tw_ticker") else r["symbol"], r["pct_change"])
             for r in (brief.get("market") or {}).get("stocks") or [] if _num(r.get("pct_change"))]
    bars = [(str(name), float(v)) for name, v in bars if _num(v)]
    if not bars:
        return None
    trend = (brief.get("market") or {}).get("trend") or {}
    series = [(label, color, trend[s]) for s, label, color in TREND_SERIES
              if isinstance(trend.get(s), list) and len(trend[s]) >= 2]

    from matplotlib import font_manager
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    surface, ink, ink2, grid, axis = "#191919", "#efefef", "#9c9c9c", "#303030", "#474747"
    up, down = "#eb6263", "#0aac23"
    available = {f.name for f in font_manager.fontManager.ttflist}
    family = [f for f in _font_family() if f in available] or ["DejaVu Sans"]
    font = {"family": family}

    fig = Figure(figsize=(11, 5.6) if series else (6, 5.6), dpi=130, facecolor=surface)
    FigureCanvasAgg(fig)
    grid_spec = fig.add_gridspec(1, 2 if series else 1, width_ratios=[1, 1.25] if series else [1],
                                 left=0.11 if series else 0.2, right=0.93, top=0.86, bottom=0.13,
                                 wspace=0.28)
    ax = fig.add_subplot(grid_spec[0, 0])
    names = [n for n, _ in bars][::-1]
    values = [v for _, v in bars][::-1]
    span = max(max(abs(v) for v in values), 0.5)
    ax.barh(names, values, height=0.62, color=[up if v > 0 else down if v < 0 else ink2 for v in values])
    for y, v in enumerate(values):
        ax.text(v + (span * 0.03 if v >= 0 else -span * 0.03), y, f"{v:+.2f}%", va="center",
                ha="left" if v >= 0 else "right", color=ink, fontsize=9, fontdict=font)
    ax.axvline(0, color=axis, linewidth=1)
    ax.set_xlim(-span * 1.35, span * 1.35)
    ax.set_title("隔夜漲跌幅（%）", color=ink, fontsize=12, loc="left", fontdict=font, pad=10)
    axes = [ax]

    if series:
        ax2 = fig.add_subplot(grid_spec[0, 1])
        ends = []
        for label, color, points in series:
            base = points[0]["close"]
            ys = [p["close"] / base * 100 for p in points]
            ax2.plot(range(len(ys)), ys, color=color, linewidth=2, solid_capstyle="round", label=label)
            ends.append((ys[-1], label, len(ys) - 1))
        # 線尾直接標名稱與數值；太近的往上下推開
        ends.sort()
        lo, hi = ax2.get_ylim()
        gap = (hi - lo) * 0.055
        placed = []
        for y, label, x in ends:
            ty = y if not placed or y - placed[-1] >= gap else placed[-1] + gap
            placed.append(ty)
            ax2.annotate(f"{label} {y - 100:+.1f}%", xy=(x, y), xytext=(x + 0.4, ty), color=ink,
                         fontsize=9, va="center", fontproperties=font_manager.FontProperties(family=family))
        longest = max(len(p) for _, _, p in series)
        ax2.set_xlim(0, longest - 1 + longest * 0.42)
        ax2.axhline(100, color=axis, linewidth=1)
        first, last = series[0][2][0]["date"][5:], series[0][2][-1]["date"][5:]
        ax2.set_xticks([0, longest - 1])
        ax2.set_xticklabels([first, last])
        ax2.set_title(f"近 {longest} 個交易日走勢（起點 = 100）", color=ink, fontsize=12, loc="left",
                      fontdict=font, pad=10)
        ax2.legend(loc="upper left", bbox_to_anchor=(0, -0.06), frameon=False, labelcolor=ink2,
                   ncols=len(series), borderaxespad=0, handlelength=1.4, columnspacing=1.4,
                   prop=font_manager.FontProperties(family=family, size=8))
        ax2.grid(axis="y", color=grid, linewidth=0.6)
        axes.append(ax2)

    for a in axes:
        a.set_facecolor(surface)
        a.tick_params(colors=ink2, labelsize=9, length=0)
        for spine in a.spines.values():
            spine.set_visible(False)
        for tick in a.get_xticklabels() + a.get_yticklabels():
            tick.set_fontfamily(family)
    ax.grid(axis="x", color=grid, linewidth=0.6)
    ax.set_axisbelow(True)
    fig.suptitle(f"美股隔夜重點　{date_label(brief)}", color=ink, fontsize=14, x=0.02, ha="left",
                 fontproperties=font_manager.FontProperties(family=family, size=14, weight="bold"))
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=surface)
    return buf.getvalue()
