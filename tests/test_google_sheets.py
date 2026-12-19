"""Локальные проверки с подменой конфига и Google API."""

import base64
import importlib.util
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch


_source = Path(__file__).resolve().parents[1] / 'google_sheets.py'
_spec = importlib.util.spec_from_file_location('offline_sheets', _source)
gs = importlib.util.module_from_spec(_spec)
with patch.dict(os.environ, SHEET_URL='https://example.invalid/sheet', GOOGLE_CREDS_JSON=''):
    _config = Mock(CRED_FILE='offline.json', PHONE_NUMBER='creator', SHEET_URL=os.environ['SHEET_URL'],
                   logger=logging.getLogger('sheets-test'))
    with patch.dict(sys.modules, config=_config), patch('gspread.authorize') as _auth:
        _spec.loader.exec_module(gs)


class CredentialsTests(unittest.TestCase):
    def test_import_does_not_connect(self):
        _auth.assert_not_called()
        self.assertIsNone(gs._client)
        self.assertIsNone(gs._sheet)

    def test_missing_credentials(self):
        with patch.dict(os.environ, clear=True), patch.object(gs.os.path, 'isfile', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'GOOGLE_CREDS_JSON'):
                gs._load_credentials()

    def test_account_required(self):
        for value in ('{}', '{"type":"authorized_user"}', 'not_a_service_account'):
            with self.subTest(value=value), patch.dict(os.environ, GOOGLE_CREDS_JSON=value):
                with self.assertRaisesRegex(RuntimeError, 'GOOGLE_CREDS_JSON'):
                    gs._load_credentials()

    def test_account_payloads(self):
        test = {'type': 'service_account', 'private_key': 'a\nb'}
        raw = json.dumps(test)
        forms = [raw, json.dumps(raw), base64.b64encode(raw.encode()).decode(),
                 raw.replace('\\n', '\\\\n'), raw.replace('\\n', '\n')]
        for value in forms:
            with self.subTest(value=value), patch.dict(os.environ, GOOGLE_CREDS_JSON=value), \
                    patch.object(gs, 'Credentials') as creds:
                gs._load_credentials()
                creds.from_service_account_info.assert_called_once_with(test, scopes=gs.SCOPES)
                creds.from_service_account_file.assert_not_called()

    def test_file_fallback(self):
        with patch.dict(os.environ, GOOGLE_CREDS_JSON=''), patch.object(gs.os.path, 'isfile', return_value=True), \
                patch.object(gs, 'Credentials') as creds:
            gs._load_credentials()
            creds.from_service_account_file.assert_called_once_with('offline.json', scopes=gs.SCOPES)

    def test_errors_are_redacted(self):
        with patch.dict(os.environ, GOOGLE_CREDS_JSON='bad_payload_private'), \
                patch.object(gs, '_client', None), patch.object(gs, '_sheet', None), \
                patch.object(gs, '_spreadsheet', None), patch.object(gs.gspread, 'authorize') as authorize, \
                self.assertLogs('sheets-test', level='ERROR') as logs:
            self.assertEqual(gs.get_all_guests_data(), {})
            authorize.assert_not_called()
            self.assertNotIn('bad_payload_private', str(logs.output))

    def test_client_is_lazy_and_bound(self):
        with patch.object(gs, '_client', None), patch.object(gs, '_load_credentials', return_value='offline'), \
                patch.object(gs.gspread, 'authorize') as auth:
            self.assertIs(gs._get_client(), gs._get_client())
            auth.assert_called_once_with('offline')
            auth.return_value.set_timeout.assert_called_once_with((5, 15))


class MasterTests(unittest.TestCase):
    def test_master_and_guests_share_configured_spreadsheet(self):
        client = Mock()
        book = client.open_by_url.return_value
        book.worksheet.return_value.get_all_records.return_value = []
        with patch.object(gs, '_master_cache', {}), patch.object(gs, '_get_client', return_value=client), \
                patch.object(gs, '_spreadsheet', None), patch.object(gs, '_sheet', None):
            self.assertIs(gs._get_sheet(), book.sheet1)
            self.assertEqual(gs.get_today_master(), ('Связь с создателем', 'creator'))
            client.open_by_url.assert_called_once_with('https://example.invalid/sheet')

    def test_cache_reset_reconnects(self):
        client = Mock()
        with patch.object(gs, '_master_cache', {'name': 'old'}), patch.object(gs, '_get_client', return_value=client), \
                patch.object(gs, '_spreadsheet', None), patch.object(gs, '_sheet', None):
            gs._get_sheet()
            self.assertTrue(gs.clear_system_cache())
            self.assertEqual(client.open_by_url.call_count, 2)
            self.assertEqual(gs._master_cache, {})
            client.open_by_url.return_value.sheet1.get.assert_called_once_with('A1')

    def test_schedule_preferred_after_failure_and_cached_on_success(self):
        day = gs.datetime.now().day
        book = Mock()
        book.worksheet.return_value.get_all_records.side_effect = [
            TimeoutError(), [{'День': day, 'Имя': 'incomplete', 'Телефон': ''}],
            [{'День': 'bad'}, {'День': str(day), 'Имя': 'today', 'Телефон': 'master'}],
        ]
        with patch.object(gs, '_master_cache', {}), patch.object(gs, '_get_spreadsheet', return_value=book):
            with self.assertLogs('sheets-test', level='ERROR'):
                self.assertEqual(gs.get_today_master(), ('Связь с создателем', 'creator'))
            self.assertEqual(gs.get_today_master(), ('Связь с создателем', 'creator'))
            self.assertEqual(gs.get_today_master(), ('today', 'master'))
            self.assertEqual(gs.get_today_master(), ('today', 'master'))
            book.worksheet.assert_called_with('Мастера')
            self.assertEqual(book.worksheet.return_value.get_all_records.call_count, 3)


def row(key, date='', phone='', agreement='0'):
    return [key, 'guest', phone, '', '', '0', '1', 'active', date, '0', '', '', '0', '0', agreement]


class ReadWriteTests(unittest.TestCase):
    def setUp(self):
        self.sheet = Mock(spec=gs.gspread.Worksheet)
        self.rows = [['vk_id'], row('7.0', '13.12.2026 10:11:12', 'new', '1'), [],
                     row('7', '25.08.2026 14:55:55', 'old'), ['8', 'guest'],
                     row('9', 'bad', agreement='invalid')]
        self.sheet.get_all_values.side_effect = lambda **kw: self.rows
        self.sheet.row_values.side_effect = lambda n: self.rows[n - 1]
        self.sheet.batch_get.side_effect = self.batch
        self.sheet.col_values.side_effect = lambda n: [r[n - 1] if r else '' for r in self.rows]
        sheet = patch.object(gs, '_get_sheet', return_value=self.sheet)
        sheet.start()
        self.addCleanup(sheet.stop)
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        self.guest = conn.execute("""SELECT 10 vk_id, 'guest' name, 'test' phone, '' birth,
            'created' created_at, 6 visits, 5 level, 'active' status, 'updated' updated_at,
            3 registration_step, '' last_activity, '' last_reminder, 0 visits_in_cycle,
            1 free_visit_available, 23 total_messages, 1 agreement_given""").fetchone()

    def batch(self, ranges):
        self.assertEqual(ranges, ['A:A', 'I:I'])
        return [[[r[i]] if len(r) > i else [] for r in self.rows] for i in [0, 8]]

    def test_same_latest_id_for_batch_read_single_read_and_write(self):
        guests = gs.get_all_guests_data()
        self.sheet.get_all_values.assert_called_once_with(range_name='A:O')
        self.assertEqual(set(guests), {7, 8, 9})
        self.assertEqual(guests[7], {'phone': 'new', 'birth': '', 'agreement': 1})
        self.assertEqual(guests[8]['agreement'], 0)
        self.assertEqual(guests[9]['agreement'], 0)
        self.assertEqual(gs.get_guest_data_from_sheet(7), guests[7])
        gs.update_guest_sheet(7, visits=17, free_visit_available=1)
        self.sheet.batch_update.assert_called_once_with([
            {'range': 'F2', 'values': [[17]]}, {'range': 'N2', 'values': [[1]]}])
        self.rows[3][8] = '2026-12-14T01:02:03.54321'
        self.assertEqual(gs.get_all_guests_data()[7]['phone'], 'old')
        self.assertEqual(gs.find_row_by_vk(7), 4)
        self.rows[1], self.rows[3] = self.rows[3], self.rows[1]
        self.assertEqual(gs.find_row_by_vk(7), 2)

    def test_append_reads_agreement_by_name(self):
        gs.ensure_guest_in_sheet(10, self.guest)
        self.sheet.append_row.assert_called_once_with(
            ['10', 'guest', 'test', '', 'created', 6, 5, 'active', 'updated', 3, '', '', 0, 1, 1])

    def test_preserves_vk_id_precision(self):
        self.assertEqual(gs._vk_to_str(' 12345.0 '), '12345')
        self.assertEqual(gs._vk_to_str(12345), '12345')
        self.assertEqual(gs._vk_to_str('9007199254740993'), '9007199254740993')
        self.assertEqual(gs._vk_to_str('bad'), 'bad')
        self.assertEqual(gs._vk_to_str(None), 'None')

    def test_columns_and_single_batch(self):
        fields = ['phone', 'birth', 'visits', 'level', 'status', 'updated_at', 'registration_step',
                  'last_activity', 'last_reminder', 'visits_in_cycle', 'free_visit_available', 'agreement_given']
        gs.update_guest_sheet(8, **dict(zip(fields, range(len(fields)))))
        self.sheet.batch_get.assert_called_once_with(['A:A', 'I:I'])
        self.sheet.batch_update.assert_called_once_with([
            {'range': f'{col}5', 'values': [[i]]} for i, col in enumerate('CDFGHIJKLMNO')
        ])

    def test_unknown_fields_and_guests_do_not_write(self):
        gs.update_guest_sheet(8, unknown_field=1)
        with self.assertLogs('sheets-test', level='WARNING'):
            gs.update_guest_sheet(99, visits=1)
        self.sheet.batch_update.assert_not_called()
        self.sheet.append_row.assert_not_called()

    def test_new_guest_is_not_appended_twice(self):
        self.sheet.append_row.side_effect = self.rows.append
        gs.add_guest_to_sheet(10, 'guest')
        gs.add_guest_to_sheet('10.0', 'guest')
        self.sheet.append_row.assert_called_once()
        self.assertEqual(len(self.rows[-1]), 15)
        self.assertEqual(self.rows[-1][0:2], ['10', 'guest'])
        self.assertEqual(self.rows[-1][12:], [0, 0, 0])
        self.assertEqual(gs.find_row_by_vk(10), 7)

    def test_short_date_column_and_invalid_ids(self):
        self.sheet.batch_get.side_effect = None
        self.sheet.batch_get.return_value = [[['vk_id'], ['0'], ['bad'], [], ['10.0']], [['updated_at']]]
        self.assertIsNone(gs.find_row_by_vk(0))
        self.assertIsNone(gs.find_row_by_vk('bad'))
        self.assertEqual(gs.find_row_by_vk(10), 5)

    def test_moved_row_cannot_receive_another_guests_contacts(self):
        self.rows.append(['10', 'guest'])
        self.sheet.row_values.side_effect = lambda n: ['11', 'another']
        gs.ensure_guest_in_sheet(10, self.guest)
        self.sheet.batch_update.assert_not_called()
        self.sheet.append_row.assert_not_called()
        self.assertIsNone(gs.get_guest_data_from_sheet(10))

    def test_missing_birth_preserves_existing_phone(self):
        self.rows.append(row('10', phone='current', agreement=1))
        gs.ensure_guest_in_sheet(10, dict(self.guest, birth='test-date'))
        self.sheet.batch_update.assert_called_once_with([{'range': 'D7', 'values': [['test-date']]}])

    def test_deletion_uses_latest_row(self):
        self.assertTrue(gs.delete_guest_by_id(7))
        self.assertTrue(gs.delete_guest_by_id(88))
        self.sheet.delete_rows.assert_called_once_with(2)

    def test_restore_keeps_counters_and_existing_rows(self):
        fake = Mock()
        fake.get_all_guests.return_value = [self.guest]
        with patch.dict(sys.modules, database=fake):
            self.assertEqual(gs.restore_all_guests_from_db(), 1)
            self.assertEqual(self.sheet.append_rows.call_args.args[0][0][12:], [0, 1, 1])
            self.rows.append(['10', 'guest'])
            self.assertEqual(gs.restore_all_guests_from_db(), 0)
            self.sheet.append_rows.assert_called_once()

    def test_repair_short_row_respects_explicit_zero(self):
        self.rows.append(['10', 'guest'])
        gs.ensure_guest_in_sheet(10, self.guest)
        self.sheet.batch_update.assert_called_once_with([
            {'range': 'C7', 'values': [['test']]}, {'range': 'O7', 'values': [[1]]}])
        self.rows[-1] = row('10', phone='already', agreement='0')
        gs.ensure_guest_in_sheet(10, self.guest)
        self.sheet.batch_update.assert_called_once()

    def test_no_append_on_duplicate_or_read_failure(self):
        gs.add_guest_to_sheet(7, 'guest')
        self.sheet.append_row.assert_not_called()
        self.sheet.batch_get.side_effect = TimeoutError('payload_private')
        with self.assertLogs('sheets-test', level='ERROR') as logs:
            gs.add_guest_to_sheet(10, 'guest')
            gs.ensure_guest_in_sheet(10, self.guest)
            gs.update_guest_sheet(10, visits=1)
            self.assertFalse(gs.delete_guest_by_id(10))
        self.assertNotIn('payload_private', str(logs.output))
        self.sheet.append_row.assert_not_called()
        self.sheet.batch_update.assert_not_called()
        self.sheet.delete_rows.assert_not_called()
        self.sheet.batch_get.side_effect = self.batch
        gs.add_guest_to_sheet(10, 'guest')
        self.sheet.append_row.assert_called_once()


if __name__ == '__main__':
    unittest.main()
