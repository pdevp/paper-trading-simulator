import tkinter as tk

import requests

from paper_trade import (COINS, FEE_RATE, STARTING_CASH, build_report,
                         load_portfolio, save_portfolio,
                         fetch_price, fetch_prices, record_trade)


class PaperTradeApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Paper Trading Simulator")
        self.root.geometry("460x600")
        self.prices = {}  # last known prices, by coin

        # Coin picker + price
        top_frame = tk.Frame(root)
        top_frame.pack(pady=(12, 2))
        self.coin_var = tk.StringVar(value='BTC')
        tk.OptionMenu(top_frame, self.coin_var, *COINS,
                      command=lambda _coin: self.refresh()).grid(row=0, column=0, padx=4)
        self.price_label = tk.Label(top_frame, text="BTC: -", font=("Segoe UI", 16, "bold"))
        self.price_label.grid(row=0, column=1, padx=4)

        button_frame = tk.Frame(root)
        button_frame.pack(pady=(0, 10))
        tk.Button(button_frame, text="Refresh prices", command=self.refresh).grid(row=0, column=0, padx=4)
        tk.Button(button_frame, text="Report", command=self.report).grid(row=0, column=1, padx=4)

        self.cash_label = tk.Label(root, text="Cash: -", font=("Segoe UI", 12))
        self.cash_label.pack()
        self.holdings_label = tk.Label(root, text="", font=("Segoe UI", 12),
                                       justify="center")
        self.holdings_label.pack()
        self.total_label = tk.Label(root, text="Total value: -", font=("Segoe UI", 12))
        self.total_label.pack()
        self.pl_label = tk.Label(root, text="Profit/Loss: -", font=("Segoe UI", 12))
        self.pl_label.pack()

        trade_frame = tk.Frame(root)
        trade_frame.pack(pady=14)
        tk.Label(trade_frame, text="$").grid(row=0, column=0)
        self.amount_entry = tk.Entry(trade_frame, width=12)
        self.amount_entry.grid(row=0, column=1, padx=4)
        tk.Button(trade_frame, text="Buy", width=8, command=self.buy).grid(row=0, column=2, padx=4)
        tk.Button(trade_frame, text="Sell", width=8, command=self.sell).grid(row=0, column=3, padx=4)

        self.status_label = tk.Label(root, text="", fg="gray", wraplength=420)
        self.status_label.pack(pady=6)

        tk.Label(root, text="History", font=("Segoe UI", 11, "bold")).pack(pady=(4, 2))
        self.history_list = tk.Listbox(root, width=62, height=8, font=("Consolas", 9))
        self.history_list.pack(pady=(0, 10))

        self.refresh()

    def set_status(self, text, color):
        self.status_label.config(text=text, fg=color)

    def show_history(self, portfolio):
        self.history_list.delete(0, tk.END)
        history = portfolio.get('history', [])
        if not history:
            self.history_list.insert(tk.END, "No trades yet.")
            return
        for trade in history:
            coin = trade.get('coin', 'BTC')
            amount = trade.get('amount', trade.get('btc', 0))
            fee = trade.get('fee', 0)
            fee_text = f"  (fee ${fee:,.2f})" if fee else ""
            line = (f"{trade['time']}  {trade['type'].upper():4}  "
                    f"${trade['dollars']:,.2f}  {amount:.8f} {coin} @ ${trade['price']:,.2f}{fee_text}")
            self.history_list.insert(tk.END, line)
        self.history_list.see(tk.END)

    def show_portfolio(self, portfolio):
        holdings = {coin: amt for coin, amt in portfolio['holdings'].items() if amt > 0}
        self.cash_label.config(text=f"Cash: ${portfolio['cash']:,.2f}")
        lines = []
        total = portfolio['cash']
        complete = True
        for coin in sorted(holdings):
            amount = holdings[coin]
            if coin in self.prices:
                value = amount * self.prices[coin]
                total += value
                lines.append(f"{coin}: {amount:.8f} = ${value:,.2f}")
            else:
                complete = False
                lines.append(f"{coin}: {amount:.8f}")
        self.holdings_label.config(text="\n".join(lines) if lines else "No coins held.")
        if complete:
            profit = total - STARTING_CASH
            self.total_label.config(text=f"Total value: ${total:,.2f}")
            self.pl_label.config(text=f"Profit/Loss: ${profit:,.2f}",
                                  fg="green" if profit >= 0 else "red")
        else:
            self.total_label.config(text="Total value: -")
            self.pl_label.config(text="Profit/Loss: -", fg="black")
        self.show_history(portfolio)

    def refresh(self):
        portfolio = load_portfolio()
        coin = self.coin_var.get()
        wanted = set(COINS) | set(portfolio['holdings'])
        try:
            self.prices = fetch_prices(sorted(wanted & set(COINS)))
            self.price_label.config(text=f"{coin}: ${self.prices[coin]:,.2f}")
            self.set_status("Prices updated.", "gray")
        except requests.exceptions.RequestException as e:
            self.price_label.config(text=f"{coin}: (price unavailable)")
            self.set_status(f"Error fetching prices: {e}", "red")
        self.show_portfolio(portfolio)

    def report(self):
        portfolio = load_portfolio()
        holdings = {coin: amt for coin, amt in portfolio['holdings'].items() if amt > 0}
        prices = {}
        if holdings:
            try:
                prices = fetch_prices(list(holdings))
                self.prices.update(prices)
            except requests.exceptions.RequestException as e:
                self.set_status(f"Error fetching prices: {e}", "red")
                return
        self.history_list.delete(0, tk.END)
        self.history_list.insert(tk.END, "Profit/Loss report (Refresh restores history)")
        for line in build_report(portfolio, prices):
            self.history_list.insert(tk.END, line)
        self.set_status("Report updated.", "gray")

    def read_amount(self):
        text = self.amount_entry.get().strip()
        try:
            dollars = float(text)
        except ValueError:
            self.set_status(f"Error: '{text}' is not a number of dollars.", "red")
            return None
        if dollars <= 0:
            self.set_status("Error: amount must be more than $0.", "red")
            return None
        return dollars

    def buy(self):
        dollars = self.read_amount()
        if dollars is None:
            return
        coin = self.coin_var.get()
        portfolio = load_portfolio()
        if dollars > portfolio['cash']:
            self.set_status(f"Error: not enough cash. You have ${portfolio['cash']:,.2f}.", "red")
            return
        try:
            price = fetch_price(coin)
        except requests.exceptions.RequestException as e:
            self.set_status(f"Error fetching {coin} price: {e}", "red")
            return
        self.prices[coin] = price
        fee = dollars * FEE_RATE
        amount = (dollars - fee) / price
        portfolio['cash'] -= dollars
        portfolio['holdings'][coin] = portfolio['holdings'].get(coin, 0) + amount
        record_trade(portfolio, 'buy', coin, dollars, amount, price, fee)
        save_portfolio(portfolio)
        self.price_label.config(text=f"{coin}: ${price:,.2f}")
        self.show_portfolio(portfolio)
        self.set_status(f"Bought {amount:.8f} {coin} for ${dollars:,.2f} at ${price:,.2f} (fee ${fee:,.2f}).", "green")

    def sell(self):
        dollars = self.read_amount()
        if dollars is None:
            return
        coin = self.coin_var.get()
        portfolio = load_portfolio()
        try:
            price = fetch_price(coin)
        except requests.exceptions.RequestException as e:
            self.set_status(f"Error fetching {coin} price: {e}", "red")
            return
        held = portfolio['holdings'].get(coin, 0)
        if dollars > held * price:
            self.set_status(f"Error: not enough {coin}. You have ${held * price:,.2f} worth.", "red")
            return
        self.prices[coin] = price
        fee = dollars * FEE_RATE
        amount = dollars / price
        portfolio['cash'] += dollars - fee
        portfolio['holdings'][coin] = held - amount
        record_trade(portfolio, 'sell', coin, dollars, amount, price, fee)
        save_portfolio(portfolio)
        self.price_label.config(text=f"{coin}: ${price:,.2f}")
        self.show_portfolio(portfolio)
        self.set_status(f"Sold {amount:.8f} {coin} for ${dollars:,.2f} at ${price:,.2f} (fee ${fee:,.2f}).", "green")


if __name__ == '__main__':
    root = tk.Tk()
    app = PaperTradeApp(root)
    root.mainloop()
