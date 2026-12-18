import requests
import json
import sys
from datetime import datetime

def load_portfolio():
    try:
        with open('portfolio.json', 'r') as f:
            return json.load(f)
    except FileNotFoundError:
        return {'cash': 10000, 'holdings': {}}

def save_portfolio(portfolio):
    with open('portfolio.json', 'w') as f:
        json.dump(portfolio, f)

def fetch_price():
    response = requests.get('https://api.kraken.com/0/public/Ticker?pair=XBTUSD')
    data = response.json()
    price = data['result']['XXBTZUSD']['c'][0]
    return float(price)

def record_trade(portfolio, kind, dollars, btc, price):
    history = portfolio.setdefault('history', [])
    history.append({
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'type': kind,
        'dollars': round(dollars, 2),
        'btc': btc,
        'price': price,
    })

def main():
    portfolio = load_portfolio()
    save_portfolio(portfolio)

    if len(sys.argv) > 1 and sys.argv[1] == 'portfolio':
        try:
            price = fetch_price()
        except requests.exceptions.RequestException as e:
            print(f"Error fetching Bitcoin price: {e}")
            return
        btc = portfolio['holdings'].get('BTC', 0)
        btc_value = btc * price
        total = portfolio['cash'] + btc_value
        profit = total - 10000
        print(f"Cash: ${portfolio['cash']:,.2f}")
        print(f"BTC: {btc:.8f} BTC @ ${price:,.2f} = ${btc_value:,.2f}")
        print(f"Total value: ${total:,.2f}")
        print(f"Profit/Loss: ${profit:,.2f}")
    elif len(sys.argv) > 1 and sys.argv[1] == 'buy':
        if len(sys.argv) < 3:
            print("Usage: python paper_trade.py buy <dollars>")
            return
        try:
            dollars = float(sys.argv[2])
        except ValueError:
            print(f"Error: '{sys.argv[2]}' is not a number of dollars.")
            return
        if dollars <= 0:
            print("Error: buy amount must be more than $0.")
            return
        if dollars > portfolio['cash']:
            print(f"Error: not enough cash. You have ${portfolio['cash']:,.2f}.")
            return
        try:
            price = fetch_price()
        except requests.exceptions.RequestException as e:
            print(f"Error fetching Bitcoin price: {e}")
            return
        btc = dollars / price
        portfolio['cash'] -= dollars
        portfolio['holdings']['BTC'] = portfolio['holdings'].get('BTC', 0) + btc
        record_trade(portfolio, 'buy', dollars, btc, price)
        save_portfolio(portfolio)
        print(f"Bought {btc:.8f} BTC for ${dollars:,.2f} at ${price:,.2f}. Cash: ${portfolio['cash']:,.2f}")
    elif len(sys.argv) > 1 and sys.argv[1] == 'sell':
        if len(sys.argv) < 3:
            print("Usage: python paper_trade.py sell <dollars>")
            return
        try:
            dollars = float(sys.argv[2])
        except ValueError:
            print(f"Error: '{sys.argv[2]}' is not a number of dollars.")
            return
        if dollars <= 0:
            print("Error: sell amount must be more than $0.")
            return
        try:
            price = fetch_price()
        except requests.exceptions.RequestException as e:
            print(f"Error fetching Bitcoin price: {e}")
            return
        btc_held = portfolio['holdings'].get('BTC', 0)
        btc_value = btc_held * price
        if dollars > btc_value:
            print(f"Error: not enough BTC. You have ${btc_value:,.2f} worth.")
            return
        btc = dollars / price
        portfolio['cash'] += dollars
        portfolio['holdings']['BTC'] = btc_held - btc
        record_trade(portfolio, 'sell', dollars, btc, price)
        save_portfolio(portfolio)
        print(f"Sold {btc:.8f} BTC for ${dollars:,.2f} at ${price:,.2f}. Cash: ${portfolio['cash']:,.2f}")
    elif len(sys.argv) > 1 and sys.argv[1] == 'history':
        history = portfolio.get('history', [])
        if not history:
            print("No trades yet.")
            return
        for trade in history:
            print(f"{trade['time']}  {trade['type'].upper():4}  ${trade['dollars']:,.2f}  {trade['btc']:.8f} BTC @ ${trade['price']:,.2f}")
    else:
        try:
            price = fetch_price()
            print(f"BTC: ${price:,.2f}")
        except requests.exceptions.RequestException as e:
            print(f"Error fetching Bitcoin price: {e}")

if __name__ == '__main__':
    main()