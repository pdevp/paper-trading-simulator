# Paper Trading Simulator

A small Python simulator for practising Bitcoin trades with virtual money.
It fetches the live BTC/USD price from Kraken's public API — no account or
API key needed — and tracks a virtual portfolio starting with $10,000 in
cash. No real money or real trades are involved.

## Requirements

- Python 3
- The `requests` library:

```powershell
pip install requests
```

The GUI uses Tkinter, which ships with Python on Windows.

## Getting started

```powershell
git clone https://github.com/pdevp/paper-trading-simulator.git
cd paper-trading-simulator
```

## Command-line use

| Command | What it does |
| --- | --- |
| `python paper_trade.py` | Print the current BTC price |
| `python paper_trade.py portfolio` | Show cash, BTC holdings, total value, and profit/loss against the $10,000 start |
| `python paper_trade.py buy 100` | Buy $100 worth of BTC at the live price |
| `python paper_trade.py sell 50` | Sell $50 worth of BTC at the live price |
| `python paper_trade.py history` | List past trades with time, amount, BTC quantity, and price |

Amounts are in dollars. Buys are limited by the cash available, and sells
by the value of the BTC held.

## GUI

```powershell
python paper_trade_gui.py
```

The Tkinter window shows the live price, cash, and holdings, with Buy and
Sell buttons and a History list. It shares the same portfolio as the
command line, so a trade made in one appears in the other's history.

## How it works

Portfolio state lives in a local `portfolio.json` file, created on first
run with $10,000 cash and no holdings. Every buy and sell is recorded in
its `history` list. The file is listed in `.gitignore`, so your portfolio
stays on your own machine and is never committed.

Prices come from Kraken's public ticker endpoint for the XBTUSD pair
(Kraken calls Bitcoin XBT).
