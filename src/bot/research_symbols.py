"""Route candidate symbols; issuer identity is still verified against raw sources."""
import re


def sec_symbol(ticker):
    symbol, _, market = ticker.partition(' ')
    if market and market not in {'US', 'UW'}:
        return None
    return symbol if re.fullmatch(r'[A-Z][A-Z0-9.-]*', symbol) else None


def supported_ticker(ticker):
    return bool(re.fullmatch(r'[A-Za-z0-9.^-]+(?: (?:US|UW|JP|JT|KS|GY))?', ticker))


def unsupported_reason(ticker):
    _, _, market = ticker.rpartition(' ')
    return (f'official source adapter not configured for market {market}'
            if market and ' ' in ticker else 'unrecognized ticker identity')


# 排除原因裡，重跑也不會改變的幾種（字串來自 unsupported_reason、
# official_release_discovery 與 verified_research_batch 的去重）。其餘的排除（連線逾時、
# 當天沒收集到、解析失敗）隔一輪可能就好，仍算待完成。
_PERMANENT_EXCLUSIONS = (
    ('same SEC issuer', '同公司重複代號'),
    ('official source adapter not configured', '該市場沒有財報來源'),
    ('official issuer release adapter not configured', '該公司沒有設定財報來源'),
    ('unrecognized ticker identity', '代號無法辨識'),
    # 以下兩種都是名錄與申報資料抓到之後才判定的（抓不到時是別的錯誤訊息），當天重跑結果相同：
    # ETF 之類不在美國證管會公司名錄裡的代號（REM US），以及剛掛牌、還沒有任何財報數字的公司（ANT）。
    ('missing or ambiguous directory identity', '美國證管會名錄沒有這個代號'),
    ('no accounting facts or supported financial release', '該公司還沒有可用的財報'),
)


def permanent_exclusion(reason):
    """排除原因屬於「不會重試」時回傳中文分類，否則回 None。"""
    text = str(reason or '')
    return next((label for phrase, label in _PERMANENT_EXCLUSIONS if phrase in text), None)
