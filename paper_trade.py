import csv
import json
import math
import os
import shutil
import time
import zipfile
from xml.sax.saxutils import escape as xml_escape

import requests
import re
import sys
from datetime import datetime

# Default coins: symbol -> (Kraken pair to request, key in Kraken's reply).
# The user's own coin list lives in portfolio.json ('coins') and can be
# managed with the add-coin / update-coin / remove-coin / reset-coins
# commands or the GUI's Manage coins dialog. DEFAULT_COINS is only the
# starting set and what reset-coins restores.
DEFAULT_COINS = {
    'BTC': ('XBTUSD', 'XXBTZUSD'),
    'ETH': ('ETHUSD', 'XETHZUSD'),
    'SOL': ('SOLUSD', 'SOLUSD'),
    'ADA': ('ADAUSD', 'ADAUSD'),
    'XRP': ('XRPUSD', 'XXRPZUSD'),
    'DOGE': ('DOGEUSD', 'XDGUSD'),
    'LTC': ('LTCUSD', 'XLTCZUSD'),
    'SHIB': ('SHIBUSD', 'SHIBUSD'),
    'DOT': ('DOTUSD', 'DOTUSD'),
    'LINK': ('LINKUSD', 'LINKUSD'),
    'AVAX': ('AVAXUSD', 'AVAXUSD'),
    'NEAR': ('NEARUSD', 'NEARUSD'),
    'ATOM': ('ATOMUSD', 'ATOMUSD'),
    'UNI': ('UNIUSD', 'UNIUSD'),
}

# Backwards-compatible alias: the default set. Code that has a portfolio
# should use get_coins(portfolio) so user-managed coins are included.
COINS = DEFAULT_COINS


class KrakenError(Exception):
    """Kraken replied with an error (e.g. an unknown asset pair)."""


def default_coins_json():
    """The default coin set in JSON-friendly form (lists, not tuples)."""
    return {symbol: [pair, key] for symbol, (pair, key) in DEFAULT_COINS.items()}


def get_coins(portfolio):
    """The user's active coins: symbol -> (Kraken pair, reply key)."""
    normalize_portfolio(portfolio)
    coins = {}
    for symbol, entry in portfolio['coins'].items():
        if (isinstance(entry, (list, tuple)) and len(entry) == 2
                and all(isinstance(part, str) and part for part in entry)):
            coins[symbol.upper()] = (entry[0].upper(), entry[1].upper())
    return coins or dict(DEFAULT_COINS)


def default_coin(coin_map):
    """Coin assumed when the user doesn't name one (BTC if available)."""
    return 'BTC' if 'BTC' in coin_map else next(iter(coin_map))


STARTING_CASH = 10000

# Simulated exchange fee, like Kraken's taker fee: 0.26% of each trade.
FEE_RATE = 0.0026


def normalize_portfolio(portfolio):
    """Fill in keys added by newer features so old portfolio files work."""
    portfolio.setdefault('cash', STARTING_CASH)
    portfolio.setdefault('holdings', {})
    portfolio.setdefault('history', [])
    portfolio.setdefault('orders', [])
    portfolio.setdefault('alerts', [])
    portfolio.setdefault('value_history', [])
    # Saved strategy DEFINITIONS live in strategies.json now (see
    # load_strategies); a legacy 'strategies' key from an old
    # portfolio.json is left in place here so it can be migrated,
    # and save_portfolio removes it. Live runs stay here.
    portfolio.setdefault('strategy_runs', [])
    portfolio.setdefault('cost', {})
    if not portfolio.get('coins'):
        portfolio['coins'] = default_coins_json()
    if 'next_order_id' not in portfolio:
        portfolio['next_order_id'] = max(
            (order.get('id', 0) for order in portfolio['orders']), default=0) + 1
    if 'next_alert_id' not in portfolio:
        portfolio['next_alert_id'] = max(
            (alert.get('id', 0) for alert in portfolio['alerts']), default=0) + 1
    return portfolio


def portfolio_path(path=None):
    return path or os.environ.get('PAPER_TRADE_PORTFOLIO') \
        or 'portfolio.json'


def _reject_constant(value):
    raise ValueError(f'Non-finite value {value} in portfolio file')


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f'Non-finite value {text} in file')
    return value


def _load_json_finite(f):
    return json.load(f, parse_constant=_reject_constant,
                     parse_float=_finite_float)


def load_portfolio(path=None):
    path = portfolio_path(path)
    try:
        with open(path, 'r') as f:
            return normalize_portfolio(_load_json_finite(f))
    except FileNotFoundError:
        return normalize_portfolio({'cash': STARTING_CASH, 'holdings': {}})
    except (json.JSONDecodeError, ValueError):
        # A crash mid-save (or a hand-edit gone wrong) can leave the file
        # unreadable. save_portfolio keeps the previous good copy as
        # '<path>.bak', so fall back to that instead of crashing.
        backup = path + '.bak'
        try:
            with open(backup, 'r') as f:
                portfolio = normalize_portfolio(_load_json_finite(f))
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            raise ValueError(
                f'{path} is corrupted and no readable backup ({backup}) '
                'exists. Fix or delete the file to start over.')
        print(f'Warning: {path} was corrupted; recovered your portfolio '
              f'from {backup}.')
        return portfolio


def _atomic_write_json(data, path):
    """Write JSON pretty-printed via temp file + os.replace, keeping
    the previous good copy as '<path>.bak' (crash-safe, like the
    portfolio has always been saved)."""
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w') as f:
        json.dump(data, f, indent=2, allow_nan=False)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        shutil.copyfile(path, path + '.bak')
    os.replace(tmp_path, path)


def strategies_path(portfolio_path=None):
    """Where saved strategy definitions live: strategies.json beside
    the portfolio file, or $PAPER_TRADE_STRATEGIES when set (tests).
    Private: gitignored, never commit it."""
    override = os.environ.get('PAPER_TRADE_STRATEGIES')
    if override:
        return override
    folder = os.path.dirname(portfolio_path
                            or globals()['portfolio_path']())
    if folder:
        return os.path.join(folder, 'strategies.json')
    return 'strategies.json'


# Paths already warned about (legacy strategies ignored because
# strategies.json exists), so GUI refreshes don't spam the console.
_strategies_warned = set()


def load_strategies(portfolio=None, portfolio_path=None, path=None):
    """Saved strategy definitions from strategies.json (a list).

    Migration: if strategies.json does not exist yet but an old
    portfolio.json still carries a 'strategies' list, those records
    are moved into strategies.json here (and removed from
    portfolio.json on its next save). If BOTH exist, strategies.json
    wins and the leftover portfolio copy is ignored — the two are
    never merged silently. A corrupted strategies.json recovers
    from strategies.json.bak, mirroring load_portfolio."""
    path = path or strategies_path(portfolio_path)
    legacy = (portfolio or {}).get('strategies') or []
    if not os.path.exists(path):
        if legacy:
            save_strategies(list(legacy), path=path)
            print(f'Moved {len(legacy)} saved '
                  f"{'strategy' if len(legacy) == 1 else 'strategies'} "
                  f'from portfolio.json to {path} — keep that file '
                  f'private; back it up somewhere safe.')
            return list(legacy)
        return []
    if legacy and path not in _strategies_warned:
        _strategies_warned.add(path)
        print(f'Note: {path} exists, so the old strategies list in '
              f'portfolio.json is ignored (it will be removed on the '
              f'next portfolio save).')
    try:
        with open(path, 'r') as f:
            saved = _load_json_finite(f)
        if not isinstance(saved, list):
            raise json.JSONDecodeError('not a list', '', 0)
        return saved
    except (json.JSONDecodeError, ValueError):
        backup = path + '.bak'
        try:
            with open(backup, 'r') as f:
                saved = _load_json_finite(f)
            if not isinstance(saved, list):
                raise json.JSONDecodeError('not a list', '', 0)
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            raise ValueError(
                f'{path} is corrupted and no readable backup ({backup}) '
                'exists. Fix or delete the file to start over.')
        print(f'Warning: {path} was corrupted; recovered your saved '
              f'strategies from {backup}.')
        return saved


def save_strategies(saved, portfolio_path=None, path=None):
    """Persist saved strategy definitions to strategies.json."""
    _atomic_write_json(list(saved),
                       path or strategies_path(portfolio_path))


def save_portfolio(portfolio, path=None):
    path = portfolio_path(path)
    # Strategy definitions moved to strategies.json: migrate a legacy
    # list first if that file does not exist yet (so no save path —
    # CLI startup, GUI tick — can lose them), then drop the key.
    # Live strategy RUNS stay in portfolio.json: they are account
    # state that changes on every check.
    legacy = portfolio.pop('strategies', None)
    if legacy:
        target = strategies_path(path)
        if not os.path.exists(target):
            save_strategies(list(legacy), path=target)
            print(f'Moved {len(legacy)} saved '
                  f"{'strategy' if len(legacy) == 1 else 'strategies'} "
                  f'from portfolio.json to {target} — keep that '
                  f'file private; back it up somewhere safe.')
    _atomic_write_json(normalize_portfolio(portfolio), path)


def _kraken_result(data):
    """Return Kraken's 'result' dict, or raise KrakenError with its message."""
    errors = data.get('error') or []
    if errors:
        raise KrakenError('; '.join(errors))
    return data.get('result') or {}


def resolve_coin_pair(pair):
    """Verify a Kraken pair and discover its reply key.

    Kraken's reply key sometimes differs from the pair you request
    (request DOGEUSD, reply key XDGUSD). Asking for one pair returns one
    result entry, so its key is the reply key. Returns (key, price).
    """
    pair = pair.strip().upper()
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pair}', timeout=10)
    result = _kraken_result(response.json())
    if len(result) != 1:
        raise KrakenError(f"Kraken returned no ticker for pair '{pair}'.")
    key, entry = next(iter(result.items()))
    return key, float(entry['c'][0])


def fetch_price(coin='BTC', coin_map=None):
    coin_map = coin_map or DEFAULT_COINS
    if coin not in coin_map:
        raise ValueError(f"Unknown coin '{coin}'.")
    pair, key = coin_map[coin]
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pair}', timeout=10)
    result = _kraken_result(response.json())
    return float(result[key]['c'][0])


def fetch_prices(symbols, coin_map=None):
    """Fetch prices for several coins in one Kraken request."""
    coin_map = coin_map or DEFAULT_COINS
    symbols = [c for c in symbols if c in coin_map]
    if not symbols:
        return {}
    pairs = ','.join(coin_map[coin][0] for coin in symbols)
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pairs}', timeout=10)
    result = _kraken_result(response.json())
    return {coin: float(result[coin_map[coin][1]]['c'][0]) for coin in symbols}


def fetch_tickers(symbols, coin_map=None):
    """Prices plus 24h change (vs today's opening price) for several coins."""
    coin_map = coin_map or DEFAULT_COINS
    symbols = [c for c in symbols if c in coin_map]
    if not symbols:
        return {}
    pairs = ','.join(coin_map[coin][0] for coin in symbols)
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pairs}', timeout=10)
    result = _kraken_result(response.json())
    tickers = {}
    for coin in symbols:
        entry = result[coin_map[coin][1]]
        price = float(entry['c'][0])
        opening = float(entry['o'])
        change = (price - opening) / opening * 100 if opening else 0.0
        tickers[coin] = {'price': price, 'open': opening, 'change_pct': change}
    return tickers


def format_price(price):
    """Dollar price with enough decimals for sub-cent coins like SHIB."""
    if price >= 1:
        return f"${price:,.2f}"
    if price >= 0.01:
        return f"${price:,.4f}"
    return f"${price:,.8f}".rstrip('0').rstrip('.') or "$0"


# Chart ranges: label -> (candle interval in minutes, points shown).
# Finer candles for short ranges so the line actually moves intraday;
# hourly for the week/month views. Kraken serves at most 720 candles.
CHART_RANGES = {
    '10m': (1, 10),    # 1-minute candles, last 10 minutes
    '30m': (1, 30),    # 1-minute candles, last 30 minutes
    '1H': (1, 60),     # 1-minute candles, last hour
    '6H': (5, 72),     # 5-minute candles, last 6 hours
    '24H': (15, 96),   # 15-minute candles, last day
    '7D': (60, 168),   # hourly candles, last week
    '20D': (1440, 20),     # daily candles
    '30D': (60, 720),  # hourly candles, last month
    '2M': (1440, 60),      # daily, ~2 months
    '6M': (1440, 180),     # daily, ~6 months
    '1Y': (1440, 365),     # daily, ~1 year
    '5Y': (10080, 260),    # weekly, ~5 years
    '10Y': (10080, 520),   # weekly, ~10 years
}


def fetch_candles(coin, interval=60, coin_map=None):
    """Full OHLC candles for a coin, oldest first.

    Each candle is {'time', 'open', 'high', 'low', 'close',
    'volume'}; time is the candle start in unix seconds. interval
    is the candle size in minutes (1, 5, 15, 30, 60, 1440 daily,
    ...); Kraken returns at most the most recent 720 candles, so
    daily candles reach back about two years.
    """
    pair, key = (coin_map or DEFAULT_COINS)[coin]
    store_path = os.path.join(
        os.path.dirname(os.path.abspath(portfolio_path())),
        'data', f'candles_{coin}_{interval}.json')
    stored = {}
    try:
        with open(store_path) as f:
            for c in json.load(f):
                stored[c['time']] = c
    except (OSError, ValueError, KeyError, TypeError):
        stored = {}
    # Retention: daily+ kept forever; 15m/30m one year;
    # 1m/5m ninety days (chart fodder, not research data).
    caps = {1: 90, 5: 90, 15: 365, 30: 365}
    if interval in caps:
        cutoff = time.time() - caps[interval] * 86400
        stored = {t: c for t, c in stored.items() if t >= cutoff}
    try:
        response = requests.get(
            f'https://api.kraken.com/0/public/OHLC?pair={pair}&interval={interval}', timeout=15)
        candles = _kraken_result(response.json())[key]
    except Exception:
        if stored:
            return [stored[t] for t in sorted(stored)]
        raise
    for c in candles:
        stored[int(c[0])] = {
            'time': int(c[0]), 'open': float(c[1]),
            'high': float(c[2]), 'low': float(c[3]),
            'close': float(c[4]),
            'volume': float(c[6]) if len(c) > 6 else 0.0}
    merged = [stored[t] for t in sorted(stored)]
    try:
        os.makedirs(os.path.dirname(store_path), exist_ok=True)
        _atomic_write_json(merged, store_path)
    except OSError:
        pass
    return merged


def fetch_ohlc(coin, interval=60, coin_map=None):
    """Closing prices for a coin, oldest first, one per candle."""
    return [c['close'] for c in fetch_candles(coin, interval, coin_map)]


# ---------- chart indicators ----------

def sma_series(closes, window):
    """Simple moving average aligned with `closes`.

    Returns a list the same length as closes, with None where the
    window is not yet full (the first window-1 entries).
    """
    if window < 1:
        raise ValueError("SMA window must be at least 1.")
    series = [None] * len(closes)
    running = 0.0
    for i, close in enumerate(closes):
        running += close
        if i >= window:
            running -= closes[i - window]
        if i >= window - 1:
            series[i] = running / window
    return series


def ema_series(closes, window):
    """Exponential moving average aligned with `closes` (None warm-up).

    Seeded with the SMA of the first `window` closes, then smoothed
    with k = 2 / (window + 1), the standard charting definition.
    """
    if window < 1:
        raise ValueError("EMA window must be at least 1.")
    series = [None] * len(closes)
    if len(closes) < window:
        return series
    ema = sum(closes[:window]) / window
    series[window - 1] = ema
    k = 2 / (window + 1)
    for i in range(window, len(closes)):
        ema = closes[i] * k + ema * (1 - k)
        series[i] = ema
    return series


def avg_cost(portfolio, coin):
    """Average cost per coin for the current position, or None.

    Derived by replaying trade history: buys add their dollars to the
    cost basis, sells remove basis in proportion to the amount sold.
    Falls back to a stored portfolio['cost'][coin] total if present.
    Reserved coin (pending sell orders) still counts as held.
    """
    normalize_portfolio(portfolio)
    held = (portfolio['holdings'].get(coin, 0)
            + reserved_amount(portfolio, coin))
    if held <= 0:
        return None
    amount = 0.0
    basis = 0.0
    for trade in portfolio.get('history', []):
        if trade.get('coin', 'BTC') != coin:
            continue
        traded = trade.get('amount', trade.get('btc', 0))
        if trade['type'] == 'buy':
            amount += traded
            basis += trade['dollars']
        elif amount > 0:
            basis -= basis * min(traded, amount) / amount
            amount -= traded
    if amount > 1e-12 and basis > 0:
        return basis / amount
    stored = portfolio.get('cost', {}).get(coin)
    if stored:
        return stored / held
    return None


WS_URL = 'wss://ws.kraken.com/v2'


def ws_symbol(coin):
    """Kraken WebSocket v2 symbol for a coin, e.g. BTC -> 'BTC/USD'.

    The stream uses plain names (BTC, DOGE), unlike the REST pairs
    (XBTUSD, DOGEUSD with reply key XDGUSD), so this is just the coin
    symbol plus /USD for every coin the simulator can hold.
    """
    return f"{coin}/USD"


def parse_ticker_message(message):
    """Parse one Kraken WebSocket v2 message into ticker updates.

    Returns {coin: {'price': float, 'change_pct': float}} for ticker
    snapshot/update messages, and {} for anything else (subscribe
    acknowledgements, heartbeats, status notices), so the caller can
    feed every raw message through it. Accepts the raw JSON string or
    an already-decoded dict.
    """
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except ValueError:
            return {}
    if not isinstance(message, dict) or message.get('channel') != 'ticker':
        return {}
    updates = {}
    for item in message.get('data') or []:
        symbol = item.get('symbol', '')
        if not symbol.endswith('/USD') or 'last' not in item:
            continue
        coin = symbol[:-len('/USD')]
        updates[coin] = {'price': float(item['last']),
                         'change_pct': float(item.get('change_pct', 0.0))}
    return updates


def coin_stats(portfolio):
    """Per-coin money in/out/fees from trade history."""
    stats = {}
    for trade in portfolio.get('history', []):
        coin = trade.get('coin', 'BTC')
        entry = stats.setdefault(coin, {'in': 0.0, 'out': 0.0, 'fees': 0.0})
        fee = trade.get('fee', 0)
        entry['fees'] += fee
        if trade['type'] == 'buy':
            entry['in'] += trade['dollars']
        else:
            entry['out'] += trade['dollars'] - fee
    return stats


def record_trade(portfolio, kind, coin, dollars, amount, price, fee=0.0,
                 source='market'):
    history = portfolio.setdefault('history', [])
    history.append({
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'type': kind,
        'coin': coin,
        'dollars': dollars,
        'amount': amount,
        'price': price,
        'fee': round(fee, 4),
        'source': source,
    })


# ---------- core trade execution (shared by CLI, GUI, and tests) ----------

def apply_buy(portfolio, coin, dollars, price, reserved=False, source='market'):
    """Buy `dollars` worth of `coin` at `price`. Returns (amount, fee).

    With reserved=True the cash was already set aside when a limit order
    was placed, so it is not deducted again.
    """
    normalize_portfolio(portfolio)
    if not math.isfinite(dollars) or dollars <= 0:
        raise ValueError("Buy amount must be more than $0.")
    if not math.isfinite(price) or price <= 0:
        raise ValueError("Price must be more than $0.")
    if not reserved and dollars > portfolio['cash']:
        raise ValueError(f"Not enough cash. You have ${portfolio['cash']:,.2f}.")
    fee = dollars * FEE_RATE
    amount = (dollars - fee) / price
    if not reserved:
        portfolio['cash'] -= dollars
    portfolio['holdings'][coin] = portfolio['holdings'].get(coin, 0) + amount
    record_trade(portfolio, 'buy', coin, dollars, amount, price, fee, source)
    return amount, fee


def apply_sell(portfolio, coin, dollars, price, reserved_amount=0.0,
               source='market'):
    """Sell `dollars` worth of `coin` at `price`. Returns (amount, fee).

    reserved_amount is coin already set aside by a limit sell order; any
    of it not needed for the sale goes back into holdings.
    """
    normalize_portfolio(portfolio)
    if not math.isfinite(dollars) or dollars <= 0:
        raise ValueError("Sell amount must be more than $0.")
    if not math.isfinite(price) or price <= 0:
        raise ValueError("Price must be more than $0.")
    amount = dollars / price
    held = portfolio['holdings'].get(coin, 0)
    if amount > held + reserved_amount + 1e-12:
        available = (held + reserved_amount) * price
        raise ValueError(f"Not enough {coin}. You have ${available:,.2f} worth.")
    fee = dollars * FEE_RATE
    portfolio['cash'] += dollars - fee
    portfolio['holdings'][coin] = max(0.0, held + reserved_amount - amount)
    record_trade(portfolio, 'sell', coin, dollars, amount, price, fee, source)
    return amount, fee


# ---------- limit orders ----------

def pending_orders(portfolio):
    normalize_portfolio(portfolio)
    return [o for o in portfolio['orders'] if o.get('status') == 'pending']


def reserved_cash(portfolio):
    """Cash set aside by pending limit buy orders (still your money)."""
    return sum(o['dollars'] for o in pending_orders(portfolio)
               if o['type'] == 'buy')


def reserved_amount(portfolio, coin):
    """Coin set aside by pending limit sell orders (still your coin)."""
    return sum(o.get('reserved_amount', 0.0) for o in pending_orders(portfolio)
               if o['type'] == 'sell' and o['coin'] == coin)


def place_limit_order(portfolio, kind, coin, dollars, limit_price):
    """Place a limit order, reserving the cash (buy) or coin (sell).

    A limit buy fills when the price is at or below the limit; a limit
    sell fills when the price is at or above it. Reserving up front means
    the money/coin cannot be spent twice while the order waits.
    """
    normalize_portfolio(portfolio)
    if kind not in ('buy', 'sell'):
        raise ValueError("Limit order type must be 'buy' or 'sell'.")
    coin_map = get_coins(portfolio)
    if coin not in coin_map:
        raise ValueError(f"Unknown coin '{coin}'. Coins: {', '.join(coin_map)}")
    dollars = round(dollars, 2)
    if not math.isfinite(dollars) or dollars <= 0:
        raise ValueError("Limit order amount must be more than $0.")
    if not math.isfinite(limit_price) or limit_price <= 0:
        raise ValueError("Limit price must be more than $0.")
    order = {
        'id': portfolio['next_order_id'],
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'kind': 'limit',
        'type': kind,
        'coin': coin,
        'dollars': dollars,
        'limit_price': limit_price,
        'reserved_amount': 0.0,
        'status': 'pending',
    }
    if kind == 'buy':
        if dollars > portfolio['cash']:
            raise ValueError(
                f"Not enough cash. You have ${portfolio['cash']:,.2f} available.")
        portfolio['cash'] -= dollars
    else:
        needed = dollars / limit_price
        held = portfolio['holdings'].get(coin, 0)
        if needed > held + 1e-12:
            raise ValueError(
                f"Not enough {coin}. At the limit price you need "
                f"{needed:.8f} {coin} but hold {held:.8f}.")
        portfolio['holdings'][coin] = max(0.0, held - needed)
        order['reserved_amount'] = needed
    portfolio['next_order_id'] += 1
    portfolio['orders'].append(order)
    return order


PROTECTIVE_KINDS = ('stop_loss', 'take_profit', 'trailing_stop')


def place_protective_order(portfolio, kind, coin, dollars, trigger,
                           current_price=None):
    """Place a protective sell order, reserving the coin up front.

    kind is 'stop_loss' (sell when price <= trigger), 'take_profit'
    (sell when price >= trigger), or 'trailing_stop' (sell when the
    price falls `trigger` percent below its peak since placement).
    For stop-loss/take-profit, trigger is a price and the reserved
    coin is dollars/trigger. For a trailing stop, trigger is a
    percent (5 means 5%) and the reserved coin is dollars/current
    price; pass current_price so the peak and reservation start now.
    Without current_price both start at the first processed price.
    At fill time the sale is capped at the reserved coin's value, so
    a gap through a stop-loss sells the reserved coin for whatever
    it is then worth rather than failing.
    """
    normalize_portfolio(portfolio)
    dollars = round(dollars, 2) if dollars == dollars else dollars
    if kind not in PROTECTIVE_KINDS:
        raise ValueError(f"Protective order kind must be one of "
                         f"{', '.join(PROTECTIVE_KINDS)}.")
    coin_map = get_coins(portfolio)
    if coin not in coin_map:
        raise ValueError(f"Unknown coin '{coin}'. Coins: {', '.join(coin_map)}")
    if not math.isfinite(dollars) or dollars <= 0:
        raise ValueError("Order amount must be more than $0.")
    if not math.isfinite(trigger) or trigger <= 0:
        raise ValueError("Trigger must be more than $0.")
    if kind == 'trailing_stop' and trigger >= 100:
        raise ValueError("Trailing stop percent must be under 100.")
    if current_price is not None and (not math.isfinite(current_price) or current_price <= 0):
        raise ValueError("Current price must be more than $0.")
    order = {
        'id': portfolio['next_order_id'],
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'kind': kind,
        'type': 'sell',
        'coin': coin,
        'dollars': dollars,
        'reserved_amount': 0.0,
        'status': 'pending',
    }
    if kind == 'trailing_stop':
        order['trail_percent'] = trigger
        order['peak_price'] = current_price
        reference = current_price
    else:
        order['trigger_price'] = trigger
        order['limit_price'] = trigger  # kept for older display code
        reference = trigger
    if reference is not None:
        needed = dollars / reference
        held = portfolio['holdings'].get(coin, 0)
        if needed > held + 1e-12:
            raise ValueError(
                f"Not enough {coin}. This order needs {needed:.8f} {coin} "
                f"set aside but you hold {held:.8f}.")
        portfolio['holdings'][coin] = max(0.0, held - needed)
        order['reserved_amount'] = needed
    portfolio['next_order_id'] += 1
    portfolio['orders'].append(order)
    return order


def cancel_order(portfolio, order_id):
    """Cancel a pending order and return its reserved cash/coin."""
    normalize_portfolio(portfolio)
    for order in portfolio['orders']:
        if order.get('id') == order_id:
            if order.get('status') != 'pending':
                raise ValueError(
                    f"Order #{order_id} is already {order.get('status')}.")
            if order['type'] == 'buy':
                portfolio['cash'] += order['dollars']
            else:
                coin = order['coin']
                portfolio['holdings'][coin] = (
                    portfolio['holdings'].get(coin, 0)
                    + order.get('reserved_amount', 0.0))
            order['status'] = 'cancelled'
            return order
    raise ValueError(f"No order #{order_id}.")


def format_order(order):
    kind = order.get('kind', 'limit')
    head = f"#{order['id']}  {order['status'].upper():9}  "
    tail = f"  (placed {order['time']})"
    if kind == 'stop_loss':
        line = (head + f"STOP-LOSS SELL ${order['dollars']:,.2f} "
                f"{order['coin']} when price <= "
                f"{format_price(order['trigger_price'])}" + tail)
    elif kind == 'take_profit':
        line = (head + f"TAKE-PROFIT SELL ${order['dollars']:,.2f} "
                f"{order['coin']} when price >= "
                f"{format_price(order['trigger_price'])}" + tail)
    elif kind == 'trailing_stop':
        peak = order.get('peak_price')
        peak_text = (f", peak {format_price(peak)}, triggers at "
                     f"{format_price(peak * (1 - order['trail_percent'] / 100))}"
                     if peak else ", peak not set yet")
        line = (head + f"TRAILING STOP SELL ${order['dollars']:,.2f} "
                f"{order['coin']} on a {order['trail_percent']:g}% drop"
                f"{peak_text}" + tail)
    else:
        direction = '<=' if order['type'] == 'buy' else '>='
        line = (head + f"LIMIT {order['type'].upper()} "
                f"${order['dollars']:,.2f} {order['coin']} when price "
                f"{direction} {format_price(order['limit_price'])}" + tail)
    if order.get('status') == 'filled':
        line += f"  filled at {format_price(order['fill_price'])}"
    return line


def process_orders(portfolio, prices):
    """Fill pending orders whose price condition is met.

    `prices` maps coin -> current price. Limit orders fill at the
    market price; protective orders (stop-loss / take-profit /
    trailing stop) sell up to their dollar amount, capped at the
    reserved coin's current value. Returns event strings.
    """
    events = []
    labels = {'limit': 'Limit order', 'stop_loss': 'Stop-loss',
              'take_profit': 'Take-profit',
              'trailing_stop': 'Trailing stop'}
    for order in pending_orders(portfolio):
        coin = order['coin']
        if coin not in prices:
            continue
        price = prices[coin]
        kind = order.get('kind', 'limit')
        if kind == 'trailing_stop':
            if order.get('peak_price') is None:
                # No price was known at placement: start the peak and
                # reserve the coin now.
                needed = order['dollars'] / price
                held = portfolio['holdings'].get(coin, 0)
                if needed > held + 1e-12:
                    order['status'] = 'cancelled'
                    events.append(
                        f"Trailing stop #{order['id']} cancelled: not "
                        f"enough {coin} to reserve ({held:.8f} held).")
                    continue
                portfolio['holdings'][coin] = max(0.0, held - needed)
                order['reserved_amount'] = needed
                order['peak_price'] = price
                continue
            order['peak_price'] = max(order['peak_price'], price)
            triggered = price <= order['peak_price'] * (
                1 - order['trail_percent'] / 100)
        elif kind == 'stop_loss':
            triggered = price <= order['trigger_price']
        elif kind == 'take_profit':
            triggered = price >= order['trigger_price']
        else:
            triggered = (price <= order['limit_price']
                         if order['type'] == 'buy'
                         else price >= order['limit_price'])
        if not triggered:
            continue
        if kind == 'limit' and order['type'] == 'buy':
            amount, fee = apply_buy(portfolio, coin, order['dollars'], price,
                                    reserved=True, source='limit')
            verb = 'Bought'
            dollars = order['dollars']
        else:
            reserved = order.get('reserved_amount', 0.0)
            dollars = min(order['dollars'], reserved * price)
            amount, fee = apply_sell(portfolio, coin, dollars, price,
                                     reserved_amount=reserved, source=kind)
            verb = 'Sold'
        order['status'] = 'filled'
        order['fill_price'] = price
        order['filled_time'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        events.append(
            f"{labels[kind]} #{order['id']} filled: {verb} {amount:.8f} "
            f"{coin} for ${dollars:,.2f} at {format_price(price)} "
            f"(fee ${fee:,.2f}).")
    return events


# ---------- price alerts ----------

def active_alerts(portfolio):
    normalize_portfolio(portfolio)
    return [a for a in portfolio['alerts'] if a.get('status') == 'active']


def place_alert(portfolio, coin, direction, target_price):
    """Alert when `coin` goes at/above or at/below `target_price`."""
    normalize_portfolio(portfolio)
    coin_map = get_coins(portfolio)
    if coin not in coin_map:
        raise ValueError(f"Unknown coin '{coin}'. Coins: {', '.join(coin_map)}")
    if direction not in ('above', 'below'):
        raise ValueError("Alert direction must be 'above' or 'below'.")
    if not math.isfinite(target_price) or target_price <= 0:
        raise ValueError("Alert price must be more than $0.")
    alert = {
        'id': portfolio['next_alert_id'],
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'coin': coin,
        'direction': direction,
        'target_price': target_price,
        'status': 'active',
    }
    portfolio['next_alert_id'] += 1
    portfolio['alerts'].append(alert)
    return alert


def delete_alert(portfolio, alert_id):
    normalize_portfolio(portfolio)
    for alert in portfolio['alerts']:
        if alert.get('id') == alert_id:
            portfolio['alerts'].remove(alert)
            return alert
    raise ValueError(f"No price alert #{alert_id}.")


def format_alert(alert):
    line = (f"#{alert['id']}  {alert['status'].upper():9}  "
            f"{alert['coin']} {alert['direction']} "
            f"{format_price(alert['target_price'])}  (set {alert['time']})")
    if alert.get('status') == 'triggered':
        line += f"  triggered at {format_price(alert['trigger_price'])}"
    return line


def process_alerts(portfolio, prices):
    """Trigger active alerts whose condition is met. Each fires once."""
    events = []
    for alert in active_alerts(portfolio):
        coin = alert['coin']
        if coin not in prices:
            continue
        price = prices[coin]
        triggered = (price >= alert['target_price']
                     if alert['direction'] == 'above'
                     else price <= alert['target_price'])
        if not triggered:
            continue
        alert['status'] = 'triggered'
        alert['trigger_price'] = price
        alert['triggered_time'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        events.append(
            f"Price alert #{alert['id']}: {coin} is {alert['direction']} "
            f"{format_price(alert['target_price'])} "
            f"(now {format_price(price)}).")
    return events


def process_orders_and_alerts(portfolio, prices):
    """Check limit orders first, then alerts. Returns event strings."""
    return process_orders(portfolio, prices) + process_alerts(portfolio, prices)


def trailing_order_state(portfolio):
    """Snapshot of pending trailing stops' peak/reservation.

    process_orders can change these without producing an event (the
    peak rises, or a deferred stop reserves its coin at the first
    price). Callers that reload portfolio.json each cycle must save
    when this state changes, or the peak is forgotten and the stop
    trails from a stale, lower peak.
    """
    return {order['id']: (order.get('peak_price'),
                           order.get('reserved_amount', 0.0))
            for order in pending_orders(portfolio)
            if order.get('kind') == 'trailing_stop'}


# ---------- coin management ----------

def _clean_symbol(symbol):
    symbol = str(symbol).strip().upper()
    if not re.fullmatch(r'[A-Z0-9]{2,10}', symbol):
        raise ValueError(f"'{symbol}' is not a valid coin symbol "
                         f"(2-10 letters/numbers, e.g. PEPE).")
    return symbol


def _clean_pair(value, label):
    value = str(value).strip().upper()
    if not re.fullmatch(r'[A-Z0-9]{3,20}', value):
        raise ValueError(f"'{value}' is not a valid Kraken {label} "
                         f"(letters/numbers, e.g. PEPEUSD).")
    return value


def format_coin(symbol, pair, key):
    return f"{symbol}: pair {pair}, reply key {key}"


def add_coin(portfolio, symbol, pair=None, key=None):
    """Add a coin to the user's list. Pair defaults to <SYMBOL>USD and
    the reply key defaults to the pair; the CLI/GUI verify both against
    Kraken (via resolve_coin_pair) before calling this."""
    normalize_portfolio(portfolio)
    symbol = _clean_symbol(symbol)
    if symbol in get_coins(portfolio):
        raise ValueError(f"{symbol} is already in your coin list. "
                         f"Use update-coin to change its pair.")
    pair = _clean_pair(pair or f'{symbol}USD', 'pair')
    key = _clean_pair(key or pair, 'reply key')
    portfolio['coins'][symbol] = [pair, key]
    return symbol, pair, key


def update_coin(portfolio, symbol, pair=None, key=None):
    """Change a coin's Kraken pair and/or reply key."""
    normalize_portfolio(portfolio)
    symbol = _clean_symbol(symbol)
    coins = get_coins(portfolio)
    if symbol not in coins:
        raise ValueError(f"{symbol} is not in your coin list. "
                         f"Coins: {', '.join(coins)}")
    if pair is None and key is None:
        raise ValueError("Nothing to update: give a new pair and/or reply key.")
    old_pair, old_key = coins[symbol]
    pair = _clean_pair(pair, 'pair') if pair else old_pair
    key = _clean_pair(key, 'reply key') if key else old_key
    portfolio['coins'][symbol] = [pair, key]
    return symbol, pair, key


def coin_in_use(portfolio, symbol):
    """Reasons a coin cannot be removed right now (empty list = safe)."""
    normalize_portfolio(portfolio)
    reasons = []
    if portfolio['holdings'].get(symbol, 0) > 0:
        reasons.append(f"you hold {portfolio['holdings'][symbol]:.8f} {symbol}")
    if reserved_amount(portfolio, symbol) > 0:
        reasons.append(f"{symbol} is reserved by a pending limit sell")
    if any(o['coin'] == symbol for o in pending_orders(portfolio)):
        reasons.append(f"a pending limit order uses {symbol}")
    if any(a['coin'] == symbol for a in active_alerts(portfolio)):
        reasons.append(f"an active price alert uses {symbol}")
    return reasons


def remove_coin(portfolio, symbol):
    """Remove a coin from the user's list.

    Blocked while the coin is held, reserved, or referenced by a pending
    order or active alert — sell/cancel/delete those first. Past trades
    in history are kept either way.
    """
    normalize_portfolio(portfolio)
    symbol = _clean_symbol(symbol)
    coins = get_coins(portfolio)
    if symbol not in coins:
        raise ValueError(f"{symbol} is not in your coin list. "
                         f"Coins: {', '.join(coins)}")
    if len(coins) == 1:
        raise ValueError("Cannot remove your last coin. Add another coin first.")
    reasons = coin_in_use(portfolio, symbol)
    if reasons:
        raise ValueError(f"Cannot remove {symbol}: " + '; '.join(reasons) + '.')
    pair, key = coins[symbol]
    del portfolio['coins'][symbol]
    return symbol, pair, key


def reset_coins(portfolio):
    """Restore the default coin set.

    Blocked if a coin that would disappear is still held or in use.
    """
    normalize_portfolio(portfolio)
    blockers = [symbol for symbol in get_coins(portfolio)
                if symbol not in DEFAULT_COINS and coin_in_use(portfolio, symbol)]
    if blockers:
        raise ValueError("Cannot reset coins: " + ', '.join(blockers)
                         + " would be removed but are still held or in use. "
                         "Sell/cancel/delete those first.")
    portfolio['coins'] = default_coins_json()
    return get_coins(portfolio)


def parse_trade_args(args, command, coin_map=None):
    coin_map = coin_map or DEFAULT_COINS
    """Accept 'buy 100' (BTC, old style) or 'buy ETH 100' (new style).

    Returns (coin, dollars) or None after printing an error.
    """
    if not args:
        print(f"Usage: python paper_trade.py {command} [COIN] <dollars>")
        print(f"Coins: {', '.join(coin_map)}")
        return None
    coin = default_coin(coin_map)
    if args[0].upper() in coin_map:
        coin = args[0].upper()
        args = args[1:]
        if not args:
            print(f"Usage: python paper_trade.py {command} {coin} <dollars>")
            return None
    try:
        dollars = float(args[0])
    except ValueError:
        print(f"Error: '{args[0]}' is not a coin ({', '.join(coin_map)}) or a number of dollars.")
        return None
    if not math.isfinite(dollars) or dollars <= 0:
        print(f"Error: {command} amount must be more than $0.")
        return None
    return coin, dollars


def parse_limit_args(args, coin_map=None):
    coin_map = coin_map or DEFAULT_COINS
    """Parse 'limit buy ETH 100 3000' -> (kind, coin, dollars, limit).

    The coin is optional: 'limit buy 100 3000' means BTC.
    Returns None after printing an error.
    """
    usage = ("Usage: python paper_trade.py limit <buy|sell> [COIN] "
             "<dollars> <limit price>")
    if len(args) < 3 or args[0].lower() not in ('buy', 'sell'):
        print(usage)
        print(f"Coins: {', '.join(coin_map)}")
        return None
    kind = args[0].lower()
    rest = args[1:]
    coin = default_coin(coin_map)
    if rest[0].upper() in coin_map:
        coin = rest[0].upper()
        rest = rest[1:]
    if len(rest) != 2:
        print(usage)
        return None
    try:
        dollars = float(rest[0])
        limit_price = float(rest[1])
    except ValueError:
        print("Error: dollars and limit price must be numbers.")
        return None
    if not math.isfinite(dollars) or dollars <= 0 or not math.isfinite(limit_price) or limit_price <= 0:
        print("Error: dollars and limit price must be more than $0.")
        return None
    return kind, coin, dollars, limit_price


def parse_alert_args(args, coin_map=None):
    coin_map = coin_map or DEFAULT_COINS
    """Parse 'alert ETH above 4000' -> (coin, direction, target price).

    The coin is optional: 'alert above 100000' means BTC.
    Returns None after printing an error.
    """
    usage = ("Usage: python paper_trade.py alert [COIN] "
             "<above|below> <target price>")
    coin = default_coin(coin_map)
    if args and args[0].upper() in coin_map:
        coin = args[0].upper()
        args = args[1:]
    if len(args) != 2 or args[0].lower() not in ('above', 'below'):
        print(usage)
        print(f"Coins: {', '.join(coin_map)}")
        return None
    try:
        target_price = float(args[1])
    except ValueError:
        print("Error: target price must be a number.")
        return None
    if not math.isfinite(target_price) or target_price <= 0:
        print("Error: target price must be more than $0.")
        return None
    return coin, args[0].lower(), target_price


def parse_protective_args(args, command, coin_map=None):
    coin_map = coin_map or DEFAULT_COINS
    """Parse 'stop-loss ETH 100 3000' -> (coin, dollars, trigger).

    The coin is optional (BTC default). For trailing-stop the trigger
    is a percent and may carry a % sign: 'trailing-stop ETH 100 5%'.
    Returns None after printing an error.
    """
    trigger_name = 'percent' if command == 'trailing-stop' else 'price'
    usage = (f"Usage: python paper_trade.py {command} [COIN] "
             f"<dollars> <{trigger_name}>")
    coin = default_coin(coin_map)
    if args and args[0].upper() in coin_map:
        coin = args[0].upper()
        args = args[1:]
    if len(args) != 2:
        print(usage)
        print(f"Coins: {', '.join(coin_map)}")
        return None
    try:
        dollars = float(args[0])
        trigger = float(args[1].rstrip('%'))
    except ValueError:
        print(f"Error: dollars and {trigger_name} must be numbers.")
        return None
    if not math.isfinite(dollars) or dollars <= 0 or not math.isfinite(trigger) or trigger <= 0:
        print(f"Error: dollars and {trigger_name} must be more than $0.")
        return None
    if command == 'trailing-stop' and trigger >= 100:
        print("Error: trailing stop percent must be under 100.")
        return None
    return coin, dollars, trigger


# ---------- portfolio value history ----------

def total_value(portfolio, prices):
    """Cash + reserved cash + holdings + reserved coin, at `prices`."""
    normalize_portfolio(portfolio)
    total = portfolio['cash'] + reserved_cash(portfolio)
    coins = set(portfolio['holdings']) | {
        o['coin'] for o in pending_orders(portfolio) if o['type'] == 'sell'}
    for coin in coins:
        amount = (portfolio['holdings'].get(coin, 0)
                  + reserved_amount(portfolio, coin))
        total += amount * prices.get(coin, 0.0)
    return total


def record_value_snapshot(portfolio, prices, now=None,
                          min_interval_seconds=300):
    """Append a total-value snapshot, throttled to one per interval.

    Returns the snapshot dict, or None if the last snapshot is too
    recent. History is capped at 2000 entries (oldest dropped), which
    at one per 5 minutes covers about a week of GUI uptime.
    """
    normalize_portfolio(portfolio)
    held = {c for c, a in portfolio['holdings'].items() if a > 0}
    held |= {o['coin'] for o in portfolio.get('orders', [])
             if o.get('status') == 'pending'
             and o.get('reserved_amount', 0) > 0}
    if held - set(prices):
        return None  # missing price would log a false crash dip
    now = now or datetime.now()
    history = portfolio['value_history']
    if history:
        try:
            last = datetime.strptime(history[-1]['time'],
                                     '%Y-%m-%d %H:%M:%S')
        except (KeyError, ValueError):
            last = None
        if last and (now - last).total_seconds() < min_interval_seconds:
            return None
    snapshot = {'time': now.strftime('%Y-%m-%d %H:%M:%S'),
                'value': round(total_value(portfolio, prices), 2)}
    history.append(snapshot)
    del history[:-2000]
    return snapshot


# ---------- allocation, reset, export, backtesting ----------

def allocation(portfolio, prices):
    """Portfolio breakdown for the donut chart.

    Returns [(label, value, percent), ...] sorted largest first: one
    slice for cash (including cash reserved by limit orders) and one
    per coin held (including coin reserved by pending limit sells).
    """
    normalize_portfolio(portfolio)
    slices = [('Cash', portfolio['cash'] + reserved_cash(portfolio))]
    for coin in get_coins(portfolio):
        held = (portfolio['holdings'].get(coin, 0)
                + reserved_amount(portfolio, coin))
        if held > 0 and coin in prices:
            slices.append((coin, held * prices[coin]))
    total = sum(value for _label, value in slices)
    if total <= 0:
        return []
    result = [(label, value, value / total * 100)
              for label, value in slices if value > 0]
    result.sort(key=lambda item: item[1], reverse=True)
    return result


def reset_portfolio(portfolio):
    """Start over with fresh cash. The user's coin list and saved
    strategy definitions (strategies.json) are kept; live strategy
    runs are cleared with the rest of the account state."""
    normalize_portfolio(portfolio)
    coins = portfolio.get('coins')
    # A not-yet-migrated legacy list must survive the reset too; the
    # next save_portfolio moves it into strategies.json.
    legacy = portfolio.get('strategies')
    portfolio.clear()
    portfolio.update({'cash': STARTING_CASH, 'holdings': {}, 'cost': {},
                      'history': [], 'orders': [], 'alerts': [],
                      'value_history': [], 'strategy_runs': [],
                      'next_order_id': 1, 'next_alert_id': 1})
    if coins:
        portfolio['coins'] = coins
    if legacy:
        portfolio['strategies'] = legacy
    normalize_portfolio(portfolio)
    return portfolio


def export_history_csv(portfolio, path='history.csv'):
    """Write trade history to a CSV file; returns the row count."""
    normalize_portfolio(portfolio)
    rows = portfolio.get('history', [])
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(['time', 'type', 'coin', 'dollars', 'amount',
                         'price', 'fee', 'source'])
        for trade in rows:
            writer.writerow([trade.get('time', ''), trade.get('type', ''),
                             trade.get('coin', 'BTC'),
                             f"{trade.get('dollars', 0):.2f}",
                             f"{trade.get('amount', trade.get('btc', 0)):.8f}",
                             f"{trade.get('price', 0):.8f}",
                             f"{trade.get('fee', 0):.4f}",
                             trade.get('source', 'market')])
    return len(rows)


def export_report_csv(portfolio, prices, path='report.csv'):
    """Write the per-coin P/L report to a CSV file; returns row count."""
    normalize_portfolio(portfolio)
    stats = coin_stats(portfolio)
    for coin, amount in portfolio['holdings'].items():
        if amount > 0 or reserved_amount(portfolio, coin) > 0:
            stats.setdefault(coin, {'in': 0.0, 'out': 0.0, 'fees': 0.0})
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(['coin', 'money_in', 'money_out', 'held_value',
                         'fees', 'net', 'net_percent'])
        for coin in sorted(stats):
            entry = stats[coin]
            held = (portfolio['holdings'].get(coin, 0)
                    + reserved_amount(portfolio, coin))
            value = held * prices.get(coin, 0) if held > 0 else 0.0
            net = entry['out'] + value - entry['in']
            percent = (net / entry['in'] * 100) if entry['in'] else 0.0
            label = coin + (' (no price - removed)'
                            if held > 0 and coin not in prices
                            else '')
            writer.writerow([label, f"{entry['in']:.2f}",
                             f"{entry['out']:.2f}", f"{value:.2f}",
                             f"{entry['fees']:.2f}", f"{net:.2f}",
                             f"{percent:.2f}"])
    return len(stats)


def _history_rows(portfolio):
    rows = [['time', 'type', 'coin', 'dollars', 'amount', 'price', 'fee',
             'source']]
    for trade in portfolio.get('history', []):
        rows.append([trade.get('time', ''), trade.get('type', ''),
                     trade.get('coin', 'BTC'), trade.get('dollars', 0),
                     trade.get('amount', trade.get('btc', 0)),
                     trade.get('price', 0), trade.get('fee', 0),
                     trade.get('source', 'market')])
    return rows


def _report_rows(portfolio, prices):
    stats = coin_stats(portfolio)
    for coin, amount in portfolio['holdings'].items():
        if amount > 0 or reserved_amount(portfolio, coin) > 0:
            stats.setdefault(coin, {'in': 0.0, 'out': 0.0, 'fees': 0.0})
    rows = [['coin', 'money_in', 'money_out', 'held_value', 'fees', 'net',
             'net_percent']]
    for coin in sorted(stats):
        entry = stats[coin]
        held = (portfolio['holdings'].get(coin, 0)
                + reserved_amount(portfolio, coin))
        missing = held > 0 and coin not in prices
        value = held * prices.get(coin, 0) if held > 0 else 0.0
        net = entry['out'] + value - entry['in']
        percent = (net / entry['in'] * 100) if entry['in'] else 0.0
        rows.append([coin + (' (no price - removed)' if missing
                             else ''), entry['in'], entry['out'],
                     value, entry['fees'], net, percent])
    return rows


def _xlsx_sheet_xml(rows):
    """One worksheet as SpreadsheetML. Numbers stay numbers (so Excel
    can sum them); strings use inlineStr, avoiding a shared-strings
    table. This keeps .xlsx export dependency-free: an .xlsx file is
    just a zip of XML parts, all writable with the standard library."""
    def column_name(index):
        name = ''
        index += 1
        while index:
            index, remainder = divmod(index - 1, 26)
            name = chr(65 + remainder) + name
        return name

    parts = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
             '<worksheet xmlns="http://schemas.openxmlformats.org/'
             'spreadsheetml/2006/main"><sheetData>']
    for row_index, row in enumerate(rows, start=1):
        parts.append(f'<row r="{row_index}">')
        for col_index, value in enumerate(row):
            ref = f'{column_name(col_index)}{row_index}'
            if isinstance(value, (int, float)):
                parts.append(f'<c r="{ref}"><v>{value!r}</v></c>')
            else:
                parts.append(f'<c r="{ref}" t="inlineStr"><is><t>'
                             f'{xml_escape(str(value))}</t></is></c>')
        parts.append('</row>')
    parts.append('</sheetData></worksheet>')
    return ''.join(parts)


def export_xlsx(portfolio, prices, path='portfolio.xlsx'):
    """Write history + report as a two-sheet Excel workbook.

    Returns (history_rows, report_rows) excluding headers.
    """
    normalize_portfolio(portfolio)
    sheets = [('History', _history_rows(portfolio)),
              ('Report', _report_rows(portfolio, prices))]
    content_types = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                     '<Types xmlns="http://schemas.openxmlformats.org/'
                     'package/2006/content-types">',
                     '<Default Extension="rels" ContentType="application/'
                     'vnd.openxmlformats-package.relationships+xml"/>',
                     '<Default Extension="xml" ContentType="application/xml"/>',
                     '<Override PartName="/xl/workbook.xml" ContentType='
                     '"application/vnd.openxmlformats-officedocument.'
                     'spreadsheetml.sheet.main+xml"/>']
    for i in range(len(sheets)):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.'
            f'spreadsheetml.worksheet+xml"/>')
    content_types.append('</Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.'
            'org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>')
    workbook_sheets = ''.join(
        f'<sheet name="{xml_escape(name)}" sheetId="{i + 1}" '
        f'r:id="rId{i + 1}"/>'
        for i, (name, _rows) in enumerate(sheets))
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/'
                'spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/'
                f'2006/relationships"><sheets>{workbook_sheets}</sheets>'
                '</workbook>')
    workbook_rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                     '<Relationships xmlns="http://schemas.openxmlformats.'
                     'org/package/2006/relationships">']
    for i in range(len(sheets)):
        workbook_rels.append(
            f'<Relationship Id="rId{i + 1}" Type="http://schemas.'
            f'openxmlformats.org/officeDocument/2006/relationships/'
            f'worksheet" Target="worksheets/sheet{i + 1}.xml"/>')
    workbook_rels.append('</Relationships>')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', ''.join(content_types))
        archive.writestr('_rels/.rels', rels)
        archive.writestr('xl/workbook.xml', workbook)
        archive.writestr('xl/_rels/workbook.xml.rels',
                         ''.join(workbook_rels))
        for i, (_name, rows) in enumerate(sheets):
            archive.writestr(f'xl/worksheets/sheet{i + 1}.xml',
                             _xlsx_sheet_xml(rows))
    return len(sheets[0][1]) - 1, len(sheets[1][1]) - 1


def sma(values, window, end):
    """Simple moving average of values[end-window+1 .. end]."""
    return sum(values[end - window + 1:end + 1]) / window


def rsi_series(closes, period=14):
    """Relative Strength Index aligned with `closes` (None warm-up).

    Wilder's smoothing: average gain/loss over the first `period`
    changes, then each step blends in 1/period of the new change.
    """
    if period < 1:
        raise ValueError("RSI period must be at least 1.")
    series = [None] * len(closes)
    if len(closes) <= period:
        return series
    gains = losses = 0.0
    for i in range(1, period + 1):
        change = closes[i] - closes[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain, avg_loss = gains / period, losses / period

    def rsi():
        if avg_loss == 0:
            return 100.0 if avg_gain > 0 else 50.0
        return 100 - 100 / (1 + avg_gain / avg_loss)

    series[period] = rsi()
    for i in range(period + 1, len(closes)):
        change = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(change, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-change, 0.0)) / period
        series[i] = rsi()
    return series


def _run_backtest(closes, signals, start_index, strategy,
                  starting_cash=STARTING_CASH, extra=None):
    """Shared backtest engine.

    signals[i] is True (want to hold), False (want cash), or None
    (no opinion yet). All-in/all-out, 0.26% fee per trade, compared
    against buy-and-hold. Also tracks the hourly equity curve for
    max drawdown and an annualized Sharpe ratio (hourly returns,
    sqrt(24*365) scaling, risk-free rate taken as zero).
    """
    cash = starting_cash
    coin = 0.0
    trades = []
    equity = []
    for i, price in enumerate(closes):
        if i >= start_index and signals[i] is not None:
            if signals[i] and cash > 0:
                fee = cash * FEE_RATE
                coin = (cash - fee) / price
                trades.append({'index': i, 'action': 'buy',
                               'price': price, 'fee': fee})
                cash = 0.0
            elif not signals[i] and coin > 0:
                gross = coin * price
                fee = gross * FEE_RATE
                cash = gross - fee
                trades.append({'index': i, 'action': 'sell',
                               'price': price, 'fee': fee})
                coin = 0.0
        equity.append(cash + coin * price)
    final_value = equity[-1]
    bh_coin = starting_cash * (1 - FEE_RATE) / closes[0]
    buy_hold_value = bh_coin * closes[-1] * (1 - FEE_RATE)
    peak = equity[0]
    max_drawdown = 0.0
    for value in equity:
        peak = max(peak, value)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - value) / peak * 100)
    returns = [(equity[i] / equity[i - 1] - 1)
               for i in range(1, len(equity)) if equity[i - 1] > 0]
    sharpe = 0.0
    if len(returns) > 1:
        mean = sum(returns) / len(returns)
        variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
        stdev = math.sqrt(variance)
        if stdev > 0:
            sharpe = mean / stdev * math.sqrt(24 * 365)
    result = {
        'strategy': strategy,
        'starting_cash': starting_cash,
        'final_value': final_value,
        'return_pct': (final_value / starting_cash - 1) * 100,
        'buy_hold_value': buy_hold_value,
        'buy_hold_pct': (buy_hold_value / starting_cash - 1) * 100,
        'trades': trades,
        'still_holding': coin > 0,
        'candles': len(closes),
        'first_price': closes[0],
        'last_price': closes[-1],
        'max_drawdown_pct': max_drawdown,
        'sharpe': sharpe,
    }
    if extra:
        result.update(extra)
    return result


def backtest_sma(closes, fast=24, slow=168, starting_cash=STARTING_CASH):
    """Backtest an SMA-crossover strategy on hourly closing prices.

    Go all-in when the fast average rises above the slow average, sell
    everything when it falls back below. The simulated 0.26% fee
    applies to every trade. Compared against buy-and-hold over the
    same period (also with fees). Past performance, etc.
    """
    if fast < 1 or slow <= fast:
        raise ValueError("Need 1 <= fast < slow (in hours).")
    if len(closes) <= slow:
        raise ValueError(f"Need more than {slow} hourly prices to backtest "
                         f"a {fast}/{slow} crossover; got {len(closes)}.")
    fast_series = sma_series(closes, fast)
    slow_series = sma_series(closes, slow)
    signals = [None if slow_series[i] is None
               else fast_series[i] > slow_series[i]
               for i in range(len(closes))]
    return _run_backtest(closes, signals, slow - 1,
                         f"{fast}h/{slow}h SMA crossover",
                         starting_cash, {'fast': fast, 'slow': slow})


def backtest_rsi(closes, period=14, oversold=30, overbought=70,
                 starting_cash=STARTING_CASH):
    """Backtest an RSI mean-reversion strategy on hourly closes.

    Buy all-in when RSI drops below `oversold`, sell everything when
    it rises above `overbought`; otherwise keep the current position.
    """
    if not 0 < oversold < overbought < 100:
        raise ValueError("Need 0 < oversold < overbought < 100.")
    if len(closes) <= period:
        raise ValueError(f"Need more than {period} hourly prices to "
                         f"backtest RSI; got {len(closes)}.")
    rsi = rsi_series(closes, period)
    signals = []
    holding = False
    for value in rsi:
        if value is None:
            signals.append(None)
            continue
        if value < oversold:
            holding = True
        elif value > overbought:
            holding = False
        signals.append(holding)
    return _run_backtest(
        closes, signals, period,
        f"RSI {period} (buy < {oversold:g}, sell > {overbought:g})",
        starting_cash,
        {'period': period, 'oversold': oversold, 'overbought': overbought})


def sweep_sma(closes, fasts=(6, 12, 24, 48), slows=(72, 168, 336)):
    """Try every fast/slow SMA combo; return results best first.

    Each entry is (fast, slow, return_pct, trade_count). Invalid
    combos (fast >= slow, or not enough candles) are skipped.
    """
    results = []
    for fast in fasts:
        for slow in slows:
            try:
                result = backtest_sma(closes, fast=fast, slow=slow)
            except ValueError:
                continue
            results.append((fast, slow, result['return_pct'],
                            len(result['trades'])))
    results.sort(key=lambda item: item[2], reverse=True)
    return results


def format_backtest(coin, result):
    """Human-readable backtest summary lines (CLI and GUI share these)."""
    days = result['candles'] / 24
    strategy = result.get('strategy') or (
        f"{result.get('fast')}h/{result.get('slow')}h SMA crossover")
    lines = [
        f"Backtest {coin}: {strategy} "
        f"over {result['candles']} hourly candles (~{days:.0f} days)",
        f"Price: {format_price(result['first_price'])} -> "
        f"{format_price(result['last_price'])}",
        f"Strategy: ${result['starting_cash']:,.2f} -> "
        f"${result['final_value']:,.2f} ({result['return_pct']:+.2f}%) "
        f"with {len(result['trades'])} trades"
        + (" (still holding)" if result['still_holding'] else ""),
        f"Max drawdown: {result.get('max_drawdown_pct', 0):.2f}%   "
        f"Sharpe (annualized): {result.get('sharpe', 0):.2f}",
        f"Buy & hold: ${result['starting_cash']:,.2f} -> "
        f"${result['buy_hold_value']:,.2f} ({result['buy_hold_pct']:+.2f}%)",
    ]
    for trade in result['trades']:
        lines.append(f"  candle {trade['index']:4}  {trade['action'].upper():4} "
                     f"@ {format_price(trade['price'])} "
                     f"(fee ${trade['fee']:,.2f})")
    return lines


def format_sweep(coin, results):
    """Ranked SMA sweep lines (CLI and GUI share these)."""
    if not results:
        return [f"SMA sweep {coin}: no valid fast/slow combinations "
                f"for the available candles."]
    lines = [f"SMA sweep {coin}: fast/slow hours ranked by return "
             f"(fees included, buy & hold is the yardstick)"]
    for rank, (fast, slow, return_pct, trades) in enumerate(results, 1):
        lines.append(f"  {rank:2}. {fast:3}h/{slow:3}h  "
                     f"{return_pct:+7.2f}%  ({trades} trades)")
    return lines


def show_portfolio(portfolio):
    normalize_portfolio(portfolio)
    holdings = {coin: amt for coin, amt in portfolio['holdings'].items() if amt > 0}
    reserved_coins = {o['coin'] for o in pending_orders(portfolio)
                      if o['type'] == 'sell'}
    prices = {}
    needed = sorted(set(holdings) | reserved_coins)
    if needed:
        try:
            prices = fetch_prices(needed, get_coins(portfolio))
        except (requests.exceptions.RequestException, KrakenError) as e:
            print(f"Error fetching prices: {e}")
            return
    print(f"Cash: ${portfolio['cash']:,.2f}")
    total = portfolio['cash']
    cash_reserved = reserved_cash(portfolio)
    if cash_reserved:
        total += cash_reserved
        print(f"Reserved in limit buy orders: ${cash_reserved:,.2f}")
    for coin in sorted(holdings):
        amount = holdings[coin]
        if coin not in prices:
            print(f"{coin}: {amount:.8f} {coin} (no price - coin "
                  f"removed from list; value excluded)")
            continue
        value = amount * prices[coin]
        total += value
        print(f"{coin}: {amount:.8f} {coin} @ {format_price(prices[coin])} "
              f"= ${value:,.2f}")
    for coin in sorted(reserved_coins):
        amount = reserved_amount(portfolio, coin)
        if amount > 0 and coin not in prices:
            print(f"{coin} reserved in limit sell orders: "
                  f"{amount:.8f} {coin} (no price - coin removed; "
                  f"value excluded)")
        elif amount > 0:
            value = amount * prices[coin]
            total += value
            print(f"{coin} reserved in limit sell orders: {amount:.8f} {coin} "
                  f"@ {format_price(prices[coin])} = ${value:,.2f}")
    if not holdings and not reserved_coins:
        print("No coins held.")
    print(f"Total value: ${total:,.2f}")
    print(f"Profit/Loss: ${total - STARTING_CASH:,.2f}")


def buy(portfolio, args):
    parsed = parse_trade_args(args, 'buy', get_coins(portfolio))
    if parsed is None:
        return
    coin, dollars = parsed
    if dollars > portfolio['cash']:
        print(f"Error: not enough cash. You have ${portfolio['cash']:,.2f}.")
        return
    try:
        price = fetch_price(coin, get_coins(portfolio))
    except (requests.exceptions.RequestException, KrakenError) as e:
        print(f"Error fetching {coin} price: {e}")
        return
    try:
        amount, fee = apply_buy(portfolio, coin, dollars, price)
    except ValueError as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Bought {amount:.8f} {coin} for ${dollars:,.2f} "
          f"at {format_price(price)} (fee ${fee:,.2f}). "
          f"Cash: ${portfolio['cash']:,.2f}")


def sell(portfolio, args):
    parsed = parse_trade_args(args, 'sell', get_coins(portfolio))
    if parsed is None:
        return
    coin, dollars = parsed
    try:
        price = fetch_price(coin, get_coins(portfolio))
    except (requests.exceptions.RequestException, KrakenError) as e:
        print(f"Error fetching {coin} price: {e}")
        return
    try:
        amount, fee = apply_sell(portfolio, coin, dollars, price)
    except ValueError as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Sold {amount:.8f} {coin} for ${dollars:,.2f} "
          f"at {format_price(price)} (fee ${fee:,.2f}). "
          f"Cash: ${portfolio['cash']:,.2f}")


def show_history(portfolio):
    history = portfolio.get('history', [])
    if not history:
        print("No trades yet.")
        return
    for trade in history:
        # Trades recorded before multi-coin support have no 'coin'/'amount';
        # they were all BTC trades stored under 'btc'.
        coin = trade.get('coin', 'BTC')
        amount = trade.get('amount', trade.get('btc', 0))
        fee = trade.get('fee', 0)
        fee_text = f"  (fee ${fee:,.2f})" if fee else ""
        source = trade.get('source', 'market')
        source_text = f"  [{source}]" if source != 'market' else ""
        print(f"{trade['time']}  {trade['type'].upper():4}  ${trade['dollars']:,.2f}  {amount:.8f} {coin} @ {format_price(trade['price'])}{fee_text}{source_text}")


def build_report(portfolio, prices):
    """Per-coin profit/loss lines, from trade history plus current prices.

    For each coin: money put in (buys), money taken out (sells, after fees),
    current value of what's still held, and the net result.
    """
    normalize_portfolio(portfolio)
    stats = coin_stats(portfolio)
    for coin, amount in portfolio['holdings'].items():
        if amount > 0 or reserved_amount(portfolio, coin) > 0:
            stats.setdefault(coin, {'in': 0.0, 'out': 0.0, 'fees': 0.0})
    for order in pending_orders(portfolio):
        if order['type'] == 'sell':
            stats.setdefault(order['coin'], {'in': 0.0, 'out': 0.0, 'fees': 0.0})

    lines = []
    total_in = total_out = total_value = total_fees = 0.0
    for coin in sorted(stats):
        entry = stats[coin]
        # Coin reserved by a pending limit sell is still owned.
        held = (portfolio['holdings'].get(coin, 0)
                + reserved_amount(portfolio, coin))
        missing = held > 0 and coin not in prices
        value = held * prices.get(coin, 0) if held > 0 else 0.0
        net = entry['out'] + value - entry['in']
        percent = (net / entry['in'] * 100) if entry['in'] else 0.0
        lines.append(
            f"{coin}: in ${entry['in']:,.2f}, out ${entry['out']:,.2f}, "
            f"held ${value:,.2f}, fees ${entry['fees']:,.2f} "
            f"-> {'+' if net >= 0 else '-'}${abs(net):,.2f} ({percent:+.2f}%)"
            + (' (no price - coin removed; held value excluded)'
               if missing else ''))
        total_in += entry['in']
        total_out += entry['out']
        total_value += value
        total_fees += entry['fees']
    if not lines:
        return ["No trades yet."]
    total_net = total_out + total_value - total_in
    total_percent = (total_net / total_in * 100) if total_in else 0.0
    lines.append(
        f"TOTAL: in ${total_in:,.2f}, out ${total_out:,.2f}, "
        f"held ${total_value:,.2f}, fees ${total_fees:,.2f} "
        f"-> {'+' if total_net >= 0 else '-'}${abs(total_net):,.2f} ({total_percent:+.2f}%)")
    return lines


def show_report(portfolio):
    normalize_portfolio(portfolio)
    holdings = {coin: amt for coin, amt in portfolio['holdings'].items() if amt > 0}
    reserved_coins = {o['coin'] for o in pending_orders(portfolio)
                      if o['type'] == 'sell'}
    needed = sorted(set(holdings) | reserved_coins)
    prices = {}
    if needed:
        try:
            prices = fetch_prices(needed, get_coins(portfolio))
        except (requests.exceptions.RequestException, KrakenError) as e:
            print(f"Error fetching prices: {e}")
            return
    for line in build_report(portfolio, prices):
        print(line)


def check_orders_and_alerts(portfolio, quiet=False):
    """Fetch live prices and fill/trigger anything whose condition is met.

    This is the engine: limit orders and alerts are only checked while
    the program runs (this command, placing an order/alert, or the GUI's
    30-second auto-refresh). There is no background daemon.
    """
    normalize_portfolio(portfolio)
    coins = sorted({o['coin'] for o in pending_orders(portfolio)}
                   | {a['coin'] for a in active_alerts(portfolio)})
    if not coins:
        if not quiet:
            print("No pending limit orders or active price alerts to check.")
        return []
    try:
        prices = fetch_prices(coins, get_coins(portfolio))
    except (requests.exceptions.RequestException, KrakenError) as e:
        print(f"Error fetching prices: {e}")
        return []
    peaks_before = trailing_order_state(portfolio)
    events = process_orders_and_alerts(portfolio, prices)
    if events or trailing_order_state(portfolio) != peaks_before:
        save_portfolio(portfolio)
    if events:
        for event in events:
            print(event)
    elif not quiet:
        summary = ', '.join(f"{coin} {format_price(prices[coin])}"
                            for coin in coins if coin in prices) \
            or 'no priced coins'
        print(f"Checked: {summary}. Nothing filled or triggered yet.")
    return events


def limit_command(portfolio, args):
    parsed = parse_limit_args(args, get_coins(portfolio))
    if parsed is None:
        return
    kind, coin, dollars, limit_price = parsed
    try:
        order = place_limit_order(portfolio, kind, coin, dollars, limit_price)
    except ValueError as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Placed {format_order(order)}")
    if kind == 'buy':
        print(f"${dollars:,.2f} cash reserved. Available cash: "
              f"${portfolio['cash']:,.2f}")
    else:
        print(f"{order['reserved_amount']:.8f} {coin} reserved.")
    # A limit order whose condition is already met fills right away.
    check_orders_and_alerts(portfolio, quiet=True)


def show_orders(portfolio):
    normalize_portfolio(portfolio)
    if not portfolio['orders']:
        print("No orders yet.")
        return
    for order in portfolio['orders']:
        print(format_order(order))


def cancel_order_command(portfolio, args):
    if len(args) != 1:
        print("Usage: python paper_trade.py cancel-order <id>")
        return
    try:
        order_id = int(args[0])
    except ValueError:
        print(f"Error: '{args[0]}' is not an order id number.")
        return
    try:
        order = cancel_order(portfolio, order_id)
    except ValueError as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Cancelled {format_order(order)}")
    if order['type'] == 'buy':
        print(f"${order['dollars']:,.2f} returned to cash. "
              f"Cash: ${portfolio['cash']:,.2f}")
    else:
        print(f"{order['reserved_amount']:.8f} {order['coin']} "
              f"returned to holdings.")


def alert_command(portfolio, args):
    parsed = parse_alert_args(args, get_coins(portfolio))
    if parsed is None:
        return
    coin, direction, target_price = parsed
    try:
        alert = place_alert(portfolio, coin, direction, target_price)
    except ValueError as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Set {format_alert(alert)}")
    # If the condition is already true, it triggers right away.
    check_orders_and_alerts(portfolio, quiet=True)


def show_alerts(portfolio):
    normalize_portfolio(portfolio)
    if not portfolio['alerts']:
        print("No price alerts yet.")
        return
    for alert in portfolio['alerts']:
        print(format_alert(alert))


def delete_alert_command(portfolio, args):
    if len(args) != 1:
        print("Usage: python paper_trade.py delete-alert <id>")
        return
    try:
        alert_id = int(args[0])
    except ValueError:
        print(f"Error: '{args[0]}' is not an alert id number.")
        return
    try:
        alert = delete_alert(portfolio, alert_id)
    except ValueError as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Deleted {format_alert(alert)}")


def show_coins(portfolio):
    coin_map = get_coins(portfolio)
    print(f"Your coins ({len(coin_map)}):")
    for symbol, (pair, key) in coin_map.items():
        held = portfolio['holdings'].get(symbol, 0)
        held_text = f"  (holding {held:.8f})" if held > 0 else ""
        print(f"  {format_coin(symbol, pair, key)}{held_text}")


def add_coin_command(portfolio, args):
    if len(args) not in (1, 2):
        print("Usage: python paper_trade.py add-coin <SYMBOL> [KRAKEN_PAIR]")
        print("Example: python paper_trade.py add-coin PEPE")
        print("The pair defaults to <SYMBOL>USD and is verified with Kraken;")
        print("give the pair explicitly if Kraken names it differently "
              "(e.g. add-coin BTC XBTUSD).")
        return
    symbol = args[0].strip().upper()
    pair = args[1].strip().upper() if len(args) == 2 else f'{symbol}USD'
    if symbol in get_coins(portfolio):
        print(f"Error: {symbol} is already in your coin list. "
              f"Use update-coin to change its pair.")
        return
    try:
        key, price = resolve_coin_pair(pair)
        symbol, pair, key = add_coin(portfolio, symbol, pair, key)
    except (requests.exceptions.RequestException, KrakenError, ValueError) as e:
        print(f"Error: could not add {symbol} with pair {pair}: {e}")
        print("Check the symbol/pair on Kraken, then try "
              "add-coin <SYMBOL> <KRAKEN_PAIR>.")
        return
    save_portfolio(portfolio)
    print(f"Added {format_coin(symbol, pair, key)}")
    print(f"{symbol} live price: {format_price(price)}. "
          f"It now appears in prices, the GUI dropdown, and the chart.")


def update_coin_command(portfolio, args):
    if len(args) != 2:
        print("Usage: python paper_trade.py update-coin <SYMBOL> <KRAKEN_PAIR>")
        print("Example: python paper_trade.py update-coin DOGE DOGEUSD")
        return
    symbol, pair = args[0].strip().upper(), args[1].strip().upper()
    if symbol not in get_coins(portfolio):
        print(f"Error: {symbol} is not in your coin list. "
              f"Coins: {', '.join(get_coins(portfolio))}")
        return
    try:
        key, price = resolve_coin_pair(pair)
        symbol, pair, key = update_coin(portfolio, symbol, pair, key)
    except (requests.exceptions.RequestException, KrakenError, ValueError) as e:
        print(f"Error: could not update {symbol} to pair {pair}: {e}")
        return
    save_portfolio(portfolio)
    print(f"Updated {format_coin(symbol, pair, key)}")
    print(f"{symbol} live price: {format_price(price)}.")


def remove_coin_command(portfolio, args):
    if len(args) != 1:
        print("Usage: python paper_trade.py remove-coin <SYMBOL>")
        return
    try:
        symbol, pair, key = remove_coin(portfolio, args[0])
    except ValueError as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Removed {format_coin(symbol, pair, key)} from your coin list.")
    print("Past trades stay in history. Add it back any time with add-coin.")


def reset_coins_command(portfolio):
    try:
        coin_map = reset_coins(portfolio)
    except ValueError as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Coin list reset to the {len(coin_map)} defaults: "
          f"{', '.join(coin_map)}")


def allocation_command(portfolio):
    coin_map = get_coins(portfolio)
    try:
        prices = {c: t['price'] for c, t in
                  fetch_tickers(list(coin_map), coin_map).items()}
    except (requests.exceptions.RequestException, KrakenError) as e:
        print(f"Error fetching prices: {e}")
        return
    print("Allocation:")
    for label, value, percent in allocation(portfolio, prices):
        print(f"  {label:6} ${value:>10,.2f}  {percent:5.1f}%")


def reset_command(portfolio, args):
    if '--yes' not in args:
        answer = input(f"Reset portfolio to ${STARTING_CASH:,} cash? "
                       f"Holdings, history, orders, alerts, and live "
                       f"strategy runs are erased (your coin list and "
                       f"saved strategies in strategies.json are kept). "
                       f"Type 'yes' to confirm: ")
        if answer.strip().lower() != 'yes':
            print("Reset cancelled.")
            return
    reset_portfolio(portfolio)
    save_portfolio(portfolio)
    print(f"Portfolio reset: cash ${STARTING_CASH:,.2f}, no holdings, "
          f"history cleared. Coin list kept ({len(get_coins(portfolio))} coins).")


def export_command(portfolio, args):
    what = args[0].lower() if args else 'all'
    if what not in ('all', 'history', 'report', 'xlsx'):
        print("Usage: python paper_trade.py export [history|report|xlsx|all]")
        return
    if what in ('all', 'history'):
        count = export_history_csv(portfolio)
        print(f"Wrote history.csv ({count} trades).")
    if what in ('all', 'report', 'xlsx'):
        coin_map = get_coins(portfolio)
        try:
            prices = {c: t['price'] for c, t in
                      fetch_tickers(list(coin_map), coin_map).items()}
        except (requests.exceptions.RequestException, KrakenError) as e:
            print(f"Error fetching prices for report: {e}")
            return
        if what in ('all', 'report'):
            count = export_report_csv(portfolio, prices)
            print(f"Wrote report.csv ({count} coins).")
        if what in ('all', 'xlsx'):
            history_rows, report_rows = export_xlsx(portfolio, prices)
            print(f"Wrote portfolio.xlsx (History sheet {history_rows} "
                  f"trades, Report sheet {report_rows} coins).")


def protective_command(portfolio, args, command):
    kinds = {'stop-loss': 'stop_loss', 'take-profit': 'take_profit',
             'trailing-stop': 'trailing_stop'}
    parsed = parse_protective_args(args, command, get_coins(portfolio))
    if parsed is None:
        return
    coin, dollars, trigger = parsed
    try:
        current_price = fetch_price(coin, get_coins(portfolio))
        order = place_protective_order(portfolio, kinds[command], coin,
                                       dollars, trigger,
                                       current_price=current_price)
    except (requests.exceptions.RequestException, KrakenError,
            ValueError) as e:
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"Placed {format_order(order)}")
    print(f"{order['reserved_amount']:.8f} {coin} reserved. "
          f"{coin} is now {format_price(current_price)}.")
    # A stop-loss/take-profit whose condition is already met fills now.
    check_orders_and_alerts(portfolio, quiet=True)


def value_history_command(portfolio):
    normalize_portfolio(portfolio)
    history = portfolio['value_history']
    if not history:
        print("No value snapshots yet. They are recorded while the GUI "
              "runs (every 5 minutes at most).")
        return
    values = [snap['value'] for snap in history]
    first, last = history[0], history[-1]
    change = last['value'] - first['value']
    percent = change / first['value'] * 100 if first['value'] else 0.0
    print(f"Value snapshots: {len(history)} "
          f"({first['time']} to {last['time']})")
    print(f"First: ${first['value']:,.2f}   Last: ${last['value']:,.2f}   "
          f"Change: {'+' if change >= 0 else '-'}${abs(change):,.2f} "
          f"({percent:+.2f}%)")
    print(f"High: ${max(values):,.2f}   Low: ${min(values):,.2f}")
    print("Most recent:")
    for snap in history[-10:]:
        print(f"  {snap['time']}  ${snap['value']:,.2f}")


def backtest_command(portfolio, args):
    coin_map = get_coins(portfolio)
    coin = default_coin(coin_map)
    mode = 'sma'
    numbers = []
    for arg in args:
        lowered = arg.lower()
        if lowered in ('rsi', 'sweep'):
            mode = lowered
        elif arg.upper() in coin_map:
            coin = arg.upper()
        else:
            numbers.append(arg)
    usage = ("Usage: python paper_trade.py backtest [COIN] "
             "[fast_hours] [slow_hours] | backtest rsi [COIN] | "
             "backtest sweep [COIN]")
    try:
        closes = fetch_ohlc(coin, coin_map=coin_map)
        if mode == 'rsi':
            if numbers:
                print(usage)
                return
            lines = format_backtest(coin, backtest_rsi(closes))
        elif mode == 'sweep':
            if numbers:
                print(usage)
                return
            lines = format_sweep(coin, sweep_sma(closes))
        else:
            fast = int(numbers[0]) if len(numbers) > 0 else 24
            slow = int(numbers[1]) if len(numbers) > 1 else 168
            lines = format_backtest(
                coin, backtest_sma(closes, fast=fast, slow=slow))
    except ValueError as e:
        # int() failures land here too; distinguish by message shape.
        if 'invalid literal' in str(e):
            print(usage)
        else:
            print(f"Error: {e}")
        return
    except (requests.exceptions.RequestException, KrakenError) as e:
        print(f"Error: {e}")
        return
    for line in lines:
        print(line)


def parse_lab_args(args, coin_map):
    """Parse `lab [COIN] [backend] [rounds] [interval]
    [multi|single] [save-rank=N] goal...`.

    Returns (coin, backend, rounds, interval, multi, save_rank,
    goal). Coin/backend/rounds/interval/multi/save-rank may appear
    in any order before the goal; everything else is goal text.
    Interval is 1m/5m/15m/30m/hourly/4h/daily/weekly/15d,
    default 'hourly'
    (~30 days of candles); Kraken caps at ~720 candles, so 1m
    spans ~12 hours and 'daily' ~2 years. Multi-coin validation defaults ON ('multi');
    the token 'single' turns it off. 'save-rank=N' saves
    leaderboard rank N after the run instead of prompting about
    the top strategy (the best generalizer is not always #1);
    save_rank is None when the token is absent. A malformed
    save-rank token raises ValueError.
    """
    import ai_strategy
    coin = default_coin(coin_map)
    backend = 'ollama'
    rounds = 3
    interval = 'hourly'
    multi = True
    save_rank = None
    goal_words = []
    for arg in args:
        lowered = arg.lower()
        if not goal_words and arg.upper() in coin_map:
            coin = arg.upper()
        elif not goal_words and lowered in ai_strategy.BACKENDS:
            backend = lowered
        elif not goal_words and lowered in ai_strategy.INTERVALS:
            interval = lowered
        elif not goal_words and lowered in ('multi', 'single'):
            multi = lowered == 'multi'
        elif not goal_words and lowered.startswith('save-rank'):
            match = re.fullmatch(r'save-rank=(\d+)', lowered)
            if not match or int(match.group(1)) < 1:
                raise ValueError(
                    f"Bad token '{arg}' — use save-rank=N with N "
                    f"the leaderboard rank to save, e.g. save-rank=5.")
            save_rank = int(match.group(1))
        elif not goal_words and lowered.isdigit() and 1 <= int(lowered) <= 5:
            rounds = int(lowered)
        else:
            goal_words.append(arg)
    goal = ' '.join(goal_words).strip() or (
        'Beat buy-and-hold with lower drawdown')
    return coin, backend, rounds, interval, multi, save_rank, goal


def lab_command(portfolio, args):
    """AI Strategy Lab: AI proposes rule strategies, we backtest them."""
    import ai_strategy
    coin_map = get_coins(portfolio)
    try:
        coin, backend, rounds, interval, multi, save_rank, goal = \
            parse_lab_args(args, coin_map)
    except ValueError as e:
        print(f"Error: {e}")
        return
    try:
        candles = fetch_candles(
            coin,
            interval=ai_strategy.INTERVALS[interval]['kraken_minutes'],
            coin_map=coin_map)
        result = ai_strategy.run_lab(
            goal, coin, candles, backend=backend, rounds=rounds,
            progress=print, interval=interval,
            validate_coins=multi, coin_map=coin_map)
    except (requests.exceptions.RequestException, KrakenError,
            ai_strategy.LabError) as e:
        print(f"Error: {e}")
        return
    print()
    for line in ai_strategy.format_lab_result(result):
        print(line)
    if not result['leaderboard']:
        if save_rank is not None:
            print(f"\nNothing saved: no strategy #{save_rank} — "
                  f"the leaderboard is empty.")
        return
    if save_rank is not None:
        # save-rank=N: keep that rank, no prompt.
        try:
            entry = ai_strategy.leaderboard_entry(result, save_rank)
        except ValueError as e:
            print(f"\nNothing saved: {e}")
            return
        try:
            saved = load_strategies(portfolio)
        except ValueError as e:
            print(f"\nNothing saved: {e}")
            return
        record = ai_strategy.save_strategy(saved, entry)
        save_strategies(saved)
        print(f"\nSaved strategy #{save_rank} '{record['name']}'. "
              f"See it with: python paper_trade.py strategies")
        return
    top = ai_strategy.leaderboard_entry(result, 1)
    answer = input(f"\nSave top strategy '{top['name']}' to your "
                   f"portfolio? [y/N] ")
    if answer.strip().lower() in ('y', 'yes'):
        try:
            saved = load_strategies(portfolio)
        except ValueError as e:
            print(f"Nothing saved: {e}")
            return
        record = ai_strategy.save_strategy(saved, top)
        save_strategies(saved)
        print(f"Saved '{record['name']}'. See it with: "
              f"python paper_trade.py strategies")


def _print_strategy_signal(record, run, coin, interval, price, signal):
    """Header + signal readout shared by the run command."""
    print(f"Strategy '{record['name']}' on {coin} "
          f"({interval} candles)")
    if record.get('description'):
        print(f"  {record['description']}")
    if signal['signal_time'] is not None:
        when = datetime.fromtimestamp(
            signal['signal_time']).strftime('%Y-%m-%d %H:%M')
        print(f"  Last closed candle: {when} "
              f"(close {format_price(signal['signal_close'])})")
    else:
        print("  Last closed candle: none yet")
    print(f"  Current price: {format_price(price)}")
    if (run.get('position_amount') or 0) > 0:
        print(f"  Position: holding "
              f"{run['position_amount']:.8f} {coin} "
              f"(entry {format_price(run['entry_price'])})")
    else:
        print("  Position: flat (no open strategy position)")
    print(f"  Signal: {signal['action'].upper()} — "
          f"{signal['reason']}")
    for label, conditions in (('Entry (ALL must hold)',
                               signal['entry_conditions']),
                              ('Exit (ANY sells)',
                               signal['exit_conditions'])):
        for condition in conditions:
            mark = '✓' if condition['met'] else '✗'
            print(f"    {label}: {mark} "
                  f"{condition['description']}")


def strategies_run_command(portfolio, args):
    """`strategies run <number> [COIN]`: check a saved strategy
    against live prices and, only with approval, paper-trade it.

    Approval-gated by design: the strategy proposes, the user
    disposes. A hold (or a declined proposal) still saves the run's
    activation/peak state, so the benchmark and trailing-stop peak
    survive between checks. Nothing here runs in the background."""
    import ai_strategy
    if len(args) not in (2, 3):
        print("Usage: python paper_trade.py strategies run "
              "<number> [COIN]")
        print("See saved strategies with: "
              "python paper_trade.py strategies")
        return
    try:
        record = ai_strategy.get_saved_strategy(
            load_strategies(portfolio), args[1])
    except ValueError as e:
        print(f"Error: {e}")
        return
    coin_map = get_coins(portfolio)
    coin = (args[2].upper() if len(args) == 3
            else str(record.get('coin')
                     or default_coin(coin_map)).upper())
    if coin not in coin_map:
        print(f"Error: unknown coin '{coin}'. "
              f"Coins: {', '.join(coin_map)}")
        return
    try:
        interval = ai_strategy.normalize_interval(
            record.get('interval') or 'hourly')
        candles = fetch_candles(
            coin,
            interval=ai_strategy.INTERVALS[interval]
            ['kraken_minutes'],
            coin_map=coin_map)
        price = fetch_price(coin, coin_map)
    except (requests.exceptions.RequestException, KrakenError,
            ai_strategy.LabError) as e:
        print(f"Error: {e}")
        return
    run = ai_strategy.activate_strategy(portfolio, record, coin,
                                        price)
    try:
        signal = ai_strategy.evaluate_strategy(
            record, run, candles, current_price=price,
            now=time.time())
    except ValueError as e:
        save_portfolio(portfolio)
        print(f"Error: {e}")
        return
    _print_strategy_signal(record, run, coin, interval, price,
                           signal)
    if signal['action'] == 'hold':
        save_portfolio(portfolio)
        print("  No trade proposed. Run state saved; check again "
              "after the next candle closes.")
        print("  " + ai_strategy.strategy_status(
            run, price)['summary'])
        return
    strategy = record.get('strategy') or record
    if signal['action'] == 'buy':
        dollars = round(portfolio['cash']
                        * strategy.get('position_pct', 100) / 100, 2)
        if not math.isfinite(dollars) or dollars <= 0:
            save_portfolio(portfolio)
            print(f"  Buy signal, but no available cash to spend "
                  f"(cash ${portfolio['cash']:,.2f}; cash reserved "
                  f"by limit orders does not count). No trade made.")
            return
        amount = (dollars - dollars * FEE_RATE) / price
        print(f"  Proposed paper trade: BUY ${dollars:,.2f} of "
              f"{coin} (~{amount:.8f} {coin} after the 0.26% fee) "
              f"at {format_price(price)} — "
              f"{strategy.get('position_pct', 100):g}% of your "
              f"${portfolio['cash']:,.2f} available cash.")
    else:
        amount = run['position_amount']
        dollars = amount * price
        print(f"  Proposed paper trade: SELL the strategy position "
              f"of {amount:.8f} {coin} (~${dollars:,.2f} before "
              f"the 0.26% fee) at {format_price(price)}. Coin you "
              f"bought by hand is not touched.")
    answer = input("Approve this paper trade? [y/N] ")
    if answer.strip().lower() not in ('y', 'yes'):
        save_portfolio(portfolio)
        print("  Not approved — no trade made. (A crossover signal "
              "fires only on the candle where the cross happens, "
              "so declining can mean missing that one signal.)")
        return
    try:
        trade = ai_strategy.execute_strategy_signal(
            portfolio, record, run, coin, signal, price)
    except ValueError as e:
        save_portfolio(portfolio)
        print(f"Error: {e}")
        return
    save_portfolio(portfolio)
    print(f"  Done: {trade['action'].upper()} "
          f"{trade['amount']:.8f} {coin} for "
          f"${trade['dollars']:,.2f} at "
          f"{format_price(trade['price'])} (fee "
          f"${trade['fee']:,.2f}), tagged "
          f"[{trade['source']}] in history.")
    print("  " + ai_strategy.strategy_status(run, price)['summary'])


def strategies_backtest_command(portfolio, args):
    """`strategies backtest <number> [COIN]`: replay a saved
    strategy over the full candle window (no 70/30 split).

    Read-only: fetches candles at the strategy's saved interval,
    runs the same backtester the Lab used, prints return vs
    buy-and-hold, drawdown, Sharpe, and every trade. The optional
    coin replays the same rules on a different coin. Nothing in
    the portfolio changes."""
    import ai_strategy
    if len(args) not in (2, 3):
        print("Usage: python paper_trade.py strategies backtest "
              "<number> [COIN]")
        print("See saved strategies with: "
              "python paper_trade.py strategies")
        return
    try:
        record = ai_strategy.get_saved_strategy(
            load_strategies(portfolio), args[1])
    except ValueError as e:
        print(f"Error: {e}")
        return
    coin_map = get_coins(portfolio)
    coin = (args[2].upper() if len(args) == 3
            else str(record.get('coin')
                     or default_coin(coin_map)).upper())
    if coin not in coin_map:
        print(f"Error: unknown coin '{coin}'. "
              f"Coins: {', '.join(coin_map)}")
        return
    try:
        interval = ai_strategy.normalize_interval(
            record.get('interval') or 'hourly')
        candles = fetch_candles(
            coin,
            interval=ai_strategy.INTERVALS[interval]
            ['kraken_minutes'],
            coin_map=coin_map)
        result = ai_strategy.backtest_saved_strategy(
            record, candles, coin=coin, now=time.time())
    except (requests.exceptions.RequestException, KrakenError,
            ai_strategy.LabError, ValueError) as e:
        print(f"Error: {e}")
        return
    for line in ai_strategy.format_saved_backtest(result):
        print(line)


def strategies_status_command(portfolio):
    """`strategies status`: every live run vs buy-and-hold."""
    import ai_strategy
    runs = portfolio.setdefault('strategy_runs', [])
    if not runs:
        print("No strategy runs yet. Start one with: "
              "python paper_trade.py strategies run <number> "
              "[COIN] (saved strategies: "
              "python paper_trade.py strategies)")
        return
    coin_map = get_coins(portfolio)
    coins = sorted({run.get('coin') for run in runs
                    if run.get('coin') in coin_map})
    prices = {}
    if coins:
        try:
            prices = fetch_prices(coins, coin_map)
        except (requests.exceptions.RequestException, KrakenError):
            # Show what we can: retry coin by coin so one bad pair
            # does not blank every run's status.
            for coin in coins:
                try:
                    prices[coin] = fetch_price(coin, coin_map)
                except (requests.exceptions.RequestException,
                        KrakenError):
                    pass
            if len(prices) < len(coins):
                print("Warning: could not fetch every current "
                      "price; runs without one show no P/L.")
    print(f"Strategy runs ({len(runs)}):")
    for run in runs:
        status = ai_strategy.strategy_status(
            run, prices.get(run.get('coin')))
        print(f"  {status['summary']}")


def strategies_export_python_command(portfolio, args):
    """`strategies export-python <number> [file.py]` - write a
    standalone Python script for a saved strategy. It contains
    the strategy definition, so keep it private."""
    import ai_strategy
    if len(args) < 2 or not args[1].isdigit():
        print("Usage: python paper_trade.py strategies "
              "export-python <number> [file.py]")
        return
    try:
        saved = load_strategies(portfolio)
        index = int(args[1]) - 1
        if not 0 <= index < len(saved):
            raise ValueError(f"No saved strategy #{args[1]}.")
        record = saved[index]
        code = ai_strategy.strategy_to_python(
            record, coin_map=get_coins(portfolio))
    except ValueError as e:
        print(f"Error: {e}")
        return
    filename = args[2] if len(args) > 2 else (
        re.sub(r'[^a-z0-9]+', '_', record['name'].lower())
        .strip('_') + '.py')
    with open(filename, 'w', encoding='utf-8') as f:
        f.write(code)
    print(f"Wrote {filename} - standalone (needs only requests). "
          f"Run: python {filename}")
    print("It contains your strategy definition; keep it private "
          "like strategies.json, do not commit it.")



def strategies_command(portfolio, args):
    """List/delete saved strategies; run/status for live runs."""
    import ai_strategy
    if args and args[0].lower() in ('delete', 'remove') \
            and len(args) == 2:
        try:
            saved = load_strategies(portfolio)
            record = ai_strategy.delete_strategy(saved, args[1],
                                                 portfolio)
        except ValueError as e:
            print(f"Error: {e}")
            return
        save_strategies(saved)
        print(f"Deleted saved strategy '{record['name']}'.")
        return
    if args and args[0].lower() == 'run':
        strategies_run_command(portfolio, args)
        return
    if args and args[0].lower() == 'backtest':
        strategies_backtest_command(portfolio, args)
        return
    if args and args[0].lower() in ('export-python', 'export'):
        strategies_export_python_command(portfolio, args)
        return
    if args and args[0].lower() == 'status' and len(args) == 1:
        strategies_status_command(portfolio)
        return
    if args:
        print("Usage: python paper_trade.py strategies "
              "[run <number> [COIN] | backtest <number> [COIN] | "
              "status | delete <number>]")
        return
    try:
        saved = load_strategies(portfolio)
    except ValueError as e:
        print(f"Error: {e}")
        return
    if not saved:
        print("No saved strategies yet. Run the lab: "
              "python paper_trade.py lab BTC ollama 3 "
              "\"beat buy-and-hold with lower drawdown\"")
        return
    print(f"Saved strategies ({len(saved)}):")
    for i, record in enumerate(saved, 1):
        stats = []
        if record.get('coin'):
            stats.append(record['coin'])
        # Strategies saved before daily mode have no interval;
        # they were all hourly.
        stats.append(record.get('interval') or 'hourly')
        if record.get('in_sample_pct') is not None:
            stats.append(f"in-sample {record['in_sample_pct']:+.2f}%")
        if record.get('out_of_sample_pct') is not None:
            stats.append(f"out-of-sample "
                         f"{record['out_of_sample_pct']:+.2f}%")
        if record.get('overfit'):
            stats.append("⚠ overfit?")
        multi_text = ai_strategy.format_multi_summary_short(
            record.get('multi_coin'))
        if multi_text:
            stats.append(multi_text)
        suffix = f"  ({', '.join(stats)})" if stats else ""
        print(f"  {i}. {record['name']}{suffix}")
        print(f"     {record.get('description', '')}")
    print("Run one (approval-gated paper trade) with: "
          "python paper_trade.py strategies run <number> [COIN]")
    print("Backtest one over the full window with: "
          "python paper_trade.py strategies backtest <number> [COIN]")
    print("Live runs and P/L vs buy-and-hold: "
          "python paper_trade.py strategies status")
    print("Delete with: python paper_trade.py strategies delete <number>")

def main():
    path = os.environ.get('PAPER_TRADE_PORTFOLIO', 'portfolio.json')
    existed = os.path.exists(path)
    portfolio = load_portfolio(path)
    if not existed:
        save_portfolio(portfolio, path)

    command = sys.argv[1] if len(sys.argv) > 1 else None
    args = sys.argv[2:]

    if command == 'portfolio':
        show_portfolio(portfolio)
    elif command == 'buy':
        buy(portfolio, args)
    elif command == 'sell':
        sell(portfolio, args)
    elif command == 'history':
        show_history(portfolio)
    elif command == 'report':
        show_report(portfolio)
    elif command == 'limit':
        limit_command(portfolio, args)
    elif command == 'orders':
        show_orders(portfolio)
    elif command in ('cancel-order', 'cancel'):
        cancel_order_command(portfolio, args)
    elif command == 'alert':
        alert_command(portfolio, args)
    elif command == 'alerts':
        show_alerts(portfolio)
    elif command in ('delete-alert', 'cancel-alert'):
        delete_alert_command(portfolio, args)
    elif command == 'check':
        check_orders_and_alerts(portfolio)
    elif command == 'coins':
        show_coins(portfolio)
    elif command == 'add-coin':
        add_coin_command(portfolio, args)
    elif command == 'update-coin':
        update_coin_command(portfolio, args)
    elif command in ('remove-coin', 'delete-coin'):
        remove_coin_command(portfolio, args)
    elif command == 'reset-coins':
        reset_coins_command(portfolio)
    elif command == 'allocation':
        allocation_command(portfolio)
    elif command == 'reset':
        reset_command(portfolio, args)
    elif command == 'export':
        export_command(portfolio, args)
    elif command in ('stop-loss', 'take-profit', 'trailing-stop'):
        protective_command(portfolio, args, command)
    elif command == 'value-history':
        value_history_command(portfolio)
    elif command == 'backtest':
        backtest_command(portfolio, args)
    elif command == 'lab':
        lab_command(portfolio, args)
    elif command == 'strategies':
        strategies_command(portfolio, args)
    elif command == 'price':
        coin_map = get_coins(portfolio)
        coin = args[0].upper() if args else default_coin(coin_map)
        if coin not in coin_map:
            print(f"Error: unknown coin '{coin}'. Coins: {', '.join(coin_map)}")
            return
        try:
            print(f"{coin}: {format_price(fetch_price(coin, coin_map))}")
        except (requests.exceptions.RequestException, KrakenError) as e:
            print(f"Error fetching {coin} price: {e}")
    elif command is None:
        coin_map = get_coins(portfolio)
        try:
            tickers = fetch_tickers(list(coin_map), coin_map)
            for coin in coin_map:
                t = tickers[coin]
                arrow = '▲' if t['change_pct'] >= 0 else '▼'
                print(f"{coin}: {format_price(t['price'])}  {arrow} {t['change_pct']:+.2f}% (24h)")
        except (requests.exceptions.RequestException, KrakenError) as e:
            print(f"Error fetching prices: {e}")
    else:
        print(f"Unknown command '{command}'.")
        print("Usage: python paper_trade.py [portfolio | buy [COIN] <dollars> | "
              "sell [COIN] <dollars> | history | report | price [COIN] | "
              "limit <buy|sell> [COIN] <dollars> <limit price> | orders | "
              "cancel-order <id> | alert [COIN] <above|below> <price> | "
              "alerts | delete-alert <id> | check | coins | "
              "add-coin <SYMBOL> [PAIR] | update-coin <SYMBOL> <PAIR> | "
              "remove-coin <SYMBOL> | reset-coins | allocation | "
              "reset [--yes] | export [history|report|xlsx|all] | "
              "stop-loss [COIN] <dollars> <price> | "
              "take-profit [COIN] <dollars> <price> | "
              "trailing-stop [COIN] <dollars> <percent> | "
              "value-history | backtest [COIN] [fast_hours] [slow_hours] | "
              "backtest rsi [COIN] | backtest sweep [COIN] | "
              "lab [COIN] [ollama|cloudflare|exaone|gemini] [rounds] "
              "[1m|5m|15m|30m|hourly|4h|daily|weekly|15d] "
              "[multi|single] "
              "[save-rank=N] "
              "<goal...> | "
              "strategies [run <number> [COIN] | "
              "backtest <number> [COIN] | status | "
              "delete <number>]]")
        print(f"Coins: {', '.join(get_coins(portfolio))}")


if __name__ == '__main__':
    main()
