"""Daily bars for the cross-sectional Kronos test (run where Binance/Yahoo are reachable).

    python research/fetch_xsec_data.py --out DIR [--crypto 50] [--sp500]

crypto: the most traded Binance USDT pairs (stablecoins and leveraged tokens
excluded) that have >= 750 daily bars - so the test only uses coins that
existed throughout it. sp500: today's S&P 500 constituents from Wikipedia,
split/dividend-adjusted daily bars from Yahoo (needs yfinance, lxml).
Both carry survivorship bias (today's list); the benchmark is the same
universe equal-weighted, so the bias hits every ranker alike.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

STABLE = {"USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "EUR", "AEUR", "USDE", "PAX", "XUSD", "USD1",
          "RLUSD", "PYUSD", "USDS", "EURI", "UST", "SUSD", "GUSD", "BFUSD", "FRAX", "U"}


def write(path: Path, rows):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        w.writerows(rows)


def crypto(out: Path, n: int) -> None:
    from crypto_agent.data.providers import BinancePublicProvider
    req = urllib.request.Request("https://api.binance.com/api/v3/ticker/24hr",
                                 headers={"User-Agent": "jai-research"})
    tickers = json.loads(urllib.request.urlopen(req, timeout=30).read())
    pairs = []
    for t in tickers:
        s = t["symbol"]
        if not s.endswith("USDT"):
            continue
        base = s[:-4]
        if not (base.isascii() and base.isalnum()):
            continue  # e.g. meme pairs with Chinese-character tickers
        if base in STABLE or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        pairs.append((float(t.get("quoteVolume") or 0), base))
    pairs.sort(reverse=True)
    prov = BinancePublicProvider()
    out.mkdir(parents=True, exist_ok=True)
    kept = 0
    for _vol, base in pairs[: n * 3]:
        try:
            bars = prov.fetch_ohlcv(f"{base}/USDT", "1d", 1300)
        except Exception as exc:
            print("skip", base, exc, flush=True)
            continue
        if len(bars) < 750:
            continue
        write(out / f"{base}.csv", [b.as_row() for b in bars])
        kept += 1
        print("crypto", base, len(bars), flush=True)
        if kept >= n:
            break


def sp500(out: Path) -> None:
    import pandas as pd
    import yfinance as yf
    req = urllib.request.Request("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                                 headers={"User-Agent": "Mozilla/5.0 jai-research"})
    html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8")
    from io import StringIO
    table = pd.read_html(StringIO(html))[0]
    tickers = [str(t).replace(".", "-") for t in table["Symbol"]]
    print(len(tickers), "S&P 500 tickers", flush=True)
    out.mkdir(parents=True, exist_ok=True)
    df = yf.download(tickers, start="2022-09-01", auto_adjust=True, group_by="ticker",
                     threads=True, progress=False)
    kept = 0
    for t in tickers:
        try:
            d = df[t].dropna()
        except KeyError:
            continue
        if len(d) < 700:
            continue
        rows = [[int(ix.value // 1_000_000), r["Open"], r["High"], r["Low"], r["Close"], r["Volume"]]
                for ix, r in d.iterrows()]
        write(out / f"{t}.csv", rows)
        kept += 1
    print("sp500 kept", kept, flush=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--crypto", type=int, default=50)
    ap.add_argument("--sp500", action="store_true")
    a = ap.parse_args(argv)
    if a.crypto:
        crypto(Path(a.out) / "crypto", a.crypto)
    if a.sp500:
        sp500(Path(a.out) / "sp500")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
