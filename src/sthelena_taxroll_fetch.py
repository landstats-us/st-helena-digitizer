"""Fetch every St. Helena Parish (22091) STAX tax account -- complete legal
description plus the account's other attributes -- into taxroll.

Source: the Louisiana Tax Commission STAX portal's public, unauthenticated
API (the endpoints the portal SPA itself uses; see
src/supplement_handlers/vendor/la_stax_roll.py):

    GET /API/v1/taxrolls/parish/<fips>/years?format=json      available roll years
    GET /API/v1/taxrolls/<year>/<fips>/taxpayer/_?format=json  the account list
    GET /API/v1/taxrolls/<year>/<fips>/<AssessmentNo>/export   a 2-page PDF

The search feed's LegalDescription column is null for this parish (measured
2026-12-16: 0 of 9,099 rows carry one), so the legal description comes from
the certified roll ZIP's LEGAL.TXT -- the roll's own complete text for all
9,036 accounts.  The per-account export PDF carries the same text but
TRUNCATES descriptions over ~3.8k characters (measured 2026-12-17: the four
longest of ten accounts >3,800 chars are cut mid-sentence in the PDF;
LEGAL.TXT keeps them whole, up to 10,245 chars), so LEGAL.TXT wins wherever
both exist.  The export PDF still supplies the account status, ward, tax
authority, the ASSESSED VALUES lines and totals, and the millage / taxes-due
table.

Every PDF is also kept in supplement.la_stax_pdf (the handler-wide document
store, DDL in acquire_db/supplement/la_stax.sql) with the standard parsed
payload, so LA_STAX_VALUES_SUPPLEMENTER can reuse the document instead of
fetching it again.

Roll rows with the same AssessmentNo (63 of 9,099 on 2026-12-16) differ only
in SubdivisionName; they merge into one row, coalescing the non-blank values.

Run:  python3 -m src.sthelena_taxroll_fetch [--refresh] [--limit N]
Resumes: accounts already in taxroll for the roll year are
skipped unless --refresh is given.
"""

import argparse
import csv
import hashlib
import io
import logging
import os
import re
import sys
import threading
import time
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

import psycopg2
import requests
from psycopg2.extras import Json, execute_values

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.supplement_handlers.vendor.la_stax_values import (  # noqa: E402
    PARSER_VERSION, _pdf_text, export_url, parse_pdf_text,
    parse_property_description)

logger = logging.getLogger('taxroll')

GEOID = '22091'
FIPS = '22091'
API = 'https://stax.latax.la.gov/API/v1/taxrolls'
ROLLS_BASE = 'https://stax.latax.la.gov/TaxRollsFolder'
PARISH_STEM = 'STHELENA'          # ZIP stems look like St.Helena_2026_863_TaxRoll
_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
       '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')
CONCURRENCY = 8
CONSECUTIVE_FAILURE_BUDGET = 60
COMMIT_EVERY = 100

DDL = """
create table if not exists taxroll (
    tax_year           integer not null,
    fips               text    not null,
    assessment_no      text    not null,
    assessment_key     text,
    taxpayer_name      text,
    taxpayer_mailing   text,
    situs_address      text,
    subdivision_name   text,
    sequence_nos       text,
    owner_city         text,
    owner_state        text,
    owner_zip          text,
    status             text,
    ward               text,
    tax_authority      text,
    legal_description  text,
    legal_block        text,
    legal_lot          text,
    deed_page          text,
    stated_acres       numeric,
    section            text,
    township           text,
    range              text,
    values_lines       jsonb,
    assessed_total     integer,
    homestead_assessed integer,
    taxable_assessed   integer,
    homestead_claim    boolean,
    millage_lines      jsonb,
    taxes_due_total    numeric,
    taxes_due_homestead numeric,
    taxes_due_taxable  numeric,
    export_status      text,
    source_url         text,
    fetched_at         timestamptz not null default now(),
    primary key (tax_year, fips, assessment_no)
);
comment on table taxroll is
    'St. Helena Parish (22091) STAX certified roll accounts: every account of the '
    'latest roll year with the complete legal description and attributes from its '
    'export PDF. Fetched by src/taxroll_fetch.py; PDFs kept in '
    'supplement.la_stax_pdf.';
create index if not exists taxroll_key_idx
    on taxroll (assessment_key);
"""

_MILLAGE_TOKEN = re.compile(r'^\d+(?:\.\d+)?M$', re.I)
_MONEY = re.compile(r'^\$[\d,]+(?:\.\d{2})?$')
_MILLAGE_HEADERS = {'DESCRIPTION', 'MILLAGE', 'TOTAL', 'HOMESTEAD',
                    'TAXES', 'DUE', 'TAXABLE'}
_PLSS = re.compile(r'SEC\.?\s*(\d{1,3})\s*[-\u2013\u2014]*\s*'
                   r'T(\d{1,2})\s*([NS])\s*[-\u2013\u2014]*\s*'
                   r'R(\d{1,2})\s*([EW])', re.I)
_ACRES = re.compile(r'(\d[\d,]*\.?\d*)\s*ACRES?\b', re.I)


def norm_acct(value):
    """Assessment-number join key: uppercase alnum, leading zeros stripped."""
    a = re.sub(r'[^A-Z0-9]', '', str(value or '').strip().upper())
    return a.lstrip('0') or a


def certified_roll_zip(session, year):
    """URL of the parish's newest certified roll ZIP for a year, or None.

    TaxRollsFolder/<year>/ is a plain IIS listing; a parish can upload several
    times a year (St. Helena 2026: uploads 418, 809 and 863), and the newest
    upload -- the highest submission number in the stem -- is the certified
    roll (same rule as source_handlers/.../la_stax.py).
    """
    resp = session.get(f'{ROLLS_BASE}/{year}/', timeout=(10, 60))
    resp.raise_for_status()
    best = None
    for href in re.findall(r'HREF="([^"]+)"', resp.text, re.I):
        name = href.rstrip('/').rsplit('/', 1)[-1]
        if not name.lower().endswith('.zip'):
            continue
        toks = [t for t in re.split(r'[^A-Za-z0-9]+', name[:-4]) if t]
        stem = ''.join(t for t in toks if t.isalpha()).upper()
        if not stem.startswith(PARISH_STEM):
            continue
        try:
            submission = int(toks[toks.index(str(year)) + 1])
        except (ValueError, IndexError):
            continue
        if best is None or submission > best[0]:
            if href.startswith('/'):
                full = f'https://stax.latax.la.gov{href}'
            else:
                full = f'{ROLLS_BASE}/{year}/{href}'
            best = (submission, full)
    return best[1] if best else None


def roll_legal_descriptions(session, year):
    """-> (by_raw, by_norm): two lookup maps of LEGAL.TXT text from the
    certified roll ZIP (~-quoted CSV, latin-1; the roll's complete official
    text, which the export PDF truncates above ~3.8k characters).  by_raw is
    keyed by the exact assessment number -- the roll carries both '83535' and
    '083535' as distinct accounts -- by_norm the zero-stripped join key as a
    fallback for padding/letter-suffix variants."""
    url = certified_roll_zip(session, year)
    if not url:
        logger.warning('no certified roll ZIP found for %s %d', GEOID, year)
        return {}, {}
    resp = session.get(url, timeout=(15, 120))
    resp.raise_for_status()
    by_raw, by_norm = {}, {}
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        names = {n.upper().rsplit('/', 1)[-1]: n for n in archive.namelist()}
        member = names.get('LEGAL.TXT')
        if not member:
            logger.warning('%s has no LEGAL.TXT', url)
            return {}, {}
        with archive.open(member) as handle:
            reader = csv.reader(io.TextIOWrapper(handle, encoding='latin-1',
                                                 errors='replace', newline=''),
                                delimiter=',', quotechar='~')
            for row in reader:
                if len(row) < 4:
                    continue
                raw = row[2].strip()
                text = re.sub(r'\s+', ' ', row[3]).strip()
                if not raw or not text:
                    continue
                by_raw.setdefault(raw, text)
                key = norm_acct(raw)
                if key:
                    by_norm.setdefault(key, text)
    logger.info('LEGAL.TXT: %d account descriptions from %s',
                len(by_raw), url)
    return by_raw, by_norm


def derive_location(legal):
    """section / township / range / stated_acres from a legal description."""
    out = {}
    if not legal:
        return out
    m = _PLSS.search(legal)
    if m:
        out['section'] = m.group(1)
        out['township'] = 'T%s%s' % (m.group(2), m.group(3))
        out['range'] = 'R%s%s' % (m.group(4), m.group(5))
    m = _ACRES.search(legal)
    if m:
        try:
            out['stated_acres'] = float(m.group(1).replace(',', ''))
        except ValueError:
            pass
    return out


def money(token):
    return float(token.replace(',', '').lstrip('$'))


def parse_status_ward(text):
    """The page-1 header: STATUS, and the ward / tax authority beside it."""
    status = None
    m = re.search(r'STATUS:\s*([A-Z]+)', text)
    if m:
        status = m.group(1)
    ward = authority = None
    i = text.find('WARD')
    j = text.find('TAXPAYER INFORMATION')
    if i >= 0 and j > i:
        toks = [t.strip() for t in text[i + len('WARD'):j].split('\n') if t.strip()]
        if toks and re.match(r'^\d{2}$', toks[-1]):
            ward = toks[-1]
            toks = toks[:-1]
        letters = [t for t in toks if re.search(r'[A-Z]', t)]
        if letters:
            authority = ' '.join(letters)
    return status, ward, authority


def parse_values_totals(text):
    """The ASSESSED VALUES TOTALS row: (total, homestead, taxable)."""
    i = text.find('ASSESSED VALUES')
    if i < 0:
        return None, None, None
    j = text.find('ESTIMATED TAXES', i)
    seg = text[i:j if j > i else None]
    m = re.search(r'TOTALS\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)', seg)
    if not m:
        return None, None, None
    return (int(m.group(1).replace(',', '')),
            int(m.group(2).replace(',', '')),
            int(m.group(3).replace(',', '')))


def parse_millage(text):
    """The millage / taxes-due table: ([authority, millage, total, homestead,
    taxes_due], ...), (total, homestead, taxable) of its TOTALS row."""
    i = text.find('ESTIMATED TAXES')
    if i < 0:
        return None, None, None, None
    j = text.find('PROPERTY DESCRIPTION', i)
    tokens = [t.strip() for t in text[i:j if j > i else None].split('\n')
              if t.strip()]
    k = 0
    while k < len(tokens) and tokens[k].upper() in _MILLAGE_HEADERS:
        k += 1
    lines = []
    total = homestead = taxable = None
    while k < len(tokens):
        tok = tokens[k]
        if tok.upper() == 'TOTALS':
            nums = [money(x) for x in tokens[k + 1:k + 4] if _MONEY.match(x)]
            if len(nums) == 3:
                total, homestead, taxable = nums
            break
        if (k + 4 < len(tokens) and _MILLAGE_TOKEN.match(tokens[k + 1])
                and all(_MONEY.match(x) for x in tokens[k + 2:k + 5])):
            lines.append([tok, tokens[k + 1], money(tokens[k + 2]),
                          money(tokens[k + 3]), money(tokens[k + 4])])
            k += 5
        else:
            k += 1
    return lines, total, homestead, taxable


def full_legal_description(text):
    """The complete page-2 PROPERTY DESCRIPTION: every line of the tail, joined.

    St. Helena descriptions wrap mid-sentence over several lines, so the whole
    tail is the description (the existing parse_property_description keeps only
    its first line for the supplementer's purposes).
    """
    i = text.find('PROPERTY DESCRIPTION')
    if i < 0:
        return None
    lines = [t.strip() for t in text[i + len('PROPERTY DESCRIPTION'):].split('\n')
             if t.strip()]
    return ' '.join(lines) or None


def parse_account_pdf(body):
    """One export PDF -> the columns taxroll adds beyond the
    roll feed, or (None, note) when the document has nothing usable."""
    try:
        text = _pdf_text(body)
    except Exception as exc:                      # unreadable PDF
        return None, f'pdf unreadable: {exc}'
    out = {}
    out['status'], out['ward'], out['tax_authority'] = parse_status_ward(text)
    total, homestead, taxable = parse_values_totals(text)
    out['assessed_total'], out['homestead_assessed'] = total, homestead
    out['taxable_assessed'] = taxable
    lines, mtotal, mhomestead, mtaxable = parse_millage(text)
    out['millage_lines'] = lines
    out['taxes_due_total'] = mtotal
    out['taxes_due_homestead'] = mhomestead
    out['taxes_due_taxable'] = mtaxable
    legal = full_legal_description(text)
    described = parse_property_description(text)
    if not legal and described.get('legaldesc'):
        legal = described['legaldesc']            # page-1 line as a fallback
    out['legal_description'] = legal
    out['legal_block'] = described.get('block')
    out['legal_lot'] = described.get('lot')
    out['deed_page'] = described.get('page')
    out.update(derive_location(legal))
    parsed = parse_pdf_text(text)
    if parsed is not None:
        parsed['v'] = PARSER_VERSION
        out['_stored_parsed'] = parsed
    return out, None


def merge_roll(rows):
    """The roll feed keyed by AssessmentNo; rows of one account (which differ
    only in SubdivisionName) coalesce into one."""
    accounts = {}
    for row in rows:
        acct = (row.get('AssessmentNo') or '').strip()
        if not acct:
            continue
        cur = accounts.get(acct)
        if cur is None:
            accounts[acct] = dict(row)
            continue
        for key, value in row.items():
            if not cur.get(key) and value:
                cur[key] = value
    return accounts


def get_json(session, url, attempts=4):
    last = None
    for attempt in range(1, attempts + 1):
        try:
            resp = session.get(url, timeout=(10, 60))
            if resp.status_code >= 500:
                last = RuntimeError(f'HTTP {resp.status_code} for {url}')
            else:
                resp.raise_for_status()
                return resp.json()
        except (requests.RequestException, ValueError) as exc:
            last = exc
        time.sleep(min(2 ** attempt, 30))
    raise last


def fetch_pdf(session, url, attempts=4):
    """-> (body | None, export_status)."""
    last = None
    for attempt in range(1, attempts + 1):
        try:
            resp = session.get(url, timeout=(10, 60))
            if resp.status_code == 404:
                return None, '404'
            if resp.status_code >= 400:
                last = RuntimeError(f'HTTP {resp.status_code}')
            elif resp.content[:4] == b'%PDF':
                return resp.content, 'ok'
            else:
                last = RuntimeError('not a PDF')
        except requests.RequestException as exc:
            last = exc
        time.sleep(min(2 ** attempt, 8))
    return None, f'error: {last}'


def build_row(acct, row, year, pdf, parsed, export_status, note, legal_txt=None):
    url = export_url(FIPS, year, acct)
    # LEGAL.TXT (the certified roll's own text) wins over the export PDF,
    # whose PROPERTY DESCRIPTION field truncates above ~3.8k characters.
    legal = (pdf or {}).get('legal_description')
    raw_map, norm_map = legal_txt or ({}, {})
    override = raw_map.get(acct.strip()) or norm_map.get(norm_acct(acct))
    if override:
        legal = override
    loc = derive_location(legal)
    taxpayer = (row.get('TaxpayerName') or '').strip() or None
    mailing = (row.get('TaxpayerAddress1') or '').strip() or None
    situs = (row.get('ParAddress') or '').strip() or None
    values_lines = None
    if parsed and parsed.get('lines'):
        values_lines = [list(l) for l in parsed['lines']]
    return {
        'tax_year': year,
        'fips': FIPS,
        'assessment_no': acct,
        'assessment_key': norm_acct(acct),
        'taxpayer_name': taxpayer,
        'taxpayer_mailing': mailing,
        'situs_address': situs,
        'subdivision_name': (row.get('SubdivisionName') or '').strip() or None,
        'sequence_nos': (row.get('SequenceNos') or '').strip() or None,
        'owner_city': (parsed or {}).get('ownercity'),
        'owner_state': (parsed or {}).get('ownerstate'),
        'owner_zip': (parsed or {}).get('ownerzip'),
        'status': (pdf or {}).get('status'),
        'ward': (pdf or {}).get('ward'),
        'tax_authority': (pdf or {}).get('tax_authority'),
        'legal_description': legal,
        'legal_block': (pdf or {}).get('legal_block'),
        'legal_lot': (pdf or {}).get('legal_lot'),
        'deed_page': (pdf or {}).get('deed_page'),
        'stated_acres': loc.get('stated_acres'),
        'section': loc.get('section'),
        'township': loc.get('township'),
        'range': loc.get('range'),
        'values_lines': Json(values_lines) if values_lines else None,
        'assessed_total': (pdf or {}).get('assessed_total'),
        'homestead_assessed': (pdf or {}).get('homestead_assessed'),
        'taxable_assessed': (pdf or {}).get('taxable_assessed'),
        'homestead_claim': bool((parsed or {}).get('homestead')),
        'millage_lines': Json((pdf or {}).get('millage_lines'))
                         if (pdf or {}).get('millage_lines') else None,
        'taxes_due_total': (pdf or {}).get('taxes_due_total'),
        'taxes_due_homestead': (pdf or {}).get('taxes_due_homestead'),
        'taxes_due_taxable': (pdf or {}).get('taxes_due_taxable'),
        'export_status': export_status if export_status == 'ok' else
                         (note or export_status),
        'source_url': url,
    }


COLUMNS = ['tax_year', 'fips', 'assessment_no', 'assessment_key',
           'taxpayer_name', 'taxpayer_mailing', 'situs_address',
           'subdivision_name', 'sequence_nos', 'owner_city', 'owner_state',
           'owner_zip', 'status', 'ward', 'tax_authority', 'legal_description',
           'legal_block', 'legal_lot', 'deed_page', 'stated_acres', 'section',
           'township', 'range', 'values_lines', 'assessed_total',
           'homestead_assessed', 'taxable_assessed', 'homestead_claim',
           'millage_lines', 'taxes_due_total', 'taxes_due_homestead',
           'taxes_due_taxable', 'export_status', 'source_url']

UPSERT = f"""
insert into taxroll ({', '.join(COLUMNS)})
values %s
on conflict (tax_year, fips, assessment_no) do update set
    assessment_key = excluded.assessment_key,
    taxpayer_name = excluded.taxpayer_name,
    taxpayer_mailing = excluded.taxpayer_mailing,
    situs_address = excluded.situs_address,
    subdivision_name = excluded.subdivision_name,
    sequence_nos = excluded.sequence_nos,
    owner_city = excluded.owner_city,
    owner_state = excluded.owner_state,
    owner_zip = excluded.owner_zip,
    status = excluded.status,
    ward = excluded.ward,
    tax_authority = excluded.tax_authority,
    legal_description = excluded.legal_description,
    legal_block = excluded.legal_block,
    legal_lot = excluded.legal_lot,
    deed_page = excluded.deed_page,
    stated_acres = excluded.stated_acres,
    section = excluded.section,
    township = excluded.township,
    range = excluded.range,
    values_lines = excluded.values_lines,
    assessed_total = excluded.assessed_total,
    homestead_assessed = excluded.homestead_assessed,
    taxable_assessed = excluded.taxable_assessed,
    homestead_claim = excluded.homestead_claim,
    millage_lines = excluded.millage_lines,
    taxes_due_total = excluded.taxes_due_total,
    taxes_due_homestead = excluded.taxes_due_homestead,
    taxes_due_taxable = excluded.taxes_due_taxable,
    export_status = excluded.export_status,
    source_url = excluded.source_url,
    fetched_at = now()
"""

PDF_UPSERT = """
insert into supplement.la_stax_pdf
    (fips, tax_year, assessment_no, geoid, pdf_sha256, parsed, pdf)
values %s
on conflict (fips, tax_year, assessment_no) do update set
    geoid = excluded.geoid, fetched_at = now(),
    pdf_sha256 = excluded.pdf_sha256, parsed = excluded.parsed,
    pdf = excluded.pdf
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--refresh', action='store_true',
                    help='refetch accounts already in the table')
    ap.add_argument('--limit', type=int, default=0,
                    help='stop after this many accounts (0 = all)')
    ap.add_argument('--workers', type=int, default=CONCURRENCY)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')

    conn = psycopg2.connect(host=os.getenv('PGHOST', 'localhost'), user=os.getenv('PGUSER', 'postgres'), dbname=os.getenv('PGDATABASE', 'landstats'))
    conn.autocommit = False
    cur = conn.cursor()
    cur.execute(DDL)
    conn.commit()

    session = requests.Session()
    session.headers['User-Agent'] = _UA

    years = get_json(session, f'{API}/parish/{GEOID}/years?format=json')
    year = max(years.get('TaxRollParishYears') or [0])
    feed = get_json(session, f'{API}/{year}/{GEOID}/taxpayer/_?format=json')
    accounts = merge_roll(feed.get('TaxRoll') or [])
    logger.info('%s roll %d: %d feed rows, %d accounts',
                GEOID, year, len(feed.get('TaxRoll') or []), len(accounts))
    legal_txt = roll_legal_descriptions(session, year)

    if not args.refresh:
        cur.execute("""select assessment_no from taxroll
                       where tax_year = %s and fips = %s""", (year, FIPS))
        done = {r[0] for r in cur.fetchall()}
        accounts = {a: r for a, r in accounts.items() if a not in done}
        logger.info('%d accounts already stored, %d to fetch',
                    len(done), len(accounts))
    todo = sorted(accounts)
    if args.limit:
        todo = todo[:args.limit]
    logger.info('fetching %d export PDFs with %d workers', len(todo), args.workers)

    tls = threading.local()

    def worker(acct):
        if not hasattr(tls, 'session'):
            tls.session = requests.Session()
            tls.session.headers['User-Agent'] = _UA
        url = export_url(FIPS, year, acct)
        body, status = fetch_pdf(tls.session, url)
        pdf = parsed = None
        note = None
        if body is not None:
            try:
                pdf, note = parse_account_pdf(body)
            except Exception as exc:      # one odd PDF must not end the run
                pdf, note = None, f'parse error: {exc}'
                logger.warning('%s: parse error: %s', acct, exc)
            parsed = (pdf or {}).get('_stored_parsed')
        return acct, body, pdf, parsed, status, note

    stats = Counter()
    consecutive = 0
    batch = []
    pdf_batch = []
    started = time.time()

    def flush():
        """Commit the pending batch, reconnecting once if the DB dropped us."""
        nonlocal conn, cur
        try:
            execute_values(cur, UPSERT, batch)
            execute_values(cur, PDF_UPSERT, pdf_batch)
            conn.commit()
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            logger.warning('DB connection lost (%s); reconnecting', exc)
            try:
                conn.close()
            except Exception:
                pass
            conn = psycopg2.connect(host=os.getenv('PGHOST', 'localhost'),
                                    user=os.getenv('PGUSER', 'postgres'),
                                    dbname=os.getenv('PGDATABASE', 'landstats'))
            conn.autocommit = False
            cur = conn.cursor()
            execute_values(cur, UPSERT, batch)
            execute_values(cur, PDF_UPSERT, pdf_batch)
            conn.commit()

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(worker, acct): acct for acct in todo}
        for n, fut in enumerate(as_completed(futures), 1):
            acct, body, pdf, parsed, status, note = fut.result()
            row = build_row(acct, accounts[acct], year, pdf, parsed, status,
                            note, legal_txt)
            batch.append(tuple(row[c] for c in COLUMNS))
            if body is not None:
                pdf_batch.append((FIPS, year, acct, GEOID,
                                  hashlib.sha256(body).hexdigest(),
                                  psycopg2.extras.Json(parsed) if parsed else None,
                                  psycopg2.Binary(body)))
            if status == 'ok' and note is None:
                consecutive = 0
            else:
                consecutive += 1
                stats['failed'] += 1
                logger.warning('%s: %s (%s)', acct, status, note)
            if row['legal_description']:
                stats['with_legal'] += 1
            else:
                stats['no_legal'] += 1
            if len(batch) >= COMMIT_EVERY:
                flush()
                batch, pdf_batch = [], []
            if n % 250 == 0 or n == len(todo):
                rate = n / max(time.time() - started, 1)
                logger.info('%d/%d done (%.1f/s, eta %.0f min, failures %d)',
                            n, len(todo), rate,
                            (len(todo) - n) / max(rate, 1e-9) / 60,
                            stats['failed'])
            if consecutive >= CONSECUTIVE_FAILURE_BUDGET:
                logger.error('consecutive failure budget hit; aborting (resumable)')
                break
    if batch:
        flush()

    cur.execute("""
        select count(*),
               count(legal_description),
               count(*) filter (where export_status <> 'ok'),
               count(distinct section)
        from taxroll where tax_year = %s and fips = %s""",
        (year, FIPS))
    total, with_legal, bad, sections = cur.fetchone()
    logger.info('taxroll %s %d: %d rows, %d with a legal '
                'description, %d without a clean export, %d distinct sections',
                GEOID, year, total, with_legal, bad, sections)
    cur.close()
    conn.close()


if __name__ == '__main__':
    main()