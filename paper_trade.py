import requests
import json
import sys

def load_portfolio():
    try:
        with open('portfolio.json', 'r') as f:
            return json.load(f)
    except FileNotFoundError:
        return {'cash': 10000, 'holdings': {}}

def save_portfolio(portfolio):
    with open('portfolio.json', 'w') as f:
        json.dump(portfolio, f)

def main():
    portfolio = load_portfolio()
    save_portfolio(portfolio)

    if len(sys.argv) > 1 and sys.argv[1] == 'portfolio':
        print(f"Cash: ${portfolio['cash']:,.2f}")
    else:
        try:
            response = requests.get('https://api.kraken.com/0/public/Ticker?pair=XBTUSD')
            data = response.json()
            price = data['result']['XXBTZUSD']['c'][0]
            print(f"BTC: ${float(price):,.2f}")
        except requests.exceptions.RequestException as e:
            print(f"Error fetching Bitcoin price: {e}")

if __name__ == '__main__':
    main()