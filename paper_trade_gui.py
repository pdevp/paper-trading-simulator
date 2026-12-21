import tkinter as tk
from tkinter import ttk

import requests

from paper_trade import (COINS, STARTING_CASH, apply_buy, apply_sell,
                         build_report, cancel_order, coin_stats, delete_alert,
                         fetch_ohlc, fetch_price, fetch_tickers, format_alert,
                         format_order, format_price, load_portfolio,
                         place_alert, place_limit_order,
                         process_orders_and_alerts, reserved_amount,
                         reserved_cash, save_portfolio)

# Dark theme palette
BG = "#1e1e2e"
PANEL = "#282840"
FG = "#e6e6f0"
MUTED = "#9a9ab0"
GREEN = "#4ade80"
RED = "#f87171"
ACCENT = "#7c6ff0"

REFRESH_MS = 30_000  # auto-refresh prices every 30 seconds


class PaperTradeApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Paper Trading Simulator")
        self.root.geometry("760x960")
        self.root.configure(bg=BG)
        self.prices = {}
        self.tickers = {}
        self.chart_range = 168  # hours shown: 24, 168 (7d), 720 (30d)
        self.chart_cache = {}
        self.view = 'history'  # history | report | orders | alerts
        self.list_items = []  # (kind, id) per listbox line, for double-click

        style = ttk.Style()
        style.theme_use('clam')
        style.configure('Treeview', background=PANEL, fieldbackground=PANEL,
                        foreground=FG, rowheight=24, font=("Segoe UI", 10))
        style.configure('Treeview.Heading', background=BG, foreground=MUTED,
                        font=("Segoe UI", 10, "bold"))
        style.map('Treeview', background=[('selected', ACCENT)])

        # --- Header: total value + profit/loss ---
        header = tk.Frame(root, bg=BG)
        header.pack(fill='x', padx=16, pady=(14, 4))
        tk.Label(header, text="Portfolio value", bg=BG, fg=MUTED,
                 font=("Segoe UI", 10)).pack(anchor='w')
        self.total_label = tk.Label(header, text="$-", bg=BG, fg=FG,
                                    font=("Segoe UI", 26, "bold"))
        self.total_label.pack(anchor='w')
        self.pl_label = tk.Label(header, text="", bg=BG, fg=MUTED,
                                 font=("Segoe UI", 12))
        self.pl_label.pack(anchor='w')
        self.cash_label = tk.Label(header, text="", bg=BG, fg=MUTED,
                                   font=("Segoe UI", 11))
        self.cash_label.pack(anchor='w', pady=(2, 0))

        # --- Holdings table ---
        tk.Label(root, text="Holdings", bg=BG, fg=FG,
                 font=("Segoe UI", 12, "bold")).pack(anchor='w', padx=16, pady=(12, 4))
        columns = ('coin', 'amount', 'price', 'change', 'value', 'pl')
        self.table = ttk.Treeview(root, columns=columns, show='headings', height=5)
        self.table.tag_configure('up', foreground=GREEN)
        self.table.tag_configure('down', foreground=RED)
        for col, title, width in [('coin', 'Coin', 70), ('amount', 'Amount', 150),
                                  ('price', 'Price', 110), ('change', '24h', 90),
                                  ('value', 'Value', 110), ('pl', 'P/L', 110)]:
            self.table.heading(col, text=title)
            self.table.column(col, width=width, anchor='e' if col != 'coin' else 'w')
        self.table.pack(fill='x', padx=16)
        self.table.bind('<<TreeviewSelect>>', self.on_table_select)

        # --- Trade panel ---
        trade = tk.Frame(root, bg=PANEL)
        trade.pack(fill='x', padx=16, pady=14)
        inner = tk.Frame(trade, bg=PANEL)
        inner.pack(pady=10)
        self.coin_var = tk.StringVar(value='BTC')
        coin_menu = tk.OptionMenu(inner, self.coin_var, *COINS,
                                  command=lambda _c: (self.show_selected_price(), self.draw_chart()))
        coin_menu.config(bg=BG, fg=FG, activebackground=ACCENT,
                         font=("Segoe UI", 11), highlightthickness=0)
        coin_menu.grid(row=0, column=0, padx=4)
        self.price_label = tk.Label(inner, text="-", bg=PANEL, fg=FG,
                                    font=("Segoe UI", 13, "bold"), width=22)
        self.price_label.grid(row=0, column=1, padx=4)
        tk.Label(inner, text="$", bg=PANEL, fg=FG,
                 font=("Segoe UI", 12)).grid(row=0, column=2)
        self.amount_entry = tk.Entry(inner, width=12, font=("Segoe UI", 12),
                                     bg=BG, fg=FG, insertbackground=FG)
        self.amount_entry.grid(row=0, column=3, padx=4)
        tk.Button(inner, text="Buy", width=8, command=self.buy, bg=GREEN,
                  fg="#10240f", font=("Segoe UI", 11, "bold"),
                  relief='flat').grid(row=0, column=4, padx=4)
        tk.Button(inner, text="Sell", width=8, command=self.sell, bg=RED,
                  fg="#2b0f0f", font=("Segoe UI", 11, "bold"),
                  relief='flat').grid(row=0, column=5, padx=4)
        quick = tk.Frame(trade, bg=PANEL)
        quick.pack(pady=(0, 6))
        tk.Label(quick, text="Quick:", bg=PANEL, fg=MUTED).pack(side='left', padx=4)
        for dollars in (25, 100, 500, 1000):
            tk.Button(quick, text=f"${dollars}", bg=BG, fg=FG, relief='flat',
                      command=lambda d=dollars: self.set_amount(d)).pack(side='left', padx=2)
        # Limit orders + price alerts share one target-price box.
        # Limit Buy/Sell use the $ amount above; alerts only use the target.
        target = tk.Frame(trade, bg=PANEL)
        target.pack(pady=(0, 10))
        tk.Label(target, text="Target $", bg=PANEL, fg=FG,
                 font=("Segoe UI", 11)).pack(side='left', padx=4)
        self.target_entry = tk.Entry(target, width=12, font=("Segoe UI", 12),
                                     bg=BG, fg=FG, insertbackground=FG)
        self.target_entry.pack(side='left', padx=4)
        for text, command in [('Limit Buy', lambda: self.limit_order('buy')),
                              ('Limit Sell', lambda: self.limit_order('sell')),
                              ('Alert Above', lambda: self.price_alert('above')),
                              ('Alert Below', lambda: self.price_alert('below'))]:
            tk.Button(target, text=text, command=command, bg=BG, fg=FG,
                      font=("Segoe UI", 10, "bold"), relief='flat',
                      padx=6).pack(side='left', padx=2)

        # --- Price chart ---
        chart_head = tk.Frame(root, bg=BG)
        chart_head.pack(fill='x', padx=16)
        self.chart_title = tk.Label(chart_head, text="Price chart", bg=BG, fg=FG,
                                    font=("Segoe UI", 12, "bold"))
        self.chart_title.pack(side='left')
        self.range_btns = {}
        for label, hours in [('24H', 24), ('7D', 168), ('30D', 720)]:
            btn = tk.Button(chart_head, text=label, relief='flat',
                            command=lambda h=hours: self.set_range(h))
            btn.pack(side='right', padx=2)
            self.range_btns[hours] = btn
        self.chart = tk.Canvas(root, height=170, bg=PANEL,
                               highlightthickness=0)
        self.chart.pack(fill='x', padx=16, pady=(4, 12))
        self.chart.bind('<Configure>', lambda _e: self.draw_chart())

        # --- History / Report toggle + list ---
        toggle = tk.Frame(root, bg=BG)
        toggle.pack(fill='x', padx=16)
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
        self.alerts_btn.pack(side='left')
        tk.Button(toggle, text="Refresh now", relief='flat', bg=BG, fg=MUTED,
                  command=self.refresh).pack(side='right')

        list_frame = tk.Frame(root, bg=BG)
        list_frame.pack(fill='both', expand=True, padx=16, pady=(6, 4))
        scrollbar = tk.Scrollbar(list_frame)
        scrollbar.pack(side='right', fill='y')
        self.listbox = tk.Listbox(list_frame, font=("Consolas", 9), bg=PANEL,
                                  fg=FG, relief='flat', highlightthickness=0,
                                  yscrollcommand=scrollbar.set)
        self.listbox.pack(side='left', fill='both', expand=True)
        scrollbar.config(command=self.listbox.yview)
        # Double-click a pending order to cancel it, an alert to delete it.
        self.listbox.bind('<Double-Button-1>', self.on_list_double_click)

        self.status_label = tk.Label(root, text="", bg=BG, fg=MUTED,
                                     font=("Segoe UI", 10), anchor='w')
        self.status_label.pack(fill='x', padx=16, pady=(2, 10))

        self.refresh()
        self.root.after(REFRESH_MS, self.auto_refresh)

    # ---------- helpers ----------

    def set_status(self, text, color=MUTED):
        self.status_label.config(text=text, fg=color)

    def set_amount(self, dollars):
        self.amount_entry.delete(0, tk.END)
        self.amount_entry.insert(0, str(dollars))

    def set_view(self, view):
        self.view = view
        self.show_list(load_portfolio())

    def on_table_select(self, _event):
        selected = self.table.selection()
        if selected:
            coin = self.table.item(selected[0])['values'][0]
            if coin in COINS:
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
        for coin in COINS:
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
        self.show_list(portfolio)

    def show_list(self, portfolio):
        for view, btn in [('history', self.history_btn),
                          ('report', self.report_btn),
                          ('orders', self.orders_btn),
                          ('alerts', self.alerts_btn)]:
            btn.config(bg=ACCENT if self.view == view else PANEL, fg=FG)
        self.listbox.delete(0, tk.END)
        self.list_items = []
        if self.view == 'report':
            prices = {c: self.prices[c] for c in COINS if c in self.prices}
            for line in build_report(portfolio, prices):
                self.listbox.insert(tk.END, line)
                self.list_items.append(None)
            return
        if self.view == 'orders':
            orders = portfolio.get('orders', [])
            if not orders:
                self.listbox.insert(tk.END, "No limit orders yet. "
                                    "Set a target price and click Limit Buy/Sell.")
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
            source_text = "  [limit]" if trade.get('source') == 'limit' else ""
            self.listbox.insert(
                tk.END,
                f"{trade['time']}  {trade['type'].upper():4}  "
                f"${trade['dollars']:,.2f}  {amount:.8f} {coin} "
                f"@ {format_price(trade['price'])}{fee_text}{source_text}")
            self.list_items.append(None)
        self.listbox.see(tk.END)

    def on_list_double_click(self, _event):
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
            self.tickers = fetch_tickers(list(COINS))
            self.prices = {coin: t['price'] for coin, t in self.tickers.items()}
            # The GUI is the engine: every refresh checks limit orders
            # and price alerts against the fresh prices.
            events = process_orders_and_alerts(portfolio, self.prices)
            if events:
                save_portfolio(portfolio)
            self.set_status("Prices updated. Auto-refresh every 30s.")
        except requests.exceptions.RequestException as e:
            self.set_status(f"Error fetching prices: {e}", RED)
        self.show_portfolio(portfolio)
        if events:
            self.root.bell()
            self.set_status('  '.join(events), GREEN)

    def set_range(self, hours):
        self.chart_range = hours
        self.draw_chart()

    def draw_chart(self):
        coin = self.coin_var.get()
        for hours, btn in self.range_btns.items():
            btn.config(bg=ACCENT if hours == self.chart_range else PANEL, fg=FG)
        self.chart_title.config(text=f"{coin} price chart")
        canvas = self.chart
        canvas.delete('all')
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 50:
            return
        if coin not in self.chart_cache:
            try:
                self.chart_cache[coin] = fetch_ohlc(coin)
            except (requests.exceptions.RequestException, KeyError) as e:
                canvas.create_text(width // 2, height // 2, fill=MUTED,
                                   text=f"Chart unavailable: {e}")
                return
        closes = self.chart_cache[coin][-self.chart_range:]
        if len(closes) < 2:
            return
        low, high = min(closes), max(closes)
        span = (high - low) or 1
        pad_x, pad_top, pad_bottom = 8, 18, 18
        points = []
        for i, close in enumerate(closes):
            x = pad_x + i * (width - 2 * pad_x) / (len(closes) - 1)
            y = pad_top + (high - close) / span * (height - pad_top - pad_bottom)
            points.extend([x, y])
        color = GREEN if closes[-1] >= closes[0] else RED
        # filled area under the line
        area = points + [width - pad_x, height - pad_bottom,
                         pad_x, height - pad_bottom]
        canvas.create_polygon(area, fill="#2e2e4a", outline="")
        canvas.create_line(points, fill=color, width=2, smooth=True)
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
            target = float(text)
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
            price = fetch_price(coin)
        except requests.exceptions.RequestException as e:
            self.set_status(f"Error fetching {coin} price: {e}", RED)
            return
        self.prices[coin] = price
        try:
            amount, fee = apply_buy(portfolio, coin, dollars, price)
        except ValueError as e:
            self.set_status(f"Error: {e}", RED)
            return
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
            price = fetch_price(coin)
        except requests.exceptions.RequestException as e:
            self.set_status(f"Error fetching {coin} price: {e}", RED)
            return
        self.prices[coin] = price
        try:
            amount, fee = apply_sell(portfolio, coin, dollars, price)
        except ValueError as e:
            self.set_status(f"Error: {e}", RED)
            return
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


if __name__ == '__main__':
    root = tk.Tk()
    app = PaperTradeApp(root)
    root.mainloop()
