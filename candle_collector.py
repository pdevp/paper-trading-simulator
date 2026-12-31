"""Standalone historical candle collector.

Fetches Kraken OHLC candles and merges them into
data/candles_<COIN>_<interval>.json beside this script - the same
store paper_trade.py reads. Run manually or on a schedule.

Usage:
    python candle_collector.py                  # BTC daily+weekly
    python candle_collector.py BTC ETH daily weekly hourly
    python candle_collector.py --all daily      # all default coins

Retention: daily and longer kept forever; 15m/30m rolling 1 year;
1m/5m rolling 90 days.
"""
import json
import os
import sys
import time

import requests

COINS = {
    'BTC': ('XBTUSD', 'XXBTZUSD'), 'ETH': ('ETHUSD', 'XETHZUSD'),
    'SOL': ('SOLUSD', 'SOLUSD'), 'ADA': ('ADAUSD', 'ADAUSD'),
    'XRP': ('XRPUSD', 'XXRPZUSD'), 'DOGE': ('XDGUSD', 'XXDGZUSD'),
    'LTC': ('LTCUSD', 'XLTCZUSD'), 'SHIB': ('SHIBUSD', 'SHIBUSD'),
    'DOT': ('DOTUSD', 'DOTUSD'), 'LINK': ('LINKUSD', 'LINKUSD'),
    'AVAX': ('AVAXUSD', 'AVAXUSD'), 'NEAR': ('NEARUSD', 'NEARUSD'),
    'ATOM': ('ATOMUSD', 'ATOMUSD'), 'UNI': ('UNIUSD', 'UNIUSD'),
}
INTERVALS = {'1m': 1, '5m': 5, '15m': 15, '30m': 30, 'hourly': 60,
             '4h': 240, 'daily': 1440, 'weekly': 10080, '15d': 21600}
CAPS_DAYS = {1: 90, 5: 90, 15: 365, 30: 365}
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'data')


def collect(coin, interval):
    pair, key = COINS[coin]
    path = os.path.join(DATA_DIR, f'candles_{coin}_{interval}.json')
    stored = {}
    try:
        with open(path) as f:
            for c in json.load(f):
                stored[c['time']] = c
    except (OSError, ValueError, KeyError, TypeError):
        stored = {}
    if interval in CAPS_DAYS:
        cutoff = time.time() - CAPS_DAYS[interval] * 86400
        stored = {t: c for t, c in stored.items() if t >= cutoff}
    response = requests.get(
        'https://api.kraken.com/0/public/OHLC'
        f'?pair={pair}&interval={interval}', timeout=15)
    data = response.json()
    if data.get('error'):
        raise RuntimeError(f"Kraken error: {data['error']}")
    for c in data['result'][key]:
        stored[int(c[0])] = {
            'time': int(c[0]), 'open': float(c[1]),
            'high': float(c[2]), 'low': float(c[3]),
            'close': float(c[4]),
            'volume': float(c[6]) if len(c) > 6 else 0.0}
    merged = [stored[t] for t in sorted(stored)]
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(merged, f, indent=2, allow_nan=False)
        f.write('\n')
    os.replace(tmp, path)
    return len(merged)


def main(argv):
    coins, intervals = [], []
    for arg in argv:
        if arg == '--all':
            coins = list(COINS)
        elif '=' in arg:
            # Custom coin: PEPE=PEPEUSD:PEPEUSD (symbol=pair:result-key)
            symbol, spec = arg.split('=', 1)
            pair, _, key = spec.partition(':')
            COINS[symbol.upper()] = (pair.upper(),
                                     (key or pair).upper())
            coins.append(symbol.upper())
        elif arg.upper() in COINS:
            coins.append(arg.upper())
        elif arg.lower() in INTERVALS:
            intervals.append(INTERVALS[arg.lower()])
        else:
            print(f'Unknown argument: {arg}')
            print(__doc__)
            return 2
    coins = coins or ['BTC']
    intervals = intervals or [1440, 10080]
    for coin in coins:
        for interval in intervals:
            try:
                n = collect(coin, interval)
                print(f'{coin} {interval}m: {n} candles stored')
            except Exception as e:
                print(f'{coin} {interval}m: FAILED - {e}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
