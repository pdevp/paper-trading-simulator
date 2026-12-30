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
- The `requests`, `websocket-client`, and `customtkinter` libraries:

```powershell
pip install -r requirements.txt
```

(`websocket-client` powers the GUIs' live price stream. Without it a
GUI still works, falling back to refreshing prices every 30 seconds.
`customtkinter` is only needed for the CustomTkinter GUI below; the
Tkinter GUI uses Tkinter, which ships with Python on Windows.)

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
| `python paper_trade.py stop-loss ETH 100 3000` | Sell $100 of ETH if the price falls to $3,000 or below |
| `python paper_trade.py take-profit ETH 100 5000` | Sell $100 of ETH if the price rises to $5,000 or above |
| `python paper_trade.py trailing-stop ETH 100 5%` | Sell $100 of ETH if it falls 5% below its peak since placement |
| `python paper_trade.py orders` | List orders (limit and protective) and their status |
| `python paper_trade.py cancel-order 1` | Cancel pending order #1 and return the reserved cash/coin |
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
| `python paper_trade.py allocation` | Cash vs each coin as value and percent of the portfolio |
| `python paper_trade.py backtest BTC 24 168` | SMA-crossover backtest on ~30 days of hourly candles vs buy & hold |
| `python paper_trade.py backtest rsi BTC` | RSI backtest (buy RSI < 30, sell RSI > 70) vs buy & hold |
| `python paper_trade.py backtest sweep BTC` | Rank fast/slow SMA combinations by backtest return |
| `python paper_trade.py lab BTC ollama 3 "beat buy-and-hold, low drawdown"` | AI Strategy Lab on hourly candles (~30 days): AI proposes rule strategies, app backtests them |
| `python paper_trade.py lab BTC cloudflare 5 daily "lose less in downtrends"` | Same, on daily candles (~2 years, several market regimes) |
| `python paper_trade.py lab BTC cloudflare 5 15m "intraday momentum, few trades"` | Same, on 15-minute candles (~7.5 days; 1m/5m/30m also work) |
| `python paper_trade.py strategies` | List saved Strategy Lab strategies (`strategies delete <n>` removes one) |
| `python paper_trade.py strategies run 1` | Check saved strategy #1 against live prices; it proposes a paper trade, you approve or decline |
| `python paper_trade.py strategies run 1 ETH` | Same, on ETH instead of the coin the strategy was saved from |
| `python paper_trade.py strategies backtest 1` | Replay saved strategy #1 over the full candle window (~2y daily / ~30d hourly): return vs buy-and-hold, drawdown, Sharpe, trade list |
| `python paper_trade.py strategies backtest 1 ETH` | Same replay, on ETH instead of the coin the strategy was saved from |
| `python paper_trade.py strategies status` | Live strategy runs: position, strategy P/L, and buy-and-hold since activation |
| `python paper_trade.py value-history` | Summary of recorded portfolio-value snapshots |
| `python paper_trade.py export` | Write `history.csv`, `report.csv`, and `portfolio.xlsx` (`export history` / `export report` / `export xlsx` for one) |
| `python paper_trade.py reset` | Start over with fresh $10,000 (asks first; `--yes` skips; coin list and saved strategies kept) |

Amounts are in dollars. Buys are limited by the cash available, and sells
by the value of the coin held. The coin is optional in most commands and
defaults to BTC (`buy 100`, `limit buy 100 90000`, `alert above 100000`).

### Limit orders, protective orders, and price alerts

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
while the GUI is open — on every tick of its live price stream (see
below), with a 30-second refresh as fallback. A limit order or alert whose
condition is already true when placed fills/triggers right away. Each
alert fires once, then stays in the list marked as triggered until you
delete it.

Protective orders are sells that guard a position: `stop-loss` sells
when the price falls to your trigger, `take-profit` sells when it rises
to your trigger, and `trailing-stop` sells when the price drops a set
percent below its highest point since you placed it (the peak follows
the price up, so gains get locked in). Like a limit sell, they reserve
the coin up front and cancelling returns it. If the price gaps straight
through a stop-loss, the reserved coin sells for whatever it is then
worth instead of failing.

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

### Allocation, backtesting, reset, and export

`allocation` breaks the portfolio into cash (including cash reserved
by limit orders) and each coin held, as value and percent — the same
numbers behind the GUI allocation chart.

`backtest [COIN] [fast_hours] [slow_hours]` replays a simple
moving-average crossover over about 30 days of Kraken hourly candles:
all-in when the fast average is above the slow average, sell when it
drops below, with the 0.26% fee on every trade. It reports the result
against buy-and-hold over the same period, plus the strategy's max
drawdown (worst peak-to-trough fall) and annualized Sharpe ratio
(return per unit of volatility). Defaults are BTC, 24h/168h.
`backtest rsi [COIN]` runs an RSI mean-reversion strategy instead
(buy when RSI < 30, sell when RSI > 70), and `backtest sweep [COIN]`
ranks a grid of fast/slow SMA combinations by return — handy for
seeing whether a result is robust or just one lucky setting.
A strategy that wins a backtest is not guaranteed to win live — that
gap is exactly what the simulator is for.

While the GUI runs, a snapshot of total portfolio value is recorded
at most every 5 minutes (and after each trade), up to 2000 snapshots.
The GUI's **Value** tab charts them; `value-history` prints a summary
(count, first, last, high, low, change) from the command line.

`export` writes `history.csv` (every trade), `report.csv` (per-coin
P/L), and `portfolio.xlsx` (both as History and Report sheets in one
Excel workbook, numbers kept numeric) next to the program files. The
.xlsx writer uses only the Python standard library — no extra package
to install. `export history`, `export report`, and `export xlsx`
write just one of them.

`reset` starts over with fresh $10,000: holdings, history, orders,
alerts, value snapshots, and live strategy runs are erased, but your
managed coin list and your saved strategy definitions
(`strategies.json`) are kept. It
asks for confirmation unless you pass `--yes`.

### AI Strategy Lab

`lab [COIN] [backend] [rounds] [hourly|daily] [multi|single] <goal...>` asks an AI
model to develop
trading strategies for your goal. The AI never writes code and never
trades — it proposes strategies as **structured rules** in a small JSON
language, the app validates every rule, backtests each strategy, feeds
the results back, and the AI proposes an improved, more diverse round.
Each round asks for six strategies; exact duplicates of strategies
already tried (same rules, name ignored) are rejected and fed back
instead of being backtested again. Some models (Llama via
Cloudflare especially) return only one or two strategies when asked
for six, so a short round **tops up**: up to two extra calls ask
for the remainder, listing everything already proposed so the new
ones differ, stopping early if a top-up brings nothing new. Total
calls per round are capped at five (initial call, malformed-JSON
retries, and top-ups combined). The trade-off is allowance: a
5-round run can make up to 15 proposal calls instead of 5, so on
Cloudflare it spends more of the daily neuron budget and takes a
bit longer — in exchange for roughly triple the strategies tested
per run. Every round ends with a
diagnostics line — how many proposals the model actually returned,
how many were accepted, and coarse rejection reasons (for example
"Round 2: 2 accepted, 4 rejected (2 duplicate, 1 unknown indicator,
1 window out of range) — model returned 6 of 6 asked."), so a low
yield is explainable at a glance; the full reasons are still fed
back to the AI for the next round. After the rounds you get a
leaderboard ranked by return minus half the max drawdown, fees
included, with the in-sample buy-and-hold return in the header for
context. Strategies that never traded rank below everything that did
(sitting in cash at 0.00% doesn't beat a strategy that tried) and are
labeled "(never traded)". If a model reply comes back as malformed
JSON (trailing commas, comments, smart quotes, and the like), the lab
repairs what it can, salvages intact strategies from a broken reply,
and re-asks with a corrective prompt before giving up on a round — one
bad reply no longer ends the run. In the GUI Lab tab, **Copy
results** copies the whole progress/leaderboard text to the
clipboard; in any list, click it then Ctrl+A selects all lines and
Ctrl+C copies the selection (or every line when nothing is
selected).

A strategy is entry conditions (ALL must be true to buy), exit
conditions (ANY true sells), optional stop-loss / take-profit /
trailing-stop percents, and a position size (10–100% of cash).
Conditions use indicators — `rsi`, `sma`, `ema`, `price`,
`volume_ratio` (volume vs its own average), `obv` (On-Balance
Volume — cumulative signed volume, smoothed by an SMA of its
window; compare `obv` vs `obv` at two windows, e.g. OBV-SMA(10)
crossing OBV-SMA(50), never against a number), `macd` +
`macd_signal` (classic EMA12−EMA26, window = signal period),
`bollinger` (%B in the ±2σ bands: 0 lower, 1 upper),
`stochastic` (%K, 0–100), `atr` (average true range as % of
price — a volatility filter), `vwap` (rolling volume-weighted
price level), `donchian_high`/`donchian_low` (previous-window
highest high/lowest low — Turtle breakouts), `adx` (trend
strength 0–100, a filter), `supertrend` (ATR trailing line),
`mfi` (volume-weighted RSI 0–100) — with `<`, `>`,
`crosses_above`, `crosses_below`, against a number or another
indicator, windows counted in candles. In hourly mode (the
default) windows are hours (2–336) over ~30 days of candles; in
daily mode windows are days (2–200, so SMA200 works) over ~2 years
of daily candles — several market regimes instead of one month's
mood, which makes the held-out column much harder to fluke. The
prompt, leaderboard, and strategy descriptions all speak in the
chosen unit. For example (hourly): buy when RSI(14) below 35 AND
price above SMA(168); sell when RSI(14) above 65 OR trailing
stop 8%. The prompt warns the AI that crossover entries
(`crosses_above`) fire once and suit slow trend strategies, while
state entries (`sma 100 > sma 150`) re-buy immediately after a
stop-loss exit while the state still holds — churn that turned a
−4% crossover strategy into −39% in testing — and never to AND two
`crosses_*` entry conditions together: both crosses would have to
happen on the exact same candle, so such strategies almost never
trade (one cross as the trigger plus state filters instead).

**Overfitting guard:** strategies are developed on the first 70% of
the candles (~504 hourly or daily candles either way). The top 5
strategies that actually
traded are then validated on the held-out last 30% — data the AI
never saw (the development candles seed the indicators for that
validation, so a long-window strategy like price-vs-SMA(336) can
trade from the first held-out candle instead of waiting for its
window to fill). A strategy earns an overfit warning only when it
made money in-sample and then lost money out-of-sample *and* did
worse than buy-and-hold there, or its drawdown blew up there (more
than double, and at least 10 points worse). Losing a little while
buy-and-hold cratered is not flagged — −5.6% out-of-sample against
buy-and-hold −36% is a capital-preservation strategy doing exactly
its job — and neither is merely trailing a rising buy-and-hold. Best-of-many on one month is mostly luck; the
held-out column is the honest one, and even it does not predict the
future.

**Multi-coin check** (on by default; GUI checkbox, CLI token
`single` to disable): each validated strategy is also backtested on
5 other liquid coins (for a BTC run: ETH, SOL, ADA, XRP, DOGE) at
the same interval, on each coin's own held-out last 30% with its
development slice seeding indicators. The leaderboard shows a
compact line per strategy — median return, worst coin, how many
coins it beat buy-and-hold on, how many were positive, and
`traded X/5` — plus one detail line per coin. The median/worst/
beat/positive figures count only coins the strategy actually
traded on: a never-traded coin sits at 0.00%, which would
otherwise flatter the median and count as "beat buy-and-hold" in
any downtrend. A coin that fails to fetch is
skipped with a note, never fatal. This answers "does it generalize
or was it tuned to one coin's month?" It is **report-only for
now**: the ranking score does not use multi-coin results (folding
the median into the score is a possible future option once enough
runs show how the numbers behave).

**Backends** (switchable; all OpenAI-style chat endpoints, keys read
only from environment variables, never stored in code):

| Backend | Setup |
|---|---|
| `ollama` (default) | Local, free, no key. Install Ollama, then once: `ollama pull qwen3.5:4b`. Override the model with the `OLLAMA_MODEL` env var. |
| `cloudflare` | Llama 3.3 70B via the ai-translator Worker. Set `CLOUDFLARE_API_TOKEN`. |
| `exaone` | K-EXAONE 2.5. Set `EXAONE_API_KEY` (keys expire after 30 days). |
| `gemini` | Gemini. Set `GEMINI_API_KEY`. |

In PowerShell, set a key for the session with
`$env:CLOUDFLARE_API_TOKEN = 'your-key'` (or persist it via
`setx CLOUDFLARE_API_TOKEN your-key`, then open a new terminal).
Model overrides: `CLOUDFLARE_MODEL`, `EXAONE_MODEL`, `GEMINI_MODEL`.

Examples:

```powershell
python paper_trade.py lab BTC ollama 3 "beat buy-and-hold with lower drawdown"
python paper_trade.py lab ETH cloudflare 2 "mean reversion, few trades"
python paper_trade.py lab BTC cloudflare 5 daily "lose less than buy-and-hold in downtrends"
python paper_trade.py lab BTC cloudflare 5 daily single "same, but skip the multi-coin check"
python paper_trade.py lab BTC cloudflare 5 daily save-rank=5 "lose less than buy-and-hold in downtrends"
python paper_trade.py strategies
```

The CLI offers to save the winning strategy — or, with the
`save-rank=N` token before the goal, saves leaderboard rank N
directly with no prompt (the best generalizer by multi-coin median
is not always #1). Saved strategy **definitions** live in
`strategies.json` beside `portfolio.json` — pretty-printed,
git-ignored like `portfolio.json`, so strategies stay private
on your machine; back the file up somewhere safe yourself.
They are listed by `strategies`
with their interval (strategies saved before daily mode existed show
as hourly) and their multi-coin summary when the run checked other
coins. The GUI's **Strategy Builder** tab lets you create a strategy by hand —
name, coin, candles, up to 4 entry conditions (ALL must hold)
and 4 exit conditions (ANY sells) picked from dropdowns of all
indicators/operators, position % and optional stops — with
**Preview** (plain-English check), **Backtest** (replay before
saving) and **Save strategy**. Same validator as AI proposals,
so invalid combinations are rejected with the reason. Saving
again with the same name replaces it. The GUI's **Lab** tab does the same — a **Save rank #**
selector next to the **Save strategy #N** button keeps any rank,
and stays enabled so several ranks can be saved from one board —
with a goal box,
backend dropdown, rounds selector, a candles selector
(1m/5m/15m/30m/Hourly/4h/Daily/Weekly/15d — Kraken caps
at ~720 candles, so 1m spans ~12 hours, 15m ~7.5 days,
hourly ~30 days, daily ~2 years, and Weekly/15d reach
back to 2013 (~13 years, every BTC cycle); minute runs judge on far less history, so
treat them as intraday experiments, not proof), and a
Multi-coin check checkbox (on by default),
streaming progress while it runs.


### Running a saved strategy (approval-gated)

A saved strategy can be checked against live prices, from the CLI
or with the Lab tab's **Saved** selector + **Run strategy** button
(both GUIs). If the
strategy you want is not saved yet, save it from the lab first (for
example the daily BTC board's rank 5, Dual SMA Trend, with
`save-rank=5` on the lab command), then:

```powershell
python paper_trade.py strategies            # find its number
python paper_trade.py strategies run 1      # check it now
python paper_trade.py strategies status     # how runs are doing
```

`strategies run <number> [COIN]` fetches candles at the interval the
strategy was saved with (hourly or daily) plus the live price, and
reads its signal off the **last closed candle only** — the candle
still forming is ignored, so a signal never fires and then un-fires.
The same rule math as the backtester decides: entry needs ALL entry
conditions, exit needs ANY exit condition, and while a position is
open the stop-loss / take-profit / trailing stop are checked against
the live price first. It prints the signal candle, a checklist of
which conditions are met, and — for a buy or sell — the exact paper
trade proposed (a buy spends the strategy's `position_pct` of your
available cash; cash reserved by limit orders does not count).

**Nothing trades without you.** The strategy proposes, you approve
at the `Approve this paper trade? [y/N]` prompt, and only then does
the paper trade execute. There is no background watcher and no
silent auto-trading; checking again later is another `strategies
run`. One catch that follows from closed-candle signals: a crossover
entry (`crosses_above`) fires only on the candle where the cross
happens, so declining it — or checking a day late on a daily
strategy — can mean missing that one signal. State entries (for
example SMA20 above SMA100) keep proposing while the state holds.

Each run (strategy + coin) tracks its own position separately from
coin you bought by hand: a strategy sell sells exactly the strategy's
coin and never touches manual holdings, and its trades are tagged
`[strategy:<name>]` in `history`. The first check stamps a benchmark
price, and `strategies status` reports each run's position, money
invested and returned, strategy P/L (dollars and percent on money
invested), and the buy-and-hold comparison — the coin's own percent
move since that benchmark, so you can see whether the strategy beat
simply holding the coin over the same period. Deleting a strategy
with an open position is refused until you exit it; `reset` clears
runs but keeps the saved definitions in `strategies.json`. Live
runs (position, benchmark, P/L) stay in `portfolio.json` — they are
account state that changes on every check, so they would dirty a
git-tracked file for nothing. Paper money only, as everywhere in
this simulator. Restart the GUI after updating so it loads the new
buttons.

### Backtesting a saved strategy

`strategies backtest <number> [COIN]` replays a saved strategy over
the **full candle window** at its saved interval — about 720 daily
candles (~2 years) or 720 hourly (~30 days) — starting flat with
$10,000, instead of the Lab's 70/30 development/held-out split. The
still-forming last candle is excluded. It prints the rule, the
window and date range, final value and return vs buy-and-hold, max
drawdown, Sharpe, and every trade with its date, price, and reason
(entry rule, exit rule, stop-loss, trailing stop, take-profit).
The optional coin replays the same rules on a different coin, e.g.
`strategies backtest 1 ETH`. It is read-only: no run is activated
and no paper trade is made. The Lab tab's **Backtest** button beside
**Run strategy** does the same on the saved coin and shows the
identical readout in the Lab tab.

One honesty note: the full window includes the period the Lab
developed the strategy on, so this is a replay for checking the
rule's behaviour (and other coins), not fresh out-of-sample
evidence — that was the held-out 30% and multi-coin check at save
time.

## GUI

Two GUIs, same features, same `portfolio.json` — use either, or both:

```powershell
python paper_trade_ctk.py   # CustomTkinter (modern rounded widgets)
python paper_trade_gui.py   # Tkinter (no extra install)
```

The CustomTkinter GUI (`paper_trade_ctk.py`, needs
`pip install customtkinter` — included in `requirements.txt`) is the
full-featured one: live price stream, limit/protective orders, price
alerts, coin management, backtesting, value history, and the AI
Strategy Lab with Save rank #N, in rounded dark cards with an
allocation bar chart and native selectable/copyable text in every tab
(Ctrl+A / Ctrl+C; refreshes never clobber your selection). Buy/Sell
ask for confirmation first. Set `PAPER_TRADE_PORTFOLIO` to point it
at a different portfolio file (e.g. a copy) if you want to try it
without touching your real paper portfolio.

The Tkinter GUI (`paper_trade_gui.py`) is the no-dependency fallback
with the same feature set (allocation shown as a donut). Either way,
you get a dark-themed window with:

- Total portfolio value, profit/loss (with percent), and cash at the top
- A holdings table — one row per coin with amount, live price, 24-hour
  change, value, and per-coin profit/loss; click a row to select that coin
- A trade panel with a coin dropdown, live price, amount box, Buy/Sell
  buttons, quick-amount buttons ($25 / $100 / $500 / $1000), and a
  Manage coins button opening the Coins tab
- A target-price box with Limit Buy / Limit Sell, Alert Above /
  Alert Below, and Stop Loss / Take Profit / Trail % buttons (orders
  use the amount box too; Trail % reads the target as a percent)
- A price chart for the selected coin with 1H / 6H / 24H / 7D / 30D
  range buttons (1-minute, 5-minute, 15-minute, then hourly candles)
  and a Line / Candles toggle — green/red candlesticks with wicks, or a
  closing-price line (30D defaults to the line, since 720 candles merge
  into a band). SMA (20) and EMA (50) overlay toggles, volume bars
  along the bottom, a dashed average-cost line for coins you hold, and
  a mouse crosshair reading out the hovered candle's open/high/low/
  close and volume. High, low, and percent change are shown, and the
  current candle stretches live with the price stream
- An allocation chart under the trade panel — cash vs each coin, with
  percents and values, updated on every refresh (bars in the
  CustomTkinter GUI, a donut in the Tkinter GUI)
- History, Report, Orders, Alerts, Coins, Backtest, Value, and
  Lab tabs
  with a scrollbar; the Backtest tab runs an SMA crossover (fast/slow
  hours), an RSI strategy, or a parameter sweep on the selected coin
  and compares with buy & hold, fees, drawdown, and Sharpe included;
  the Value tab charts your recorded portfolio value over time;
  the Lab tab runs the AI Strategy Lab (goal box, backend dropdown,
  rounds and 1m–15d candles selectors, a multi-coin
  check checkbox, live progress with
  per-round accepted/rejected diagnostics, leaderboard with
  out-of-sample validation, a Save rank # selector with Save
  strategy #N and Copy results buttons; Ctrl+A/Ctrl+C copy any
  list);
  the Coins tab lists your coins with a symbol/pair form and
  Add / Update / Remove / Reset buttons — click a coin
  in the list to fill the form;
  double-click a pending order to cancel it or an alert to delete it
- Export (CSV + .xlsx) and Reset buttons in the header (Reset asks for
  confirmation and keeps your coin list and saved strategies)
- A live price stream over Kraken's public WebSocket feed: prices,
  holdings, the allocation chart, and the chart's current point update
  as trades happen, and limit orders/alerts are checked on every tick.
  The status bar shows ● LIVE while connected and ○ polling if the
  stream drops (it reconnects automatically, with the 30-second REST
  refresh as fallback, plus a "Refresh now" button). Fills and alert
  triggers are announced in the status line

The GUI shares the same portfolio as the command line, so a trade made in
one appears in the other's history.

## How it works

Portfolio state lives in a local `portfolio.json` file, created on first
run with $10,000 cash and no holdings. Every buy and sell is recorded in
its `history` list, including the fee; pending limit orders and price
alerts live in its `orders` and `alerts` lists; value snapshots live
in its `value_history` list; live strategy runs live in its
`strategy_runs` list; and your managed coin
list lives in its `coins` table. Saved strategy **definitions**
live separately in `strategies.json` (override the location with
the `PAPER_TRADE_STRATEGIES` environment variable; the CustomTkinter
GUI's `PAPER_TRADE_PORTFOLIO` override puts it beside that portfolio
file). Saves of both files are atomic (written to a temp
file, then swapped into place) and the previous good copy is kept as
`<file>.bak`; if either file is ever corrupted, the
program recovers from that backup instead of crashing.
`portfolio.json` is listed in `.gitignore`, so
your portfolio stays on your own machine and is never committed;
`strategies.json` is git-ignored on purpose: the repo is public
and strategies stay private. Back the file up somewhere safe
(e.g. your own Drive) — git will not do it for you.
Older versions kept definitions inside `portfolio.json`; on first
run they are moved into `strategies.json` automatically (you will
see a "Moved N saved strategies..." message) and removed from
`portfolio.json` on its next save. If both files somehow contain
strategies, `strategies.json` wins and the portfolio copy is
ignored — they are never merged silently.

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

The tests cover trade fees, limit-order reservation/fill/cancel,
protective orders (stop-loss/take-profit/trailing stop), price alerts,
coin management (add/update/remove/reset and its safeguards),
allocation, value snapshots, reset/export, SMA/RSI backtests and the
parameter sweep, Strategy Lab rule validation/backtesting/
loop (AI replies mocked), chart indicators, the report math, atomic saves with
backup recovery, live-stream message parsing, and old portfolio files. They pass prices in directly
or mock Kraken's replies, so they need no network and never touch your
real `portfolio.json` or `strategies.json` (strategy storage is
pointed at a temp file via `PAPER_TRADE_STRATEGIES`).


The CustomTkinter GUI (`paper_trade_ctk.py`) is the primary GUI. The Tkinter GUI (`paper_trade_gui.py`) is a no-dependency fallback and may lag new features.


Export a saved strategy as a standalone Python script (private, never trades): `python paper_trade.py strategies export-python N`
