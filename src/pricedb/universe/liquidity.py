"""Average dollar-volume ranking, used to pick the most-traded ETFs.

Neither the Nasdaq ETF screener nor the Xetra reference file carries volume, so liquidity
is measured from the price source. This is a one-off seed step and is cached to disk; it
is the slowest part of a cold build.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pandas as pd

CACHE = Path(".cache/liquidity.csv")


def average_dollar_volume(
    symbols: list[str], *, period: str = "1mo", chunk: int = 200, progress: bool = True
) -> pd.Series:
    """Mean (close * volume) per Yahoo symbol over `period`. Missing symbols are dropped."""
    import yfinance as yf

    cached = pd.Series(dtype="float64")
    if CACHE.exists():
        df = pd.read_csv(CACHE, index_col=0)
        cached = df.iloc[:, 0]
    todo = [s for s in symbols if s not in cached.index]

    if progress:
        print(f"  liquidity: {len(todo)} symbols to measure, {len(symbols) - len(todo)} cached")

    out: dict[str, float] = {}
    for i in range(0, len(todo), chunk):
        batch = todo[i : i + chunk]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            data = yf.download(
                batch, period=period, interval="1d", auto_adjust=False,
                progress=False, threads=True, group_by="column",
            )
        close = vol = None
        if data is not None and not data.empty and {"Close", "Volume"} <= set(data.columns.levels[0]
                if isinstance(data.columns, pd.MultiIndex) else data.columns):
            close, vol = data["Close"], data["Volume"]

        for s in batch:
            if close is not None and s in close.columns and s in vol.columns:
                out[s] = float((close[s] * vol[s]).mean(skipna=True))
            else:
                out[s] = float("nan")
        if progress:
            print(f"    {min(i + chunk, len(todo))}/{len(todo)}", flush=True)

        merged = pd.concat([cached, pd.Series(out)])
        merged = merged[~merged.index.duplicated(keep="last")]
        CACHE.parent.mkdir(exist_ok=True)
        merged.to_frame("adv").to_csv(CACHE)
        cached = merged

    return cached.reindex(symbols)
