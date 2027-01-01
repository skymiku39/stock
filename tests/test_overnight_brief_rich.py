"""美股隔夜重點圖文版：卡片、長版文字、走勢圖，不連網。"""
from __future__ import annotations

from types import SimpleNamespace

from bot import overnight_brief_rich as rich


def _row(symbol, name, price, pct, parent=""):
    return {"symbol": symbol, "name": name, "price": price, "pct_change": pct,
            "source_date": "2026-12-08", "parent_tw_ticker": parent}


def _brief(**over):
    brief = {
        "date": "2026-12-09", "generated_at": "2026-12-09T08:00:08+08:00",
        "market": {"status": "ok", "usdtwd": 32.966,
                   "indices": [_row("^GSPC", "S&P 500", 7257.08, 0.48), _row("^IXIC", "NASDAQ", 24026.1, 0.84),
                               _row("^DJI", "道瓊工業", 50738.8, 0.63), _row("^SOX", "費城半導體", 8933.82, -0.65),
                               _row("^VIX", "VIX", 21.83, -6.15)],
                   "stocks": [_row("NVDA", "NVIDIA", 129.86, -0.77), _row("AMD", "AMD", 418.96, -2.27),
                              _row("MSFT", "Microsoft", 476.88, 3.99), _row("AAPL", "Apple", 354.05, 1.31),
                              _row("MU", "Micron", 665.15, -1.91), _row("META", "Meta", 660.62, 1.54),
                              _row("TSM", "台積電 ADR", 337.64, -0.93, "2330")],
                   "adr_premiums": [{"adr_symbol": "TSM", "tw_ticker": "2330", "premium_pct": 4.51}]},
        "night_futures": {"status": "ok", "spot_close": 38976.81,
                          "front": {"last": 38942.0, "pct_change": -0.26, "high": 39159.0, "low": 38531.0,
                                    "volume": 30030, "vs_spot_close_pct": -0.09}},
        "news": {"items_in_window": 1500, "candidates": [
            {"title": "Politics story", "url": "http://x/p", "source_count": 4, "topics": [],
             "related_tickers": []},
            {"title": "TSMC and AI chips", "url": "http://x/t", "source_count": 2,
             "topics": ["半導體", "AI"], "related_tickers": ["2330"]}]},
        "summary": {"status": "unavailable", "points": [], "note": "設定的模型不在清單"},
        "warnings": ["finnhub 新聞收集部分失敗"],
    }
    brief.update(over)
    return brief


def _field(embed, key):
    return next(f["value"] for f in embed["fields"] if key in f["name"])


def test_embed_without_summary():
    embed = rich.build_embed(_brief(), image_name="overnight.png")
    assert embed["title"] == "美股隔夜重點｜12-09（三）"
    assert embed["description"] == "**S&P 500 +0.48%、NASDAQ +0.84%、費半 -0.65%、台積電 ADR -0.93%**"
    assert embed["color"] == rich.COLOR_DOWN            # 以費半方向上色：綠跌
    assert embed["image"] == {"url": "attachment://overnight.png"}
    assert "🔴 **S&P 500** 7,257.08（+0.48%）" in _field(embed, "美股指數")
    assert "🟢 **費半** 8,933.82（-0.65%）" in _field(embed, "美股指數")
    assert "**VIX** 21.83（-6.15%）" in _field(embed, "美股指數")
    assert _field(embed, "台股 ADR") == "🟢 **台積電 ADR** 337.64（-0.93%）｜對 2330 折溢價 +4.51%"
    assert _field(embed, "科技股強弱") == ("漲：MSFT +3.99%、META +1.54%、AAPL +1.31%\n"
                                      "跌：AMD -2.27%、MU -1.91%、NVDA -0.77%")
    night = _field(embed, "台指期夜盤")
    assert "**38,942**（-0.26%）" in night and "高 39,159／低 38,531｜量 30,030 口" in night
    assert "相對前一交易日現貨收盤 38,977：-0.09%" in night
    assert _field(embed, "美元兌新台幣") == "**32.966**"
    news = _field(embed, "焦點新聞").split("\n")
    assert news[0] == "• [TSMC and AI chips](http://x/t) （2 家｜半導體、AI、2330）"   # 和台股有關的排前面
    assert _field(embed, "模型摘要沒有產生") == "設定的模型不在清單"
    assert _field(embed, "注意") .startswith("• finnhub 新聞收集部分失敗\n　↳ 原因：")
    assert all(len(f["value"]) <= rich.FIELD_LIMIT for f in embed["fields"])


def test_embed_with_summary_and_followup():
    summary = {"status": "ok", "headline": "科技股反彈", "outlook": "留意半導體",
               "points": [{"text": "輝達新晶片", "impact": "利空", "tw": ["2330"], "urls": ["http://x/1"]},
                          "舊格式字串"]}
    brief = _brief(summary=summary, warnings=[])
    embed = rich.build_embed(brief)
    assert embed["description"] == "**科技股反彈**\n👀 留意半導體" and "image" not in embed
    points = _field(embed, "模型整理的重點")
    assert points == "1. 🟢 利空 輝達新晶片\n　相關：2330　[來源1](http://x/1)\n2. 舊格式字串"
    assert not any("焦點新聞" in f["name"] or "注意" in f["name"] for f in embed["fields"])
    follow = rich.summary_followup_embed(brief)
    assert "模型摘要補送" in follow["title"] and len(follow["fields"]) == 1
    text = rich.detail_text(brief, followup=True)
    assert "模型摘要補送" in text and "輝達新晶片" in text and "美股指數" not in text and "http" not in text


def test_detail_text_and_market_unavailable():
    text = rich.detail_text(_brief())
    assert text.split("\n")[0] == "美股隔夜重點｜12-09（三）"
    assert "**" not in text and "🔴 S&P 500 7,257.08（+0.48%）" in text
    assert "• TSMC and AI chips （2 家｜半導體、AI、2330）" in text and "設定的模型不在清單" in text
    assert len(rich.detail_text(_brief(), limit=120)) == 120

    down = _brief(market={"status": "unavailable", "indices": [], "stocks": [], "adr_premiums": []})
    embed = rich.build_embed(down)
    assert embed["description"] == "**行情暫時取不到**" and embed["color"] == rich.COLOR_FLAT
    assert not any("美股指數" in f["name"] for f in embed["fields"])
    assert rich.render_chart(down) is None


def test_long_fields_are_cut_on_line_boundaries():
    cands = [{"title": "T" * 200, "url": "http://x/" + "u" * 300, "source_count": 1, "topics": ["AI"],
              "related_tickers": []} for _ in range(5)]
    brief = _brief(news={"items_in_window": 5, "candidates": cands})
    value = _field(rich.build_embed(brief), "焦點新聞")
    assert len(value) <= rich.FIELD_LIMIT and value.endswith("）") and value.count("\n") == 1


def test_render_chart_png():
    brief = _brief()
    png = rich.render_chart(brief)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    brief["market"]["trend"] = {s: [{"date": f"2026-11-{d:02d}", "close": 100.0 + d * (i + 1)}
                                    for d in range(1, 23)]
                                for i, (s, _, _) in enumerate(rich.TREND_SERIES)}
    wide = rich.render_chart(brief)
    assert wide[:8] == b"\x89PNG\r\n\x1a\n" and len(wide) > len(png)


def test_fetch_trend_skips_failures():
    import pandas as pd

    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, period, auto_adjust):
            if self.symbol == "BAD":
                raise RuntimeError("x")
            idx = pd.date_range("2026-11-01", periods=30, freq="D")
            closes = [float("nan")] + [float(i) for i in range(1, 30)]
            return pd.DataFrame({"Close": closes[:1 if self.symbol == "ONE" else 30]},
                                index=idx[:1 if self.symbol == "ONE" else 30])

    out = rich.fetch_trend(["OK", "BAD", "ONE"], days=5, yf_module=SimpleNamespace(Ticker=Ticker))
    assert list(out) == ["OK"]
    assert [p["close"] for p in out["OK"]] == [25.0, 26.0, 27.0, 28.0, 29.0]
    assert out["OK"][-1]["date"] == "2026-11-30"


def test_summary_points_with_long_links_spill_into_more_fields_instead_of_being_dropped():
    """五個重點各帶三個長連結會超過單一欄位上限；要接著開欄位，不能只剩前兩個重點。"""
    urls = ["https://finnhub.io/api/news?id=" + "a" * 90 + str(n) for n in range(3)]
    summary = {"status": "ok", "headline": "h", "outlook": "o",
               "points": [{"text": f"重點{i}" + "字" * 60, "impact": "利多", "tw": ["2330"], "urls": urls}
                          for i in range(1, 6)]}
    brief = _brief(summary=summary, warnings=[])
    for embed in (rich.build_embed(brief), rich.summary_followup_embed(brief)):
        fields = [f for f in embed["fields"] if "模型整理的重點" in f["name"]]
        assert len(fields) > 1 and fields[1]["name"].endswith("（續）")
        joined = "\n".join(f["value"] for f in fields)
        assert all(f"重點{i}" in joined for i in range(1, 6))
        assert all(len(f["value"]) <= rich.FIELD_LIMIT for f in fields)
        assert joined.count("[來源3](") == 5          # 連結沒有被切一半或丟掉


def test_title_says_when_taiwan_market_is_closed():
    # 2027-01-01 那則沒寫休市
    assert rich.date_label(_brief()) == "12-09（三）"
    assert rich.date_label(_brief(date="2027-01-01", tw_closed=True)) == "01-01（五）｜台股今日休市"
