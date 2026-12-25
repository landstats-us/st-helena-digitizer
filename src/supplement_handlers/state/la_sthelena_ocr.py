"""OCR the St. Helena recorded page images and extract owner information.

Each scanned page is stored twice: `image_data` holds the raw scan bytes and
`image_data_clean` holds a cleaned grayscale copy with watermarks removed. This module reads the cleaned
copy, runs GLM-OCR over overlapping tiles of it, and writes the text and the
owner-name candidates back to the same page row.

Why tiles: the OCR service downsizes a whole page to roughly 6k image tokens,
which loses the small names printed inside a survey drawing. A 2x2 grid on a
plat and a 1x2 horizontal split on a text page keep those names legible. Text
pages are split horizontally so a line is never cut in half.

Owner extraction is a second, text-only pass through the local
Inkling-2-Mini model, which turns the OCR text into a JSON array of
{name, role, context} objects. The OCR engine cannot follow that instruction
itself; its only prompts are "Text Recognition:", "Formula Recognition:" and
"Table Recognition:".

USAGE (as a Ray job):
    python3 -m src.supplement_handlers.state.la_sthelena_ocr \
        --table plats --geoid 22091 [--limit N] [--workers 16] \
        [--force] [--dry-run]

    # Re-extract owners from stored text without re-running OCR:
    python3 -m src.supplement_handlers.state.la_sthelena_ocr \
        --table plats --geoid 22091 --owners-only

PROBE (one page, prints the OCR text, owners and timing):
    python3 -m src.supplement_handlers.state.la_sthelena_ocr \
        --probe-table plats --probe-document 21713349 --probe-page 2

The job is incremental: it selects pages whose `ocr_sha256_clean` is null or
does not match the current `image_data_clean`, so a re-run after a failed or
interrupted pass only handles the pages that still need work. `--force`
re-OCRs every selected page.
"""
import argparse
import base64
import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from PIL import Image

DEFAULT_GEOID = '22091'
DEFAULT_TABLE = 'plats'
TABLES = ('plats', 'partitions', 'deeds',
          'mortgage_pdf', 'corrections', 'right_of_way_pdf',
          'quit_claim_pdf', 'tax_lien_pdf', 'lease_pdf')

LITELLM_BASE = os.getenv('LITELLM_BASE', 'http://localhost:8000/v1')
OCR_MODEL = os.getenv('GLM_OCR_MODEL', 'glm-ocr')
OWNER_MODEL = os.getenv('OWNER_MODEL', 'inkling-2-mini-nothink')
OCR_PROMPT = 'Text Recognition:'
OWNER_PROMPT_VERSION = 'v1'

PLAT_TILES = (2, 2)
TEXT_TILES = (2, 1)
TILE_OVERLAP = 0.08
OWNER_CHUNK_CHARS = 10000
OWNER_MAX_CHUNKS = 8
HTTP_TIMEOUT = 300
HTTP_ATTEMPTS = 3

OWNER_PROMPT = '''You extract real-property owner information from OCR text of recorded Louisiana land documents (plats, partitions, deeds).

Return JSON only, with this exact shape:
{"owners":[{"name":"...","role":"...","context":"..."}]}

Rules:
- Include every person, estate, company, church, or public body identified as an owner, seller, buyer, grantor, grantee, petitioner, defendant, adjacent owner, heir, or the person a survey/plat was prepared for.
- Do not include surveyors, notaries, clerks, witnesses, attorneys, or judges unless the text also identifies them as an owner.
- Normalize names to Title Case. Keep "et al", "et ux", and "estate" as part of the name when present.
- role must be one of: owner, grantor, grantee, seller, buyer, petitioner, defendant, adjacent_owner, survey_for, heir, unknown.
- context is at most 160 characters copied from the OCR text that supports the name.
- Deduplicate by name and role.
- If there are no owners, return {"owners":[]}.
'''

ROLE_VALUES = {
    'owner', 'grantor', 'grantee', 'seller', 'buyer', 'petitioner',
    'defendant', 'adjacent_owner', 'survey_for', 'heir', 'unknown',
}

_OCR_COLUMNS_TEMPLATE = """
alter table {table} add column if not exists ocr_text text;
alter table {table} add column if not exists ocr_owners jsonb;
alter table {table} add column if not exists ocr_engine text;
alter table {table} add column if not exists ocr_sha256_clean text;
alter table {table} add column if not exists ocr_at timestamptz;
alter table {table} add column if not exists ocr_metadata jsonb;
create index if not exists {table}_ocr_owners_idx
    on {table} using gin (ocr_owners);
create index if not exists {table}_ocr_sha256_clean_idx
    on {table} (ocr_sha256_clean);
comment on column {table}.ocr_text is
    'GLM-OCR text for this page, merged from overlapping tiles.';
comment on column {table}.ocr_owners is
    'Owner candidates extracted from ocr_text, each with name, role and context.';
comment on column {table}.ocr_sha256_clean is
    'SHA-256 of the image_data_clean that ocr_text describes.';
"""

_thread_local = threading.local()
_log = logging.getLogger(__name__)


def table_name(table):
    if table not in TABLES:
        raise ValueError('unknown table %r' % (table,))
    return table


def connect_db():
    """Open the archive connection and disable the server's idle timeouts."""
    import psycopg
    conn = psycopg.connect(os.environ['PG_CONN'])
    try:
        with conn.cursor() as cur:
            cur.execute('set idle_session_timeout = 0')
            cur.execute('set idle_in_transaction_session_timeout = 0')
        conn.commit()
    except Exception:
        conn.rollback()
    return conn


def _worker_conn():
    conn = getattr(_thread_local, 'conn', None)
    if conn is None or conn.closed:
        conn = connect_db()
        _thread_local.conn = conn
    return conn


def ensure_ocr_columns(conn, table=DEFAULT_TABLE):
    table = table_name(table)
    with conn.cursor() as cur:
        cur.execute(_OCR_COLUMNS_TEMPLATE.format(table=table))
    conn.commit()


def _request_json(url, payload, timeout=HTTP_TIMEOUT, attempts=HTTP_ATTEMPTS):
    body = json.dumps(payload).encode()
    headers = {'Content-Type': 'application/json'}
    key = os.getenv('LITELLM_API_KEY')
    if key:
        headers['Authorization'] = 'Bearer ' + key
    last = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
        if attempt + 1 < attempts:
            time.sleep(2 ** attempt)
    raise last


def _chat(model, messages, max_tokens, timeout=HTTP_TIMEOUT):
    return _request_json(
        LITELLM_BASE.rstrip('/') + '/chat/completions',
        {
            'model': model,
            'messages': messages,
            'max_tokens': max_tokens,
            'temperature': 0.0,
        },
        timeout=timeout,
    )


def _tiles(image, rows, cols, overlap=TILE_OVERLAP):
    width, height = image.size
    out = []
    for row in range(rows):
        for col in range(cols):
            left = max(0, int(width * (col / cols - overlap)))
            right = min(width, int(width * ((col + 1) / cols + overlap)))
            top = max(0, int(height * (row / rows - overlap)))
            bottom = min(height, int(height * ((row + 1) / rows + overlap)))
            out.append(((col, row), image.crop((left, top, right, bottom))))
    return out


def _image_data_url(image):
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    encoded = base64.b64encode(buffer.getvalue()).decode()
    return 'data:image/png;base64,' + encoded


def _ocr_tile(image):
    response = _chat(
        OCR_MODEL,
        [{'role': 'user', 'content': [
            {'type': 'image_url', 'image_url': {'url': _image_data_url(image)}},
            {'type': 'text', 'text': OCR_PROMPT},
        ]}],
        max_tokens=8192,
    )
    choice = response['choices'][0]
    text = choice['message'].get('content') or ''
    return text, response.get('usage') or {}, choice.get('finish_reason')


def _dedupe_lines(text):
    lines = []
    previous = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and stripped == previous:
            continue
        lines.append(line.rstrip())
        previous = stripped or previous
    return '\n'.join(lines).strip()


def ocr_image(image_bytes, is_plat_page):
    """OCR one cleaned page and return merged text plus per-tile metadata."""
    started = time.monotonic()
    image = Image.open(io.BytesIO(image_bytes)).convert('RGB')
    rows, cols = PLAT_TILES if is_plat_page else TEXT_TILES
    parts = []
    tile_meta = []
    total_usage = {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}
    for (col, row), tile in _tiles(image, rows, cols):
        tile_started = time.monotonic()
        text, usage, finish_reason = _ocr_tile(tile)
        parts.append(text)
        for key in total_usage:
            total_usage[key] += int(usage.get(key) or 0)
        tile_meta.append({
            'col': col,
            'row': row,
            'width': tile.width,
            'height': tile.height,
            'chars': len(text),
            'finish_reason': finish_reason,
            'usage': usage,
            'seconds': round(time.monotonic() - tile_started, 2),
        })
    return {
        'text': _dedupe_lines('\n'.join(parts)),
        'tiles': tile_meta,
        'usage': total_usage,
        'seconds': round(time.monotonic() - started, 2),
        'width': image.width,
        'height': image.height,
    }


def _parse_owner_json(content):
    content = (content or '').strip()
    if content.startswith('```'):
        content = re.sub(r'^```(?:json)?\s*', '', content)
        content = re.sub(r'\s*```$', '', content)
    start = content.find('{')
    end = content.rfind('}')
    if start < 0 or end < start:
        raise ValueError('owner response is not a JSON object')
    data = json.loads(content[start:end + 1])
    owners = []
    seen = set()
    for item in data.get('owners') or []:
        if not isinstance(item, dict):
            continue
        name = ' '.join(str(item.get('name') or '').split())
        if not name:
            continue
        role = str(item.get('role') or 'unknown').strip().lower()
        if role not in ROLE_VALUES:
            role = 'unknown'
        context = ' '.join(str(item.get('context') or '').split())[:200]
        key = (name.lower(), role)
        if key in seen:
            continue
        seen.add(key)
        owners.append({'name': name, 'role': role, 'context': context})
    return owners


def _text_chunks(text, size=OWNER_CHUNK_CHARS, max_chunks=OWNER_MAX_CHUNKS):
    """Split OCR text on line boundaries so every chunk reaches the model.

    A dense survey sheet can exceed 70k characters, and a repeating OCR loop
    can push the real names past any single-request window. Chunks overlap
    only at the cut line, and the caller deduplicates the merged owners.
    """
    text = text.strip()
    if not text:
        return []
    chunks = []
    start = 0
    while start < len(text) and len(chunks) < max_chunks:
        end = min(len(text), start + size)
        if end < len(text):
            newline = text.rfind('\n', start, end)
            if newline > start + size // 2:
                end = newline
        chunks.append(text[start:end])
        start = end
    if len(chunks) > 1 and len(chunks[-1]) < size // 10:
        chunks[-2] += chunks[-1]
        chunks.pop()
    return chunks


def _merge_owners(groups):
    """Merge per-chunk owner lists, deduplicating by (name, role)."""
    merged = {}
    order = []
    for owners in groups:
        for owner in owners:
            key = (owner['name'].lower(), owner['role'])
            if key not in merged:
                merged[key] = owner
                order.append(key)
            elif len(owner['context']) > len(merged[key]['context']):
                merged[key] = dict(merged[key], context=owner['context'])
    return [merged[key] for key in order]


def extract_owners(text):
    """Turn OCR text into a list of {name, role, context} owner candidates."""
    chunks = _text_chunks(text)
    if not chunks:
        return [], {}, 0.0
    started = time.monotonic()
    groups = []
    usage = {}
    for chunk in chunks:
        chunk_owners, chunk_usage = _extract_chunk(chunk)
        groups.append(chunk_owners)
        for key, value in chunk_usage.items():
            if isinstance(value, (int, float)):
                usage[key] = usage.get(key, 0) + value
            else:
                usage.setdefault(key, value)
    owners = _merge_owners(groups)
    return owners, usage, round(time.monotonic() - started, 2)


def _extract_chunk(chunk, max_tokens=4096):
    """Extract owners from one chunk, retrying a truncated JSON response."""
    response = _chat(
        OWNER_MODEL,
        [
            {'role': 'system', 'content': OWNER_PROMPT},
            {'role': 'user', 'content': chunk},
        ],
        max_tokens=max_tokens,
        timeout=120,
    )
    content = response['choices'][0]['message'].get('content') or ''
    usage = dict(response.get('usage') or {})
    try:
        return _parse_owner_json(content), usage
    except ValueError:
        if max_tokens >= 8192:
            raise
        owners, retry_usage = _extract_chunk(chunk, max_tokens=8192)
        for key, value in retry_usage.items():
            if isinstance(value, (int, float)):
                usage[key] = usage.get(key, 0) + value
            else:
                usage.setdefault(key, value)
        return owners, usage


def _fetch_page(conn, table, geoid, document_id, page_number):
    with conn.cursor() as cur:
        cur.execute(
            'select image_data_clean, ocr_sha256_clean, is_plat_page '
            'from %s where geoid = %%s and document_id = %%s '
            'and page_number = %%s' % table_name(table),
            [geoid, document_id, page_number])
        return cur.fetchone()


def _store_page(conn, table, geoid, document_id, page_number, result):
    from psycopg.types.json import Jsonb
    with conn.cursor() as cur:
        cur.execute(
            'update %s set ocr_text = %%s, ocr_owners = %%s, '
            'ocr_engine = %%s, ocr_sha256_clean = %%s, ocr_at = now(), '
            'ocr_metadata = %%s where geoid = %%s and document_id = %%s '
            'and page_number = %%s' % table_name(table),
            [
                result['text'],
                Jsonb(result['owners']),
                OCR_MODEL,
                result['sha256'],
                Jsonb(result['meta']),
                geoid,
                document_id,
                page_number,
            ])
    conn.commit()


def process_page(table, geoid, document_id, page_number, force=False,
                 dry_run=False):
    """OCR and store one page. Returns a small status dict."""
    table = table_name(table)
    conn = _worker_conn()
    row = _fetch_page(conn, table, geoid, document_id, page_number)
    if not row:
        return {'status': 'missing', 'document_id': document_id,
                'page_number': page_number}
    image_bytes, stored_sha, is_plat_page = row
    if image_bytes is None:
        return {'status': 'no_image', 'document_id': document_id,
                'page_number': page_number}
    sha256 = hashlib.sha256(image_bytes).hexdigest()
    if not force and stored_sha == sha256:
        return {'status': 'current', 'document_id': document_id,
                'page_number': page_number}

    ocr = ocr_image(image_bytes, bool(is_plat_page))
    owner_error = None
    try:
        owners, owner_usage, owner_seconds = extract_owners(ocr['text'])
    except Exception as exc:
        _log.warning('owner extraction failed for %s p%s: %s',
                     document_id, page_number, exc)
        owners, owner_usage, owner_seconds = None, {}, 0.0
        owner_error = str(exc)
    meta = {
        'tiles': ocr['tiles'],
        'usage': ocr['usage'],
        'seconds': ocr['seconds'],
        'owner_model': OWNER_MODEL,
        'owner_prompt_version': OWNER_PROMPT_VERSION,
        'owner_usage': owner_usage,
        'owner_seconds': owner_seconds,
        'owner_chunks': len(_text_chunks(ocr['text'])),
        'width': ocr['width'],
        'height': ocr['height'],
    }
    if owner_error:
        meta['owner_error'] = owner_error
    result = {
        'status': 'dry_run' if dry_run else 'stored',
        'document_id': document_id,
        'page_number': page_number,
        'sha256': sha256,
        'text': ocr['text'],
        'owners': owners,
        'meta': meta,
        'chars': len(ocr['text']),
        'owner_count': len(owners or []),
    }
    if not dry_run:
        _store_page(conn, table, geoid, document_id, page_number, result)
    return result


def _select_pages(conn, table, geoid, limit, force):
    table = table_name(table)
    where = 'image_data_clean is not null'
    if not force:
        where += (" and (ocr_sha256_clean is null or ocr_sha256_clean <> "
                  "encode(sha256(image_data_clean), 'hex'))")
    sql = ('select document_id, page_number, is_plat_page '
           'from %s where geoid = %%s and %s '
           'order by document_id, page_number' % (table, where))
    params = [geoid]
    if limit:
        sql += ' limit %s'
        params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def run(table=DEFAULT_TABLE, geoid=DEFAULT_GEOID, limit=None, workers=16,
        force=False, dry_run=False, log=_log.info):
    table = table_name(table)
    conn = connect_db()
    try:
        ensure_ocr_columns(conn, table)
        pages = _select_pages(conn, table, geoid, limit, force)
    finally:
        conn.close()

    stats = {
        'table': table,
        'geoid': geoid,
        'selected': len(pages),
        'stored': 0,
        'current': 0,
        'missing': 0,
        'no_image': 0,
        'failed': 0,
        'chars': 0,
        'owners': 0,
        'dry_run': dry_run,
    }
    if not pages:
        log('no pages need OCR in %s', table)
        return stats

    log('OCR %s page(s) from %s with %s worker(s)',
        len(pages), table, workers)
    started = time.monotonic()
    completed = 0
    failures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(process_page, table, geoid, document_id, page_number,
                        force, dry_run): (document_id, page_number)
            for document_id, page_number, _ in pages
        }
        for future in as_completed(futures):
            document_id, page_number = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                stats['failed'] += 1
                failures.append((document_id, page_number, str(exc)))
                log('  failed %s p%s: %s', document_id, page_number, exc)
            else:
                status = result['status']
                if status in ('stored', 'dry_run'):
                    stats['stored'] += 1
                    stats['chars'] += result['chars']
                    stats['owners'] += result['owner_count']
                elif status in stats:
                    stats[status] += 1
            completed += 1
            if completed % 25 == 0 or completed == len(futures):
                elapsed = time.monotonic() - started
                rate = completed / elapsed if elapsed else 0
                remaining = len(futures) - completed
                eta = remaining / rate if rate else 0
                log('  [%s/%s] %.2f pages/s ETA %.0f min, stored=%s '
                    'current=%s failed=%s owners=%s',
                    completed, len(futures), rate, eta / 60,
                    stats['stored'], stats['current'], stats['failed'],
                    stats['owners'])
    stats['seconds'] = round(time.monotonic() - started, 1)
    stats['failure_samples'] = failures[:10]
    return stats


def _select_text_pages(conn, table, geoid, limit):
    sql = ('select document_id, page_number from %s '
           'where geoid = %%s and ocr_text is not null '
           'order by document_id, page_number' % table_name(table))
    params = [geoid]
    if limit:
        sql += ' limit %s'
        params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _refresh_page(table, geoid, document_id, page_number):
    """Re-extract owners from stored OCR text without re-running OCR."""
    from psycopg.types.json import Jsonb
    table = table_name(table)
    conn = _worker_conn()
    with conn.cursor() as cur:
        cur.execute(
            'select ocr_text, ocr_metadata from %s where geoid = %%s '
            'and document_id = %%s and page_number = %%s' % table,
            [geoid, document_id, page_number])
        row = cur.fetchone()
    if not row:
        return {'status': 'missing', 'document_id': document_id,
                'page_number': page_number}
    text, meta = row
    if text is None:
        return {'status': 'no_text', 'document_id': document_id,
                'page_number': page_number}
    owners, usage, seconds = extract_owners(text)
    meta = dict(meta or {})
    meta.pop('owner_error', None)
    meta.update({
        'owner_model': OWNER_MODEL,
        'owner_prompt_version': OWNER_PROMPT_VERSION,
        'owner_usage': usage,
        'owner_seconds': seconds,
        'owner_chunks': len(_text_chunks(text)),
    })
    with conn.cursor() as cur:
        cur.execute(
            'update %s set ocr_owners = %%s, ocr_metadata = %%s '
            'where geoid = %%s and document_id = %%s '
            'and page_number = %%s' % table,
            [Jsonb(owners), Jsonb(meta), geoid, document_id, page_number])
    conn.commit()
    return {'status': 'stored', 'document_id': document_id,
            'page_number': page_number, 'owner_count': len(owners)}


def refresh_owners(table=DEFAULT_TABLE, geoid=DEFAULT_GEOID, limit=None,
                   workers=16, log=_log.info):
    """Re-extract owners for every page that already has OCR text."""
    table = table_name(table)
    conn = connect_db()
    try:
        pages = _select_text_pages(conn, table, geoid, limit)
    finally:
        conn.close()
    stats = {'table': table, 'geoid': geoid, 'selected': len(pages),
             'stored': 0, 'missing': 0, 'no_text': 0, 'failed': 0,
             'owners': 0}
    if not pages:
        log('no OCR text to re-extract in %s', table)
        return stats
    log('re-extract owners for %s page(s) in %s with %s worker(s)',
        len(pages), table, workers)
    started = time.monotonic()
    completed = 0
    failures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_refresh_page, table, geoid, document_id,
                        page_number): (document_id, page_number)
            for document_id, page_number in pages
        }
        for future in as_completed(futures):
            document_id, page_number = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                stats['failed'] += 1
                failures.append((document_id, page_number, str(exc)))
                log('  failed %s p%s: %s', document_id, page_number, exc)
            else:
                status = result['status']
                if status == 'stored':
                    stats['stored'] += 1
                    stats['owners'] += result['owner_count']
                elif status in stats:
                    stats[status] += 1
            completed += 1
            if completed % 50 == 0 or completed == len(futures):
                elapsed = time.monotonic() - started
                rate = completed / elapsed if elapsed else 0
                log('  [%s/%s] %.2f pages/s stored=%s failed=%s owners=%s',
                    completed, len(futures), rate, stats['stored'],
                    stats['failed'], stats['owners'])
    stats['seconds'] = round(time.monotonic() - started, 1)
    stats['failure_samples'] = failures[:10]
    return stats


def _probe(args):
    conn = connect_db()
    try:
        row = _fetch_page(conn, args.probe_table, args.geoid,
                          args.probe_document, args.probe_page)
    finally:
        conn.close()
    if not row:
        raise SystemExit('no such page')
    image_bytes, _, is_plat_page = row
    if image_bytes is None:
        raise SystemExit('page has no cleaned image')
    ocr = ocr_image(image_bytes, bool(is_plat_page))
    owners, owner_usage, owner_seconds = extract_owners(ocr['text'])
    print(json.dumps({
        'table': args.probe_table,
        'document_id': args.probe_document,
        'page': args.probe_page,
        'is_plat_page': bool(is_plat_page),
        'width': ocr['width'],
        'height': ocr['height'],
        'seconds': ocr['seconds'],
        'chars': len(ocr['text']),
        'tiles': ocr['tiles'],
        'usage': ocr['usage'],
        'owner_seconds': owner_seconds,
        'owner_usage': owner_usage,
        'owners': owners,
        'text': ocr['text'],
    }, indent=2))


def main(argv=None):
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    parser = argparse.ArgumentParser()
    parser.add_argument('--geoid', default=DEFAULT_GEOID)
    parser.add_argument('--table', default=DEFAULT_TABLE, choices=TABLES)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--workers', type=int, default=16)
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--owners-only', action='store_true',
                        help='re-extract owners from stored ocr_text')
    parser.add_argument('--probe-table', default=DEFAULT_TABLE, choices=TABLES)
    parser.add_argument('--probe-document')
    parser.add_argument('--probe-page', type=int)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    if args.probe_document:
        if args.probe_page is None:
            parser.error('--probe-page is required with --probe-document')
        return _probe(args)
    if args.owners_only:
        stats = refresh_owners(
            table=args.table,
            geoid=args.geoid,
            limit=args.limit,
            workers=args.workers,
        )
    else:
        stats = run(
            table=args.table,
            geoid=args.geoid,
            limit=args.limit,
            workers=args.workers,
            force=args.force,
            dry_run=args.dry_run,
        )
    print(json.dumps(stats, indent=2, default=str))


if __name__ == '__main__':
    main()
