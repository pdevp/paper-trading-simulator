import requests
import json
import sys
from datetime import datetime

# Supported coins: symbol -> (Kraken pair to request, key in Kraken's reply)
COINS = {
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

STARTING_CASH = 10000

# Simulated exchange fee, like Kraken's taker fee: 0.26% of each trade.
FEE_RATE = 0.0026


def load_portfolio():
    try:
        with open('portfolio.json', 'r') as f:
            return json.load(f)
    except FileNotFoundError:
        return {'cash': STARTING_CASH, 'holdings': {}}


def save_portfolio(portfolio):
    with open('portfolio.json', 'w') as f:
        json.dump(portfolio, f)


def fetch_price(coin='BTC'):
    pair, key = COINS[coin]
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pair}')
    data = response.json()
    price = data['result'][key]['c'][0]
    return float(price)


def fetch_prices(coins):
    """Fetch prices for several coins in one Kraken request."""
    pairs = ','.join(COINS[coin][0] for coin in coins)
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pairs}')
    data = response.json()
    return {coin: float(data['result'][COINS[coin][1]]['c'][0]) for coin in coins}


def fetch_tickers(coins):
    """Prices plus 24h change (vs today's opening price) for several coins."""
    pairs = ','.join(COINS[coin][0] for coin in coins)
    response = requests.get(f'https://api.kraken.com/0/public/Ticker?pair={pairs}')
    data = response.json()
    tickers = {}
    for coin in coins:
        entry = data['result'][COINS[coin][1]]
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


def fetch_ohlc(coin, interval=60):
    """Hourly closing prices for a coin, oldest first (about 30 days)."""
    pair, key = COINS[coin]
    response = requests.get(
        f'https://api.kraken.com/0/public/OHLC?pair={pair}&interval={interval}')
    data = response.json()
    candles = data['result'][key]
    return [float(candle[4]) for candle in candles]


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


def record_trade(portfolio, kind, coin, dollars, amount, price, fee=0.0):
    history = portfolio.setdefault('history', [])
    history.append({
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'type': kind,
        'coin': coin,
        'dollars': round(dollars, 2),
        'amount': amount,
        'price': price,
        'fee': round(fee, 4),
    })


def parse_trade_args(args, command):
    """Accept 'buy 100' (BTC, old style) or 'buy ETH 100' (new style).

    Returns (coin, dollars) or None after printing an error.
    """
    if not args:
        print(f"Usage: python paper_trade.py {command} [COIN] <dollars>")
        print(f"Coins: {', '.join(COINS)}")
        return None
    coin = 'BTC'
    if args[0].upper() in COINS:
        coin = args[0].upper()
        args = args[1:]
        if not args:
            print(f"Usage: python paper_trade.py {command} {coin} <dollars>")
            return None
    try:
        dollars = float(args[0])
    except ValueError:
        print(f"Error: '{args[0]}' is not a coin ({', '.join(COINS)}) or a number of dollars.")
        return None
    if dollars <= 0:
        print(f"Error: {command} amount must be more than $0.")
        return None
    return coin, dollars


def show_portfolio(portfolio):
    holdings = {coin: amt for coin, amt in portfolio['holdings'].items() if amt > 0}
    prices = {}
    if holdings:
        try:
            prices = fetch_prices(list(holdings))
        except requests.exceptions.RequestException as e:
            print(f"Error fetching prices: {e}")
            return
    print(f"Cash: ${portfolio['cash']:,.2f}")
    total = portfolio['cash']
    for coin in sorted(holdings):
        amount = holdings[coin]
        value = amount * prices[coin]
        total += value
        print(f"{coin}: {amount:.8f} {coin} @ ${prices[coin]:,.2f} = ${value:,.2f}")
    if not holdings:
        print("No coins held.")
    print(f"Total value: ${total:,.2f}")
    print(f"Profit/Loss: ${total - STARTING_CASH:,.2f}")


def buy(portfolio, args):
    parsed = parse_trade_args(args, 'buy')
    if parsed is None:
        return
    coin, dollars = parsed
    if dollars > portfolio['cash']:
        print(f"Error: not enough cash. You have ${portfolio['cash']:,.2f}.")
        return
    try:
        price = fetch_price(coin)
    except requests.exceptions.RequestException as e:
        print(f"Error fetching {coin} price: {e}")
        return
    fee = dollars * FEE_RATE
    amount = (dollars - fee) / price
    portfolio['cash'] -= dollars
    portfolio['holdings'][coin] = portfolio['holdings'].get(coin, 0) + amount
    record_trade(portfolio, 'buy', coin, dollars, amount, price, fee)
    save_portfolio(portfolio)
    print(f"Bought {amount:.8f} {coin} for ${dollars:,.2f} at ${price:,.2f} "
          f"(fee ${fee:,.2f}). Cash: ${portfolio['cash']:,.2f}")


def sell(portfolio, args):
    parsed = parse_trade_args(args, 'sell')
    if parsed is None:
        return
    coin, dollars = parsed
    try:
        price = fetch_price(coin)
    except requests.exceptions.RequestException as e:
        print(f"Error fetching {coin} price: {e}")
        return
    held = portfolio['holdings'].get(coin, 0)
    held_value = held * price
    if dollars > held_value:
        print(f"Error: not enough {coin}. You have ${held_value:,.2f} worth.")
        return
    fee = dollars * FEE_RATE
    amount = dollars / price
    portfolio['cash'] += dollars - fee
    portfolio['holdings'][coin] = held - amount
    record_trade(portfolio, 'sell', coin, dollars, amount, price, fee)
    save_portfolio(portfolio)
    print(f"Sold {amount:.8f} {coin} for ${dollars:,.2f} at ${price:,.2f} "
          f"(fee ${fee:,.2f}). Cash: ${portfolio['cash']:,.2f}")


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
        print(f"{trade['time']}  {trade['type'].upper():4}  ${trade['dollars']:,.2f}  {amount:.8f} {coin} @ ${trade['price']:,.2f}{fee_text}")


def build_report(portfolio, prices):
    """Per-coin profit/loss lines, from trade history plus current prices.

    For each coin: money put in (buys), money taken out (sells, after fees),
    current value of what's still held, and the net result.
    """
    stats = coin_stats(portfolio)
    for coin, amount in portfolio['holdings'].items():
        if amount > 0:
            stats.setdefault(coin, {'in': 0.0, 'out': 0.0, 'fees': 0.0})

    lines = []
    total_in = total_out = total_value = total_fees = 0.0
    for coin in sorted(stats):
        entry = stats[coin]
        held = portfolio['holdings'].get(coin, 0)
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
    holdings = {coin: amt for coin, amt in portfolio['holdings'].items() if amt > 0}
    prices = {}
    if holdings:
        try:
            prices = fetch_prices(list(holdings))
        except requests.exceptions.RequestException as e:
            print(f"Error fetching prices: {e}")
            return
    for line in build_report(portfolio, prices):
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
    elif command == 'price':
        coin = args[0].upper() if args else 'BTC'
        if coin not in COINS:
            print(f"Error: unknown coin '{coin}'. Coins: {', '.join(COINS)}")
            return
        try:
            print(f"{coin}: ${fetch_price(coin):,.2f}")
        except requests.exceptions.RequestException as e:
            print(f"Error fetching {coin} price: {e}")
    elif command is None:
        try:
            tickers = fetch_tickers(list(COINS))
            for coin in COINS:
                t = tickers[coin]
                arrow = '▲' if t['change_pct'] >= 0 else '▼'
                print(f"{coin}: {format_price(t['price'])}  {arrow} {t['change_pct']:+.2f}% (24h)")
        except requests.exceptions.RequestException as e:
            print(f"Error fetching prices: {e}")
    else:
        print(f"Unknown command '{command}'.")
        print("Usage: python paper_trade.py [portfolio | buy [COIN] <dollars> | "
              "sell [COIN] <dollars> | history | report | price [COIN]]")
        print(f"Coins: {', '.join(COINS)}")


if __name__ == '__main__':
    main()
