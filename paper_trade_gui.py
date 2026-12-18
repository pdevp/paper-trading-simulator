import tkinter as tk

import requests

from paper_trade import load_portfolio, save_portfolio, fetch_price, record_trade

STARTING_CASH = 10000


class PaperTradeApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Paper Trading Simulator")
        self.root.geometry("430x540")
        self.price = None  # last known BTC price

        self.price_label = tk.Label(root, text="BTC: -", font=("Segoe UI", 16, "bold"))
        self.price_label.pack(pady=(12, 2))

        tk.Button(root, text="Refresh price", command=self.refresh).pack(pady=(0, 10))

        self.cash_label = tk.Label(root, text="Cash: -", font=("Segoe UI", 12))
        self.cash_label.pack()
        self.btc_label = tk.Label(root, text="BTC: -", font=("Segoe UI", 12))
        self.btc_label.pack()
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

        self.status_label = tk.Label(root, text="", fg="gray", wraplength=390)
        self.status_label.pack(pady=6)

        tk.Label(root, text="History", font=("Segoe UI", 11, "bold")).pack(pady=(4, 2))
        self.history_list = tk.Listbox(root, width=58, height=8, font=("Consolas", 9))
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
            line = (f"{trade['time']}  {trade['type'].upper():4}  "
                    f"${trade['dollars']:,.2f}  {trade['btc']:.8f} BTC @ ${trade['price']:,.2f}")
            self.history_list.insert(tk.END, line)
        self.history_list.see(tk.END)

    def show_portfolio(self, portfolio):
        btc = portfolio['holdings'].get('BTC', 0)
        self.cash_label.config(text=f"Cash: ${portfolio['cash']:,.2f}")
        if self.price is not None:
            value = btc * self.price
            total = portfolio['cash'] + value
            profit = total - STARTING_CASH
            self.btc_label.config(text=f"BTC: {btc:.8f} = ${value:,.2f}")
            self.total_label.config(text=f"Total value: ${total:,.2f}")
            self.pl_label.config(text=f"Profit/Loss: ${profit:,.2f}",
                                  fg="green" if profit >= 0 else "red")
        else:
            self.btc_label.config(text=f"BTC: {btc:.8f}")
            self.total_label.config(text="Total value: -")
            self.pl_label.config(text="Profit/Loss: -", fg="black")
        self.show_history(portfolio)

    def refresh(self):
        portfolio = load_portfolio()
        try:
            self.price = fetch_price()
            self.price_label.config(text=f"BTC: ${self.price:,.2f}")
            self.set_status("Price updated.", "gray")
        except requests.exceptions.RequestException as e:
            self.price_label.config(text="BTC: (price unavailable)")
            self.set_status(f"Error fetching Bitcoin price: {e}", "red")
        self.show_portfolio(portfolio)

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
        portfolio = load_portfolio()
        if dollars > portfolio['cash']:
            self.set_status(f"Error: not enough cash. You have ${portfolio['cash']:,.2f}.", "red")
            return
        try:
            price = fetch_price()
        except requests.exceptions.RequestException as e:
            self.set_status(f"Error fetching Bitcoin price: {e}", "red")
            return
        self.price = price
        btc = dollars / price
        portfolio['cash'] -= dollars
        portfolio['holdings']['BTC'] = portfolio['holdings'].get('BTC', 0) + btc
        record_trade(portfolio, 'buy', dollars, btc, price)
        save_portfolio(portfolio)
        self.price_label.config(text=f"BTC: ${price:,.2f}")
        self.show_portfolio(portfolio)
        self.set_status(f"Bought {btc:.8f} BTC for ${dollars:,.2f} at ${price:,.2f}.", "green")

    def sell(self):
        dollars = self.read_amount()
        if dollars is None:
            return
        portfolio = load_portfolio()
        try:
            price = fetch_price()
        except requests.exceptions.RequestException as e:
            self.set_status(f"Error fetching Bitcoin price: {e}", "red")
            return
        btc_held = portfolio['holdings'].get('BTC', 0)
        if dollars > btc_held * price:
            self.set_status(f"Error: not enough BTC. You have ${btc_held * price:,.2f} worth.", "red")
            return
        self.price = price
        btc = dollars / price
        portfolio['cash'] += dollars
        portfolio['holdings']['BTC'] = btc_held - btc
        record_trade(portfolio, 'sell', dollars, btc, price)
        save_portfolio(portfolio)
        self.price_label.config(text=f"BTC: ${price:,.2f}")
        self.show_portfolio(portfolio)
        self.set_status(f"Sold {btc:.8f} BTC for ${dollars:,.2f} at ${price:,.2f}.", "green")


if __name__ == '__main__':
    root = tk.Tk()
    app = PaperTradeApp(root)
    root.mainloop()