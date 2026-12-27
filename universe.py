"""The Nifty 500 list (symbol and industry) and the sector index for each stock."""
import csv
import io
import logging
from pathlib import Path

import httpx

from config import cfg
from dhan import norm

log = logging.getLogger("universe")

# Banks get NIFTY BANK; the rest of financial services NIFTY FIN SERVICE.
BANKS = {
    "HDFCBANK", "ICICIBANK", "KOTAKBANK", "AXISBANK", "SBIN", "INDUSINDBK", "BANKBARODA", "PNB",
    "AUBANK", "IDFCFIRSTB", "FEDERALBNK", "CANBK", "BANKINDIA", "UNIONBANK", "INDIANB", "YESBANK",
    "RBLBANK", "BANDHANBNK", "KARURVYSYA", "CUB", "IOB", "UCOBANK", "CENTRALBK", "MAHABANK",
}

# NSE "Industry" (Nifty 500 file) -> candidate sector index names; the
# first one in Dhan's instrument list wins. Textiles / Diversified have no index -> neutral.
INDUSTRY_INDEX = {
    "financial services": ["NIFTY FIN SERVICE", "FINNIFTY"],
    "information technology": ["NIFTY IT"],
    "automobile and auto components": ["NIFTY AUTO"],
    "healthcare": ["NIFTY PHARMA", "NIFTY HEALTHCARE"],
    "fast moving consumer goods": ["NIFTY FMCG"],
    "metals & mining": ["NIFTY METAL"],
    "oil gas & consumable fuels": ["NIFTY OIL AND GAS", "NIFTY OIL & GAS", "NIFTY ENERGY"],
    "power": ["NIFTY ENERGY"],
    "realty": ["NIFTY REALTY"],
    "media entertainment & publication": ["NIFTY MEDIA"],
    "consumer durables": ["NIFTY CONSR DURBL", "NIFTY CONSUMER DURABLES"],
    "capital goods": ["NIFTY IND MANUFACTURING", "NIFTY INDIA MFG", "NIFTY CPSE", "NIFTY INFRA"],
    "construction": ["NIFTY INFRA"],
    "construction materials": ["NIFTY COMMODITIES"],
    "chemicals": ["NIFTY CHEMICALS", "NIFTY COMMODITIES"],
    "telecommunication": ["NIFTY INFRA"],
    "consumer services": ["NIFTY CONSUMPTION", "NIFTY INDIA CONSUMPTION"],
    "services": ["NIFTY SERV SECTOR", "NIFTY SERVICES SECTOR"],
}


def nifty500(get=None):
    """{symbol: industry}. Downloaded each day; the last good copy is kept in data/."""
    get = get or (lambda url: httpx.get(url, timeout=20, follow_redirects=True, headers={
        "User-Agent": "Mozilla/5.0", "Accept": "text/csv,*/*"}).raise_for_status().text)
    saved = Path(cfg.DATA_DIR) / "ind_nifty500list.csv"
    for url in cfg.NIFTY500_URLS:
        try:
            text = get(url)
            stocks = parse(text)
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_text(text, encoding="utf-8")
            return stocks
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Nifty 500 list not available from %s: %s", url.split("/")[2], type(exc).__name__)
    if saved.exists():
        log.warning("Using the saved Nifty 500 list")
        return parse(saved.read_text(encoding="utf-8"))
    raise RuntimeError(f"No Nifty 500 list. Download it from niftyindices.com and save it as {saved}")


def parse(text):
    out = {}
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        sym = (row.get("Symbol") or "").strip().upper()
        if sym and not sym.startswith("DUMMY"):
            out[sym] = (row.get("Industry") or "").strip()
    if len(out) < 400:
        raise ValueError(f"only {len(out)} stocks in the list")
    return out


def sector_index(symbol, industry, indices):
    """(index name, Dhan security id), or (None, None) when the stock has no sector index."""
    names = ["NIFTY BANK", "BANKNIFTY"] if symbol in BANKS else INDUSTRY_INDEX.get(industry.lower(), [])
    for name in names:
        if norm(name) in indices:
            return name, indices[norm(name)]
    return None, None
