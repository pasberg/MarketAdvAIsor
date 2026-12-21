"""Strategy lab: test established trading strategies on the fetched history, honestly.

Every strategy family has a small parameter grid. Strategies are long-only unless marked
`short=True` (then they also short, paying a yearly short cost). All trade at the close after
the signal (no look-ahead) and pay a cost on every position change.
Results are measured three ways:

- train / test: best parameters picked on the first 60 % of the period, reported on the last 40 %
- walk-forward: parameters (and, for the champion, the strategy family) are re-chosen every
  step using only data up to that point, then traded on the next step. The joined steps
  are an out-of-sample track record of the selection process itself.
- robustness: share of a family's parameter sets that were profitable in the test period.

The equal-weight portfolio of all instruments (buy and hold) is the benchmark.

The lab runs twice: on daily bars (about four years, all families) and on weekly bars (ten
years, the long-horizon families in WEEKLY_FAMILIES with grids in weeks), so bear markets
like 2018, 2020 and 2022 are part of the weekly test.

Adding a strategy: write a function (df, **params) -> position Series (0/1, decided at the
close) and add it to FAMILIES with a grid. See pipeline/lab/BACKLOG.md.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

YEAR = 252  # daily bars per year
WEEKS = 52  # weekly bars per year
COST_PCT = 0.15  # % of the position, round trip (spread + courtage)
SHORT_COST_PCT_YEAR = 3.0  # yearly cost of holding a short (bear certificate / mini short financing, borrow fee)
LEVERAGE_COST_PCT_YEAR = 4.0  # yearly financing cost on exposure above 100 % (mini future / margin)
VOL_TARGET_PCT, VOL_MAX_LEVERAGE = 15.0, 1.5  # volatility targeting: yearly volatility aimed for, cap on exposure
COMBO_SIZE = 3  # strategies in the combination


# ---------- indicators ----------
def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def rsi(s: pd.Series, n: int) -> pd.Series:
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def atr(df: pd.DataFrame, n: int) -> pd.Series:
    pc = df.c.shift(1)
    tr = pd.concat([df.h - df.l, (df.h - pc).abs(), (df.l - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def hold(entry: pd.Series, exit_: pd.Series) -> pd.Series:
    """Position from entry/exit conditions: enter on entry, stay until exit."""
    e, x = entry.fillna(False).to_numpy(), exit_.fillna(False).to_numpy()
    pos = np.zeros(len(e))
    for i in range(len(e)):
        prev = pos[i - 1] if i else 0
        pos[i] = 1 if (prev == 0 and e[i]) else (0 if (prev == 1 and x[i]) else prev)
    return pd.Series(pos, index=entry.index)


def hold_ls(long_in, long_out, short_in, short_out) -> pd.Series:
    """Long/short position from entry/exit conditions (1 long, -1 short, 0 flat)."""
    li, lo, si, so = (x.fillna(False).to_numpy() for x in (long_in, long_out, short_in, short_out))
    pos = np.zeros(len(li))
    for i in range(len(li)):
        prev = pos[i - 1] if i else 0
        if prev == 1 and lo[i]:
            prev = 0
        elif prev == -1 and so[i]:
            prev = 0
        if prev == 0:
            prev = 1 if li[i] else (-1 if si[i] else 0)
        pos[i] = prev
    return pd.Series(pos, index=long_in.index)


# ---------- strategies: (df with o,h,l,c) -> position at the close (1 long, 0 flat, -1 short) ----------
def buy_hold(df):
    return pd.Series(1.0, index=df.index)


def price_sma(df, n):
    return (df.c > sma(df.c, n)).astype(float)


def sma_cross(df, fast, slow):
    return (sma(df.c, fast) > sma(df.c, slow)).astype(float)


def donchian(df, n, m):
    return hold(df.c >= df.h.rolling(n).max().shift(1), df.c <= df.l.rolling(m).min().shift(1))


def tsmom(df, lookback):
    return (df.c / df.c.shift(lookback) - 1 > 0).astype(float)


def macd(df, trend_filter):
    m = ema(df.c, 12) - ema(df.c, 26)
    pos = m > ema(m, 9)
    if trend_filter:
        pos &= df.c > sma(df.c, 200)
    return pos.astype(float)


def rsi2(df, threshold):
    trend = df.c > sma(df.c, 200)
    return hold((rsi(df.c, 2) < threshold) & trend, df.c > sma(df.c, 5))


def bollinger(df, k):
    mid, sd = sma(df.c, 20), df.c.rolling(20).std()
    return hold((df.c < mid - k * sd) & (df.c > sma(df.c, 200)), df.c > mid)


def breakout_52w(df, exit_n):
    return hold(df.c >= df.h.rolling(YEAR).max().shift(1), df.c < sma(df.c, exit_n))


def chandelier(df, mult):
    a, hh = atr(df, 22), df.h.rolling(22).max()
    return hold((df.c > ema(df.c, 50)) & (df.c >= df.h.rolling(20).max().shift(1)), df.c < hh - mult * a)


# long/short versions: short when the long rule says "out"
def price_sma_ls(df, n):
    return np.sign(df.c - sma(df.c, n)).fillna(0.0)


def sma_cross_ls(df, fast, slow):
    return np.sign(sma(df.c, fast) - sma(df.c, slow)).fillna(0.0)


def tsmom_ls(df, lookback):
    return np.sign(df.c / df.c.shift(lookback) - 1).fillna(0.0)


def donchian_ls(df, n, m):
    hi_n, lo_n = df.h.rolling(n).max().shift(1), df.l.rolling(n).min().shift(1)
    hi_m, lo_m = df.h.rolling(m).max().shift(1), df.l.rolling(m).min().shift(1)
    return hold_ls(df.c >= hi_n, df.c <= lo_m, df.c <= lo_n, df.c >= hi_m)


def rsi2_ls(df, threshold):
    r, trend, s5 = rsi(df.c, 2), sma(df.c, 200), sma(df.c, 5)
    return hold_ls((r < threshold) & (df.c > trend), df.c > s5, (r > 100 - threshold) & (df.c < trend), df.c < s5)


# ---------- rotation strategies: (dict of all prices) -> DataFrame of positions ----------
NON_STOCKS = {"OMXS30", "SPX", "NDX100", "GOLD", "SILVER", "COPPER", "BRENT"}
DUAL_MOMENTUM_UNIVERSE = ("OMXS30", "SPX", "NDX100", "GOLD")


def closes(prices: dict[str, pd.DataFrame]) -> pd.DataFrame:
    return pd.DataFrame({k: v.c for k, v in prices.items()}).sort_index().ffill()


def xs_momentum(prices, lookback, top):
    """Each month hold the `top` stocks with the best return over `lookback` days, if that return is positive."""
    c = closes({k: v for k, v in prices.items() if k not in NON_STOCKS})
    mom = c / c.shift(lookback) - 1
    month_end = c.index.to_series().groupby(c.index.to_period("M")).transform("max") == c.index.to_series()
    pos = pd.DataFrame(np.nan, index=c.index, columns=c.columns)
    for d in c.index[month_end.to_numpy()]:
        m = mom.loc[d].dropna()
        winners = m[m > 0].nlargest(top).index
        pos.loc[d] = 0.0
        pos.loc[d, winners] = 1.0
    return pos.ffill().fillna(0.0)


def mom_12_1(prices, top, lookback=252, skip=21):
    """Momentum 12-1 (Jegadeesh & Titman 1993): at each month end hold, in equal parts, the `top`
    stocks with the best return from `lookback` to `skip` bars ago. The latest month is left out,
    as in the literature, because single months tend to reverse.

    Only stocks that traded that day and had a real price at both ends of the window are ranked
    (a delisted stock's carried-forward price must not count)."""
    raw = pd.DataFrame({k: v.c for k, v in prices.items() if k not in NON_STOCKS}).sort_index()
    mom = raw.shift(skip) / raw.shift(lookback) - 1
    pos = pd.DataFrame(np.nan, index=raw.index, columns=raw.columns)
    for d in month_ends(raw.index):
        m = mom.loc[d][raw.loc[d].notna()].dropna()
        pos.loc[d] = 0.0
        if len(m) >= top:
            pos.loc[d, m.nlargest(top).index] = 1.0
    return pos.ffill().fillna(0.0)


def low_vol(prices, lookback, share=0.2):
    """Low volatility (Blitz & van Vliet 2007; Baker, Bradley & Wurgler 2011): at each month end hold,
    in equal parts, the `share` of the stocks whose daily returns varied least over `lookback` days.

    Only stocks that traded that day and have at least 90 % of the window in real prices are ranked:
    a delisted stock's carried-forward price would otherwise look perfectly calm."""
    raw = pd.DataFrame({k: v.c for k, v in prices.items() if k not in NON_STOCKS}).sort_index()
    rets = raw.pct_change(fill_method=None)
    vol = rets.rolling(lookback, min_periods=int(lookback * 0.9)).std()
    pos = pd.DataFrame(np.nan, index=raw.index, columns=raw.columns)
    for d in month_ends(raw.index):
        v = vol.loc[d][raw.loc[d].notna()].dropna()
        pos.loc[d] = 0.0
        if len(v) >= 5:
            pos.loc[d, v.nsmallest(max(1, int(round(len(v) * share)))).index] = 1.0
    return pos.ffill().fillna(0.0)


def month_ends(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    s = index.to_series()
    return index[(s.groupby(index.to_period("M")).transform("max") == s).to_numpy()]


def dual_momentum(prices, lookback):
    """Antonacci's dual momentum: each month hold the index/gold with the best return over
    `lookback` days (relative momentum), but only if that return is positive (absolute
    momentum); otherwise stay in cash."""
    universe = {k: v for k, v in prices.items() if k in DUAL_MOMENTUM_UNIVERSE}
    if not universe:  # none of the indices in the data: always in cash
        return pd.DataFrame(index=closes(prices).index)
    c = closes(universe)
    mom = c / c.shift(lookback) - 1
    pos = pd.DataFrame(np.nan, index=c.index, columns=c.columns)
    for d in month_ends(c.index):
        m = mom.loc[d].dropna()
        pos.loc[d] = 0.0
        if len(m) and m.max() > 0:
            pos.loc[d, m.idxmax()] = 1.0
    return pos.ffill().fillna(0.0)


FAMILIES = {
    "buy_hold": dict(name="Köp och behåll", desc="Äger instrumentet hela tiden (jämförelse)", term="Lång",
                     fn=buy_hold, grid=[{}]),
    "price_sma": dict(name="Pris över medelvärde", desc="Äger när priset ligger över sitt glidande medelvärde (Faber)",
                      term="Lång", fn=price_sma, grid=[{"n": n} for n in (50, 100, 200)]),
    "sma_cross": dict(name="Medelvärdeskorsning", desc="Äger när det korta medelvärdet ligger över det långa (golden cross)",
                      term="Medel–lång", fn=sma_cross, grid=[{"fast": f, "slow": s} for f, s in ((10, 50), (20, 100), (50, 200))]),
    "donchian": dict(name="Donchian-utbrott", desc="Köper nytt N-dagarshögsta, säljer vid M-dagarslägsta (Turtle)",
                     term="Medel", fn=donchian, grid=[{"n": n, "m": m} for n, m in ((20, 10), (55, 20), (100, 50))]),
    "tsmom": dict(name="Tidsseriemomentum", desc="Äger när avkastningen över perioden är positiv",
                  term="Medel–lång", fn=tsmom, grid=[{"lookback": n} for n in (63, 126, 252)]),
    "macd": dict(name="MACD", desc="Äger när MACD ligger över signallinjen, ev. bara över 200-dagars",
                 term="Kort–medel", fn=macd, grid=[{"trend_filter": f} for f in (False, True)]),
    "rsi2": dict(name="RSI(2) rekyl", desc="Köper kraftigt översålt i upptrend, säljer över 5-dagars (Connors)",
                 term="Kort", fn=rsi2, grid=[{"threshold": t} for t in (5, 10, 20)]),
    "bollinger": dict(name="Bollinger-rekyl", desc="Köper under nedre bandet i upptrend, säljer vid mittlinjen",
                      term="Kort", fn=bollinger, grid=[{"k": k} for k in (2.0, 2.5)]),
    "breakout_52w": dict(name="52-veckorshögsta", desc="Köper nytt årshögsta, säljer under medelvärdet",
                         term="Medel–lång", fn=breakout_52w, grid=[{"exit_n": n} for n in (20, 50)]),
    "chandelier": dict(name="Trend med ATR-stop", desc="Köper utbrott i upptrend, följer med en stop 2,5–3,5 ATR under toppen",
                       term="Medel", fn=chandelier, grid=[{"mult": m} for m in (2.5, 3.5)]),
    "price_sma_ls": dict(name="Pris mot medelvärde, köp/blanka", desc="Köpt över medelvärdet, blankad under", term="Lång",
                         short=True, fn=price_sma_ls, grid=[{"n": n} for n in (50, 100, 200)]),
    "sma_cross_ls": dict(name="Medelvärdeskorsning, köp/blanka", desc="Köpt när korta medelvärdet ligger över det långa, blankad annars",
                         term="Medel–lång", short=True, fn=sma_cross_ls, grid=[{"fast": f, "slow": s} for f, s in ((20, 100), (50, 200))]),
    "tsmom_ls": dict(name="Tidsseriemomentum, köp/blanka", desc="Köpt efter uppgång, blankad efter nedgång (managed futures/CTA)",
                     term="Medel–lång", short=True, fn=tsmom_ls, grid=[{"lookback": n} for n in (63, 126, 252)]),
    "donchian_ls": dict(name="Donchian, köp/blanka", desc="Köper nytt högsta och blankar nytt lägsta (Turtle åt båda håll)",
                        term="Medel", short=True, fn=donchian_ls, grid=[{"n": n, "m": m} for n, m in ((20, 10), (55, 20))]),
    "rsi2_ls": dict(name="RSI(2), köp/blanka", desc="Köper översålt i upptrend, blankar överköpt i nedtrend (kort sikt)",
                    term="Kort", short=True, fn=rsi2_ls, grid=[{"threshold": t} for t in (5, 10)]),
    "dual_momentum": dict(name="Dubbelt momentum", desc="Äger varje månad det av OMXS30, S&P 500, Nasdaq 100 och guld som gått bäst, om uppgången är positiv — annars kontant (Antonacci)",
                          term="Medel–lång", fn=dual_momentum, portfolio=True,
                          grid=[{"lookback": lb} for lb in (126, 252)]),
    # volatility targeting of the whole portfolio on established trend rules (standard settings, one variant each)
    "vt_price_sma": dict(name="Faber, volatilitetsstyrd", desc="Över 200-dagars medelvärde; hela portföljen skalas mot 15 % årlig volatilitet (max 150 %)",
                         term="Lång", fn=price_sma, grid=[{"n": 200}], vol_target=True),
    "vt_donchian": dict(name="Donchian, volatilitetsstyrd", desc="Turtle 55/20; hela portföljen skalas mot 15 % årlig volatilitet (max 150 %)",
                        term="Medel", fn=donchian, grid=[{"n": 55, "m": 20}], vol_target=True),
    "vt_chandelier": dict(name="ATR-stop, volatilitetsstyrd", desc="Trend med stop 3 ATR under toppen; portföljen skalas mot 15 % årlig volatilitet (max 150 %)",
                          term="Medel", fn=chandelier, grid=[{"mult": 3.0}], vol_target=True),
    "vt_tsmom": dict(name="Tidsseriemomentum, volatilitetsstyrd", desc="12-månadersmomentum; portföljen skalas mot 15 % årlig volatilitet (Moskowitz m.fl.)",
                     term="Medel–lång", fn=tsmom, grid=[{"lookback": 252}], vol_target=True),
    "mom_12_1": dict(name="Momentum 12–1 (rotation)", desc="Äger varje månad, lika viktat, de 5 eller 10 aktier som gått bäst från 12 till 1 månad sedan (Jegadeesh & Titman)",
                     term="Medel–lång", fn=mom_12_1, portfolio=True, grid=[{"top": k} for k in (5, 10)]),
    "low_vol": dict(name="Låg volatilitet (rotation)", desc="Äger varje månad, lika viktat, den femtedel av aktierna som svängt minst senaste kvartalet/året (Blitz & van Vliet; Baker m.fl.)",
                    term="Lång", fn=low_vol, portfolio=True, grid=[{"lookback": lb} for lb in (63, 252)]),
    "xs_momentum": dict(name="Relativ styrka (rotation)", desc="Äger varje månad de aktier som gått bäst senaste halvåret/året, om uppgången är positiv",
                        term="Medel–lång", fn=xs_momentum, portfolio=True,
                        grid=[{"lookback": lb, "top": k} for lb in (126, 252) for k in (5, 10)]),
}


# Weekly bars, ten years: the long-horizon strategies with their grids in weeks.
# Short-term strategies tuned for daily bars (RSI(2), Bollinger, ATR stop, 52-week high) are left out.
def _weekly(key: str, grid: list[dict], **changes) -> dict:
    return {**FAMILIES[key], **changes, "grid": grid}


WEEKLY_FAMILIES = {
    "buy_hold": _weekly("buy_hold", [{}]),
    "price_sma": _weekly("price_sma", [{"n": n} for n in (20, 43)],
                         desc="Äger när priset ligger över sitt medelvärde (Faber: 10 månader ≈ 43 veckor)"),
    "sma_cross": _weekly("sma_cross", [{"fast": 4, "slow": 20}, {"fast": 10, "slow": 40}],
                         desc="Äger när det korta medelvärdet ligger över det långa (10/40 veckor ≈ 50/200 dagar)"),
    "tsmom": _weekly("tsmom", [{"lookback": n} for n in (26, 52)], desc="Äger när avkastningen senaste 6 eller 12 månaderna är positiv"),
    "donchian": _weekly("donchian", [{"n": 4, "m": 4}, {"n": 20, "m": 10}],
                        desc="Köper nytt N-veckorshögsta, säljer vid M-veckorslägsta (Donchians 4-veckorsregel)"),
    "macd": _weekly("macd", [{"trend_filter": False}], desc="Äger när MACD (12/26/9 veckor) ligger över signallinjen"),
    "mom_12_1": _weekly("mom_12_1", [{"top": k, "lookback": 52, "skip": 4} for k in (5, 10)],
                        desc="Äger varje månad, lika viktat, de 5 eller 10 aktier som gått bäst från 52 till 4 veckor sedan"),
    "low_vol": _weekly("low_vol", [{"lookback": lb} for lb in (13, 52)],
                       desc="Äger varje månad, lika viktat, den femtedel av aktierna som svängt minst senaste kvartalet/året (veckoavkastning)"),
    "xs_momentum": _weekly("xs_momentum", [{"lookback": lb, "top": k} for lb in (26, 52) for k in (5, 10)],
                           desc="Äger varje månad de aktier som gått bäst senaste halvåret/året, om uppgången är positiv"),
    "dual_momentum": _weekly("dual_momentum", [{"lookback": lb} for lb in (26, 52)],
                             desc="Äger varje månad det av OMXS30, S&P 500, Nasdaq 100 och guld som gått bäst senaste halvåret/året, om uppgången är positiv — annars kontant (Antonacci)"),
    "price_sma_ls": _weekly("price_sma_ls", [{"n": 43}], desc="Köpt över 43-veckorsmedelvärdet, blankad under"),
    "tsmom_ls": _weekly("tsmom_ls", [{"lookback": n} for n in (26, 52)], desc="Köpt efter uppgång, blankad efter nedgång (6 eller 12 månader)"),
    "vt_price_sma": _weekly("vt_price_sma", [{"n": 43}], desc="Över 43-veckorsmedelvärdet; portföljen skalas mot 15 % årlig volatilitet (max 150 %)"),
    "vt_donchian": _weekly("vt_donchian", [{"n": 20, "m": 10}], desc="Donchian 20/10 veckor; portföljen skalas mot 15 % årlig volatilitet (max 150 %)"),
    "vt_tsmom": _weekly("vt_tsmom", [{"lookback": 52}], desc="12-månadersmomentum; portföljen skalas mot 15 % årlig volatilitet (Moskowitz m.fl.)"),
}


# ---------- evaluation ----------
def load_prices(data_dir: Path, series: str = "day") -> dict[str, pd.DataFrame]:
    """Shares, indices and commodities from daily.json. Currencies are left out: the strategies here
    are built for markets with a long-run upward drift, and a currency pair has none."""
    d = json.loads((data_dir / "daily.json").read_text(encoding="utf-8"))
    out = {}
    for sym, x in d["symbols"].items():
        if x.get("kind") == "fx":
            continue
        s = x.get("series", {}).get(series)
        if not s or len(s["c"]) < 60:
            continue
        idx = pd.to_datetime(s["t"], unit="s")
        df = pd.DataFrame({"o": s["o"], "h": s["h"], "l": s["l"], "c": s["c"]}, index=idx, dtype=float).dropna()
        out[sym] = df[~df.index.duplicated()]
    return out


# ---------- a universe without hindsight: current and former OMXS30 members ----------
OMXS30_FILE = Path(__file__).resolve().parent.parent / "config" / "lab_omxs30.csv"
OMXS30_HISTORY = "10y"
OMXS30_MAX_AGE_H = 20  # the cached prices are refetched once a day


def load_member_list(path: Path = OMXS30_FILE) -> list[dict]:
    """Rows of config/lab_omxs30.csv: sym, name, yahoo (empty when no prices exist), status
    (nuvarande / tidigare / avnoterad)."""
    import csv
    with path.open(encoding="utf-8", newline="") as f:
        return [r for r in csv.DictReader(f) if r["sym"] and not r["sym"].startswith("#")]


def frames_to_json(prices: dict[str, pd.DataFrame]) -> dict:
    return {s: {"t": [int(t.timestamp()) for t in df.index], **{k: [None if pd.isna(x) else round(float(x), 4) for x in df[k]] for k in "ohlc"}}
            for s, df in prices.items()}


def frames_from_json(d: dict) -> dict[str, pd.DataFrame]:
    out = {}
    for s, x in d.items():
        df = pd.DataFrame({k: x[k] for k in "ohlc"}, index=pd.to_datetime(x["t"], unit="s"), dtype=float).dropna()
        if len(df) >= 60:
            out[s] = df[~df.index.duplicated()]
    return out


def fetch_members(rows: list[dict], yf, period: str = OMXS30_HISTORY) -> dict[str, pd.DataFrame]:
    """Daily, dividend-adjusted bars for every row that has prices on Yahoo."""
    tick = {r["yahoo"]: r["sym"] for r in rows if r.get("yahoo")}
    data = yf.download(list(tick), interval="1d", period=period, group_by="ticker", auto_adjust=True,
                       threads=True, progress=False)
    out = {}
    for y, sym in tick.items():
        try:
            df = data[y] if len(tick) > 1 else data
        except KeyError:
            continue
        df = df.rename(columns={"Open": "o", "High": "h", "Low": "l", "Close": "c"})[["o", "h", "l", "c"]].dropna()
        if len(df) >= 60:
            df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
            out[sym] = df
    return out


def member_prices(data_dir: Path, rows: list[dict], yf=None, now: datetime | None = None,
                  cache_name: str = "lab_omxs30_prices.json", period: str = OMXS30_HISTORY) -> dict[str, pd.DataFrame]:
    """Prices for a list of its own (OMXS30 members, the GTAA assets), cached in data/ and refetched once a day."""
    cache = data_dir / cache_name
    now = now or datetime.now(timezone.utc)
    old = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else None
    fresh = old and (now - datetime.fromisoformat(old["fetched"])).total_seconds() < OMXS30_MAX_AGE_H * 3600
    if not fresh:
        try:
            if yf is None:
                import yfinance as yf  # noqa: F811
            got = fetch_members(rows, yf, period)
            if got:
                old = {"fetched": now.isoformat(timespec="seconds"), "prices": frames_to_json(got)}
                cache.write_text(json.dumps(old, separators=(",", ":")), encoding="utf-8")
        except Exception as e:  # keep the cached prices when the fetch fails
            print(f"{cache_name}: kunde inte hämta kurser ({e})")
    return frames_from_json(old["prices"]) if old else {}


def run_members(prices: dict[str, pd.DataFrame], rows: list[dict], cost_pct: float = COST_PCT) -> dict:
    """The daily lab on the member list, with an account of who is in it and who is missing."""
    res = run(prices, cost_pct)
    status = {r["sym"]: r["status"] for r in rows}
    res["members"] = {
        "with_prices": sorted(prices), "former": sorted(s for s in prices if status.get(s) == "tidigare"),
        "missing": [{"sym": r["sym"], "name": r["name"], "status": r["status"]} for r in rows if r["sym"] not in prices],
    }
    return res


# ---------- trend across asset classes (Faber GTAA) ----------
GTAA_FILE = Path(__file__).resolve().parent.parent / "config" / "lab_gtaa.csv"
GTAA_HISTORY = "20y"  # back to 2006: includes the 2008 crisis


def faber_monthly(df: pd.DataFrame, months: int) -> pd.Series:
    """Faber (2007): hold the asset for the next month when its month-end close is above the average of
    the last `months` month-end closes; otherwise cash. Each asset keeps its own equal share."""
    c = df.c
    me = c.loc[month_ends(c.index)]
    sma = me.rolling(months, min_periods=months).mean()
    sig = (me > sma).astype(float).where(sma.notna(), 0.0)
    return sig.reindex(c.index).ffill().fillna(0.0)


GTAA_FAMILIES = {
    "buy_hold": dict(FAMILIES["buy_hold"], desc="Äger alla fem tillgångsslagen med lika vikt hela tiden (jämförelse)"),
    "faber_gtaa": dict(name="Faber GTAA", desc="Varje tillgångsslag (1/5) ägs bara när månadsstängningen ligger över 10- eller 12-månaders medelvärdet, annars kontant (Faber 2007)",
                       term="Lång", fn=faber_monthly, grid=[{"months": 10}, {"months": 12}]),
    "price_sma": dict(FAMILIES["price_sma"], grid=[{"n": 200}], desc="Samma idé med dagliga signaler: över 200-dagars medelvärdet"),
    "tsmom": dict(FAMILIES["tsmom"], grid=[{"lookback": 252}], desc="Äger tillgången när avkastningen senaste 12 månaderna är positiv (Moskowitz m.fl.)"),
}


def run_gtaa(prices: dict[str, pd.DataFrame], rows: list[dict], cost_pct: float = COST_PCT) -> dict:
    """The lab on the five asset classes, with which assets and since when."""
    res = run(prices, cost_pct, GTAA_FAMILIES)
    names = {r["sym"]: (r["name"], r.get("klass", "")) for r in rows}
    res["assets"] = [{"sym": s, "name": names.get(s, (s, ""))[0], "klass": names.get(s, (s, ""))[1],
                      "from": str(prices[s].index[0].date())} for s in sorted(prices)]
    res["missing_assets"] = [r["sym"] for r in rows if r["sym"] not in prices]
    return res


# ---------- timing an index: volatility management, turn of the month, IBS ----------
TIMING_FILE = Path(__file__).resolve().parent.parent / "config" / "lab_timing.csv"
TIMING_HISTORY = "max"  # as far back as Yahoo goes: 2000–02 and 2008 included


def vol_managed(df: pd.DataFrame, lookback: int, max_lev: float) -> pd.Series:
    """Moreira & Muir (2017): exposure = the index's typical volatility / its recent volatility, so more
    in calm markets and less in turbulent ones, at most `max_lev`. 'Typical' is the median of all
    volatility measured before (no look-ahead). Rebalanced weekly; full exposure until a year of data."""
    r = df.c.pct_change()
    vol = r.rolling(lookback, min_periods=lookback).std()
    typical = vol.expanding(min_periods=252).median()
    pos = (typical / vol).clip(upper=max_lev)
    pos = pos.where(pd.Series(np.arange(len(pos)) % 5 == 0, index=pos.index)).ffill()
    return pos.fillna(1.0)


def turn_of_month(df: pd.DataFrame, before: int, after: int) -> pd.Series:
    """Ariel (1987), Lakonishok & Smidt (1988), McConnell & Xu (2008): own the index only over the
    last `before` trading days of a month and the first `after` of the next; cash otherwise.
    The calendar is known in advance, so the position is set the day before each window day."""
    idx = df.index
    month = pd.Series(idx.to_period("M"), index=idx)
    k_start = month.groupby(month).cumcount()
    k_end = month.groupby(month).cumcount(ascending=False)
    window = (k_end < before) | (k_start < after)
    return window.shift(-1).fillna(False).astype(float)


def ibs(df: pd.DataFrame, low: float, high: float, trend: bool) -> pd.Series:
    """Internal bar strength = (close - low) / (high - low): buy a close near the day's low (< low),
    sell a close near the day's high (> high); optionally only above the 200-day average."""
    rng = (df.h - df.l).replace(0, np.nan)
    x = (df.c - df.l) / rng
    entry = x < low
    if trend:
        entry &= df.c > sma(df.c, 200)
    return hold(entry, x > high)


TIMING_FAMILIES = {
    "buy_hold": dict(FAMILIES["buy_hold"], desc="Äger indexet hela tiden (jämförelse)"),
    "price_sma": dict(FAMILIES["price_sma"], grid=[{"n": 200}], desc="Äger indexet bara över sitt 200-dagars medelvärde (Faber)"),
    "vol_managed": dict(name="Volatilitetsstyrt index", desc="Mer i index när det är lugnt, mindre när det svänger: exponering = normal volatilitet / senaste volatiliteten, uppdateras varje vecka (Moreira & Muir 2017)",
                        term="Lång", fn=vol_managed, grid=[{"lookback": lb, "max_lev": ml} for lb in (21, 63) for ml in (1.0, 1.5)]),
    "turn_of_month": dict(name="Månadsskiftet", desc="Äger indexet bara kring månadsskiftet: sista dagen(arna) i månaden och de första i nästa, annars kontant (Lakonishok & Smidt; McConnell & Xu)",
                          term="Kort", fn=turn_of_month, grid=[{"before": b, "after": a} for b, a in ((1, 3), (2, 4))]),
    "ibs": dict(name="IBS-rekyl", desc="Köper när indexet stänger nära dagens lägsta, säljer när det stänger nära dagens högsta, ev. bara över 200-dagars",
                term="Kort", fn=ibs, grid=[{"low": lo, "high": hi, "trend": t} for lo, hi in ((0.2, 0.8), (0.1, 0.9)) for t in (False, True)]),
    "rsi2": dict(FAMILIES["rsi2"]),
}


def run_timing(prices: dict[str, pd.DataFrame], rows: list[dict], cost_pct: float = COST_PCT) -> dict:
    """The lab on the broad indices: can timing beat owning the index, per unit of risk?"""
    res = run(prices, cost_pct, TIMING_FAMILIES)
    names = {r["sym"]: r["name"] for r in rows}
    res["assets"] = [{"sym": s, "name": names.get(s, s), "from": str(prices[s].index[0].date())} for s in sorted(prices)]
    res["missing_assets"] = [r["sym"] for r in rows if r["sym"] not in prices]
    return res


def strategy_returns(prices: dict[str, pd.DataFrame], fn, params: dict, cost_pct: float = COST_PCT, rotation: bool = False,
                     ppy: int = YEAR):
    """Daily returns per instrument (columns) and positions, trading at the close after the signal.

    Per-instrument strategies give each instrument an equal share of the capital (cash when out).
    Rotation strategies split the capital over the instruments they hold.
    """
    if rotation:
        c = closes(prices)
        pos = fn(prices, **params).reindex(index=c.index, columns=c.columns).fillna(0.0)
        held = pos.sum(axis=1).replace(0, np.nan)
        w = pos.div(held, axis=0).fillna(0.0) * c.shape[1]  # so the equal-weight mean gives 1/held each
        r = c.pct_change().fillna(0.0)
        turn = w.diff().abs().fillna(w.abs())
        return w.shift(1).fillna(0.0) * r - turn.shift(1).fillna(0.0) * cost_pct / 100 / 2, pos
    rets, poss = {}, {}
    for sym, df in prices.items():
        pos = fn(df, **params).reindex(df.index).fillna(0.0)
        r = df.c.pct_change().fillna(0.0)
        turn = pos.diff().abs().fillna(pos.abs())
        held = pos.shift(1).fillna(0.0)
        short_cost = (held < 0) * SHORT_COST_PCT_YEAR / 100 / ppy
        lev_cost = (held.abs() - 1).clip(lower=0) * LEVERAGE_COST_PCT_YEAR / 100 / ppy
        rets[sym] = held * r - turn.shift(1).fillna(0.0) * cost_pct / 100 / 2 - short_cost - lev_cost
        poss[sym] = pos
    return pd.DataFrame(rets), pd.DataFrame(poss)


def portfolio(rets: pd.DataFrame) -> pd.Series:
    """Equal weight across the instruments that have data that day."""
    return rets.mean(axis=1, skipna=True).fillna(0.0)


def portfolio_vol_target(r: pd.Series, pos: pd.DataFrame, ppy: int = YEAR, cost_pct: float = COST_PCT,
                         target: float = VOL_TARGET_PCT, max_lev: float = VOL_MAX_LEVERAGE) -> tuple[pd.Series, pd.Series]:
    """Scale a strategy's portfolio so its yearly volatility aims at `target` %, at most `max_lev` times.

    The scale is set from volatility measured up to the previous bar (3 months daily, 6 months weekly)
    and updated weekly. Invested capital above 100 % pays LEVERAGE_COST_PCT_YEAR; changing the scale
    pays the normal trading cost on the change. Returns (scaled returns, scale)."""
    window, every = (63, 5) if ppy == YEAR else (26, 1)
    vol = r.rolling(window, min_periods=window).std() * math.sqrt(ppy)
    scale = (target / 100 / vol).clip(upper=max_lev).shift(1)
    scale = scale.where(np.arange(len(scale)) % every == 0).ffill().fillna(1.0)
    invested = pos.abs().reindex(r.index).mean(axis=1).fillna(0.0).shift(1).fillna(0.0)
    lev_cost = (scale * invested - 1).clip(lower=0) * LEVERAGE_COST_PCT_YEAR / 100 / ppy
    rescale_cost = scale.diff().abs().fillna(0.0) * invested * cost_pct / 100 / 2
    return r * scale - lev_cost - rescale_cost, scale


def metrics(r: pd.Series, pos: pd.DataFrame | None = None, ppy: int = YEAR) -> dict:
    r = r.dropna()
    if len(r) < 20:
        return {}
    eq = (1 + r).cumprod()
    years = len(r) / ppy
    cagr = eq.iloc[-1] ** (1 / years) - 1 if eq.iloc[-1] > 0 else -1.0
    sd = r.std()
    out = {"cagr": cagr * 100, "sharpe": (r.mean() / sd * math.sqrt(ppy)) if sd > 0 else 0.0,
           "mdd": ((eq / eq.cummax()) - 1).min() * 100, "total": (eq.iloc[-1] - 1) * 100, "days": len(r)}
    # Calmar: yearly return per unit of the deepest fall (higher = less pain for the return)
    out["calmar"] = out["cagr"] / abs(out["mdd"]) if out["mdd"] < 0 else 0.0
    if pos is not None:
        p = pos.loc[r.index]
        out["exposure"] = float(p.abs().mean().mean() * 100)
        out["short"] = float((p < 0).mean().mean() * 100)
        out["trades_per_year"] = float((p.diff().clip(lower=0).sum().sum()) / max(p.shape[1], 1) / years)
    return {k: round(float(v), 3) for k, v in out.items()}


def trailing_score(r: pd.Series, past: slice, ppy: int) -> float:
    """Sharpe-like score over the last two years before a re-selection."""
    x = r.loc[past].iloc[-ppy * 2:]
    return x.mean() / x.std() if x.std() > 0 else -1e9


def walk_forward(candidates: list[tuple[str, dict, pd.Series]], index: pd.DatetimeIndex, start: int, step: int, ppy: int = YEAR):
    """Re-pick the candidate with the best Sharpe on data up to each step; trade it on the next step."""
    pieces, picks = [], []
    for a in range(start, len(index), step):
        b = min(a + step, len(index))
        past = slice(index[0], index[a - 1])
        score = lambda r: trailing_score(r, past, ppy)
        key, params, r = max(candidates, key=lambda c: score(c[2]))
        pieces.append(r.iloc[a:b])
        picks.append({"from": str(index[a].date()), "family": key, "params": params})
    return (pd.concat(pieces) if pieces else pd.Series(dtype=float)), picks


def walk_forward_combo(per_family: dict, index: pd.DatetimeIndex, start: int, step: int, ppy: int = YEAR, k: int = COMBO_SIZE):
    """Like walk_forward, but hold an equal-weight mix of the k families that scored best (each with its best
    parameters) instead of a single one. Spreading over several strategies is meant to avoid chasing one."""
    pieces, picks = [], []
    for a in range(start, len(index), step):
        b = min(a + step, len(index))
        past = slice(index[0], index[a - 1])
        best = []
        for key, runs in per_family.items():
            params, r, _ = max(runs, key=lambda x: trailing_score(x[1], past, ppy))
            best.append((trailing_score(r, past, ppy), key, params, r))
        top = sorted(best, key=lambda x: -x[0])[:k]
        pieces.append(pd.concat([x[3].iloc[a:b] for x in top], axis=1).mean(axis=1))
        picks.append({"from": str(index[a].date()), "members": [{"family": x[1], "params": x[2]} for x in top]})
    return (pd.concat(pieces) if pieces else pd.Series(dtype=float)), picks


def current_positions(fam: dict, params: dict, prices: dict[str, pd.DataFrame], scale: float = 1.0) -> dict[str, tuple[float, str]]:
    """Position per instrument at the last bar (times the portfolio scale for volatility-targeted
    strategies), and the date the position was taken."""
    out = {}
    rot = fam["fn"](prices, **params) if fam.get("portfolio") else None
    for sym, df in prices.items():
        if rot is not None:
            if sym not in rot.columns:
                continue
            pos = (rot[sym] > 0).astype(float).reindex(df.index).ffill().fillna(0)
        else:
            pos = fam["fn"](df, **params).reindex(df.index).fillna(0)
        sign = np.sign(pos)
        changes = sign.ne(sign.shift())
        out[sym] = (float(pos.iloc[-1]) * scale, str(changes[changes].index[-1].date()))
    return out


def run(prices: dict[str, pd.DataFrame], cost_pct: float = COST_PCT, families: dict | None = None, ppy: int = YEAR) -> dict:
    """Test all families on one price series set. Daily bars by default; weekly with WEEKLY_FAMILIES and ppy=WEEKS."""
    families = families or FAMILIES
    M = lambda r, pos=None: metrics(r, pos, ppy)
    per_family, all_cands, scale_now = {}, [], {}
    index = None
    for key, fam in families.items():
        runs = []
        for params in fam["grid"]:
            rets, pos = strategy_returns(prices, fam["fn"], params, cost_pct, fam.get("portfolio", False), ppy)
            r = portfolio(rets)
            if fam.get("vol_target"):
                r, scale = portfolio_vol_target(r, pos, ppy, cost_pct)
                scale_now[(key, json.dumps(params, sort_keys=True))] = float(scale.iloc[-1])
            index = r.index if index is None else index
            runs.append((params, r, pos))
        per_family[key] = runs
        all_cands += [(key, p, r) for p, r, _ in runs]
    n = len(index)
    split = int(n * .6)
    if ppy == YEAR:  # daily: one year before the first re-selection, then every half year
        start, step = max(min(YEAR, int(n * .4)), 60), max(min(126, n // 8), 20)
    else:  # weekly: two years before the first re-selection, then every half year
        start, step = max(min(2 * ppy, int(n * .4)), 20), max(min(ppy // 2, n // 8), 4)
    train, test = slice(index[0], index[split - 1]), slice(index[split], index[-1])

    fams = []
    for key, runs in per_family.items():
        fam = families[key]
        best = max(runs, key=lambda x: M(x[1].loc[train]).get("sharpe", -9))
        test_sharpes = [M(r.loc[test]).get("sharpe", 0) for _, r, _ in runs]
        wf_r, wf_picks = walk_forward([(key, p, r) for p, r, _ in runs], index, start, step, ppy)
        pos_best = best[2]
        fams.append({
            "id": key, "name": fam["name"], "desc": fam["desc"], "term": fam["term"], "configs": len(runs),
            "best": {"params": best[0], "train": M(best[1].loc[train], pos_best), "test": M(best[1].loc[test], pos_best)},
            "robust": {"share_positive": round(sum(s > 0 for s in test_sharpes) / len(test_sharpes), 2)},
            "wf": M(wf_r), "wf_last": wf_picks[-1]["params"] if wf_picks else best[0],
        })
    bh = next(f for f in fams if f["id"] == "buy_hold")
    for f in fams:
        f["robust"]["beats_bh_test"] = f["best"]["test"].get("sharpe", -9) > bh["best"]["test"].get("sharpe", 0)
        f["robust"]["ok"] = bool(f["robust"]["beats_bh_test"] and f["robust"]["share_positive"] >= .6 and f["id"] != "buy_hold")

    # champion: the walk-forward choice among all families and parameter sets
    champ_r, champ_picks = walk_forward(all_cands, index, start, step, ppy)
    last = champ_picks[-1] if champ_picks else {"family": "buy_hold", "params": {}}
    fam = families[last["family"]]
    signals = [{"sym": sym, "pos": int(np.sign(p)), "weight": round(p, 2), "since": since}
               for sym, (p, since) in current_positions(fam, last["params"], prices,
                                                        scale_now.get((last["family"], json.dumps(last["params"], sort_keys=True)), 1.0)).items()]

    # combination: equal-weight mix of the best COMBO_SIZE families
    combo_r, combo_picks = walk_forward_combo(per_family, index, start, step, ppy)
    ranked = sorted(per_family.items(), key=lambda kv: -max(M(r.loc[train]).get("sharpe", -9) for _, r, _ in kv[1]))
    static = []
    for key, runs in ranked[:COMBO_SIZE]:
        params, r, _ = max(runs, key=lambda x: M(x[1].loc[train]).get("sharpe", -9))
        static.append({"family": key, "params": params, "r": r})
    static_r = pd.concat([m["r"] for m in static], axis=1).mean(axis=1)
    members_now = combo_picks[-1]["members"] if combo_picks else [{"family": "buy_hold", "params": {}}]
    weights: dict[str, list] = {}
    for m in members_now:
        sc = scale_now.get((m["family"], json.dumps(m["params"], sort_keys=True)), 1.0)
        for sym, (p, _) in current_positions(families[m["family"]], m["params"], prices, sc).items():
            weights.setdefault(sym, []).append(p)
    combo_signals = [{"sym": sym, "weight": round(sum(v) / len(members_now), 2)} for sym, v in weights.items()]
    bh_r = per_family["buy_hold"][0][1]
    monthly = lambda r: [{"t": str(d.date()), "v": round(float(v), 4)} for d, v in (1 + r).cumprod().resample("ME").last().items()]
    return {
        "universe": len(prices), "cost_pct": cost_pct, "short_cost_pct_year": SHORT_COST_PCT_YEAR, "configs_tested": len(all_cands),
        "period": {"start": str(index[0].date()), "split": str(index[split].date()), "wf_start": str(index[start].date()), "end": str(index[-1].date())},
        "families": sorted(fams, key=lambda f: -f["wf"].get("sharpe", -9)),
        "bars": "week" if ppy == WEEKS else "day", "configs_per_family": {k: len(v["grid"]) for k, v in families.items()},
        "benchmark": {"train": bh["best"]["train"], "test": bh["best"]["test"], "wf": M(bh_r.iloc[start:])},
        "champion": {"family": last["family"], "name": fam["name"], "params": last["params"], "wf": M(champ_r),
                     "picks": champ_picks, "signals": sorted(signals, key=lambda s: (-abs(s["pos"]), -s["pos"], s["sym"]))},
        "vol_target": {"target_pct": VOL_TARGET_PCT, "max_leverage": VOL_MAX_LEVERAGE, "leverage_cost_pct_year": LEVERAGE_COST_PCT_YEAR,
                       "scale_now": {k: round(v, 2) for (k, _), v in scale_now.items()}},
        "combination": {"size": COMBO_SIZE, "wf": M(combo_r), "picks": combo_picks,
                        "members_now": [{**m, "name": families[m["family"]]["name"]} for m in members_now],
                        "train_members": [{"family": m["family"], "params": m["params"], "name": families[m["family"]]["name"]} for m in static],
                        "test": M(static_r.loc[test]),
                        "signals": sorted(combo_signals, key=lambda s: (-s["weight"], s["sym"]))},
        "curves": {"champion": monthly(champ_r), "combination": monthly(combo_r), "benchmark": monthly(bh_r.iloc[start:])},
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default="data")
    ap.add_argument("--cost", type=float, default=COST_PCT)
    a = ap.parse_args()
    data_dir = Path(a.data)
    prices = load_prices(data_dir)
    if len(prices) < 5:
        print("Strategilabb: för lite data")
        return 0
    res = run(prices, a.cost)
    weekly = load_prices(data_dir, "week")
    if len(weekly) >= 5:
        res["weekly"] = run(weekly, a.cost, WEEKLY_FAMILIES, WEEKS)
    rows = load_member_list()
    members = member_prices(data_dir, rows)
    if len(members) >= 5:
        res["omxs30"] = run_members(members, rows, a.cost)
    gtaa_rows = load_member_list(GTAA_FILE)
    assets = member_prices(data_dir, gtaa_rows, cache_name="lab_gtaa_prices.json", period=GTAA_HISTORY)
    if len(assets) >= 3:
        res["gtaa"] = run_gtaa(assets, gtaa_rows, a.cost)
    timing_rows = load_member_list(TIMING_FILE)
    idx = member_prices(data_dir, timing_rows, cache_name="lab_timing_prices.json", period=TIMING_HISTORY)
    if len(idx) >= 2:
        res["timing"] = run_timing(idx, timing_rows, a.cost)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out = data_dir / "lab.json"
    prev = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    history = prev.get("history", [])
    today = now[:10]
    history = [h for h in history if h["date"] != today] + [{
        "date": today, "champion": res["champion"]["family"], "params": res["champion"]["params"],
        "wf_sharpe": res["champion"]["wf"].get("sharpe"), "bh_sharpe": res["benchmark"]["wf"].get("sharpe"),
        "combo_sharpe": res["combination"]["wf"].get("sharpe"),
        **({"week_champion": res["weekly"]["champion"]["family"], "week_wf_sharpe": res["weekly"]["champion"]["wf"].get("sharpe"),
            "week_bh_sharpe": res["weekly"]["benchmark"]["wf"].get("sharpe")} if "weekly" in res else {})}]
    out.write_text(json.dumps({"part": "lab", "generated": now, **res, "history": history[-400:]}), encoding="utf-8")
    c = res["champion"]
    print(f"Strategilabb: {res['configs_tested']} varianter på {res['universe']} instrument; mästare: {c['name']} {c['params']}; "
          f"kombination: {', '.join(m['name'] for m in res['combination']['members_now'])}")
    if "weekly" in res:
        w = res["weekly"]
        print(f"Veckodata: {w['configs_tested']} varianter, {w['period']['start']} – {w['period']['end']}; mästare: {w['champion']['name']} {w['champion']['params']}")
    if "omxs30" in res:
        o = res["omxs30"]
        print(f"OMXS30 nuvarande och tidigare: {len(o['members']['with_prices'])} bolag ({len(o['members']['former'])} tidigare), "
              f"{len(o['members']['missing'])} saknar kurser; köp och behåll {o['benchmark']['wf'].get('cagr')} %/år, "
              f"mästare {o['champion']['name']} {o['champion']['wf'].get('cagr')} %/år")
    if "gtaa" in res:
        g = res["gtaa"]
        f = {x["id"]: x for x in g["families"]}["faber_gtaa"]
        print(f"Faber GTAA {g['period']['start']} – {g['period']['end']}: köp och behåll {g['benchmark']['wf'].get('cagr')} %/år "
              f"(största fall {g['benchmark']['wf'].get('mdd')} %), GTAA {f['wf'].get('cagr')} %/år (största fall {f['wf'].get('mdd')} %)")
    if "timing" in res:
        t = res["timing"]
        print(f"Indextiming {t['period']['start']} – {t['period']['end']}:")
        for f in t["families"]:
            print(f"  {f['name']}: omval {f['wf'].get('cagr')} %/år, Sharpe {f['wf'].get('sharpe')}, största fall {f['wf'].get('mdd')} %, "
                  f"Calmar {f['wf'].get('calmar')}; kontroll ({f['best']['params']}) {f['best']['test'].get('cagr')} %/år, "
                  f"Sharpe {f['best']['test'].get('sharpe')}, fall {f['best']['test'].get('mdd')} %")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
