"""Regression tests for post-close validation and read-only rehearsals."""
import csv
import io
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
import market_report as report


TRADE_DAY = date(2026, 12, 11)
FIXTURE = Path(__file__).resolve().parent / 'data' / 'historical_closes.csv'


class NoDataTicker:
    info = {}
    fast_info = {}
    def history(self, **kwargs):
        return type('Empty', (), {'empty': True})()


class LateSnapshotTicker(NoDataTicker):
    # Same date, but pre-close on the target market.
    info = {'regularMarketTime': datetime(2026, 12, 11, 20, 50, tzinfo=timezone.utc).timestamp(),
            'regularMarketPrice': 42.0, 'regularMarketPreviousClose': 41.0}


class CloseGuardTests(unittest.TestCase):
    def test_cutoff_uses_exchange_calendars_and_half_days(self):
        self.assertIsNone(report.market_close_cutoff('^DJI', date(2026, 11, 26)))
        self.assertIsNotNone(report.market_close_cutoff('^FTSE', date(2026, 11, 26)))
        self.assertEqual(report.market_close_cutoff('^DJI', date(2026, 11, 27)),
                         datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(report.market_close_cutoff('^GDAXI', TRADE_DAY),
                         datetime(2026, 12, 11, 16, 50, tzinfo=timezone.utc))

    def test_preclose_at_original_incident_does_not_query_or_write(self):
        early = datetime(2026, 12, 11, 10, 51, tzinfo=timezone.utc)
        with patch.object(report, 'get_us_eastern_target_date', return_value=TRADE_DAY), \
             patch.object(report, 'datetime', wraps=datetime) as clock, \
             patch.object(report, 'process_market') as query, \
             patch.object(report, 'CloseStore') as store, \
             patch.object(report, 'send_email_html') as mail:
            clock.now.return_value = early
            report.main()
        for action in (query, store, mail):
            action.assert_not_called()

    def test_preclose_bar_and_weekend_ignored_before_fetch(self):
        m = report.MARKETS['EU'][2]
        with patch.object(report.yf, 'Ticker') as fetch:
            now = datetime(2026, 12, 11, 16, 35, tzinfo=timezone.utc)
            self.assertEqual(report.process_market(m, TRADE_DAY, now_utc=now).final_status, 'PENDING')
            self.assertEqual(report.process_market(m, date(2026, 12, 12), now_utc=now).final_status, 'HOLIDAY')
            fetch.assert_not_called()

    def test_missing_open_day_quote_is_pending(self):
        with patch.object(report.yf, 'Ticker', return_value=NoDataTicker()):
            rec = report.process_market(report.MARKETS['US'][0], TRADE_DAY,
                                        now_utc=datetime(2026, 12, 11, 22, tzinfo=timezone.utc))
        self.assertEqual(rec.final_status, 'PENDING')

    def test_delayed_preclose_quote_is_not_a_closing_price(self):
        with patch.object(report.yf, 'Ticker', return_value=LateSnapshotTicker()):
            rec = report.process_market(report.MARKETS['US'][0], TRADE_DAY,
                                        now_utc=datetime(2026, 12, 11, 22, tzinfo=timezone.utc))
        self.assertIsNone(rec.snap_last_price)
        self.assertIsNone(rec.final_close)

    def test_dry_runs_preserve_file_and_never_send(self):
        for flags in ({'SEND_EMAIL': 'false', 'INPUT_TEST_DATE': ''},
                      {'SEND_EMAIL': 'true', 'INPUT_TEST_DATE': '2026-12-11'}):
            with self.subTest(flags=flags):
                self.run_pipeline(flags, expect_write=False)

    def test_live_complete_run_writes_passed_closes(self):
        self.run_pipeline({'SEND_EMAIL': 'true', 'INPUT_TEST_DATE': ''}, expect_write=True)

    def run_pipeline(self, flags, *, expect_write):
        def completed(m, day, store, **kw):
            return report.MarketRecord(m['name'], day, hist_t_close=100.0,
                                       final_status=report.VERIFIED, final_source='yahoo_post_close',
                                       final_close=100.0, final_previous=99.0, final_change_pct=0.01)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'closes.csv'
            initial = b'date,symbol,close,source\n2026-12-10,^DJI,99,yahoo_daily\n'
            path.write_bytes(initial)
            with patch.dict(os.environ, flags), \
                 patch.object(report, 'STORE_PATH', str(path)), \
                 patch.object(report, 'get_us_eastern_target_date', return_value=TRADE_DAY), \
                 patch.object(report, 'datetime', wraps=datetime) as clock, \
                 patch.object(report, 'process_market', side_effect=completed), \
                 patch.object(report, 'send_email_html') as mail:
                clock.now.return_value = datetime(2026, 12, 11, 21, 5, tzinfo=timezone.utc)
                report.main()
            if expect_write:
                mail.assert_called_once()
                self.assertEqual(len(report.CloseStore(path).rows), 7)
            else:
                mail.assert_not_called()
                self.assertEqual(path.read_bytes(), initial)

    def test_corrected_european_closes(self):
        expected = {'^FCHI': (8260.81, 8230.29), '^FTSE': (10877.32, 10790.92),
                    '^GDAXI': (25605.05, 25315.60)}
        with FIXTURE.open(newline='') as f:
            rows = {(r['date'], r['symbol']): r for r in csv.DictReader(f)}
        for symbol, prices in expected.items():
            for day, close in zip(('2026-12-10', '2026-12-11'), prices):
                self.assertEqual(float(rows[day, symbol]['close']), close)
                self.assertTrue(rows[day, symbol]['source'].endswith('_official'))


# Yahoo observations captured in Actions #340, before the stored-preclose
# override. Dates and timestamp are explicit so tests never depend on a live feed.
BEFORE = date(2026, 12, 10)
AFTER = datetime(2026, 12, 11, 22, 51, 54, tzinfo=timezone.utc)
LOG_QUOTES = {
    '^DJI': (49148.59, 48993.88, '21:40:00'),
    '^GSPC': (7046.57, 7066.17, '21:39:52'),
    '^IXIC': (23334.34, 23587.96, '22:15:59'),
    '^FTSE': (10877.32, 10790.92, '16:35:30'),
    '^FCHI': (8260.81, 8230.29, '17:05:02'),
    '^GDAXI': (25605.05, 25315.60, '17:00:00'),
}
BAD_ROWS = {
    ('2026-12-10', '^FTSE'): '10942.41992', ('2026-12-11', '^FTSE'): '10749.21973',
    ('2026-12-10', '^FCHI'): '8346.219727', ('2026-12-11', '^FCHI'): '8148.439941',
    ('2026-12-10', '^GDAXI'): '25869.56055', ('2026-12-11', '^GDAXI'): '25098.58984',
}


class ObservedTicker:
    def __init__(self, previous, close, time, bars):
        self.info = {'regularMarketTime': datetime.fromisoformat(
            f'2026-12-11T{time}+00:00').timestamp(), 'regularMarketPrice': close,
            'regularMarketPreviousClose': previous}
        self.bars = bars

    def history(self, **kwargs):
        return pd.DataFrame({'Close': list(self.bars.values())},
                            index=pd.DatetimeIndex(list(self.bars), tz=None))


def incident_ticker(symbol):
    prev, close, stamp = LOG_QUOTES[symbol]
    return ObservedTicker(prev, close, stamp,
                          {BEFORE: 10877.30 if symbol == '^FTSE' else prev, TRADE_DAY: close})


class IncidentReplayTests(unittest.TestCase):
    def test_replay_six_indices_corrected_cache_and_reject_bad_cache(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'history.csv'
            for corrupt in (False, True):
                with self.subTest(corrupt=corrupt), FIXTURE.open(newline='') as f:
                    rows = list(csv.DictReader(f))
                    if corrupt:
                        for row in rows:
                            bad = BAD_ROWS.get((row['date'], row['symbol']))
                            if bad is not None and row['date'] == BEFORE.isoformat():
                                # Leave T corrected so this exercises the exact
                                # original wrong denominator, not today's gate.
                                row.update(close=bad, source='yahoo_daily')
                    with path.open('w', newline='') as out:
                        writer = csv.DictWriter(out, fieldnames=('date','symbol','close','source'))
                        writer.writeheader()
                        writer.writerows(rows)
                    before = path.read_bytes()

                    with patch.dict(os.environ, {'SEND_EMAIL': 'true', 'INPUT_TEST_DATE': ''}), \
                         patch.object(report, 'STORE_PATH', str(path)), \
                         patch.object(report, 'get_us_eastern_target_date', return_value=TRADE_DAY), \
                         patch.object(report, 'datetime', wraps=datetime) as clock, \
                         patch.object(report.yf, 'Ticker', side_effect=incident_ticker), \
                         patch.object(report, 'send_email_html') as mail, redirect_stdout(io.StringIO()) as output:
                        clock.now.return_value = AFTER
                        if corrupt:
                            with self.assertRaises(SystemExit) as block:
                                report.main()
                            self.assertEqual(block.exception.code, 1)
                            mail.assert_not_called()
                            self.assertIn('PREV_CLOSE_UNVERIFIED', output.getvalue())
                        else:
                            report.main()
                            mail.assert_called_once()
                            self.assertIn('英国富时100指数收跌0.79%，法国CAC40指数收跌0.37%，德国DAX指数收跌1.13%',
                                          mail.call_args.args[1])
                    self.assertEqual(path.read_bytes(), before)

    def test_date_only_bar_cannot_confirm_today(self):
        market = report.MARKETS['US'][0]
        with patch.object(report.yf, 'Ticker', return_value=ObservedTicker(
                99.0, 100.0, '20:50:00', {BEFORE: 99.0, TRADE_DAY: 100.0})):
            record = report.process_market(market, TRADE_DAY, now_utc=AFTER)
        self.assertEqual(record.final_status, 'PENDING')

    def test_missing_exact_previous_does_not_use_adjacent_old_row(self):
        market = report.MARKETS['US'][0]
        older = date(2026, 12, 9)
        with patch.object(report.yf, 'Ticker', return_value=ObservedTicker(
                99.0, 100.0, '21:05:00', {older: 98.0, TRADE_DAY: 100.0})):
            record = report.process_market(market, TRADE_DAY, now_utc=AFTER)
        self.assertEqual(record.expected_previous, BEFORE)
        self.assertEqual(record.final_status, 'PREV_CLOSE_UNVERIFIED')

    def test_prior_uses_exchange_session_across_holiday(self):
        market = report.MARKETS['US'][0]
        target = date(2026, 11, 27)
        with patch.object(report.yf, 'Ticker', return_value=NoDataTicker()):
            record = report.process_market(market, target, now_utc=AFTER)
        self.assertEqual(record.expected_previous, date(2026, 11, 25))

    def test_official_cached_close_can_confirm_without_a_live_quote(self):
        market = report.MARKETS['EU'][2]
        with patch.object(report.yf, 'Ticker', return_value=NoDataTicker()):
            record = report.process_market(market, TRADE_DAY, report.CloseStore(FIXTURE), now_utc=AFTER)
        self.assertEqual(record.final_status, report.VERIFIED)
        self.assertEqual(record.final_source, 'deutsche_boerse_official')

    def test_rolled_quote_previous_does_not_replace_dated_close(self):
        market = report.MARKETS['US'][0]
        with patch.object(report.yf, 'Ticker', return_value=ObservedTicker(
                100.0, 100.0, '21:05:00', {BEFORE: 99.0, TRADE_DAY: 100.0})):
            record = report.process_market(market, TRADE_DAY, now_utc=AFTER)
        self.assertEqual(record.final_status, report.VERIFIED)
        self.assertEqual(record.final_previous, 99.0)

    def test_coarser_quote_does_not_displace_dated_previous(self):
        market = report.MARKETS['US'][2]
        for value, passes in ((23334.34, True), (23334.36, False)):
            with self.subTest(value=value), patch.object(report.yf, 'Ticker', return_value=ObservedTicker(
                    23334.3, 23587.96, '22:15:59', {BEFORE: value, TRADE_DAY: 23587.96})):
                record = report.process_market(market, TRADE_DAY, now_utc=AFTER)
                self.assertEqual(record.final_status, report.VERIFIED if passes else 'PREV_CLOSE_UNVERIFIED')
                self.assertEqual(record.final_previous, value if passes else None)
        self.assertTrue(report.agrees_with_previous_quote(25605.05, 25605.1))

    def test_current_daily_mismatch_must_block(self):
        market = report.MARKETS['US'][0]
        with patch.object(report.yf, 'Ticker', return_value=ObservedTicker(
                99.0, 100.0, '21:05:00', {BEFORE: 99.0, TRADE_DAY: 100.1})):
            record = report.process_market(market, TRADE_DAY, now_utc=AFTER)
        self.assertEqual(record.final_status, 'MISMATCH_ERROR')


if __name__ == '__main__':
    unittest.main()
