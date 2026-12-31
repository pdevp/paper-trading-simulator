"""Tests for paper_trade.py. No network needed: prices are passed in.

Run with:  python -m unittest test_paper_trade -v
"""

import json
import os
import tempfile
import importlib.util
import unittest
import zipfile
from unittest.mock import Mock, patch

import paper_trade as pt


def fresh_portfolio():
    return pt.normalize_portfolio({'cash': 10000, 'holdings': {}})


class StrategiesFileMixin:
    """Point PAPER_TRADE_STRATEGIES at a fresh temp file per test,
    so CLI/GUI strategy storage never touches the repo's real
    strategies.json."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.strategies_path = os.path.join(tmp.name, 'strategies.json')
        env = patch.dict(os.environ,
                         {'PAPER_TRADE_STRATEGIES': self.strategies_path})
        env.start()
        self.addCleanup(env.stop)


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


class TestCoinManagement(unittest.TestCase):
    def test_old_portfolio_gets_default_coins(self):
        portfolio = pt.normalize_portfolio({'cash': 9950, 'holdings': {}})
        self.assertEqual(len(pt.get_coins(portfolio)), 14)
        self.assertEqual(pt.get_coins(portfolio)['BTC'], ('XBTUSD', 'XXBTZUSD'))

    def test_add_coin_defaults_pair_and_key(self):
        portfolio = fresh_portfolio()
        symbol, pair, key = pt.add_coin(portfolio, 'pepe')
        self.assertEqual((symbol, pair, key), ('PEPE', 'PEPEUSD', 'PEPEUSD'))
        self.assertIn('PEPE', pt.get_coins(portfolio))

    def test_add_existing_coin_fails(self):
        portfolio = fresh_portfolio()
        with self.assertRaises(ValueError):
            pt.add_coin(portfolio, 'ETH')

    def test_add_invalid_symbol_fails(self):
        portfolio = fresh_portfolio()
        with self.assertRaises(ValueError):
            pt.add_coin(portfolio, 'not a coin!')

    def test_update_coin_pair_and_key(self):
        portfolio = fresh_portfolio()
        pt.update_coin(portfolio, 'DOGE', 'DOGEUSD', 'XDGUSD')
        self.assertEqual(pt.get_coins(portfolio)['DOGE'], ('DOGEUSD', 'XDGUSD'))
        with self.assertRaises(ValueError):
            pt.update_coin(portfolio, 'PEPE', 'PEPEUSD', 'PEPEUSD')

    def test_remove_coin(self):
        portfolio = fresh_portfolio()
        pt.add_coin(portfolio, 'PEPE')
        pt.remove_coin(portfolio, 'PEPE')
        self.assertNotIn('PEPE', pt.get_coins(portfolio))

    def test_cannot_remove_held_coin(self):
        portfolio = fresh_portfolio()
        portfolio['holdings']['ETH'] = 0.5
        with self.assertRaises(ValueError):
            pt.remove_coin(portfolio, 'ETH')
        self.assertIn('ETH', pt.get_coins(portfolio))

    def test_cannot_remove_coin_with_pending_order_or_alert(self):
        portfolio = fresh_portfolio()
        pt.add_coin(portfolio, 'PEPE')
        pt.place_alert(portfolio, 'PEPE', 'above', 1)
        with self.assertRaises(ValueError):
            pt.remove_coin(portfolio, 'PEPE')

        portfolio = fresh_portfolio()
        pt.add_coin(portfolio, 'PEPE')
        pt.place_limit_order(portfolio, 'buy', 'PEPE', 25, 0.000001)
        with self.assertRaises(ValueError):
            pt.remove_coin(portfolio, 'PEPE')

    def test_cannot_remove_last_coin(self):
        portfolio = fresh_portfolio()
        portfolio['coins'] = {'BTC': ['XBTUSD', 'XXBTZUSD']}
        with self.assertRaises(ValueError):
            pt.remove_coin(portfolio, 'BTC')

    def test_reset_coins_restores_defaults(self):
        portfolio = fresh_portfolio()
        pt.add_coin(portfolio, 'PEPE')
        pt.remove_coin(portfolio, 'UNI')
        coin_map = pt.reset_coins(portfolio)
        self.assertEqual(len(coin_map), 14)
        self.assertIn('UNI', coin_map)
        self.assertNotIn('PEPE', coin_map)

    def test_reset_blocked_when_custom_coin_held(self):
        portfolio = fresh_portfolio()
        pt.add_coin(portfolio, 'PEPE')
        portfolio['holdings']['PEPE'] = 1000
        with self.assertRaises(ValueError):
            pt.reset_coins(portfolio)
        self.assertIn('PEPE', pt.get_coins(portfolio))

    def test_custom_coin_is_tradeable_and_parseable(self):
        portfolio = fresh_portfolio()
        pt.add_coin(portfolio, 'PEPE')
        coin_map = pt.get_coins(portfolio)
        self.assertEqual(pt.parse_trade_args(['PEPE', '25'], 'buy', coin_map),
                         ('PEPE', 25.0))
        amount, _fee = pt.apply_buy(portfolio, 'PEPE', 25, 0.00001)
        self.assertGreater(amount, 0)
        self.assertGreater(portfolio['holdings']['PEPE'], 0)

    def test_resolve_coin_pair_discovers_reply_key(self):
        fake = Mock()
        fake.json.return_value = {
            'error': [],
            'result': {'XDGUSD': {'c': ['0.1234', '1']}},
        }
        with patch.object(pt.requests, 'get', return_value=fake):
            key, price = pt.resolve_coin_pair('DOGEUSD')
        self.assertEqual(key, 'XDGUSD')
        self.assertAlmostEqual(price, 0.1234)

    def test_resolve_coin_pair_unknown_pair_raises(self):
        fake = Mock()
        fake.json.return_value = {'error': ['EQuery:Unknown asset pair'],
                                  'result': {}}
        with patch.object(pt.requests, 'get', return_value=fake):
            with self.assertRaises(pt.KrakenError):
                pt.resolve_coin_pair('NOPEUSD')

    def test_coins_survive_save_and_load(self):
        portfolio = fresh_portfolio()
        pt.add_coin(portfolio, 'PEPE')
        pt.remove_coin(portfolio, 'UNI')
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'portfolio.json')
            pt.save_portfolio(portfolio, path)
            loaded = pt.load_portfolio(path)
        self.assertIn('PEPE', pt.get_coins(loaded))
        self.assertNotIn('UNI', pt.get_coins(loaded))



class TestAllocation(unittest.TestCase):
    def test_cash_and_coins_sorted_with_percents(self):
        portfolio = fresh_portfolio()
        portfolio['cash'] = 9000
        portfolio['holdings'] = {'BTC': 0.01, 'ETH': 0.2}
        slices = pt.allocation(portfolio, {'BTC': 50000, 'ETH': 2500})
        self.assertEqual([label for label, _v, _p in slices],
                         ['Cash', 'BTC', 'ETH'])
        self.assertAlmostEqual(slices[0][1], 9000)
        self.assertAlmostEqual(slices[1][1], 500)
        self.assertAlmostEqual(sum(p for _l, _v, p in slices), 100.0)

    def test_reserved_cash_and_coin_count(self):
        portfolio = fresh_portfolio()
        portfolio['cash'] = 9725
        pt.place_limit_order(portfolio, 'buy', 'ETH', 25, 100)
        portfolio['holdings'] = {'BTC': 0.01}
        pt.place_limit_order(portfolio, 'sell', 'BTC', 250, 60000)
        slices = dict((label, value) for label, value, _p
                      in pt.allocation(portfolio, {'BTC': 50000}))
        self.assertAlmostEqual(slices['Cash'], 9725)
        self.assertAlmostEqual(slices['BTC'], 500)

    def test_all_cash_is_one_slice(self):
        slices = pt.allocation(fresh_portfolio(), {})
        self.assertEqual(len(slices), 1)
        self.assertEqual(slices[0][0], 'Cash')
        self.assertAlmostEqual(slices[0][2], 100.0)


class TestResetAndExport(unittest.TestCase):
    def test_reset_keeps_coins_clears_everything_else(self):
        portfolio = fresh_portfolio()
        pt.add_coin(portfolio, 'PEPE', 'PEPEUSD', 'PEPEUSD')
        pt.apply_buy(portfolio, 'BTC', 100, 50000)
        pt.place_limit_order(portfolio, 'buy', 'ETH', 25, 100)
        pt.place_alert(portfolio, 'BTC', 'above', 60000)
        pt.reset_portfolio(portfolio)
        self.assertEqual(portfolio['cash'], pt.STARTING_CASH)
        self.assertEqual(portfolio['holdings'], {})
        self.assertEqual(portfolio['history'], [])
        self.assertEqual(portfolio['orders'], [])
        self.assertEqual(portfolio['alerts'], [])
        self.assertIn('PEPE', pt.get_coins(portfolio))

    def test_export_history_csv(self):
        portfolio = fresh_portfolio()
        pt.apply_buy(portfolio, 'BTC', 100, 50000)
        pt.apply_sell(portfolio, 'BTC', 50, 51000)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'history.csv')
            self.assertEqual(pt.export_history_csv(portfolio, path), 2)
            with open(path, encoding='utf-8') as f:
                lines = f.read().strip().splitlines()
        self.assertEqual(lines[0],
                         'time,type,coin,dollars,amount,price,fee,source')
        self.assertIn(',buy,BTC,100.00,', lines[1])
        self.assertIn(',sell,BTC,50.00,', lines[2])

    def test_export_report_csv(self):
        portfolio = fresh_portfolio()
        pt.apply_buy(portfolio, 'BTC', 100, 50000)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'report.csv')
            self.assertEqual(
                pt.export_report_csv(portfolio, {'BTC': 51000}, path), 1)
            with open(path, encoding='utf-8') as f:
                lines = f.read().strip().splitlines()
        self.assertEqual(lines[0], 'coin,money_in,money_out,held_value,'
                                   'fees,net,net_percent')
        self.assertTrue(lines[1].startswith('BTC,100.00,0.00,'))



    def test_export_xlsx_two_sheets(self):
        portfolio = fresh_portfolio()
        pt.apply_buy(portfolio, 'BTC', 100, 50000)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'portfolio.xlsx')
            history_rows, report_rows = pt.export_xlsx(
                portfolio, {'BTC': 51000}, path)
            self.assertEqual((history_rows, report_rows), (1, 1))
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                workbook = archive.read('xl/workbook.xml').decode()
                history = archive.read('xl/worksheets/sheet1.xml').decode()
                report = archive.read('xl/worksheets/sheet2.xml').decode()
        self.assertIn('[Content_Types].xml', names)
        self.assertIn('name="History"', workbook)
        self.assertIn('name="Report"', workbook)
        self.assertIn('<t>BTC</t>', history)
        self.assertIn('<v>100</v>', history)  # dollars stay numeric
        self.assertIn('<t>money_in</t>', report)


class TestBacktest(unittest.TestCase):
    def test_uptrend_strategy_holds_and_gains(self):
        closes = [100 + i for i in range(300)]  # steady climb
        result = pt.backtest_sma(closes, fast=24, slow=168)
        self.assertGreater(result['final_value'], result['starting_cash'])
        self.assertTrue(result['still_holding'])
        self.assertEqual(len(result['trades']), 1)
        self.assertEqual(result['trades'][0]['action'], 'buy')

    def test_downtrend_strategy_stays_in_cash(self):
        closes = [400 - i for i in range(300)]  # steady fall
        result = pt.backtest_sma(closes, fast=24, slow=168)
        self.assertAlmostEqual(result['final_value'],
                               result['starting_cash'])
        self.assertEqual(result['trades'], [])
        self.assertLess(result['buy_hold_value'], result['starting_cash'])

    def test_crossover_round_trip_charges_fees(self):
        closes = ([100] * 50 + [100 + i * 2 for i in range(50)]
                  + [200 - i * 2 for i in range(50)] + [100] * 50)
        result = pt.backtest_sma(closes, fast=5, slow=20)
        actions = [t['action'] for t in result['trades']]
        self.assertIn('buy', actions)
        self.assertIn('sell', actions)
        self.assertTrue(all(t['fee'] > 0 for t in result['trades']))

    def test_invalid_windows_raise(self):
        with self.assertRaises(ValueError):
            pt.backtest_sma([100] * 300, fast=168, slow=24)
        with self.assertRaises(ValueError):
            pt.backtest_sma([100] * 100, fast=24, slow=168)

    def test_format_backtest_mentions_both_results(self):
        result = pt.backtest_sma([100 + i for i in range(300)],
                                 fast=24, slow=168)
        text = '\n'.join(pt.format_backtest('BTC', result))
        self.assertIn('Backtest BTC', text)
        self.assertIn('Strategy:', text)
        self.assertIn('Buy & hold:', text)



class PortfolioFileSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'portfolio.json')

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_leaves_no_temp_file_and_keeps_backup(self):
        pt.save_portfolio({'cash': 9000, 'holdings': {}}, self.path)
        pt.save_portfolio({'cash': 8000, 'holdings': {}}, self.path)
        self.assertFalse(os.path.exists(self.path + '.tmp'))
        with open(self.path + '.bak') as f:
            self.assertEqual(json.load(f)['cash'], 9000)
        self.assertEqual(pt.load_portfolio(self.path)['cash'], 8000)

    def test_corrupt_portfolio_recovers_from_backup(self):
        pt.save_portfolio({'cash': 9000, 'holdings': {}}, self.path)
        pt.save_portfolio({'cash': 8000, 'holdings': {}}, self.path)
        with open(self.path, 'w') as f:
            f.write('{not json')
        self.assertEqual(pt.load_portfolio(self.path)['cash'], 9000)

    def test_corrupt_portfolio_without_backup_is_a_clear_error(self):
        with open(self.path, 'w') as f:
            f.write('{not json')
        with self.assertRaises(ValueError):
            pt.load_portfolio(self.path)


if __name__ == '__main__':
    unittest.main()


class TestLiveStreamParsing(unittest.TestCase):
    def test_ws_symbol_uses_plain_names(self):
        self.assertEqual(pt.ws_symbol('BTC'), 'BTC/USD')
        self.assertEqual(pt.ws_symbol('DOGE'), 'DOGE/USD')
        self.assertEqual(pt.ws_symbol('PEPE'), 'PEPE/USD')

    def test_parse_ticker_snapshot_and_update(self):
        snapshot = json.dumps({
            'channel': 'ticker', 'type': 'snapshot',
            'data': [{'symbol': 'BTC/USD', 'last': 44816.2,
                      'change_pct': -2.23},
                     {'symbol': 'SHIB/USD', 'last': 3.098e-06,
                      'change_pct': 1.5}]})
        updates = pt.parse_ticker_message(snapshot)
        self.assertEqual(updates['BTC'],
                         {'price': 44816.2, 'change_pct': -2.23})
        self.assertEqual(updates['SHIB']['price'], 3.098e-06)

    def test_parse_ignores_acks_status_and_garbage(self):
        ack = {'method': 'subscribe', 'success': True,
               'result': {'channel': 'ticker', 'symbol': 'BTC/USD'}}
        status = {'channel': 'status', 'type': 'update',
                  'data': [{'system': 'online'}]}
        self.assertEqual(pt.parse_ticker_message(ack), {})
        self.assertEqual(pt.parse_ticker_message(status), {})
        self.assertEqual(pt.parse_ticker_message('not json'), {})


class TestChartRanges(unittest.TestCase):
    def test_ranges_cover_span_with_valid_intervals(self):
        # (interval minutes, points) must span the labelled window and
        # stay within Kraken's 720-candle limit.
        spans = {'10m': 10, '30m': 30, '1H': 60, '6H': 360, '24H': 1440, '7D': 10080,
                 '30D': 43200, '20D': 28800, '2M': 86400,
                 '6M': 259200, '1Y': 525600, '5Y': 2620800,
                 '10Y': 5241600}
        self.assertEqual(set(pt.CHART_RANGES), set(spans))
        for label, (interval, points) in pt.CHART_RANGES.items():
            self.assertIn(interval, (1, 5, 15, 30, 60, 1440, 10080))
            self.assertEqual(interval * points, spans[label])
            self.assertLessEqual(points, 720)


class TestFetchCandles(unittest.TestCase):
    def test_parses_ohlc_and_closes(self):
        payload = {'error': [], 'result': {'XXBTZUSD': [
            [1700000000, '100.0', '110.0', '90.0', '105.0', '102', '1.5', 10],
            [1700003600, '105.0', '108.0', '95.0', '97.0', '100', '2.0', 12],
        ], 'last': 1700003600}}
        response = Mock()
        response.json.return_value = payload
        with patch.object(pt.requests, 'get', return_value=response) as get:
            candles = pt.fetch_candles('BTC', interval=1)
            closes = pt.fetch_ohlc('BTC', interval=1)
        self.assertIn('interval=1', get.call_args[0][0])
        self.assertEqual(candles[0], {'time': 1700000000,
                                      'open': 100.0, 'high': 110.0,
                                      'low': 90.0, 'close': 105.0,
                                      'volume': 1.5})
        self.assertEqual(candles[1]['volume'], 2.0)
        self.assertEqual(closes, [105.0, 97.0])


class TestIndicators(unittest.TestCase):
    def test_sma_series_alignment_and_warmup(self):
        series = pt.sma_series([1, 2, 3, 4, 5], 3)
        self.assertEqual(series, [None, None, 2.0, 3.0, 4.0])

    def test_sma_series_window_one_and_too_short(self):
        self.assertEqual(pt.sma_series([7, 8], 1), [7.0, 8.0])
        self.assertEqual(pt.sma_series([7], 5), [None])
        with self.assertRaises(ValueError):
            pt.sma_series([1], 0)

    def test_ema_series_seeded_with_sma(self):
        # Seed = SMA of first 3 = 2; k = 0.5; then 4*.5+2*.5=3, 5*.5+3*.5=4.
        self.assertEqual(pt.ema_series([1, 2, 3, 4, 5], 3),
                         [None, None, 2.0, 3.0, 4.0])
        self.assertEqual(pt.ema_series([1, 2], 5), [None, None])

    def test_avg_cost_from_history(self):
        portfolio = fresh_portfolio()
        pt.apply_buy(portfolio, 'ETH', 100, 50)   # ~1.9948 ETH
        pt.apply_buy(portfolio, 'ETH', 100, 100)  # ~0.9974 ETH
        held = portfolio['holdings']['ETH']
        self.assertAlmostEqual(pt.avg_cost(portfolio, 'ETH'), 200 / held)
        # Selling half the position keeps the same average cost.
        pt.apply_sell(portfolio, 'ETH', 75, 100)
        self.assertAlmostEqual(pt.avg_cost(portfolio, 'ETH'), 200 / held)
        self.assertIsNone(pt.avg_cost(portfolio, 'BTC'))


class TestProtectiveOrders(unittest.TestCase):
    def portfolio_with_eth(self):
        portfolio = fresh_portfolio()
        portfolio['holdings']['ETH'] = 2.0
        return portfolio

    def test_stop_loss_fills_at_or_below_trigger(self):
        portfolio = self.portfolio_with_eth()
        order = pt.place_protective_order(
            portfolio, 'stop_loss', 'ETH', 50, 40, current_price=50)
        self.assertEqual(order['kind'], 'stop_loss')
        self.assertEqual(order['type'], 'sell')
        self.assertAlmostEqual(order['reserved_amount'], 1.25)
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 0.75)
        # Above the trigger: nothing.
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 41}), [])
        self.assertEqual(order['status'], 'pending')
        # At the trigger: sells the full $50, leftover coin returns.
        events = pt.process_orders(portfolio, {'ETH': 40})
        self.assertEqual(len(events), 1)
        self.assertIn('Stop-loss', events[0])
        self.assertEqual(order['status'], 'filled')
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 0.75)
        self.assertAlmostEqual(portfolio['cash'], 10049.87)
        self.assertEqual(portfolio['history'][0]['source'], 'stop_loss')

    def test_stop_loss_gap_down_sells_reserved_coin(self):
        portfolio = self.portfolio_with_eth()
        pt.place_protective_order(portfolio, 'stop_loss', 'ETH', 50, 40,
                                  current_price=50)
        # Price gaps to $20: reserved 1.25 ETH is only worth $25.
        events = pt.process_orders(portfolio, {'ETH': 20})
        self.assertEqual(len(events), 1)
        self.assertIn('$25.00', events[0])
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 0.75)
        self.assertAlmostEqual(portfolio['cash'], 10000 + 25 - 25 * 0.0026)

    def test_take_profit_fills_at_or_above_trigger(self):
        portfolio = self.portfolio_with_eth()
        order = pt.place_protective_order(
            portfolio, 'take_profit', 'ETH', 50, 100, current_price=50)
        self.assertAlmostEqual(order['reserved_amount'], 0.5)
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 99}), [])
        events = pt.process_orders(portfolio, {'ETH': 120})
        self.assertEqual(len(events), 1)
        self.assertIn('Take-profit', events[0])
        # Sold $50 worth at $120; the unused reserved coin came back.
        self.assertAlmostEqual(portfolio['holdings']['ETH'],
                               2.0 - 50 / 120)
        self.assertEqual(portfolio['history'][0]['source'], 'take_profit')

    def test_trailing_stop_tracks_peak_then_fills(self):
        portfolio = self.portfolio_with_eth()
        order = pt.place_protective_order(
            portfolio, 'trailing_stop', 'ETH', 50, 10, current_price=50)
        self.assertAlmostEqual(order['reserved_amount'], 1.0)
        self.assertEqual(order['peak_price'], 50)
        # Rises to $60: peak follows, no fill. $55 is within 10% of peak.
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 60}), [])
        self.assertEqual(order['peak_price'], 60)
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 55}), [])
        # $54 is exactly 10% below the $60 peak: fills.
        events = pt.process_orders(portfolio, {'ETH': 54})
        self.assertEqual(len(events), 1)
        self.assertIn('Trailing stop', events[0])
        self.assertEqual(order['status'], 'filled')
        self.assertEqual(portfolio['history'][0]['source'], 'trailing_stop')

    def test_trailing_stop_without_current_price_defers(self):
        portfolio = self.portfolio_with_eth()
        order = pt.place_protective_order(
            portfolio, 'trailing_stop', 'ETH', 50, 10)
        self.assertIsNone(order['peak_price'])
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 2.0)
        # First processed price sets the peak and reserves the coin.
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 50}), [])
        self.assertEqual(order['peak_price'], 50)
        self.assertAlmostEqual(order['reserved_amount'], 1.0)
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 1.0)

    def test_trailing_peak_state_changes_without_event(self):
        # The GUI/CLI reload portfolio.json each cycle and save on
        # events, so a peak rise with no event must be detectable or
        # it is forgotten and the stop trails from a stale peak.
        portfolio = self.portfolio_with_eth()
        pt.place_protective_order(
            portfolio, 'trailing_stop', 'ETH', 50, 10, current_price=50)
        before = pt.trailing_order_state(portfolio)
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 60}), [])
        self.assertNotEqual(pt.trailing_order_state(portfolio), before)
        # A fall that stays above the trigger changes nothing.
        before = pt.trailing_order_state(portfolio)
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 55}), [])
        self.assertEqual(pt.trailing_order_state(portfolio), before)

    def test_trailing_peak_survives_reload_cycle(self):
        # Simulate the GUI tick cycle (load -> process -> save if
        # events or peak state changed -> reload): a spike to $60
        # then a fall to $54 is 10% below the peak and must fill.
        portfolio = self.portfolio_with_eth()
        pt.place_protective_order(
            portfolio, 'trailing_stop', 'ETH', 50, 10, current_price=50)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'portfolio.json')
            pt.save_portfolio(portfolio, path)
            events = []
            for price in (60, 55, 54):
                portfolio = pt.load_portfolio(path)
                before = pt.trailing_order_state(portfolio)
                events = pt.process_orders_and_alerts(
                    portfolio, {'ETH': price})
                if events or pt.trailing_order_state(portfolio) != before:
                    pt.save_portfolio(portfolio, path)
            self.assertEqual(len(events), 1)
            self.assertIn('Trailing stop', events[0])
            reloaded = pt.load_portfolio(path)
            self.assertEqual(reloaded['orders'][0]['status'], 'filled')
            self.assertEqual(reloaded['orders'][0]['peak_price'], 60)

    def test_cancel_protective_returns_coin(self):
        portfolio = self.portfolio_with_eth()
        order = pt.place_protective_order(
            portfolio, 'stop_loss', 'ETH', 50, 40, current_price=50)
        pt.cancel_order(portfolio, order['id'])
        self.assertAlmostEqual(portfolio['holdings']['ETH'], 2.0)
        self.assertEqual(pt.process_orders(portfolio, {'ETH': 1}), [])

    def test_protective_validation(self):
        portfolio = self.portfolio_with_eth()
        with self.assertRaises(ValueError):
            pt.place_protective_order(portfolio, 'moon', 'ETH', 50, 40)
        with self.assertRaises(ValueError):
            pt.place_protective_order(portfolio, 'trailing_stop', 'ETH',
                                      50, 100, current_price=50)
        with self.assertRaises(ValueError):  # needs 25 ETH set aside
            pt.place_protective_order(portfolio, 'stop_loss', 'ETH',
                                      1000, 40, current_price=50)

    def test_format_protective_orders(self):
        portfolio = self.portfolio_with_eth()
        sl = pt.place_protective_order(portfolio, 'stop_loss', 'ETH',
                                       50, 40, current_price=50)
        self.assertIn('STOP-LOSS SELL $50.00 ETH', pt.format_order(sl))
        self.assertIn('<= $40.00', pt.format_order(sl))
        ts = pt.place_protective_order(portfolio, 'trailing_stop', 'ETH',
                                       25, 5, current_price=50)
        text = pt.format_order(ts)
        self.assertIn('TRAILING STOP SELL $25.00 ETH', text)
        self.assertIn('5% drop', text)
        self.assertIn('peak $50.00', text)
        # Old orders without 'kind' still format as limit orders.
        legacy = {'id': 9, 'status': 'pending', 'type': 'buy', 'coin': 'BTC',
                  'dollars': 25, 'limit_price': 100,
                  'time': '2026-12-20 20:44:00'}
        self.assertIn('LIMIT BUY', pt.format_order(legacy))

    def test_parse_protective_args(self):
        coins = pt.DEFAULT_COINS
        self.assertEqual(
            pt.parse_protective_args(['ETH', '100', '3000'],
                                     'stop-loss', coins),
            ('ETH', 100.0, 3000.0))
        self.assertEqual(
            pt.parse_protective_args(['100', '5%'], 'trailing-stop', coins),
            ('BTC', 100.0, 5.0))
        self.assertIsNone(
            pt.parse_protective_args(['ETH', '100'], 'stop-loss', coins))


class TestValueHistory(unittest.TestCase):
    def test_snapshot_total_includes_reserved(self):
        from datetime import datetime
        portfolio = fresh_portfolio()
        portfolio['holdings']['ETH'] = 1.0
        pt.place_limit_order(portfolio, 'buy', 'BTC', 100, 40000)
        pt.place_limit_order(portfolio, 'sell', 'ETH', 25, 50)
        snap = pt.record_value_snapshot(
            portfolio, {'ETH': 60, 'BTC': 45000},
            now=datetime(2026, 12, 21, 21, 0, 0))
        # cash 9900 + reserved cash 100 + 1 ETH (held+reserved) at $60
        self.assertEqual(snap['value'], 10060.0)
        self.assertEqual(portfolio['value_history'], [snap])

    def test_snapshot_throttle_and_cap(self):
        from datetime import datetime, timedelta
        portfolio = fresh_portfolio()
        start = datetime(2026, 12, 21, 21, 0, 0)
        self.assertIsNotNone(pt.record_value_snapshot(
            portfolio, {}, now=start))
        # 4 minutes later: throttled. 5 minutes: allowed.
        self.assertIsNone(pt.record_value_snapshot(
            portfolio, {}, now=start + timedelta(minutes=4)))
        self.assertIsNotNone(pt.record_value_snapshot(
            portfolio, {}, now=start + timedelta(minutes=5)))
        # Cap at 2000, oldest dropped.
        portfolio['value_history'] = [
            {'time': '2026-01-01 00:00:00', 'value': float(i)}
            for i in range(2000)]
        pt.record_value_snapshot(portfolio, {},
                                 now=datetime(2026, 12, 21, 21, 0, 0))
        self.assertEqual(len(portfolio['value_history']), 2000)
        self.assertEqual(portfolio['value_history'][0]['value'], 1.0)

    def test_reset_clears_value_history(self):
        portfolio = fresh_portfolio()
        portfolio['value_history'] = [{'time': 'x', 'value': 1.0}]
        pt.reset_portfolio(portfolio)
        self.assertEqual(portfolio['value_history'], [])


class TestBacktestUpgrades(unittest.TestCase):
    def test_drawdown_and_sharpe_present(self):
        closes = [100.0] * 200 + [50.0] * 50 + [100.0] * 50
        result = pt.backtest_sma(closes, fast=2, slow=3)
        self.assertIn('max_drawdown_pct', result)
        self.assertGreater(result['max_drawdown_pct'], 0)
        self.assertIsInstance(result['sharpe'], float)

    def test_flat_prices_zero_drawdown_and_sharpe(self):
        result = pt.backtest_sma([100.0] * 300, fast=24, slow=168)
        self.assertEqual(result['max_drawdown_pct'], 0.0)
        self.assertEqual(result['sharpe'], 0.0)  # zero stdev guarded

    def test_rsi_series_bounds(self):
        closes = [100 + i for i in range(30)]  # relentless rise
        series = pt.rsi_series(closes, 14)
        self.assertEqual(series[:14], [None] * 14)
        self.assertEqual(series[14], 100.0)
        falling = pt.rsi_series([130 - i for i in range(30)], 14)
        self.assertEqual(falling[14], 0.0)

    def test_backtest_rsi_buys_oversold_sells_overbought(self):
        # Fall hard (RSI -> 0, buy), then rise hard (RSI -> 100, sell).
        closes = ([100 - i * 2 for i in range(25)]
                  + [52 + i * 3 for i in range(25)])
        result = pt.backtest_rsi(closes)
        actions = [t['action'] for t in result['trades']]
        self.assertEqual(actions[0], 'buy')
        self.assertIn('sell', actions)
        self.assertIn('RSI', result['strategy'])
        self.assertIn('max_drawdown_pct', result)
        lines = pt.format_backtest('BTC', result)
        self.assertTrue(any('Max drawdown' in line for line in lines))
        self.assertTrue(any('Sharpe' in line for line in lines))

    def test_sweep_sorted_and_skips_invalid(self):
        closes = [100 + (i % 50) for i in range(400)]
        results = pt.sweep_sma(closes, fasts=(6, 24, 500),
                               slows=(72, 168))
        # 500 >= both slows (and too long): skipped, 4 combos remain.
        self.assertEqual(len(results), 4)
        returns = [r[2] for r in results]
        self.assertEqual(returns, sorted(returns, reverse=True))
        lines = pt.format_sweep('BTC', results)
        self.assertIn('SMA sweep BTC', lines[0])


import ai_strategy as ai


def make_candles(closes, volume=10.0):
    return [{'open': c, 'high': c * 1.001, 'low': c * 0.999,
             'close': c, 'volume': volume} for c in closes]


GOOD_STRATEGY = {
    'name': 'RSI dip buyer',
    'entry': [{'indicator': 'rsi', 'window': 14, 'op': '<', 'value': 35},
              {'indicator': 'price', 'op': '>',
               'compare_indicator': 'sma', 'compare_window': 168}],
    'exit': [{'indicator': 'rsi', 'window': 14, 'op': '>', 'value': 65}],
    'trailing_stop_pct': 8,
    'position_pct': 50,
}


class TestStrategyValidation(unittest.TestCase):
    def test_accepts_and_cleans(self):
        cleaned = ai.validate_strategy(GOOD_STRATEGY)
        self.assertEqual(cleaned['name'], 'RSI dip buyer')
        self.assertEqual(cleaned['position_pct'], 50.0)
        self.assertIsNone(cleaned['stop_loss_pct'])
        self.assertIn('RSI(14) below 35', ai.describe_strategy(cleaned))
        self.assertIn('trailing stop 8%', ai.describe_strategy(cleaned))

    def test_rejects_bad_strategies(self):
        bad = [
            'not a dict',
            {'entry': []},
            {'entry': [{'indicator': 'ichimoku', 'op': '<', 'value': 1}],
             'exit': [{'indicator': 'rsi', 'window': 14, 'op': '>',
                       'value': 70}]},
            {'entry': [{'indicator': 'rsi', 'window': 9999, 'op': '<',
                        'value': 30}],
             'stop_loss_pct': 5},
            {'entry': [{'indicator': 'rsi', 'window': 14, 'op': '<',
                        'value': 300}],
             'stop_loss_pct': 5},
            {'entry': [{'indicator': 'price', 'op': '>', 'value': 1}]},
            {'entry': [{'indicator': 'price', 'op': '>', 'value': 1}],
             'stop_loss_pct': 5, 'position_pct': 500},
            {'entry': [{'indicator': 'price', 'op': '~~', 'value': 1}],
             'stop_loss_pct': 5},
            {'entry': [{'indicator': 'sma', 'window': 24,
                        'op': 'crosses_above', 'value': 1,
                        'compare_indicator': 'sma',
                        'compare_window': 168}],
             'stop_loss_pct': 5},
        ]
        for obj in bad:
            with self.assertRaises(ValueError, msg=repr(obj)):
                ai.validate_strategy(obj)



class TestObvIndicator(unittest.TestCase):
    OBV_STRATEGY = {
        'name': 'OBV Flow',
        'entry': [{'indicator': 'obv', 'window': 10,
                   'op': 'crosses_above', 'compare_indicator': 'obv',
                   'compare_window': 50}],
        'exit': [{'indicator': 'obv', 'window': 10,
                  'op': 'crosses_below', 'compare_indicator': 'obv',
                  'compare_window': 50}],
        'stop_loss_pct': 8, 'trailing_stop_pct': 4,
        'position_pct': 85}

    def test_obv_cross_validates_and_describes(self):
        cleaned = ai.validate_strategy(self.OBV_STRATEGY, 'daily')
        text = ai.describe_strategy(cleaned, 'daily')
        self.assertIn('OBV-SMA(10) crosses above OBV-SMA(50)', text)
        self.assertIn('trailing stop 4%', text)

    def test_obv_rejects_number_and_mixed_scale(self):
        for entry in (
                {'indicator': 'obv', 'window': 10, 'op': '>',
                 'value': 1000},
                {'indicator': 'obv', 'window': 10, 'op': '>',
                 'compare_indicator': 'sma', 'compare_window': 50},
                {'indicator': 'sma', 'window': 10, 'op': '>',
                 'compare_indicator': 'obv', 'compare_window': 50}):
            with self.assertRaises(ValueError, msg=repr(entry)):
                ai.validate_strategy(
                    {'entry': [entry], 'stop_loss_pct': 5}, 'daily')

    def test_obv_series_is_smoothed_signed_volume(self):
        candles = make_candles([100.0, 101.0, 100.0, 100.0])
        for candle, volume in zip(candles, (10.0, 5.0, 7.0, 100.0)):
            candle['volume'] = volume
        # OBV: 0, +5, -2, -2 (unchanged close adds nothing);
        # SMA(2) of that: None, 2.5, 1.5, -2.
        self.assertEqual(ai._indicator_series(candles, 'obv', 2),
                         [None, 2.5, 1.5, -2.0])

    def test_obv_cross_trades_in_backtest(self):
        closes = [100.0 - i for i in range(10)] + \
            [92.0 + 2 * i for i in range(10)]
        candles = make_candles(closes)
        for i, candle in enumerate(candles):
            candle['volume'] = 1.0 if i < 10 else 100.0
        strategy = dict(self.OBV_STRATEGY)
        strategy['entry'] = [{'indicator': 'obv', 'window': 2,
                              'op': 'crosses_above',
                              'compare_indicator': 'obv',
                              'compare_window': 5}]
        strategy['exit'] = []
        result = ai.backtest_strategy(candles, strategy,
                                      interval='daily')
        self.assertTrue(result['trades'])
        self.assertEqual(result['trades'][0]['action'], 'buy')



class TestMoreIndicators(unittest.TestCase):
    def test_macd_cross_validates_and_rejects_number(self):
        strategy = {
            'name': 'MACD cross',
            'entry': [{'indicator': 'macd', 'window': 9,
                       'op': 'crosses_above',
                       'compare_indicator': 'macd_signal',
                       'compare_window': 9}],
            'exit': [{'indicator': 'macd', 'window': 9,
                      'op': 'crosses_below',
                      'compare_indicator': 'macd_signal',
                      'compare_window': 9}],
            'position_pct': 85}
        text = ai.describe_strategy(
            ai.validate_strategy(strategy, 'daily'), 'daily')
        self.assertIn('MACD crosses above MACD-signal(9)', text)
        with self.assertRaises(ValueError):
            ai.validate_strategy(
                {'entry': [{'indicator': 'macd', 'window': 9,
                            'op': '>', 'value': 0}],
                 'stop_loss_pct': 5}, 'daily')
        with self.assertRaises(ValueError):
            ai.validate_strategy(
                {'entry': [{'indicator': 'macd', 'window': 9,
                            'op': '>', 'compare_indicator': 'sma',
                            'compare_window': 20}],
                 'stop_loss_pct': 5}, 'daily')

    def test_macd_series_warmup_and_sign(self):
        closes = [100.0] * 30 + [100.0 + 2 * i for i in range(1, 21)]
        macd = ai._indicator_series(make_candles(closes), 'macd', 9)
        signal = ai._indicator_series(
            make_candles(closes), 'macd_signal', 9)
        self.assertIsNone(macd[24])       # EMA(26) not ready
        self.assertIsNotNone(macd[25])
        self.assertGreater(macd[-1], 0)   # rising: fast EMA above
        self.assertIsNotNone(signal[-1])

    def test_bollinger_percent_b(self):
        closes = [100.0] * 19 + [110.0]
        series = ai._indicator_series(
            make_candles(closes), 'bollinger', 20)
        self.assertIsNone(series[18])
        self.assertGreater(series[19], 1)  # above the upper band
        flat = ai._indicator_series(
            make_candles([100.0] * 20), 'bollinger', 20)
        self.assertEqual(flat[19], 0.5)    # no variance: middle

    def test_stochastic_percent_k(self):
        candles = make_candles([100.0] * 14)
        for candle in candles:
            candle['high'], candle['low'] = 110.0, 90.0
        candles[-1]['close'] = 108.0
        series = ai._indicator_series(candles, 'stochastic', 14)
        self.assertAlmostEqual(series[-1], 90.0)
        with self.assertRaises(ValueError):
            ai.validate_strategy(
                {'entry': [{'indicator': 'stochastic', 'window': 14,
                            'op': '<', 'value': 120}],
                 'stop_loss_pct': 5}, 'daily')

    def test_atr_is_percent_of_price(self):
        candles = make_candles([100.0] * 20)
        for candle in candles:
            candle['high'], candle['low'] = 102.0, 98.0
        series = ai._indicator_series(candles, 'atr', 14)
        self.assertIsNone(series[13])
        self.assertAlmostEqual(series[14], 4.0)  # range 4 on price 100

    def test_vwap_is_volume_weighted_price_level(self):
        candles = make_candles([100.0, 200.0])
        candles[0].update(high=100.0, low=100.0, volume=1.0)
        candles[1].update(high=200.0, low=200.0, volume=3.0)
        series = ai._indicator_series(candles, 'vwap', 2)
        self.assertAlmostEqual(series[1], 175.0)
        strategy = {
            'name': 'VWAP cross',
            'entry': [{'indicator': 'price', 'op': 'crosses_above',
                       'compare_indicator': 'vwap',
                       'compare_window': 20}],
            'exit': [{'indicator': 'price', 'op': 'crosses_below',
                      'compare_indicator': 'vwap',
                      'compare_window': 20}],
            'stop_loss_pct': 8}
        text = ai.describe_strategy(
            ai.validate_strategy(strategy, 'daily'), 'daily')
        self.assertIn('price crosses above VWAP(20)', text)
        with self.assertRaises(ValueError):
            ai.validate_strategy(
                {'entry': [{'indicator': 'vwap', 'window': 20,
                            'op': '>', 'value': 100}],
                 'stop_loss_pct': 5}, 'daily')



class TestTopFourIndicators(unittest.TestCase):
    def test_donchian_uses_previous_window(self):
        candles = make_candles([100.0] * 5 + [130.0])
        for i, candle in enumerate(candles):
            candle['high'] = 100.0 + i
            candle['low'] = 90.0 - i
        high = ai._indicator_series(candles, 'donchian_high', 5)
        low = ai._indicator_series(candles, 'donchian_low', 5)
        self.assertIsNone(high[4])
        self.assertEqual(high[5], 104.0)  # excludes current candle
        self.assertEqual(low[5], 86.0)
        strategy = {
            'name': 'Turtle',
            'entry': [{'indicator': 'price', 'op': 'crosses_above',
                       'compare_indicator': 'donchian_high',
                       'compare_window': 20}],
            'exit': [{'indicator': 'price', 'op': 'crosses_below',
                      'compare_indicator': 'donchian_low',
                      'compare_window': 10}],
            'position_pct': 85}
        text = ai.describe_strategy(
            ai.validate_strategy(strategy, 'daily'), 'daily')
        self.assertIn('price crosses above Donchian-high(20)', text)

    def test_adx_strong_trend_high_flat_low(self):
        rising = make_candles([100.0 + i for i in range(60)])
        adx = ai._indicator_series(rising, 'adx', 14)
        self.assertIsNone(adx[26])
        self.assertGreater(adx[-1], 50)
        flat = ai._indicator_series(
            make_candles([100.0] * 60), 'adx', 14)
        self.assertLess(flat[-1], 25)
        with self.assertRaises(ValueError):
            ai.validate_strategy(
                {'entry': [{'indicator': 'adx', 'window': 14,
                            'op': '>', 'value': 120}],
                 'stop_loss_pct': 5}, 'daily')

    def test_supertrend_line_flips_sides(self):
        closes = [100.0 + i for i in range(30)] + \
            [129.0 - 3 * i for i in range(1, 21)]
        candles = make_candles(closes)
        line = ai._indicator_series(candles, 'supertrend', 10)
        self.assertLess(line[29], closes[29])   # below in uptrend
        self.assertGreater(line[-1], closes[-1])  # above after fall

    def test_mfi_bounds_and_direction(self):
        rising = make_candles([100.0 + i for i in range(20)])
        self.assertEqual(
            ai._indicator_series(rising, 'mfi', 14)[-1], 100.0)
        falling = make_candles([120.0 - i for i in range(20)])
        self.assertEqual(
            ai._indicator_series(falling, 'mfi', 14)[-1], 0.0)
        strategy = {
            'name': 'MFI dip',
            'entry': [{'indicator': 'mfi', 'window': 14, 'op': '<',
                       'value': 20}],
            'exit': [{'indicator': 'mfi', 'window': 14, 'op': '>',
                      'value': 80}],
            'stop_loss_pct': 8}
        text = ai.describe_strategy(
            ai.validate_strategy(strategy, 'daily'), 'daily')
        self.assertIn('MFI(14) below 20', text)

    def test_price_levels_reject_numbers_and_oscillators(self):
        for entry in (
                {'indicator': 'supertrend', 'window': 10, 'op': '>',
                 'value': 100},
                {'indicator': 'donchian_high', 'window': 20,
                 'op': '>', 'compare_indicator': 'rsi',
                 'compare_window': 14},
                {'indicator': 'sma', 'window': 20, 'op': '>',
                 'compare_indicator': 'mfi', 'compare_window': 14}):
            with self.assertRaises(ValueError, msg=repr(entry)):
                ai.validate_strategy(
                    {'entry': [entry], 'stop_loss_pct': 5}, 'daily')


class TestBacktestStrategy(unittest.TestCase):
    def test_entry_exit_and_fees(self):
        closes = [100.0] * 5 + [110.0, 120.0, 130.0, 90.0]
        result = ai.backtest_strategy(make_candles(closes), {
            'name': 'trend',
            'entry': [{'indicator': 'price', 'op': '>', 'value': 105}],
            'exit': [{'indicator': 'price', 'op': '>', 'value': 125}]})
        self.assertEqual([t['action'] for t in result['trades']],
                         ['buy', 'sell'])
        self.assertEqual(result['trades'][0]['price'], 110.0)
        self.assertEqual(result['trades'][1]['price'], 130.0)
        self.assertGreater(result['return_pct'], 15)
        self.assertFalse(result['still_holding'])

    def test_stop_loss_fills_intra_candle(self):
        candles = make_candles([100.0, 101.0, 102.0, 103.0])
        candles[2] = {'open': 102.0, 'high': 103.0, 'low': 90.0,
                      'close': 102.0, 'volume': 10.0}  # wick through stop
        result = ai.backtest_strategy(candles, {
            'name': 'stopped',
            'entry': [{'indicator': 'price', 'op': '>', 'value': 100.5}],
            'exit': [], 'stop_loss_pct': 5})
        sells = [t for t in result['trades'] if t['action'] == 'sell']
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]['reason'], 'stop-loss')
        self.assertAlmostEqual(sells[0]['price'], 101.0 * 0.95)

    def test_trailing_stop_tracks_peak(self):
        closes = [100.0, 110.0, 120.0, 130.0, 120.0, 110.0]
        result = ai.backtest_strategy(make_candles(closes), {
            'name': 'trail',
            'entry': [{'indicator': 'price', 'op': '>', 'value': 105}],
            'exit': [], 'trailing_stop_pct': 10})
        sells = [t for t in result['trades'] if t['action'] == 'sell']
        self.assertEqual(sells[0]['reason'], 'trailing stop')
        # Peak 130 (high 130.13 with the test wick), trail at -10%.
        self.assertAlmostEqual(sells[0]['price'], 110.0, places=2)  # gap-down fills at open, not trail

    def test_position_pct_limits_exposure(self):
        closes = [100.0, 110.0, 121.0]
        half = ai.backtest_strategy(make_candles(closes), {
            'name': 'half', 'position_pct': 50,
            'entry': [{'indicator': 'price', 'op': '>', 'value': 105}],
            'exit': [{'indicator': 'price', 'op': '>', 'value': 115}]})
        # Half the cash rides a +10% move, minus fees: ~+4.7%.
        self.assertAlmostEqual(half['return_pct'], 4.74, delta=0.1)

    def test_no_lookahead_crossover(self):
        # SMA(2) crosses above SMA(3) only once the rise is visible;
        # the buy must not happen on the flat candles before it.
        closes = [100.0] * 6 + [101.0, 103.0, 106.0, 110.0]
        result = ai.backtest_strategy(make_candles(closes), {
            'name': 'cross',
            'entry': [{'indicator': 'sma', 'window': 2,
                       'op': 'crosses_above',
                       'compare_indicator': 'sma', 'compare_window': 3}],
            'exit': [], 'take_profit_pct': 50})
        buys = [t for t in result['trades'] if t['action'] == 'buy']
        self.assertTrue(buys)
        self.assertGreaterEqual(buys[0]['index'], 6)


    def test_warmup_candles_seed_long_windows(self):
        # A 336h SMA cannot exist inside a 217-candle held-out slice,
        # so without warm-up the strategy never trades out-of-sample.
        closes = [100 + i * 0.1 for i in range(721)]
        candles = make_candles(closes)
        dev, held_out = candles[:504], candles[504:]
        strategy = {
            'name': 'long trend',
            'entry': [{'indicator': 'price', 'op': '>',
                       'compare_indicator': 'sma',
                       'compare_window': 336}],
            'exit': [], 'take_profit_pct': 50}
        blind = ai.backtest_strategy(held_out, strategy)
        self.assertEqual(blind['trade_count'], 0)
        warmed = ai.backtest_strategy(held_out, strategy,
                                      warmup_candles=dev)
        buys = [t for t in warmed['trades'] if t['action'] == 'buy']
        self.assertEqual(len(buys), 1)
        # Trades from the first held-out candle; equity/return cover
        # only the held-out slice, not the warm-up.
        self.assertEqual(buys[0]['index'], 0)
        self.assertEqual(warmed['candles'], len(held_out))
        self.assertGreater(warmed['return_pct'], 10)

    def test_warmup_does_not_trade_or_count_equity(self):
        # Entry condition already true throughout the warm-up: the
        # buy must still wait for the first counted candle.
        candles = make_candles([100.0] * 10 + [110.0, 120.0, 130.0])
        result = ai.backtest_strategy(
            candles[10:], {
                'name': 'trend',
                'entry': [{'indicator': 'price', 'op': '>', 'value': 90}],
                'exit': [{'indicator': 'price', 'op': '>',
                          'value': 125}]},
            warmup_candles=candles[:10])
        self.assertEqual(
            [(t['action'], t['index'], t['price'])
             for t in result['trades']],
            [('buy', 0, 110.0), ('sell', 2, 130.0)])


class TestParseStrategies(unittest.TestCase):
    def test_fences_and_prose(self):
        text = ('Here are my ideas:\n```json\n'
                '[{"name": "A", "entry": [], "exit": []}]\n```\n'
                'Hope that helps!')
        parsed = ai.parse_strategies(text)
        self.assertEqual(parsed[0]['name'], 'A')

    def test_no_array_raises(self):
        with self.assertRaises(ai.LabError):
            ai.parse_strategies('I cannot help with that.')
        with self.assertRaises(ai.LabError):
            ai.parse_strategies('')
        with self.assertRaises(ai.LabError):
            ai.parse_strategies(None)

    def test_trailing_commas(self):
        text = ('[{"name": "A", "entry": [{"indicator": "rsi", '
                '"window": 14, "op": "<", "value": 35,},], '
                '"exit": [], "stop_loss_pct": 8,},]')
        parsed = ai.parse_strategies(text)
        self.assertEqual(parsed[0]['name'], 'A')
        self.assertEqual(parsed[0]['entry'][0]['value'], 35)

    def test_smart_quotes(self):
        text = ('[{“name”: “Curly”, “entry”: [{“indicator”: “rsi”, '
                '“window”: 14, “op”: “<”, “value”: 35}], '
                '“exit”: [], “stop_loss_pct”: 8}]')
        parsed = ai.parse_strategies(text)
        self.assertEqual(parsed[0]['name'], 'Curly')

    def test_single_quotes_and_python_literals(self):
        text = ("[{'name': 'Py style', 'entry': [{'indicator': 'rsi', "
                "'window': 14, 'op': '<', 'value': 35}], 'exit': [], "
                "'stop_loss_pct': 8, 'take_profit_pct': None, "
                "'trailing_stop_pct': None}]")
        parsed = ai.parse_strategies(text)
        self.assertEqual(parsed[0]['name'], 'Py style')
        self.assertIsNone(parsed[0]['take_profit_pct'])

    def test_comments_stripped_but_strings_kept(self):
        text = ('[// my best idea\n'
                '{"name": "A // not a comment", /* entry below */ '
                '"entry": [{"indicator": "rsi", "window": 14, '
                '"op": "<", "value": 35}], "exit": [], '
                '"stop_loss_pct": 8}]')
        parsed = ai.parse_strategies(text)
        self.assertEqual(parsed[0]['name'], 'A // not a comment')

    def test_salvages_intact_objects_around_broken_one(self):
        # Middle object is broken mid-way (missing comma); the two
        # intact strategies must survive, and the broken one's nested
        # condition must not be mistaken for a strategy.
        good = ('{"name": "%s", "entry": [{"indicator": "rsi", '
                '"window": 14, "op": "<", "value": 35}], "exit": [], '
                '"stop_loss_pct": 8}')
        broken = ('{"name": "Broken" "entry": [{"indicator": "rsi", '
                  '"window": 14, "op": "<", "value": 35}], '
                  '"exit": [], "stop_loss_pct": 8}')
        text = f'[{good % "First"}, {broken}, {good % "Third"}]'
        parsed = ai.parse_strategies(text)
        self.assertEqual([p['name'] for p in parsed],
                         ['First', 'Third'])


class TestRunLab(unittest.TestCase):
    def test_loop_leaderboard_and_validation(self):
        # Rise, dip, rise: strategies get varied results; one invalid
        # proposal in round 1 must be recorded, not fatal.
        closes = ([100 + i * 0.5 for i in range(140)]
                  + [170 - i * 0.8 for i in range(60)])
        candles = make_candles(closes)
        replies = [
            json.dumps([
                {'name': 'Bad one', 'entry': [
                    {'indicator': 'nope', 'op': '<', 'value': 1}],
                 'stop_loss_pct': 5},
                {'name': 'Trend rider', 'entry': [
                    {'indicator': 'sma', 'window': 12,
                     'op': 'crosses_above', 'compare_indicator': 'sma',
                     'compare_window': 48}],
                 'exit': [{'indicator': 'sma', 'window': 12,
                           'op': 'crosses_below',
                           'compare_indicator': 'sma',
                           'compare_window': 48}]},
            ]),
            json.dumps([
                {'name': 'Dip buyer', 'entry': [
                    {'indicator': 'rsi', 'window': 14, 'op': '<',
                     'value': 40}],
                 'exit': [{'indicator': 'rsi', 'window': 14, 'op': '>',
                           'value': 60}],
                 'stop_loss_pct': 10},
            ]),
            # Round 2 returned 1 of 2 asked, so the lab tops up;
            # an empty top-up reply stops it with nothing new.
            '[]',
        ]
        prompts = []

        def fake_chat(backend, messages):
            prompts.append(messages[-1]['content'])
            return replies[len(prompts) - 1]

        progress = []
        result = ai.run_lab('test goal', 'BTC', candles, rounds=2,
                            proposals_per_round=2, chat_fn=fake_chat,
                            progress=progress.append)
        self.assertEqual(len(result['invalid']), 1)
        self.assertEqual(len(result['leaderboard']), 2)
        scores = [e['score'] for e in result['leaderboard']]
        self.assertEqual(scores, sorted(scores, reverse=True))
        # Only strategies that traded in-sample are validated;
        # Trend rider never entered, so it ranks last unvalidated.
        for entry in result['leaderboard']:
            if entry['in_sample']['trade_count']:
                self.assertIn('out_of_sample', entry)
                self.assertIn('overfit', entry)
            else:
                self.assertNotIn('out_of_sample', entry)
        trend = [e for e in result['leaderboard']
                 if e['name'] == 'Trend rider'][0]
        self.assertEqual(trend['score'], -999.0)
        self.assertEqual(result['split']['dev_candles'], 140)
        # Round 2 prompt carries round 1 results back to the AI.
        self.assertIn('Trend rider', prompts[1])
        self.assertIn('INVALID Bad one', prompts[1])
        self.assertTrue(any('Round 1/2' in line for line in progress))
        lines = ai.format_lab_result(result)
        # Neither strategy traded in-sample, so none is validated
        # and both are labeled as never traded.
        self.assertTrue(any('(never traded)' in line
                            for line in lines))

    def _candles(self):
        return make_candles([100 + i * 0.5 for i in range(200)])

    def test_unparseable_reply_retries_then_succeeds(self):
        valid = json.dumps([{
            'name': 'Second try', 'entry': [
                {'indicator': 'rsi', 'window': 14, 'op': '<',
                 'value': 40}],
            'exit': [{'indicator': 'rsi', 'window': 14, 'op': '>',
                      'value': 60}],
            'stop_loss_pct': 10}])
        replies = ['[{"name": "Broken" "entry": [', '', valid]
        prompts = []

        def fake_chat(backend, messages):
            prompts.append(messages[-1]['content'])
            return replies[len(prompts) - 1]

        progress = []
        result = ai.run_lab('test goal', 'BTC', self._candles(),
                            rounds=1, proposals_per_round=1,
                            chat_fn=fake_chat,
                            progress=progress.append)
        self.assertEqual(len(prompts), 3)  # garbage, empty, valid
        self.assertIn('could not be parsed', prompts[1])
        self.assertIn('ONLY a JSON array', prompts[1])
        self.assertTrue(any('asking again' in line
                            for line in progress))
        self.assertEqual([e['name'] for e in result['leaderboard']],
                         ['Second try'])

    def test_all_garbage_finishes_gracefully(self):
        calls = []

        def fake_chat(backend, messages):
            calls.append(1)
            return 'Sorry, no JSON today.'

        progress = []
        result = ai.run_lab('test goal', 'BTC', self._candles(),
                            rounds=2, proposals_per_round=2,
                            chat_fn=fake_chat,
                            progress=progress.append)
        # Both rounds attempted with 2 retries each, no exception.
        self.assertEqual(len(calls), 6)
        self.assertEqual(result['leaderboard'], [])
        self.assertEqual(len(result['rounds']), 2)
        self.assertTrue(all(r.get('error')
                            for r in result['rounds']))
        self.assertEqual(len(result['invalid']), 2)
        self.assertTrue(any('asking again' in line
                            for line in progress))
        lines = ai.format_lab_result(result)
        self.assertTrue(any('No valid strategies' in line
                            for line in lines))


class TestLabScoring(unittest.TestCase):
    def test_overfit_flag_cases(self):
        # James's Dual SMA Rider: positive both periods, small
        # drawdown, trails buy-and-hold out-of-sample — NOT overfit.
        self.assertIsNone(ai.overfit_reason(
            {'return_pct': 3.25, 'max_drawdown_pct': 2.0},
            {'return_pct': 1.11, 'max_drawdown_pct': 3.0,
             'buy_hold_pct': 8.78}))
        # Positive in, negative out: flagged.
        self.assertIn('lost money', ai.overfit_reason(
            {'return_pct': 5.0, 'max_drawdown_pct': 2.0},
            {'return_pct': -1.0, 'max_drawdown_pct': 3.0,
             'buy_hold_pct': 8.78}))
        # Positive out but drawdown blew up (>2x and >+10pts): flagged.
        self.assertIn('drawdown blew up', ai.overfit_reason(
            {'return_pct': 5.0, 'max_drawdown_pct': 2.0},
            {'return_pct': 1.0, 'max_drawdown_pct': 15.0,
             'buy_hold_pct': 8.78}))
        # Drawdown doubled but only +3pts: not a blowup.
        self.assertIsNone(ai.overfit_reason(
            {'return_pct': 5.0, 'max_drawdown_pct': 3.0},
            {'return_pct': 1.0, 'max_drawdown_pct': 6.5,
             'buy_hold_pct': 8.78}))
        # Never made money in-sample: nothing to be overfit about.
        self.assertIsNone(ai.overfit_reason(
            {'return_pct': -2.0, 'max_drawdown_pct': 2.0},
            {'return_pct': -9.0, 'max_drawdown_pct': 20.0,
             'buy_hold_pct': 8.78}))

    def test_never_traded_scores_below_every_traded(self):
        idle = {'return_pct': 0.0, 'max_drawdown_pct': 0.0,
                'trade_count': 0}
        loser = {'return_pct': -50.0, 'max_drawdown_pct': 60.0,
                 'trade_count': 3}
        self.assertEqual(ai.score_result(idle), -999.0)
        self.assertLess(ai.score_result(idle), ai.score_result(loser))

    def _traded(self, name, position):
        return {'name': name, 'entry': [
                    {'indicator': 'sma', 'window': 2, 'op': '>',
                     'compare_indicator': 'sma', 'compare_window': 3}],
                'exit': [{'indicator': 'sma', 'window': 2, 'op': '<',
                          'compare_indicator': 'sma',
                          'compare_window': 3}],
                'stop_loss_pct': 50, 'position_pct': position}

    def test_validation_slots_skip_never_traded(self):
        candles = make_candles([100 + i * 0.5 for i in range(200)])
        proposals = [self._traded(f'Trader {i}', 40 + i * 10)
                     for i in range(5)]
        proposals += [
            {'name': 'Idle 1', 'entry': [
                {'indicator': 'rsi', 'window': 14, 'op': '<',
                 'value': 1}], 'stop_loss_pct': 5},
            {'name': 'Idle 2', 'entry': [
                {'indicator': 'rsi', 'window': 14, 'op': '<',
                 'value': 2}], 'stop_loss_pct': 5},
        ]
        result = ai.run_lab(
            'goal', 'ETH', candles, rounds=1, proposals_per_round=7,
            chat_fn=lambda b, m: json.dumps(proposals))
        board = result['leaderboard']
        self.assertEqual(len(board), 7)
        # Idle strategies sorted last, labeled, not validated.
        self.assertEqual({e['name'] for e in board[-2:]},
                         {'Idle 1', 'Idle 2'})
        for entry in board[:5]:
            self.assertIn('out_of_sample', entry)
        for entry in board[-2:]:
            self.assertNotIn('out_of_sample', entry)
        lines = ai.format_lab_result(result)
        self.assertTrue(any('(never traded)' in line
                            for line in lines))
        # Header carries the in-sample buy-and-hold yardstick.
        self.assertIn('In-sample buy & hold:', lines[1])
        self.assertAlmostEqual(
            result['split']['in_sample_buy_hold_pct'],
            board[0]['in_sample']['buy_hold_pct'])

    def test_duplicates_rejected_across_rounds(self):
        candles = make_candles([100 + i * 0.5 for i in range(200)])
        first = self._traded('Original', 50)
        renamed = dict(first, name='Same rules, new name')
        other = self._traded('Different', 60)
        # Round 1 returns 1 of 2 asked: the empty reply answers
        # its top-up call, then round 2 gets the renamed duplicate.
        replies = [json.dumps([first]), '[]',
                   json.dumps([renamed, other])]
        prompts = []

        def fake_chat(backend, messages):
            prompts.append(messages[-1]['content'])
            return replies[len(prompts) - 1]

        result = ai.run_lab('goal', 'ETH', candles, rounds=2,
                            proposals_per_round=2, chat_fn=fake_chat)
        self.assertEqual({e['name'] for e in result['leaderboard']},
                         {'Original', 'Different'})
        self.assertEqual(len(result['invalid']), 1)
        self.assertIn('duplicate', result['invalid'][0]['error'])

    def test_default_six_proposals_per_round(self):
        import inspect
        default = inspect.signature(
            ai.run_lab).parameters['proposals_per_round'].default
        self.assertEqual(default, 6)
        candles = make_candles([100 + i * 0.5 for i in range(200)])
        prompts = []

        def fake_chat(backend, messages):
            prompts.append(messages[-1]['content'])
            return json.dumps([self._traded('Solo', 50)])

        ai.run_lab('goal', 'ETH', candles, rounds=1,
                   chat_fn=fake_chat)
        self.assertIn('exactly 6 strategy objects', prompts[0])


class TestBackends(unittest.TestCase):
    def test_missing_key_error_names_env_var(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ai.LabError) as ctx:
                ai.backend_config('cloudflare')
        self.assertIn('CLOUDFLARE_API_TOKEN', str(ctx.exception))

    def test_ollama_needs_no_key_and_model_override(self):
        with patch.dict(os.environ, {'OLLAMA_MODEL': 'llama3.1:8b'},
                        clear=True):
            base_url, model, key = ai.backend_config('ollama')
        self.assertEqual(base_url, 'http://localhost:11434/v1')
        self.assertEqual(model, 'llama3.1:8b')
        self.assertIsNone(key)

    def test_chat_posts_openai_shape(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            'choices': [{'message': {'content': '[]'}}]}
        with patch.dict(os.environ, {'EXAONE_API_KEY': 'test-key'},
                        clear=True), \
                patch.object(ai.requests, 'post',
                             return_value=response) as post:
            text = ai.chat('exaone', [{'role': 'user', 'content': 'hi'}])
        self.assertEqual(text, '[]')
        url = post.call_args[0][0]
        self.assertEqual(url, 'https://api.exaone.ai/v1/chat/completions')
        self.assertEqual(post.call_args[1]['json']['model'],
                         'k-exaone_v2.5')
        self.assertEqual(
            post.call_args[1]['headers']['Authorization'],
            'Bearer test-key')


class TestSavedStrategies(unittest.TestCase):
    def test_round_trip_and_delete(self):
        portfolio = fresh_portfolio()
        record = ai.save_strategy(portfolio, {
            'strategy': GOOD_STRATEGY, 'coin': 'BTC',
            'in_sample': {'return_pct': 12.0},
            'out_of_sample': {'return_pct': 3.0}, 'overfit': False})
        self.assertEqual(record['name'], 'RSI dip buyer')
        self.assertEqual(len(ai.list_strategies(portfolio)), 1)
        # Saving the same name replaces, not duplicates.
        ai.save_strategy(portfolio, GOOD_STRATEGY)
        self.assertEqual(len(ai.list_strategies(portfolio)), 1)
        deleted = ai.delete_strategy(portfolio, 1)
        self.assertEqual(deleted['name'], 'RSI dip buyer')
        self.assertEqual(ai.list_strategies(portfolio), [])
        with self.assertRaises(ValueError):
            ai.delete_strategy(portfolio, 'nope')

    def test_reset_keeps_strategy_definitions(self):
        # Definitions live in strategies.json now; reset must not
        # wipe them (a not-yet-migrated legacy list survives too).
        portfolio = fresh_portfolio()
        ai.save_strategy(portfolio, GOOD_STRATEGY)
        pt.reset_portfolio(portfolio)
        self.assertEqual(len(portfolio['strategies']), 1)
        self.assertEqual(portfolio['strategy_runs'], [])


class TestLabCliParsing(unittest.TestCase):
    def test_parse_lab_args_flexible(self):
        coin_map = pt.get_coins(fresh_portfolio())
        coin, backend, rounds, interval, multi, save_rank, goal = \
            pt.parse_lab_args(
            ['ETH', 'cloudflare', '2', 'beat', 'the', 'market'], coin_map)
        self.assertEqual((coin, backend, rounds, interval),
                         ('ETH', 'cloudflare', 2, 'hourly'))
        self.assertEqual(goal, 'beat the market')
        coin, backend, rounds, interval, multi, save_rank, goal = \
            pt.parse_lab_args(
            [], coin_map)
        self.assertEqual((backend, rounds, interval),
                         ('ollama', 3, 'hourly'))
        self.assertTrue(multi)  # multi-coin check defaults on
        self.assertTrue(goal)

    def test_parse_lab_args_daily_interval(self):
        coin_map = pt.get_coins(fresh_portfolio())
        coin, backend, rounds, interval, multi, save_rank, goal = \
            pt.parse_lab_args(
            ['BTC', 'cloudflare', '5', 'daily', 'lose', 'less'],
            coin_map)
        self.assertEqual((coin, backend, rounds, interval),
                         ('BTC', 'cloudflare', 5, 'daily'))
        self.assertEqual(goal, 'lose less')
        # Interval token works in any pre-goal position; explicit
        # hourly too. 'daily' inside the goal text stays goal text.
        _, _, _, interval, _, _, goal = pt.parse_lab_args(
            ['daily', 'ETH', 'goal', 'words'], coin_map)
        self.assertEqual(interval, 'daily')
        _, _, _, interval, _, _, goal = pt.parse_lab_args(
            ['ETH', 'hourly', 'check', 'daily', 'trend'], coin_map)
        self.assertEqual(interval, 'hourly')
        self.assertEqual(goal, 'check daily trend')


class TestLabDailyMode(StrategiesFileMixin, unittest.TestCase):
    """Daily-candle lab mode + per-round rejection diagnostics."""

    def _strategy(self, name='Daily trend', window=50):
        return {'name': name, 'entry': [
                    {'indicator': 'sma', 'window': 20,
                     'op': 'crosses_above',
                     'compare_indicator': 'sma',
                     'compare_window': window}],
                'exit': [{'indicator': 'sma', 'window': 20,
                          'op': 'crosses_below',
                          'compare_indicator': 'sma',
                          'compare_window': window}],
                'position_pct': 50}

    def test_window_cap_daily_vs_hourly(self):
        big = self._strategy(window=250)
        # 250 is a fine hourly window, too large for daily (cap 200).
        ai.validate_strategy(big)
        ai.validate_strategy(big, 'hourly')
        with self.assertRaises(ValueError) as ctx:
            ai.validate_strategy(big, 'daily')
        self.assertIn('between 2 and 200 days', str(ctx.exception))
        # SMA200 itself is allowed daily.
        ai.validate_strategy(self._strategy(window=200), 'daily')

    def test_daily_prompt_units_and_cap(self):
        candles = make_candles([100 + i * 0.1 for i in range(300)])
        prompts = []

        def fake_chat(backend, messages):
            prompts.append(messages[-1]['content'])
            return json.dumps([self._strategy()])

        result = ai.run_lab('goal', 'BTC', candles, rounds=1,
                            proposals_per_round=1, chat_fn=fake_chat,
                            interval='daily')
        self.assertIn('Windows are in days, 2-200', prompts[0])
        self.assertIn('daily candles', prompts[0])
        self.assertIn('Per-candle volatility', prompts[0])
        self.assertNotIn('168', prompts[0])  # hourly examples gone
        self.assertEqual(result['interval'], 'daily')
        self.assertEqual(result['split']['interval'], 'daily')
        lines = ai.format_lab_result(result)
        self.assertIn('BTC (daily)', lines[0])
        self.assertIn('daily candles', lines[1])

    def test_hourly_prompt_unchanged(self):
        candles = make_candles([100 + i * 0.1 for i in range(300)])
        prompts = []

        def fake_chat(backend, messages):
            prompts.append(messages[-1]['content'])
            return json.dumps([self._strategy()])

        result = ai.run_lab('goal', 'BTC', candles, rounds=1,
                            proposals_per_round=1, chat_fn=fake_chat)
        self.assertIn('Windows are in hours, 2-336', prompts[0])
        self.assertIn('hourly candles', prompts[0])
        self.assertEqual(result['interval'], 'hourly')

    def test_volume_ratio_label_units(self):
        strategy = {'name': 'Vol', 'entry': [
                        {'indicator': 'volume_ratio', 'window': 24,
                         'op': '>', 'value': 1.5}],
                    'stop_loss_pct': 5}
        hourly = ai.describe_strategy(
            ai.validate_strategy(strategy), 'hourly')
        daily = ai.describe_strategy(
            ai.validate_strategy(strategy, 'daily'), 'daily')
        self.assertIn('volume vs its 24h average', hourly)
        self.assertIn('volume vs its 24-day average', daily)

    def test_sharpe_annualization_per_interval(self):
        # Same candles/strategy: daily Sharpe = hourly / sqrt(24),
        # since hourly annualizes with sqrt(24*365), daily sqrt(365).
        closes = [100 + (i % 7) * 2 - i * 0.05 for i in range(120)]
        candles = make_candles(closes)
        strategy = {'name': 'Always in', 'entry': [
                        {'indicator': 'price', 'op': '>', 'value': 1}],
                    'stop_loss_pct': 90}
        hourly = ai.backtest_strategy(candles, strategy)
        daily = ai.backtest_strategy(candles, strategy,
                                     interval='daily')
        self.assertNotEqual(hourly['sharpe'], 0.0)
        self.assertAlmostEqual(hourly['sharpe'] / daily['sharpe'],
                               24 ** 0.5, places=6)
        self.assertEqual(hourly['return_pct'], daily['return_pct'])

    def test_rejection_summary_categories(self):
        candles = make_candles([100 + i * 0.5 for i in range(200)])
        good = self._strategy('Good one')
        proposals = [
            good,
            dict(good, name='Clone'),  # duplicate
            {'name': 'Bad indicator', 'entry': [
                {'indicator': 'ichimoku', 'op': '<', 'value': 1}],
             'stop_loss_pct': 5},
            self._strategy('Too wide', window=250),  # daily cap
        ]
        progress = []
        replies = [json.dumps(proposals), '[]']  # top-up: nothing new
        result = ai.run_lab(
            'goal', 'BTC', candles, rounds=1, proposals_per_round=6,
            chat_fn=lambda b, m: replies.pop(0),
            progress=progress.append, interval='daily')
        summary = [line for line in progress
                   if 'accepted' in line]
        self.assertEqual(len(summary), 1)
        self.assertIn('Round 1: 1 accepted, 3 rejected', summary[0])
        self.assertIn('1 duplicate', summary[0])
        self.assertIn('1 unknown indicator', summary[0])
        self.assertIn('1 window out of range', summary[0])
        # Model returned fewer than asked: say so.
        self.assertIn('model returned 4 of 6 asked', summary[0])
        record = result['rounds'][0]
        self.assertEqual((record['accepted'], record['rejected'],
                          record['received'], record['asked']),
                         (1, 3, 4, 6))
        # Full reasons still recorded for the AI feedback loop.
        self.assertEqual(len(result['invalid']), 3)

    def test_rejection_summary_full_house(self):
        line = ai._round_summary_line(2, 6, [], 6, 6)
        self.assertEqual(line, 'Round 2: 6 accepted, 0 rejected.')
        line = ai._round_summary_line(
            3, 0, ['duplicate of a strategy already tried'] * 2
            + ["unknown operator '~~'"], 3, 6)
        self.assertIn('0 accepted, 3 rejected', line)
        self.assertIn('2 duplicate', line)
        self.assertIn('1 unknown operator', line)
        self.assertIn('model returned 3 of 6 asked', line)

    def test_saved_strategy_interval_round_trip(self):
        portfolio = fresh_portfolio()
        record = ai.save_strategy(portfolio, {
            'strategy': self._strategy(), 'coin': 'BTC',
            'interval': 'daily',
            'in_sample': {'return_pct': 5.0},
            'out_of_sample': {'return_pct': 2.0}, 'overfit': False})
        self.assertEqual(record['interval'], 'daily')
        self.assertEqual(ai.list_strategies(portfolio)[0]['interval'],
                         'daily')
        # A daily strategy with a 200-day window saves fine (it
        # would fail hourly validation only above 336; 250 fails
        # daily validation at save time too).
        with self.assertRaises(ValueError):
            ai.save_strategy(portfolio, {
                'strategy': self._strategy(window=250),
                'interval': 'daily'})

    def test_saved_strategy_legacy_defaults_hourly(self):
        portfolio = fresh_portfolio()
        record = ai.save_strategy(portfolio, GOOD_STRATEGY)
        self.assertEqual(record['interval'], 'hourly')
        # Legacy record without the key displays as hourly in CLI.
        portfolio['strategies'] = [{
            'name': 'Old save', 'strategy': GOOD_STRATEGY,
            'description': 'x', 'coin': 'BTC'}]
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            pt.strategies_command(portfolio, [])
        self.assertIn('Old save  (BTC, hourly)', out.getvalue())

    def test_date_range_in_header(self):
        candles = make_candles([100 + i * 0.1 for i in range(300)])
        start = 1704067200  # 2024-01-01 UTC
        for i, candle in enumerate(candles):
            candle['time'] = start + i * 86400
        result = ai.run_lab(
            'goal', 'BTC', candles, rounds=1, proposals_per_round=1,
            chat_fn=lambda b, m: json.dumps([self._strategy()]),
            interval='daily')
        self.assertEqual(result['split']['date_range'],
                         '2024-01-01 to 2024-10-26')
        lines = ai.format_lab_result(result)
        self.assertIn('Covering 2024-01-01 to 2024-10-26', lines[1])


class TestLabMultiCoin(StrategiesFileMixin, unittest.TestCase):
    """Multi-coin generalization check on validated strategies."""

    def _strategy(self):
        return {'name': 'Always in',
                'entry': [{'indicator': 'price', 'op': '>',
                           'value': 1}],
                'stop_loss_pct': 90, 'position_pct': 100}

    def test_default_coins_exclude_origin(self):
        self.assertEqual(ai.default_validate_coins('BTC'),
                         ['ETH', 'SOL', 'ADA', 'XRP', 'DOGE'])
        self.assertEqual(ai.default_validate_coins('ETH'),
                         ['BTC', 'SOL', 'ADA', 'XRP', 'DOGE'])
        self.assertNotIn('SOL', ai.default_validate_coins('sol'))

    def test_summary_math(self):
        results = [
            {'coin': 'ETH', 'return_pct': 10.0, 'buy_hold_pct': 5.0},
            {'coin': 'SOL', 'return_pct': -8.0, 'buy_hold_pct': -20.0},
            {'coin': 'ADA', 'return_pct': 2.0, 'buy_hold_pct': 4.0},
            {'coin': 'XRP', 'return_pct': -1.0, 'buy_hold_pct': 0.0},
        ]
        summary = ai.multi_coin_summary(results)
        self.assertEqual(summary['median_return_pct'], 0.5)
        self.assertEqual(summary['worst_coin'], 'SOL')
        self.assertEqual(summary['worst_return_pct'], -8.0)
        self.assertEqual(summary['beat_buy_hold'], 2)
        self.assertEqual(summary['positive'], 2)
        self.assertEqual(summary['total'], 4)
        self.assertIsNone(ai.multi_coin_summary([]))

    def test_run_lab_multi_coin_with_fetch_failure(self):
        candles = make_candles([100 + i * 0.5 for i in range(200)])
        other = {
            'ETH': make_candles([50 + i * 0.25 for i in range(200)]),
            'SOL': make_candles([200 - i * 0.5 for i in range(200)]),
            'ADA': make_candles([10.0] * 200),
            'DOGE': make_candles([20 + i * 0.05 for i in range(200)]),
        }
        fetched = []

        def fake_fetch(coin, minutes):
            fetched.append((coin, minutes))
            if coin == 'XRP':
                raise RuntimeError('Kraken said no')
            return other[coin]

        prompts = []

        def fake_chat(backend, messages):
            prompts.append(messages[-1]['content'])
            return json.dumps([self._strategy()])

        progress = []
        result = ai.run_lab(
            'goal', 'BTC', candles, rounds=1, proposals_per_round=1,
            chat_fn=fake_chat, progress=progress.append,
            interval='daily', validate_coins=True,
            fetch_fn=fake_fetch)
        self.assertEqual(result['validate_coins'],
                         ['ETH', 'SOL', 'ADA', 'XRP', 'DOGE'])
        # Each other coin fetched once, at the daily interval.
        self.assertEqual(sorted(fetched),
                         [('ADA', 1440), ('DOGE', 1440),
                          ('ETH', 1440), ('SOL', 1440),
                          ('XRP', 1440)])
        entry = result['leaderboard'][0]
        multi = entry['multi_coin']
        self.assertEqual([r['coin'] for r in multi['results']],
                         ['ETH', 'SOL', 'ADA', 'DOGE'])
        self.assertEqual([s['coin'] for s in multi['skipped']],
                         ['XRP'])
        summary = multi['summary']
        self.assertEqual(summary['total'], 4)
        self.assertEqual(summary['worst_coin'], 'SOL')
        # Always-in tracks each coin: beats B&H nowhere by much,
        # positive only where the coin rose.
        self.assertEqual(summary['positive'], 2)
        self.assertTrue(any('Multi-coin check' in line
                            for line in progress))
        self.assertTrue(any('XRP: skipped' in line
                            for line in progress))
        lines = ai.format_lab_result(result)
        self.assertTrue(any('multi-coin (ETH/SOL/ADA/DOGE): median'
                            in line and 'beat B&H' in line
                            for line in lines))
        self.assertTrue(any(line.strip().startswith('ETH +')
                            and 'B&H' in line for line in lines))
        self.assertTrue(any('XRP skipped' in line for line in lines))
        # Prompt teaches state vs cross, with the churn warning:
        # state entries re-buy after stops while the state holds.
        self.assertIn('fire ONLY on the single candle', prompts[0])
        self.assertIn('already above', prompts[0])
        self.assertIn('re-buy immediately after a stop-loss',
                      prompts[0])
        self.assertIn('causing churn', prompts[0])
        self.assertIn('prefer crosses for slow trend', prompts[0])
        # Saved record carries the summary.
        portfolio = fresh_portfolio()
        entry['coin'] = 'BTC'
        record = ai.save_strategy(portfolio, entry)
        self.assertEqual(record['multi_coin']['total'], 4)
        self.assertEqual(record['multi_coin']['worst_coin'], 'SOL')
        json.dumps(portfolio)  # summary must stay JSON-safe

    def test_multi_coin_off_by_default_and_explicit_list(self):
        candles = make_candles([100 + i * 0.5 for i in range(200)])

        def boom(coin, minutes):
            raise AssertionError('must not fetch when off')

        result = ai.run_lab(
            'goal', 'BTC', candles, rounds=1, proposals_per_round=1,
            chat_fn=lambda b, m: json.dumps([self._strategy()]),
            fetch_fn=boom)
        self.assertEqual(result['validate_coins'], [])
        self.assertNotIn('multi_coin', result['leaderboard'][0])
        # Explicit list: origin removed, duplicates dropped.
        result = ai.run_lab(
            'goal', 'BTC', candles, rounds=1, proposals_per_round=1,
            chat_fn=lambda b, m: json.dumps([self._strategy()]),
            validate_coins=['BTC', 'eth', 'ETH', 'SOL'],
            fetch_fn=lambda coin, minutes: make_candles(
                [10 + i * 0.1 for i in range(200)]))
        self.assertEqual(result['validate_coins'], ['ETH', 'SOL'])
        self.assertEqual(
            result['leaderboard'][0]['multi_coin']['summary']
            ['total'], 2)

    def test_cli_multi_single_tokens(self):
        coin_map = pt.get_coins(fresh_portfolio())
        _, _, _, _, multi, _, goal = pt.parse_lab_args(
            ['BTC', 'daily', 'single', 'lose', 'less'], coin_map)
        self.assertFalse(multi)
        self.assertEqual(goal, 'lose less')
        _, _, _, _, multi, _, goal = pt.parse_lab_args(
            ['multi', 'BTC', 'check', 'single', 'coin'], coin_map)
        self.assertTrue(multi)
        # 'single' inside goal text stays goal text.
        self.assertEqual(goal, 'check single coin')


class TestLabTopup(unittest.TestCase):
    """Proposal top-up calls: Llama returns 1-2 of 6 asked, so a
    short round asks again for the remainder (max 2 top-ups, total
    calls per round capped at 5 including parse retries)."""

    def _strategy(self, name, position):
        return {'name': name, 'entry': [
                    {'indicator': 'sma', 'window': 2, 'op': '>',
                     'compare_indicator': 'sma', 'compare_window': 3}],
                'exit': [{'indicator': 'sma', 'window': 2, 'op': '<',
                          'compare_indicator': 'sma',
                          'compare_window': 3}],
                'stop_loss_pct': 50, 'position_pct': position}

    def _candles(self):
        return make_candles([100 + i * 0.5 for i in range(200)])

    def _run(self, replies, proposals=6):
        prompts = []

        def fake_chat(backend, messages):
            prompts.append(messages[-1]['content'])
            return replies[len(prompts) - 1]

        progress = []
        result = ai.run_lab('goal', 'BTC', self._candles(), rounds=1,
                            proposals_per_round=proposals,
                            chat_fn=fake_chat,
                            progress=progress.append)
        return result, prompts, progress

    def test_two_two_two_tops_up_to_six(self):
        batches = [[self._strategy('Alpha', 40),
                    self._strategy('Beta', 45)],
                   [self._strategy('Gamma', 50),
                    self._strategy('Delta', 55)],
                   [self._strategy('Epsilon', 60),
                    self._strategy('Zeta', 65)]]
        result, prompts, progress = self._run(
            [json.dumps(b) for b in batches])
        # Three calls stack 2+2+2 into a full round of 6.
        self.assertEqual(len(prompts), 3)
        self.assertEqual(len(result['leaderboard']), 6)
        record = result['rounds'][0]
        self.assertEqual((record['accepted'], record['rejected'],
                          record['received'], record['asked'],
                          record['calls'], record['topups']),
                         (6, 0, 6, 6, 3, 2))
        self.assertIn('Round 1: 6 accepted, 0 rejected',
                      record['summary'])
        self.assertTrue(any('model returned 2 of 6; topping up '
                            '(call 2)' in line for line in progress))
        self.assertTrue(any('model returned 4 of 6; topping up '
                            '(call 3)' in line for line in progress))
        # Top-up prompts ask for the remainder and list what was
        # already proposed (names and rules), demanding different.
        self.assertIn('exactly 4 NEW strategies', prompts[1])
        self.assertIn('different from every strategy already '
                      'proposed', prompts[1])
        self.assertIn('Alpha', prompts[1])
        self.assertIn('"position_pct": 40', prompts[1])
        self.assertIn('exactly 2 NEW strategies', prompts[2])
        self.assertIn('Gamma', prompts[2])

    def test_stops_when_topup_brings_nothing_new(self):
        replies = [json.dumps([self._strategy('Alpha', 40),
                               self._strategy('Beta', 45)]),
                   '[]']
        result, prompts, progress = self._run(replies)
        # One top-up, empty reply, no second top-up call.
        self.assertEqual(len(prompts), 2)
        self.assertEqual(len(result['leaderboard']), 2)
        record = result['rounds'][0]
        self.assertEqual((record['calls'], record['topups']),
                         (2, 1))
        self.assertIn('model returned 2 of 6 asked',
                      record['summary'])
        self.assertTrue(any('no new proposals' in line
                            for line in progress))

    def test_unparseable_topup_retries_then_stops(self):
        replies = [json.dumps([self._strategy('Alpha', 40),
                               self._strategy('Beta', 45)]),
                   'no json', 'still no json', 'nope']
        result, prompts, progress = self._run(replies)
        # Top-up earns its parse retries (3 attempts), then the
        # round keeps its 2 strategies instead of topping up again.
        self.assertEqual(len(prompts), 4)
        self.assertEqual(len(result['leaderboard']), 2)
        self.assertEqual(result['rounds'][0]['calls'], 4)
        self.assertEqual(result['rounds'][0]['topups'], 1)

    def test_call_cap_shared_by_retries_and_topups(self):
        # Initial reply needs 2 parse retries, then returns 2 of 6;
        # the top-up's garbage retries would exceed the cap of 5
        # total calls, so the round stops at exactly 5.
        replies = ['garbage', 'garbage',
                   json.dumps([self._strategy('Alpha', 40),
                               self._strategy('Beta', 45)]),
                   'garbage', 'garbage', 'garbage', 'garbage']
        result, prompts, progress = self._run(replies)
        self.assertEqual(len(prompts), ai.MAX_CALLS_PER_ROUND)
        self.assertEqual(result['rounds'][0]['calls'],
                         ai.MAX_CALLS_PER_ROUND)
        self.assertEqual(len(result['leaderboard']), 2)

    def test_dedupe_and_summary_aggregate_across_topups(self):
        alpha = self._strategy('Alpha', 40)
        replies = [
            json.dumps([alpha, self._strategy('Beta', 45)]),
            # Clone of Alpha under a new name: duplicate, rejected.
            json.dumps([dict(alpha, name='Alpha clone'),
                        self._strategy('Gamma', 50)]),
            json.dumps([self._strategy('Delta', 55),
                        self._strategy('Epsilon', 60)]),
        ]
        result, prompts, progress = self._run(replies)
        self.assertEqual(len(prompts), 3)
        self.assertEqual({e['name'] for e in result['leaderboard']},
                         {'Alpha', 'Beta', 'Gamma', 'Delta',
                          'Epsilon'})
        self.assertEqual(len(result['invalid']), 1)
        self.assertIn('duplicate', result['invalid'][0]['error'])
        # Summary aggregates all three calls.
        record = result['rounds'][0]
        self.assertEqual((record['accepted'], record['rejected'],
                          record['received']), (5, 1, 6))
        self.assertIn('Round 1: 5 accepted, 1 rejected '
                      '(1 duplicate)', record['summary'])

    def test_prompt_churn_warning_both_intervals(self):
        for interval in ('hourly', 'daily'):
            schema = ai._rule_schema(interval)
            self.assertIn('fire ONLY on the single candle', schema)
            self.assertIn('suit slow trend entries', schema)
            self.assertIn('re-buy immediately after a stop-loss',
                          schema)
            self.assertIn('causing churn', schema)
            self.assertIn('prefer crosses for slow trend', schema)
            self.assertIn('avoid tight stops', schema)


class TestLabSaveRankAndFlagFixes(StrategiesFileMixin, unittest.TestCase):
    """Save any rank; overfit flag vs buy-and-hold; AND-cross
    prompt warning; multi-coin summary over traded coins only."""

    def test_overfit_flag_against_buy_hold(self):
        # James's Trend Rider Revised (BTC daily): +9.18% in,
        # -5.60% out vs buy-and-hold -36.05% — goal met, no flag.
        self.assertIsNone(ai.overfit_reason(
            {'return_pct': 9.18, 'max_drawdown_pct': 3.0},
            {'return_pct': -5.60, 'max_drawdown_pct': 5.6,
             'buy_hold_pct': -36.05}))
        # Positive in, negative out AND worse than buy-and-hold:
        # flagged, in a falling market too.
        self.assertIn('trailed buy-and-hold', ai.overfit_reason(
            {'return_pct': 9.18, 'max_drawdown_pct': 3.0},
            {'return_pct': -40.0, 'max_drawdown_pct': 5.6,
             'buy_hold_pct': -36.05}))
        # Positive in, small loss out while buy-and-hold rose:
        # still flagged (worse than min(0, buy-and-hold)).
        self.assertIn('lost money', ai.overfit_reason(
            {'return_pct': 5.0, 'max_drawdown_pct': 2.0},
            {'return_pct': -1.0, 'max_drawdown_pct': 3.0,
             'buy_hold_pct': 8.78}))
        # Drawdown blowup still flags even when it beat a
        # cratering buy-and-hold.
        self.assertIn('drawdown blew up', ai.overfit_reason(
            {'return_pct': 9.18, 'max_drawdown_pct': 3.0},
            {'return_pct': -5.60, 'max_drawdown_pct': 20.0,
             'buy_hold_pct': -36.05}))

    def test_prompt_and_cross_warning_both_intervals(self):
        for interval in ('hourly', 'daily'):
            schema = ai._rule_schema(interval)
            self.assertIn('Never AND two crosses_* entry '
                          'conditions', schema)
            self.assertIn('exact same candle', schema)
            self.assertIn('ONE cross as the trigger', schema)

    def test_multi_summary_traded_only(self):
        # James's Slow EMA Rider shape: 2 traded coins, 3 that
        # never traded at 0.00% in a crash. The idle coins must
        # not flatter the median or count as beat-B&H wins.
        results = [
            {'coin': 'BTC', 'return_pct': -4.26,
             'buy_hold_pct': -36.06, 'max_drawdown_pct': 1.0, 'trade_count': 2},
            {'coin': 'SOL', 'return_pct': -4.62,
             'buy_hold_pct': -28.86, 'max_drawdown_pct': 1.0, 'trade_count': 2},
            {'coin': 'ADA', 'return_pct': 0.0,
             'buy_hold_pct': -47.02, 'max_drawdown_pct': 1.0, 'trade_count': 0},
            {'coin': 'XRP', 'return_pct': 0.0,
             'buy_hold_pct': -40.46, 'max_drawdown_pct': 1.0, 'trade_count': 0},
            {'coin': 'DOGE', 'return_pct': 0.0,
             'buy_hold_pct': -51.75, 'max_drawdown_pct': 1.0, 'trade_count': 0},
        ]
        summary = ai.multi_coin_summary(results)
        self.assertEqual((summary['traded'], summary['total']),
                         (2, 5))
        self.assertAlmostEqual(summary['median_return_pct'], -4.44)
        self.assertEqual(summary['worst_coin'], 'SOL')
        self.assertEqual(summary['beat_buy_hold'], 2)
        self.assertEqual(summary['positive'], 0)
        lines = ai.format_multi_coin(
            {'results': results, 'skipped': [], 'summary': summary})
        self.assertIn('median -4.4%', lines[0])
        self.assertIn('beat B&H 2/2', lines[0])
        self.assertIn('traded 2/5', lines[0])
        self.assertEqual(len(lines), 6)  # per-coin lines kept
        self.assertIn('traded 2/5',
                      ai.format_multi_summary_short(summary))

    def test_multi_summary_never_traded_anywhere(self):
        results = [
            {'coin': 'ETH', 'return_pct': 0.0,
             'buy_hold_pct': -25.45, 'max_drawdown_pct': 1.0, 'trade_count': 0},
            {'coin': 'SOL', 'return_pct': 0.0,
             'buy_hold_pct': -28.85, 'max_drawdown_pct': 1.0, 'trade_count': 0},
        ]
        summary = ai.multi_coin_summary(results)
        self.assertIsNone(summary['median_return_pct'])
        self.assertEqual((summary['traded'], summary['total']),
                         (0, 2))
        lines = ai.format_multi_coin(
            {'results': results, 'skipped': [], 'summary': summary})
        self.assertIn('never traded on any checked coin', lines[0])
        self.assertIn('traded 0/2', lines[0])
        self.assertIn('never traded',
                      ai.format_multi_summary_short(summary))
        # Saved record stays JSON-safe with a None median, and the
        # saved-strategies listing renders it.
        portfolio = fresh_portfolio()
        record = ai.save_strategy(portfolio, {
            'strategy': GOOD_STRATEGY, 'coin': 'BTC',
            'multi_coin': {'summary': summary}})
        json.dumps(portfolio)
        self.assertIsNone(record['multi_coin']['median_return_pct'])
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            pt.strategies_command(portfolio, [])
        self.assertIn('multi-coin never traded (traded 0/2)',
                      out.getvalue())

    def test_multi_summary_legacy_without_trade_count(self):
        # Results/summaries predating trade_count count as traded;
        # a legacy saved summary (no 'traded') still renders.
        summary = ai.multi_coin_summary([
            {'coin': 'ETH', 'return_pct': 10.0,
             'buy_hold_pct': 5.0}])
        self.assertEqual((summary['traded'], summary['total']),
                         (1, 1))
        legacy = {'median_return_pct': 1.5, 'beat_buy_hold': 3,
                  'total': 5}
        self.assertEqual(ai.format_multi_summary_short(legacy),
                         'multi-coin median +1.5%, beat B&H 3/5')
        self.assertIsNone(ai.format_multi_summary_short(None))

    def _result(self):
        board = []
        for name in ('First', 'Second', 'Dual SMA Crossover'):
            board.append({'name': name, 'strategy': dict(
                GOOD_STRATEGY, name=name)})
        return {'coin': 'BTC', 'interval': 'daily',
                'leaderboard': board}

    def test_leaderboard_entry_any_rank(self):
        result = self._result()
        entry = ai.leaderboard_entry(result, 3)
        self.assertEqual(entry['name'], 'Dual SMA Crossover')
        self.assertEqual((entry['coin'], entry['interval']),
                         ('BTC', 'daily'))
        # Copy: stamping must not mutate the board entry.
        self.assertNotIn('coin', result['leaderboard'][2])
        portfolio = fresh_portfolio()
        record = ai.save_strategy(portfolio, entry)
        self.assertEqual(record['name'], 'Dual SMA Crossover')
        for bad in (0, 4, -1):
            with self.assertRaises(ValueError) as ctx:
                ai.leaderboard_entry(result, bad)
            self.assertIn('leaderboard has 3 strategies',
                          str(ctx.exception))

    def test_parse_lab_args_save_rank(self):
        coin_map = pt.get_coins(fresh_portfolio())
        *_, save_rank, goal = pt.parse_lab_args(
            ['BTC', 'cloudflare', '5', 'daily', 'save-rank=5',
             'lose', 'less'], coin_map)
        self.assertEqual(save_rank, 5)
        self.assertEqual(goal, 'lose less')
        # Token works in any pre-goal position; absent -> None.
        *_, save_rank, goal = pt.parse_lab_args(
            ['save-rank=2', 'ETH', 'goal'], coin_map)
        self.assertEqual((save_rank, goal), (2, 'goal'))
        *_, save_rank, _ = pt.parse_lab_args(['ETH', 'goal'],
                                             coin_map)
        self.assertIsNone(save_rank)
        # Inside goal text it stays goal text.
        *_, save_rank, goal = pt.parse_lab_args(
            ['ETH', 'check', 'save-rank=5', 'please'], coin_map)
        self.assertIsNone(save_rank)
        self.assertEqual(goal, 'check save-rank=5 please')
        # Malformed tokens are an error, not silent goal text.
        for bad in ('save-rank=0', 'save-rank=abc', 'save-rank',
                    'save-rank='):
            with self.assertRaises(ValueError):
                pt.parse_lab_args(['BTC', bad, 'goal'], coin_map)


class TestLiveStrategyRuns(StrategiesFileMixin, unittest.TestCase):
    """Stage 1 live execution: approval-gated, closed-candle signals,
    strategy position tracked apart from manual holdings."""

    def _portfolio_and_record(self, strategy=None, coin='BTC',
                              interval='hourly'):
        portfolio = fresh_portfolio()
        record = ai.save_strategy(portfolio, {
            'strategy': strategy or {
                'name': 'Trend follower',
                'entry': [{'indicator': 'price', 'op': '>',
                           'value': 105}],
                'exit': [{'indicator': 'price', 'op': '<',
                          'value': 95}],
                'position_pct': 50},
            'coin': coin, 'interval': interval})
        return portfolio, record

    def _timed_candles(self, closes, start=1700000000, step=3600):
        candles = make_candles(closes)
        for i, candle in enumerate(candles):
            candle['time'] = start + i * step
        return candles

    def test_incomplete_last_candle_ignored(self):
        portfolio, record = self._portfolio_and_record()
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        # The forming candle at 110 would flip entry on; it must be
        # ignored until it closes.
        candles = self._timed_candles([100.0, 100.0, 110.0])
        forming_now = candles[-1]['time'] + 1800
        signal = ai.evaluate_strategy(record, run, candles,
                                      current_price=110.0,
                                      now=forming_now)
        self.assertEqual(signal['action'], 'hold')
        self.assertEqual(signal['closed_candles'], 2)
        self.assertEqual(signal['signal_time'], candles[1]['time'])
        self.assertFalse(signal['entry_met'])
        # Once it closes, the same candle does signal.
        closed_now = candles[-1]['time'] + 3600
        signal = ai.evaluate_strategy(record, run, candles,
                                      current_price=110.0,
                                      now=closed_now)
        self.assertEqual(signal['action'], 'buy')

    def test_state_entry_buy_and_reactivation_keeps_benchmark(self):
        portfolio, record = self._portfolio_and_record()
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        again = ai.activate_strategy(portfolio, record, 'BTC', 120.0)
        self.assertIs(again, run)
        self.assertEqual(run['benchmark_price'], 100.0)
        self.assertEqual(len(portfolio['strategy_runs']), 1)
        signal = ai.evaluate_strategy(
            record, run, self._timed_candles([100.0, 110.0]),
            current_price=110.0)
        self.assertEqual(signal['action'], 'buy')
        self.assertIn('price above 105', signal['reason'])
        self.assertTrue(signal['entry_conditions'][0]['met'])

    def test_flat_exit_signal_is_hold(self):
        portfolio, record = self._portfolio_and_record()
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        signal = ai.evaluate_strategy(
            record, run, self._timed_candles([100.0, 90.0]),
            current_price=90.0)
        self.assertEqual(signal['action'], 'hold')
        self.assertTrue(signal['exit_met'])
        self.assertIn('nothing to sell', signal['reason'])

    def test_in_position_exit_signal_sells(self):
        portfolio, record = self._portfolio_and_record()
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        run.update(position_amount=2.0, entry_price=100.0,
                   peak_price=100.0)
        signal = ai.evaluate_strategy(
            record, run, self._timed_candles([100.0, 90.0]),
            current_price=90.0)
        self.assertEqual(signal['action'], 'sell')
        self.assertIn('Exit rule met', signal['reason'])
        self.assertIsNone(signal['protective'])

    def test_protective_stop_beats_exit_rule_and_peak_updates(self):
        strategy = {
            'name': 'Guarded trend',
            'entry': [{'indicator': 'price', 'op': '>', 'value': 105}],
            'exit': [{'indicator': 'price', 'op': '<', 'value': 50}],
            'stop_loss_pct': 10, 'trailing_stop_pct': 8,
            'position_pct': 50}
        portfolio, record = self._portfolio_and_record(strategy)
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        run.update(position_amount=1.0, entry_price=100.0,
                   peak_price=100.0)
        # Closed candle says hold (120, exit nowhere near), but the
        # live price is through the 10% stop: protective wins.
        signal = ai.evaluate_strategy(
            record, run, self._timed_candles([110.0, 120.0]),
            current_price=89.0)
        self.assertEqual(signal['action'], 'sell')
        self.assertEqual(signal['protective'], 'stop-loss')
        self.assertIn('Stop-loss 10% hit', signal['reason'])
        # Peak folds up on a check, then trailing stop uses it.
        run.update(peak_price=100.0)
        signal = ai.evaluate_strategy(
            record, run, self._timed_candles([110.0, 120.0]),
            current_price=130.0)
        self.assertEqual(signal['action'], 'hold')
        self.assertEqual(run['peak_price'], 130.0)
        signal = ai.evaluate_strategy(
            record, run, self._timed_candles([110.0, 120.0]),
            current_price=119.0)  # below 130 * 0.92 = 119.6
        self.assertEqual(signal['action'], 'sell')
        self.assertEqual(signal['protective'], 'trailing stop')

    def test_execute_buy_tags_history_and_blocks_double_buy(self):
        portfolio, record = self._portfolio_and_record()
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        signal = ai.evaluate_strategy(
            record, run, self._timed_candles([100.0, 110.0]),
            current_price=110.0)
        trade = ai.execute_strategy_signal(
            portfolio, record, run, 'BTC', signal, 110.0)
        # 50% of $10,000 available cash.
        self.assertEqual(trade['dollars'], 5000.0)
        self.assertEqual(portfolio['cash'], 5000.0)
        self.assertEqual(portfolio['history'][-1]['source'],
                         'strategy:Trend follower')
        self.assertAlmostEqual(run['position_amount'],
                               trade['amount'])
        self.assertEqual((run['entry_price'], run['peak_price']),
                         (110.0, 110.0))
        self.assertEqual(run['invested_total'], 5000.0)
        self.assertEqual(run['trades'], 1)
        # Entry rule still met, but in position: hold, and a direct
        # second execute is refused too.
        signal = ai.evaluate_strategy(
            record, run, self._timed_candles([110.0, 115.0]),
            current_price=115.0)
        self.assertEqual(signal['action'], 'hold')
        self.assertIn('no double-buy', signal['reason'])
        with self.assertRaises(ValueError):
            ai.execute_strategy_signal(
                portfolio, record, run, 'BTC',
                {'action': 'buy'}, 115.0)
        with self.assertRaises(ValueError):
            ai.execute_strategy_signal(
                portfolio, record, run, 'BTC',
                {'action': 'hold'}, 115.0)

    def test_execute_sell_leaves_manual_holdings_untouched(self):
        portfolio, record = self._portfolio_and_record()
        # Coin bought by hand first: 2 BTC sitting in holdings.
        portfolio['holdings']['BTC'] = 2.0
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        ai.execute_strategy_signal(
            portfolio, record, run, 'BTC', {'action': 'buy'}, 100.0)
        strategy_amount = run['position_amount']
        self.assertAlmostEqual(portfolio['holdings']['BTC'],
                               2.0 + strategy_amount)
        cash_before = portfolio['cash']
        trade = ai.execute_strategy_signal(
            portfolio, record, run, 'BTC', {'action': 'sell'}, 120.0)
        self.assertAlmostEqual(portfolio['holdings']['BTC'], 2.0)
        self.assertEqual(portfolio['history'][-1]['source'],
                         'strategy:Trend follower')
        self.assertEqual(portfolio['history'][-1]['type'], 'sell')
        self.assertAlmostEqual(
            run['returned_total'],
            trade['dollars'] - trade['fee'])
        self.assertAlmostEqual(
            portfolio['cash'],
            cash_before + trade['dollars'] - trade['fee'])
        self.assertEqual(run['position_amount'], 0.0)
        self.assertIsNone(run['entry_price'])
        self.assertIsNone(run['peak_price'])
        self.assertEqual(run['trades'], 2)

    def test_execute_sell_refused_when_manual_sale_ate_position(self):
        portfolio, record = self._portfolio_and_record()
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        run.update(position_amount=1.0, entry_price=100.0,
                   peak_price=100.0)
        portfolio['holdings']['BTC'] = 0.5  # manual sale ate half
        cash_before = portfolio['cash']
        with self.assertRaises(ValueError) as ctx:
            ai.execute_strategy_signal(
                portfolio, record, run, 'BTC',
                {'action': 'sell'}, 90.0)
        self.assertIn('manual sale', str(ctx.exception))
        # No partial change anywhere.
        self.assertEqual(portfolio['holdings']['BTC'], 0.5)
        self.assertEqual(portfolio['cash'], cash_before)
        self.assertEqual(portfolio['history'], [])
        self.assertEqual(run['position_amount'], 1.0)

    def test_status_pnl_vs_buy_and_hold_math(self):
        run = {'name': 'Trend follower', 'coin': 'BTC',
               'started_at': '2026-12-25 09:00:00',
               'benchmark_price': 100.0, 'position_amount': 5.0,
               'entry_price': 180.0, 'peak_price': 220.0,
               'invested_total': 1000.0, 'returned_total': 200.0,
               'trades': 3}
        status = ai.strategy_status(run, 220.0)
        self.assertEqual(status['position_value'], 1100.0)
        # 200 returned + 1100 open - 1000 invested = +300 = +30%.
        self.assertEqual(status['pnl_dollars'], 300.0)
        self.assertEqual(status['pnl_pct'], 30.0)
        # Coin itself doubled-plus since activation: 100 -> 220.
        self.assertAlmostEqual(status['buy_hold_pct'], 120.0)
        self.assertIn('strategy P/L $+300.00 (+30.00%',
                      status['summary'])
        self.assertIn('buy-and-hold BTC since activation +120.00%',
                      status['summary'])
        # No price (fetch failed): say so, never guess.
        status = ai.strategy_status(run, None)
        self.assertIsNone(status['pnl_dollars'])
        self.assertIn('unavailable', status['summary'])

    def test_delete_blocked_with_open_position(self):
        portfolio, record = self._portfolio_and_record()
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        run['position_amount'] = 0.25
        with self.assertRaises(ValueError) as ctx:
            ai.delete_strategy(portfolio, 1)
        self.assertIn('open strategy position', str(ctx.exception))
        self.assertEqual(len(ai.list_strategies(portfolio)), 1)
        run['position_amount'] = 0.0
        deleted = ai.delete_strategy(portfolio, 'Trend follower')
        self.assertEqual(deleted['name'], 'Trend follower')
        # The flat run's P/L record survives deletion.
        self.assertEqual(len(portfolio['strategy_runs']), 1)

    def test_reset_clears_runs_and_old_files_normalize(self):
        old = pt.normalize_portfolio({'cash': 10000, 'holdings': {}})
        self.assertEqual(old['strategy_runs'], [])
        portfolio, record = self._portfolio_and_record()
        ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        pt.reset_portfolio(portfolio)
        self.assertEqual(portfolio['strategy_runs'], [])
        # Definitions survive reset; only runs are account state.
        self.assertEqual(len(portfolio['strategies']), 1)

    def test_insufficient_candles_hold_with_reason(self):
        strategy = {
            'name': 'Slow SMA',
            'entry': [{'indicator': 'sma', 'window': 20,
                       'op': 'crosses_above',
                       'compare_indicator': 'sma',
                       'compare_window': 50}],
            'exit': [{'indicator': 'price', 'op': '<', 'value': 50}],
            'position_pct': 50}
        portfolio, record = self._portfolio_and_record(
            strategy, interval='daily')
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        signal = ai.evaluate_strategy(
            record, run, make_candles([100.0, 101.0, 102.0]),
            current_price=102.0)
        self.assertEqual(signal['action'], 'hold')
        self.assertIn('Not enough closed candles',
                      signal['reason'])
        # No closed candle at all (now before the first close).
        candles = self._timed_candles([100.0], step=86400)
        signal = ai.evaluate_strategy(
            record, run, candles, current_price=100.0,
            now=candles[0]['time'] + 3600)
        self.assertEqual(signal['action'], 'hold')
        self.assertIn('No closed candle yet', signal['reason'])

    def test_get_saved_strategy_by_index_and_name(self):
        portfolio, record = self._portfolio_and_record()
        self.assertIs(ai.get_saved_strategy(portfolio, 1), record)
        self.assertIs(ai.get_saved_strategy(portfolio, '1'), record)
        self.assertIs(
            ai.get_saved_strategy(portfolio, 'Trend follower'),
            record)
        for bad in (0, 2, 'nope'):
            with self.assertRaises(ValueError):
                ai.get_saved_strategy(portfolio, bad)

    def test_cli_run_is_approval_gated_and_status_lists_runs(self):
        import io
        import time
        from contextlib import redirect_stdout
        portfolio, record = self._portfolio_and_record()
        now = int(time.time())
        candles = self._timed_candles(
            [100.0, 100.0, 110.0], start=now - 3 * 3600 - 60)
        out = io.StringIO()
        with patch.object(pt, 'fetch_candles',
                          return_value=candles), \
                patch.object(pt, 'fetch_price',
                             return_value=110.0), \
                patch.object(pt, 'save_portfolio') as save, \
                patch('builtins.input', return_value='n'), \
                redirect_stdout(out):
            pt.strategies_command(portfolio, ['run', '1'])
        text = out.getvalue()
        self.assertIn('Signal: BUY', text)
        self.assertIn('Proposed paper trade: BUY $5,000.00', text)
        self.assertIn('Not approved', text)
        self.assertEqual(portfolio['history'], [])
        self.assertEqual(len(portfolio['strategy_runs']), 1)
        save.assert_called()  # activation state still saved
        # Approving executes exactly once, tagged in history.
        out = io.StringIO()
        with patch.object(pt, 'fetch_candles',
                          return_value=candles), \
                patch.object(pt, 'fetch_price',
                             return_value=110.0), \
                patch.object(pt, 'save_portfolio'), \
                patch('builtins.input', return_value='y'), \
                redirect_stdout(out):
            pt.strategies_command(portfolio, ['run', '1', 'BTC'])
        self.assertIn('Done: BUY', out.getvalue())
        self.assertEqual(len(portfolio['history']), 1)
        self.assertEqual(portfolio['history'][0]['source'],
                         'strategy:Trend follower')
        # Status lists the run with P/L vs buy-and-hold.
        out = io.StringIO()
        with patch.object(pt, 'fetch_prices',
                          return_value={'BTC': 121.0}), \
                redirect_stdout(out):
            pt.strategies_command(portfolio, ['status'])
        text = out.getvalue()
        self.assertIn('Strategy runs (1):', text)
        self.assertIn('buy-and-hold BTC since activation +10.00%',
                      text)
        # Fetch failure: status still prints, P/L marked missing.
        out = io.StringIO()
        boom = pt.requests.exceptions.RequestException('down')
        with patch.object(pt, 'fetch_prices', side_effect=boom), \
                patch.object(pt, 'fetch_price', side_effect=boom), \
                redirect_stdout(out):
            pt.strategies_command(portfolio, ['status'])
        self.assertIn('could not fetch', out.getvalue())
        self.assertIn('unavailable', out.getvalue())
        # No runs yet: clean message, no network.
        out = io.StringIO()
        with redirect_stdout(out):
            pt.strategies_command(fresh_portfolio(), ['status'])
        self.assertIn('No strategy runs yet', out.getvalue())


class TestSavedStrategyBacktest(StrategiesFileMixin, unittest.TestCase):
    """`strategies backtest`: full-window replay of a saved rule,
    read-only, same numbers in CLI and GUIs."""

    def _portfolio_and_record(self, interval='daily'):
        portfolio = fresh_portfolio()
        record = ai.save_strategy(portfolio, {
            'strategy': {
                'name': 'Trend follower',
                'entry': [{'indicator': 'price', 'op': '>',
                           'value': 105}],
                'exit': [{'indicator': 'price', 'op': '<',
                          'value': 95}],
                'position_pct': 50},
            'coin': 'BTC', 'interval': interval})
        return portfolio, record

    def _timed_candles(self, closes, start=1700000000, step=86400):
        candles = make_candles(closes)
        for i, candle in enumerate(candles):
            candle['time'] = start + i * step
        return candles

    def test_full_window_replay_and_format(self):
        _portfolio, record = self._portfolio_and_record()
        candles = self._timed_candles(
            [100.0, 110.0, 120.0, 90.0, 100.0])
        result = ai.backtest_saved_strategy(
            record, candles, coin='ETH')
        self.assertEqual(result['coin'], 'ETH')
        self.assertEqual(result['interval'], 'daily')
        self.assertEqual([t['action'] for t in result['trades']],
                         ['buy', 'sell'])
        self.assertEqual(result['trades'][0]['price'], 110.0)
        self.assertFalse(result['dropped_forming'])
        lines = ai.format_saved_backtest(result)
        text = '\n'.join(lines)
        self.assertIn("Backtest 'Trend follower' on ETH "
                      "(daily candles)", text)
        self.assertIn('Window: 5 daily candles', text)
        self.assertIn('full window, no 70/30 split', text)
        self.assertIn('Buy-and-hold:', text)
        self.assertIn('Max drawdown', text)
        self.assertIn('Sharpe', text)
        self.assertIn('2 trades (1 buys, 1 sells)', text)
        self.assertIn('BUY  at $110.00 (entry rule)', text)
        self.assertIn('SELL at $90.00 (exit rule)', text)
        self.assertIn('not fresh', text)

    def test_forming_candle_excluded(self):
        _portfolio, record = self._portfolio_and_record()
        candles = self._timed_candles([100.0, 110.0, 120.0, 130.0])
        # Last daily candle still forming: a buy on it would be a
        # trade that can un-fire, so it is dropped.
        now = candles[-1]['time'] + 3600
        result = ai.backtest_saved_strategy(
            record, candles, coin='BTC', now=now)
        self.assertTrue(result['dropped_forming'])
        self.assertEqual(len(result['used_candles']), 3)
        text = '\n'.join(ai.format_saved_backtest(result))
        self.assertIn('still-forming candle excluded', text)
        with self.assertRaises(ValueError):
            ai.backtest_saved_strategy(
                record, candles[:2], coin='BTC',
                now=candles[1]['time'] + 3600)

    def test_never_traded_format(self):
        _portfolio, record = self._portfolio_and_record()
        result = ai.backtest_saved_strategy(
            record, self._timed_candles([50.0, 51.0, 52.0]),
            coin='BTC')
        self.assertEqual(result['trade_count'], 0)
        self.assertEqual(result['return_pct'], 0.0)
        text = '\n'.join(ai.format_saved_backtest(result))
        self.assertIn('No trades', text)
        self.assertIn('flat at the end', text)

    def test_cli_backtest_other_coin_and_errors(self):
        import io
        from contextlib import redirect_stdout
        portfolio, _record = self._portfolio_and_record()
        candles = self._timed_candles(
            [100.0, 110.0, 120.0, 90.0])
        out = io.StringIO()
        with patch.object(pt, 'fetch_candles',
                          return_value=candles) as fetch, \
                redirect_stdout(out):
            pt.strategies_command(
                portfolio, ['backtest', '1', 'eth'])
        text = out.getvalue()
        self.assertIn("Backtest 'Trend follower' on ETH", text)
        self.assertEqual(fetch.call_args[0][0], 'ETH')
        self.assertEqual(fetch.call_args[1]['interval'], 1440)
        # Read-only: no run activated, no trade, cash untouched.
        self.assertEqual(portfolio.get('strategy_runs'), [])
        self.assertEqual(portfolio['history'], [])
        self.assertEqual(portfolio['cash'], 10000)
        # Errors: no saved #9, unknown coin, usage, fetch failure.
        for args, needle in (
                (['backtest', '9'], 'No saved strategy #9'),
                (['backtest', '1', 'NOPE'], "unknown coin 'NOPE'"),
                (['backtest'], 'Usage:'),
                (['backtest', '1', 'BTC', 'extra'], 'Usage:')):
            out = io.StringIO()
            with redirect_stdout(out):
                pt.strategies_command(portfolio, args)
            self.assertIn(needle, out.getvalue(), args)
        out = io.StringIO()
        boom = pt.requests.exceptions.RequestException('down')
        with patch.object(pt, 'fetch_candles', side_effect=boom), \
                redirect_stdout(out):
            pt.strategies_command(portfolio, ['backtest', '1'])
        self.assertIn('Error: down', out.getvalue())


class TestStrategiesFile(StrategiesFileMixin, unittest.TestCase):
    """strategies.json: definitions separate from portfolio.json,
    auto-migration, corrupt recovery, reset keeps them."""

    def _record(self, name='Trend follower'):
        saved = []
        return ai.save_strategy(saved, {
            'name': name,
            'entry': [{'indicator': 'price', 'op': '>', 'value': 105}],
            'exit': [{'indicator': 'price', 'op': '<', 'value': 95}],
            'position_pct': 50}), saved

    def test_save_load_roundtrip_pretty_and_backup(self):
        record, saved = self._record()
        pt.save_strategies(saved)
        with open(self.strategies_path) as f:
            text = f.read()
        self.assertIn('\n  {\n', text)  # pretty-printed for git
        self.assertEqual(pt.load_strategies(), saved)
        pt.save_strategies([])  # second save keeps previous as .bak
        with open(self.strategies_path + '.bak') as f:
            self.assertEqual(json.load(f), saved)
        self.assertEqual(pt.load_strategies(), [])

    def test_env_override_and_beside_portfolio_path(self):
        self.assertEqual(pt.strategies_path(), self.strategies_path)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                pt.strategies_path(os.path.join('tmp', 'x', 'portfolio.json')),
                os.path.join('tmp', 'x', 'strategies.json'))
            self.assertEqual(pt.strategies_path(), 'strategies.json')

    def test_migration_from_legacy_portfolio_on_load(self):
        record, saved = self._record()
        portfolio = fresh_portfolio()
        portfolio['strategies'] = saved
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            loaded = pt.load_strategies(portfolio)
        self.assertEqual(loaded, saved)
        self.assertIn('Moved 1 saved strategy', out.getvalue())
        self.assertTrue(os.path.exists(self.strategies_path))
        # Next portfolio save drops the legacy key for good.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'portfolio.json')
            pt.save_portfolio(portfolio, path)
            with open(path) as f:
                self.assertNotIn('strategies', json.load(f))

    def test_migration_on_portfolio_save_before_any_load(self):
        # CLI startup / GUI ticks save the portfolio immediately;
        # that save alone must migrate, never lose definitions.
        record, saved = self._record()
        portfolio = fresh_portfolio()
        portfolio['strategies'] = saved
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'portfolio.json')
            pt.save_portfolio(portfolio, path)
            with open(path) as f:
                self.assertNotIn('strategies', json.load(f))
        self.assertEqual(pt.load_strategies(), saved)

    def test_strategies_file_wins_over_legacy(self):
        record, saved = self._record()
        pt.save_strategies(saved)
        portfolio = fresh_portfolio()
        portfolio['strategies'] = [{'name': 'Stale copy'}]
        pt._strategies_warned.discard(self.strategies_path)
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            loaded = pt.load_strategies(portfolio)
        self.assertEqual([r['name'] for r in loaded],
                         ['Trend follower'])
        self.assertIn('ignored', out.getvalue())

    def test_corrupt_recovers_from_backup_then_clear_error(self):
        record, saved = self._record()
        pt.save_strategies(saved)
        pt.save_strategies(saved)  # creates .bak
        with open(self.strategies_path, 'w') as f:
            f.write('{not json')
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pt.load_strategies(), saved)
        self.assertIn('recovered', out.getvalue())
        with open(self.strategies_path + '.bak', 'w') as f:
            f.write('nope')
        with self.assertRaises(ValueError):
            pt.load_strategies()

    def test_reset_keeps_definitions_clears_runs(self):
        record, saved = self._record()
        pt.save_strategies(saved)
        portfolio = fresh_portfolio()
        ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        pt.reset_portfolio(portfolio)
        self.assertEqual(portfolio['strategy_runs'], [])
        self.assertEqual(pt.load_strategies(portfolio), saved)

    def test_cli_list_and_delete_read_strategies_file(self):
        record, saved = self._record()
        pt.save_strategies(saved)
        portfolio = fresh_portfolio()  # no legacy key at all
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            pt.strategies_command(portfolio, [])
        self.assertIn('Trend follower', out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            pt.strategies_command(portfolio, ['delete', '1'])
        self.assertIn('Deleted saved strategy', out.getvalue())
        self.assertEqual(pt.load_strategies(), [])

    def test_delete_blocked_with_open_position(self):
        record, saved = self._record()
        portfolio = fresh_portfolio()
        run = ai.activate_strategy(portfolio, record, 'BTC', 100.0)
        run['position_amount'] = 0.5
        with self.assertRaises(ValueError):
            ai.delete_strategy(saved, 1, portfolio)
        self.assertEqual(len(saved), 1)


class TestManualBuilder(unittest.TestCase):
    """GUI Builder form rows -> validated strategy."""

    def test_builds_cross_and_number_conditions(self):
        strategy = ai.build_manual_strategy(
            'Mine',
            [{'indicator': 'sma', 'window': '20',
              'op': 'crosses_above', 'compare': 'sma',
              'value': '100'},
             {'indicator': 'adx', 'window': '14', 'op': '>',
              'compare': 'number', 'value': '25'}],
            [{'indicator': 'rsi', 'window': '14', 'op': '>',
              'compare': 'number', 'value': '65'}],
            position_pct='85', stop_loss_pct='8',
            take_profit_pct='', trailing_stop_pct='4',
            interval='daily')
        self.assertEqual(strategy['name'], 'Mine')
        self.assertEqual(strategy['entry'][0]['compare_window'], 100)
        self.assertIsNone(strategy['take_profit_pct'])
        self.assertIn('ADX(14) above 25',
                      ai.describe_strategy(strategy, 'daily'))

    def test_price_needs_no_window(self):
        strategy = ai.build_manual_strategy(
            'Breakout',
            [{'indicator': 'price', 'window': '',
              'op': 'crosses_above', 'compare': 'donchian_high',
              'value': '20'}],
            [{'indicator': 'price', 'window': '',
              'op': 'crosses_below', 'compare': 'donchian_low',
              'value': '10'}],
            position_pct=50, interval='daily')
        self.assertNotIn('window', strategy['entry'][0])

    def test_bad_number_and_bad_scale_rejected(self):
        with self.assertRaisesRegex(ValueError, 'must be a number'):
            ai.build_manual_strategy(
                'X', [{'indicator': 'rsi', 'window': 'abc',
                       'op': '<', 'compare': 'number',
                       'value': '30'}],
                [], position_pct=50, stop_loss_pct=8)
        with self.assertRaisesRegex(ValueError, 'no fixed scale'):
            ai.build_manual_strategy(
                'X', [{'indicator': 'obv', 'window': '10',
                       'op': '>', 'compare': 'number',
                       'value': '5'}],
                [], position_pct=50, stop_loss_pct=8)

    def test_save_round_trip_via_save_strategy(self):
        strategy = ai.build_manual_strategy(
            'Mine',
            [{'indicator': 'rsi', 'window': '14', 'op': '<',
              'compare': 'number', 'value': '30'}],
            [{'indicator': 'rsi', 'window': '14', 'op': '>',
              'compare': 'number', 'value': '65'}],
            position_pct=50, stop_loss_pct=8, interval='daily')
        saved = []
        record = ai.save_strategy(
            saved, {'strategy': strategy, 'coin': 'ETH',
                    'interval': 'daily'})
        self.assertEqual(record['coin'], 'ETH')
        self.assertEqual(len(saved), 1)


class TestMinuteIntervals(unittest.TestCase):
    def test_all_intervals_present(self):
        self.assertEqual(
            list(ai.INTERVALS),
            ['1m', '5m', '15m', '30m', 'hourly', '4h', 'daily',
             'weekly', '15d'])
        self.assertEqual(ai.INTERVALS['15m']['kraken_minutes'], 15)
        self.assertEqual(ai.normalize_interval('15M'), '15m')
        self.assertEqual(ai.normalize_interval('Hourly'), 'hourly')
        self.assertEqual(ai.normalize_interval('1h'), 'hourly')
        with self.assertRaises(ai.LabError):
            ai.normalize_interval('2m')

    def test_window_cap_minute(self):
        ok = {'name': 'X', 'entry': [
            {'indicator': 'sma', 'window': 200, 'op': '>',
             'compare_indicator': 'sma', 'compare_window': 50}],
            'exit': [], 'stop_loss_pct': 5, 'position_pct': 50}
        ai.validate_strategy(ok, '15m')
        bad = dict(ok, entry=[dict(ok['entry'][0], window=201)])
        with self.assertRaisesRegex(ValueError, '15-minute'):
            ai.validate_strategy(bad, '15m')

    def test_closed_candles_minute(self):
        candles = [{'time': 0}, {'time': 900}, {'time': 1800}]
        closed = ai.closed_candles(candles, '15m', now=1800)
        self.assertEqual([c['time'] for c in closed], [0, 900])

    def test_cli_parse_minute_token(self):
        coin, backend, rounds, interval, multi, rank, goal = \
            pt.parse_lab_args(
                ['BTC', 'cloudflare', '5', '15m', 'fast', 'goal'],
                pt.DEFAULT_COINS)
        self.assertEqual(interval, '15m')
        self.assertEqual(goal, 'fast goal')

    def test_lab_run_minute_fake_backend(self):
        candles = [{'time': i * 900, 'open': 100 + i * 0.1,
                    'high': 101 + i * 0.1, 'low': 99 + i * 0.1,
                    'close': 100 + i * 0.1, 'volume': 10}
                   for i in range(721)]
        reply = ('[{"name": "Fast", "entry": [{"indicator": '
                 '"rsi", "window": 14, "op": "<", "value": 90}], '
                 '"exit": [{"indicator": "rsi", "window": 14, '
                 '"op": ">", "value": 95}], "stop_loss_pct": 5, '
                 '"position_pct": 50}]')
        result = ai.run_lab('test', 'BTC', candles, rounds=1,
                            interval='15m',
                            chat_fn=lambda *a, **k: reply)
        self.assertEqual(result['interval'], '15m')
        self.assertTrue(result['leaderboard'])


class TestLongIntervals(unittest.TestCase):
    def test_long_intervals(self):
        self.assertEqual(ai.INTERVALS['weekly']['kraken_minutes'],
                         10080)
        self.assertEqual(ai.normalize_interval('Weekly'), 'weekly')
        self.assertEqual(ai.normalize_interval('1w'), 'weekly')
        self.assertEqual(ai.normalize_interval('15d'), '15d')
        coin, backend, rounds, interval, multi, rank, goal = \
            pt.parse_lab_args(['BTC', 'weekly', 'slow', 'trend'],
                              pt.DEFAULT_COINS)
        self.assertEqual(interval, 'weekly')

    def test_weekly_window_cap(self):
        ok = {'name': 'X', 'entry': [
            {'indicator': 'sma', 'window': 50, 'op': '>',
             'compare_indicator': 'sma', 'compare_window': 20}],
            'exit': [], 'stop_loss_pct': 20, 'position_pct': 85}
        ai.validate_strategy(ok, 'weekly')
        bad = dict(ok, entry=[dict(ok['entry'][0], window=101)])
        with self.assertRaisesRegex(ValueError, 'weeks'):
            ai.validate_strategy(bad, 'weekly')


class TestLuckCheck(unittest.TestCase):
    def _candles(self):
        return [{'time': i * 86400, 'open': 100, 'high': 100,
                 'low': 100, 'close': 100 + (i % 7), 'volume': 1}
                for i in range(200)]

    def test_luck_check_percentile_and_stable(self):
        result = {'return_pct': 5.0, 'trades': [
            {'index': 10, 'action': 'buy'},
            {'index': 15, 'action': 'sell'}]}
        a = ai.luck_check(result, self._candles(), 85)
        b = ai.luck_check(result, self._candles(), 85)
        self.assertEqual(a, b)
        self.assertEqual(a['round_trips'], 1)
        self.assertTrue(0 <= a['percentile'] <= 100)
        self.assertIn('Luck check', ai.format_luck_check(a)[0])

    def test_luck_check_none_without_round_trip(self):
        self.assertIsNone(ai.luck_check(
            {'return_pct': 0, 'trades': []}, self._candles(), 85))


class TestExportPython(unittest.TestCase):
    def test_generated_script_compiles_and_embeds_rule(self):
        record = {'name': 'VWAP Breakout', 'coin': 'BTC',
                  'interval': 'weekly',
                  'strategy': {
                      'name': 'VWAP Breakout',
                      'entry': [{'indicator': 'price',
                                 'op': 'crosses_above',
                                 'compare_indicator': 'vwap',
                                 'compare_window': 20}],
                      'exit': [{'indicator': 'price',
                                'op': 'crosses_below',
                                'compare_indicator': 'vwap',
                                'compare_window': 20}],
                      'stop_loss_pct': None,
                      'trailing_stop_pct': None,
                      'position_pct': 100}}
        code = ai.strategy_to_python(record)
        compile(code, 'vwap_breakout.py', 'exec')
        ns = {}
        exec(code.split('if __name__')[0], ns)
        candles = [{'time': i * 604800, 'open': 100 + i,
                    'high': 101 + i, 'low': 99 + i,
                    'close': 100 + i, 'volume': 1.0}
                   for i in range(60)]
        result = ns['backtest_strategy'](candles, record['strategy'])
        self.assertIn('return_pct', result)
        self.assertIn("'compare_window': 20", code)
        self.assertIn("MINUTES = 10080", code)
        self.assertNotIn('import ai_strategy', code)


HAS_CTK = importlib.util.find_spec('customtkinter') is not None


@unittest.skipUnless(HAS_CTK, 'customtkinter not installed')
class TestGuiHelpers(unittest.TestCase):
    def test_badge_names(self):
        import paper_trade_ctk as gui
        pf = {'orders': [{'status': 'pending'}],
              'alerts': [{'status': 'active'},
                         {'status': 'triggered'}]}
        names = gui.badge_names(pf, lab_running=True)
        self.assertEqual(names['orders'], 'Orders (1)')
        self.assertEqual(names['alerts'], 'Alerts (1)')
        self.assertTrue(names['lab'].startswith('Lab'))

    def test_trade_preview_side_aware(self):
        import paper_trade_ctk as gui
        text, ok = gui.trade_preview(100, 'BTC', 50000, 10000, 500)
        self.assertTrue(ok)
        self.assertIn('Buy', text)
        _t, ok = gui.trade_preview(500, 'BTC', 50000, 100, 5000)
        self.assertFalse(ok)  # buy limited by cash
        _t, ok = gui.trade_preview(2000, 'BTC', 50000, 10000, 500,
                                   side='sell')
        self.assertFalse(ok)  # sell limited by holdings


class TestAllFetchTimeouts(unittest.TestCase):
    def test_all_kraken_fetches_pass_timeout(self):
        from unittest import mock
        import paper_trade as pt
        ticker = {'error': [], 'result': {
            'XXBTZUSD': {'c': ['50000', '1'], 'o': '49000'}}}
        ohlc = {'error': [], 'result': {'XXBTZUSD': [
            [1700000000, '1', '2', '0.5', '1.5', '1.2', '10', 5]]}}
        cases = [
            (lambda: pt.fetch_price('BTC'), ticker, 10),
            (lambda: pt.fetch_prices(['BTC']), ticker, 10),
            (lambda: pt.fetch_tickers(['BTC']), ticker, 10),
            (lambda: pt.fetch_candles('BTC'), ohlc, 15),
            (lambda: pt.resolve_coin_pair('BTC'), ticker, 10),
        ]
        for call, payload, expected in cases:
            fake = mock.Mock()
            fake.json.return_value = payload
            with mock.patch.object(pt.requests, 'get',
                                   return_value=fake) as get:
                result = call()
            self.assertIsNotNone(result)
            self.assertEqual(
                get.call_args.kwargs.get('timeout'), expected)


class TestReviewRegressions(unittest.TestCase):
    def test_tiny_limit_order_rejected(self):
        pf = pt.normalize_portfolio({'cash': 1000, 'holdings': {}})
        with self.assertRaises(ValueError):
            pt.place_limit_order(pf, 'buy', 'BTC', 0.004, 100)

    def test_snapshot_skips_fully_reserved_missing_price(self):
        pf = pt.normalize_portfolio({'cash': 0, 'holdings': {}})
        pf['orders'] = [{'id': 1, 'kind': 'limit', 'type': 'sell',
                         'coin': 'BTC', 'dollars': 100,
                         'limit_price': 200, 'reserved_amount': 1.0,
                         'status': 'pending'}]
        self.assertIsNone(pt.record_value_snapshot(pf, {}))


class TestNonFinite(unittest.TestCase):
    def test_nan_rejected(self):
        pf = pt.normalize_portfolio({'cash': 1000, 'holdings': {}})
        for fn in (lambda: pt.apply_buy(pf, 'BTC', float('nan'), 100),
                   lambda: pt.place_limit_order(pf, 'buy', 'BTC',
                                                float('inf'), 100),
                   lambda: pt.place_alert(pf, 'BTC', 'above',
                                          float('nan'))):
            with self.assertRaises(ValueError):
                fn()


class TestExportNameEscape(unittest.TestCase):
    def test_quote_in_name_compiles(self):
        record = {'name': 'x"""y', 'coin': 'BTC', 'interval': 'daily',
                  'strategy': {'name': 'x"""y',
                               'entry': [{'indicator': 'rsi', 'window': 14,
                                          'op': '<', 'value': 30}],
                               'exit': [{'indicator': 'rsi', 'window': 14,
                                         'op': '>', 'value': 70}],
                               'position_pct': 50}}
        compile(ai.strategy_to_python(record), 'x.py', 'exec')
