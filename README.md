# Paper Trading Simulator

A small Python simulator for practising crypto trades with virtual money.
It fetches live prices from Kraken's public API — no account or API key
needed — and tracks a virtual portfolio starting with $10,000 in cash.
No real money or real trades are involved.

Default coins (14): BTC, ETH, SOL, ADA, XRP, DOGE, LTC, SHIB, DOT,
LINK, AVAX, NEAR, ATOM, and UNI. The coin list is yours to manage —
add, update, or remove coins from the command line or the GUI, and any
coin Kraken lists against USD can be traded, charted, and alerted on.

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
| `python paper_trade.py` | Print live prices and 24-hour change for all 14 coins |
| `python paper_trade.py price ETH` | Print one coin's live price |
| `python paper_trade.py portfolio` | Show cash, holdings, total value, and profit/loss against the $10,000 start |
| `python paper_trade.py buy ETH 100` | Buy $100 worth of ETH at the live price |
| `python paper_trade.py buy 100` | Buy $100 worth of BTC (the default coin) |
| `python paper_trade.py sell ETH 50` | Sell $50 worth of ETH at the live price |
| `python paper_trade.py history` | List past trades with time, coin, amount, quantity, price, and fee |
| `python paper_trade.py report` | Per-coin profit/loss: money in, money out, current value, fees, and net gain/loss |
| `python paper_trade.py limit buy ETH 100 3000` | Buy $100 of ETH only if the price falls to $3,000 or below |
| `python paper_trade.py limit sell ETH 50 4000` | Sell $50 of ETH only if the price rises to $4,000 or above |
| `python paper_trade.py orders` | List limit orders and their status |
| `python paper_trade.py cancel-order 1` | Cancel pending limit order #1 and return the reserved cash/coin |
| `python paper_trade.py alert ETH above 4000` | Alert when ETH reaches $4,000 or above (`below` works too) |
| `python paper_trade.py alerts` | List price alerts and their status |
| `python paper_trade.py delete-alert 1` | Delete price alert #1 |
| `python paper_trade.py check` | Check pending limit orders and alerts against live prices now |
| `python paper_trade.py coins` | List your coins with their Kraken pair and reply key |
| `python paper_trade.py add-coin PEPE` | Add a coin (pair defaults to `PEPEUSD`, verified with Kraken) |
| `python paper_trade.py add-coin BTC XBTUSD` | Add a coin with an explicit Kraken pair |
| `python paper_trade.py update-coin DOGE DOGEUSD` | Change a coin's Kraken pair (reply key re-discovered) |
| `python paper_trade.py remove-coin PEPE` | Remove a coin from your list |
| `python paper_trade.py reset-coins` | Restore the 14 default coins |

Amounts are in dollars. Buys are limited by the cash available, and sells
by the value of the coin held. The coin is optional in most commands and
defaults to BTC (`buy 100`, `limit buy 100 90000`, `alert above 100000`).

### Limit orders and price alerts

Placing a limit order reserves the money or coin up front, like a real
exchange: a limit buy sets the cash aside so it cannot be spent twice, and
a limit sell sets aside enough coin to cover the sale at the limit price.
Cancelling returns the reservation. When an order fills, it trades at the
current market price (which can be better than your limit) and the usual
fee applies; any reserved coin not needed for a sell goes back into your
holdings. Reserved cash and coin still count toward your total portfolio
value while the order waits.

There is no background process watching prices. Orders and alerts are
checked when you run `check`, when you place a new order or alert, and
every 30 seconds while the GUI is open. A limit order or alert whose
condition is already true when placed fills/triggers right away. Each
alert fires once, then stays in the list marked as triggered until you
delete it.

### Managing coins

Your coin list is stored in `portfolio.json`, so it is personal to your
machine and shared by the CLI and GUI. `add-coin PEPE` assumes the Kraken
pair `PEPEUSD`, verifies it against Kraken's live ticker, and discovers
the reply key automatically (Kraken sometimes answers under a different
name — request `DOGEUSD`, reply key `XDGUSD`). If Kraken names a pair
differently, pass it explicitly: `add-coin BTC XBTUSD`. A coin that
fails verification is not saved. `update-coin` changes a coin's pair the
same verified way.

Removing a coin is blocked while you hold it, while it is reserved by a
limit sell, or while a pending order or active alert references it —
sell, cancel, or delete those first. Past trades stay in your history
either way, and `reset-coins` restores the 14 defaults (also blocked if
a custom coin you hold would disappear). The GUI's **Coins** tab (or the
**Manage coins** button) does all of this in the main window.

Every trade charges a simulated 0.26% fee, like Kraken's taker fee: on a
buy the fee comes out before the coin is credited, and on a sell it is
deducted from the cash received. So a fresh buy starts about 0.26% down —
the coin has to rise that much just to break even, exactly as in real
trading.

Prices are formatted to suit the coin, so sub-cent coins display properly:
BTC as `$46,747.30`, ADA as `$0.1340`, SHIB as `$0.00000332`.

## GUI

```powershell
python paper_trade_gui.py
```

A dark-themed Tkinter window with:

- Total portfolio value, profit/loss (with percent), and cash at the top
- A holdings table — one row per coin with amount, live price, 24-hour
  change, value, and per-coin profit/loss; click a row to select that coin
- A trade panel with a coin dropdown, live price, amount box, Buy/Sell
  buttons, quick-amount buttons ($25 / $100 / $500 / $1000), and a
  Manage coins button opening the Coins tab
- A target-price box with Limit Buy / Limit Sell and Alert Above /
  Alert Below buttons (limit orders use the amount box too)
- A price chart for the selected coin, drawn from Kraken's hourly candles,
  with 24H / 7D / 30D range buttons and high, low, and percent change
- History, Report, Orders, Alerts, and Coins tabs with a scrollbar;
  the Coins tab lists your coins with a symbol/pair form and
  Add / Update / Remove / Reset buttons — click a coin
  in the list to fill the form;
  double-click a pending order to cancel it or an alert to delete it
- Automatic price refresh every 30 seconds (plus a "Refresh now" button),
  which also checks limit orders and price alerts and announces fills
  and triggers in the status line

The GUI shares the same portfolio as the command line, so a trade made in
one appears in the other's history.

## How it works

Portfolio state lives in a local `portfolio.json` file, created on first
run with $10,000 cash and no holdings. Every buy and sell is recorded in
its `history` list, including the fee; pending limit orders and price
alerts live in its `orders` and `alerts` lists; and your managed coin
list lives in its `coins` table. The file is listed in `.gitignore`, so
your portfolio stays on your own machine and is never committed.

Prices come from Kraken's public ticker endpoint; the chart uses its
public OHLC endpoint (hourly candles). Each coin entry is
`symbol: [pair to request, key in Kraken's reply]` — the defaults live
in `DEFAULT_COINS` at the top of `paper_trade.py`, and a coin you add
appears in the CLI, the GUI dropdown, the chart, and the report
automatically.

## Tests

```powershell
python -m unittest test_paper_trade -v
```

The tests cover trade fees, limit-order reservation/fill/cancel, price
alerts, coin management (add/update/remove/reset and its safeguards),
the report math, and old portfolio files. They pass prices in directly
or mock Kraken's replies, so they need no network and never touch your
real `portfolio.json`.
