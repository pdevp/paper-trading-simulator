"""Tests for paper_trade.py. No network needed: prices are passed in.

Run with:  python -m unittest test_paper_trade -v
"""

import json
import os
import tempfile
import unittest

import paper_trade as pt


def fresh_portfolio():
    return pt.normalize_portfolio({'cash': 10000, 'holdings': {}})


class TestFormatPrice(unittest.TestCase):
    def test_large_price(self):
        self.assertEqual(pt.format_price(46747.3), '$46,747.30')

    def test_small_price(self):
        self.assertEqual(pt.format_price(0.134), '$0.1340')

    def test_sub_cent_price(self):
        self.assertEqual(pt.format_price(0.00000332), '$0.00000332')


class TestMarketTrades(unittest.TestCase):
    def test_buy_charges_fee(self):
        portfolio = fresh_portfolio()
        amount, fee = pt.apply_buy(portfolio, 'ETH', 100, 50)
        self.assertAlmostEqual(fee, 0.26)
        self.assertAlmostEqual(amount, 99.74 / 50)
        self.assertAlmostEqual(portfolio['cash'], 9900)
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 99.74 / 50)
        self.assertEqual(portfolio['history'][0]['type'], 'buy')
        self.assertEqual(portfolio['history'][0]['source'], 'market')

    def test_buy_more_than_cash_fails(self):
        portfolio = fresh_portfolio()
        with self.assertRaises(ValueError):
            pt.apply_buy(portfolio, 'ETH', 10001, 50)
        self.assertEqual(portfolio['cash'], 10000)
        self.assertEqual(portfolio['history'], [])

    def test_sell_charges_fee(self):
        portfolio = fresh_portfolio()
        portfolio['holdings']['ETH'] = 2.0
        amount, fee = pt.apply_sell(portfolio, 'ETH', 50, 50)
        self.assertAlmostEqual(amount, 1.0)
        self.assertAlmostEqual(fee, 0.13)
        self.assertAlmostEqual(portfolio['cash'], 10049.87)
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 1.0)

    def test_sell_more_than_held_fails(self):
        portfolio = fresh_portfolio()
        portfolio['holdings']['ETH'] = 1.0
        with self.assertRaises(ValueError):
            pt.apply_sell(portfolio, 'ETH', 100, 50)  # only $50 worth held


class TestLimitBuy(unittest.TestCase):
    def test_reserves_cash_and_fills_at_limit(self):
        portfolio = fresh_portfolio()
        order = pt.place_limit_order(portfolio, 'buy', 'ETH', 100, 40)
        self.assertAlmostEqual(portfolio['cash'], 9900)  # reserved
        self.assertAlmostEqual(pt.reserved_cash(portfolio), 100)

        # Price still above the limit: nothing happens.
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 45}), [])
        self.assertEqual(order['status'], 'pending')

        # Price reaches the limit: fills, cash is not deducted twice.
        events = pt.process_orders(portfolio, {'ETH': 40})
        self.assertEqual(len(events), 1)
        self.assertEqual(order['status'], 'filled')
        self.assertAlmostEqual(portfolio['cash'], 9900)
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 99.74 / 40)
        self.assertEqual(portfolio['history'][0]['source'], 'limit')

    def test_cancel_refunds_cash(self):
        portfolio = fresh_portfolio()
        order = pt.place_limit_order(portfolio, 'buy', 'ETH', 100, 40)
        pt.cancel_order(portfolio, order['id'])
        self.assertEqual(order['status'], 'cancelled')
        self.assertAlmostEqual(portfolio['cash'], 10000)
        # A cancelled order never fills, even at a great price.
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 1}), [])
        self.assertNotIn('ETH', portfolio['holdings'])

    def test_cannot_reserve_more_than_cash(self):
        portfolio = fresh_portfolio()
        pt.place_limit_order(portfolio, 'buy', 'ETH', 9000, 40)
        with self.assertRaises(ValueError):
            pt.place_limit_order(portfolio, 'buy', 'BTC', 2000, 40000)


class TestLimitSell(unittest.TestCase):
    def test_reserves_coin_and_returns_leftover_on_fill(self):
        portfolio = fresh_portfolio()
        portfolio['holdings']['ETH'] = 2.0
        order = pt.place_limit_order(portfolio, 'sell', 'ETH', 50, 40)
        # $50 at the $40 limit needs 1.25 ETH set aside.
        self.assertAlmostEqual(order['reserved_amount'], 1.25)
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 0.75)
        self.assertAlmostEqual(pt.reserved_amount(portfolio, 'ETH'), 1.25)

        # Price below the limit: nothing happens.
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 39}), [])

        # Fills at $50: only 1.0 ETH is sold, 0.25 comes back.
        events = pt.process_orders(portfolio, {'ETH': 50})
        self.assertEqual(len(events), 1)
        self.assertEqual(order['status'], 'filled')
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 1.0)
        self.assertAlmostEqual(portfolio['cash'], 10049.87)

    def test_cancel_returns_coin(self):
        portfolio = fresh_portfolio()
        portfolio['holdings']['ETH'] = 2.0
        order = pt.place_limit_order(portfolio, 'sell', 'ETH', 50, 40)
        pt.cancel_order(portfolio, order['id'])
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 2.0)

    def test_cannot_sell_more_than_held(self):
        portfolio = fresh_portfolio()
        portfolio['holdings']['ETH'] = 1.0
        with self.assertRaises(ValueError):
            pt.place_limit_order(portfolio, 'sell', 'ETH', 100, 40)


class TestPriceAlerts(unittest.TestCase):
    def test_above_alert_triggers_once(self):
        portfolio = fresh_portfolio()
        alert = pt.place_alert(portfolio, 'ETH', 'above', 4000)
        self.assertEqual(pt.process_alerts(portfolio, {'ETH': 3999}), [])
        events = pt.process_alerts(portfolio, {'ETH': 4000})
        self.assertEqual(len(events), 1)
        self.assertEqual(alert['status'], 'triggered')
        # It does not fire again on the next check.
        self.assertEqual(pt.process_alerts(portfolio, {'ETH': 4100}), [])

    def test_below_alert(self):
        portfolio = fresh_portfolio()
        pt.place_alert(portfolio, 'BTC', 'below', 40000)
        self.assertEqual(len(pt.process_alerts(portfolio, {'BTC': 39000})), 1)

    def test_delete_alert(self):
        portfolio = fresh_portfolio()
        alert = pt.place_alert(portfolio, 'ETH', 'above', 4000)
        pt.delete_alert(portfolio, alert['id'])
        self.assertEqual(portfolio['alerts'], [])
        with self.assertRaises(ValueError):
            pt.delete_alert(portfolio, alert['id'])


class TestReportAndFiles(unittest.TestCase):
    def test_report_counts_reserved_coin_as_held(self):
        portfolio = fresh_portfolio()
        pt.apply_buy(portfolio, 'ETH', 100, 50)
        pt.place_limit_order(portfolio, 'sell', 'ETH', 50, 60)
        lines = pt.build_report(portfolio, {'ETH': 60})
        # Still owns all 1.9948 ETH, worth $119.69 at $60.
        self.assertIn('held $119.69', lines[0])

    def test_old_portfolio_file_gets_new_keys(self):
        portfolio = pt.normalize_portfolio({'cash': 9950,
                                            'holdings': {'BTC': 0.001}})
        self.assertEqual(portfolio['history'], [])
        self.assertEqual(portfolio['orders'], [])
        self.assertEqual(portfolio['alerts'], [])
        self.assertEqual(portfolio['next_order_id'], 1)

    def test_save_and_load_round_trip(self):
        portfolio = fresh_portfolio()
        pt.place_limit_order(portfolio, 'buy', 'ETH', 100, 40)
        pt.place_alert(portfolio, 'ETH', 'above', 4000)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'portfolio.json')
            pt.save_portfolio(portfolio, path)
            with open(path) as f:
                json.load(f)  # valid JSON on disk
            loaded = pt.load_portfolio(path)
        self.assertEqual(len(loaded['orders']), 1)
        self.assertEqual(len(loaded['alerts']), 1)
        self.assertAlmostEqual(loaded['cash'], 9900)


class TestParsing(unittest.TestCase):
    def test_parse_limit_args(self):
        self.assertEqual(pt.parse_limit_args(['buy', 'ETH', '100', '3000']),
                         ('buy', 'ETH', 100.0, 3000.0))
        self.assertEqual(pt.parse_limit_args(['sell', '50', '90000']),
                         ('sell', 'BTC', 50.0, 90000.0))
        self.assertIsNone(pt.parse_limit_args(['buy', 'ETH', '100']))

    def test_parse_alert_args(self):
        self.assertEqual(pt.parse_alert_args(['ETH', 'above', '4000']),
                         ('ETH', 'above', 4000.0))
        self.assertEqual(pt.parse_alert_args(['below', '40000']),
                         ('BTC', 'below', 40000.0))
        self.assertIsNone(pt.parse_alert_args(['ETH', 'near', '4000']))


if __name__ == '__main__':
    unittest.main()
