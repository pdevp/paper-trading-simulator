"""CustomTkinter GUI for the paper-trading simulator.

The GUI:
does -- live WebSocket price stream, limit/protective orders, price
alerts, coin management, backtesting, portfolio value history, and
the AI Strategy Lab -- with modern rounded CustomTkinter widgets and
native selectable/copyable text in every tab. Shares
portfolio.json and core logic (paper_trade.py / ai_strategy.py)
with the CLI. Trades made here are real paper trades.

Install and run (from the repo folder):
    pip install -r requirements.txt
    python paper_trade_ctk.py

Optional: set PAPER_TRADE_PORTFOLIO to use a different portfolio
file (saved strategies then live in strategies.json beside it, or
set PAPER_TRADE_STRATEGIES to point elsewhere)
file (handy for trying it on a copy first).
"""

import math
import os
from datetime import datetime
import queue
import sys
import threading
import json
import time
import tkinter as tk
from tkinter import messagebox

try:
    import customtkinter as ctk
except ImportError:
    print("CustomTkinter is not installed. Install the GUI "
          "dependencies with:\n"
          "    pip install -r requirements.txt\n"
          "or just:  pip install customtkinter\n"
          "then run:  python paper_trade_ctk.py\n"
          "(Install it with: pip install customtkinter)")
    sys.exit(1)

import requests

try:
    import websocket  # websocket-client, for the live price stream
except ImportError:
    websocket = None

import ai_strategy
from paper_trade import (CHART_RANGES, FEE_RATE, KrakenError,
                         STARTING_CASH, WS_URL,
                         add_coin, allocation, apply_buy, apply_sell,
                         avg_cost, backtest_rsi, backtest_sma,
                         build_report, cancel_order, coin_stats,
                         default_coin, delete_alert, ema_series,
                         export_history_csv, export_report_csv,
                         export_xlsx, fetch_candles, fetch_ohlc,
                         fetch_price, fetch_tickers, format_alert,
                         format_backtest, format_coin, format_order,
                         format_price, format_sweep, get_coins,
                         load_portfolio, load_strategies, parse_ticker_message,
                         place_alert,
                         place_limit_order, place_protective_order,
                         process_orders_and_alerts,
                         record_value_snapshot, remove_coin,
                         reserved_amount, reserved_cash, reset_coins,
                         reset_portfolio, resolve_coin_pair,
                         save_portfolio, save_strategies, sma_series, sweep_sma,
                         trailing_order_state, update_coin, ws_symbol)

PORTFOLIO_PATH = os.environ.get('PAPER_TRADE_PORTFOLIO', 'portfolio.json')

# Dark theme palette (from the CustomTkinter prototype)
CARD = '#1f232c'
CARD_BORDER = '#2c313d'
PANEL = '#282840'
FG = '#e6e6f0'
MUTED = '#9aa3b2'
GREEN = '#4ade80'
RED = '#f87171'
GREEN_BTN = '#2ea043'
RED_BTN = '#d64545'
ACCENT = '#7c6ff0'
ACCENT_HOVER = '#6a5fe0'
BTN = '#2c313d'
BTN_HOVER = '#39404f'
SMA_COLOR = '#fbbf24'   # amber
EMA_COLOR = '#38bdf8'   # sky
COST_COLOR = '#f472b6'  # pink, average-cost line
VOL_UP = '#2f7d4f'      # muted green volume bars
VOL_DOWN = '#8a3a3a'    # muted red volume bars
BAR_COLORS = ['#7c6ff0', '#4ade80', '#fbbf24', '#38bdf8', '#f87171',
              '#a78bfa', '#34d399', '#fb923c', '#94a3b8', '#f472b6']
MONO = ('Consolas', 11)

# Spacing scale: one rhythm everywhere instead of ad-hoc insets.
PAGE_PAD = 16    # window edge to cards / status bar
CARD_PAD = 16    # card edge to its content
GAP = 12         # between cards and major rows
GAP_SM = 8       # between neighbouring controls
CONTROL_H = 30   # uniform button / entry / menu height

REFRESH_MS = 30_000      # REST refresh / polling fallback every 30s
STREAM_DRAIN_MS = 250    # apply streamed ticks 4x/second

TAB_NAMES = {'history': 'History', 'report': 'Report',
             'orders': 'Orders', 'alerts': 'Alerts', 'coins': 'Coins',
             'backtest': 'Backtest', 'value': 'Value', 'lab': 'Lab',
             'builder': 'Strategy Builder'}


def badge_names(portfolio, lab_running=False):
    """Pure: tab display names with counts (headless-testable)."""
    names = dict(TAB_NAMES)
    orders = len([o for o in portfolio.get('orders', [])
                  if o.get('status') == 'pending'])
    alerts = len([a for a in portfolio.get('alerts', [])
                  if a.get('status') == 'active'])
    if orders:
        names['orders'] = f'Orders ({orders})'
    if alerts:
        names['alerts'] = f'Alerts ({alerts})'
    if lab_running:
        names['lab'] = 'Lab \u25cf'
    return names


def trade_preview(dollars, coin, price, cash, held_value,
                  side='buy'):
    """Pure: (text, ok) side-aware preview."""
    if not math.isfinite(dollars) or dollars <= 0:
        return 'Amount must be more than $0.', False
    if side == 'sell':
        if dollars > held_value:
            return (f'Exceeds available holdings '
                    f'(${held_value:,.2f}).'), False
        if not price:
            return f"Fee \u2248 ${dollars * FEE_RATE:,.2f}", True
        return (f'Sell {dollars/price:.8f} {coin} \u2192 '
                f'${dollars*(1-FEE_RATE):,.2f} after fee'), True
    if dollars > cash:
        return f'Exceeds cash (${cash:,.2f} available).', False
    if not price:
        return f"Fee \u2248 ${dollars * FEE_RATE:,.2f}", True
    return (f'Buy \u2248 {dollars*(1-FEE_RATE)/price:.8f} {coin} '
            f'\u00b7 fee \u2248 ${dollars*FEE_RATE:,.2f}'), True


class PaperTradeCTkApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode('dark')
        ctk.set_default_color_theme('blue')
        self.title('Paper Trading Simulator')
        self.geometry('1260x880')
        # Below this the trade panel + allocation + Lab controls
        # cannot all stay visible, so it is the honest minimum.
        self.minsize(1120, 800)

        self.prices = {}
        self.tickers = {}
        self.chart_range = '7D'       # label into CHART_RANGES
        self.chart_style = 'candles'  # 'candles' or 'line'
        self.show_sma = True
        self.show_ema = True
        self.show_volume = True
        self.chart_cache = {}
        self._chart_view = None  # geometry of last draw, for crosshair
        self.view = 'history'
        self.backtest_lines = []
        self.lab_lines = []
        self.lab_result = None
        self.lab_queue = queue.Queue()
        self.lab_running = False
        self._refreshing = False
        self._refresh_pending = False
        self._refresh_poller = False
        self.strategy_queue = queue.Queue()
        self.strategy_running = False
        self.strategy_backtesting = False
        self._saved_strategy_labels = []
        self.list_items = {}     # view -> [(kind, id) or None per line]
        self.coin_map = {}
        self.ws_queue = queue.Queue()  # ticks from the stream thread
        self.ui_queue = queue.Queue()  # callbacks from workers
        self.ws_app = None
        self.ws_live = False
        self.ws_symbols = set()
        self._busy = False       # double-submit guard for actions
        self._text_cache = {}    # view -> last text shown in its box
        self._holding_rows = {}   # coin -> (row frame, [labels])
        self._holdings_order = None
        self._holdings_overflow = None  # '+N more' row frame
        self._alloc_sig = None
        self._donut_portfolio = None

        self._build_layout()
        self.refresh_now()
        self.after(REFRESH_MS, self.auto_refresh)
        self.start_stream()
        self.after(STREAM_DRAIN_MS, self.drain_stream)

    # ---------- portfolio file (env-overridable) ----------

    def load(self):
        return load_portfolio(PORTFOLIO_PATH)

    def save(self, portfolio):
        save_portfolio(portfolio, PORTFOLIO_PATH)

    def load_saved(self, portfolio=None):
        """Saved strategy definitions from strategies.json (beside
        the portfolio file, or $PAPER_TRADE_STRATEGIES). A corrupt
        file with no readable backup shows in the status bar and
        blocks saving, so it is never silently overwritten."""
        try:
            saved = load_strategies(
                portfolio if portfolio is not None else self.load(),
                portfolio_path=PORTFOLIO_PATH)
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
        save_strategies(saved, portfolio_path=PORTFOLIO_PATH)
        return True

    # ---------- layout helpers ----------

    def _card(self, parent, **kwargs):
        return ctk.CTkFrame(parent, fg_color=CARD, corner_radius=12,
                            border_width=1, border_color=CARD_BORDER,
                            **kwargs)

    def _label(self, parent, text, size=12, bold=False, color=None,
               **kwargs):
        return ctk.CTkLabel(
            parent, text=text,
            font=ctk.CTkFont(size=size,
                             weight='bold' if bold else 'normal'),
            text_color=color or FG, **kwargs)

    def _button(self, parent, text, command, accent=False, color=None,
                width=None, size=12):
        return ctk.CTkButton(
            parent, text=text, command=command, width=width or 0,
            font=ctk.CTkFont(size=size, weight='bold'),
            height=CONTROL_H, corner_radius=8,
            fg_color=color or (ACCENT if accent else BTN),
            hover_color=ACCENT_HOVER if accent else BTN_HOVER)

    def _entry(self, parent, width=120, placeholder=None):
        return ctk.CTkEntry(parent, width=width, height=CONTROL_H,
                            corner_radius=8, fg_color=PANEL,
                            border_color=CARD_BORDER,
                            placeholder_text=placeholder)


    def _tooltip(self, widget, text):
        """Hover hint: small popup after a short delay."""
        state = {'after': None, 'tip': None}

        def show():
            if state['tip'] is not None:
                return
            tip = tk.Toplevel(widget)
            tip.wm_overrideredirect(True)
            tip.wm_geometry(
                f"+{widget.winfo_rootx() + 8}"
                f"+{widget.winfo_rooty() + widget.winfo_height() + 6}")
            tk.Label(tip, text=text, justify='left', wraplength=280,
                     bg='#262b36', fg=FG, relief='solid',
                     borderwidth=1, font=('Segoe UI', 9),
                     padx=8, pady=5).pack()
            state['tip'] = tip

        def enter(_event):
            state['after'] = widget.after(450, show)

        def leave(_event):
            if state['after'] is not None:
                widget.after_cancel(state['after'])
                state['after'] = None
            if state['tip'] is not None:
                state['tip'].destroy()
                state['tip'] = None

        widget.bind('<Enter>', enter, add='+')
        widget.bind('<Leave>', leave, add='+')
        widget.bind('<ButtonPress>', leave, add='+')

    def _menu(self, parent, values, command=None, width=110):
        return ctk.CTkOptionMenu(
            parent, values=list(values), command=command, width=width,
            height=CONTROL_H, corner_radius=8, fg_color=BTN,
            button_color=BTN, button_hover_color=BTN_HOVER,
            dropdown_fg_color=CARD, font=ctk.CTkFont(size=12))

    def _textbox(self, parent, view):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        box = ctk.CTkTextbox(parent, font=MONO, wrap='none',
                             fg_color='#191d25', corner_radius=8,
                             border_spacing=8, text_color=FG)
        box.grid(row=0, column=0, sticky='nsew', padx=GAP,
                 pady=(GAP_SM, GAP))
        self._bind_copy(box)
        return box

    def _bind_copy(self, box):
        """Explicit Ctrl+A / Ctrl+C: selection if any, else all."""
        def copy_selection(_event=None):
            try:
                text = box.get('sel.first', 'sel.last')
                what = 'selected lines'
            except tk.TclError:
                text = box.get('1.0', 'end-1c')
                what = 'all lines; none were selected'
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            count = text.count('\n') + 1 if text else 0
            self.set_status(f'Copied {count} '
                            f'{"line" if count == 1 else "lines"} '
                            f'to clipboard ({what}).', GREEN)
            return 'break'

        def select_all(_event=None):
            box.tag_add('sel', '1.0', 'end-1c')
            box.mark_set('insert', '1.0')
            return 'break'

        for seq in ('<Control-c>', '<Control-C>'):
            box.bind(seq, copy_selection)
        for seq in ('<Control-a>', '<Control-A>'):
            box.bind(seq, select_all)

    def _set_text(self, view, lines, items=None, scroll_bottom=False):
        """Show lines in a tab's textbox.

        Unchanged text is left alone, so live ticks never clobber
        the user's selection or scroll position; changed text keeps
        the scroll fraction (and selection offsets) where possible.
        """
        box = self.boxes[view]
        text = '\n'.join(str(line) for line in lines)
        if items is not None:
            self.list_items[view] = items
        if self._text_cache.get(view) == text:
            return
        self._text_cache[view] = text
        y_first = box.yview()[0]
        x_first = box.xview()[0]
        try:
            sel = (box.index('sel.first'), box.index('sel.last'))
        except tk.TclError:
            sel = None
        box.delete('1.0', 'end')
        box.insert('1.0', text)
        if sel:
            try:
                box.tag_add('sel', sel[0], sel[1])
            except tk.TclError:
                pass
        if scroll_bottom:
            box.see('end')
        else:
            box.yview_moveto(y_first)
            box.xview_moveto(x_first)

    # ---------- layout ----------

    def _build_layout(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self._build_header()
        body = ctk.CTkFrame(self, fg_color='transparent')
        body.grid(row=1, column=0, sticky='nsew', padx=PAGE_PAD)
        body.grid_columnconfigure(0, weight=5)
        body.grid_columnconfigure(1, weight=7)
        body.grid_rowconfigure(0, weight=1)
        self._build_left(body)
        self._build_right(body)
        # Status bar: message left, live/polling indicator right.
        status_frame = ctk.CTkFrame(self, fg_color='transparent')
        status_frame.grid(row=2, column=0, sticky='ew', padx=PAGE_PAD,
                          pady=(GAP_SM, PAGE_PAD - 4))
        self.status_label = self._label(status_frame, '', color=MUTED)
        self.status_label.pack(side='left', fill='x', expand=True)
        self.live_label = self._label(status_frame, '○ polling',
                                      bold=True, color=MUTED)
        self.live_label.pack(side='right')
        self.toast_label = ctk.CTkLabel(
            self, text='', fg_color=CARD, corner_radius=8,
            font=ctk.CTkFont(size=12, weight='bold'),
            padx=12, pady=8, wraplength=420)
        self.toast_label.bind(
            '<Button-1>', lambda _e: self.toast_label.place_forget())
        self._last_update = None
        self.after(1000, self._tick_live_age)
        self.bind_all('<Control-r>', lambda _e: self.refresh_now())
        self.bind_all('<Control-f>',
                      lambda _e: self.amount_entry.focus_set())
        self.protocol('WM_DELETE_WINDOW', self._on_close)
        self.after(300, self._restore_gui_state)

    def _build_header(self):
        header = self._card(self)
        header.grid(row=0, column=0, sticky='ew', padx=PAGE_PAD,
                    pady=(GAP, GAP))
        left = ctk.CTkFrame(header, fg_color='transparent')
        left.pack(side='left', padx=CARD_PAD, pady=10)
        self._label(left, 'Portfolio value', size=11,
                    color=MUTED).pack(anchor='w')
        value_row = ctk.CTkFrame(left, fg_color='transparent')
        value_row.pack(anchor='w')
        self.total_label = self._label(value_row, '$-', size=26,
                                       bold=True)
        self.total_label.pack(side='left')
        self.pl_label = self._label(value_row, '', size=13, color=MUTED)
        self.pl_label.pack(side='left', padx=(GAP, 0), pady=(8, 0))
        right = ctk.CTkFrame(header, fg_color='transparent')
        right.pack(side='right', padx=CARD_PAD, pady=10)
        self.cash_label = self._label(right, '', size=12, color=MUTED)
        self.cash_label.pack(anchor='e')
        actions = ctk.CTkFrame(right, fg_color='transparent')
        actions.pack(anchor='e', pady=(GAP_SM, 0))
        self._button(actions, 'Refresh now', self.refresh_now).pack(
            side='left', padx=(0, GAP_SM))
        self._button(actions, 'Export', self.gui_export).pack(
            side='left', padx=(0, GAP_SM))
        self._button(actions, 'Reset', self.gui_reset,
                     color='#5a2d2d').pack(side='left', padx=(0, GAP_SM))
        self._button(actions, 'Manage coins',
                     lambda: self.set_view('coins'),
                     accent=True).pack(side='left')

    def _build_left(self, body):
        left = ctk.CTkFrame(body, fg_color='transparent')
        self._left = left
        left.grid(row=0, column=0, sticky='nsew', padx=(0, GAP))
        left.grid_columnconfigure(0, weight=1)
        # Holdings yields spare height to Allocation (whose bars
        # must all stay visible); overflow rows fold into a
        # '+N more' line instead of scrolling.
        left.grid_rowconfigure(0, weight=1, minsize=160)
        left.grid_rowconfigure(2, weight=3, minsize=184)

        # Holdings: header + clickable rows (click selects the coin).
        holdings_card = self._card(left)
        holdings_card.grid(row=0, column=0, sticky='nsew')
        self._label(holdings_card, 'Holdings', size=15,
                    bold=True).pack(anchor='w', padx=CARD_PAD,
                                    pady=(10, 6))
        head = ctk.CTkFrame(holdings_card, fg_color='transparent')
        head.pack(fill='x', padx=CARD_PAD, pady=(0, 4))
        self._holdings_cols(head, ['Coin', 'Amount', 'Price', '24h',
                                   'Value', 'P/L'], header=True)
        # Plain frame, not CTkScrollableFrame: rows hosted in the
        # scrollable frame's canvas failed to paint on Windows
        # (empty Holdings card, headers only), and rebuilding them
        # on every price tick churned the canvas. Rows now live in
        # a normal frame and update in place; if more coins are
        # held than fit, the extras fold into a '+N more' line
        # (the Report tab always lists every coin).
        self.holdings_frame = ctk.CTkFrame(
            holdings_card, fg_color='transparent')
        self.holdings_frame.pack(fill='both', expand=True,
                                 padx=CARD_PAD, pady=(0, GAP))
        self.holdings_frame.grid_columnconfigure(0, weight=1)
        self.holdings_frame.bind(
            '<Configure>',
            lambda _e: self._fit_holdings_rows())

        # Trade panel: market buy/sell, limit orders, alerts,
        # protective orders -- amount + target boxes shared.
        trade_card = self._card(left)
        trade_card.grid(row=1, column=0, sticky='ew', pady=GAP)
        inner = ctk.CTkFrame(trade_card, fg_color='transparent')
        inner.pack(fill='x', padx=CARD_PAD, pady=GAP)
        inner.grid_columnconfigure(1, weight=1)
        self.coin_map = get_coins(self.load())
        self.coin_var = tk.StringVar(value=default_coin(self.coin_map))
        self.coin_menu = self._menu(inner, list(self.coin_map),
                                    command=self.select_coin, width=100)
        self.coin_menu.set(self.coin_var.get())
        self.coin_menu.grid(row=0, column=0, sticky='w')
        self.price_label = self._label(inner, '-', size=15, bold=True,
                                       anchor='e')
        self.price_label.grid(row=0, column=1, sticky='e')
        amount_row = ctk.CTkFrame(inner, fg_color='transparent')
        amount_row.grid(row=1, column=0, columnspan=2, sticky='ew',
                        pady=(GAP, 0))
        self._label(amount_row, '$', size=13).pack(side='left',
                                                   padx=(0, 4))
        self.amount_entry = self._entry(amount_row, width=100,
                                        placeholder='Amount')
        self.amount_entry.pack(side='left', padx=(0, GAP))
        self._label(amount_row, 'Quick:', color=MUTED).pack(
            side='left', padx=(0, GAP_SM))
        for i, dollars in enumerate((25, 100, 500, 1000)):
            self._button(amount_row, f'${dollars}',
                         lambda d=dollars: self.set_amount(d),
                         width=46).pack(side='left',
                                        padx=(0, GAP_SM))
        self._button(amount_row, 'Max', self._set_amount_max,
                     width=46).pack(side='left')
        action_row = ctk.CTkFrame(inner, fg_color='transparent')
        action_row.grid(row=2, column=0, columnspan=2, sticky='ew',
                        pady=(GAP, 0))
        action_row.grid_columnconfigure(0, weight=1)
        action_row.grid_columnconfigure(1, weight=1)
        self.buy_btn = ctk.CTkButton(
            action_row, text='Buy', command=self.buy, height=36,
            corner_radius=8,
            font=ctk.CTkFont(size=14, weight='bold'),
            fg_color=GREEN_BTN, hover_color='#26803a')
        self.buy_btn.grid(row=0, column=0, sticky='ew', padx=(0, 4))
        self.sell_btn = ctk.CTkButton(
            action_row, text='Sell', command=self.sell, height=36,
            corner_radius=8,
            font=ctk.CTkFont(size=14, weight='bold'),
            fg_color=RED_BTN, hover_color='#b53a3a')
        self.sell_btn.grid(row=0, column=1, sticky='ew', padx=(4, 0))
        self.trade_preview_label = self._label(
            inner, '', size=11, color=MUTED)
        self.trade_preview_label.grid(row=7, column=0, columnspan=2,
                                      sticky='w', pady=(6, 0))
        self.amount_entry.bind('<KeyRelease>',
                               lambda _e: self._update_trade_preview())
        self.amount_entry.bind('<FocusIn>',
                               lambda _e: self.amount_entry.select_range(0, 'end'))
        # Order-type selector replaces seven equal-weight buttons:
        # one contextual target field whose label says what it
        # means (price vs % drop), one submit button.
        self._label(inner, 'Orders & alerts', size=11, bold=True,
                    color=MUTED).grid(row=3, column=0, columnspan=2,
                                      sticky='w', pady=(GAP, 6))
        self.order_type = ctk.CTkSegmentedButton(
            inner,
            values=['Limit Buy', 'Limit Sell', 'Stop',
                    'Take', 'Trail %', 'Alert ▲',
                    'Alert ▼'],
            command=self._order_type_changed,
            font=ctk.CTkFont(size=11), height=28,
            selected_color=ACCENT, selected_hover_color=ACCENT_HOVER)
        self.order_type.set('Limit Buy')
        self.order_type.grid(row=4, column=0, columnspan=2,
                             sticky='ew')
        target_row = ctk.CTkFrame(inner, fg_color='transparent')
        target_row.grid(row=5, column=0, columnspan=2, sticky='ew',
                        pady=(GAP_SM, 0))
        self.target_label = self._label(target_row, 'Target price $')
        self.target_label.pack(side='left', padx=(0, GAP_SM))
        self.target_entry = self._entry(target_row, width=120,
                                        placeholder='Price')
        self.target_entry.pack(side='left', padx=(0, GAP_SM))
        self.target_entry.bind('<Return>',
                               lambda _e: self._validate_target()
                               and self._submit_order())
        self.order_submit_btn = self._button(
            target_row, 'Place Limit Buy', self._submit_order,
            accent=True, width=150)
        self.order_submit_btn.pack(side='left')
        self.trade_hint_label = self._label(
            inner, '', size=10, color=MUTED)
        self.trade_hint_label.grid(row=6, column=0, columnspan=2,
                                   sticky='w', pady=(4, 0))
        self.target_entry.bind(
            '<KeyRelease>', lambda _e: self._validate_target())
        self._order_type_changed('Limit Buy')

        # Allocation bars (the Tkinter GUI's donut, as bars).
        alloc_card = self._card(left)
        alloc_card.grid(row=2, column=0, sticky='nsew')
        alloc_head = ctk.CTkFrame(alloc_card, fg_color='transparent')
        alloc_head.pack(fill='x', padx=CARD_PAD, pady=(10, 6))
        self._label(alloc_head, 'Allocation', size=15,
                    bold=True).pack(side='left')
        # Total rides in the title row so it can never clip below
        # the bars at small window heights.
        self.alloc_total_label = self._label(
            alloc_head, '', size=11, bold=True, color=MUTED)
        self.alloc_total_label.pack(side='right', pady=(4, 0))
        self.alloc_frame = ctk.CTkFrame(alloc_card,
                                        fg_color='transparent')
        self.alloc_frame.pack(fill='both', expand=True, padx=CARD_PAD,
                              pady=(0, GAP))
        self.alloc_frame.grid_columnconfigure(0, minsize=40)
        self.alloc_frame.grid_columnconfigure(1, weight=1)
        self.alloc_frame.grid_columnconfigure(2, minsize=92)

    _HOLDING_WIDTHS = [40, 88, 78, 50, 70, 68]

    def _holdings_cols(self, parent, values, header=False, color=None):
        labels = []
        for col, (value, width) in enumerate(
                zip(values, self._HOLDING_WIDTHS)):
            parent.grid_columnconfigure(col, minsize=width,
                                        weight=1 if col == 1 else 0)
            label = self._label(
                parent, value, size=11 if header else 12,
                bold=header,
                color=MUTED if header else (color or FG),
                anchor='w' if col == 0 else 'e')
            label.grid(row=0, column=col, sticky='ew',
                       padx=(4, 4), pady=2)
            labels.append(label)
        return labels

    def _build_right(self, body):
        right = ctk.CTkFrame(body, fg_color='transparent')
        right.grid(row=0, column=1, sticky='nsew')
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=3)
        right.grid_rowconfigure(1, weight=2)

        # Price chart card: ranges, Line/Candles, indicator toggles.
        chart_card = self._card(right)
        chart_card.grid(row=0, column=0, sticky='nsew')
        chart_card.grid_columnconfigure(0, weight=1)
        chart_card.grid_rowconfigure(1, weight=1)
        controls = ctk.CTkFrame(chart_card, fg_color='transparent')
        controls.grid(row=0, column=0, sticky='ew', padx=CARD_PAD,
                      pady=(10, 6))
        self.chart_title = self._label(controls, 'Price chart', size=15,
                                       bold=True)
        self.chart_title.pack(side='left')
        self.range_switch = self._menu(
            controls, list(CHART_RANGES), command=self.set_range,
            width=76)
        self.range_switch.set(self.chart_range)
        self.range_switch.pack(side='right', padx=(GAP_SM, 0))
        self.style_switch = self._button(
            controls, 'Candles', self._toggle_style, accent=True,
            width=76)
        self.style_switch.pack(side='right')
        indicator_row = ctk.CTkFrame(chart_card, fg_color='transparent')
        indicator_row.grid(row=2, column=0, sticky='ew', padx=CARD_PAD,
                           pady=(GAP_SM, GAP))
        self._label(indicator_row, 'Indicators:', size=11,
                    color=MUTED).pack(side='left', padx=(0, GAP))
        self.sma_var = tk.BooleanVar(value=True)
        self.ema_var = tk.BooleanVar(value=True)
        self.volume_var = tk.BooleanVar(value=True)
        for var, text in [(self.sma_var, 'SMA 20'),
                          (self.ema_var, 'EMA 50'),
                          (self.volume_var, 'Volume')]:
            ctk.CTkCheckBox(
                indicator_row, text=text, variable=var,
                command=self._indicators_changed, fg_color=ACCENT,
                hover_color=ACCENT_HOVER, checkbox_width=20,
                checkbox_height=20,
                font=ctk.CTkFont(size=12)).pack(side='left',
                                                padx=(0, CARD_PAD))
        self.chart = tk.Canvas(chart_card, bg=CARD,
                               highlightthickness=0)
        self.chart.grid(row=1, column=0, sticky='nsew', padx=GAP,
                        pady=0)
        self.chart.bind('<Configure>', lambda _e: self.draw_chart())
        self.chart.bind('<Motion>', self.chart_crosshair)
        self.chart.bind('<Leave>',
                        lambda _e: self.chart.delete('crosshair'))

        # Tabbed lists. Every tab is a copyable textbox (Value is a
        # chart canvas); Coins/Backtest/Lab carry their forms on top.
        self.tabs = ctk.CTkTabview(
            right, fg_color=CARD, corner_radius=12, border_width=1,
            border_color=CARD_BORDER, segmented_button_fg_color=BTN,
            segmented_button_selected_color=ACCENT,
            segmented_button_selected_hover_color=ACCENT_HOVER,
            segmented_button_unselected_color=BTN,
            segmented_button_unselected_hover_color=BTN_HOVER,
            command=self._tab_changed)
        self.tabs.grid(row=1, column=0, sticky='nsew', pady=(GAP, 0))
        for name in TAB_NAMES.values():
            self.tabs.add(name)
        self.boxes = {}
        for view in ('history', 'report'):
            self.boxes[view] = self._textbox(
                self.tabs.tab(TAB_NAMES[view]), view)
        self.boxes['orders'] = self._action_tab(
            'orders', 'Double-click an order to cancel it '
                      '(reserved funds return).')
        self.boxes['alerts'] = self._action_tab(
            'alerts', 'Double-click an alert to delete it.')
        self._build_coins_tab(self.tabs.tab('Coins'))
        self._build_backtest_tab(self.tabs.tab('Backtest'))
        value_tab = self.tabs.tab('Value')
        value_tab.grid_columnconfigure(0, weight=1)
        value_tab.grid_rowconfigure(0, weight=1)
        self.value_canvas = tk.Canvas(value_tab, bg=CARD,
                                      highlightthickness=0)
        self.value_canvas.grid(row=0, column=0, sticky='nsew',
                               padx=GAP, pady=(GAP_SM, GAP))
        self.value_canvas.bind('<Configure>',
                               lambda _e: self.draw_value_chart())
        self._build_lab_tab(self.tabs.tab('Lab'))
        self._build_builder_tab(self.tabs.tab('Strategy Builder'))
        self.tabs.set('History')

    def _action_tab(self, view, hint):
        tab = self.tabs.tab(TAB_NAMES[view])
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        self._label(tab, hint, size=11, color=MUTED).grid(
            row=0, column=0, sticky='w', padx=GAP,
            pady=(GAP_SM, 0))
        box = ctk.CTkTextbox(tab, font=MONO, wrap='none',
                             fg_color='#191d25', corner_radius=8,
                             border_spacing=8, text_color=FG)
        box.grid(row=1, column=0, sticky='nsew', padx=GAP,
                 pady=(GAP_SM, GAP))
        self._bind_copy(box)
        box.bind('<Double-Button-1>',
                 lambda e, v=view: self.on_box_double_click(v, e))
        return box

    def _build_coins_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        form = ctk.CTkFrame(tab, fg_color='transparent')
        form.grid(row=0, column=0, sticky='ew', padx=GAP,
                  pady=(GAP_SM, 2))
        self._label(form, 'Symbol').pack(side='left', padx=(0, 6))
        self.coin_symbol_entry = self._entry(form, width=76)
        self.coin_symbol_entry.pack(side='left', padx=(0, GAP))
        self._label(form, 'Pair').pack(side='left', padx=(0, 6))
        self.coin_pair_entry = self._entry(
            form, width=110, placeholder='SYMBOLUSD')
        self.coin_pair_entry.pack(side='left', padx=(0, GAP))
        for text, command in [('Add', self.gui_add_coin),
                              ('Update', self.gui_update_coin),
                              ('Remove', self.gui_remove_coin),
                              ('Reset', self.gui_reset_coins)]:
            self._button(form, text, command).pack(
                side='left', padx=(0, GAP_SM))
        self._label(form, 'Click a coin to fill the form.',
                    size=10, color=MUTED).pack(side='left',
                                               padx=(4, 0))
        box = ctk.CTkTextbox(tab, font=MONO, wrap='none',
                             fg_color='#191d25', corner_radius=8,
                             border_spacing=8, text_color=FG)
        box.grid(row=1, column=0, sticky='nsew', padx=GAP,
                 pady=(GAP_SM, GAP))
        self._bind_copy(box)
        box.bind('<ButtonRelease-1>', self.on_coins_click)
        self.boxes['coins'] = box

    def _build_backtest_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        form = ctk.CTkFrame(tab, fg_color='transparent')
        form.grid(row=0, column=0, sticky='ew', padx=GAP,
                  pady=(GAP_SM, 2))
        self._label(form, 'Backtest (selected coin):').pack(
            side='left', padx=(0, 8))
        self._label(form, 'Fast (h)').pack(side='left', padx=(0, 6))
        self.bt_fast_entry = self._entry(form, width=60)
        self.bt_fast_entry.insert(0, '24')
        self.bt_fast_entry.pack(side='left', padx=(0, GAP))
        self._label(form, 'Slow (h)').pack(side='left', padx=(0, 6))
        self.bt_slow_entry = self._entry(form, width=60)
        self.bt_slow_entry.insert(0, '168')
        self.bt_slow_entry.pack(side='left', padx=(0, GAP))
        self._button(form, 'Run SMA', self.gui_backtest,
                     accent=True).pack(side='left', padx=(0, GAP_SM))
        self._button(form, 'RSI', self.gui_backtest_rsi).pack(
            side='left', padx=(0, GAP_SM))
        self._button(form, 'Sweep', self.gui_backtest_sweep).pack(
            side='left')
        box = ctk.CTkTextbox(tab, font=MONO, wrap='none',
                             fg_color='#191d25', corner_radius=8,
                             border_spacing=8, text_color=FG)
        box.grid(row=1, column=0, sticky='nsew', padx=GAP,
                 pady=(GAP_SM, GAP))
        self._bind_copy(box)
        self.boxes['backtest'] = box

    def _build_lab_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        form = ctk.CTkFrame(tab, fg_color='transparent')
        form.grid(row=0, column=0, sticky='ew', padx=GAP,
                  pady=(GAP_SM, 2))
        form.grid_columnconfigure(0, weight=1)
        goal_label = self._label(
            form, '🎯  AI Strategy Lab — your goal for the '
                  'selected coin', size=15, bold=True, color=ACCENT)
        goal_label.grid(row=0, column=0, columnspan=8, sticky='w')
        self.lab_goal_entry = self._entry(form, width=400)
        self.lab_goal_entry.configure(
            height=46, font=ctk.CTkFont(size=15, weight='bold'),
            fg_color='#232838', border_color=ACCENT,
            border_width=2, corner_radius=10,
            placeholder_text='Describe what the AI should aim for…')
        self._tooltip(
            self.lab_goal_entry,
            'The goal the AI optimizes for. Be specific: trade '
            'frequency, drawdown tolerance, stop style. Example: '
            '"Weekly candles: no tight stops, exit on cross only; '
            'capture most upside, avoid deep bears."')
        self.lab_goal_entry.insert(
            0, 'Beat buy-and-hold with lower drawdown, '
               'at most a few trades a week')
        self.lab_goal_entry.bind('<Return>',
                                 lambda _e: self.gui_run_lab())
        self.lab_goal_entry.grid(row=1, column=0, columnspan=8,
                                 sticky='ew', pady=(6, GAP_SM))
        row = ctk.CTkFrame(form, fg_color='transparent')
        row.grid(row=2, column=0, columnspan=8, sticky='ew')
        self._label(row, 'Backend').pack(side='left', padx=(0, 6))
        self.lab_backend_menu = self._menu(
            row, [ai_strategy.BACKEND_LABELS[b]
                  for b in ai_strategy.BACKENDS], width=140)
        self.lab_backend_menu.set(ai_strategy.BACKEND_LABELS['ollama'])
        self.lab_backend_menu.pack(side='left', padx=(0, GAP))
        self._label(row, 'Rounds').pack(side='left', padx=(0, 6))
        self.lab_rounds_menu = self._menu(
            row, ['1', '2', '3', '4', '5'], width=60)
        self.lab_rounds_menu.set('3')
        self.lab_rounds_menu.pack(side='left', padx=(0, GAP))
        self._label(row, 'Candles').pack(side='left', padx=(0, 6))
        # Kraken caps at ~720 candles: 1m = ~12h, 15m = ~7.5d,
        # Hourly = ~30 days, Daily = ~2 years.
        self.lab_interval_menu = self._menu(
            row, ['1m', '5m', '15m', '30m', 'Hourly', '4h', 'Daily',
                    'Weekly', '15d'], width=84)
        self.lab_interval_menu.set('Hourly')
        self.lab_interval_menu.pack(side='left', padx=(0, GAP_SM))
        self._label(row, '(1m~12h … Weekly~13y)', size=10,
                    color=MUTED).pack(side='left')
        btn_row = ctk.CTkFrame(form, fg_color='transparent')
        btn_row.grid(row=3, column=0, columnspan=8, sticky='ew',
                     pady=(GAP_SM, 0))
        # Short labels + explicit widths: this row must fit the
        # right-hand tab column (~550px at the minimum window)
        # even under Windows display scaling, where wider fonts
        # made pack() overlap the buttons instead of clipping.
        self.lab_run_btn = self._button(btn_row, 'Run Lab',
                                        self.gui_run_lab, accent=True,
                                        width=76)
        self.lab_run_btn.pack(side='left', padx=(0, GAP_SM))
        self.lab_cancel_btn = self._button(
            btn_row, 'Cancel', self._cancel_lab, width=64)
        self.lab_cancel_btn.configure(state='disabled')
        self.lab_cancel_btn.pack(side='left', padx=(0, GAP_SM))
        # Save any leaderboard rank, not just #1: the best
        # generalizer (multi-coin median) often sits lower.
        self._label(btn_row, 'Save rank #').pack(side='left',
                                                 padx=(0, 6))
        self.lab_rank_var = tk.StringVar(value='1')
        self.lab_rank_entry = self._entry(btn_row, width=44)
        self.lab_rank_entry.configure(textvariable=self.lab_rank_var,
                                      state='disabled')
        self.lab_rank_entry.pack(side='left', padx=(0, GAP_SM))
        self.lab_save_btn = self._button(
            btn_row, 'Save #1', self.gui_save_rank_strategy,
            width=80)
        self.lab_save_btn.configure(state='disabled')
        self.lab_save_btn.pack(side='left', padx=(0, GAP_SM))
        self.lab_rank_var.trace_add(
            'write', lambda *_a: self._lab_rank_changed())
        self.lab_copy_btn = self._button(
            btn_row, 'Copy', self.gui_copy_lab_results, width=64)
        self.lab_copy_btn.pack(side='left')
        self._tooltip(self.lab_copy_btn,
                      'Copy the full Lab results text to the '
                      'clipboard.')
        # Multi-coin generalization check, on by default.
        self.lab_multi_var = tk.BooleanVar(value=True)
        self.lab_multi_check = ctk.CTkCheckBox(
            btn_row, text='Multi-coin',
            variable=self.lab_multi_var, fg_color=ACCENT,
            hover_color=ACCENT_HOVER, checkbox_width=20,
            checkbox_height=20, font=ctk.CTkFont(size=12))
        self.lab_multi_check.pack(side='left', padx=(GAP, 0))
        self._tooltip(self.lab_multi_check,
                      'Also backtest the top strategies on 5 '
                      'other coins\' held-out data — a '
                      'generalization check (report only).')
        # Run a saved strategy live (approval-gated, like the CLI
        # `strategies run`): pick it, click Run strategy, approve
        # any proposed paper trade in the dialog. It runs on the
        # coin it was saved from, at its saved candle interval.
        run_row = ctk.CTkFrame(form, fg_color='transparent')
        run_row.grid(row=4, column=0, columnspan=8, sticky='ew',
                     pady=(GAP_SM, 0))
        self._label(run_row, 'Saved').pack(side='left',
                                                    padx=(0, 6))
        # Menu narrowed and the '(approval required)' hint dropped
        # so Run + Backtest fit the tab column at minimum window
        # under Windows scaling (the overlap bug's lesson); the
        # approval dialog and status line carry that message.
        self.saved_strategy_menu = self._menu(
            run_row, ['(no saved strategies)'], width=190)
        self.saved_strategy_menu.pack(side='left', padx=(0, GAP_SM))
        self.strategy_run_btn = self._button(
            run_row, 'Run strategy', self.gui_run_saved_strategy,
            accent=True, width=104)
        self.strategy_run_btn.pack(side='left', padx=(0, GAP_SM))
        self.strategy_backtest_btn = self._button(
            run_row, 'Backtest', self.gui_backtest_saved_strategy,
            width=84)
        self.strategy_backtest_btn.pack(side='left')

        # Hover hints on every Lab control.
        self._tooltip(self.lab_backend_menu,
                      'Which AI proposes strategies. Ollama runs '
                      'locally (free, slower); Cloudflare is fast '
                      'but uses your daily neuron allowance.')
        self._tooltip(self.lab_rounds_menu,
                      'Proposal rounds. Each round asks for 6 '
                      'strategies and feeds results back; more '
                      'rounds = better search, more AI calls.')
        self._tooltip(self.lab_interval_menu,
                      'Candle size. Kraken caps at ~720 candles: '
                      '1m ~12h, 15m ~7.5d, Hourly ~30d, Daily ~2y, '
                      'Weekly ~13y. Match stop width to candle '
                      'size — tight stops on weekly candles get '
                      'shaken out.')
        self._tooltip(self.lab_run_btn,
                      'Run the Lab: AI proposes rule strategies, '
                      'the app backtests them on 70% of candles '
                      'and validates the top 5 on the held-out '
                      '30% the AI never sees.')
        self._tooltip(self.lab_save_btn,
                      'Save the leaderboard rank shown at left to '
                      'your private strategies.json. The best '
                      'generalizer is often not rank #1.')
        self._tooltip(self.saved_strategy_menu,
                      'Your saved strategies (private, in '
                      'strategies.json). Pick one to run or '
                      'backtest.')
        self._tooltip(self.strategy_run_btn,
                      'Check the saved strategy against the last '
                      'closed candle. Nothing trades without your '
                      'approval in the dialog.')
        self._tooltip(self.strategy_backtest_btn,
                      'Replay the saved strategy over the full '
                      'candle window, with luck check.')

        self._refresh_saved_strategy_menu()
        box = ctk.CTkTextbox(tab, font=MONO, wrap='none',
                             fg_color='#191d25', corner_radius=8,
                             border_spacing=8, text_color=FG)
        box.grid(row=1, column=0, sticky='nsew', padx=GAP,
                 pady=(GAP_SM, GAP))
        self._bind_copy(box)
        self.boxes['lab'] = box

    # ---------- manual strategy builder ----------

    def _build_builder_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        form = ctk.CTkScrollableFrame(tab, fg_color='transparent',
                                      height=330)
        form.grid(row=0, column=0, sticky='ew', padx=GAP,
                  pady=(GAP_SM, 2))
        form.grid_columnconfigure(0, weight=1)
        self._label(form, 'Create your own strategy — no AI, '
                          'no JSON editing:', bold=True).grid(
                              row=0, column=0, sticky='w')
        top = ctk.CTkFrame(form, fg_color='transparent')
        top.grid(row=1, column=0, sticky='ew', pady=(6, GAP_SM))
        self._label(top, 'Name').pack(side='left', padx=(0, 6))
        self.builder_name = self._entry(top, width=170)
        self.builder_name.insert(0, 'My Strategy')
        self.builder_name.pack(side='left', padx=(0, GAP_SM))
        self._label(top, 'Coin').pack(side='left', padx=(0, 6))
        self.builder_coin = self._menu(top, list(self.coin_map), width=76)
        self.builder_coin.pack(side='left', padx=(0, GAP_SM))
        self._label(top, 'Candles').pack(side='left', padx=(0, 6))
        self.builder_interval = self._menu(
            top, ['1m', '5m', '15m', '30m', 'Hourly', '4h', 'Daily',
                    'Weekly', '15d'], width=84)
        self.builder_interval.set('Daily')
        self.builder_interval.pack(side='left')
        self.builder_entry_rows = []
        self.builder_exit_rows = []
        self._label(form, 'Buy when ALL of these hold:',
                    bold=True).grid(row=2, column=0, sticky='w')
        self.builder_entry_frame = ctk.CTkFrame(
            form, fg_color='transparent')
        self.builder_entry_frame.grid(row=3, column=0, sticky='ew')
        self._builder_add_row('entry', 'sma', '20', 'crosses_above',
                              'sma', '100')
        self._button(form, '+ entry condition',
                     lambda: self._builder_add_row('entry'),
                     width=140).grid(row=4, column=0, sticky='w',
                                     pady=(2, GAP_SM))
        self._label(form, 'Sell when ANY of these hold:',
                    bold=True).grid(row=5, column=0, sticky='w')
        self.builder_exit_frame = ctk.CTkFrame(
            form, fg_color='transparent')
        self.builder_exit_frame.grid(row=6, column=0, sticky='ew')
        self._builder_add_row('exit', 'sma', '20', 'crosses_below',
                              'sma', '100')
        self._button(form, '+ exit condition',
                     lambda: self._builder_add_row('exit'),
                     width=140).grid(row=7, column=0, sticky='w',
                                     pady=(2, GAP_SM))
        nums = ctk.CTkFrame(form, fg_color='transparent')
        nums.grid(row=8, column=0, sticky='ew', pady=(0, GAP_SM))
        self.builder_nums = {}
        for label, key, default in (
                ('Position %', 'position', '85'),
                ('Stop-loss %', 'stop', '8'),
                ('Take-profit %', 'take', ''),
                ('Trailing %', 'trail', '4')):
            self._label(nums, label).pack(side='left', padx=(0, 4))
            entry = self._entry(nums, width=52)
            entry.insert(0, default)
            entry.pack(side='left', padx=(0, GAP_SM))
            self.builder_nums[key] = entry
        self._label(form, 'Blank stop = off. Each condition row: '
                          'indicator, window, operator, compare '
                          'with (number or indicator), value/window.',
                    size=11, color=MUTED).grid(
                        row=9, column=0, sticky='w')
        btns = ctk.CTkFrame(form, fg_color='transparent')
        btns.grid(row=10, column=0, sticky='ew', pady=(GAP_SM, 2))
        self._button(btns, 'Preview', self.gui_builder_preview,
                     width=84).pack(side='left', padx=(0, GAP_SM))
        self.builder_backtest_btn = self._button(
            btns, 'Backtest', self.gui_builder_backtest, width=92)
        self.builder_backtest_btn.pack(side='left', padx=(0, GAP_SM))
        self._button(btns, 'Save strategy', self.gui_builder_save,
                     accent=True, width=118).pack(side='left')
        box = ctk.CTkTextbox(tab, font=MONO, wrap='word',
                             fg_color='#191d25', corner_radius=8,
                             border_spacing=8, text_color=FG)
        box.grid(row=1, column=0, sticky='nsew', padx=GAP,
                 pady=(GAP_SM, GAP))
        self._bind_copy(box)
        self.boxes['builder'] = box
        self._builder_show(
            'Fill the form, then Preview to check the rule in '
            'plain English, Backtest to replay it on ~2 years of '
            'candles at the chosen interval, and Save '
            'strategy to add it to your saved list. Saved '
            'strategies stay private in strategies.json.')

    def _builder_add_row(self, kind, indicator='rsi', window='14',
                         op='<', compare='number', value='30'):
        rows = (self.builder_entry_rows if kind == 'entry'
                else self.builder_exit_rows)
        if len(rows) >= 4:
            self.set_status(f'At most 4 {kind} conditions.', RED)
            return
        frame = (self.builder_entry_frame if kind == 'entry'
                 else self.builder_exit_frame)
        row = ctk.CTkFrame(frame, fg_color='transparent')
        row.pack(fill='x', pady=2)
        ind = self._menu(row, list(ai_strategy.INDICATORS),
                         width=128)
        ind.set(indicator)
        ind.pack(side='left', padx=(0, 4))
        win = self._entry(row, width=52)
        win.insert(0, window)
        win.pack(side='left', padx=(0, 4))
        oper = self._menu(row, list(ai_strategy.OPERATORS),
                          width=118)
        oper.set(op)
        oper.pack(side='left', padx=(0, 4))
        comp = self._menu(
            row, ['number'] + list(ai_strategy.INDICATORS),
            width=128)
        comp.set(compare)
        comp.pack(side='left', padx=(0, 4))
        val = self._entry(row, width=60)
        val.insert(0, value)
        val.pack(side='left', padx=(0, 4))
        record = {'frame': row, 'indicator': ind, 'window': win,
                  'op': oper, 'compare': comp, 'value': val}
        self._button(row, '✕', lambda: self._builder_remove_row(
            kind, record), width=36).pack(side='left')
        rows.append(record)

    def _builder_remove_row(self, kind, record):
        rows = (self.builder_entry_rows if kind == 'entry'
                else self.builder_exit_rows)
        if record in rows:
            rows.remove(record)
        record['frame'].destroy()

    def _builder_show(self, text):
        box = self.boxes.get('builder')
        if box is None:
            return
        box.configure(state='normal')
        box.delete('1.0', 'end')
        box.insert('1.0', text)
        box.configure(state='disabled')

    def _builder_strategy(self):
        """(strategy, coin, interval) from the form, or raises
        ValueError with a message to show the user."""
        def rows(records):
            return [{'indicator': r['indicator'].get(),
                     'window': r['window'].get(),
                     'op': r['op'].get(),
                     'compare': r['compare'].get(),
                     'value': r['value'].get()} for r in records]
        interval = self.builder_interval.get().lower()
        strategy = ai_strategy.build_manual_strategy(
            self.builder_name.get(),
            rows(self.builder_entry_rows),
            rows(self.builder_exit_rows),
            position_pct=self.builder_nums['position'].get(),
            stop_loss_pct=self.builder_nums['stop'].get(),
            take_profit_pct=self.builder_nums['take'].get(),
            trailing_stop_pct=self.builder_nums['trail'].get(),
            interval=interval)
        return strategy, self.builder_coin.get(), interval

    def gui_builder_preview(self):
        try:
            strategy, coin, interval = self._builder_strategy()
        except ValueError as e:
            self._builder_show(f'Not valid yet:\n\n{e}')
            self.set_status(f'Builder: {e}', RED)
            return
        self._builder_show(
            f"{strategy['name']} ({coin}, {interval})\n\n"
            + ai_strategy.describe_strategy(strategy, interval)
            + '\n\nLooks right? Backtest it, then Save strategy.')
        self.set_status('Builder rule is valid.', GREEN)

    def gui_builder_save(self):
        try:
            strategy, coin, interval = self._builder_strategy()
        except ValueError as e:
            self._builder_show(f'Not valid yet:\n\n{e}')
            self.set_status(f'Builder: {e}', RED)
            return
        portfolio = self.load()
        saved = self.load_saved(portfolio)
        entry = {'strategy': strategy, 'coin': coin,
                 'interval': interval}
        try:
            record = ai_strategy.save_strategy(saved, entry)
        except ValueError as e:
            self.set_status(f'Error: {e}', RED)
            return
        if not self.save_saved(saved):
            return
        self._refresh_saved_strategy_menu(portfolio)
        number = len(saved)
        self._builder_show(
            f"Saved as strategy #{number}: {record['name']} "
            f"({coin}, {interval})\n\n{record['description']}\n\n"
            f'Run it from the Lab tab (Saved selector + Run '
            f'strategy) or: python paper_trade.py strategies '
            f'run {number}\n'
            f'Saving again with the same name replaces it.')
        self.set_status(
            f"Saved '{record['name']}' as strategy #{number} "
            f'(private, in strategies.json).', GREEN)
        self.show_list(portfolio)

    def gui_builder_backtest(self):
        try:
            strategy, coin, interval = self._builder_strategy()
        except ValueError as e:
            self._builder_show(f'Not valid yet:\n\n{e}')
            self.set_status(f'Builder: {e}', RED)
            return
        portfolio = self.load()
        coin_map = get_coins(portfolio)
        if coin not in coin_map:
            self.set_status(
                f'Error: {coin} is not in your coin list.', RED)
            return
        record = {'name': strategy['name'], 'strategy': strategy,
                  'coin': coin, 'interval': interval}
        self.builder_backtest_btn.configure(
            state='disabled', text='Working...')
        self._builder_show(
            f"Backtesting '{strategy['name']}' on {coin} "
            f'({interval} candles)...')

        def work():
            try:
                candles = fetch_candles(
                    coin,
                    interval=ai_strategy.INTERVALS[interval]
                    ['kraken_minutes'],
                    coin_map=coin_map)
                result = ai_strategy.backtest_saved_strategy(
                    record, candles, coin=coin, now=time.time())
                text = '\n'.join(ai_strategy.format_saved_backtest(result))
            except Exception as e:
                text = f'Backtest failed: {e}'
            self.ui_queue.put(lambda: self._builder_backtest_done(text))

        threading.Thread(target=work, daemon=True).start()

    def _builder_backtest_done(self, text):
        self.builder_backtest_btn.configure(
            state='normal', text='Backtest')
        self._builder_show(text + '\n\nHappy with it? '
                                  'Save strategy.')

    # ---------- helpers ----------

    def set_status(self, text, color=MUTED):
        self.status_label.configure(text=text, text_color=color)
        toast_worthy = color == RED or any(
            word in text.lower() for word in
            ('bought', 'sold', 'placed', 'price alert', 'alert #', 'filled',
             'triggered'))
        if toast_worthy and hasattr(self, 'toast_label'):
            self.toast_label.configure(text=text, text_color=color)
            self.toast_label.place(relx=0.99, rely=0.92, anchor='se')
            self.toast_label.lift()
            if getattr(self, '_toast_job', None):
                self.after_cancel(self._toast_job)
            self._toast_job = self.after(
                4000, lambda: self.toast_label.place_forget())

    def set_amount(self, dollars):
        self.amount_entry.delete(0, 'end')
        self.amount_entry.insert(0, str(dollars))
        self._update_trade_preview()

    def _set_amount_max(self):
        portfolio = self.load()
        coin = self.coin_var.get()
        value = self.order_type.get()
        if value.startswith('Alert'):
            return
        if value in ('Limit Sell', 'Stop', 'Take', 'Trail %'):
            held = max(0.0, portfolio['holdings'].get(coin, 0))
            price = self.prices.get(coin, 0)
            if value != 'Trail %':
                try:
                    target = float(
                        self.target_entry.get().strip().rstrip('%'))
                    if target > 0:
                        price = target
                except ValueError:
                    pass
            self.set_amount(f'{held * price:.2f}')
        else:
            self.set_amount(f"{portfolio['cash']:.2f}")

    def _update_trade_preview(self):
        """Live fill preview + inline validation under the panel."""
        coin = self.coin_var.get()
        price = self.prices.get(coin)
        if self.order_type.get().startswith('Alert'):
            self.amount_entry.configure(border_color=CARD_BORDER)
            self.trade_preview_label.configure(
                text='Alerts need no amount.', text_color=MUTED)
            return
        text = self.amount_entry.get().strip()
        if not text:
            self.trade_preview_label.configure(text='', text_color=MUTED)
            self.amount_entry.configure(border_color=CARD_BORDER)
            return
        try:
            dollars = float(text)
        except ValueError:
            self.amount_entry.configure(border_color=RED)
            self.trade_preview_label.configure(
                text='Enter a dollar amount, e.g. 100',
                text_color=RED)
            return
        if not math.isfinite(dollars) or dollars <= 0:
            self.amount_entry.configure(border_color=RED)
            self.trade_preview_label.configure(
                text='Amount must be more than $0.', text_color=RED)
            return
        portfolio = self.load()
        held = max(0.0, portfolio['holdings'].get(coin, 0))
        side = ('sell' if self.order_type.get() in
                ('Limit Sell', 'Stop', 'Take', 'Trail %')
                else 'buy')
        if side == 'sell' and self.order_type.get() != 'Trail %':
            try:
                target = float(
                    self.target_entry.get().strip().rstrip('%'))
                if target > 0:
                    price = target
            except ValueError:
                pass
        if side == 'sell' and not price:
            self.amount_entry.configure(border_color=CARD_BORDER)
            self.trade_preview_label.configure(
                text='Waiting for price...', text_color=MUTED)
            return
        text, ok = trade_preview(
            dollars, coin, price, portfolio['cash'],
            held * price if price else 0, side=side)
        self.amount_entry.configure(
            border_color=CARD_BORDER if ok else RED)
        self.trade_preview_label.configure(
            text=text, text_color=MUTED if ok else RED)

    def _order_type_changed(self, value):
        hints = {
            'Limit Buy': ('Target price $', 'Price',
                          'Buys when price falls to target; '
                          'cash reserved up front.'),
            'Limit Sell': ('Target price $', 'Price',
                           'Sells when price rises to target; '
                           'coin reserved up front.'),
            'Stop': ('Stop price $', 'Price',
                          'Sells if price falls to the stop.'),
            'Take': ('Target price $', 'Price',
                            'Sells if price rises to target.'),
            'Trail %': ('Trail drop %', '% drop',
                        'Sells after a fall of this % from the '
                        'highest price since placing.'),
            'Alert \u25b2': ('Alert price $', 'Price',
                              'One-time alert when price rises '
                              'to target. No amount needed.'),
            'Alert \u25bc': ('Alert price $', 'Price',
                              'One-time alert when price falls '
                              'to target. No amount needed.'),
        }
        label, placeholder, hint = hints.get(value, hints['Limit Buy'])
        self.target_entry.delete(0, 'end')
        self.target_label.configure(text=label)
        self.target_entry.configure(placeholder_text=placeholder)
        self.order_submit_btn.configure(text=f'Place {value}')
        self.trade_hint_label.configure(text=hint)
        self._validate_target()
        self._update_trade_preview()

    def _validate_target(self):
        text = self.target_entry.get().strip().rstrip('%')
        try:
            value = float(text)
            ok = value > 0
            if self.order_type.get() == 'Trail %' and value >= 100:
                ok = False
        except ValueError:
            ok = False
        self.target_entry.configure(
            border_color=CARD_BORDER if ok or not text else RED)
        self.order_submit_btn.configure(
            state='normal' if ok else 'disabled')
        return ok

    def _submit_order(self):
        value = self.order_type.get()
        if value == 'Limit Buy':
            self.limit_order('buy')
        elif value == 'Limit Sell':
            self.limit_order('sell')
        elif value == 'Stop':
            self.protective_order('stop_loss')
        elif value == 'Take':
            self.protective_order('take_profit')
        elif value == 'Trail %':
            self.protective_order('trailing_stop')
        elif value == 'Alert \u25b2':
            self.price_alert('above')
        elif value == 'Alert \u25bc':
            self.price_alert('below')


    def _tick_live_age(self):
        if getattr(self, '_last_update', None):
            age = int(time.time() - self._last_update)
            state = '\u25cf LIVE' if getattr(self, 'ws_live', False) \
                else '\u25cb polling'
            self.live_label.configure(
                text=f'{state} \u00b7 updated {age}s ago')
        self.after(1000, self._tick_live_age)

    def _update_tab_badges(self, portfolio):
        try:
            names = badge_names(
                portfolio, getattr(self, 'lab_running', False))
            old = getattr(self, '_tab_names_live', TAB_NAMES)
            if names == old:
                return
            for view, new_name in names.items():
                if old.get(view) != new_name:
                    self.tabs.rename(old[view], new_name)
            self._tab_names_live = names
            if old.get(self.view) != names.get(self.view):
                self.tabs.set(names[self.view])
        except Exception:
            pass

    def _gui_state_path(self):
        portfolio = os.environ.get('PAPER_TRADE_PORTFOLIO',
                                   'portfolio.json')
        return os.path.join(os.path.dirname(
            os.path.abspath(portfolio)), 'gui_state.json')

    def _save_gui_state(self):
        try:
            state = {'coin': self.coin_var.get(), 'view': self.view,
                     'chart_range': self.chart_range,
                     'chart_style': self.chart_style}
            with open(self._gui_state_path(), 'w') as f:
                json.dump(state, f)
        except Exception:
            pass

    def _restore_gui_state(self):
        try:
            with open(self._gui_state_path()) as f:
                state = json.load(f)
            if state.get('coin') in self.coin_map:
                self.select_coin(state['coin'])
            if state.get('chart_range') in CHART_RANGES:
                self.chart_range = state['chart_range']
                self.range_switch.set(self.chart_range)
            if state.get('chart_style') in ('candles', 'line'):
                self.chart_style = state['chart_style']
                self.style_switch.configure(
                    text=self.chart_style.capitalize())
            self.draw_chart()
            if state.get('view') in TAB_NAMES:
                self.set_view(state['view'])
        except Exception:
            pass

    def _on_close(self):
        self._save_gui_state()
        self.destroy()

    def refresh_now(self):
        """Fetch tickers off-thread; apply everything on main."""
        if getattr(self, '_refreshing', False):
            self._refresh_pending = True
            return
        self._refreshing = True
        coin_map = dict(self.coin_map)
        if not hasattr(self, '_refresh_queue'):
            self._refresh_queue = queue.Queue()
        if not getattr(self, '_refresh_poller', False):
            self._refresh_poller = True
            self.after(100, self._drain_refresh_queue)
        def work():
            try:
                tickers = fetch_tickers(list(coin_map), coin_map)
                self._refresh_queue.put(('ok', tickers))
            except Exception as e:
                self._refresh_queue.put(('error', e))
        threading.Thread(target=work, daemon=True).start()

    def _drain_refresh_queue(self):
        try:
            while True:
                kind, payload = self._refresh_queue.get_nowait()
                try:
                    if kind == 'ok':
                        self._apply_refresh(payload)
                    else:
                        self._apply_refresh_error(payload)
                except Exception as e:
                    self._refreshing = False
                    self.set_status(f'Refresh error: {e}', RED)
        except queue.Empty:
            pass
        finally:
            if getattr(self, '_refreshing', False) or \
                    getattr(self, '_refresh_pending', False):
                self.after(100, self._drain_refresh_queue)
            else:
                self._refresh_poller = False

    def _apply_refresh_error(self, e):
        self._refreshing = False
        if getattr(self, '_refresh_pending', False):
            self._refresh_pending = False
            self.after(50, self.refresh_now)
        try:
            self.show_portfolio(self.load())
            self.draw_chart()
            self._update_trade_preview()
        except Exception:
            pass
        self.set_status(f'Error fetching prices: {e}', RED)

    def _apply_refresh(self, tickers):
        self._refreshing = False
        if getattr(self, '_refresh_pending', False):
            self._refresh_pending = False
            self.after(50, self.refresh_now)
        self.tickers = tickers
        self.prices = {c: t['price'] for c, t in tickers.items()}
        self._last_update = time.time()
        portfolio = self.load()
        peaks = trailing_order_state(portfolio)
        events = process_orders_and_alerts(portfolio, self.prices)
        snapshot = record_value_snapshot(portfolio, self.prices)
        if events or snapshot or trailing_order_state(portfolio) != peaks:
            self.save(portfolio)
        self.show_portfolio(portfolio)
        self.draw_chart()
        self._update_trade_preview()
        if events:
            self.bell()
            self.set_status('  '.join(events), GREEN)
        else:
            self.set_status(
                'Prices updated. ' + ('Live stream connected.'
                                      if self.ws_live
                                      else 'Auto-refresh every 30s.'))
        symbols = {ws_symbol(c) for c in self.coin_map}
        if getattr(self, 'ws_app', None) is not None and \
                symbols != getattr(self, 'ws_symbols', set()):
            self.ws_app.close()

    def _tab_changed(self):
        name = self.tabs.get()
        for view, tab_name in getattr(
                self, '_tab_names_live', TAB_NAMES).items():
            if tab_name == name:
                self.view = view
                break
        self.show_list(self.load())

    def set_view(self, view):
        self.view = view
        self.tabs.set(getattr(self, '_tab_names_live',
                              TAB_NAMES)[view])
        self.show_list(self.load())

    def select_coin(self, coin):
        self.coin_var.set(coin)
        self.coin_menu.set(coin)
        self.show_selected_price()
        self._update_trade_preview()
        self.draw_chart()

    def show_selected_price(self):
        coin = self.coin_var.get()
        if coin in self.tickers:
            t = self.tickers[coin]
            arrow = '▲' if t['change_pct'] >= 0 else '▼'
            self.price_label.configure(
                text=f"{format_price(t['price'])} "
                     f"{arrow}{t['change_pct']:+.2f}%",
                text_color=GREEN if t['change_pct'] >= 0 else RED)
        elif coin in self.prices:
            self.price_label.configure(
                text=format_price(self.prices[coin]), text_color=FG)
        else:
            self.price_label.configure(text='-', text_color=FG)

    def gui_copy_lab_results(self):
        """Copy every Lab line, including saved strategies mid-run."""
        lines = list(self.lab_lines)
        if self.lab_running:
            saved = self.load_saved()
            if saved:
                lines = lines + ['', f'Saved strategies ({len(saved)}):']
                for i, record in enumerate(saved, 1):
                    interval = record.get('interval') or 'hourly'
                    lines.append(f"  {i}. {record['name']} "
                                 f"({interval})")
                    lines.append(f"     {record.get('description', '')}")
        text = '\n'.join(str(line) for line in lines)
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update_idletasks()
        self.set_status(f'Copied {len(lines)} lines to clipboard '
                        f'(all Lab results).', GREEN)
        return text

    # ---------- display ----------

    def show_portfolio(self, portfolio):
        self._update_tab_badges(portfolio)
        # Holdings show total coin owned: available + reserved.
        holdings = {}
        for coin in get_coins(portfolio):
            amount = (portfolio['holdings'].get(coin, 0)
                      + reserved_amount(portfolio, coin))
            if amount > 0:
                holdings[coin] = amount
        cash_reserved = reserved_cash(portfolio)
        cash_text = f"Cash: ${portfolio['cash']:,.2f}"
        if cash_reserved:
            cash_text += (f"  (+ ${cash_reserved:,.2f} reserved "
                          f"in limit orders)")
        self.cash_label.configure(text=cash_text)
        total = portfolio['cash'] + cash_reserved
        complete = True
        stats = coin_stats(portfolio)
        rows = []
        for coin in sorted(holdings):
            amount = holdings[coin]
            if coin in self.prices:
                price = self.prices[coin]
                value = amount * price
                total += value
                change = self.tickers.get(coin, {}).get('change_pct')
                change_text = (f'{change:+.2f}%'
                               if change is not None else '-')
                entry = stats.get(coin, {'in': 0.0, 'out': 0.0})
                net = entry['out'] + value - entry['in']
                pl_text = f"{'+' if net >= 0 else '-'}${abs(net):,.2f}"
                rows.append((coin, f'{amount:.8f}', format_price(price),
                             change_text, f'${value:,.2f}', pl_text,
                             GREEN if net >= 0 else RED))
            else:
                complete = False
                rows.append((coin, f'{amount:.8f}', '-', '-', '-', '-',
                             FG))
        if not rows:
            rows = [('No coins held', '', '', '', '', '', MUTED)]
        self._show_holdings(rows)
        if complete:
            profit = total - STARTING_CASH
            percent = profit / STARTING_CASH * 100
            self.total_label.configure(text=f'${total:,.2f}')
            sign = '+' if profit >= 0 else '-'
            self.pl_label.configure(
                text=f'{sign}${abs(profit):,.2f} ({percent:+.2f}%) '
                     f'all time',
                text_color=GREEN if profit >= 0 else RED)
        else:
            self.total_label.configure(text='$-')
            self.pl_label.configure(text='prices unavailable',
                                    text_color=MUTED)
        self.show_selected_price()
        self._donut_portfolio = portfolio
        self.draw_allocation()
        self.show_list(portfolio)

    def _show_holdings(self, rows):
        """Show holding rows, updating labels in place.

        Row widgets are rebuilt only when the set of held coins
        changes; a price tick just rewrites the label texts, so
        rows never flicker, duplicate, or churn the layout.
        """
        order = tuple(row[0] for row in rows)
        if order != self._holdings_order:
            self._holdings_order = order
            for child in self.holdings_frame.winfo_children():
                child.destroy()
            self._holding_rows = {}
            for i, row in enumerate(rows):
                coin, color = row[0], row[6]
                frame = ctk.CTkFrame(
                    self.holdings_frame,
                    fg_color=PANEL if i % 2 else 'transparent',
                    corner_radius=6)
                frame.grid(row=i, column=0, sticky='ew', pady=2)
                labels = self._holdings_cols(frame, list(row[:6]))
                labels[5].configure(text_color=color)
                labels[3].configure(text_color=color)
                self._holding_rows[coin] = (frame, labels)
                if coin in self.coin_map:
                    for widget in [frame] + labels:
                        widget.bind(
                            '<Button-1>',
                            lambda _e, c=coin: self.select_coin(c))
            overflow = ctk.CTkFrame(self.holdings_frame,
                                    fg_color='transparent')
            self._label(overflow, '', color=MUTED).pack(
                anchor='w', padx=4, pady=2)
            self._holdings_overflow = overflow
            self._fit_holdings_rows()
            # Layout may still be settling (first paint, coin set
            # just changed); refit once sizes are final.
            self.after_idle(self._fit_holdings_rows)
            return
        for row in rows:
            _frame, labels = self._holding_rows[row[0]]
            for label, value in zip(labels, row[:6]):
                if label.cget('text') != value:
                    label.configure(text=value)
            if labels[5].cget('text_color') != row[6]:
                labels[5].configure(text_color=row[6])
                labels[3].configure(text_color=row[6])

    def _fit_holdings_rows(self):
        """Fold rows that don't fit into a '+N more' line.

        Runs on rebuild and whenever the holdings frame resizes,
        so maximizing the window reveals folded rows again.
        """
        if not self._holding_rows:
            return
        height = self.holdings_frame.winfo_height()
        frames = [self._holding_rows[coin][0]
                  for coin in self._holdings_order]
        if height <= 1:  # not laid out yet; Configure will refit
            return
        row_h = frames[0].winfo_reqheight() + 4  # + grid pady
        # Reserve room for up to 4 rows in the left column's grid,
        # or folding would shrink the card's requested height and
        # it could never grow back to show any rows.
        card = self.holdings_frame.master
        overhead = card.winfo_height() - height
        if overhead > 0:
            # With many coins held, Holdings needs the spare
            # height more than Allocation does.
            many = len(frames) > 4
            self._left.grid_rowconfigure(
                0, weight=3 if many else 1,
                minsize=overhead + min(len(frames), 4) * row_h)
            self._left.grid_rowconfigure(2, weight=1 if many else 3)
        capacity = max(1, height // max(1, row_h))
        if len(frames) <= capacity:
            for i, frame in enumerate(frames):
                frame.grid(row=i, column=0, sticky='ew', pady=2)
            self._holdings_overflow.grid_remove()
            return
        shown = max(0, capacity - 1)  # last line is the overflow
        for i, frame in enumerate(frames):
            if i < shown:
                frame.grid(row=i, column=0, sticky='ew', pady=2)
            else:
                frame.grid_remove()
        hidden = len(frames) - shown
        label = self._holdings_overflow.winfo_children()[0]
        label.configure(
            text=f'+{hidden} more held — see the Report tab')
        self._holdings_overflow.grid(row=shown, column=0,
                                      sticky='ew', pady=2)

    def draw_allocation(self):
        portfolio = self._donut_portfolio or self.load()
        slices = allocation(portfolio, self.prices)
        sig = tuple((label, round(value), round(percent, 1))
                    for label, value, percent in slices)
        if sig == self._alloc_sig:
            return
        self._alloc_sig = sig
        for child in self.alloc_frame.winfo_children():
            child.destroy()
        if not slices:
            self.alloc_total_label.configure(text='')
            self._label(self.alloc_frame, 'No allocation yet.',
                        color=MUTED).grid(row=0, column=0, sticky='w')
            return
        for i, (label, value, percent) in enumerate(slices):
            color = BAR_COLORS[i % len(BAR_COLORS)]
            self._label(self.alloc_frame, label, size=11,
                        bold=True).grid(row=i, column=0, sticky='w',
                                        padx=(0, GAP), pady=1)
            bar = ctk.CTkProgressBar(
                self.alloc_frame, height=12, corner_radius=6,
                fg_color=BTN, progress_color=color)
            bar.set(max(0.0, min(1.0, percent / 100)))
            bar.grid(row=i, column=1, sticky='ew', pady=1)
            self._label(self.alloc_frame,
                        f'{percent:5.1f}%  ${value:,.0f}', size=11,
                        color=MUTED, anchor='e').grid(
                            row=i, column=2, sticky='e',
                            padx=(GAP, 0), pady=1)
        total = sum(value for _l, value, _p in slices)
        self.alloc_total_label.configure(text=f'Total ${total:,.2f}')

    def show_list(self, portfolio):
        """Render the current tab's lines (copyable textbox)."""
        view = self.view
        if view == 'builder':
            return  # form + own output box; nothing to re-render
        if view == 'value':
            self.draw_value_chart(portfolio)
            return
        lines, items, bottom = [], [], False
        if view == 'report':
            prices = {c: self.prices[c] for c in get_coins(portfolio)
                      if c in self.prices}
            lines = build_report(portfolio, prices)
            items = [None] * len(lines)
        elif view == 'orders':
            orders = portfolio.get('orders', [])
            if not orders:
                lines = ['No orders yet. Set an amount and target, '
                         'then click Limit Buy/Sell, Stop Loss, '
                         'Take Profit, or Trail %.']
                items = [None]
            else:
                lines = [format_order(o) for o in orders]
                items = [('order', o['id']) for o in orders]
                bottom = True
        elif view == 'alerts':
            alerts = portfolio.get('alerts', [])
            if not alerts:
                lines = ['No price alerts yet. Set a target price '
                         'and click Alert Above/Below.']
                items = [None]
            else:
                lines = [format_alert(a) for a in alerts]
                items = [('alert', a['id']) for a in alerts]
                bottom = True
        elif view == 'backtest':
            lines = self.backtest_lines or [
                'Pick a coin in the trade panel, then:',
                'Run SMA: all-in when the fast average is above '
                'the slow,',
                'sell when it drops below (set fast/slow hours first).',
                'RSI: buy when RSI < 30, sell when RSI > 70.',
                'Sweep: rank every fast/slow SMA combination.',
                'All compared against buy & hold, fees included, with',
                'max drawdown and Sharpe ratio.']
            items = [None] * len(lines)
        elif view == 'lab':
            lines = list(self.lab_lines) or [
                'The AI proposes rule strategies (never code); the app',
                'backtests each on the first 70% of candles and',
                'validates the top 5 traded on the held-out 30% —',
                'strategies that only worked in-sample get an',
                'overfit warning. Each round reports how many',
                'proposals were accepted/rejected, and why. The',
                'multi-coin check also tests the top strategies',
                "on 5 other coins' held-out data.",
                '',
                'Candles: 1m ~12h, 5m ~2.5d, 15m ~7.5d, 30m ~15d,',
                'Hourly ~30d, 4h ~120d, Daily ~2y, Weekly/15d ~13y',
                '(several market regimes — the sterner test).',
                '',
                'Pick a coin in the trade panel, write a goal, '
                'choose a',
                'backend, and click Run Lab. Ollama runs locally',
                '(ollama pull qwen3.5:4b once); '
                'Cloudflare/EXAONE/Gemini',
                'read their API key from an environment variable.',
                '',
                'Saved strategies appear below after you save one.']
            saved = self.load_saved(portfolio)
            self._refresh_saved_strategy_menu(portfolio)
            if saved and not self.lab_running:
                lines = lines + ['', f'Saved strategies ({len(saved)}):']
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
                        stats.append('⚠ overfit?')
                    multi_text = ai_strategy.format_multi_summary_short(
                        record.get('multi_coin'))
                    if multi_text:
                        stats.append(multi_text)
                    suffix = f"  ({', '.join(stats)})" if stats else ''
                    lines.append(f"  {i}. {record['name']}{suffix}")
                    lines.append(f"     {record.get('description', '')}")
            items = [None] * len(lines)
            bottom = True
        elif view == 'coins':
            for symbol, (pair, key) in get_coins(portfolio).items():
                held = portfolio['holdings'].get(symbol, 0)
                held_text = f'  (holding {held:.8f})' if held > 0 else ''
                lines.append(format_coin(symbol, pair, key) + held_text)
                items.append(('coin', symbol))
        else:  # history
            history = portfolio.get('history', [])
            if not history:
                lines, items = ['No trades yet.'], [None]
            else:
                for trade in history:
                    coin = trade.get('coin', 'BTC')
                    amount = trade.get('amount', trade.get('btc', 0))
                    fee = trade.get('fee', 0)
                    fee_text = f'  (fee ${fee:,.2f})' if fee else ''
                    source = trade.get('source', 'market')
                    source_text = (f'  [{source}]'
                                   if source != 'market' else '')
                    lines.append(
                        f"{trade['time']}  {trade['type'].upper():4}  "
                        f"${trade['dollars']:,.2f}  {amount:.8f} {coin} "
                        f"@ {format_price(trade['price'])}"
                        f'{fee_text}{source_text}')
                    items.append(None)
                bottom = True
        # Only follow the bottom when already there (or text is new
        # to this tab), so reading/copying earlier lines is safe.
        box = self.boxes[view]
        was_at_bottom = box.yview()[1] >= 0.999
        self._set_text(view, lines, items,
                       scroll_bottom=bottom and was_at_bottom)

    def _line_index(self, box, event):
        try:
            return int(box.index(f'@{event.x},{event.y}').split('.')[0]) - 1
        except (tk.TclError, ValueError, AttributeError):
            return None

    def on_box_double_click(self, view, event):
        """Double-click a pending order to cancel, alert to delete."""
        index = self._line_index(self.boxes[view], event)
        items = self.list_items.get(view, [])
        if index is None or index >= len(items) or not items[index]:
            return
        kind, item_id = items[index]
        portfolio = self.load()
        try:
            if kind == 'order':
                cancel_order(portfolio, item_id)
                message = (f'Cancelled order #{item_id}; '
                           f'reserved funds returned.')
            else:
                delete_alert(portfolio, item_id)
                message = f'Deleted price alert #{item_id}.'
        except ValueError as e:
            self.set_status(f'Error: {e}', RED)
            return
        self.save(portfolio)
        self.show_portfolio(portfolio)
        self.set_status(message, GREEN)

    def on_coins_click(self, event):
        """Clicking a coin fills the management form (not when the
        click is part of selecting text to copy)."""
        box = self.boxes['coins']
        try:
            selected = box.get('sel.first', 'sel.last')
        except tk.TclError:
            selected = ''
        if len(selected) > 2:
            return
        index = self._line_index(box, event)
        items = self.list_items.get('coins', [])
        if index is None or index >= len(items) or not items[index]:
            return
        kind, symbol = items[index]
        if kind != 'coin':
            return
        coin_map = get_coins(self.load())
        if symbol in coin_map:
            self.coin_symbol_entry.delete(0, 'end')
            self.coin_symbol_entry.insert(0, symbol)
            self.coin_pair_entry.delete(0, 'end')
            self.coin_pair_entry.insert(0, coin_map[symbol][0])

    # ---------- refresh / stream ----------

    def auto_refresh(self):
        self.refresh_now()
        self.after(REFRESH_MS, self.auto_refresh)

    def start_stream(self):
        """Open Kraken's public WebSocket ticker stream in a thread.

        The thread only parses messages and drops them in a queue;
        drain_stream() applies them on the UI thread. If the
        websocket-client package is missing or the connection drops,
        the GUI keeps its 30-second REST polling, and the thread
        retries with backoff until the stream is back.
        """
        if websocket is None:
            self.live_label.configure(
                text='○ polling (pip install websocket-client '
                     'for live)')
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
                    'method': 'subscribe',
                    'params': {'channel': 'ticker', 'symbol': symbols}}))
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
                self.ws_app.run_forever(ping_interval=20,
                                        ping_timeout=10)
            except Exception:
                pass
            self.ws_queue.put(('live', False))
            if set(symbols) != {ws_symbol(c) for c in self.coin_map}:
                backoff = 2
                continue  # coin list changed: reconnect now
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)

    def drain_stream(self):
        """Apply queued stream ticks: prices, orders/alerts, redraw."""
        while True:
            try:
                callback = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except Exception as e:
                self.set_status(f'Background task error: {e}', RED)
        updates = {}
        try:
            while True:
                kind, payload = self.ws_queue.get_nowait()
                if kind == 'live':
                    self.ws_live = payload
                    self.live_label.configure(
                        text='● LIVE' if payload else '○ polling',
                        text_color=GREEN if payload else MUTED)
                else:
                    updates.update(payload)
        except queue.Empty:
            pass
        if updates:
            self._last_update = time.time()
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
                            last['high'] = max(last['high'],
                                               tick['price'])
                            last['low'] = min(last['low'],
                                              tick['price'])
            portfolio = self.load()
            peaks_before = trailing_order_state(portfolio)
            events = process_orders_and_alerts(portfolio, self.prices)
            if events:
                record_value_snapshot(portfolio, self.prices,
                                      min_interval_seconds=0)
                self.save(portfolio)
            elif trailing_order_state(portfolio) != peaks_before:
                # Peak rose (or a deferred stop just reserved):
                # persist it now, since the next tick reloads.
                self.save(portfolio)
            self.show_portfolio(portfolio)
            self._update_trade_preview()
            self.draw_chart()
            if events:
                self.bell()
                self.set_status('  '.join(events), GREEN)
        self.after(STREAM_DRAIN_MS, self.drain_stream)

    # ---------- chart ----------

    def set_range(self, label):
        self.chart_range = label
        # 720 candles would merge into a solid band; default that
        # range to the line, the rest to candles. Toggle overrides.
        self.chart_style = ('line' if label in
                            ('30D', '6M', '1Y', '5Y', '10Y')
                            else 'candles')
        self.style_switch.configure(
            text=self.chart_style.capitalize())
        self.draw_chart()

    def _toggle_style(self):
        self.set_style(
            'line' if self.chart_style == 'candles' else 'candles')

    def set_style(self, style):
        self.chart_style = style
        self.style_switch.configure(
            text=self.chart_style.capitalize())
        self.draw_chart()

    def _indicators_changed(self):
        self.show_sma = self.sma_var.get()
        self.show_ema = self.ema_var.get()
        self.show_volume = self.volume_var.get()
        self.draw_chart()

    def _chart_loaded(self, key, data):
        if data is not None:
            self.chart_cache[key] = data
            if len(data) < 2:
                if not hasattr(self, '_chart_retry_after'):
                    self._chart_retry_after = {}
                self._chart_retry_after[key] = time.time() + 60
        self._chart_fetching = None
        self.draw_chart()

    def _chart_failed(self, key, error):
        if not hasattr(self, '_chart_retry_after'):
            self._chart_retry_after = {}
        self._chart_retry_after[key] = time.time() + 15
        self._chart_fetching = None
        if key not in self.chart_cache:
            self.set_status(f'Chart unavailable: {error}', RED)
        self.draw_chart()  # user may have switched coin meanwhile

    def draw_chart(self):
        coin = self.coin_var.get()
        self.chart_title.configure(text=f'{coin} price chart')
        canvas = self.chart
        canvas.delete('all')
        self._chart_view = None
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 50 or height < 50:
            return
        interval, count = CHART_RANGES[self.chart_range]
        key = (coin, interval)
        cached = self.chart_cache.get(key)
        expired = (cached is not None and
                   (not len(cached)
                    or cached[-1]['time'] + interval * 60
                    < time.time()))
        retry_after = getattr(self, '_chart_retry_after', {})
        if (key not in self.chart_cache or expired) and not getattr(
                self, '_chart_fetching', None) and \
                time.time() >= retry_after.get(key, 0):
            self._chart_fetching = key
            coin_map = dict(self.coin_map)

            def _fetch():
                try:
                    data = fetch_candles(coin, interval=interval,
                                         coin_map=coin_map)
                except Exception as e:
                    self.ui_queue.put(
                        lambda err=str(e): self._chart_failed(key, err))
                else:
                    self.ui_queue.put(lambda: self._chart_loaded(key, data))

            threading.Thread(target=_fetch, daemon=True).start()
        if key not in self.chart_cache:
            _msg = ('Chart unavailable — retrying shortly'
                    if time.time() < retry_after.get(key, 0)
                    else 'Loading chart...')
            canvas.create_text(width // 2, height // 2, fill=MUTED,
                               text=_msg)
            return
        all_candles = self.chart_cache[key]
        candles = all_candles[-count:]
        if len(candles) < 2:
            canvas.create_text(width // 2, height // 2, fill=MUTED,
                               text='Not enough candles yet - '
                                    'retrying shortly.')
            return
        offset = len(all_candles) - len(candles)
        closes = [c['close'] for c in candles]
        low = min(c['low'] for c in candles)
        high = max(c['high'] for c in candles)
        span = (high - low) or 1
        pad_x, pad_top, pad_bottom = 8, 18, 18
        plot_w = width - 2 * pad_x
        plot_h = height - pad_top - pad_bottom
        # Reserve the bottom strip for volume so bars never
        # overlap candles (visible at 10m/30m with few candles).
        price_h = plot_h * 0.82 if self.show_volume else plot_h

        def y_of(price):
            return pad_top + (high - price) / span * price_h

        def x_of(i):
            if self.chart_style == 'candles':
                return pad_x + (i + 0.5) * plot_w / len(candles)
            return pad_x + i * plot_w / (len(candles) - 1)

        self._chart_view = {'candles': candles, 'x_of': x_of,
                            'pad_top': pad_top,
                            'bottom': height - pad_bottom}
        color = GREEN if closes[-1] >= closes[0] else RED
        for frac in (0.25, 0.5, 0.75):
            price = low + span * frac
            y = y_of(price)
            canvas.create_line(pad_x, y, width - pad_x, y,
                               fill='#262b3a')
            canvas.create_text(width - pad_x - 2, y - 7, anchor='e',
                               fill=MUTED, font=('Consolas', 8),
                               text=format_price(price))
        # Last-price dashed line
        y_last = y_of(closes[-1])
        canvas.create_line(pad_x, y_last, width - pad_x, y_last,
                           fill=color, dash=(4, 4))

        # Volume bars in the bottom ~18% of the plot, behind price.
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
            area = points + [width - pad_x, height - pad_bottom,
                             pad_x, height - pad_bottom]
            canvas.create_polygon(area, fill='#2e2e4a', outline='')
            canvas.create_line(points, fill=color, width=2, smooth=True)

        # Indicator overlays, warmed up over the full cached history.
        all_closes = [c['close'] for c in all_candles]
        _high_item = canvas.create_text(
            pad_x, 9, anchor='w', fill=MUTED, font=('Segoe UI', 9),
            text=f'High {format_price(high)}')
        _bbox = canvas.bbox(_high_item)
        legend_x = (_bbox[2] + 12) if _bbox else pad_x + 150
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
                        canvas.create_line(points, fill=line_color,
                                           width=1)
                    points = []
            if len(points) >= 4:
                canvas.create_line(points, fill=line_color, width=1)
            canvas.create_text(legend_x, 9, anchor='w', fill=line_color,
                               font=('Segoe UI', 9, 'bold'), text=label)
            legend_x += 58

        # Dashed line at average cost, when this coin is held.
        _pf = self.load()
        cost = avg_cost(_pf, coin)
        if cost is not None and low <= cost <= high:
            y = y_of(cost)
            canvas.create_line(pad_x, y, width - pad_x, y,
                               fill=COST_COLOR, dash=(5, 4), width=1)
            canvas.create_text(width - pad_x, y - 8, anchor='e',
                               fill=COST_COLOR,
                               font=('Segoe UI', 9, 'bold'),
                               text=f'Avg cost {format_price(cost)}')

        # Pending order / alert levels for this coin.
        for _o in _pf.get('orders', []):
            if _o.get('coin') != coin or _o.get('status') != 'pending':
                continue
            _lvl = _o.get('limit_price') or _o.get('trigger_price')
            if _lvl is None and _o.get('kind') == 'trailing_stop' \
                    and _o.get('peak_price'):
                _lvl = _o['peak_price'] * (
                    1 - _o.get('trail_percent', 0) / 100)
            if _lvl and low <= _lvl <= high:
                _y = y_of(_lvl)
                canvas.create_line(pad_x, _y, width - pad_x, _y,
                                   fill='#f59e0b', dash=(2, 3), width=1)
                canvas.create_text(
                    width - pad_x, _y - 8, anchor='e', fill='#f59e0b',
                    font=('Segoe UI', 8),
                    text=f"#{_o.get('id')} "
                         f"{_o.get('kind', 'limit')} "
                         f"{_o.get('type', '')} "
                         f"{format_price(_lvl)}")
        for _a in _pf.get('alerts', []):
            if _a.get('coin') != coin or _a.get('status') != 'active':
                continue
            _lvl = _a.get('target_price')
            if _lvl and low <= _lvl <= high:
                _y = y_of(_lvl)
                canvas.create_line(pad_x, _y, width - pad_x, _y,
                                   fill='#38bdf8', dash=(2, 3), width=1)
                canvas.create_text(
                    pad_x, _y - 8, anchor='w', fill='#38bdf8',
                    font=('Segoe UI', 8),
                    text=f"Alert {format_price(_lvl)}")

        change = (closes[-1] - closes[0]) / closes[0] * 100
        canvas.create_text(width - pad_x, 9, anchor='e', fill=color,
                           font=('Segoe UI', 9, 'bold'),
                           text=f'{change:+.2f}%')
        canvas.create_text(pad_x, height - 9, anchor='w', fill=MUTED,
                           font=('Segoe UI', 9),
                           text=f'Low {format_price(low)}')
        canvas.create_text(width - pad_x, height - 9, anchor='e',
                           fill=FG, font=('Segoe UI', 9),
                           text=f'Now {format_price(closes[-1])}')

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
        _cy = min(max(event.y, view['pad_top']), view['bottom'])
        canvas.create_line(view.get('pad_x', 8), _cy,
                           canvas.winfo_width() - view.get('pad_x', 8),
                           _cy, fill=MUTED, dash=(2, 4),
                           tags='crosshair')
        volume = candle.get('volume', 0.0)
        vol_text = (f'{volume:,.0f}' if volume >= 1
                    else f'{volume:.4f}'.rstrip('0'))
        _when = time.strftime('%Y-%m-%d %H:%M',
                              time.localtime(candle.get('time', 0)))
        text = (f"{_when}  O {format_price(candle['open'])}  "
                f"H {format_price(candle['high'])}  "
                f"L {format_price(candle['low'])}  "
                f"C {format_price(candle['close'])}  Vol {vol_text}")
        width = canvas.winfo_width()
        anchor = 'nw' if x < width * 0.55 else 'ne'
        text_x = x + 8 if anchor == 'nw' else x - 8
        item = canvas.create_text(text_x, view['pad_top'] + 4,
                                  anchor=anchor, fill=FG,
                                  font=('Consolas', 9), text=text,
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
                fill=CARD, outline=MUTED, tags='crosshair')
            canvas.tag_lower(rect, item)

    def draw_value_chart(self, portfolio=None):
        """Line chart of recorded portfolio value snapshots."""
        canvas = self.value_canvas
        canvas.delete('all')
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 50 or height < 50:
            return
        portfolio = portfolio or self.load()
        history = portfolio.get('value_history', [])
        if len(history) < 2:
            canvas.create_text(
                width // 2, height // 2, fill=MUTED, justify='center',
                font=('Segoe UI', 11),
                text='Not enough value snapshots yet.\n'
                     'One is recorded every 5 minutes while the GUI '
                     'runs, and after each trade.')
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
        canvas.create_polygon(area, fill='#2e2e4a', outline='')
        canvas.create_line(points, fill=color, width=2, smooth=True)
        change = values[-1] - values[0]
        percent = change / values[0] * 100 if values[0] else 0.0
        canvas.create_text(pad_x, 11, anchor='w', fill=FG,
                           font=('Segoe UI', 10, 'bold'),
                           text=f'Portfolio value  '
                                f'({len(values)} snapshots)')
        canvas.create_text(width - pad_x, 11, anchor='e', fill=color,
                           font=('Segoe UI', 10, 'bold'),
                           text=f'{change:+,.2f} ({percent:+.2f}%)')
        canvas.create_text(pad_x, height - 11, anchor='w', fill=MUTED,
                           font=('Segoe UI', 9),
                           text=f"Low ${low:,.2f}   {history[0]['time']}")
        canvas.create_text(width - pad_x, height - 11, anchor='e',
                           fill=FG, font=('Segoe UI', 9),
                           text=f'Now ${values[-1]:,.2f}   '
                                f'High ${high:,.2f}')

    # ---------- trading actions ----------

    def _guard(self):
        """Double-submit guard: True if an action is already running."""
        if self._busy:
            return True
        self._busy = True
        return False

    def read_amount(self):
        text = self.amount_entry.get().strip()
        try:
            dollars = float(text)
        except ValueError:
            self.set_status(f"Error: '{text}' is not a number of "
                            f'dollars.', RED)
            return None
        if not math.isfinite(dollars) or dollars <= 0:
            self.set_status('Error: amount must be more than $0.', RED)
            return None
        return dollars

    def read_target(self):
        text = self.target_entry.get().strip()
        try:
            target = float(text.rstrip('%'))
        except ValueError:
            self.set_status(f"Error: target '{text}' is not a number.",
                            RED)
            return None
        if not math.isfinite(target) or target <= 0:
            self.set_status('Error: target price must be more than $0.',
                            RED)
            return None
        return target

    def buy(self):
        if self._guard():
            return
        try:
            dollars = self.read_amount()
            if dollars is None:
                return
            coin = self.coin_var.get()
            portfolio = self.load()  # reload before trading
            if dollars > portfolio['cash']:
                self.set_status(
                    f"Error: not enough cash. You have "
                    f"${portfolio['cash']:,.2f}.", RED)
                return
            try:
                price = fetch_price(coin, get_coins(portfolio))
            except (requests.exceptions.RequestException,
                    KrakenError) as e:
                self.set_status(f'Error fetching {coin} price: {e}',
                                RED)
                return
            if not messagebox.askyesno(
                    'Confirm buy',
                    f'Buy ${dollars:,.2f} of {coin} at '
                    f'{format_price(price)}?\n'
                    f'(0.26% fee included in the fill.)'):
                self.set_status('Buy cancelled.')
                return
            self.prices[coin] = price
            portfolio = self.load()
            try:
                amount, fee = apply_buy(portfolio, coin, dollars, price)
            except ValueError as e:
                self.set_status(f'Error: {e}', RED)
                return
            record_value_snapshot(portfolio, self.prices,
                                  min_interval_seconds=0)
            self.save(portfolio)
            self.show_portfolio(portfolio)
            self.set_status(
                f'Bought {amount:.8f} {coin} for ${dollars:,.2f} '
                f'at {format_price(price)} (fee ${fee:,.2f}).', GREEN)
        finally:
            self._busy = False

    def sell(self):
        if self._guard():
            return
        try:
            dollars = self.read_amount()
            if dollars is None:
                return
            coin = self.coin_var.get()
            portfolio = self.load()  # reload before trading
            try:
                price = fetch_price(coin, get_coins(portfolio))
            except (requests.exceptions.RequestException,
                    KrakenError) as e:
                self.set_status(f'Error fetching {coin} price: {e}',
                                RED)
                return
            if not messagebox.askyesno(
                    'Confirm sell',
                    f'Sell ${dollars:,.2f} of {coin} at '
                    f'{format_price(price)}?\n'
                    f'(0.26% fee included in the fill.)'):
                self.set_status('Sell cancelled.')
                return
            self.prices[coin] = price
            portfolio = self.load()
            try:
                amount, fee = apply_sell(portfolio, coin, dollars, price)
            except ValueError as e:
                self.set_status(f'Error: {e}', RED)
                return
            record_value_snapshot(portfolio, self.prices,
                                  min_interval_seconds=0)
            self.save(portfolio)
            self.show_portfolio(portfolio)
            self.set_status(
                f'Sold {amount:.8f} {coin} for ${dollars:,.2f} '
                f'at {format_price(price)} (fee ${fee:,.2f}).', GREEN)
        finally:
            self._busy = False

    def limit_order(self, kind):
        if self._guard():
            return
        try:
            dollars = self.read_amount()
            target = self.read_target()
            if dollars is None or target is None:
                return
            coin = self.coin_var.get()
            portfolio = self.load()
            try:
                order = place_limit_order(portfolio, kind, coin,
                                          dollars, target)
            except ValueError as e:
                self.set_status(f'Error: {e}', RED)
                return
            # Fill right away if the condition is already met.
            events = process_orders_and_alerts(portfolio, self.prices)
            self.save(portfolio)
            self.set_view('orders')
            self.show_portfolio(portfolio)
            if events:
                self.bell()
                self.set_status('  '.join(events), GREEN)
            else:
                reserved = (f"${dollars:,.2f} cash reserved"
                            if kind == 'buy' else
                            f"{order['reserved_amount']:.8f} {coin} "
                            f'reserved')
                self.set_status(
                    f"Placed limit {kind} #{order['id']}: "
                    f'${dollars:,.2f} {coin} at '
                    f'{format_price(target)} ({reserved}). '
                    f'Double-click it in Orders to cancel.', GREEN)
        finally:
            self._busy = False

    def price_alert(self, direction):
        if self._guard():
            return
        try:
            target = self.read_target()
            if target is None:
                return
            coin = self.coin_var.get()
            portfolio = self.load()
            try:
                alert = place_alert(portfolio, coin, direction, target)
            except ValueError as e:
                self.set_status(f'Error: {e}', RED)
                return
            events = process_orders_and_alerts(portfolio, self.prices)
            self.save(portfolio)
            self.set_view('alerts')
            self.show_portfolio(portfolio)
            if events:
                self.bell()
                self.set_status('  '.join(events), GREEN)
            else:
                self.set_status(
                    f"Alert #{alert['id']} set: {coin} {direction} "
                    f'{format_price(target)}. Double-click it in '
                    f'Alerts to delete.', GREEN)
        finally:
            self._busy = False

    def protective_order(self, kind):
        if self._guard():
            return
        try:
            dollars = self.read_amount()
            target = self.read_target()
            if dollars is None or target is None:
                return
            coin = self.coin_var.get()
            portfolio = self.load()
            try:
                order = place_protective_order(
                    portfolio, kind, coin, dollars, target,
                    current_price=self.prices.get(coin))
            except ValueError as e:
                self.set_status(f'Error: {e}', RED)
                return
            # Fill right away if the condition is already met.
            events = process_orders_and_alerts(portfolio, self.prices)
            self.save(portfolio)
            self.set_view('orders')
            self.show_portfolio(portfolio)
            if events:
                self.bell()
                self.set_status('  '.join(events), GREEN)
            else:
                label = {'stop_loss': 'stop-loss',
                         'take_profit': 'take-profit',
                         'trailing_stop': 'trailing stop'}[kind]
                self.set_status(
                    f"Placed {label} #{order['id']}: "
                    f'${dollars:,.2f} {coin} '
                    f"({order['reserved_amount']:.8f} {coin} "
                    f'reserved). Double-click it in Orders to cancel.',
                    GREEN)
        finally:
            self._busy = False

    # ---------- AI Strategy Lab ----------

    def gui_run_lab(self):
        if (self.lab_running or self.strategy_running
                or self.strategy_backtesting):
            return
        coin = self.coin_var.get()
        goal = self.lab_goal_entry.get().strip() or \
            'Beat buy-and-hold with lower drawdown'
        label = self.lab_backend_menu.get()
        backend = next(name for name, text
                       in ai_strategy.BACKEND_LABELS.items()
                       if text == label)
        rounds = int(self.lab_rounds_menu.get())
        interval = self.lab_interval_menu.get().lower()
        multi = self.lab_multi_var.get()
        coin_map = dict(self.coin_map)
        self.lab_running = True
        self._update_tab_badges(self.load())
        self.lab_result = None
        self.lab_lines = []
        self.lab_run_btn.configure(state='disabled', text='Running...')
        self._lab_cancel = False
        if hasattr(self, 'lab_cancel_btn'):
            self.lab_cancel_btn.configure(state='normal')
        self._update_strategy_buttons()
        self.lab_save_btn.configure(state='disabled')
        self.lab_rank_entry.configure(state='disabled')
        self.show_list(self.load())
        self.set_status(f'Strategy Lab running for {coin} '
                        f'({interval}) via {label} '
                        f'— the window stays usable.')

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
                    coin_map=coin_map,
                    cancel_check=lambda: getattr(self, '_lab_cancel', False))
                self.lab_queue.put(('done', result))
            except (requests.exceptions.RequestException, KrakenError,
                    ai_strategy.LabError) as e:
                self.lab_queue.put(('error', str(e)))
            except Exception as e:  # never leave the button stuck
                self.lab_queue.put(('error', f'Unexpected error: {e}'))

        threading.Thread(target=work, daemon=True).start()
        self.after(200, self._drain_lab_queue)

    def _cancel_lab(self):
        self._lab_cancel = True
        self.set_status('Cancelling Lab after current round...')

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
                    self._update_tab_badges(self.load())
                    self.lab_run_btn.configure(state='normal',
                                               text='Run Lab')
                    self.lab_cancel_btn.configure(state='disabled')
                    self._update_strategy_buttons()
                    if payload['leaderboard']:
                        self.lab_rank_entry.configure(state='normal')
                        self.lab_rank_var.set('1')
                        self.lab_save_btn.configure(state='normal')
                    if getattr(self, '_lab_cancel', False):
                        self.set_status(
                            'Strategy Lab cancelled — partial '
                            'leaderboard kept.', RED)
                    else:
                        self.set_status(
                            'Strategy Lab finished. Pick a rank '
                            'and save it, or run another round.',
                            GREEN)
                elif kind == 'error':
                    self.lab_lines.append(f'Error: {payload}')
                    self.lab_running = False
                    self._update_tab_badges(self.load())
                    self.lab_run_btn.configure(state='normal',
                                               text='Run Lab')
                    self.lab_cancel_btn.configure(state='disabled')
                    self._update_strategy_buttons()
                    self.set_status(f'Strategy Lab error: {payload}',
                                    RED)
        except queue.Empty:
            pass
        if self.view == 'lab':
            self.show_list(self.load())
        if self.lab_running:
            self.after(200, self._drain_lab_queue)

    def _lab_rank_changed(self):
        """Keep the save button labeled with the chosen rank."""
        rank = self.lab_rank_var.get().strip()
        self.lab_save_btn.configure(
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
                f'— pick a leaderboard rank to save.', RED)
            return
        try:
            entry = ai_strategy.leaderboard_entry(self.lab_result, rank)
        except ValueError as e:
            self.set_status(str(e), RED)
            return
        portfolio = self.load()
        saved = self.load_saved(portfolio)
        try:
            record = ai_strategy.save_strategy(saved, entry)
        except ValueError as e:
            self.set_status(f'Error: {e}', RED)
            return
        if not self.save_saved(saved):
            return
        self._refresh_saved_strategy_menu(portfolio)
        self.set_status(
            f"Saved strategy #{rank} '{record['name']}' — listed "
            f'at the bottom of the Lab tab. Pick another rank to '
            f'save more.', GREEN)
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
            current = self.saved_strategy_menu.get()
            self._saved_strategy_labels = labels
            self.saved_strategy_menu.configure(
                values=labels or ['(no saved strategies)'])
            self.saved_strategy_menu.set(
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
        self.strategy_run_btn.configure(
            state='disabled' if busy
            or not self._saved_strategy_labels else 'normal',
            text='Running...' if self.strategy_running
            else 'Run strategy')
        self.strategy_backtest_btn.configure(
            state='disabled' if busy
            or not self._saved_strategy_labels else 'normal',
            text='Testing...' if self.strategy_backtesting
            else 'Backtest')
        if (self.strategy_running or self.strategy_backtesting) \
                and not self.lab_running:
            self.lab_run_btn.configure(state='disabled')
        elif not self.lab_running:
            self.lab_run_btn.configure(state='normal', text='Run Lab')

    def _show_lab_result(self, portfolio):
        """Show the Lab tab scrolled to the strategy check, so the
        checklist reads from its first line (not the tail of the
        longest status line)."""
        self.show_list(portfolio)
        box = self.boxes['lab']
        for i in range(len(self.lab_lines) - 1, -1, -1):
            if str(self.lab_lines[i]).startswith(
                    ("Checking '", "Backtesting '")):
                box.see(f'{i + 1}.0')
                break
        box.xview_moveto(0)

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
        portfolio = self.load()
        saved = self.load_saved(portfolio)
        if not saved:
            self._refresh_saved_strategy_menu(portfolio)
            self.set_status(
                'No saved strategies yet — run the Lab and save a '
                'rank first, then Run strategy checks it live.', RED)
            return
        label = self.saved_strategy_menu.get()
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
        self.view = 'lab'
        self.tabs.set('Lab')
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
        self.after(200, self._drain_strategy_queue)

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
        portfolio = self.load()
        saved = self.load_saved(portfolio)
        if not saved:
            self._refresh_saved_strategy_menu(portfolio)
            self.set_status(
                'No saved strategies yet — run the Lab and save a '
                'rank first, then Backtest replays it.', RED)
            return
        label = self.saved_strategy_menu.get()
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
        self.view = 'lab'
        self.tabs.set('Lab')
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
        self.after(200, self._drain_strategy_queue)

    def _drain_strategy_queue(self):
        try:
            kind, payload = self.strategy_queue.get_nowait()
        except queue.Empty:
            if self.strategy_running or self.strategy_backtesting:
                self.after(200, self._drain_strategy_queue)
            return
        self.strategy_running = False
        self.strategy_backtesting = False
        self._update_strategy_buttons()
        if kind in ('error', 'backtest_error'):
            self.lab_lines.append(f'Error: {payload}')
            what = ('Backtest' if kind == 'backtest_error'
                    else 'Strategy check')
            self.set_status(f'{what} error: {payload}', RED)
            self._show_lab_result(self.load())
            return
        if kind == 'backtest_done':
            self.lab_lines.extend(payload)
            self.set_status('Backtest done — full-window replay '
                            'in the Lab tab.', GREEN)
            self._show_lab_result(self.load())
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
        portfolio = self.load()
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
            self.save(portfolio)
            self.lab_lines.append(f'Error: {e}')
            self.set_status(f'Error: {e}', RED)
            self._show_lab_result(portfolio)
            return
        self.prices[coin] = price
        self.lab_lines.extend(self._strategy_signal_lines(
            record, run, coin, interval, price, signal))
        if signal['action'] == 'hold':
            self.save(portfolio)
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
            if not math.isfinite(dollars) or dollars <= 0:
                self.save(portfolio)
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
            parent=self)
        # Reload: background fills/snapshots during the dialog must
        # not be overwritten by the pre-dialog snapshot.
        _peak = run.get('peak_price')
        portfolio = self.load()
        run = ai_strategy.activate_strategy(portfolio, record, coin,
                                            price)
        if _peak:
            run['peak_price'] = max(run.get('peak_price') or 0, _peak)
        if not approved:
            self.save(portfolio)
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
                portfolio, record, run, coin, signal, price,
                approved_dollars=dollars if signal['action'] == 'buy' else None)
        except ValueError as e:
            self.save(portfolio)
            self.lab_lines.append(f'Error: {e}')
            self.set_status(f'Error: {e}', RED)
            self._show_lab_result(portfolio)
            return
        self.save(portfolio)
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

    # ---------- export / reset / backtest ----------

    def gui_export(self):
        if self._guard():
            return
        try:
            portfolio = self.load()
            held = {c for c, a in portfolio['holdings'].items()
                    if a > 0}
            held |= {o['coin'] for o in portfolio.get('orders', [])
                     if o.get('status') == 'pending'
                     and o.get('reserved_amount', 0) > 0}
            if held - set(self.prices):
                self.set_status(
                    'Prices still loading — wait for the first '
                    'refresh, then export.', RED)
                return
            try:
                history_rows = export_history_csv(portfolio)
                report_rows = export_report_csv(portfolio, self.prices)
                export_xlsx(portfolio, self.prices)
            except OSError as e:
                self.set_status(f'Export failed: {e}', RED)
                return
            self.set_status(
                f'Exported history.csv ({history_rows} trades), '
                f'report.csv ({report_rows} coins), and '
                f'portfolio.xlsx next to the program files.', GREEN)
        finally:
            self._busy = False

    def gui_reset(self):
        if self._guard():
            return
        try:
            if not messagebox.askyesno(
                    'Reset portfolio',
                    f'Start over with ${STARTING_CASH:,} cash?\n\n'
                    'Holdings, history, limit orders, alerts, and '
                    'live strategy runs are erased. Your coin list '
                    'and saved strategies (strategies.json) are '
                    'kept.'):
                return
            portfolio = reset_portfolio(self.load())
            self.save(portfolio)
            self.backtest_lines = []
            self.lab_lines = []
            self.lab_result = None
            self._refresh_saved_strategy_menu(portfolio)
            self.refresh_now()
            self.set_status(f'Portfolio reset to '
                            f'${STARTING_CASH:,.2f}. Coin list kept.',
                            GREEN)
        finally:
            self._busy = False

    def gui_backtest(self):
        coin = self.coin_var.get()
        try:
            fast = int(self.bt_fast_entry.get())
            slow = int(self.bt_slow_entry.get())
        except ValueError:
            self.set_status('Fast/slow must be whole hours.', RED)
            return
        try:
            closes = fetch_ohlc(coin, coin_map=self.coin_map)
            result = backtest_sma(closes, fast=fast, slow=slow)
        except (requests.exceptions.RequestException, KrakenError,
                ValueError) as e:
            self.set_status(f'Backtest failed: {e}', RED)
            return
        self.backtest_lines = format_backtest(coin, result)
        self.show_list(self.load())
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
            self.set_status(f'Backtest failed: {e}', RED)
            return
        self.backtest_lines = format_backtest(coin, result)
        self.show_list(self.load())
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
            self.set_status(f'Sweep failed: {e}', RED)
            return
        self.backtest_lines = format_sweep(coin, results)
        self.show_list(self.load())
        if results:
            fast, slow, return_pct, _trades = results[0]
            self.set_status(f'Sweep done: best {coin} combo '
                            f'{fast}h/{slow}h at {return_pct:+.2f}%.',
                            GREEN)

    # ---------- coin management ----------

    def rebuild_coin_menu(self):
        """Refresh the coin dropdown after the coin list changes."""
        self.coin_map = get_coins(self.load())
        self.coin_menu.configure(values=list(self.coin_map))
        if self.coin_var.get() not in self.coin_map:
            self.coin_var.set(default_coin(self.coin_map))
        self.coin_menu.set(self.coin_var.get())
        if hasattr(self, 'builder_coin'):
            self.builder_coin.configure(values=list(self.coin_map))
            if self.builder_coin.get() not in self.coin_map:
                self.builder_coin.set(default_coin(self.coin_map))

    def _coin_form_symbol(self):
        return self.coin_symbol_entry.get().strip().upper()

    def _after_coin_change(self, message):
        self.chart_cache.clear()
        if hasattr(self, '_chart_retry_after'):
            self._chart_retry_after.clear()
        self.rebuild_coin_menu()
        self.refresh_now()  # stream resubscribes in _apply_refresh
        self.set_view('coins')
        self.set_status(message, GREEN)

    def gui_add_coin(self):
        if self._guard():
            return
        try:
            symbol = self._coin_form_symbol()
            pair = (self.coin_pair_entry.get().strip().upper()
                    or f'{symbol}USD')
            portfolio = self.load()
            if symbol in get_coins(portfolio):
                self.set_status(f'{symbol} is already in your list. '
                                f'Use Update to change its pair.', RED)
                return
            try:
                key, price = resolve_coin_pair(pair)
                symbol, pair, key = add_coin(portfolio, symbol, pair,
                                             key)
            except (requests.exceptions.RequestException, KrakenError,
                    ValueError) as e:
                self.set_status(f'Could not add {symbol} ({pair}): {e}',
                                RED)
                return
            self.save(portfolio)
            self._after_coin_change(
                f'Added {format_coin(symbol, pair, key)} — '
                f'live price {format_price(price)}.')
        finally:
            self._busy = False

    def gui_update_coin(self):
        if self._guard():
            return
        try:
            symbol = self._coin_form_symbol()
            pair = self.coin_pair_entry.get().strip().upper()
            if not pair:
                self.set_status('Enter the new Kraken pair first.', RED)
                return
            portfolio = self.load()
            try:
                key, price = resolve_coin_pair(pair)
                symbol, pair, key = update_coin(portfolio, symbol,
                                                pair, key)
            except (requests.exceptions.RequestException, KrakenError,
                    ValueError) as e:
                self.set_status(f'Could not update {symbol}: {e}', RED)
                return
            self.save(portfolio)
            self._after_coin_change(
                f'Updated {format_coin(symbol, pair, key)} — '
                f'live price {format_price(price)}.')
        finally:
            self._busy = False

    def gui_remove_coin(self):
        if self._guard():
            return
        try:
            symbol = self._coin_form_symbol()
            if not messagebox.askyesno(
                    'Remove coin',
                    f'Remove {symbol} from your coin list?\n'
                    'Past trades stay in history.'):
                return
            portfolio = self.load()
            try:
                symbol, _pair, _key = remove_coin(portfolio, symbol)
            except ValueError as e:
                self.set_status(str(e), RED)
                return
            self.save(portfolio)
            self._after_coin_change(
                f'Removed {symbol}. Past trades stay in history.')
        finally:
            self._busy = False

    def gui_reset_coins(self):
        if self._guard():
            return
        try:
            if not messagebox.askyesno(
                    'Reset coin list',
                    'Reset to the default coin list?'):
                return
            portfolio = self.load()
            try:
                coin_map = reset_coins(portfolio)
            except ValueError as e:
                self.set_status(str(e), RED)
                return
            self.save(portfolio)
            self._after_coin_change(
                f'Coin list reset to the {len(coin_map)} defaults.')
        finally:
            self._busy = False


if __name__ == '__main__':
    app = PaperTradeCTkApp()
    app.mainloop()
