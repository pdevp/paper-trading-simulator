import requests

try:
    response = requests.get('https://api.kraken.com/0/public/Ticker?pair=XBTUSD')
    data = response.json()
    price = data['result']['XXBTZUSD']['c'][0]
    print(f"BTC: ${price}")
except requests.exceptions.RequestException as e:
    print(f"Error fetching Bitcoin price: {e}")