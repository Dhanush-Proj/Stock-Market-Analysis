import csv
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from html import unescape as html_unescape
from html.parser import HTMLParser
import ipaddress
import json
import math
import re
import socket
import threading
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm, UserCreationForm
from django.core.mail import send_mail
from django.db import OperationalError
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
import yfinance as yf

from .models import FollowedCompany, PriceAlert, TradeLog, UserProfile


def get_user_profile(user):
    if not getattr(user, "is_authenticated", False):
        return None
    try:
        profile, _ = UserProfile.objects.get_or_create(user=user)
        return profile
    except OperationalError:
        return None


def _get_fx_rate(currency_code):
    code = (currency_code or "USD").upper()
    if code == "USD":
        return 1.0
    cache_key = ("fx_rate", code)
    cached = _get_cached(cache_key, ttl=300)
    if cached is not None:
        return cached

    pair = f"USD{code}=X"
    try:
        df = yf.download(tickers=pair, period="5d", interval="1d", progress=False, threads=False)
        if not df.empty:
            if hasattr(df.columns, "levels"):
                df.columns = df.columns.get_level_values(0)
            rate = float(df["Close"].dropna().iloc[-1])
            if math.isfinite(rate) and rate > 0:
                _set_cached(cache_key, rate)
                return rate
    except Exception:
        pass
    return 1.0


def _get_currency_context(user):
    profile = get_user_profile(user)
    code = (getattr(profile, "currency", None) or "USD").upper()
    if code not in UserProfile.CURRENCY_SYMBOLS:
        code = "USD"
    return {
        "currency_code": code,
        "currency_symbol": UserProfile.CURRENCY_SYMBOLS.get(code, "$"),
        "fx_rate": _get_fx_rate(code),
    }


def _format_large_number(val):
    if val is None:
        return "—"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num) or num <= 0:
        return "—"
    for suffix, divisor in [("T", 1e12), ("B", 1e9), ("M", 1e6)]:
        if num >= divisor:
            return f"{num / divisor:.2f}{suffix}"
    return f"{num:,.0f}"


def _fetch_fundamentals(ticker):
    sym = (ticker or "").strip().upper()
    if not sym:
        return {}
    cache_key = ("fundamentals", sym)
    cached = _get_cached(cache_key, ttl=300)
    if cached is not None:
        return cached

    data = {
        "market_cap": "—",
        "pe_ratio": "—",
        "week_52_high": None,
        "week_52_low": None,
        "dividend_yield": "—",
        "sector": "—",
    }
    try:
        info = yf.Ticker(sym).info or {}
        mc = info.get("marketCap")
        if mc:
            data["market_cap"] = _format_large_number(mc)
        pe = info.get("trailingPE") or info.get("forwardPE")
        if pe is not None and math.isfinite(float(pe)):
            data["pe_ratio"] = f"{float(pe):.2f}"
        hi52 = info.get("fiftyTwoWeekHigh")
        lo52 = info.get("fiftyTwoWeekLow")
        if hi52 is not None and math.isfinite(float(hi52)):
            data["week_52_high"] = round(float(hi52), 2)
        if lo52 is not None and math.isfinite(float(lo52)):
            data["week_52_low"] = round(float(lo52), 2)
        div = info.get("dividendYield")
        if div is not None and math.isfinite(float(div)):
            pct = float(div) * 100 if float(div) < 1 else float(div)
            data["dividend_yield"] = f"{pct:.2f}%"
        sector = info.get("sector") or info.get("quoteType")
        if sector:
            data["sector"] = str(sector)
    except Exception:
        pass

    _set_cached(cache_key, data)
    return data

_CACHE_LOCK = threading.Lock()
_STOCK_CACHE = {}
CACHE_TTL_SECONDS = 4
SIGNAL_CACHE_TTL_SECONDS = 60


def _get_cached(key, ttl=CACHE_TTL_SECONDS):
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _STOCK_CACHE.get(key)
        if entry and (now - entry[0]) < ttl:
            return entry[1]
    return None


def _set_cached(key, value):
    with _CACHE_LOCK:
        _STOCK_CACHE[key] = (time.monotonic(), value)


def search_tickers(request):
    query = request.GET.get("q", "").strip()
    if len(query) < 1:
        return JsonResponse({"results": []})

    try:
        search = yf.Search(query, max_results=10)
        results = [
            {
                "symbol": item.get("symbol"),
                "name": item.get("shortname") or item.get("longname") or item.get("symbol"),
                "exchange": item.get("exchDisp") or item.get("exchange") or "",
            }
            for item in search.quotes
            if item.get("symbol")
        ]
        return JsonResponse({"results": results})
    except Exception as e:
        print("yf.Search error:", e)
        return JsonResponse({"results": [], "error": str(e)})


def get_stock_payload(ticker="AAPL", period="1d", interval="1m", fx_rate=1.0, currency_code="USD", currency_symbol="$"):
    cache_key = ("stock", ticker.upper(), period, interval)
    base_payload = _get_cached(cache_key)
    if base_payload is None:
        df = yf.download(
            tickers=ticker,
            period=period,
            interval=interval,
            progress=False,
            prepost=True,
            threads=False,
        )
        if df.empty:
            return {"error": "No data found"}

        if hasattr(df.columns, "levels"):
            df.columns = df.columns.get_level_values(0)

        df = df.reset_index()
        time_col = "Datetime" if "Datetime" in df.columns else "Date"

        intraday_intervals = {"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h"}
        fmt = "%m-%d %H:%M" if interval in intraday_intervals else "%Y-%m-%d"

        latest = float(df["Close"].iloc[-1])
        first = float(df["Open"].iloc[0])
        change_pct = ((latest - first) / first) * 100 if first else 0.0

        sma20_series = df["Close"].rolling(20, min_periods=1).mean()
        sma50_series = df["Close"].rolling(50, min_periods=1).mean()

        base_payload = {
            "ticker": ticker.upper(),
            "latest_price": round(latest, 2),
            "high": round(float(df["High"].max()), 2),
            "low": round(float(df["Low"].min()), 2),
            "volume": int(df["Volume"].fillna(0).sum()),
            "change_pct": round(change_pct, 2),
            "timestamps": df[time_col].dt.strftime(fmt).tolist(),
            "prices": df["Close"].round(2).tolist(),
            "sma20": sma20_series.round(2).tolist(),
            "sma50": sma50_series.round(2).tolist(),
            "volumes": df["Volume"].fillna(0).astype(int).tolist(),
            "fundamentals": _fetch_fundamentals(ticker),
        }
        _set_cached(cache_key, base_payload)

    rate = fx_rate or 1.0
    fund = dict(base_payload.get("fundamentals", {}))
    if fund.get("week_52_high") is not None:
        fund["week_52_high"] = round(fund["week_52_high"] * rate, 2)
    if fund.get("week_52_low") is not None:
        fund["week_52_low"] = round(fund["week_52_low"] * rate, 2)

    return {
        "ticker": base_payload["ticker"],
        "latest_price": round(base_payload["latest_price"] * rate, 2),
        "high": round(base_payload["high"] * rate, 2),
        "low": round(base_payload["low"] * rate, 2),
        "volume": base_payload["volume"],
        "change_pct": base_payload["change_pct"],
        "timestamps": base_payload["timestamps"],
        "prices": [round(p * rate, 2) for p in base_payload["prices"]],
        "sma20": [round(p * rate, 2) for p in base_payload["sma20"]],
        "sma50": [round(p * rate, 2) for p in base_payload["sma50"]],
        "volumes": base_payload["volumes"],
        "fundamentals": fund,
        "currency_code": currency_code,
        "currency_symbol": currency_symbol,
    }


def dashboard(request):
    profile = get_user_profile(request.user)
    default_ticker = profile.default_ticker if profile and profile.default_ticker else "AAPL"
    default_period = profile.default_period if profile and profile.default_period else "1d"
    refresh_seconds = profile.refresh_interval_seconds if profile else 5
    curr = _get_currency_context(request.user)

    ticker = request.GET.get("ticker", default_ticker).strip().upper() or default_ticker
    period = request.GET.get("period", default_period).strip() or default_period
    default_interval = "1m" if period == "1d" else "1d"

    payload = get_stock_payload(
        ticker=ticker,
        period=period,
        interval=default_interval,
        fx_rate=curr["fx_rate"],
        currency_code=curr["currency_code"],
        currency_symbol=curr["currency_symbol"],
    )
    payload.setdefault("ticker", ticker)
    payload["period"] = period
    payload["refresh_interval_seconds"] = refresh_seconds
    payload.setdefault("currency_code", curr["currency_code"])
    payload.setdefault("currency_symbol", curr["currency_symbol"])
    return render(request, "dashboard/dashboard.html", payload)


def stock_api(request):
    ticker = request.GET.get("ticker", "AAPL")
    period = request.GET.get("period", "1d")
    default_interval = "1m" if period == "1d" else "1d"
    interval = request.GET.get("interval", default_interval)
    curr = _get_currency_context(request.user)
    return JsonResponse(
        get_stock_payload(
            ticker=ticker,
            period=period,
            interval=interval,
            fx_rate=curr["fx_rate"],
            currency_code=curr["currency_code"],
            currency_symbol=curr["currency_symbol"],
        )
    )


TOP_10_STOCKS = [
    ("AAPL", "Apple Inc."),
    ("MSFT", "Microsoft Corp."),
    ("NVDA", "NVIDIA Corp."),
    ("AMZN", "Amazon.com Inc."),
    ("GOOGL", "Alphabet Inc."),
    ("META", "Meta Platforms Inc."),
    ("TSLA", "Tesla Inc."),
    ("BRK-B", "Berkshire Hathaway"),
    ("AVGO", "Broadcom Inc."),
    ("JPM", "JPMorgan Chase & Co."),
]

CURATED_COMPANIES = TOP_10_STOCKS + [
    ("LLY", "Eli Lilly and Co."),
    ("V", "Visa Inc."),
    ("WMT", "Walmart Inc."),
    ("MA", "Mastercard Inc."),
    ("ORCL", "Oracle Corp."),
    ("NFLX", "Netflix Inc."),
    ("COST", "Costco Wholesale Corp."),
    ("XOM", "Exxon Mobil Corp."),
    ("UNH", "UnitedHealth Group"),
    ("PG", "Procter & Gamble Co."),
    ("JNJ", "Johnson & Johnson"),
    ("HD", "Home Depot Inc."),
    ("ABBV", "AbbVie Inc."),
    ("BAC", "Bank of America Corp."),
    ("CRM", "Salesforce Inc."),
    ("AMD", "Advanced Micro Devices"),
    ("KO", "Coca-Cola Co."),
    ("PEP", "PepsiCo Inc."),
    ("MRK", "Merck & Co. Inc."),
    ("CVX", "Chevron Corp."),
    ("ADBE", "Adobe Inc."),
    ("CSCO", "Cisco Systems Inc."),
    ("ACN", "Accenture plc"),
    ("TMO", "Thermo Fisher Scientific"),
    ("MCD", "McDonald's Corp."),
    ("ABT", "Abbott Laboratories"),
    ("DIS", "Walt Disney Co."),
    ("INTC", "Intel Corp."),
    ("QCOM", "Qualcomm Inc."),
    ("TXN", "Texas Instruments Inc."),
    ("IBM", "IBM Corp."),
    ("GE", "GE Aerospace"),
    ("CAT", "Caterpillar Inc."),
    ("GS", "Goldman Sachs Group"),
    ("MS", "Morgan Stanley"),
    ("WFC", "Wells Fargo & Co."),
    ("UBER", "Uber Technologies Inc."),
    ("NOW", "ServiceNow Inc."),
    ("INTU", "Intuit Inc."),
    ("AMAT", "Applied Materials Inc."),
    ("PLTR", "Palantir Technologies"),
    ("SHOP", "Shopify Inc."),
    ("TSM", "Taiwan Semiconductor"),
    ("ASML", "ASML Holding N.V."),
    ("NVO", "Novo Nordisk A/S"),
    ("SAP", "SAP SE"),
    ("SONY", "Sony Group Corp."),
    ("BABA", "Alibaba Group"),
    ("NKE", "Nike Inc."),
    ("BA", "Boeing Co."),
]

CURATED_NAME_MAP = dict(CURATED_COMPANIES)
_SYMBOL_NAME_CACHE = dict(CURATED_COMPANIES)
_DISCOVERY_PREFIXES = [chr(c) for c in range(ord("A"), ord("Z") + 1)] + [
    f"{chr(a)}{chr(b)}"
    for a in range(ord("A"), ord("Z") + 1)
    for b in range(ord("A"), ord("Z") + 1)
]


def _fetch_quotes_for_pairs(pairs):
    """Fetch intraday quotes for a list of (symbol, name) pairs with short TTL caching."""
    clean_pairs = []
    seen = set()
    for symbol, name in pairs:
        sym = (symbol or "").strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        resolved_name = name or _SYMBOL_NAME_CACHE.get(sym) or sym
        _SYMBOL_NAME_CACHE[sym] = resolved_name
        clean_pairs.append((sym, resolved_name))

    if not clean_pairs:
        return [], None

    cache_key = ("overview_batch", tuple(sym for sym, _ in clean_pairs))
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached, None

    tickers = [sym for sym, _ in clean_pairs]
    try:
        df = yf.download(
            tickers=" ".join(tickers),
            period="1d",
            interval="5m",
            progress=False,
            prepost=True,
            group_by="ticker",
            threads=True,
        )
    except Exception as e:
        return [], str(e)

    if df.empty:
        return [], "No live stock data available"

    stocks = []
    has_multi = hasattr(df.columns, "levels")
    top_level = set(df.columns.get_level_values(0)) if has_multi else set()

    for symbol, name in clean_pairs:
        try:
            if has_multi and symbol in top_level:
                sub = df[symbol].dropna(subset=["Close"])
            elif "Close" in df.columns and len(clean_pairs) == 1:
                sub = df.dropna(subset=["Close"])
            else:
                continue

            if sub.empty:
                continue

            latest = float(sub["Close"].iloc[-1])
            if not math.isfinite(latest):
                continue
            first_open = sub["Open"].dropna()
            first = float(first_open.iloc[0]) if not first_open.empty else latest
            if not math.isfinite(first) or first == 0:
                first = latest
            change = latest - first
            change_pct = ((latest - first) / first) * 100 if first else 0.0
            high_raw = float(sub["High"].max())
            low_raw = float(sub["Low"].min())
            high = high_raw if math.isfinite(high_raw) else latest
            low = low_raw if math.isfinite(low_raw) else latest
            volume = int(sub["Volume"].fillna(0).sum())

            stocks.append(
                {
                    "symbol": symbol,
                    "name": name,
                    "price": round(latest, 2),
                    "change": round(change, 2),
                    "change_pct": round(change_pct, 2),
                    "high": round(high, 2),
                    "low": round(low, 2),
                    "volume": volume,
                }
            )
        except Exception:
            continue

    if stocks:
        _set_cached(cache_key, stocks)
    return stocks, None


def _discover_companies_batch(cursor, limit, exclude_symbols):
    """Dynamically discover additional companies via yf.Search and fetch their quotes."""
    stocks = []
    seen = set(exclude_symbols)
    idx = max(0, cursor)
    attempts = 0

    while len(stocks) < limit and idx < len(_DISCOVERY_PREFIXES) and attempts < 4:
        prefix = _DISCOVERY_PREFIXES[idx]
        idx += 1
        attempts += 1

        try:
            search = yf.Search(prefix, max_results=25)
            candidates = []
            for item in search.quotes:
                sym = (item.get("symbol") or "").strip().upper()
                qtype = item.get("quoteType")
                if not sym or sym in seen:
                    continue
                if qtype and qtype != "EQUITY":
                    continue
                seen.add(sym)
                name = item.get("shortname") or item.get("longname") or sym
                candidates.append((sym, name))
        except Exception:
            continue

        if candidates:
            needed = limit - len(stocks)
            fetched, _ = _fetch_quotes_for_pairs(candidates[: max(needed * 2, needed)])
            stocks.extend(fetched[:needed])

    return stocks, idx, idx < len(_DISCOVERY_PREFIXES)


def get_overview_stocks_payload(offset=0, limit=10, cursor=0, exclude=None, symbols=None):
    if symbols:
        pairs = [(sym, _SYMBOL_NAME_CACHE.get(sym, sym)) for sym in symbols]
        stocks, err = _fetch_quotes_for_pairs(pairs)
        payload = {"stocks": stocks}
        if err and not stocks:
            payload["error"] = err
        return payload

    limit = max(1, min(limit, 50))
    offset = max(0, offset)

    if offset < len(CURATED_COMPANIES):
        batch = CURATED_COMPANIES[offset : offset + limit]
        stocks, err = _fetch_quotes_for_pairs(batch)
        next_offset = offset + len(batch)
        payload = {
            "stocks": stocks,
            "next_offset": next_offset,
            "next_cursor": cursor,
            "has_more": True,
        }
        if err and not stocks:
            payload["error"] = err
        return payload

    exclude_set = set(CURATED_NAME_MAP.keys())
    if exclude:
        exclude_set.update(exclude)

    stocks, next_cursor, has_more = _discover_companies_batch(
        cursor=cursor, limit=limit, exclude_symbols=exclude_set
    )
    return {
        "stocks": stocks,
        "next_offset": offset + len(stocks),
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


def overview(request):
    payload = get_overview_stocks_payload(offset=0, limit=10)
    profile = get_user_profile(request.user)
    payload["refresh_interval_seconds"] = profile.refresh_interval_seconds if profile else 5
    if request.user.is_authenticated:
        payload["followed_symbols"] = list(
            FollowedCompany.objects.filter(user=request.user).values_list("symbol", flat=True)
        )
    else:
        payload["followed_symbols"] = []
    return render(request, "overview.html", payload)


def overview_api(request):
    symbols_param = request.GET.get("symbols", "").strip()
    if symbols_param:
        symbols = [s.strip().upper() for s in symbols_param.split(",") if s.strip()][:200]
        return JsonResponse(get_overview_stocks_payload(symbols=symbols))

    try:
        offset = int(request.GET.get("offset", 0))
    except ValueError:
        offset = 0
    try:
        limit = int(request.GET.get("limit", 10))
    except ValueError:
        limit = 10
    try:
        cursor = int(request.GET.get("cursor", 0))
    except ValueError:
        cursor = 0

    exclude_param = request.GET.get("exclude", "")
    exclude = {s.strip().upper() for s in exclude_param.split(",") if s.strip()}

    return JsonResponse(
        get_overview_stocks_payload(
            offset=offset, limit=limit, cursor=cursor, exclude=exclude
        )
    )


def get_live_prices_for_symbols(symbols):
    clean_symbols = sorted({s.strip().upper() for s in symbols if s and s.strip()})
    if not clean_symbols:
        return {}

    cache_key = ("prices", tuple(clean_symbols))
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached

    prices = {}
    try:
        df = yf.download(
            tickers=" ".join(clean_symbols),
            period="1d",
            interval="5m",
            progress=False,
            prepost=True,
            group_by="ticker",
            threads=True,
        )
    except Exception:
        return prices

    if df.empty:
        return prices

    has_multi = hasattr(df.columns, "levels")
    top_level = set(df.columns.get_level_values(0)) if has_multi else set()

    for symbol in clean_symbols:
        try:
            if has_multi and symbol in top_level:
                sub = df[symbol].dropna(subset=["Close"])
            elif "Close" in df.columns and len(clean_symbols) == 1:
                sub = df.dropna(subset=["Close"])
            else:
                continue

            if not sub.empty:
                prices[symbol] = round(float(sub["Close"].iloc[-1]), 2)
        except Exception:
            continue

    if prices:
        _set_cached(cache_key, prices)
    return prices


def _to_epoch_ms(ts):
    dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=dt_timezone.utc)
    else:
        dt = dt.astimezone(dt_timezone.utc)
    return int(dt.timestamp() * 1000)


def _fetch_symbol_histories(symbols, period="1d", interval="1m"):
    clean_symbols = sorted({s.strip().upper() for s in symbols if s and s.strip()})
    if not clean_symbols:
        return {}

    cache_key = ("followed_history", tuple(clean_symbols), period, interval)
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached

    histories = {}
    try:
        df = yf.download(
            tickers=" ".join(clean_symbols),
            period=period,
            interval=interval,
            progress=False,
            prepost=True,
            group_by="ticker",
            threads=True,
        )
    except Exception:
        return histories

    if df.empty:
        return histories

    has_multi = hasattr(df.columns, "levels")
    top_level = set(df.columns.get_level_values(0)) if has_multi else set()

    for symbol in clean_symbols:
        try:
            if has_multi and symbol in top_level:
                sub = df[symbol].dropna(subset=["Close"])
            elif "Close" in df.columns and len(clean_symbols) == 1:
                sub = df.dropna(subset=["Close"])
            else:
                continue

            if sub.empty:
                continue

            points = []
            for idx, close_val in sub["Close"].items():
                val = float(close_val)
                if math.isfinite(val):
                    points.append((_to_epoch_ms(idx), round(val, 2)))
            points.sort(key=lambda item: item[0])
            if points:
                histories[symbol] = points
        except Exception:
            continue

    if histories:
        _set_cached(cache_key, histories)
    return histories


def _fetch_trade_signals(symbols):
    """Compute 30-day support (buy zone), resistance (sell target), and RSI for symbols."""
    clean_symbols = sorted({s.strip().upper() for s in symbols if s and s.strip()})
    if not clean_symbols:
        return {}

    cache_key = ("trade_signals", tuple(clean_symbols))
    cached = _get_cached(cache_key, ttl=SIGNAL_CACHE_TTL_SECONDS)
    if cached is not None:
        return cached

    signals = {}
    try:
        df = yf.download(
            tickers=" ".join(clean_symbols),
            period="1mo",
            interval="1d",
            progress=False,
            group_by="ticker",
            threads=True,
        )
    except Exception:
        return signals

    if df.empty:
        return signals

    has_multi = hasattr(df.columns, "levels")
    top_level = set(df.columns.get_level_values(0)) if has_multi else set()

    for symbol in clean_symbols:
        try:
            if has_multi and symbol in top_level:
                sub = df[symbol].dropna(subset=["Close"])
            elif "Close" in df.columns and len(clean_symbols) == 1:
                sub = df.dropna(subset=["Close"])
            else:
                continue

            closes = [float(v) for v in sub["Close"].tolist() if math.isfinite(float(v))]
            if len(closes) < 2:
                continue

            highs = [float(v) for v in sub["High"].dropna().tolist() if math.isfinite(float(v))]
            lows = [float(v) for v in sub["Low"].dropna().tolist() if math.isfinite(float(v))]

            high_30d = max(highs) if highs else max(closes)
            low_30d = min(lows) if lows else min(closes)
            span = max(high_30d - low_30d, 0.0)

            buy_price = round(low_30d + span * 0.25, 2)
            sell_price = round(low_30d + span * 0.80, 2)

            recent = closes[-15:]
            deltas = [recent[i] - recent[i - 1] for i in range(1, len(recent))]
            gains = [d for d in deltas if d > 0]
            losses = [-d for d in deltas if d < 0]
            avg_gain = sum(gains) / max(len(deltas), 1)
            avg_loss = sum(losses) / max(len(deltas), 1)
            if avg_loss == 0:
                rsi = 100.0 if avg_gain > 0 else 50.0
            else:
                rs = avg_gain / avg_loss
                rsi = 100.0 - (100.0 / (1.0 + rs))

            signals[symbol] = {
                "buy_price": buy_price,
                "sell_price": sell_price,
                "low_30d": round(low_30d, 2),
                "high_30d": round(high_30d, 2),
                "rsi": round(rsi, 1),
            }
        except Exception:
            continue

    if signals:
        _set_cached(cache_key, signals)
    return signals


def _get_platforms_for_symbol(symbol):
    """Return market label and recommended trading sites/platforms for buying or selling a symbol."""
    sym = (symbol or "").strip().upper()
    if sym.endswith(("-USD", "-EUR", "-GBP", "-BTC", "-USDT")):
        base = sym.split("-", 1)[0]
        return {
            "market": "Crypto",
            "platforms": [
                {"name": "Coinbase", "url": f"https://www.coinbase.com/price/{base.lower()}"},
                {"name": "Kraken", "url": f"https://www.kraken.com/prices/{base.lower()}"},
                {"name": "Robinhood", "url": f"https://robinhood.com/crypto/{base}"},
                {"name": "Binance", "url": f"https://www.binance.com/en/trade/{base}_USDT"},
            ],
        }
    if sym.endswith((".NS", ".BO")):
        base = sym.rsplit(".", 1)[0]
        return {
            "market": "India (NSE/BSE)",
            "platforms": [
                {"name": "Zerodha Kite", "url": "https://kite.zerodha.com/"},
                {"name": "Groww", "url": f"https://groww.in/search?q={base}"},
                {"name": "Upstox", "url": "https://upstox.com/"},
            ],
        }
    if sym.endswith(".L"):
        return {
            "market": "UK (LSE)",
            "platforms": [
                {"name": "Trading 212", "url": "https://www.trading212.com/"},
                {"name": "Interactive Brokers", "url": "https://www.interactivebrokers.com/"},
                {"name": "Hargreaves Lansdown", "url": "https://www.hl.co.uk/"},
            ],
        }
    if sym.endswith((".DE", ".PA", ".AS", ".MI", ".SW")):
        return {
            "market": "Europe",
            "platforms": [
                {"name": "Interactive Brokers", "url": "https://www.interactivebrokers.com/"},
                {"name": "DEGIRO", "url": "https://www.degiro.com/"},
                {"name": "Trading 212", "url": "https://www.trading212.com/"},
            ],
        }
    return {
        "market": "US Market",
        "platforms": [
            {
                "name": "Fidelity",
                "url": f"https://digital.fidelity.com/prgw/digital/research/quote/dashboard/summary?symbol={sym}",
            },
            {"name": "Robinhood", "url": f"https://robinhood.com/stocks/{sym}"},
            {"name": "Charles Schwab", "url": "https://www.schwab.com/"},
            {"name": "Interactive Brokers", "url": "https://www.interactivebrokers.com/"},
        ],
    }


def _classify_trade_signal(current_price, entry_price, gain_loss_pct, tech):
    if tech:
        buy_price = tech["buy_price"]
        sell_price = tech["sell_price"]
        rsi = tech["rsi"]
    else:
        buy_price = round(entry_price * 0.95, 2)
        sell_price = round(entry_price * 1.08, 2)
        rsi = 50.0

    if current_price <= buy_price or rsi <= 38:
        action = "BUY"
        reason = f"Near 30d support (${buy_price:.2f}) · RSI {rsi:.0f}"
    elif current_price >= sell_price or rsi >= 68 or gain_loss_pct >= 12:
        action = "SELL"
        if gain_loss_pct >= 12:
            reason = f"Up +{gain_loss_pct:.1f}% · Near target (${sell_price:.2f})"
        else:
            reason = f"Near 30d resistance (${sell_price:.2f}) · RSI {rsi:.0f}"
    else:
        action = "HOLD"
        reason = f"Mid-range · Buy ≤ ${buy_price:.2f} / Sell ≥ ${sell_price:.2f}"

    return {
        "action": action,
        "buy_price": buy_price,
        "sell_price": sell_price,
        "rsi": rsi,
        "reason": reason,
    }


def compute_realized_pnl(user):
    """Compute cumulative realized P&L (in USD) from TradeLog using weighted-average cost."""
    try:
        logs = list(TradeLog.objects.filter(user=user).order_by("executed_at", "id"))
    except OperationalError:
        return 0.0

    holdings = {}
    realized = 0.0
    for log in logs:
        qty = float(log.shares)
        px = float(log.price)
        sym = log.symbol.upper()
        pos = holdings.setdefault(sym, {"shares": 0.0, "cost": 0.0})
        if log.side == "BUY":
            pos["shares"] += qty
            pos["cost"] += qty * px
        elif log.side == "SELL" and pos["shares"] > 0:
            avg_cost = pos["cost"] / pos["shares"]
            sell_qty = min(qty, pos["shares"])
            realized += (px - avg_cost) * sell_qty
            pos["shares"] -= sell_qty
            pos["cost"] = max(pos["cost"] - avg_cost * sell_qty, 0.0)
    return round(realized, 2)


def get_followed_portfolio_payload(user):
    followed = list(FollowedCompany.objects.filter(user=user))
    symbols = [item.symbol for item in followed]
    curr = _get_currency_context(user)
    rate = curr["fx_rate"]
    now = timezone.now()
    now_ms = int(now.timestamp() * 1000)

    if followed:
        earliest_created = min(item.created_at for item in followed)
        age = now - earliest_created
        if age.total_seconds() <= 86400:
            period, interval = "1d", "1m"
        elif age.days <= 5:
            period, interval = "5d", "15m"
        elif age.days <= 30:
            period, interval = "1mo", "1h"
        else:
            period, interval = "1y", "1d"
        histories = _fetch_symbol_histories(symbols, period=period, interval=interval)
        trade_signals = _fetch_trade_signals(symbols)
    else:
        histories = {}
        trade_signals = {}

    companies = []
    total_invested = 0.0
    total_current_value = 0.0

    for item in followed:
        shares = float(item.shares)
        entry_price_usd = float(item.entry_price)
        sym_points = histories.get(item.symbol, [])
        price_live = bool(sym_points)
        current_price_usd = sym_points[-1][1] if sym_points else entry_price_usd

        entry_price = entry_price_usd * rate
        current_price = current_price_usd * rate
        cost_basis = entry_price * shares
        current_value = current_price * shares
        gain_loss = current_value - cost_basis
        gain_loss_pct = (gain_loss / cost_basis) * 100 if cost_basis > 0 else 0.0

        total_invested += cost_basis
        total_current_value += current_value

        created_ms = int(item.created_at.timestamp() * 1000)
        series = [
            {
                "t": created_ms,
                "price": round(entry_price, 2),
                "gain_loss": 0.0,
            }
        ]
        for t_ms, p_usd in sym_points:
            if t_ms > created_ms:
                p = round(p_usd * rate, 2)
                series.append(
                    {
                        "t": t_ms,
                        "price": p,
                        "gain_loss": round((p - entry_price) * shares, 2),
                    }
                )
        if now_ms > series[-1]["t"]:
            series.append(
                {
                    "t": now_ms,
                    "price": round(current_price, 2),
                    "gain_loss": round(gain_loss, 2),
                }
            )

        signal = _classify_trade_signal(
            current_price=current_price_usd,
            entry_price=entry_price_usd,
            gain_loss_pct=gain_loss_pct,
            tech=trade_signals.get(item.symbol),
        )
        platform_info = _get_platforms_for_symbol(item.symbol)

        companies.append(
            {
                "id": item.id,
                "symbol": item.symbol,
                "company_name": item.company_name or item.symbol,
                "shares": round(shares, 4),
                "entry_price": round(entry_price, 2),
                "current_price": round(current_price, 2),
                "cost_basis": round(cost_basis, 2),
                "current_value": round(current_value, 2),
                "gain_loss": round(gain_loss, 2),
                "gain_loss_pct": round(gain_loss_pct, 2),
                "price_live": price_live,
                "followed_at": created_ms,
                "series": series,
                "signal": signal,
                "market": platform_info["market"],
                "platforms": platform_info["platforms"],
            }
        )

    total_gain_loss = total_current_value - total_invested
    total_gain_loss_pct = (
        (total_gain_loss / total_invested) * 100 if total_invested > 0 else 0.0
    )
    realized_pnl = round(compute_realized_pnl(user) * rate, 2)

    return {
        "companies": companies,
        "currency_code": curr["currency_code"],
        "currency_symbol": curr["currency_symbol"],
        "summary": {
            "count": len(companies),
            "total_invested": round(total_invested, 2),
            "total_current_value": round(total_current_value, 2),
            "total_gain_loss": round(total_gain_loss, 2),
            "total_gain_loss_pct": round(total_gain_loss_pct, 2),
            "realized_pnl": realized_pnl,
            "net_pnl": round(total_gain_loss + realized_pnl, 2),
        },
    }


def signup_view(request):
    if request.user.is_authenticated:
        return redirect("home")

    form = UserCreationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user)
        messages.success(request, f"Welcome, {user.username}! Start following companies to track gains and losses.")
        return redirect("home")

    return render(request, "registration/signup.html", {"form": form})


def login_view(request):
    if request.user.is_authenticated:
        return redirect("home")

    form = AuthenticationForm(request, data=request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.get_user()
        login(request, user)
        next_url = request.POST.get("next") or request.GET.get("next") or "home"
        return redirect(next_url)

    return render(
        request,
        "registration/login.html",
        {"form": form, "next": request.GET.get("next", "")},
    )


def logout_view(request):
    logout(request)
    return redirect("login")


@login_required
def home(request):
    profile = get_user_profile(request.user)
    payload = get_followed_portfolio_payload(request.user)
    payload["top_10"] = get_overview_stocks_payload(offset=0, limit=10).get("stocks", [])
    payload["refresh_interval_seconds"] = profile.refresh_interval_seconds if profile else 5
    return render(request, "home.html", payload)


@login_required
def profile_view(request):
    profile = get_user_profile(request.user)
    if profile is None:
        messages.error(request, "Profile table is not ready yet. Run `python manage.py migrate` first.")
        return redirect("home")

    password_form = PasswordChangeForm(request.user)

    if request.method == "POST":
        action = request.POST.get("action", "")

        if action == "profile":
            first_name = request.POST.get("first_name", "").strip()[:150]
            last_name = request.POST.get("last_name", "").strip()[:150]
            email = request.POST.get("email", "").strip()[:254]
            display_name = request.POST.get("display_name", "").strip()[:80]
            bio = request.POST.get("bio", "").strip()[:300]
            avatar_color = request.POST.get("avatar_color", "blue").strip()
            remove_avatar = request.POST.get("remove_avatar") == "on"
            avatar_file = request.FILES.get("avatar_image")

            valid_colors = {key for key, _ in UserProfile.AVATAR_COLORS}
            if avatar_color not in valid_colors:
                avatar_color = "blue"

            if avatar_file:
                allowed_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
                ext = ""
                if "." in avatar_file.name:
                    ext = "." + avatar_file.name.rsplit(".", 1)[-1].lower()
                content_type = (avatar_file.content_type or "").lower()
                if ext not in allowed_exts or not content_type.startswith("image/"):
                    messages.error(request, "Please upload a valid image file (PNG, JPG, WEBP, or GIF).")
                    return redirect("profile")
                if avatar_file.size > 2 * 1024 * 1024:
                    messages.error(request, "Profile image must be 2 MB or smaller.")
                    return redirect("profile")

            request.user.first_name = first_name
            request.user.last_name = last_name
            request.user.email = email
            request.user.save(update_fields=["first_name", "last_name", "email"])

            profile.display_name = display_name
            profile.bio = bio
            profile.avatar_color = avatar_color

            if remove_avatar and not avatar_file and profile.avatar_image:
                profile.avatar_image.delete(save=False)
                profile.avatar_image = None
            elif avatar_file:
                if profile.avatar_image:
                    profile.avatar_image.delete(save=False)
                profile.avatar_image = avatar_file

            profile.save(
                update_fields=[
                    "display_name",
                    "bio",
                    "avatar_color",
                    "avatar_image",
                    "updated_at",
                ]
            )

            messages.success(request, "Profile settings updated.")
            return redirect("profile")

        if action == "preferences":
            default_ticker = request.POST.get("default_ticker", "AAPL").strip().upper()[:20] or "AAPL"
            default_period = request.POST.get("default_period", "1d").strip()
            refresh_raw = request.POST.get("refresh_interval_seconds", "5").strip()
            currency = request.POST.get("currency", "USD").strip().upper()
            email_alerts = request.POST.get("email_alerts") == "on"

            valid_periods = {key for key, _ in UserProfile.PERIOD_CHOICES}
            if default_period not in valid_periods:
                default_period = "1d"

            valid_currencies = {key for key, _ in UserProfile.CURRENCY_CHOICES}
            if currency not in valid_currencies:
                currency = "USD"

            valid_refresh = {val for val, _ in UserProfile.REFRESH_CHOICES}
            try:
                refresh_seconds = int(refresh_raw)
            except ValueError:
                refresh_seconds = 5
            if refresh_seconds not in valid_refresh:
                refresh_seconds = 5

            profile.default_ticker = default_ticker
            profile.default_period = default_period
            profile.refresh_interval_seconds = refresh_seconds
            profile.currency = currency
            profile.email_alerts = email_alerts
            profile.save(
                update_fields=[
                    "default_ticker",
                    "default_period",
                    "refresh_interval_seconds",
                    "currency",
                    "email_alerts",
                    "updated_at",
                ]
            )

            messages.success(request, "User settings saved.")
            return redirect("profile")

        if action == "password":
            password_form = PasswordChangeForm(request.user, request.POST)
            if password_form.is_valid():
                user = password_form.save()
                update_session_auth_hash(request, user)
                messages.success(request, "Password changed successfully.")
                return redirect("profile")
            messages.error(request, "Please fix the password errors below.")

    followed_count = FollowedCompany.objects.filter(user=request.user).count()
    return render(
        request,
        "profile.html",
        {
            "profile": profile,
            "avatar_colors": UserProfile.AVATAR_COLORS,
            "avatar_class_map": UserProfile.AVATAR_CLASS_MAP,
            "period_choices": UserProfile.PERIOD_CHOICES,
            "refresh_choices": UserProfile.REFRESH_CHOICES,
            "currency_choices": UserProfile.CURRENCY_CHOICES,
            "password_form": password_form,
            "followed_count": followed_count,
        },
    )


@login_required
def followed_api(request):
    payload = get_followed_portfolio_payload(request.user)
    payload["top_10"] = get_overview_stocks_payload(offset=0, limit=10).get("stocks", [])
    return JsonResponse(payload)


@login_required
@require_POST
def follow_company(request):
    symbol = request.POST.get("symbol", "").strip().upper()
    company_name = request.POST.get("company_name", "").strip()
    shares_raw = request.POST.get("shares", "1").strip() or "1"
    entry_price_raw = request.POST.get("entry_price", "").strip()

    if not symbol:
        messages.error(request, "Please enter or select a company ticker symbol.")
        return redirect("home")

    try:
        shares = Decimal(shares_raw)
        if shares <= 0:
            raise ValueError("Shares must be positive")
    except (InvalidOperation, ValueError):
        messages.error(request, "Shares must be a valid positive number.")
        return redirect("home")

    if entry_price_raw:
        try:
            entry_price = Decimal(entry_price_raw)
            if entry_price <= 0:
                raise ValueError("Entry price must be positive")
        except (InvalidOperation, ValueError):
            messages.error(request, "Entry price must be a valid positive number.")
            return redirect("home")
    else:
        live_prices = get_live_prices_for_symbols([symbol])
        if symbol not in live_prices:
            messages.error(request, f"Could not fetch live price for '{symbol}'. Please enter an entry price manually.")
            return redirect("home")
        entry_price = Decimal(str(live_prices[symbol]))

    if not company_name:
        company_name = symbol

    _, created = FollowedCompany.objects.update_or_create(
        user=request.user,
        symbol=symbol,
        defaults={
            "company_name": company_name[:120],
            "shares": shares,
            "entry_price": entry_price,
        },
    )

    if created:
        messages.success(request, f"Started following {symbol} ({shares} shares @ ${entry_price:.2f}).")
    else:
        messages.success(request, f"Updated {symbol} ({shares} shares @ ${entry_price:.2f}).")
    return redirect("home")


@login_required
@require_POST
def update_followed_company(request, pk):
    item = get_object_or_404(FollowedCompany, pk=pk, user=request.user)
    shares_raw = request.POST.get("shares", "").strip()
    entry_price_raw = request.POST.get("entry_price", "").strip()
    next_url = request.POST.get("next") or "home"

    try:
        shares = Decimal(shares_raw)
        entry_price = Decimal(entry_price_raw)
        if shares <= 0 or entry_price <= 0:
            raise ValueError("Values must be positive")
    except (InvalidOperation, ValueError):
        messages.error(request, "Shares and entry price must be positive numbers.")
        return redirect(next_url)

    item.shares = shares
    item.entry_price = entry_price
    item.save(update_fields=["shares", "entry_price", "updated_at"])
    messages.success(request, f"Updated {item.symbol} position.")
    return redirect(next_url)


@login_required
@require_POST
def unfollow_company(request, pk):
    item = get_object_or_404(FollowedCompany, pk=pk, user=request.user)
    symbol = item.symbol
    item.delete()
    messages.success(request, f"Unfollowed {symbol}.")
    return redirect(request.POST.get("next") or "home")


@require_POST
def follow_toggle_api(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required", "login_url": "/login/?next=/overview/"}, status=401)

    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except (ValueError, UnicodeDecodeError):
        body = {}

    symbol = (body.get("symbol") or request.POST.get("symbol") or "").strip().upper()
    company_name = (body.get("company_name") or request.POST.get("company_name") or "").strip()
    price_raw = body.get("price") or request.POST.get("price")

    if not symbol:
        return JsonResponse({"error": "Symbol is required"}, status=400)

    existing = FollowedCompany.objects.filter(user=request.user, symbol=symbol).first()
    if existing:
        existing.delete()
        return JsonResponse({"symbol": symbol, "following": False})

    entry_price = None
    if price_raw is not None:
        try:
            parsed = Decimal(str(price_raw))
            if parsed > 0:
                entry_price = parsed
        except (InvalidOperation, ValueError):
            entry_price = None

    if entry_price is None:
        live_prices = get_live_prices_for_symbols([symbol])
        if symbol not in live_prices:
            return JsonResponse({"error": f"Could not fetch live price for {symbol}"}, status=400)
        entry_price = Decimal(str(live_prices[symbol]))

    FollowedCompany.objects.create(
        user=request.user,
        symbol=symbol,
        company_name=(company_name or _SYMBOL_NAME_CACHE.get(symbol) or symbol)[:120],
        shares=Decimal("1"),
        entry_price=entry_price,
    )
    return JsonResponse({"symbol": symbol, "following": True})


def _evaluate_user_alerts(user, prices_map=None):
    """Evaluate active price alerts for a user, trigger hits, and dispatch email when enabled."""
    try:
        alerts = list(PriceAlert.objects.filter(user=user))
    except OperationalError:
        return [], {}, []

    active_symbols = {a.symbol for a in alerts if a.is_active}
    company_prices = dict(prices_map or {})
    missing = [s for s in active_symbols if s not in company_prices]
    if missing:
        company_prices.update(get_live_prices_for_symbols(missing))

    profile = get_user_profile(user)
    now = timezone.now()
    triggered = []

    for alert in alerts:
        live = company_prices.get(alert.symbol)
        if alert.is_active and live is not None:
            target = float(alert.target_price)
            hit = (alert.condition == "above" and live >= target) or (
                alert.condition == "below" and live <= target
            )
            if hit:
                alert.is_active = False
                alert.triggered_at = now
                alert.save(update_fields=["is_active", "triggered_at"])
                msg = f"{alert.symbol} hit ${live:.2f} ({alert.condition} ${target:.2f})"
                triggered.append(
                    {
                        "id": alert.id,
                        "symbol": alert.symbol,
                        "price": round(live, 2),
                        "condition": alert.condition,
                        "target": round(target, 2),
                        "message": msg,
                    }
                )
                if profile and profile.email_alerts and user.email:
                    send_mail(
                        subject=f"Stock Alert: {alert.symbol} {alert.condition} ${target:.2f}",
                        message=f"Hello {user.username},\n\nYour price alert triggered: {msg}.\n",
                        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@stockexchange.local"),
                        recipient_list=[user.email],
                        fail_silently=True,
                    )

    return alerts, company_prices, triggered


@login_required
def check_alerts_api(request):
    _, _, triggered = _evaluate_user_alerts(request.user)
    return JsonResponse({"triggered": triggered})


@login_required
def signals_view(request):
    profile = get_user_profile(request.user)
    portfolio = get_followed_portfolio_payload(request.user)
    companies = portfolio["companies"]

    usd_prices = get_live_prices_for_symbols([c["symbol"] for c in companies])
    alerts, company_prices, triggered = _evaluate_user_alerts(request.user, prices_map=usd_prices)

    if triggered:
        messages.success(request, "Triggered alerts: " + "; ".join(t["message"] for t in triggered))

    alert_rows = [
        {
            "alert": alert,
            "live_price": company_prices.get(alert.symbol),
        }
        for alert in alerts
    ]

    return render(
        request,
        "signals.html",
        {
            "companies": companies,
            "alert_rows": alert_rows,
            "email_alerts_enabled": profile.email_alerts if profile else True,
        },
    )


@login_required
@require_POST
def create_price_alert(request):
    symbol = request.POST.get("symbol", "").strip().upper()[:20]
    condition = request.POST.get("condition", "above").strip()
    target_raw = request.POST.get("target_price", "").strip()

    if not symbol:
        messages.error(request, "Please provide a ticker symbol.")
        return redirect("signals")

    if condition not in {"above", "below"}:
        condition = "above"

    try:
        target_price = Decimal(target_raw)
        if target_price <= 0:
            raise ValueError("Target price must be positive")
    except (InvalidOperation, ValueError):
        messages.error(request, "Target price must be a positive number.")
        return redirect("signals")

    try:
        PriceAlert.objects.create(
            user=request.user,
            symbol=symbol,
            condition=condition,
            target_price=target_price,
        )
        messages.success(request, f"Alert set for {symbol} ({condition} ${target_price:.2f}).")
    except OperationalError:
        messages.error(request, "Alerts table is not ready yet. Run `python manage.py migrate`.")
    return redirect("signals")


@login_required
@require_POST
def delete_price_alert(request, pk):
    try:
        alert = get_object_or_404(PriceAlert, pk=pk, user=request.user)
        sym = alert.symbol
        alert.delete()
        messages.success(request, f"Removed alert for {sym}.")
    except OperationalError:
        messages.error(request, "Alerts table is not ready yet. Run `python manage.py migrate`.")
    return redirect("signals")


@login_required
def trades_view(request):
    portfolio = get_followed_portfolio_payload(request.user)
    try:
        trades = list(TradeLog.objects.filter(user=request.user)[:50])
    except OperationalError:
        trades = []

    return render(
        request,
        "trades.html",
        {
            "companies": portfolio["companies"],
            "summary": portfolio["summary"],
            "currency_code": portfolio["currency_code"],
            "currency_symbol": portfolio["currency_symbol"],
            "trades": trades,
        },
    )


@login_required
def export_portfolio_csv(request):
    portfolio = get_followed_portfolio_payload(request.user)
    curr_code = portfolio["currency_code"]

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="portfolio_followed.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Symbol",
            "Company Name",
            "Shares",
            f"Entry Price ({curr_code})",
            f"Live Price ({curr_code})",
            f"Current Value ({curr_code})",
            f"Gain/Loss ({curr_code})",
            "Gain/Loss (%)",
        ]
    )
    for c in portfolio["companies"]:
        writer.writerow(
            [
                c["symbol"],
                c["company_name"],
                c["shares"],
                c["entry_price"],
                c["current_price"],
                c["current_value"],
                c["gain_loss"],
                c["gain_loss_pct"],
            ]
        )
    return response


@login_required
def export_trades_csv(request):
    try:
        trades = list(TradeLog.objects.filter(user=request.user))
    except OperationalError:
        trades = []

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="trade_history.csv"'
    writer = csv.writer(response)
    writer.writerow(["Date (UTC)", "Side", "Symbol", "Company Name", "Shares", "Price (USD)", "Total (USD)", "Note"])
    for t in trades:
        writer.writerow(
            [
                t.executed_at.strftime("%Y-%m-%d %H:%M:%S"),
                t.side,
                t.symbol,
                t.company_name,
                t.shares,
                t.price,
                round(float(t.total_value), 2),
                t.note,
            ]
        )
    return response


@login_required
@require_POST
def add_trade_view(request):
    symbol = request.POST.get("symbol", "").strip().upper()[:20]
    company_name = request.POST.get("company_name", "").strip()[:120]
    side = request.POST.get("side", "BUY").strip().upper()
    shares_raw = request.POST.get("shares", "").strip()
    price_raw = request.POST.get("price", "").strip()
    note = request.POST.get("note", "").strip()[:200]

    if not symbol or side not in {"BUY", "SELL"}:
        messages.error(request, "Please select a valid symbol and trade side (BUY or SELL).")
        return redirect("trades")

    try:
        shares = Decimal(shares_raw)
        if shares <= 0:
            raise ValueError("Shares must be positive")
    except (InvalidOperation, ValueError):
        messages.error(request, "Shares must be a positive number.")
        return redirect("trades")

    if price_raw:
        try:
            price = Decimal(price_raw)
            if price <= 0:
                raise ValueError("Price must be positive")
        except (InvalidOperation, ValueError):
            messages.error(request, "Price must be a positive number.")
            return redirect("trades")
    else:
        live_prices = get_live_prices_for_symbols([symbol])
        if symbol not in live_prices:
            messages.error(request, f"Could not fetch live price for {symbol}. Enter a price manually.")
            return redirect("trades")
        price = Decimal(str(live_prices[symbol]))

    existing = FollowedCompany.objects.filter(user=request.user, symbol=symbol).first()
    if side == "BUY":
        if existing:
            old_total = existing.shares * existing.entry_price
            new_total = shares * price
            combined_shares = existing.shares + shares
            existing.shares = combined_shares
            existing.entry_price = ((old_total + new_total) / combined_shares).quantize(Decimal("0.01"))
            if company_name:
                existing.company_name = company_name
            existing.save(update_fields=["shares", "entry_price", "company_name", "updated_at"])
        else:
            FollowedCompany.objects.create(
                user=request.user,
                symbol=symbol,
                company_name=company_name or _SYMBOL_NAME_CACHE.get(symbol) or symbol,
                shares=shares,
                entry_price=price,
            )
    else:
        if not existing:
            messages.error(request, f"You do not hold any {symbol} shares to sell.")
            return redirect("trades")
        if shares > existing.shares:
            messages.error(request, f"Cannot sell {shares} shares of {symbol}; you only hold {existing.shares}.")
            return redirect("trades")
        remaining = existing.shares - shares
        if remaining <= 0:
            existing.delete()
        else:
            existing.shares = remaining
            existing.save(update_fields=["shares", "updated_at"])

    try:
        TradeLog.objects.create(
            user=request.user,
            symbol=symbol,
            company_name=company_name or (existing.company_name if existing else symbol),
            side=side,
            shares=shares,
            price=price,
            note=note,
        )
    except OperationalError:
        messages.error(request, "Position updated, but trade log table needs `python manage.py migrate`.")
        return redirect("trades")

    messages.success(request, f"Logged {side} {shares} {symbol} @ ${price:.2f}.")
    return redirect("trades")


def get_compare_payload(symbols, period="1mo"):
    clean_symbols = []
    seen = set()
    for s in symbols:
        sym = (s or "").strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            clean_symbols.append(sym)
    clean_symbols = clean_symbols[:5]

    if not clean_symbols:
        return {"labels": [], "series": [], "period": period}

    valid_periods = {"1d", "5d", "1mo", "1y"}
    if period not in valid_periods:
        period = "1mo"
    interval_map = {"1d": "5m", "5d": "15m", "1mo": "1d", "1y": "1d"}
    interval = interval_map[period]

    cache_key = ("compare", tuple(clean_symbols), period, interval)
    cached = _get_cached(cache_key, ttl=15)
    if cached is not None:
        return cached

    try:
        df = yf.download(
            tickers=" ".join(clean_symbols),
            period=period,
            interval=interval,
            progress=False,
            prepost=True,
            group_by="ticker",
            threads=True,
        )
    except Exception as e:
        return {"labels": [], "series": [], "period": period, "error": str(e)}

    if df.empty:
        return {"labels": [], "series": [], "period": period, "error": "No comparison data found"}

    has_multi = hasattr(df.columns, "levels")
    top_level = set(df.columns.get_level_values(0)) if has_multi else set()
    fmt = "%m-%d %H:%M" if period in {"1d", "5d"} else "%Y-%m-%d"

    per_symbol_points = {}
    all_times = set()

    for sym in clean_symbols:
        try:
            if has_multi and sym in top_level:
                sub = df[sym].dropna(subset=["Close"])
            elif "Close" in df.columns and len(clean_symbols) == 1:
                sub = df.dropna(subset=["Close"])
            else:
                continue

            if sub.empty:
                continue

            pts = {}
            for idx, row in sub.iterrows():
                close_val = float(row["Close"])
                if not math.isfinite(close_val):
                    continue
                t_ms = _to_epoch_ms(idx)
                pts[t_ms] = round(close_val, 2)
                all_times.add(t_ms)

            if pts:
                high_raw = float(sub["High"].max())
                low_raw = float(sub["Low"].min())
                closes = [pts[k] for k in sorted(pts)]
                first_val = closes[0]
                last_val = closes[-1]
                pct_change = ((last_val - first_val) / first_val) * 100 if first_val else 0.0
                per_symbol_points[sym] = {
                    "points": pts,
                    "latest_price": last_val,
                    "high": round(high_raw, 2) if math.isfinite(high_raw) else last_val,
                    "low": round(low_raw, 2) if math.isfinite(low_raw) else last_val,
                    "volume": int(sub["Volume"].fillna(0).sum()),
                    "change_pct": round(pct_change, 2),
                    "base": first_val,
                }
        except Exception:
            continue

    sorted_times = sorted(all_times)
    labels = [datetime.fromtimestamp(t / 1000, tz=dt_timezone.utc).strftime(fmt) for t in sorted_times]

    series = []
    for sym in clean_symbols:
        info = per_symbol_points.get(sym)
        if not info:
            continue
        pts = info["points"]
        base = info["base"]
        prices = [pts.get(t) for t in sorted_times]
        pcts = [
            round(((pts[t] - base) / base) * 100, 2) if (t in pts and base) else None
            for t in sorted_times
        ]
        series.append(
            {
                "symbol": sym,
                "name": _SYMBOL_NAME_CACHE.get(sym, sym),
                "latest_price": info["latest_price"],
                "high": info["high"],
                "low": info["low"],
                "volume": info["volume"],
                "change_pct": info["change_pct"],
                "prices": prices,
                "pct_returns": pcts,
            }
        )

    payload = {"labels": labels, "series": series, "period": period}
    if series:
        _set_cached(cache_key, payload)
    return payload


def compare_view(request):
    tickers_param = request.GET.get("tickers", "").strip()
    period = request.GET.get("period", "1mo").strip() or "1mo"

    if tickers_param:
        symbols = [s.strip().upper() for s in tickers_param.split(",") if s.strip()]
    elif request.user.is_authenticated:
        followed_syms = list(
            FollowedCompany.objects.filter(user=request.user).values_list("symbol", flat=True)[:4]
        )
        symbols = followed_syms if len(followed_syms) >= 2 else ["AAPL", "MSFT", "NVDA"]
    else:
        symbols = ["AAPL", "MSFT", "NVDA"]

    payload = get_compare_payload(symbols, period=period)
    payload["selected_symbols"] = [s["symbol"] for s in payload["series"]] or symbols[:5]
    return render(request, "compare.html", payload)


def compare_api(request):
    tickers_param = request.GET.get("tickers", "").strip()
    period = request.GET.get("period", "1mo").strip() or "1mo"
    symbols = [s.strip().upper() for s in tickers_param.split(",") if s.strip()]
    return JsonResponse(get_compare_payload(symbols, period=period))


def _fetch_market_news(symbols):
    clean_symbols = sorted({s.strip().upper() for s in symbols if s and s.strip()})[:10]
    if not clean_symbols:
        return []

    cache_key = ("market_news", tuple(clean_symbols))
    cached = _get_cached(cache_key, ttl=120)
    if cached is not None:
        return cached

    articles = []
    seen_titles = set()

    for sym in clean_symbols:
        try:
            raw_news = yf.Ticker(sym).news or []
        except Exception:
            continue

        for item in raw_news[:6]:
            content = item.get("content") if isinstance(item.get("content"), dict) else item
            title = (content.get("title") or item.get("title") or "").strip()
            if not title or title in seen_titles:
                continue
            seen_titles.add(title)

            link = (
                (content.get("canonicalUrl") or {}).get("url")
                or (content.get("clickThroughUrl") or {}).get("url")
                or item.get("link")
                or "#"
            )
            publisher = (
                (content.get("provider") or {}).get("displayName")
                or item.get("publisher")
                or "Market News"
            )
            summary = (content.get("summary") or content.get("description") or item.get("summary") or "").strip()

            thumb_url = ""
            thumb = content.get("thumbnail") or item.get("thumbnail")
            if isinstance(thumb, dict):
                resolutions = thumb.get("resolutions") or []
                if resolutions and isinstance(resolutions, list):
                    thumb_url = (resolutions[-1].get("url") or resolutions[0].get("url") or "").strip()
                elif thumb.get("originalUrl"):
                    thumb_url = str(thumb.get("originalUrl")).strip()

            pub_display = ""
            pub_date = content.get("pubDate") or content.get("displayTime")
            pub_ts = item.get("providerPublishTime")
            if pub_date:
                pub_display = str(pub_date)[:16].replace("T", " ")
            elif pub_ts:
                try:
                    pub_display = datetime.fromtimestamp(int(pub_ts), tz=dt_timezone.utc).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pub_display = ""

            articles.append(
                {
                    "symbol": sym,
                    "title": title,
                    "link": link,
                    "publisher": publisher,
                    "summary": summary,
                    "thumbnail": thumb_url,
                    "published": pub_display,
                }
            )

    if articles:
        _set_cached(cache_key, articles)
    return articles


def news_view(request):
    filter_symbol = request.GET.get("symbol", "").strip().upper()
    followed_symbols = []
    if request.user.is_authenticated:
        followed_symbols = list(
            FollowedCompany.objects.filter(user=request.user).values_list("symbol", flat=True)
        )

    if filter_symbol:
        target_symbols = [filter_symbol]
    elif followed_symbols:
        target_symbols = followed_symbols[:8]
    else:
        target_symbols = [sym for sym, _ in TOP_10_STOCKS[:5]]

    articles = _fetch_market_news(target_symbols)
    return render(
        request,
        "news.html",
        {
            "articles": articles,
            "followed_symbols": followed_symbols,
            "active_symbol": filter_symbol,
            "target_symbols": target_symbols,
        },
    )


class _ArticleHTMLParser(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside"}

    def __init__(self):
        super().__init__()
        self.skip_depth = 0
        self.article_depth = 0
        self.in_p = False
        self.current_buf = []
        self.article_paragraphs = []
        self.all_paragraphs = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
        elif tag == "article":
            self.article_depth += 1
        elif tag == "p" and self.skip_depth == 0:
            self.in_p = True
            self.current_buf = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1
        elif tag == "article" and self.article_depth > 0:
            self.article_depth -= 1
        elif tag == "p" and self.in_p:
            self.in_p = False
            text = re.sub(r"\s+", " ", html_unescape("".join(self.current_buf))).strip()
            if len(text) >= 35:
                self.all_paragraphs.append(text)
                if self.article_depth > 0:
                    self.article_paragraphs.append(text)
            self.current_buf = []

    def handle_data(self, data):
        if self.in_p and self.skip_depth == 0:
            self.current_buf.append(data)


def _is_safe_public_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in {"localhost"} or host.endswith(".local"):
        return False
    try:
        addr = socket.gethostbyname(host)
        ip = ipaddress.ip_address(addr)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast)
    except Exception:
        return False


def news_article_api(request):
    url = (request.GET.get("url") or "").strip()
    if not url or url == "#":
        return JsonResponse({"paragraphs": [], "error": "No article URL provided"})

    cache_key = ("article_body", url)
    cached = _get_cached(cache_key, ttl=300)
    if cached is not None:
        return JsonResponse(cached)

    if not _is_safe_public_url(url):
        return JsonResponse({"paragraphs": [], "error": "Invalid or unsupported URL"})

    try:
        req = Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        with urlopen(req, timeout=8) as resp:
            raw = resp.read(1_200_000)
            charset = resp.headers.get_content_charset() or "utf-8"
            html_text = raw.decode(charset, errors="replace")

        parser = _ArticleHTMLParser()
        parser.feed(html_text)
        chosen = parser.article_paragraphs if len(parser.article_paragraphs) >= 2 else parser.all_paragraphs

        seen = set()
        paragraphs = []
        for p in chosen:
            if p not in seen:
                seen.add(p)
                paragraphs.append(p)
            if len(paragraphs) >= 40:
                break

        payload = {"paragraphs": paragraphs}
        if paragraphs:
            _set_cached(cache_key, payload)
        return JsonResponse(payload)
    except Exception as e:
        return JsonResponse({"paragraphs": [], "error": str(e)})
