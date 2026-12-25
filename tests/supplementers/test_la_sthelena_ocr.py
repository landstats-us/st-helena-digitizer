"""Offline tests for the St. Helena OCR/owner-extraction pipeline.

The OCR service and the database are never touched here: `_ocr_tile` and
`_chat` are mocked, and the fake connection records the SQL it receives.

Run:
    python -m pytest tests/supplementers/test_la_sthelena_ocr.py -v
"""
import hashlib
import importlib.util
import io
import json
import pathlib
import unittest
from unittest import mock

from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULE_PATH = (ROOT / 'src' / 'supplement_handlers' / 'state'
               / 'la_sthelena_ocr.py')


def _load_module():
    spec = importlib.util.spec_from_file_location(
        'la_sthelena_ocr', MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ocr = _load_module()


def _png(width=1000, height=1400):
    image = Image.new('L', (width, height), 255)
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    return buffer.getvalue()


PNG = _png()
PNG_SHA = hashlib.sha256(PNG).hexdigest()


class _FakeCursor:
    def __init__(self, rows=None):
        self.calls = []
        self.rows = list(rows or [])
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        return list(self.rows)


class _FakeConnection:
    def __init__(self, rows=None):
        self.cursor_obj = _FakeCursor(rows)
        self.commits = 0
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


class TableNameTest(unittest.TestCase):
    def test_only_the_three_known_tables_are_allowed(self):
        for table in ocr.TABLES:
            self.assertEqual(ocr.table_name(table), table)
        with self.assertRaises(ValueError):
            ocr.table_name('plats; drop table x')


class TileTest(unittest.TestCase):
    def test_a_plat_is_split_into_a_two_by_two_grid(self):
        tiles = ocr._tiles(Image.new('L', (1000, 2000)), 2, 2)
        self.assertEqual(len(tiles), 4)
        self.assertEqual([pos for pos, _ in tiles],
                         [(0, 0), (1, 0), (0, 1), (1, 1)])
        for _, tile in tiles:
            self.assertGreater(tile.width, 500)
            self.assertGreater(tile.height, 1000)

    def test_a_text_page_is_split_into_full_width_strips(self):
        tiles = ocr._tiles(Image.new('L', (1000, 2000)), 2, 1)
        self.assertEqual(len(tiles), 2)
        for _, tile in tiles:
            self.assertEqual(tile.width, 1000)


class DedupeTest(unittest.TestCase):
    def test_only_consecutive_duplicate_lines_are_removed(self):
        text = 'one\n\ntwo\ntwo\n\nthree\ntwo\n'
        self.assertEqual(ocr._dedupe_lines(text), 'one\n\ntwo\n\nthree\ntwo')


class OwnerJsonTest(unittest.TestCase):
    def test_fenced_json_is_parsed_and_roles_are_validated(self):
        content = '''```json
        {"owners":[
          {"name":"  Ray  Sibley ","role":"owner","context":"line"},
          {"name":"Ray Sibley","role":"owner","context":"duplicate"},
          {"name":"Joe","role":"surveyor","context":"x"},
          {"name":""}
        ]}
        ```'''
        owners = ocr._parse_owner_json(content)
        self.assertEqual(owners, [
            {'name': 'Ray Sibley', 'role': 'owner', 'context': 'line'},
            {'name': 'Joe', 'role': 'unknown', 'context': 'x'},
        ])

    def test_a_non_json_response_is_an_error(self):
        with self.assertRaises(ValueError):
            ocr._parse_owner_json('I found no owners.')


class OcrImageTest(unittest.TestCase):
    def test_plat_uses_four_tiles_and_merges_their_text(self):
        calls = []

        def fake_tile(tile):
            calls.append(tile.size)
            return 'line %d' % len(calls), {'total_tokens': 1}, 'stop'

        with mock.patch.object(ocr, '_ocr_tile', side_effect=fake_tile):
            result = ocr.ocr_image(PNG, is_plat_page=True)
        self.assertEqual(len(calls), 4)
        self.assertEqual(result['text'], 'line 1\nline 2\nline 3\nline 4')
        self.assertEqual(result['usage']['total_tokens'], 4)

    def test_text_uses_two_full_width_tiles(self):
        calls = []

        def fake_tile(tile):
            calls.append(tile.size)
            return 'text', {}, 'stop'

        with mock.patch.object(ocr, '_ocr_tile', side_effect=fake_tile):
            ocr.ocr_image(PNG, is_plat_page=False)
        self.assertEqual(len(calls), 2)
        for width, _ in calls:
            self.assertEqual(width, 1000)


class TextChunksTest(unittest.TestCase):
    def test_short_text_is_a_single_chunk(self):
        self.assertEqual(ocr._text_chunks('one\ntwo'), ['one\ntwo'])

    def test_long_text_splits_on_line_boundaries(self):
        text = '\n'.join('line %04d' % index for index in range(3000))
        chunks = ocr._text_chunks(text, size=1000, max_chunks=50)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 1000)
        self.assertEqual(''.join(chunks), text)

    def test_max_chunks_caps_runaway_text(self):
        chunks = ocr._text_chunks('x' * 100000, size=1000, max_chunks=3)
        self.assertEqual(len(chunks), 3)


class MergeOwnersTest(unittest.TestCase):
    def test_duplicates_keep_the_longer_context_and_first_order(self):
        groups = [
            [{'name': 'A B', 'role': 'owner', 'context': 'short'},
             {'name': 'C D', 'role': 'grantee', 'context': 'x'}],
            [{'name': 'a b', 'role': 'owner', 'context': 'a longer context'},
             {'name': 'C D', 'role': 'grantor', 'context': 'y'}],
        ]
        self.assertEqual(ocr._merge_owners(groups), [
            {'name': 'A B', 'role': 'owner', 'context': 'a longer context'},
            {'name': 'C D', 'role': 'grantee', 'context': 'x'},
            {'name': 'C D', 'role': 'grantor', 'context': 'y'},
        ])


class ExtractOwnersTest(unittest.TestCase):
    def test_empty_text_skips_the_model(self):
        with mock.patch.object(ocr, '_chat') as chat:
            owners, usage, seconds = ocr.extract_owners('   ')
        self.assertEqual(owners, [])
        self.assertEqual(usage, {})
        self.assertEqual(seconds, 0.0)
        chat.assert_not_called()

    def test_the_model_response_is_parsed(self):
        response = {'choices': [{'message': {'content':
                    '{"owners":[{"name":"A B","role":"grantee"}]}'}}],
                    'usage': {'total_tokens': 7}}
        with mock.patch.object(ocr, '_chat', return_value=response) as chat:
            owners, usage, seconds = ocr.extract_owners('deed text')
        self.assertEqual(owners, [
            {'name': 'A B', 'role': 'grantee', 'context': ''}])
        self.assertEqual(usage, {'total_tokens': 7})
        chat.assert_called_once()

    def test_a_truncated_owner_response_is_retried(self):
        bad = {'choices': [{'message': {'content': '{"owners":[{"name":"A"'}}],
               'usage': {'total_tokens': 1}}
        good = {'choices': [{'message': {'content':
                    '{"owners":[{"name":"A","role":"owner"}]}'}}],
                'usage': {'total_tokens': 2}}
        with mock.patch.object(ocr, '_chat',
                               side_effect=[bad, good]) as chat:
            owners, usage, seconds = ocr.extract_owners('short text')
        self.assertEqual(chat.call_count, 2)
        self.assertEqual(owners[0]['name'], 'A')
        self.assertEqual(usage, {'total_tokens': 3})

    def test_long_text_is_extracted_in_chunks_and_merged(self):
        text = '\n'.join('line %04d' % index for index in range(3000))
        responses = [
            {'choices': [{'message': {'content':
                        '{"owners":[{"name":"A B","role":"owner"}]}'}}],
             'usage': {'total_tokens': 5}},
            {'choices': [{'message': {'content':
                        '{"owners":[{"name":"a b","role":"owner"},'
                        '{"name":"C D","role":"heir"}]}'}}],
             'usage': {'total_tokens': 7}},
            {'choices': [{'message': {'content': '{"owners":[]}'}}],
             'usage': {'total_tokens': 11}},
        ]
        with mock.patch.object(ocr, '_chat',
                               side_effect=responses) as chat:
            owners, usage, seconds = ocr.extract_owners(text)
        self.assertEqual(chat.call_count, 3)
        self.assertEqual([owner['name'] for owner in owners], ['A B', 'C D'])
        self.assertEqual(usage, {'total_tokens': 23})


class ProcessPageTest(unittest.TestCase):
    def test_a_changed_image_is_ocrd_and_stored(self):
        conn = _FakeConnection(rows=[(PNG, None, True)])
        with mock.patch.object(ocr, '_worker_conn', return_value=conn), \
                mock.patch.object(ocr, 'ocr_image', return_value={
                    'text': 'owner text', 'tiles': [], 'usage': {},
                    'seconds': 1.0, 'width': 10, 'height': 20}), \
                mock.patch.object(ocr, 'extract_owners',
                                  return_value=([{'name': 'A'}], {}, 0.5)):
            result = ocr.process_page('plats', '22091', '1', 2)
        self.assertEqual(result['status'], 'stored')
        self.assertEqual(result['sha256'], PNG_SHA)
        self.assertEqual(result['owner_count'], 1)
        sql = conn.cursor_obj.calls[-1][0]
        self.assertIn('update plats', sql)
        self.assertEqual(conn.commits, 1)

    def test_a_page_whose_clean_sha_matches_is_skipped(self):
        conn = _FakeConnection(rows=[(PNG, PNG_SHA, True)])
        with mock.patch.object(ocr, '_worker_conn', return_value=conn), \
                mock.patch.object(ocr, 'ocr_image') as run:
            result = ocr.process_page('plats', '22091', '1', 2)
        self.assertEqual(result['status'], 'current')
        run.assert_not_called()
        self.assertEqual(conn.commits, 0)

    def test_a_missing_image_is_skipped(self):
        conn = _FakeConnection(rows=[(None, None, True)])
        with mock.patch.object(ocr, '_worker_conn', return_value=conn), \
                mock.patch.object(ocr, 'ocr_image') as run:
            result = ocr.process_page('plats', '22091', '1', 2)
        self.assertEqual(result['status'], 'no_image')
        run.assert_not_called()

    def test_a_missing_row_is_skipped(self):
        conn = _FakeConnection(rows=[])
        with mock.patch.object(ocr, '_worker_conn', return_value=conn):
            result = ocr.process_page('plats', '22091', '1', 2)
        self.assertEqual(result['status'], 'missing')

    def test_owner_extraction_failure_still_stores_the_text(self):
        conn = _FakeConnection(rows=[(PNG, None, True)])
        with mock.patch.object(ocr, '_worker_conn', return_value=conn), \
                mock.patch.object(ocr, 'ocr_image', return_value={
                    'text': 'owner text', 'tiles': [], 'usage': {},
                    'seconds': 1.0, 'width': 10, 'height': 20}), \
                mock.patch.object(ocr, 'extract_owners',
                                  side_effect=RuntimeError('model down')):
            result = ocr.process_page('plats', '22091', '1', 2)
        self.assertEqual(result['status'], 'stored')
        self.assertIsNone(result['owners'])
        self.assertIn('owner_error', result['meta'])
        self.assertEqual(conn.commits, 1)


class SelectPagesTest(unittest.TestCase):
    def test_incremental_selection_compares_the_clean_sha(self):
        conn = _FakeConnection()
        ocr._select_pages(conn, 'plats', '22091', 10, force=False)
        sql, params = conn.cursor_obj.calls[-1]
        self.assertIn("ocr_sha256_clean is null", sql)
        self.assertIn('encode(sha256(image_data_clean)', sql)
        self.assertIn('limit %s', sql)
        self.assertEqual(params, ['22091', 10])

    def test_force_ignores_the_stored_sha(self):
        conn = _FakeConnection()
        ocr._select_pages(conn, 'plats', '22091', None, force=True)
        sql, params = conn.cursor_obj.calls[-1]
        self.assertNotIn('ocr_sha256_clean is null', sql)
        self.assertEqual(params, ['22091'])


class RefreshOwnersTest(unittest.TestCase):
    def test_refresh_rewrites_owners_but_not_the_text(self):
        conn = _FakeConnection(rows=[('some text', {'seconds': 2})])
        with mock.patch.object(ocr, '_worker_conn', return_value=conn), \
                mock.patch.object(ocr, 'extract_owners',
                                  return_value=([{'name': 'A'}],
                                                {'total_tokens': 3}, 0.1)):
            result = ocr._refresh_page('plats', '22091', '1', 2)
        self.assertEqual(result['status'], 'stored')
        self.assertEqual(result['owner_count'], 1)
        sql = conn.cursor_obj.calls[-1][0]
        self.assertIn('update plats set ocr_owners', sql)
        self.assertNotIn('ocr_text =', sql)
        self.assertEqual(conn.commits, 1)

    def test_a_page_without_text_is_skipped(self):
        conn = _FakeConnection(rows=[(None, {})])
        with mock.patch.object(ocr, '_worker_conn', return_value=conn), \
                mock.patch.object(ocr, 'extract_owners') as extract:
            result = ocr._refresh_page('plats', '22091', '1', 2)
        self.assertEqual(result['status'], 'no_text')
        extract.assert_not_called()
        self.assertEqual(conn.commits, 0)


class RunTest(unittest.TestCase):
    def test_statuses_are_counted_and_failures_do_not_stop_the_run(self):
        conn = _FakeConnection()
        pages = [('1', 1, True), ('1', 2, True), ('2', 1, True),
                 ('3', 1, True)]
        results = [
            {'status': 'stored', 'chars': 10, 'owner_count': 2},
            {'status': 'current'},
            RuntimeError('ocr down'),
            {'status': 'stored', 'chars': 20, 'owner_count': 3},
        ]

        def fake_process(*args, **kwargs):
            value = results.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        with mock.patch.object(ocr, 'connect_db', return_value=conn), \
                mock.patch.object(ocr, 'ensure_ocr_columns'), \
                mock.patch.object(ocr, '_select_pages', return_value=pages), \
                mock.patch.object(ocr, 'process_page',
                                  side_effect=fake_process):
            stats = ocr.run(table='plats', geoid='22091', workers=2,
                            log=lambda *_: None)
        self.assertEqual(stats['selected'], 4)
        self.assertEqual(stats['stored'], 2)
        self.assertEqual(stats['current'], 1)
        self.assertEqual(stats['failed'], 1)
        self.assertEqual(stats['chars'], 30)
        self.assertEqual(stats['owners'], 5)
        self.assertEqual(len(stats['failure_samples']), 1)


class EnsureColumnsTest(unittest.TestCase):
    def test_the_ocr_columns_and_indexes_are_added_idempotently(self):
        conn = _FakeConnection()
        ocr.ensure_ocr_columns(conn, 'partitions')
        sql = conn.cursor_obj.calls[-1][0]
        for column in ('ocr_text', 'ocr_owners', 'ocr_engine',
                       'ocr_sha256_clean', 'ocr_at', 'ocr_metadata'):
            self.assertIn('add column if not exists ' + column, sql)
        self.assertIn('partitions_ocr_owners_idx', sql)
        self.assertEqual(conn.commits, 1)


if __name__ == '__main__':
    unittest.main()
