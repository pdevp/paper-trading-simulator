import json
import queue
from datetime import datetime
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import requests

try:
    import websocket  # websocket-client, for the live price stream
except ImportError:
    websocket = None

import ai_strategy
from paper_trade import (CHART_RANGES, FEE_RATE, KrakenError,
                         STARTING_CASH,
                         add_coin, allocation, avg_cost,
                         apply_buy, apply_sell, backtest_rsi, backtest_sma,
                         build_report, cancel_order, coin_stats,
                         default_coin, delete_alert, ema_series,
                         export_history_csv, export_report_csv, export_xlsx,
                         fetch_candles, fetch_ohlc,
                         fetch_price, fetch_tickers, format_alert, WS_URL,
                         parse_ticker_message, ws_symbol,
                         format_backtest, format_coin, format_order,
                         format_price, format_sweep, get_coins, load_portfolio,
                         load_strategies,
                         place_alert, place_limit_order,
                         place_protective_order, process_orders_and_alerts,
                         record_value_snapshot, remove_coin, reserved_amount,
                         reserved_cash, reset_coins, reset_portfolio,
                         resolve_coin_pair, save_portfolio, save_strategies,
                         sma_series,
                         sweep_sma, trailing_order_state, update_coin)

# Dark theme palette
BG = "#1e1e2e"
PANEL = "#282840"
FG = "#e6e6f0"
MUTED = "#9a9ab0"
GREEN = "#4ade80"
RED = "#f87171"
ACCENT = "#7c6ff0"
SMA_COLOR = "#fbbf24"   # amber
EMA_COLOR = "#38bdf8"   # sky
COST_COLOR = "#f472b6"  # pink, average-cost line
VOL_UP = "#2f7d4f"      # muted green volume bars
VOL_DOWN = "#8a3a3a"    # muted red volume bars
DONUT_COLORS = ["#7c6ff0", "#4ade80", "#fbbf24", "#38bdf8", "#f87171",
                "#a78bfa", "#34d399", "#fb923c", "#94a3b8", "#f472b6"]

REFRESH_MS = 30_000  # REST refresh / polling fallback every 30 seconds
STREAM_DRAIN_MS = 250  # apply streamed ticks to the window 4x/second


class PaperTradeApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Paper Trading Simulator")
        self.root.geometry("1260x880")
        self.root.minsize(1040, 720)
        self.root.configure(bg=BG)
        self.prices = {}
        self.tickers = {}
        self.chart_range = '7D'  # label into CHART_RANGES
        self.chart_style = 'candles'  # 'candles' or 'line'
        self.show_sma = True
        self.show_ema = True
        self.show_volume = True
        self.chart_cache = {}
        self._chart_view = None  # geometry of last draw, for crosshair
        self.view = 'history'  # history | report | orders | alerts | coins | backtest
        self.backtest_lines = []
        self.lab_lines = []
        self.lab_result = None
        self.lab_queue = queue.Queue()
        self.lab_running = False
        self.strategy_queue = queue.Queue()
        self.strategy_running = False
        self.strategy_backtesting = False
        self._saved_strategy_labels = []
        self.list_items = []  # (kind, id) per listbox line, for double-click
        self._list_view = None  # view currently rendered in the listbox
        self.coin_map = {}
        self.ws_queue = queue.Queue()  # ticks from the stream thread
        self.ws_app = None
        self.ws_live = False
        self.ws_symbols = set()

        style = ttk.Style()
        style.theme_use('clam')
        style.configure('Treeview', background=PANEL, fieldbackground=PANEL,
                        foreground=FG, rowheight=24, font=("Segoe UI", 10))
        style.configure('Treeview.Heading', background=BG, foreground=MUTED,
                        font=("Segoe UI", 10, "bold"))
        style.map('Treeview', background=[('selected', ACCENT)])

        # Layout: header bar on top, then two columns -- holdings and
        # the trade panel on the left, chart and tabbed list on the
        # right -- with a status bar along the bottom. Everything is
        # visible at once; the list and chart absorb extra space when
        # the window is resized.
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(1, weight=1)

        # --- Header: portfolio value + P/L left, cash + actions right ---
        header = tk.Frame(root, bg=BG)
        header.grid(row=0, column=0, sticky='ew', padx=16, pady=(12, 8))
        header_left = tk.Frame(header, bg=BG)
        header_left.pack(side='left')
        tk.Label(header_left, text="Portfolio value", bg=BG, fg=MUTED,
                 font=("Segoe UI", 10)).pack(anchor='w')
        value_row = tk.Frame(header_left, bg=BG)
        value_row.pack(anchor='w')
        self.total_label = tk.Label(value_row, text="$-", bg=BG, fg=FG,
                                    font=("Segoe UI", 26, "bold"))
        self.total_label.pack(side='left')
        self.pl_label = tk.Label(value_row, text="", bg=BG, fg=MUTED,
                                 font=("Segoe UI", 12))
        self.pl_label.pack(side='left', padx=(12, 0), pady=(10, 0))
        header_right = tk.Frame(header, bg=BG)
        header_right.pack(side='right')
        self.cash_label = tk.Label(header_right, text="", bg=BG, fg=MUTED,
                                   font=("Segoe UI", 11))
        self.cash_label.pack(anchor='e')
        header_actions = tk.Frame(header_right, bg=BG)
        header_actions.pack(anchor='e', pady=(6, 0))
        tk.Button(header_actions, text="Refresh now", relief='flat', bg=PANEL,
                  fg=FG, font=("Segoe UI", 10),
                  command=self.refresh).pack(side='left', padx=(0, 6))
        tk.Button(header_actions, text="Export", relief='flat', bg=PANEL,
                  fg=FG, font=("Segoe UI", 10),
                  command=self.gui_export).pack(side='left', padx=(0, 6))
        tk.Button(header_actions, text="Reset", relief='flat', bg=PANEL,
                  fg=RED, font=("Segoe UI", 10),
                  command=self.gui_reset).pack(side='left', padx=(0, 6))
        tk.Button(header_actions, text="Manage coins", bg=ACCENT, fg=FG,
                  relief='flat', font=("Segoe UI", 10, "bold"),
                  command=lambda: self.set_view('coins')).pack(side='left')

        # --- Two-column main area ---
        main = tk.Frame(root, bg=BG)
        main.grid(row=1, column=0, sticky='nsew', padx=16)
        main.grid_columnconfigure(0, weight=5)
        main.grid_columnconfigure(1, weight=7)
        main.grid_rowconfigure(0, weight=1)
        left = tk.Frame(main, bg=BG)
        left.grid(row=0, column=0, sticky='nsew', padx=(0, 8))
        right = tk.Frame(main, bg=BG)
        right.grid(row=0, column=1, sticky='nsew', padx=(8, 0))

        # --- Left: holdings table ---
        tk.Label(left, text="Holdings", bg=BG, fg=FG,
                 font=("Segoe UI", 12, "bold")).pack(anchor='w', pady=(0, 4))
        columns = ('coin', 'amount', 'price', 'change', 'value', 'pl')
        self.table = ttk.Treeview(left, columns=columns, show='headings',
                                  height=5)
        self.table.tag_configure('up', foreground=GREEN)
        self.table.tag_configure('down', foreground=RED)
        for col, title, width in [('coin', 'Coin', 58), ('amount', 'Amount', 118),
                                  ('price', 'Price', 98), ('change', '24h', 70),
                                  ('value', 'Value', 88), ('pl', 'P/L', 84)]:
            self.table.heading(col, text=title)
            self.table.column(col, width=width, minwidth=width,
                              anchor='e' if col != 'coin' else 'w')
        self.table.pack(fill='both', expand=True)
        self.table.bind('<<TreeviewSelect>>', self.on_table_select)

        # --- Left: trade panel ---
        tk.Label(left, text="Trade", bg=BG, fg=FG,
                 font=("Segoe UI", 12, "bold")).pack(anchor='w', pady=(14, 4))
        trade = tk.Frame(left, bg=PANEL)
        trade.pack(fill='x')
        inner = tk.Frame(trade, bg=PANEL)
        inner.pack(fill='x', padx=12, pady=12)
        inner.grid_columnconfigure(1, weight=1)
        self.coin_map = get_coins(load_portfolio())
        self.coin_var = tk.StringVar(value=default_coin(self.coin_map))
        self.coin_menu = tk.OptionMenu(inner, self.coin_var, *self.coin_map,
                                       command=lambda _c: (self.show_selected_price(),
                                                           self.draw_chart()))
        self.coin_menu.config(bg=BG, fg=FG, activebackground=ACCENT,
                              font=("Segoe UI", 11), highlightthickness=0)
        self.coin_menu.grid(row=0, column=0, sticky='w')
        self.price_label = tk.Label(inner, text="-", bg=PANEL, fg=FG,
                                    font=("Segoe UI", 14, "bold"), anchor='e')
        self.price_label.grid(row=0, column=1, sticky='e')
        # Amount + quick amounts on one row.
        amount_row = tk.Frame(inner, bg=PANEL)
        amount_row.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(10, 0))
        tk.Label(amount_row, text="$", bg=PANEL, fg=FG,
                 font=("Segoe UI", 12)).pack(side='left')
        self.amount_entry = tk.Entry(amount_row, width=12,
                                     font=("Segoe UI", 12), bg=BG, fg=FG,
                                     insertbackground=FG)
        self.amount_entry.pack(side='left', padx=(2, 10))
        tk.Label(amount_row, text="Quick:", bg=PANEL, fg=MUTED).pack(side='left',
                                                                      padx=2)
        for dollars in (25, 100, 500, 1000):
            tk.Button(amount_row, text=f"${dollars}", bg=BG, fg=FG,
                      relief='flat',
                      command=lambda d=dollars: self.set_amount(d)).pack(
                          side='left', padx=2)
        # Buy / Sell as two big halves.
        action_row = tk.Frame(inner, bg=PANEL)
        action_row.grid(row=2, column=0, columnspan=2, sticky='ew', pady=(10, 0))
        action_row.grid_columnconfigure(0, weight=1)
        action_row.grid_columnconfigure(1, weight=1)
        tk.Button(action_row, text="Buy", command=self.buy, bg=GREEN,
                  fg="#10240f", font=("Segoe UI", 12, "bold"),
                  relief='flat', pady=4).grid(row=0, column=0, sticky='ew',
                                              padx=(0, 4))
        tk.Button(action_row, text="Sell", command=self.sell, bg=RED,
                  fg="#2b0f0f", font=("Segoe UI", 12, "bold"),
                  relief='flat', pady=4).grid(row=0, column=1, sticky='ew',
                                              padx=(4, 0))
        # Limit orders + price alerts share one target-price box.
        # Limit Buy/Sell use the $ amount above; alerts only use the target.
        tk.Label(inner, text="Limit & protective orders, price alerts",
                 bg=PANEL,
                 fg=MUTED, font=("Segoe UI", 10, "bold")).grid(
                     row=3, column=0, columnspan=2, sticky='w', pady=(14, 6))
        target_row = tk.Frame(inner, bg=PANEL)
        target_row.grid(row=4, column=0, columnspan=2, sticky='ew')
        tk.Label(target_row, text="Target $", bg=PANEL, fg=FG,
                 font=("Segoe UI", 11)).pack(side='left', padx=(0, 4))
        self.target_entry = tk.Entry(target_row, width=14,
                                     font=("Segoe UI", 12), bg=BG, fg=FG,
                                     insertbackground=FG)
        self.target_entry.pack(side='left')
        limit_row = tk.Frame(inner, bg=PANEL)
        limit_row.grid(row=5, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        for col in range(4):
            limit_row.grid_columnconfigure(col, weight=1)
        for col, (text, command) in enumerate([
                ('Limit Buy', lambda: self.limit_order('buy')),
                ('Limit Sell', lambda: self.limit_order('sell')),
                ('Alert Above', lambda: self.price_alert('above')),
                ('Alert Below', lambda: self.price_alert('below'))]):
            tk.Button(limit_row, text=text, command=command, bg=BG, fg=FG,
                      font=("Segoe UI", 10, "bold"), relief='flat',
                      pady=4).grid(row=0, column=col, sticky='ew',
                                   padx=(0 if col == 0 else 3,
                                         0 if col == 3 else 3))
        # Protective sells share the amount + target boxes; Trail %
        # reads the target as a percent drop from the peak.
        protective_row = tk.Frame(inner, bg=PANEL)
        protective_row.grid(row=6, column=0, columnspan=2, sticky='ew',
                            pady=(6, 0))
        for col in range(3):
            protective_row.grid_columnconfigure(col, weight=1)
        for col, (text, kind) in enumerate([
                ('Stop Loss', 'stop_loss'),
                ('Take Profit', 'take_profit'),
                ('Trail %', 'trailing_stop')]):
            tk.Button(protective_row, text=text, bg=BG, fg=FG,
                      font=("Segoe UI", 10, "bold"), relief='flat', pady=4,
                      command=lambda kind=kind: self.protective_order(kind)
                      ).grid(row=0, column=col, sticky='ew',
                             padx=(0 if col == 0 else 3,
                                   0 if col == 2 else 3))

        # --- Left: allocation donut ---
        tk.Label(left, text="Allocation", bg=BG, fg=FG,
                 font=("Segoe UI", 12, "bold")).pack(anchor='w', pady=(14, 4))
        donut_frame = tk.Frame(left, bg=PANEL)
        donut_frame.pack(fill='both', expand=True)
        self.donut = tk.Canvas(donut_frame, height=210, bg=PANEL,
                               highlightthickness=0)
        self.donut.pack(side='left', fill='both', expand=True)
        self.donut.bind('<Configure>', lambda _e: self.draw_donut())
        self.donut_legend = tk.Label(donut_frame, text="", bg=PANEL, fg=FG,
                                     font=("Consolas", 9), anchor='nw',
                                     justify='left')
        self.donut_legend.pack(side='right', padx=(0, 16), pady=12,
                               anchor='n')
        self._donut_portfolio = None

        # --- Right: price chart ---
        chart_head = tk.Frame(right, bg=BG)
        chart_head.pack(fill='x')
        self.chart_title = tk.Label(chart_head, text="Price chart", bg=BG,
                                    fg=FG, font=("Segoe UI", 12, "bold"))
        self.chart_title.pack(side='left')
        self.range_btns = {}
        for label in reversed(list(CHART_RANGES)):
            btn = tk.Button(chart_head, text=label, relief='flat',
                            command=lambda label=label: self.set_range(label))
            btn.pack(side='right', padx=2)
            self.range_btns[label] = btn
        self.style_btns = {}
        for style, label in [('line', 'Line'), ('candles', 'Candles')]:
            btn = tk.Button(chart_head, text=label, relief='flat',
                            command=lambda style=style: self.set_style(style))
            btn.pack(side='right', padx=2)
            self.style_btns[style] = btn
        indicator_row = tk.Frame(right, bg=BG)
        indicator_row.pack(fill='x', pady=(2, 0))
        self.indicator_btns = {}
        for key, label in [('volume', 'Vol'), ('ema', 'EMA 50'),
                           ('sma', 'SMA 20')]:
            btn = tk.Button(indicator_row, text=label, relief='flat',
                            font=("Segoe UI", 9),
                            command=lambda key=key: self.toggle_indicator(key))
            btn.pack(side='right', padx=2)
            self.indicator_btns[key] = btn
        tk.Label(indicator_row, text="Indicators:", bg=BG, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side='right', padx=(0, 4))
        self.chart = tk.Canvas(right, height=320, bg=PANEL,
                               highlightthickness=0)
        self.chart.pack(fill='both', expand=True, pady=(4, 12))
        self.chart.bind('<Configure>', lambda _e: self.draw_chart())
        self.chart.bind('<Motion>', self.chart_crosshair)
        self.chart.bind('<Leave>', lambda _e: self.chart.delete('crosshair'))

        # --- Right: tabbed list ---
        toggle = tk.Frame(right, bg=BG)
        toggle.pack(fill='x')
        self.history_btn = tk.Button(toggle, text="History", relief='flat',
                                     command=lambda: self.set_view('history'))
        self.history_btn.pack(side='left', padx=(0, 4))
        self.report_btn = tk.Button(toggle, text="Report", relief='flat',
                                    command=lambda: self.set_view('report'))
        self.report_btn.pack(side='left', padx=(0, 4))
        self.orders_btn = tk.Button(toggle, text="Orders", relief='flat',
                                    command=lambda: self.set_view('orders'))
        self.orders_btn.pack(side='left', padx=(0, 4))
        self.alerts_btn = tk.Button(toggle, text="Alerts", relief='flat',
                                    command=lambda: self.set_view('alerts'))
        self.alerts_btn.pack(side='left', padx=(0, 4))
        self.coins_btn = tk.Button(toggle, text="Coins", relief='flat',
                                   command=lambda: self.set_view('coins'))
        self.coins_btn.pack(side='left', padx=(0, 4))
        self.backtest_btn = tk.Button(toggle, text="Backtest", relief='flat',
                                      command=lambda: self.set_view('backtest'))
        self.backtest_btn.pack(side='left', padx=(0, 4))
        self.value_btn = tk.Button(toggle, text="Value", relief='flat',
                                   command=lambda: self.set_view('value'))
        self.value_btn.pack(side='left', padx=(0, 4))
        self.lab_btn = tk.Button(toggle, text="Lab", relief='flat',
                                 command=lambda: self.set_view('lab'))
        self.lab_btn.pack(side='left')

        # Coin management form, shown only in the Coins view. Add/update
        # verify the pair with Kraken before saving; pair may be blank
        # when adding (defaults to SYMBOLUSD).
        self.coin_form = tk.Frame(right, bg=PANEL)
        form_inner = tk.Frame(self.coin_form, bg=PANEL)
        form_inner.pack(pady=8)
        tk.Label(form_inner, text="Symbol", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10)).pack(side='left', padx=4)
        self.coin_symbol_entry = tk.Entry(form_inner, width=8,
                                          font=("Segoe UI", 11), bg=BG, fg=FG,
                                          insertbackground=FG)
        self.coin_symbol_entry.pack(side='left', padx=4)
        tk.Label(form_inner, text="Pair", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10)).pack(side='left', padx=4)
        self.coin_pair_entry = tk.Entry(form_inner, width=11,
                                        font=("Segoe UI", 11), bg=BG, fg=FG,
                                        insertbackground=FG)
        self.coin_pair_entry.pack(side='left', padx=4)
        for text, command in [('Add', self.gui_add_coin),
                              ('Update', self.gui_update_coin),
                              ('Remove', self.gui_remove_coin),
                              ('Reset', self.gui_reset_coins)]:
            tk.Button(form_inner, text=text, command=command, bg=BG, fg=FG,
                      font=("Segoe UI", 10, "bold"), relief='flat',
                      padx=6).pack(side='left', padx=2)

        # Backtest form, shown only in the Backtest view. Runs an SMA
        # crossover on the selected coin's hourly Kraken candles.
        self.backtest_form = tk.Frame(right, bg=PANEL)
        bt_inner = tk.Frame(self.backtest_form, bg=PANEL)
        bt_inner.pack(pady=8)
        tk.Label(bt_inner, text="Backtest (selected coin):", bg=PANEL,
                 fg=FG, font=("Segoe UI", 10)).pack(side='left', padx=4)
        tk.Label(bt_inner, text="Fast (h)", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10)).pack(side='left', padx=4)
        self.bt_fast_entry = tk.Entry(bt_inner, width=5,
                                      font=("Segoe UI", 11), bg=BG, fg=FG,
                                      insertbackground=FG)
        self.bt_fast_entry.insert(0, '24')
        self.bt_fast_entry.pack(side='left', padx=4)
        tk.Label(bt_inner, text="Slow (h)", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10)).pack(side='left', padx=4)
        self.bt_slow_entry = tk.Entry(bt_inner, width=5,
                                      font=("Segoe UI", 11), bg=BG, fg=FG,
                                      insertbackground=FG)
        self.bt_slow_entry.insert(0, '168')
        self.bt_slow_entry.pack(side='left', padx=4)
        tk.Button(bt_inner, text="Run SMA", command=self.gui_backtest,
                  bg=ACCENT, fg=FG, font=("Segoe UI", 10, "bold"),
                  relief='flat', padx=8).pack(side='left', padx=4)
        tk.Button(bt_inner, text="RSI", command=self.gui_backtest_rsi,
                  bg=BG, fg=FG, font=("Segoe UI", 10, "bold"),
                  relief='flat', padx=8).pack(side='left', padx=2)
        tk.Button(bt_inner, text="Sweep", command=self.gui_backtest_sweep,
                  bg=BG, fg=FG, font=("Segoe UI", 10, "bold"),
                  relief='flat', padx=8).pack(side='left', padx=2)

        # AI Strategy Lab form, shown only in the Lab view. The AI
        # proposes rule strategies; the app backtests them (70% of
        # candles to develop, 30% held out to validate).
        self.lab_form = tk.Frame(right, bg=PANEL)
        lab_inner = tk.Frame(self.lab_form, bg=PANEL)
        lab_inner.pack(fill='x', padx=8, pady=8)
        tk.Label(lab_inner, text="AI Strategy Lab — goal for the "
                 "selected coin:", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10, "bold")).pack(anchor='w')
        self.lab_goal_entry = tk.Entry(lab_inner, font=("Segoe UI", 11),
                                       bg=BG, fg=FG, insertbackground=FG)
        self.lab_goal_entry.insert(
            0, "Beat buy-and-hold with lower drawdown, "
               "at most a few trades a week")
        self.lab_goal_entry.pack(fill='x', pady=(4, 6))
        lab_row = tk.Frame(lab_inner, bg=PANEL)
        lab_row.pack(fill='x')
        tk.Label(lab_row, text="Backend", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10)).pack(side='left', padx=(0, 4))
        self.lab_backend_var = tk.StringVar(value='Ollama (local)')
        backend_menu = tk.OptionMenu(
            lab_row, self.lab_backend_var,
            *[ai_strategy.BACKEND_LABELS[b] for b in ai_strategy.BACKENDS])
        backend_menu.config(bg=BG, fg=FG, relief='flat',
                            font=("Segoe UI", 9),
                            activebackground=ACCENT)
        backend_menu['menu'].config(bg=PANEL, fg=FG)
        backend_menu.pack(side='left', padx=(0, 6))
        tk.Label(lab_row, text="Rounds", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10)).pack(side='left', padx=(0, 4))
        self.lab_rounds_var = tk.StringVar(value='3')
        rounds_menu = tk.OptionMenu(lab_row, self.lab_rounds_var,
                                    '1', '2', '3', '4', '5')
        rounds_menu.config(bg=BG, fg=FG, relief='flat',
                           font=("Segoe UI", 9), activebackground=ACCENT)
        rounds_menu['menu'].config(bg=PANEL, fg=FG)
        rounds_menu.pack(side='left', padx=(0, 6))
        tk.Label(lab_row, text="Candles", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10)).pack(side='left', padx=(0, 4))
        # Kraken caps at ~720 candles: 1m = ~12h, 15m = ~7.5d,
        # Hourly = ~30 days, Daily = ~2 years. Hourly stays the
        # default so nothing changes unless chosen.
        self.lab_interval_var = tk.StringVar(value='Hourly')
        interval_menu = tk.OptionMenu(
            lab_row, self.lab_interval_var,
            '1m', '5m', '15m', '30m', 'Hourly', '4h',
            'Daily', 'Weekly', '15d')
        interval_menu.config(bg=BG, fg=FG, relief='flat',
                             font=("Segoe UI", 9),
                             activebackground=ACCENT)
        interval_menu['menu'].config(bg=PANEL, fg=FG)
        interval_menu.pack(side='left', padx=(0, 6))
        tk.Label(lab_row, text="(1m~12h … Weekly~13y)",
                 bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side='left')
        # Buttons on their own row: with the Candles selector added,
        # one row clipped Copy results at the default window size.
        lab_btn_row = tk.Frame(lab_inner, bg=PANEL)
        lab_btn_row.pack(fill='x', pady=(6, 0))
        self.lab_run_btn = tk.Button(
            lab_btn_row, text="Run Lab", command=self.gui_run_lab,
            bg=ACCENT, fg=FG, font=("Segoe UI", 9, "bold"),
            relief='flat', padx=7)
        self.lab_run_btn.pack(side='left', padx=(0, 5))
        # Save any leaderboard rank, not just #1: the best
        # generalizer (multi-coin median) often sits lower.
        tk.Label(lab_btn_row, text="Save rank #", bg=PANEL, fg=FG,
                 font=("Segoe UI", 9)).pack(side='left', padx=(0, 3))
        self.lab_rank_var = tk.StringVar(value='1')
        self.lab_rank_spin = tk.Spinbox(
            lab_btn_row, from_=1, to=99, width=4,
            textvariable=self.lab_rank_var, bg=BG, fg=FG,
            insertbackground=FG, relief='flat',
            font=("Segoe UI", 9), state='disabled')
        self.lab_rank_spin.pack(side='left', padx=(0, 3))
        self.lab_save_btn = tk.Button(
            lab_btn_row, text="Save #1",
            command=self.gui_save_rank_strategy, bg=BG, fg=FG,
            font=("Segoe UI", 9, "bold"), relief='flat', padx=6,
            state='disabled')
        self.lab_save_btn.pack(side='left', padx=(0, 5))
        self.lab_rank_var.trace_add(
            'write', lambda *_a: self._lab_rank_changed())
        self.lab_copy_btn = tk.Button(
            lab_btn_row, text="Copy", command=self.gui_copy_lab_results,
            bg=BG, fg=FG, font=("Segoe UI", 9, "bold"),
            relief='flat', padx=6)
        self.lab_copy_btn.pack(side='left')
        # Multi-coin generalization check, on by default: the top
        # validated strategies are also backtested on 5 other
        # coins' held-out data (report only, ranking unchanged).
        self.lab_multi_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            lab_btn_row,
            text="Multi-coin check",
            variable=self.lab_multi_var, bg=PANEL, fg=FG,
            selectcolor=BG, activebackground=PANEL, activeforeground=FG,
            font=("Segoe UI", 9)).pack(side='left', padx=(10, 0))
        # Run a saved strategy live (approval-gated, like the CLI
        # `strategies run`): pick it, click Run strategy, approve
        # any proposed paper trade in the dialog. It runs on the
        # coin it was saved from, at its saved candle interval.
        run_row = tk.Frame(lab_inner, bg=PANEL)
        run_row.pack(fill='x', pady=(6, 0))
        tk.Label(run_row, text="Saved", bg=PANEL, fg=FG,
                 font=("Segoe UI", 9)).pack(side='left', padx=(0, 4))
        self.saved_strategy_var = tk.StringVar(
            value='(no saved strategies)')
        self.saved_strategy_menu = tk.OptionMenu(
            run_row, self.saved_strategy_var,
            '(no saved strategies)')
        self.saved_strategy_menu.config(
            bg=BG, fg=FG, relief='flat', font=("Segoe UI", 9),
            activebackground=ACCENT, width=26)
        self.saved_strategy_menu['menu'].config(bg=PANEL, fg=FG)
        self.saved_strategy_menu.pack(side='left', padx=(0, 5))
        self.strategy_run_btn = tk.Button(
            run_row, text="Run strategy",
            command=self.gui_run_saved_strategy, bg=ACCENT, fg=FG,
            font=("Segoe UI", 9, "bold"), relief='flat', padx=7,
            state='disabled')
        self.strategy_run_btn.pack(side='left', padx=(0, 5))
        # Backtest beside Run; the '(approval required)' hint was
        # dropped so the row fits at minimum window under Windows
        # scaling — the approval dialog carries that message.
        self.strategy_backtest_btn = tk.Button(
            run_row, text="Backtest",
            command=self.gui_backtest_saved_strategy, bg=BG, fg=FG,
            font=("Segoe UI", 9), relief='flat', padx=7,
            state='disabled')
        self.strategy_backtest_btn.pack(side='left')
        self._refresh_saved_strategy_menu()

        list_frame = tk.Frame(right, bg=BG)
        self.list_frame = list_frame
        list_frame.pack(fill='both', expand=True, pady=(6, 4))
        scrollbar = tk.Scrollbar(list_frame)
        scrollbar.pack(side='right', fill='y')
        hscrollbar = tk.Scrollbar(list_frame, orient='horizontal')
        hscrollbar.pack(side='bottom', fill='x')
        self.listbox = tk.Listbox(
            list_frame, font=("Consolas", 9), bg=PANEL, fg=FG,
            relief='flat', highlightthickness=0,
            selectmode='extended', selectbackground=ACCENT,
            selectforeground=FG, exportselection=False, activestyle='none',
            yscrollcommand=scrollbar.set, xscrollcommand=hscrollbar.set)
        self.listbox.pack(side='left', fill='both', expand=True)
        scrollbar.config(command=self.listbox.yview)
        hscrollbar.config(command=self.listbox.xview)
        # Double-click a pending order to cancel it, an alert to delete it.
        self.listbox.bind('<Double-Button-1>', self.on_list_double_click)
        # Clicking a coin in the Coins view fills the management form.
        self.listbox.bind('<<ListboxSelect>>', self.on_list_select)
        # Copyable lists: click a list, Ctrl+A selects every line,
        # Ctrl+C copies the selection (or all lines if none selected).
        self.listbox.bind('<Control-a>', self.on_list_select_all)
        self.listbox.bind('<Control-A>', self.on_list_select_all)
        self.listbox.bind('<Control-c>', self.on_list_copy)
        self.listbox.bind('<Control-C>', self.on_list_copy)
        self.listbox.bind('<<Copy>>', self.on_list_copy)
        # Mouse wheel (Windows/macOS delta; Linux Button-4/5).
        self.listbox.bind('<MouseWheel>', self.on_list_mousewheel)
        self.listbox.bind('<Shift-MouseWheel>', self.on_list_mousewheel)
        self.listbox.bind('<Button-4>', self.on_list_mousewheel)
        self.listbox.bind('<Button-5>', self.on_list_mousewheel)
        self.listbox.bind('<Shift-Button-4>', self.on_list_mousewheel)
        self.listbox.bind('<Shift-Button-5>', self.on_list_mousewheel)

        # Portfolio value chart, swapped in for the list in Value view.
        self.value_canvas = tk.Canvas(right, bg=PANEL, highlightthickness=0)
        self.value_canvas.bind('<Configure>',
                               lambda _e: self.draw_value_chart())

        # --- Status bar ---
        status_frame = tk.Frame(root, bg=BG)
        status_frame.grid(row=2, column=0, sticky='ew', padx=16,
                          pady=(4, 10))
        self.status_label = tk.Label(status_frame, text="", bg=BG, fg=MUTED,
                                     font=("Segoe UI", 10), anchor='w')
        self.status_label.pack(side='left', fill='x', expand=True)
        self.live_label = tk.Label(status_frame, text="○ polling", bg=BG,
                                   fg=MUTED, font=("Segoe UI", 10, "bold"))
        self.live_label.pack(side='right')

        self.refresh()
        self.root.after(REFRESH_MS, self.auto_refresh)
        self.start_stream()
        self.root.after(STREAM_DRAIN_MS, self.drain_stream)

    # ---------- helpers ----------

    def set_status(self, text, color=MUTED):
        self.status_label.config(text=text, fg=color)

    # ---------- copyable lists ----------

    def _copy_lines_to_clipboard(self, lines, description):
        text = "\n".join(str(line) for line in lines)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()
        noun = "line" if len(lines) == 1 else "lines"
        self.set_status(f"Copied {len(lines)} {noun} to clipboard "
                        f"({description}).", GREEN)
        return text

    def load_saved(self, portfolio=None):
        """Saved strategy definitions from strategies.json. A corrupt
        file with no readable backup shows in the status bar and
        blocks saving, so it is never silently overwritten."""
        try:
            saved = load_strategies(
                portfolio if portfolio is not None
                else load_portfolio())
        except ValueError as e:
            self._strategies_error = str(e)
            self.set_status(f'Error: {e}', RED)
            return []
        self._strategies_error = None
        return saved

    def save_saved(self, saved):
        if getattr(self, '_strategies_error', None):
            self.set_status(f"Error: {self._strategies_error}", RED)
            return False
        save_strategies(saved)
        return True

    def gui_copy_lab_results(self):
        """Copy every Lab line, including saved strategies mid-run."""
        lines = list(self.listbox.get(0, tk.END)) \
            if self.view == 'lab' else list(self.lab_lines)
        if self.lab_running:
            # Saved strategies are hidden from the list while a run is
            # in progress; include them in the copied text anyway.
            saved = self.load_saved()
            if saved:
                lines = lines + ["", f"Saved strategies ({len(saved)}):"]
                for i, record in enumerate(saved, 1):
                    interval = record.get('interval') or 'hourly'
                    lines.append(f"  {i}. {record['name']} "
                                 f"({interval})")
                    lines.append(f"     {record.get('description', '')}")
        return self._copy_lines_to_clipboard(lines, "all Lab results")

    def on_list_select_all(self, _event=None):
        if self.listbox.size():
            self.listbox.selection_set(0, tk.END)
            self.listbox.activate(0)
        self.set_status(f"Selected all {self.listbox.size()} lines — "
                        "Ctrl+C copies them.", GREEN)
        return 'break'

    def on_list_copy(self, _event=None):
        selection = self.listbox.curselection()
        if selection:
            lines = [self.listbox.get(i) for i in selection]
            description = "selected lines"
        else:
            lines = list(self.listbox.get(0, tk.END))
            description = "all lines; none were selected"
        self._copy_lines_to_clipboard(lines, description)
        return 'break'

    def on_list_mousewheel(self, event):
        # Shift+wheel scrolls sideways for long leaderboard lines.
        horizontal = bool(getattr(event, 'state', 0) & 0x0001)
        if getattr(event, 'num', None) in (4, 5):
            units = -3 if event.num == 4 else 3
        else:
            delta = getattr(event, 'delta', 0)
            if not delta:
                return 'break'
            # Windows reports multiples of 120; macOS small deltas.
            units = -int(delta / 120) * 3 if abs(delta) >= 120 \
                else (-3 if delta > 0 else 3)
        if horizontal:
            self.listbox.xview_scroll(units, 'units')
        else:
            self.listbox.yview_scroll(units, 'units')
        return 'break'

    def set_amount(self, dollars):
        self.amount_entry.delete(0, tk.END)
        self.amount_entry.insert(0, str(dollars))

    def set_view(self, view):
        self.view = view
        # Value view swaps the listbox for a value-history canvas.
        if view == 'value':
            self.list_frame.pack_forget()
            self.value_canvas.pack(fill='both', expand=True, pady=(6, 4))
        else:
            self.value_canvas.pack_forget()
            if not self.list_frame.winfo_ismapped():
                self.list_frame.pack(fill='both', expand=True, pady=(6, 4))
        if view == 'coins':
            self.coin_form.pack(fill='x', pady=(8, 0),
                                before=self.list_frame)
        else:
            self.coin_form.pack_forget()
        if view == 'backtest':
            self.backtest_form.pack(fill='x', pady=(8, 0),
                                    before=self.list_frame)
        else:
            self.backtest_form.pack_forget()
        if view == 'lab':
            self.lab_form.pack(fill='x', pady=(8, 0),
                               before=self.list_frame)
        else:
            self.lab_form.pack_forget()
        self.show_list(load_portfolio())

    def on_table_select(self, _event):
        selected = self.table.selection()
        if selected:
            coin = self.table.item(selected[0])['values'][0]
            if coin in self.coin_map:
                self.coin_var.set(coin)
                self.show_selected_price()
                self.draw_chart()

    def show_selected_price(self):
        coin = self.coin_var.get()
        if coin in self.tickers:
            t = self.tickers[coin]
            arrow = '▲' if t['change_pct'] >= 0 else '▼'
            self.price_label.config(
                text=f"{format_price(t['price'])} {arrow}{t['change_pct']:+.2f}%",
                fg=GREEN if t['change_pct'] >= 0 else RED)
        elif coin in self.prices:
            self.price_label.config(text=format_price(self.prices[coin]), fg=FG)
        else:
            self.price_label.config(text="-", fg=FG)

    # ---------- display ----------

    def show_portfolio(self, portfolio):
        # Table shows total coin owned: available + reserved in limit sells.
        holdings = {}
        for coin in get_coins(portfolio):
            amount = (portfolio['holdings'].get(coin, 0)
                      + reserved_amount(portfolio, coin))
            if amount > 0:
                holdings[coin] = amount
        cash_reserved = reserved_cash(portfolio)
        cash_text = f"Cash: ${portfolio['cash']:,.2f}"
        if cash_reserved:
            cash_text += f"  (+ ${cash_reserved:,.2f} reserved in limit orders)"
        self.cash_label.config(text=cash_text)
        for row in self.table.get_children():
            self.table.delete(row)
        total = portfolio['cash'] + cash_reserved
        complete = True
        stats = coin_stats(portfolio)
        for coin in sorted(holdings):
            amount = holdings[coin]
            if coin in self.prices:
                price = self.prices[coin]
                value = amount * price
                total += value
                change = self.tickers.get(coin, {}).get('change_pct')
                change_text = f"{change:+.2f}%" if change is not None else "-"
                entry = stats.get(coin, {'in': 0.0, 'out': 0.0})
                net = entry['out'] + value - entry['in']
                pl_text = f"{'+' if net >= 0 else '-'}${abs(net):,.2f}"
                tag = 'up' if net >= 0 else 'down'
                self.table.insert('', 'end', tags=(tag,), values=(
                    coin, f"{amount:.8f}", format_price(price),
                    change_text, f"${value:,.2f}", pl_text))
            else:
                complete = False
                self.table.insert('', 'end', values=(
                    coin, f"{amount:.8f}", "-", "-", "-", "-"))
        if not holdings:
            self.table.insert('', 'end', values=("No coins held", "", "", "", "", ""))
        if complete:
            profit = total - STARTING_CASH
            percent = profit / STARTING_CASH * 100
            self.total_label.config(text=f"${total:,.2f}")
            sign = '+' if profit >= 0 else '-'
            self.pl_label.config(
                text=f"{sign}${abs(profit):,.2f} ({percent:+.2f}%) all time",
                fg=GREEN if profit >= 0 else RED)
        else:
            self.total_label.config(text="$-")
            self.pl_label.config(text="prices unavailable", fg=MUTED)
        self.show_selected_price()
        self._donut_portfolio = portfolio
        self.draw_donut()
        self.show_list(portfolio)

    def show_list(self, portfolio):
        # Live ticks rebuild the list several times a second. Preserve
        # the user's scroll position and selection within a view, so
        # they can scroll up and read/copy earlier lines; only follow
        # the bottom when they were already there (or just switched to
        # a view that normally opens at its newest line).
        same_view = self._list_view == self.view
        y_first, y_last = self.listbox.yview()
        x_first = self.listbox.xview()[0]
        selection = self.listbox.curselection() if same_view else ()
        was_at_bottom = y_last >= 0.999
        self._show_list_content(portfolio)
        self._list_view = self.view
        if self.view == 'value':
            return
        size = self.listbox.size()
        for index in selection:
            if index < size:
                self.listbox.selection_set(index)
        if same_view:
            self.listbox.xview_moveto(x_first)
            if was_at_bottom and self.view in (
                    'history', 'orders', 'alerts', 'lab'):
                self.listbox.see(tk.END)
            else:
                self.listbox.yview_moveto(y_first)

    def _show_list_content(self, portfolio):
        for view, btn in [('history', self.history_btn),
                          ('report', self.report_btn),
                          ('orders', self.orders_btn),
                          ('alerts', self.alerts_btn),
                          ('coins', self.coins_btn),
                          ('backtest', self.backtest_btn),
                          ('value', self.value_btn),
                          ('lab', self.lab_btn)]:
            btn.config(bg=ACCENT if self.view == view else PANEL, fg=FG)
        self.listbox.delete(0, tk.END)
        self.list_items = []
        if self.view == 'value':
            self.draw_value_chart(portfolio)
            return
        if self.view == 'report':
            prices = {c: self.prices[c] for c in get_coins(portfolio) if c in self.prices}
            for line in build_report(portfolio, prices):
                self.listbox.insert(tk.END, line)
                self.list_items.append(None)
            return
        if self.view == 'orders':
            orders = portfolio.get('orders', [])
            if not orders:
                self.listbox.insert(tk.END, "No orders yet. Set an amount "
                                    "and target, then click Limit Buy/Sell, "
                                    "Stop Loss, Take Profit, or Trail %.")
                self.list_items.append(None)
                return
            for order in orders:
                self.listbox.insert(tk.END, format_order(order))
                self.list_items.append(('order', order['id']))
            self.listbox.see(tk.END)
            return
        if self.view == 'alerts':
            alerts = portfolio.get('alerts', [])
            if not alerts:
                self.listbox.insert(tk.END, "No price alerts yet. "
                                    "Set a target price and click Alert Above/Below.")
                self.list_items.append(None)
                return
            for alert in alerts:
                self.listbox.insert(tk.END, format_alert(alert))
                self.list_items.append(('alert', alert['id']))
            self.listbox.see(tk.END)
            return
        if self.view == 'backtest':
            lines = self.backtest_lines or [
                "Pick a coin in the trade panel, then:",
                "Run SMA: all-in when the fast average is above the slow,",
                "sell when it drops below (set fast/slow hours first).",
                "RSI: buy when RSI < 30, sell when RSI > 70.",
                "Sweep: rank every fast/slow SMA combination.",
                "All compared against buy & hold, fees included, with",
                "max drawdown and Sharpe ratio."]
            for line in lines:
                self.listbox.insert(tk.END, line)
                self.list_items.append(None)
            return
        if self.view == 'lab':
            lines = self.lab_lines or [
                "The AI proposes rule strategies (never code); the app",
                "backtests each on the first 70% of candles and",
                "validates the top 5 traded on the held-out 30% —",
                "strategies that only worked in-sample get an",
                "overfit warning. Each round reports how many",
                "proposals were accepted/rejected, and why. The",
                "multi-coin check also tests the top strategies",
                "on 5 other coins' held-out data.",
                "",
                "Candles: Hourly = ~30 days; Daily = ~2 years",
                "(several market regimes — the sterner test).",
                "",
                "Pick a coin in the trade panel, write a goal, choose a",
                "backend, and click Run Lab. Ollama runs locally",
                "(ollama pull qwen3.5:4b once); Cloudflare/EXAONE/Gemini",
                "read their API key from an environment variable.",
                "",
                "Saved strategies appear below after you save one."]
            saved = self.load_saved(portfolio)
            self._refresh_saved_strategy_menu(portfolio)
            if saved and not self.lab_running:
                lines = lines + ["", f"Saved strategies ({len(saved)}):"]
                for i, record in enumerate(saved, 1):
                    stats = []
                    if record.get('coin'):
                        stats.append(record['coin'])
                    # Pre-daily-mode saves have no interval: hourly.
                    stats.append(record.get('interval') or 'hourly')
                    if record.get('out_of_sample_pct') is not None:
                        stats.append(
                            f"out-of-sample "
                            f"{record['out_of_sample_pct']:+.2f}%")
                    if record.get('overfit'):
                        stats.append("⚠ overfit?")
                    multi_text = \
                        ai_strategy.format_multi_summary_short(
                            record.get('multi_coin'))
                    if multi_text:
                        stats.append(multi_text)
                    suffix = f"  ({', '.join(stats)})" if stats else ""
                    lines.append(f"  {i}. {record['name']}{suffix}")
                    lines.append(f"     {record.get('description', '')}")
            for line in lines:
                self.listbox.insert(tk.END, line)
                self.list_items.append(None)
            self.listbox.see(tk.END)
            return
        if self.view == 'coins':
            for symbol, (pair, key) in get_coins(portfolio).items():
                held = portfolio['holdings'].get(symbol, 0)
                held_text = f"  (holding {held:.8f})" if held > 0 else ""
                self.listbox.insert(tk.END,
                                    format_coin(symbol, pair, key) + held_text)
                self.list_items.append(('coin', symbol))
            return
        history = portfolio.get('history', [])
        if not history:
            self.listbox.insert(tk.END, "No trades yet.")
            self.list_items.append(None)
            return
        for trade in history:
            coin = trade.get('coin', 'BTC')
            amount = trade.get('amount', trade.get('btc', 0))
            fee = trade.get('fee', 0)
            fee_text = f"  (fee ${fee:,.2f})" if fee else ""
            source = trade.get('source', 'market')
            source_text = f"  [{source}]" if source != 'market' else ""
            self.listbox.insert(
                tk.END,
                f"{trade['time']}  {trade['type'].upper():4}  "
                f"${trade['dollars']:,.2f}  {amount:.8f} {coin} "
                f"@ {format_price(trade['price'])}{fee_text}{source_text}")
            self.list_items.append(None)
        self.listbox.see(tk.END)

    def on_list_double_click(self, event):
        if getattr(event, 'y', None) is not None and self.listbox.size():
            index = self.listbox.nearest(event.y)
        else:
            selection = self.listbox.curselection()
            if not selection:
                return
            index = selection[0]
        if index >= len(self.list_items) or not self.list_items[index]:
            return
        kind, item_id = self.list_items[index]
        portfolio = load_portfolio()
        try:
            if kind == 'order':
                order = cancel_order(portfolio, item_id)
                message = f"Cancelled limit order #{item_id}; reserved funds returned."
            else:
                delete_alert(portfolio, item_id)
                message = f"Deleted price alert #{item_id}."
        except ValueError as e:
            self.set_status(f"Error: {e}", RED)
            return
        save_portfolio(portfolio)
        self.show_portfolio(portfolio)
        self.set_status(message, GREEN)

    # ---------- actions ----------

    def refresh(self):
        self.chart_cache.clear()
        portfolio = load_portfolio()
        events = []
        try:
            self.coin_map = get_coins(portfolio)
            if self.coin_var.get() not in self.coin_map:
                self.coin_var.set(default_coin(self.coin_map))
            self.tickers = fetch_tickers(list(self.coin_map), self.coin_map)
            self.prices = {coin: t['price'] for coin, t in self.tickers.items()}
            # The GUI is the engine: every refresh checks limit orders
            # and price alerts against the fresh prices.
            peaks_before = trailing_order_state(portfolio)
            events = process_orders_and_alerts(portfolio, self.prices)
            snapshot = record_value_snapshot(portfolio, self.prices)
            # A trailing stop's peak can rise with no event; save it
            # or the next reload forgets the peak.
            if (events or snapshot
                    or trailing_order_state(portfolio) != peaks_before):
                save_portfolio(portfolio)
            self.set_status("Prices updated. " + ("Live stream connected." if self.ws_live else "Auto-refresh every 30s."))
        except (requests.exceptions.RequestException, KrakenError) as e:
            self.set_status(f"Error fetching prices: {e}", RED)
        self.show_portfolio(portfolio)
        self.draw_chart()
        if events:
            self.root.bell()
            self.set_status('  '.join(events), GREEN)
        # Coin list changed? Restart the stream so it subscribes to
        # exactly the current coins (the thread reconnects itself).
        symbols = {ws_symbol(c) for c in self.coin_map}
        if self.ws_app is not None and symbols != self.ws_symbols:
            self.ws_app.close()

    def set_range(self, label):
        self.chart_range = label
        # 720 candles would merge into a solid band; default that one
        # range to the line, the rest to candles. The toggle overrides.
        self.chart_style = 'line' if label == '30D' else 'candles'
        self.draw_chart()

    def set_style(self, style):
        self.chart_style = style
        self.draw_chart()

    def toggle_indicator(self, key):
        if key == 'sma':
            self.show_sma = not self.show_sma
        elif key == 'ema':
            self.show_ema = not self.show_ema
        else:
            self.show_volume = not self.show_volume
        self.draw_chart()

    def draw_chart(self):
        coin = self.coin_var.get()
        for label, btn in self.range_btns.items():
            btn.config(bg=ACCENT if label == self.chart_range else PANEL, fg=FG)
        for style, btn in self.style_btns.items():
            btn.config(bg=ACCENT if style == self.chart_style else PANEL,
                       fg=FG)
        for key, btn in self.indicator_btns.items():
            shown = {'sma': self.show_sma, 'ema': self.show_ema,
                     'volume': self.show_volume}[key]
            btn.config(bg=ACCENT if shown else PANEL, fg=FG)
        self.chart_title.config(text=f"{coin} price chart")
        canvas = self.chart
        canvas.delete('all')
        self._chart_view = None
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 50:
            return
        interval, count = CHART_RANGES[self.chart_range]
        key = (coin, interval)
        if key not in self.chart_cache:
            try:
                self.chart_cache[key] = fetch_candles(
                    coin, interval=interval, coin_map=self.coin_map)
            except (requests.exceptions.RequestException, KrakenError, KeyError) as e:
                canvas.create_text(width // 2, height // 2, fill=MUTED,
                                   text=f"Chart unavailable: {e}")
                return
        all_candles = self.chart_cache[key]
        candles = all_candles[-count:]
        if len(candles) < 2:
            return
        offset = len(all_candles) - len(candles)
        closes = [c['close'] for c in candles]
        low = min(c['low'] for c in candles)
        high = max(c['high'] for c in candles)
        span = (high - low) or 1
        pad_x, pad_top, pad_bottom = 8, 18, 18
        plot_w = width - 2 * pad_x
        plot_h = height - pad_top - pad_bottom

        def y_of(price):
            return pad_top + (high - price) / span * plot_h

        def x_of(i):
            if self.chart_style == 'candles':
                return pad_x + (i + 0.5) * plot_w / len(candles)
            return pad_x + i * plot_w / (len(candles) - 1)

        self._chart_view = {'candles': candles, 'x_of': x_of,
                            'pad_top': pad_top,
                            'bottom': height - pad_bottom}
        color = GREEN if closes[-1] >= closes[0] else RED

        # Volume bars in the bottom ~18% of the plot, behind the price.
        if self.show_volume:
            volumes = [c.get('volume', 0.0) for c in candles]
            max_volume = max(volumes) or 1.0
            vol_h = plot_h * 0.18
            base = height - pad_bottom
            slot = plot_w / len(candles)
            bar_w = max(1.0, slot * 0.65)
            for i, candle in enumerate(candles):
                bar = volumes[i] / max_volume * vol_h
                if bar < 1:
                    continue
                up = candle['close'] >= candle['open']
                canvas.create_rectangle(
                    x_of(i) - bar_w / 2, base - bar,
                    x_of(i) + bar_w / 2, base,
                    fill=VOL_UP if up else VOL_DOWN, outline='')

        if self.chart_style == 'candles':
            slot = plot_w / len(candles)
            body_w = max(1.0, slot * 0.65)
            for i, candle in enumerate(candles):
                x = x_of(i)
                up = candle['close'] >= candle['open']
                c = GREEN if up else RED
                # wick: low to high; body: open to close
                canvas.create_line(x, y_of(candle['high']),
                                   x, y_of(candle['low']), fill=c)
                top = y_of(max(candle['open'], candle['close']))
                bottom = y_of(min(candle['open'], candle['close']))
                canvas.create_rectangle(
                    x - body_w / 2, top, x + body_w / 2,
                    max(bottom, top + 1), fill=c, outline='')
        else:
            points = []
            for i, close in enumerate(closes):
                points.extend([x_of(i), y_of(close)])
            # filled area under the line
            area = points + [width - pad_x, height - pad_bottom,
                             pad_x, height - pad_bottom]
            canvas.create_polygon(area, fill="#2e2e4a", outline="")
            canvas.create_line(points, fill=color, width=2, smooth=True)

        # Indicator overlays. Series are computed over the full cached
        # history so the visible window starts already warmed up.
        all_closes = [c['close'] for c in all_candles]
        legend_x = pad_x + 150
        for shown, series, line_color, label in [
                (self.show_sma, sma_series(all_closes, 20), SMA_COLOR,
                 'SMA 20'),
                (self.show_ema, ema_series(all_closes, 50), EMA_COLOR,
                 'EMA 50')]:
            if not shown:
                continue
            points = []
            for i in range(len(candles)):
                value = series[offset + i]
                if value is not None and low <= value <= high:
                    points.extend([x_of(i), y_of(value)])
                elif points:
                    if len(points) >= 4:
                        canvas.create_line(points, fill=line_color, width=1)
                    points = []
            if len(points) >= 4:
                canvas.create_line(points, fill=line_color, width=1)
            canvas.create_text(legend_x, 9, anchor='w', fill=line_color,
                               font=("Segoe UI", 9, "bold"), text=label)
            legend_x += 58

        # Dashed line at average cost, when this coin is held.
        cost = avg_cost(load_portfolio(), coin)
        if cost is not None and low <= cost <= high:
            y = y_of(cost)
            canvas.create_line(pad_x, y, width - pad_x, y,
                               fill=COST_COLOR, dash=(5, 4), width=1)
            canvas.create_text(width - pad_x, y - 8, anchor='e',
                               fill=COST_COLOR, font=("Segoe UI", 9, "bold"),
                               text=f"Avg cost {format_price(cost)}")

        change = (closes[-1] - closes[0]) / closes[0] * 100
        canvas.create_text(pad_x, 9, anchor='w', fill=MUTED,
                           font=("Segoe UI", 9),
                           text=f"High {format_price(high)}")
        canvas.create_text(width - pad_x, 9, anchor='e', fill=color,
                           font=("Segoe UI", 9, "bold"),
                           text=f"{change:+.2f}%")
        canvas.create_text(pad_x, height - 9, anchor='w', fill=MUTED,
                           font=("Segoe UI", 9),
                           text=f"Low {format_price(low)}")
        canvas.create_text(width - pad_x, height - 9, anchor='e', fill=FG,
                           font=("Segoe UI", 9),
                           text=f"Now {format_price(closes[-1])}")

    def chart_crosshair(self, event):
        """Vertical line + OHLC readout for the hovered candle."""
        view = self._chart_view
        canvas = self.chart
        canvas.delete('crosshair')
        if not view:
            return
        candles = view['candles']
        x_of = view['x_of']
        index = min(range(len(candles)),
                    key=lambda i: abs(x_of(i) - event.x))
        candle = candles[index]
        x = x_of(index)
        canvas.create_line(x, view['pad_top'], x, view['bottom'],
                           fill=MUTED, dash=(3, 3), tags='crosshair')
        volume = candle.get('volume', 0.0)
        vol_text = (f"{volume:,.0f}" if volume >= 1
                    else f"{volume:.4f}".rstrip('0'))
        text = (f"O {format_price(candle['open'])}  "
                f"H {format_price(candle['high'])}  "
                f"L {format_price(candle['low'])}  "
                f"C {format_price(candle['close'])}  Vol {vol_text}")
        # Readout box along the top, flipped near the right edge.
        width = canvas.winfo_width()
        anchor = 'nw' if x < width * 0.55 else 'ne'
        text_x = x + 8 if anchor == 'nw' else x - 8
        item = canvas.create_text(text_x, view['pad_top'] + 4, anchor=anchor,
                                  fill=FG, font=("Consolas", 9), text=text,
                                  tags='crosshair')
        box = canvas.bbox(item)
        if box:
            if box[0] < 6:
                canvas.move(item, 6 - box[0], 0)
            elif box[2] > width - 6:
                canvas.move(item, width - 6 - box[2], 0)
            box = canvas.bbox(item)
            rect = canvas.create_rectangle(
                box[0] - 4, box[1] - 2, box[2] + 4, box[3] + 2,
                fill=BG, outline=MUTED, tags='crosshair')
            canvas.tag_lower(rect, item)

    def draw_value_chart(self, portfolio=None):
        """Line chart of recorded portfolio value snapshots."""
        canvas = self.value_canvas
        canvas.delete('all')
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 50 or height < 50:
            return
        portfolio = portfolio or load_portfolio()
        history = portfolio.get('value_history', [])
        if len(history) < 2:
            canvas.create_text(
                width // 2, height // 2, fill=MUTED, justify='center',
                font=("Segoe UI", 11),
                text="Not enough value snapshots yet.\n"
                     "One is recorded every 5 minutes while the GUI runs, "
                     "and after each trade.")
            return
        values = [snap['value'] for snap in history]
        low, high = min(values), max(values)
        span = (high - low) or 1
        pad_x, pad_top, pad_bottom = 10, 22, 22
        plot_w = width - 2 * pad_x
        plot_h = height - pad_top - pad_bottom
        points = []
        for i, value in enumerate(values):
            x = pad_x + i * plot_w / (len(values) - 1)
            y = pad_top + (high - value) / span * plot_h
            points.extend([x, y])
        color = GREEN if values[-1] >= values[0] else RED
        area = points + [width - pad_x, height - pad_bottom,
                         pad_x, height - pad_bottom]
        canvas.create_polygon(area, fill="#2e2e4a", outline="")
        canvas.create_line(points, fill=color, width=2, smooth=True)
        change = values[-1] - values[0]
        percent = change / values[0] * 100 if values[0] else 0.0
        canvas.create_text(pad_x, 11, anchor='w', fill=FG,
                           font=("Segoe UI", 10, "bold"),
                           text=f"Portfolio value  ({len(values)} snapshots)")
        canvas.create_text(width - pad_x, 11, anchor='e', fill=color,
                           font=("Segoe UI", 10, "bold"),
                           text=f"{change:+,.2f} ({percent:+.2f}%)")
        canvas.create_text(pad_x, height - 11, anchor='w', fill=MUTED,
                           font=("Segoe UI", 9),
                           text=f"Low ${low:,.2f}   {history[0]['time']}")
        canvas.create_text(width - pad_x, height - 11, anchor='e', fill=FG,
                           font=("Segoe UI", 9),
                           text=f"Now ${values[-1]:,.2f}   "
                                f"High ${high:,.2f}")


    # ---------- AI Strategy Lab ----------

    def gui_run_lab(self):
        if (self.lab_running or self.strategy_running
                or self.strategy_backtesting):
            return
        coin = self.coin_var.get()
        goal = self.lab_goal_entry.get().strip() or \
            "Beat buy-and-hold with lower drawdown"
        label = self.lab_backend_var.get()
        backend = next(name for name, text
                       in ai_strategy.BACKEND_LABELS.items()
                       if text == label)
        rounds = int(self.lab_rounds_var.get())
        interval = self.lab_interval_var.get().lower()
        multi = self.lab_multi_var.get()
        coin_map = dict(self.coin_map)
        self.lab_running = True
        self.lab_result = None
        self.lab_lines = []
        self.lab_run_btn.config(state='disabled', text='Running...')
        self._update_strategy_buttons()
        self.lab_save_btn.config(state='disabled')
        self.lab_rank_spin.config(state='disabled')
        self.show_list(load_portfolio())
        self.set_status(f"Strategy Lab running for {coin} "
                        f"({interval}) via {label} "
                        f"— the window stays usable.")

        def work():
            try:
                candles = fetch_candles(
                    coin,
                    interval=ai_strategy.INTERVALS[interval]
                    ['kraken_minutes'],
                    coin_map=coin_map)
                result = ai_strategy.run_lab(
                    goal, coin, candles, backend=backend, rounds=rounds,
                    progress=lambda line: self.lab_queue.put(
                        ('line', line)),
                    interval=interval, validate_coins=multi,
                    coin_map=coin_map)
                self.lab_queue.put(('done', result))
            except (requests.exceptions.RequestException, KrakenError,
                    ai_strategy.LabError) as e:
                self.lab_queue.put(('error', str(e)))
            except Exception as e:  # never leave the button stuck
                self.lab_queue.put(('error', f"Unexpected error: {e}"))

        threading.Thread(target=work, daemon=True).start()
        self.root.after(200, self._drain_lab_queue)

    def _drain_lab_queue(self):
        try:
            while True:
                kind, payload = self.lab_queue.get_nowait()
                if kind == 'line':
                    self.lab_lines.append(payload)
                elif kind == 'done':
                    self.lab_result = payload
                    self.lab_lines.append('')
                    self.lab_lines.extend(
                        ai_strategy.format_lab_result(payload))
                    self.lab_running = False
                    self.lab_run_btn.config(state='normal',
                                            text='Run Lab')
                    self._update_strategy_buttons()
                    board = payload['leaderboard']
                    if board:
                        self.lab_rank_spin.config(
                            state='normal', to=len(board))
                        self.lab_rank_var.set('1')
                        self.lab_save_btn.config(state='normal')
                    self.set_status(
                        "Strategy Lab finished. Pick a rank and "
                        "save it, or run another round.", GREEN)
                elif kind == 'error':
                    self.lab_lines.append(f"Error: {payload}")
                    self.lab_running = False
                    self.lab_run_btn.config(state='normal',
                                            text='Run Lab')
                    self._update_strategy_buttons()
                    self.set_status(f"Strategy Lab error: {payload}", RED)
        except queue.Empty:
            pass
        if self.view == 'lab':
            self.show_list(load_portfolio())
        if self.lab_running:
            self.root.after(200, self._drain_lab_queue)

    def _lab_rank_changed(self):
        """Keep the save button labeled with the chosen rank."""
        rank = self.lab_rank_var.get().strip()
        self.lab_save_btn.config(
            text=f"Save #{rank or '?'}")

    def gui_save_rank_strategy(self):
        """Save the leaderboard strategy at the chosen rank.

        Stays enabled afterwards so another rank can be saved too
        (e.g. #1 and the best multi-coin generalizer at #5)."""
        if not self.lab_result or not self.lab_result['leaderboard']:
            return
        try:
            rank = int(self.lab_rank_var.get().strip())
        except ValueError:
            self.set_status(
                f"Rank '{self.lab_rank_var.get()}' is not a number "
                f"— pick a leaderboard rank to save.", RED)
            return
        try:
            entry = ai_strategy.leaderboard_entry(
                self.lab_result, rank)
        except ValueError as e:
            self.set_status(str(e), RED)
            return
        portfolio = load_portfolio()
        saved = self.load_saved(portfolio)
        record = ai_strategy.save_strategy(saved, entry)
        if not self.save_saved(saved):
            return
        self._refresh_saved_strategy_menu(portfolio)
        self.set_status(
            f"Saved strategy #{rank} '{record['name']}' — listed "
            f"at the bottom of the Lab tab. Pick another rank to "
            f"save more.", GREEN)
        self.show_list(portfolio)

    # ---------- run a saved strategy (approval-gated) ----------

    def _refresh_saved_strategy_menu(self, portfolio=None):
        """Sync the saved-strategy selector with strategies.json,
        keeping the current pick when it still exists."""
        if not hasattr(self, 'saved_strategy_menu'):
            return
        saved = self.load_saved(portfolio)
        labels = []
        for i, record in enumerate(saved, 1):
            coin = str(record.get('coin') or '?').upper()
            interval = record.get('interval') or 'hourly'
            labels.append(f"{i}. {record['name']} ({coin}, {interval})")
        if labels != self._saved_strategy_labels:
            current = self.saved_strategy_var.get()
            self._saved_strategy_labels = labels
            menu = self.saved_strategy_menu['menu']
            menu.delete(0, 'end')
            for label in labels or ['(no saved strategies)']:
                menu.add_command(
                    label=label,
                    command=lambda value=label:
                    self.saved_strategy_var.set(value))
            self.saved_strategy_var.set(
                current if current in labels
                else (labels[0] if labels
                      else '(no saved strategies)'))
        self._update_strategy_buttons()

    def _update_strategy_buttons(self):
        """Run strategy / Run Lab guard each other and double-clicks."""
        if not hasattr(self, 'strategy_run_btn'):
            return
        busy = (self.lab_running or self.strategy_running
                or self.strategy_backtesting)
        self.strategy_run_btn.config(
            state='disabled' if busy
            or not self._saved_strategy_labels else 'normal',
            text='Running...' if self.strategy_running
            else 'Run strategy')
        self.strategy_backtest_btn.config(
            state='disabled' if busy
            or not self._saved_strategy_labels else 'normal',
            text='Testing...' if self.strategy_backtesting
            else 'Backtest')
        if (self.strategy_running or self.strategy_backtesting) \
                and not self.lab_running:
            self.lab_run_btn.config(state='disabled')
        elif not self.lab_running:
            self.lab_run_btn.config(state='normal', text='Run Lab')

    def _show_lab_result(self, portfolio):
        """Show the Lab view scrolled to the strategy check, so the
        checklist reads from its first line (not the tail of the
        longest status line)."""
        self.show_list(portfolio)
        for i in range(len(self.lab_lines) - 1, -1, -1):
            if str(self.lab_lines[i]).startswith(
                    ("Checking '", "Backtesting '")):
                self.listbox.see(i)
                break
        self.listbox.xview_moveto(0)

    def gui_run_saved_strategy(self):
        """Check the selected saved strategy against live prices.

        Mirrors CLI `strategies run <number>`: candles + price are
        fetched in a background thread (window stays usable), the
        signal is read off the last closed candle, and any proposed
        paper trade needs approval in a dialog before it executes.
        Runs on the coin the strategy was saved from."""
        if (self.lab_running or self.strategy_running
                or self.strategy_backtesting):
            return
        portfolio = load_portfolio()
        saved = self.load_saved(portfolio)
        if not saved:
            self._refresh_saved_strategy_menu(portfolio)
            self.set_status(
                'No saved strategies yet — run the Lab and save a '
                'rank first, then Run strategy checks it live.', RED)
            return
        label = self.saved_strategy_var.get()
        try:
            index = int(str(label).split('.', 1)[0])
        except (ValueError, IndexError):
            index = 1
        try:
            record = ai_strategy.get_saved_strategy(saved, index)
        except ValueError as e:
            self.set_status(f'Error: {e}', RED)
            self._refresh_saved_strategy_menu(portfolio)
            return
        coin_map = get_coins(portfolio)
        coin = str(record.get('coin')
                   or default_coin(coin_map)).upper()
        if coin not in coin_map:
            self.set_status(
                f"Error: '{record['name']}' was saved for {coin}, "
                f"which is not in your coin list "
                f"({', '.join(coin_map)}).", RED)
            return
        try:
            interval = ai_strategy.normalize_interval(
                record.get('interval') or 'hourly')
        except ai_strategy.LabError as e:
            self.set_status(f'Error: {e}', RED)
            return
        self.strategy_running = True
        self._update_strategy_buttons()
        if self.lab_lines:
            self.lab_lines.append('')
        self.lab_lines.append(
            f"Checking '{record['name']}' on {coin} "
            f"({interval} candles)...")
        if self.view != 'lab':
            self.set_view('lab')
        self._show_lab_result(portfolio)
        self.set_status(
            f"Checking '{record['name']}' on {coin} — fetching "
            f'candles and price; nothing trades without approval.')
        name = record['name']

        def work():
            try:
                candles = fetch_candles(
                    coin,
                    interval=ai_strategy.INTERVALS[interval]
                    ['kraken_minutes'],
                    coin_map=coin_map)
                price = fetch_price(coin, coin_map)
                self.strategy_queue.put(
                    ('done', {'name': name, 'coin': coin,
                              'interval': interval,
                              'candles': candles, 'price': price}))
            except (requests.exceptions.RequestException, KrakenError,
                    ai_strategy.LabError) as e:
                self.strategy_queue.put(('error', str(e)))
            except Exception as e:  # never leave the button stuck
                self.strategy_queue.put(
                    ('error', f'Unexpected error: {e}'))

        threading.Thread(target=work, daemon=True).start()
        self.root.after(200, self._drain_strategy_queue)

    def gui_backtest_saved_strategy(self):
        """Replay the selected saved strategy over the full window.

        Mirrors CLI `strategies backtest <number>`: candles are
        fetched in a background thread, then the same backtester
        the Lab used replays the rule over every closed candle at
        its saved interval, on the coin it was saved from. Read-only
        — no paper trade is proposed or made."""
        if (self.lab_running or self.strategy_running
                or self.strategy_backtesting):
            return
        portfolio = load_portfolio()
        saved = self.load_saved(portfolio)
        if not saved:
            self._refresh_saved_strategy_menu(portfolio)
            self.set_status(
                'No saved strategies yet — run the Lab and save a '
                'rank first, then Backtest replays it.', RED)
            return
        label = self.saved_strategy_var.get()
        try:
            index = int(str(label).split('.', 1)[0])
        except (ValueError, IndexError):
            index = 1
        try:
            record = ai_strategy.get_saved_strategy(saved, index)
        except ValueError as e:
            self.set_status(f'Error: {e}', RED)
            self._refresh_saved_strategy_menu(portfolio)
            return
        coin_map = get_coins(portfolio)
        coin = str(record.get('coin')
                   or default_coin(coin_map)).upper()
        if coin not in coin_map:
            self.set_status(
                f"Error: '{record['name']}' was saved for {coin}, "
                f"which is not in your coin list "
                f"({', '.join(coin_map)}).", RED)
            return
        try:
            interval = ai_strategy.normalize_interval(
                record.get('interval') or 'hourly')
        except ai_strategy.LabError as e:
            self.set_status(f'Error: {e}', RED)
            return
        self.strategy_backtesting = True
        self._update_strategy_buttons()
        if self.lab_lines:
            self.lab_lines.append('')
        self.lab_lines.append(
            f"Backtesting '{record['name']}' on {coin} "
            f"({interval} candles)...")
        if self.view != 'lab':
            self.set_view('lab')
        self._show_lab_result(portfolio)
        self.set_status(
            f"Backtesting '{record['name']}' on {coin} — fetching "
            f'candles; read-only, nothing trades.')

        def work():
            try:
                candles = fetch_candles(
                    coin,
                    interval=ai_strategy.INTERVALS[interval]
                    ['kraken_minutes'],
                    coin_map=coin_map)
                result = ai_strategy.backtest_saved_strategy(
                    record, candles, coin=coin, now=time.time())
                self.strategy_queue.put(
                    ('backtest_done',
                     ai_strategy.format_saved_backtest(result)))
            except (requests.exceptions.RequestException, KrakenError,
                    ai_strategy.LabError, ValueError) as e:
                self.strategy_queue.put(('backtest_error', str(e)))
            except Exception as e:  # never leave the button stuck
                self.strategy_queue.put(
                    ('backtest_error', f'Unexpected error: {e}'))

        threading.Thread(target=work, daemon=True).start()
        self.root.after(200, self._drain_strategy_queue)

    def _drain_strategy_queue(self):
        try:
            kind, payload = self.strategy_queue.get_nowait()
        except queue.Empty:
            if self.strategy_running or self.strategy_backtesting:
                self.root.after(200, self._drain_strategy_queue)
            return
        self.strategy_running = False
        self.strategy_backtesting = False
        self._update_strategy_buttons()
        if kind in ('error', 'backtest_error'):
            self.lab_lines.append(f'Error: {payload}')
            what = ('Backtest' if kind == 'backtest_error'
                    else 'Strategy check')
            self.set_status(f'{what} error: {payload}', RED)
            self._show_lab_result(load_portfolio())
            return
        if kind == 'backtest_done':
            self.lab_lines.extend(payload)
            self.set_status('Backtest done — full-window replay '
                            'in the Lab tab.', GREEN)
            self._show_lab_result(load_portfolio())
            return
        self._finish_strategy_run(payload)

    def _strategy_signal_lines(self, record, run, coin, interval,
                               price, signal):
        """Checklist readout mirroring the CLI run command."""
        lines = [f"Strategy '{record['name']}' on {coin} "
                 f"({interval} candles)"]
        if record.get('description'):
            lines.append(f"  {record['description']}")
        if signal['signal_time'] is not None:
            when = datetime.fromtimestamp(
                signal['signal_time']).strftime('%Y-%m-%d %H:%M')
            lines.append(
                f"  Last closed candle: {when} "
                f"(close {format_price(signal['signal_close'])})")
        else:
            lines.append('  Last closed candle: none yet')
        lines.append(f'  Current price: {format_price(price)}')
        if (run.get('position_amount') or 0) > 0:
            lines.append(
                f"  Position: holding {run['position_amount']:.8f} "
                f"{coin} (entry {format_price(run['entry_price'])})")
        else:
            lines.append(
                '  Position: flat (no open strategy position)')
        lines.append(f"  Signal: {signal['action'].upper()} — "
                     f"{signal['reason']}")
        for label, conditions in (
                ('Entry (ALL must hold)', signal['entry_conditions']),
                ('Exit (ANY sells)', signal['exit_conditions'])):
            for condition in conditions:
                mark = '✓' if condition['met'] else '✗'
                lines.append(f"    {label}: {mark} "
                             f"{condition['description']}")
        return lines

    def _finish_strategy_run(self, payload):
        """Evaluate, propose, approve, execute — the CLI flow.

        Reloads the portfolio first so trades made while fetching
        are not overwritten; buy size uses the fresh available
        cash, exactly like the CLI."""
        coin, interval, price = (payload['coin'], payload['interval'],
                                 payload['price'])
        portfolio = load_portfolio()
        try:
            record = ai_strategy.get_saved_strategy(
                self.load_saved(portfolio), payload['name'])
        except ValueError as e:
            self.lab_lines.append(f'Error: {e}')
            self.set_status(f'Error: {e}', RED)
            self._show_lab_result(portfolio)
            return
        run = ai_strategy.activate_strategy(portfolio, record, coin,
                                            price)
        try:
            signal = ai_strategy.evaluate_strategy(
                record, run, payload['candles'], current_price=price,
                now=time.time())
        except ValueError as e:
            save_portfolio(portfolio)
            self.lab_lines.append(f'Error: {e}')
            self.set_status(f'Error: {e}', RED)
            self._show_lab_result(portfolio)
            return
        self.prices[coin] = price
        self.lab_lines.extend(self._strategy_signal_lines(
            record, run, coin, interval, price, signal))
        if signal['action'] == 'hold':
            save_portfolio(portfolio)
            self.lab_lines.append(
                '  No trade proposed. Run state saved; check again '
                'after the next candle closes.')
            self.lab_lines.append(
                '  ' + ai_strategy.strategy_status(
                    run, price)['summary'])
            self.set_status(
                f"'{record['name']}' on {coin}: HOLD — no trade "
                f'proposed.', GREEN)
            self.show_portfolio(portfolio)
            self._show_lab_result(portfolio)
            return
        strategy = record.get('strategy') or record
        if signal['action'] == 'buy':
            dollars = round(portfolio['cash']
                            * strategy.get('position_pct', 100)
                            / 100, 2)
            if dollars <= 0:
                save_portfolio(portfolio)
                self.lab_lines.append(
                    f'  Buy signal, but no available cash to spend '
                    f"(cash ${portfolio['cash']:,.2f}; cash reserved "
                    f'by limit orders does not count). '
                    f'No trade made.')
                self.set_status(
                    f"'{record['name']}': buy signal, but no "
                    f'available cash.', RED)
                self._show_lab_result(portfolio)
                return
            amount = (dollars - dollars * FEE_RATE) / price
            proposal = (
                f'BUY ${dollars:,.2f} of {coin} '
                f'(~{amount:.8f} {coin} after the 0.26% fee) at '
                f"{format_price(price)} — "
                f"{strategy.get('position_pct', 100):g}% of your "
                f"${portfolio['cash']:,.2f} available cash.")
        else:
            amount = run['position_amount']
            dollars = amount * price
            proposal = (
                f'SELL the strategy position of {amount:.8f} {coin} '
                f'(~${dollars:,.2f} before the 0.26% fee) at '
                f'{format_price(price)}. Coin you bought by hand '
                f'is not touched.')
        self.lab_lines.append(f'  Proposed paper trade: {proposal}')
        self._show_lab_result(portfolio)
        approved = messagebox.askyesno(
            'Approve strategy paper trade?',
            f"{record['name']} on {coin}: "
            f"{signal['action'].upper()}\n\n{signal['reason']}\n\n"
            f'Proposed paper trade: {proposal}\n\n'
            f'Approve this paper trade?',
            parent=self.root)
        if not approved:
            save_portfolio(portfolio)
            self.lab_lines.append(
                '  Not approved — no trade made. (A crossover '
                'signal fires only on the candle where the cross '
                'happens, so declining can mean missing that one '
                'signal.)')
            self.set_status(
                f"'{record['name']}' proposal declined — no trade "
                f'made.', MUTED)
            self._show_lab_result(portfolio)
            return
        try:
            trade = ai_strategy.execute_strategy_signal(
                portfolio, record, run, coin, signal, price)
        except ValueError as e:
            save_portfolio(portfolio)
            self.lab_lines.append(f'Error: {e}')
            self.set_status(f'Error: {e}', RED)
            self._show_lab_result(portfolio)
            return
        save_portfolio(portfolio)
        self.lab_lines.append(
            f"  Done: {trade['action'].upper()} "
            f"{trade['amount']:.8f} {coin} for "
            f"${trade['dollars']:,.2f} at "
            f"{format_price(trade['price'])} (fee "
            f"${trade['fee']:,.2f}), tagged [{trade['source']}] "
            f'in history.')
        self.lab_lines.append(
            '  ' + ai_strategy.strategy_status(run, price)['summary'])
        self.set_status(
            f"'{record['name']}': {trade['action'].upper()} "
            f"{trade['amount']:.8f} {coin} executed (paper).", GREEN)
        self.show_portfolio(portfolio)
        self._show_lab_result(portfolio)

    # ---------- live price stream ----------

    def start_stream(self):
        """Open Kraken's public WebSocket ticker stream in a thread.

        The thread only parses messages and drops them in a queue;
        drain_stream() applies them on the Tk thread, since Tkinter
        widgets must not be touched from other threads. If the
        websocket-client package is missing or the connection drops,
        the GUI simply keeps its 30-second REST polling, and the
        thread retries with backoff until the stream is back.
        """
        if websocket is None:
            self.live_label.config(text="○ polling (pip install "
                                        "websocket-client for live)")
            return
        threading.Thread(target=self._stream_loop, daemon=True).start()

    def _stream_loop(self):
        backoff = 2
        while True:
            symbols = sorted(ws_symbol(c) for c in self.coin_map)
            if not symbols:
                time.sleep(1)
                continue
            self.ws_symbols = set(symbols)

            def on_open(ws):
                ws.send(json.dumps({
                    "method": "subscribe",
                    "params": {"channel": "ticker", "symbol": symbols}}))
                self.ws_queue.put(('live', True))

            def on_message(_ws, message):
                updates = parse_ticker_message(message)
                if updates:
                    self.ws_queue.put(('ticks', updates))

            def on_close(_ws, *_args):
                self.ws_queue.put(('live', False))

            self.ws_app = websocket.WebSocketApp(
                WS_URL, on_open=on_open, on_message=on_message,
                on_close=on_close, on_error=lambda _ws, _e: None)
            try:
                self.ws_app.run_forever(ping_interval=20, ping_timeout=10)
            except Exception:
                pass
            self.ws_queue.put(('live', False))
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)

    def drain_stream(self):
        """Apply queued stream ticks: prices, orders/alerts, redraw."""
        updates = {}
        try:
            while True:
                kind, payload = self.ws_queue.get_nowait()
                if kind == 'live':
                    self.ws_live = payload
                    self.live_label.config(
                        text="● LIVE" if payload else "○ polling",
                        fg=GREEN if payload else MUTED)
                else:
                    updates.update(payload)
        except queue.Empty:
            pass
        if updates:
            for coin, tick in updates.items():
                if coin in self.coin_map:
                    self.tickers[coin] = tick
                    self.prices[coin] = tick['price']
                    # Stretch the current candle live in every cached
                    # interval: close follows the tick, wick extends.
                    for (cached_coin, _interval), candles in \
                            self.chart_cache.items():
                        if cached_coin == coin and candles:
                            last = candles[-1]
                            last['close'] = tick['price']
                            last['high'] = max(last['high'], tick['price'])
                            last['low'] = min(last['low'], tick['price'])
            portfolio = load_portfolio()
            peaks_before = trailing_order_state(portfolio)
            events = process_orders_and_alerts(portfolio, self.prices)
            if events:
                record_value_snapshot(portfolio, self.prices,
                                      min_interval_seconds=0)
                save_portfolio(portfolio)
            elif trailing_order_state(portfolio) != peaks_before:
                # Peak rose (or a deferred stop just reserved): persist
                # it now, since the next tick reloads from disk.
                save_portfolio(portfolio)
            self.show_portfolio(portfolio)
            self.draw_chart()
            if events:
                self.root.bell()
                self.set_status('  '.join(events), GREEN)
        self.root.after(STREAM_DRAIN_MS, self.drain_stream)

    def auto_refresh(self):
        self.refresh()
        self.root.after(REFRESH_MS, self.auto_refresh)

    def read_amount(self):
        text = self.amount_entry.get().strip()
        try:
            dollars = float(text)
        except ValueError:
            self.set_status(f"Error: '{text}' is not a number of dollars.", RED)
            return None
        if dollars <= 0:
            self.set_status("Error: amount must be more than $0.", RED)
            return None
        return dollars

    def read_target(self):
        text = self.target_entry.get().strip()
        try:
            target = float(text.rstrip('%'))
        except ValueError:
            self.set_status(f"Error: target '{text}' is not a number.", RED)
            return None
        if target <= 0:
            self.set_status("Error: target price must be more than $0.", RED)
            return None
        return target

    def buy(self):
        dollars = self.read_amount()
        if dollars is None:
            return
        coin = self.coin_var.get()
        portfolio = load_portfolio()
        if dollars > portfolio['cash']:
            self.set_status(f"Error: not enough cash. You have ${portfolio['cash']:,.2f}.", RED)
            return
        try:
            price = fetch_price(coin, get_coins(portfolio))
        except (requests.exceptions.RequestException, KrakenError) as e:
            self.set_status(f"Error fetching {coin} price: {e}", RED)
            return
        self.prices[coin] = price
        try:
            amount, fee = apply_buy(portfolio, coin, dollars, price)
        except ValueError as e:
            self.set_status(f"Error: {e}", RED)
            return
        record_value_snapshot(portfolio, self.prices, min_interval_seconds=0)
        save_portfolio(portfolio)
        self.show_portfolio(portfolio)
        self.set_status(f"Bought {amount:.8f} {coin} for ${dollars:,.2f} "
                        f"at {format_price(price)} (fee ${fee:,.2f}).", GREEN)

    def sell(self):
        dollars = self.read_amount()
        if dollars is None:
            return
        coin = self.coin_var.get()
        portfolio = load_portfolio()
        try:
            price = fetch_price(coin, get_coins(portfolio))
        except (requests.exceptions.RequestException, KrakenError) as e:
            self.set_status(f"Error fetching {coin} price: {e}", RED)
            return
        self.prices[coin] = price
        try:
            amount, fee = apply_sell(portfolio, coin, dollars, price)
        except ValueError as e:
            self.set_status(f"Error: {e}", RED)
            return
        record_value_snapshot(portfolio, self.prices, min_interval_seconds=0)
        save_portfolio(portfolio)
        self.show_portfolio(portfolio)
        self.set_status(f"Sold {amount:.8f} {coin} for ${dollars:,.2f} "
                        f"at {format_price(price)} (fee ${fee:,.2f}).", GREEN)

    def limit_order(self, kind):
        dollars = self.read_amount()
        target = self.read_target()
        if dollars is None or target is None:
            return
        coin = self.coin_var.get()
        portfolio = load_portfolio()
        try:
            order = place_limit_order(portfolio, kind, coin, dollars, target)
        except ValueError as e:
            self.set_status(f"Error: {e}", RED)
            return
        # Fill right away if the condition is already met.
        events = process_orders_and_alerts(portfolio, self.prices)
        save_portfolio(portfolio)
        self.view = 'orders'
        self.show_portfolio(portfolio)
        if events:
            self.root.bell()
            self.set_status('  '.join(events), GREEN)
        else:
            reserved = (f"${dollars:,.2f} cash reserved" if kind == 'buy'
                        else f"{order['reserved_amount']:.8f} {coin} reserved")
            self.set_status(f"Placed limit {kind} #{order['id']}: "
                            f"${dollars:,.2f} {coin} at {format_price(target)} "
                            f"({reserved}). Double-click it in Orders to cancel.",
                            GREEN)

    def price_alert(self, direction):
        target = self.read_target()
        if target is None:
            return
        coin = self.coin_var.get()
        portfolio = load_portfolio()
        try:
            alert = place_alert(portfolio, coin, direction, target)
        except ValueError as e:
            self.set_status(f"Error: {e}", RED)
            return
        events = process_orders_and_alerts(portfolio, self.prices)
        save_portfolio(portfolio)
        self.view = 'alerts'
        self.show_portfolio(portfolio)
        if events:
            self.root.bell()
            self.set_status('  '.join(events), GREEN)
        else:
            self.set_status(f"Alert #{alert['id']} set: {coin} {direction} "
                            f"{format_price(target)}. Double-click it in "
                            f"Alerts to delete.", GREEN)

    def protective_order(self, kind):
        dollars = self.read_amount()
        target = self.read_target()
        if dollars is None or target is None:
            return
        coin = self.coin_var.get()
        portfolio = load_portfolio()
        try:
            order = place_protective_order(
                portfolio, kind, coin, dollars, target,
                current_price=self.prices.get(coin))
        except ValueError as e:
            self.set_status(f"Error: {e}", RED)
            return
        # Fill right away if the condition is already met.
        events = process_orders_and_alerts(portfolio, self.prices)
        save_portfolio(portfolio)
        self.view = 'orders'
        self.show_portfolio(portfolio)
        if events:
            self.root.bell()
            self.set_status('  '.join(events), GREEN)
        else:
            label = {'stop_loss': 'stop-loss',
                     'take_profit': 'take-profit',
                     'trailing_stop': 'trailing stop'}[kind]
            self.set_status(
                f"Placed {label} #{order['id']}: ${dollars:,.2f} {coin} "
                f"({order['reserved_amount']:.8f} {coin} reserved). "
                f"Double-click it in Orders to cancel.", GREEN)

    # ---------- coin management ----------

    def rebuild_coin_menu(self):
        """Refresh the coin dropdown after the coin list changes."""
        self.coin_map = get_coins(load_portfolio())
        menu = self.coin_menu['menu']
        menu.delete(0, 'end')
        for coin in self.coin_map:
            menu.add_command(label=coin,
                             command=lambda c=coin: self.select_coin(c))
        if self.coin_var.get() not in self.coin_map:
            self.coin_var.set(default_coin(self.coin_map))

    def select_coin(self, coin):
        self.coin_var.set(coin)
        self.show_selected_price()
        self.draw_chart()

    def draw_donut(self):
        portfolio = self._donut_portfolio or load_portfolio()
        slices = allocation(portfolio, self.prices)
        canvas = self.donut
        canvas.delete('all')
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 60 or height < 60 or not slices:
            self.donut_legend.config(text="")
            return
        radius = min(width, height) / 2 - 14
        cx, cy = width / 2, height / 2
        start = 90.0
        legend = []
        for i, (label, value, percent) in enumerate(slices):
            color = DONUT_COLORS[i % len(DONUT_COLORS)]
            extent = -percent * 3.6
            if percent >= 99.95:
                canvas.create_oval(cx - radius, cy - radius, cx + radius,
                                   cy + radius, fill=color, outline=PANEL)
            else:
                canvas.create_arc(cx - radius, cy - radius, cx + radius,
                                  cy + radius, start=start, extent=extent,
                                  fill=color, outline=PANEL, width=2)
            start += extent
            legend.append(f"{label:5}{percent:5.1f}% ${value:,.0f}")
        inner = radius * 0.58
        canvas.create_oval(cx - inner, cy - inner, cx + inner, cy + inner,
                           fill=PANEL, outline=PANEL)
        total = sum(value for _l, value, _p in slices)
        canvas.create_text(cx, cy, text=f"${total:,.0f}", fill=FG,
                           font=("Segoe UI", 13, "bold"))
        self.donut_legend.config(text="\n".join(legend))

    def gui_export(self):
        portfolio = load_portfolio()
        try:
            history_rows = export_history_csv(portfolio)
            report_rows = export_report_csv(portfolio, self.prices)
            export_xlsx(portfolio, self.prices)
        except OSError as e:
            self.set_status(f"Export failed: {e}", RED)
            return
        self.set_status(f"Exported history.csv ({history_rows} trades), "
                        f"report.csv ({report_rows} coins), and "
                        f"portfolio.xlsx next to the program files.", GREEN)

    def gui_reset(self):
        if not messagebox.askyesno(
                "Reset portfolio",
                f"Start over with ${STARTING_CASH:,} cash?\n\n"
                "Holdings, history, limit orders, alerts, and live "
                "strategy runs are erased. Your coin list and saved "
                "strategies (strategies.json) are kept."):
            return
        portfolio = reset_portfolio(load_portfolio())
        save_portfolio(portfolio)
        self.backtest_lines = []
        self.lab_lines = []
        self.lab_result = None
        self._refresh_saved_strategy_menu(portfolio)
        self.refresh()
        self.set_status(f"Portfolio reset to ${STARTING_CASH:,.2f}. "
                        f"Coin list kept.", GREEN)

    def gui_backtest(self):
        coin = self.coin_var.get()
        try:
            fast = int(self.bt_fast_entry.get())
            slow = int(self.bt_slow_entry.get())
        except ValueError:
            self.set_status("Fast/slow must be whole hours.", RED)
            return
        try:
            closes = fetch_ohlc(coin, coin_map=self.coin_map)
            result = backtest_sma(closes, fast=fast, slow=slow)
        except (requests.exceptions.RequestException, KrakenError,
                ValueError) as e:
            self.set_status(f"Backtest failed: {e}", RED)
            return
        self.backtest_lines = format_backtest(coin, result)
        self.show_list(load_portfolio())
        self.set_status(f"Backtest done: {coin} {fast}h/{slow}h "
                        f"{result['return_pct']:+.2f}% vs buy & hold "
                        f"{result['buy_hold_pct']:+.2f}%.", GREEN)

    def gui_backtest_rsi(self):
        coin = self.coin_var.get()
        try:
            closes = fetch_ohlc(coin, coin_map=self.coin_map)
            result = backtest_rsi(closes)
        except (requests.exceptions.RequestException, KrakenError,
                ValueError) as e:
            self.set_status(f"Backtest failed: {e}", RED)
            return
        self.backtest_lines = format_backtest(coin, result)
        self.show_list(load_portfolio())
        self.set_status(f"RSI backtest done: {coin} "
                        f"{result['return_pct']:+.2f}% vs buy & hold "
                        f"{result['buy_hold_pct']:+.2f}%.", GREEN)

    def gui_backtest_sweep(self):
        coin = self.coin_var.get()
        try:
            closes = fetch_ohlc(coin, coin_map=self.coin_map)
            results = sweep_sma(closes)
        except (requests.exceptions.RequestException, KrakenError,
                ValueError) as e:
            self.set_status(f"Sweep failed: {e}", RED)
            return
        self.backtest_lines = format_sweep(coin, results)
        self.show_list(load_portfolio())
        if results:
            fast, slow, return_pct, _trades = results[0]
            self.set_status(f"Sweep done: best {coin} combo {fast}h/{slow}h "
                            f"at {return_pct:+.2f}%.", GREEN)

    def on_list_select(self, _event):
        """Clicking a coin in the Coins view fills the management form."""
        if self.view != 'coins':
            return
        selection = self.listbox.curselection()
        if len(selection) != 1:
            return
        index = selection[0]
        if index >= len(self.list_items) or not self.list_items[index]:
            return
        kind, symbol = self.list_items[index]
        if kind != 'coin':
            return
        coin_map = get_coins(load_portfolio())
        if symbol in coin_map:
            self.coin_symbol_entry.delete(0, tk.END)
            self.coin_symbol_entry.insert(0, symbol)
            self.coin_pair_entry.delete(0, tk.END)
            self.coin_pair_entry.insert(0, coin_map[symbol][0])

    def _coin_form_symbol(self):
        return self.coin_symbol_entry.get().strip().upper()

    def _after_coin_change(self, message):
        self.rebuild_coin_menu()
        self.refresh()
        self.set_view('coins')
        self.set_status(message, GREEN)

    def gui_add_coin(self):
        symbol = self._coin_form_symbol()
        pair = self.coin_pair_entry.get().strip().upper() or f'{symbol}USD'
        portfolio = load_portfolio()
        if symbol in get_coins(portfolio):
            self.set_status(f"{symbol} is already in your list. "
                            f"Use Update to change its pair.", RED)
            return
        try:
            key, price = resolve_coin_pair(pair)
            symbol, pair, key = add_coin(portfolio, symbol, pair, key)
        except (requests.exceptions.RequestException, KrakenError,
                ValueError) as e:
            self.set_status(f"Could not add {symbol} ({pair}): {e}", RED)
            return
        save_portfolio(portfolio)
        self._after_coin_change(
            f"Added {format_coin(symbol, pair, key)} — "
            f"live price {format_price(price)}.")

    def gui_update_coin(self):
        symbol = self._coin_form_symbol()
        pair = self.coin_pair_entry.get().strip().upper()
        if not pair:
            self.set_status("Enter the new Kraken pair first.", RED)
            return
        portfolio = load_portfolio()
        try:
            key, price = resolve_coin_pair(pair)
            symbol, pair, key = update_coin(portfolio, symbol, pair, key)
        except (requests.exceptions.RequestException, KrakenError,
                ValueError) as e:
            self.set_status(f"Could not update {symbol}: {e}", RED)
            return
        save_portfolio(portfolio)
        self._after_coin_change(
            f"Updated {format_coin(symbol, pair, key)} — "
            f"live price {format_price(price)}.")

    def gui_remove_coin(self):
        symbol = self._coin_form_symbol()
        portfolio = load_portfolio()
        try:
            symbol, _pair, _key = remove_coin(portfolio, symbol)
        except ValueError as e:
            self.set_status(str(e), RED)
            return
        save_portfolio(portfolio)
        self._after_coin_change(
            f"Removed {symbol}. Past trades stay in history.")

    def gui_reset_coins(self):
        portfolio = load_portfolio()
        try:
            coin_map = reset_coins(portfolio)
        except ValueError as e:
            self.set_status(str(e), RED)
            return
        save_portfolio(portfolio)
        self._after_coin_change(
            f"Coin list reset to the {len(coin_map)} defaults.")

if __name__ == '__main__':
    root = tk.Tk()
    app = PaperTradeApp(root)
    root.mainloop()
