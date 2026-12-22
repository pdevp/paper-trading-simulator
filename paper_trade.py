import csv
import json
import os
import shutil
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
    if not portfolio.get('coins'):
        portfolio['coins'] = default_coins_json()
    if 'next_order_id' not in portfolio:
        portfolio['next_order_id'] = max(
            (order.get('id', 0) for order in portfolio['orders']), default=0) + 1
    if 'next_alert_id' not in portfolio:
        portfolio['next_alert_id'] = max(
            (alert.get('id', 0) for alert in portfolio['alerts']), default=0) + 1
    return portfolio


def load_portfolio(path='portfolio.json'):
    try:
        with open(path, 'r') as f:
            return normalize_portfolio(json.load(f))
    except FileNotFoundError:
        return normalize_portfolio({'cash': STARTING_CASH, 'holdings': {}})
    except json.JSONDecodeError:
        # A crash mid-save (or a hand-edit gone wrong) can leave the file
        # unreadable. save_portfolio keeps the previous good copy as
        # '<path>.bak', so fall back to that instead of crashing.
        backup = path + '.bak'
        try:
            with open(backup, 'r') as f:
                portfolio = normalize_portfolio(json.load(f))
        except (FileNotFoundError, json.JSONDecodeError):
            raise ValueError(
                f'{path} is corrupted and no readable backup ({backup}) '
                'exists. Fix or delete the file to start over.')
        print(f'Warning: {path} was corrupted; recovered your portfolio '
              f'from {backup}.')
        return portfolio


def save_portfolio(portfolio, path='portfolio.json'):
    # Write to a temp file first, then swap it into place with os.replace,
    # so a crash mid-write can never leave a half-written portfolio.json.
    # The previous good copy is kept as '<path>.bak' for load_portfolio's
    # recovery path.
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w') as f:
        json.dump(normalize_portfolio(portfolio), f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        shutil.copyfile(path, path + '.bak')
    os.replace(tmp_path, path)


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
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pair}')
    result = _kraken_result(response.json())
    if len(result) != 1:
        raise KrakenError(f"Kraken returned no ticker for pair '{pair}'.")
    key, entry = next(iter(result.items()))
    return key, float(entry['c'][0])


def fetch_price(coin='BTC', coin_map=None):
    pair, key = (coin_map or DEFAULT_COINS)[coin]
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pair}')
    result = _kraken_result(response.json())
    return float(result[key]['c'][0])


def fetch_prices(symbols, coin_map=None):
    """Fetch prices for several coins in one Kraken request."""
    coin_map = coin_map or DEFAULT_COINS
    pairs = ','.join(coin_map[coin][0] for coin in symbols)
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pairs}')
    result = _kraken_result(response.json())
    return {coin: float(result[coin_map[coin][1]]['c'][0]) for coin in symbols}


def fetch_tickers(symbols, coin_map=None):
    """Prices plus 24h change (vs today's opening price) for several coins."""
    coin_map = coin_map or DEFAULT_COINS
    pairs = ','.join(coin_map[coin][0] for coin in symbols)
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pairs}')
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
    return f"${price:,.8f}".rstrip('0')


# Chart ranges: label -> (candle interval in minutes, points shown).
# Finer candles for short ranges so the line actually moves intraday;
# hourly for the week/month views. Kraken serves at most 720 candles.
CHART_RANGES = {
    '1H': (1, 60),     # 1-minute candles, last hour
    '6H': (5, 72),     # 5-minute candles, last 6 hours
    '24H': (15, 96),   # 15-minute candles, last day
    '7D': (60, 168),   # hourly candles, last week
    '30D': (60, 720),  # hourly candles, last month
}


def fetch_candles(coin, interval=60, coin_map=None):
    """Full OHLC candles for a coin, oldest first.

    Each candle is {'open', 'high', 'low', 'close'} floats. interval
    is the candle size in minutes (1, 5, 15, 30, 60, ...); Kraken
    returns at most the most recent 720 candles.
    """
    pair, key = (coin_map or DEFAULT_COINS)[coin]
    response = requests.get(
        f'https://api.kraken.com/0/public/OHLC?pair={pair}&interval={interval}')
    candles = _kraken_result(response.json())[key]
    return [{'open': float(c[1]), 'high': float(c[2]),
             'low': float(c[3]), 'close': float(c[4])} for c in candles]


def fetch_ohlc(coin, interval=60, coin_map=None):
    """Closing prices for a coin, oldest first, one per candle."""
    return [c['close'] for c in fetch_candles(coin, interval, coin_map)]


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
        'dollars': round(dollars, 2),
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
    if dollars <= 0:
        raise ValueError("Buy amount must be more than $0.")
    if price <= 0:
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
    if dollars <= 0:
        raise ValueError("Sell amount must be more than $0.")
    if price <= 0:
        raise ValueError("Price must be more than $0.")
    amount = dollars / price
    held = portfolio['holdings'].get(coin, 0)
    if amount > held + reserved_amount + 1e-12:
        available = (held + reserved_amount) * price
        raise ValueError(f"Not enough {coin}. You have ${available:,.2f} worth.")
    fee = dollars * FEE_RATE
    portfolio['cash'] += dollars - fee
    portfolio['holdings'][coin] = held + reserved_amount - amount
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
    if dollars <= 0:
        raise ValueError("Limit order amount must be more than $0.")
    if limit_price <= 0:
        raise ValueError("Limit price must be more than $0.")
    order = {
        'id': portfolio['next_order_id'],
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'type': kind,
        'coin': coin,
        'dollars': round(dollars, 2),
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
        portfolio['holdings'][coin] = held - needed
        order['reserved_amount'] = needed
    portfolio['next_order_id'] += 1
    portfolio['orders'].append(order)
    return order


def cancel_order(portfolio, order_id):
    """Cancel a pending limit order and return its reserved cash/coin."""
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
    raise ValueError(f"No limit order #{order_id}.")


def format_order(order):
    direction = '<=' if order['type'] == 'buy' else '>='
    line = (f"#{order['id']}  {order['status'].upper():9}  "
            f"LIMIT {order['type'].upper()} ${order['dollars']:,.2f} "
            f"{order['coin']} when price {direction} "
            f"{format_price(order['limit_price'])}  (placed {order['time']})")
    if order.get('status') == 'filled':
        line += f"  filled at {format_price(order['fill_price'])}"
    return line


def process_orders(portfolio, prices):
    """Fill pending limit orders whose price condition is met.

    `prices` maps coin -> current price. Returns a list of event strings.
    """
    events = []
    for order in pending_orders(portfolio):
        coin = order['coin']
        if coin not in prices:
            continue
        price = prices[coin]
        triggered = (price <= order['limit_price'] if order['type'] == 'buy'
                     else price >= order['limit_price'])
        if not triggered:
            continue
        if order['type'] == 'buy':
            amount, fee = apply_buy(portfolio, coin, order['dollars'], price,
                                    reserved=True, source='limit')
            verb = 'Bought'
        else:
            amount, fee = apply_sell(
                portfolio, coin, order['dollars'], price,
                reserved_amount=order.get('reserved_amount', 0.0),
                source='limit')
            verb = 'Sold'
        order['status'] = 'filled'
        order['fill_price'] = price
        order['filled_time'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        events.append(
            f"Limit order #{order['id']} filled: {verb} {amount:.8f} {coin} "
            f"for ${order['dollars']:,.2f} at {format_price(price)} "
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
    if target_price <= 0:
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
    if dollars <= 0:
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
    if dollars <= 0 or limit_price <= 0:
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
    if target_price <= 0:
        print("Error: target price must be more than $0.")
        return None
    return coin, args[0].lower(), target_price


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
    """Start over with fresh cash. The user's coin list is kept."""
    normalize_portfolio(portfolio)
    coins = portfolio.get('coins')
    portfolio.clear()
    portfolio.update({'cash': STARTING_CASH, 'holdings': {}, 'cost': {},
                      'history': [], 'orders': [], 'alerts': [],
                      'next_order_id': 1, 'next_alert_id': 1})
    if coins:
        portfolio['coins'] = coins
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
                             f"{trade.get('fee', 0):.2f}",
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
            writer.writerow([coin, f"{entry['in']:.2f}",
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
        value = held * prices.get(coin, 0) if held > 0 else 0.0
        net = entry['out'] + value - entry['in']
        percent = (net / entry['in'] * 100) if entry['in'] else 0.0
        rows.append([coin, entry['in'], entry['out'], value,
                     entry['fees'], net, percent])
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
    cash = starting_cash
    coin = 0.0
    trades = []
    for i in range(slow - 1, len(closes)):
        price = closes[i]
        in_market_signal = sma(closes, fast, i) > sma(closes, slow, i)
        if in_market_signal and cash > 0:
            fee = cash * FEE_RATE
            coin = (cash - fee) / price
            trades.append({'index': i, 'action': 'buy', 'price': price,
                           'fee': fee})
            cash = 0.0
        elif not in_market_signal and coin > 0:
            gross = coin * price
            fee = gross * FEE_RATE
            cash = gross - fee
            trades.append({'index': i, 'action': 'sell', 'price': price,
                           'fee': fee})
            coin = 0.0
    final_value = cash + coin * closes[-1]
    bh_coin = starting_cash * (1 - FEE_RATE) / closes[0]
    buy_hold_value = bh_coin * closes[-1] * (1 - FEE_RATE)
    return {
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
        'fast': fast,
        'slow': slow,
    }


def format_backtest(coin, result):
    """Human-readable backtest summary lines (CLI and GUI share these)."""
    days = result['candles'] / 24
    lines = [
        f"Backtest {coin}: {result['fast']}h/{result['slow']}h SMA crossover "
        f"over {result['candles']} hourly candles (~{days:.0f} days)",
        f"Price: {format_price(result['first_price'])} -> "
        f"{format_price(result['last_price'])}",
        f"Strategy: ${result['starting_cash']:,.2f} -> "
        f"${result['final_value']:,.2f} ({result['return_pct']:+.2f}%) "
        f"with {len(result['trades'])} trades"
        + (" (still holding)" if result['still_holding'] else ""),
        f"Buy & hold: ${result['starting_cash']:,.2f} -> "
        f"${result['buy_hold_value']:,.2f} ({result['buy_hold_pct']:+.2f}%)",
    ]
    for trade in result['trades']:
        lines.append(f"  candle {trade['index']:4}  {trade['action'].upper():4} "
                     f"@ {format_price(trade['price'])} "
                     f"(fee ${trade['fee']:,.2f})")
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
        value = amount * prices[coin]
        total += value
        print(f"{coin}: {amount:.8f} {coin} @ {format_price(prices[coin])} "
              f"= ${value:,.2f}")
    for coin in sorted(reserved_coins):
        amount = reserved_amount(portfolio, coin)
        if amount > 0:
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
        source_text = "  [limit]" if trade.get('source') == 'limit' else ""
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
        value = held * prices.get(coin, 0) if held > 0 else 0.0
        net = entry['out'] + value - entry['in']
        percent = (net / entry['in'] * 100) if entry['in'] else 0.0
        lines.append(
            f"{coin}: in ${entry['in']:,.2f}, out ${entry['out']:,.2f}, "
            f"held ${value:,.2f}, fees ${entry['fees']:,.2f} "
            f"-> {'+' if net >= 0 else '-'}${abs(net):,.2f} ({percent:+.2f}%)")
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
    events = process_orders_and_alerts(portfolio, prices)
    if events:
        save_portfolio(portfolio)
        for event in events:
            print(event)
    elif not quiet:
        summary = ', '.join(f"{coin} {format_price(prices[coin])}"
                            for coin in coins)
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
        print("No limit orders yet.")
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
                       f"Holdings, history, orders, and alerts are erased "
                       f"(your coin list is kept). Type 'yes' to confirm: ")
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


def backtest_command(portfolio, args):
    coin_map = get_coins(portfolio)
    coin = default_coin(coin_map)
    numbers = []
    for arg in args:
        if arg.upper() in coin_map:
            coin = arg.upper()
        else:
            numbers.append(arg)
    try:
        fast = int(numbers[0]) if len(numbers) > 0 else 24
        slow = int(numbers[1]) if len(numbers) > 1 else 168
    except ValueError:
        print("Usage: python paper_trade.py backtest [COIN] [fast_hours] [slow_hours]")
        print("Example: python paper_trade.py backtest BTC 24 168")
        return
    try:
        closes = fetch_ohlc(coin, coin_map=coin_map)
        result = backtest_sma(closes, fast=fast, slow=slow)
    except (requests.exceptions.RequestException, KrakenError, ValueError) as e:
        print(f"Error: {e}")
        return
    for line in format_backtest(coin, result):
        print(line)


def main():
    portfolio = load_portfolio()
    save_portfolio(portfolio)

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
    elif command == 'backtest':
        backtest_command(portfolio, args)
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
              "backtest [COIN] [fast_hours] [slow_hours]]")
        print(f"Coins: {', '.join(get_coins(portfolio))}")


if __name__ == '__main__':
    main()
