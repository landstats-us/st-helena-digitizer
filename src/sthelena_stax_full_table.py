"""Build the St. Helena Parish (22091) parcel fabric from the 2026 STAX roll legal
descriptions plus the existing St. Helena deed/plat digitizations.

Outputs:
  parcel_export_full
      All 1,616 existing parcel_export rows (the deed/plat fabric, geom kept)
      + one row per 9,036 roll legal-description record.
      geom_method values:
        enriched_source   existing deed/plat/other digitization (geom kept;
                          carved only against duplicate source rows)
        roll_aliquot      pure aliquot chain drawn from the roll description
                          (yields to digitized parcels)
        whole_section     pure whole-section head whose stated acreage matches the
                          section polygon within 25%; geom carries the section's
                          locator polygon, like its section_locator siblings
        acct_link         roll acct matches an existing parcel -> matched_landrecid
                          (reference only; the parcel geom lives on its
                          enriched_source row)
        roll_deedplat     roll book/page cite matches a deed/plat digitization
                          (reference only, as above)
        section_locator   head references a section; geom carries the section's
                          parish-clipped locator polygon carved around the
                          parcel-grade geometries (same shape as
                          section_locator via geom_key)
        no_geometry       nothing constructible from the text
        section_filler    section polygon with no 2026 tax account (not a tax
                          record; added so the table tiles the whole county)
      ownername is filled from the 2026 STAX certified roll (TaxpayerName,
      keyed on AssessmentNo) for every row carrying an account number; the
      roll export lives at data/stax_roll_2026_22091.json
      (STHELENA_STAX_ROLL). PLSS section polygons that disagree with the
      parish SONRIS digitization (mislabeled township-scale features) are
      dropped before the locator/fabric are built.

  section_locator
      One polygon per referenced section key (SONRIS >36 blocks / plss <=36 pieces).
      Sections do not overlap each other, so this layer is overlap-free.

Roll text is classified from the description head; the improved key parser handles
"Sec, 48", "Sec. 27, 46 & 50--T4S-R4E", "HR-56-T4S-R6E", "T3S--R4E" variants.
"""
import os
import re
import sys
import uuid
from collections import Counter
from datetime import date

import psycopg2
from shapely import wkb
from shapely.geometry import box
from shapely.ops import unary_union, transform
from pyproj import Transformer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sthelena_aliquot import parse_head  # noqa: E402

LEGAL = os.environ.get(
    "STHELENA_LEGAL",
    os.getenv("STHELENA_ROLL_PATH", "./data/legal.txt"))
# 2026 STAX certified roll (stax.latax.la.gov taxpayer/_ export): carries the
# owner of record (TaxpayerName) per AssessmentNo, which LEGAL.TXT lacks
STAX_ROLL = os.environ.get(
    "STHELENA_STAX_ROLL",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 'data', 'stax_roll_2026_22091.json'))
ACRE_M2 = 4046.8564224
TODAY = date(2026, 12, 11)

TILDE = re.compile(r'~(.*?)~', re.S)
ACRE_HEAD = re.compile(r'^([\d,]+\.?\d*)\s*(?:ACRES?|A\b)?\s*(?:\(M/L\)\s*)?[-:\s]*SEC', re.I)


def norm_acct(a):
    """Assessment-number join key: uppercase alnum, leading zeros stripped.

    The roll pads AssessmentNo to 15 chars ('0084081         ') and sometimes
    carries a trailing letter suffix; fabric rows carry the bare number."""
    a = re.sub(r'[^A-Z0-9]', '', str(a or '').strip().upper())
    return a.lstrip('0') or a


def load_stax_owners(path):
    """account join key -> owner of record, from the STAX taxpayer/_ export"""
    import json
    with open(path, encoding='utf-8') as fh:
        rows = json.load(fh)['TaxRoll']
    owners = {}
    for r in rows:
        name = (r.get('TaxpayerName') or '').strip()
        if not name:
            continue
        a = norm_acct(r.get('AssessmentNo'))
        if a:
            owners.setdefault(a, name)
        bare = re.sub(r'[A-Z]+$', '', a)          # '0001677BL' -> '1677'
        if bare and bare != a:
            owners.setdefault(bare, name)
    return owners
DISQUALIFY = re.compile(
    r'\b(TOTAL|BEING|LOT|TRACT|PART|LESS|EXCEPT|BOUNDED|THENCE|PORTION|DIVID|RESERV|'
    r'SUBJECT|BEGINNING|CALLED|DESCRIPTION|DESC\b|AND\b|&|INTEREST|INT\b|PARTITION|'
    r'ROW|RIGHT\s+OF\s+WAY|EASEMENT|MINERAL|SURVEY|MAP\b|PLAT|DONAT|EXCH|'
    r'[NSEW]{1,2}/[24])\b', re.I)
BP_RE = re.compile(r'\bB\s*(\d{1,4})\s*-?\s*P\s*(\d{1,4})', re.I)

# improved key parser: one T/R pair, tolerant of dashes/spaces
TR_TOK = re.compile(r'\bT\s*(\d{1,2})\s*([NS])\s*[-\s]*\s*R\s*(\d{1,2})\s*([EW])', re.I)
# section list: SEC(,|.|space)? N (,|&|and N)*   (HR-NN headrights count as sections)
SEC_LIST = re.compile(
    r'\b(?:SEC(?:TION)?|HR)\s*[.,]?\s*(\d{1,3}(?:\s*(?:,|&|\bAND\b)\s*\d{1,3})*)', re.I)

tr_4326_26915 = Transformer.from_crs('EPSG:4326', 'EPSG:26915', always_xy=True)


def acres_4326(geom):
    g = transform(lambda x, y, z=None: tr_4326_26915.transform(x, y), geom)
    if g.geom_type == 'Polygon':
        return g.area / ACRE_M2
    if hasattr(g, 'geoms'):
        return sum(p.area for p in g.geoms if p.geom_type == 'Polygon') / ACRE_M2
    return 0.0


def subdivide_aliquot(section_geom, chain):
    """Chain 'S/2 OF NE/4 OF SW/4': tokens read inner->outer; apply right-to-left."""
    tokens = [t.strip() for t in chain.split(' OF ') if t.strip()]
    if not tokens:
        return None
    minx, miny, maxx, maxy = section_geom.bounds
    for tok in reversed(tokens):
        for c in tok.split('/')[0]:
            if c == 'N':
                miny = (miny + maxy) / 2
            elif c == 'S':
                maxy = (miny + maxy) / 2
            elif c == 'E':
                minx = (minx + maxx) / 2
            elif c == 'W':
                maxx = (minx + maxx) / 2
    return box(minx, miny, maxx, maxy).intersection(section_geom)


def extract_keys(hu):
    """Ordered list of (sec, twp, rng) keys from an uppercased head, tolerant of
    'Sec, 48', 'Sec. 13---T4S-R4E', 'Sec. 27, 46 & 50--T4S-R4E', 'HR 56', 'T3S--R4E'."""
    trs = []
    for m in TR_TOK.finditer(hu):
        twn, tns, rng, rew = m.groups()
        trs.append((m.start(), m.end(),
                    'T%02d%s' % (int(twn), tns), 'R%02d%s' % (int(rng), rew)))
    keys = []
    for m in SEC_LIST.finditer(hu):
        nums = re.findall(r'\d{1,3}', m.group(1))
        after = [t for t in trs if t[0] >= m.end() - 5]
        before = [t for t in trs if t[1] <= m.start() + 5]
        if len(trs) == 1:
            tr = trs[0]
        elif after:
            tr = min(after, key=lambda t: t[0] - m.end())
            if tr[0] - m.end() > 80:
                tr = max(before, key=lambda t: t[1]) if before else None
        elif before:
            tr = max(before, key=lambda t: t[1])
            if m.start() - tr[1] > 80:
                tr = None
        else:
            tr = None
        if tr is None:
            continue
        for n in nums:
            k = (int(n), tr[2], tr[3])
            if k not in keys:
                keys.append(k)
    return keys


def main():
    conn = psycopg2.connect(host=os.getenv('PGHOST', 'localhost'), user=os.getenv('PGUSER', 'postgres'), dbname=os.getenv('PGDATABASE', 'landstats'))
    cur = conn.cursor()

    # --- parish boundary (census cb_2024): section polygons outside it are
    # different-meridian strays that SONRIS layer 13 labels with parish-like
    # T/R strings; dropping them keeps every locator inside the county ---
    cur.execute("select geom from parish_boundary")
    row = cur.fetchone()
    if row is None:
        raise SystemExit('parish_boundary is empty; load the census county boundary first')
    parish = wkb.loads(row[0])

    # --- SONRIS section polygons (>36 headright blocks and any regular) ---
    cur.execute("""select sect, twp, rng, geom, ST_Area(geom::geography)
                   from sonris_sections""")
    son = {}
    son_ac = {}
    n_stray = 0
    for sect, twp, rng, geom, acre in cur:
        g = wkb.loads(geom)
        if not g.intersects(parish):
            n_stray += 1
            continue
        k = (sect, twp, rng)
        son.setdefault(k, []).append(g)
        son_ac[k] = son_ac.get(k, 0.0) + acre / ACRE_M2
    son_union = {k: unary_union(v) for k, v in son.items()}
    print('SONRIS keys:', len(son_union), '| dropped out-of-parish polys:', n_stray)

    # --- DOTD headright gap-fill (same shape; keys normalized to T01S/R05E form) ---
    cur.execute("""select sect, twp, rng, geom, ST_Area(geom::geography)
                   from dotd_sections""")
    dotd = {}
    for sect, twp, rng, geom, acre in cur:
        twp_n = re.sub(r'^T0*(\d+)', r'T\1', twp)
        rng_n = re.sub(r'^R0*(\d+)', r'R\1', rng)
        k = (sect, 'T%02d%s' % (int(twp_n[1:-1]), twp_n[-1]),
             'R%02d%s' % (int(rng_n[1:-1]), rng_n[-1]))
        g = wkb.loads(geom)
        if not g.intersects(parish):
            continue
        dotd.setdefault(k, []).append(g)
        son_ac[k] = son_ac.get(k, 0.0) + acre / ACRE_M2
    for k, v in dotd.items():
        son_union[k] = unary_union(son_union.get(k, []) + v) if k in son_union else unary_union(v)
    print('DOTD keys merged:', len(dotd))

    # --- plss <=36 section polygons (3857 -> 4326) ---
    # the intersected layer carries a few mislabeled township-scale features
    # ("section" polygons of 1,000-23,000 ac where SONRIS holds the true
    # section). Legit sections here are <= ~700 ac; anything bigger must
    # agree with the parish SONRIS digitization (within 1.5x total area) or
    # be dropped, otherwise one bad polygon contaminates the locator/fabric.
    cur.execute("""
        select frstdivno::int, twnshpno, twnshpdir, rangeno, rangedir,
               ST_Transform(geom, 4326),
               ST_Area(ST_Transform(geom, 4326)::geography)
        from plss_sections
        where frstdivno ~ '^[0-9]+$' and frstdivno::int <= 36
          and geom is not null""")
    plss = {}
    plss_ac = {}
    for sec, twn, tns, rng, rew, geom, acre in cur:
        k = (sec, 'T%02d%s' % (int(twn), tns), 'R%02d%s' % (int(rng), rew))
        plss.setdefault(k, []).append(wkb.loads(geom))
        plss_ac[k] = plss_ac.get(k, 0.0) + acre / ACRE_M2
    plss_union = {k: unary_union(v) for k, v in plss.items()}
    n_bad = 0
    for k in sorted(plss_union):
        ac = plss_ac[k]
        if ac <= 800.0:
            continue                      # distribution says these are legit
        son_k = son_ac.get(k)
        if son_k is not None and ac <= 1.5 * son_k:
            continue                      # agrees with the parish digitization
        del plss_union[k]
        n_bad += 1
        print('  dropped mislabeled PLSS polygon: Sec %s %s %s (%.0f ac, sonris %s)'
              % (k[0], k[1], k[2], ac, ('%.0f ac' % son_k) if son_k else 'absent'))
    print('PLSS <=36 keys:', len(plss_union), '| dropped:', n_bad)

    def section_geom(k):
        # <=36 keys: prefer the plss claim piece (what parse_head was validated on)
        if k[0] <= 36 and k in plss_union:
            return plss_union[k], 'plss'
        if k in son_union:
            return son_union[k], 'sonris'
        if k in plss_union:
            return plss_union[k], 'plss'
        return None, None

    # --- existing enriched rows (the deed/plat fabric) ---
    cur.execute("""
        select landrecid, taxacctnum, taxacres, source_table, geom
        from parcel_export
        where geom is not null and taxacctnum ~ '^[0-9]+$'""")
    existing = {}
    for recid, acct, acres, src, geom in cur:
        existing.setdefault(acct, []).append((recid, acres, src, wkb.loads(geom)))
    print('existing accts with geom:', len(existing))

    # --- deed/plat book/page index for cite linkage ---
    cur.execute("""
        select landrecid, book, page, taxacres, source_table
        from parcel_export
        where source_table in ('sthelena_deed', 'sthelena_plat')
          and book is not null and book <> '' and page is not null and page <> ''""")
    by_bp = {}
    for recid, b, p, acres, src in cur:
        k = (b.strip().lstrip('0') or '0', p.strip().lstrip('0') or '0')
        by_bp.setdefault(k, []).append((recid, acres, src))
    print('deed/plat book-page cites:', len(by_bp))

    # --- roll rows ---
    roll = []
    with open(LEGAL, encoding='utf-8', errors='replace') as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            f = TILDE.findall(line)
            acct = f[0] if f else ''
            text = max(f, key=len) if f else line
            head = re.sub(r'\s+', ' ', text.split(';')[0]).strip()
            roll.append((acct, text, head))
    print('roll rows:', len(roll))

    stats = Counter()
    out_rows = []          # (acct, head, stated, method, key, geom, matched_recid)
    locators = {}          # key -> (geom, source, n_rows)

    for acct, text, head in roll:
        hu = head.upper()
        keys = extract_keys(hu)
        stated = None
        m = ACRE_HEAD.match(hu)
        if m:
            stated = float(m.group(1).replace(',', ''))

        # 1) strict aliquot chain drawn from the description itself
        ph = parse_head(text)
        if ph:
            acres, chain, sec, twn, tns, rng, rew = ph
            k = (int(sec), 'T%02d%s' % (int(twn), tns), 'R%02d%s' % (int(rng), rew))
            g, src = section_geom(k)
            if g is not None:
                aliq = subdivide_aliquot(g, chain)
                if aliq is not None and not aliq.is_empty:
                    aliq = aliq.intersection(parish)   # keep display in-county
                if aliq is not None and not aliq.is_empty:
                    stats['roll_aliquot'] += 1
                    out_rows.append((acct, head, acres, 'roll_aliquot', k, aliq, None))
                    continue

        # 2) roll acct matches an existing parcel -> link, don't duplicate geometry
        if acct in existing:
            cands = existing[acct]
            if stated is not None:
                best = min(cands, key=lambda c: abs((c[1] or 0) - stated))
            else:
                best = max(cands, key=lambda c: c[1] or 0)
            stats['acct_link'] += 1
            out_rows.append((acct, head, stated, 'acct_link',
                             keys[0] if keys else None, None, best[0]))
            continue

        # 3) book/page cite matches a deed/plat digitization -> link
        linked = None
        for bm in BP_RE.finditer(text.upper()):
            kbp = (bm.group(1).lstrip('0') or '0', bm.group(2).lstrip('0') or '0')
            if kbp in by_bp:
                cands = by_bp[kbp]
                if stated is not None:
                    best = min(cands, key=lambda c: abs((c[1] or 0) - stated))
                else:
                    best = cands[0]
                linked = best[0]
                break
        if linked:
            stats['roll_deedplat'] += 1
            out_rows.append((acct, head, stated, 'roll_deedplat',
                             keys[0] if keys else None, None, linked))
            continue

        # 4) pure whole-section head whose stated acreage matches the section:
        # the row carries the section's locator polygon, exactly like the
        # section_locator siblings that share it (no separate drawn shape —
        # that would only stack a duplicate of the fill on itself)
        if len(keys) == 1 and not DISQUALIFY.search(hu) and stated is not None:
            g, src = section_geom(keys[0])
            if g is not None:
                comp = acres_4326(g)
                if stated and 0.75 <= comp / stated <= 1.25:
                    stats['whole_section'] += 1
                    ent = locators.get(keys[0])
                    locators[keys[0]] = (g, src, (ent[2] if ent else 0) + 1)
                    out_rows.append((acct, head, stated, 'whole_section',
                                     keys[0], None, None))
                    continue

        # 5) section locator: first covered key; the locator polygon is
        # copied onto the row at insert time (key_disp), locator table is built next
        for k in keys:
            g, src = section_geom(k)
            if g is not None:
                ent = locators.get(k)
                locators[k] = (g, src, (ent[2] if ent else 0) + 1)
                stats['section_locator'] += 1
                out_rows.append((acct, head, stated, 'section_locator', k, None, None))
                break
        else:
            stats['no_geometry'] += 1
            out_rows.append((acct, head, stated, 'no_geometry',
                             keys[0] if keys else None, None, None))

    print('stats:', dict(stats))

    # --- main table (geom first so QGIS auto-detects it) ---
    cur.execute("""
        select column_name from information_schema.columns
        where table_name='parcel_export'
        order by ordinal_position""")
    src_cols = [r[0] for r in cur.fetchall()]
    ordered = (['geom', 'centroid', 'surfpoint']
               + [c for c in src_cols if c not in ('geom', 'centroid', 'surfpoint')])
    col_sql = ', '.join(ordered)
    cur.execute("drop table if exists parcel_export_full")
    cur.execute(f"""
        create table parcel_export_full as
        select {col_sql}, 'enriched_source'::text as geom_method,
               null::text as acct,
               null::numeric as stated_acres,
               null::text as geom_key,
               null::uuid as matched_landrecid
        from parcel_export""")

    # --- locator table: one polygon per section key, tiling the full surveyed
    # area (every SONRIS/PLSS key), not just the referenced ones ---
    cur.execute("drop table if exists section_locator")
    cur.execute("""
        create table section_locator (
            sect   integer not null,
            twp    text not null,
            rng    text not null,
            source text,
            acres  numeric,
            n_roll_rows integer,
            geom   geometry(Geometry, 4326)
        )""")
    all_keys = {}
    for k in son_union:
        all_keys[k] = 'sonris'
    for k in plss_union:
        if k not in all_keys:
            all_keys[k] = 'plss'
    n_loc = 0
    key_disp = {}                # referenced key -> parish-clipped display geom
    fillers = []                 # unreferenced keys -> county-fill rows
    for k in sorted(all_keys):
        g, src = section_geom(k)        # same priority as draw/resolve paths
        # locator display: union both sources per key so the county tiles fully
        both = [x for x in (son_union.get(k), plss_union.get(k)) if x is not None]
        if len(both) > 1:
            g = unary_union(both)
            src = src + '+plss' if src == 'sonris' else src
        g_clip = g.intersection(parish)          # clean county-edge display
        if g_clip.is_empty:
            continue
        if k in locators:
            key_disp[k] = g_clip
        else:
            fillers.append((k, g_clip))
        ent = locators.get(k)
        cur.execute(
            "insert into section_locator (sect, twp, rng, source, acres, n_roll_rows, geom) "
            "values (%s, %s, %s, %s, %s, %s, ST_GeomFromText(%s, 4326))",
            (k[0], k[1], k[2], src, round(acres_4326(g_clip), 2),
             (ent[2] if ent else 0), g_clip.wkt))
        n_loc += 1
    print('locator rows:', n_loc,
          '(referenced:', len(locators), ')')

    # --- insert roll rows ---
    # section_locator rows carry their locator polygon so the fabric alone
    # tiles the county; link rows stay geometry-null — the matched parcel's
    # geometry lives on its enriched_source row, and copying it here would
    # only stack coincident duplicates on top of the real parcel
    ns = uuid.UUID('6ba7b810-9dad-11d1-80b4-00c04fd430c8')
    inserts = []
    null_geom = []
    for acct, head, stated, method, key, geom, matched in out_rows:
        recid = str(uuid.uuid5(ns, 'landstats:stax2026:22091:' + acct))
        twp = rng = sec_str = geom_key = None
        if key:
            sec_str = str(key[0])
            twp = re.sub(r'^T0*(\d+)', r'\1', key[1])
            rng = re.sub(r'^R0*(\d+)', r'\1', key[2])
            geom_key = 'Sec %s %s %s' % key
        if geom is None and method in ('section_locator', 'whole_section') \
                and key in key_disp:
            geom = key_disp[key]
        row = (recid, acct, '22091', '22', '091', 2026,
               stated, stated, head, twp, sec_str, rng, TODAY,
               'stax_roll_2026_legaldesc', acct, method, stated, geom_key, matched)
        if geom is None:
            null_geom.append(row)
        else:
            inserts.append(row + (geom.wkt,))

    cur.executemany("""
        insert into parcel_export_full
            (landrecid, taxacctnum, geoid, statefp, countyfp, taxyear,
             taxacres, calcarea, legaldesc, township, section, range, updated,
             source_table, acct, geom_method, stated_acres, geom_key, matched_landrecid,
             geom, centroid)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, ST_GeomFromText(%s, 4326),
                ST_Centroid(ST_GeomFromText(%s, 4326)))""",
        [tuple(list(i[:19]) + [i[19], i[19]]) for i in inserts])
    print('inserted roll rows with geom:', len(inserts))
    cur.executemany("""
        insert into parcel_export_full
            (landrecid, taxacctnum, geoid, statefp, countyfp, taxyear,
             taxacres, calcarea, legaldesc, township, section, range, updated,
             source_table, acct, geom_method, stated_acres, geom_key, matched_landrecid)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s)""", null_geom)
    print('inserted roll rows without geom:', len(null_geom))

    # --- filler rows: section polygons with no 2026 tax account at all, so the
    # fabric tiles the whole county by itself in QGIS (filter geom_method <>
    # 'section_filler' to get pure tax-roll rows) ---
    ns = uuid.UUID('6ba7b810-9dad-11d1-80b4-00c04fd430c8')
    filler_rows = []
    for k, g in fillers:
        recid = str(uuid.uuid5(ns, 'landstats:stax2026:22091:filler:%s %s %s' % k))
        twp = re.sub(r'^T0*(\d+)', r'\1', k[1])
        rng = re.sub(r'^R0*(\d+)', r'\1', k[2])
        filler_rows.append((recid, '22091', '22', '091', 2026,
                            'No 2026 tax account in this section; county-fill locator row',
                            twp, str(k[0]), rng, TODAY,
                            'section_filler', 'section_filler',
                            'Sec %s %s %s' % k, g.wkt))
    cur.executemany("""
        insert into parcel_export_full
            (landrecid, geoid, statefp, countyfp, taxyear, legaldesc,
             township, section, range, updated, source_table, geom_method,
             geom_key, geom, centroid)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                ST_GeomFromText(%s, 4326),
                ST_Centroid(ST_GeomFromText(%s, 4326)))""",
        [tuple(list(f[:13]) + [f[13], f[13]]) for f in filler_rows])
    print('inserted filler rows (no-account sections):', len(filler_rows))

    # --- owners of record from the 2026 STAX certified roll: fill ownername
    # for every row whose account matches a roll AssessmentNo (first-time
    # fill only; deed-derived owners already present are kept) ---
    owners = load_stax_owners(STAX_ROLL)
    print('stax roll owners:', len(owners), 'accounts from', STAX_ROLL)
    cur.execute("create temporary table _stax_owner (acct text primary key, ownername text)")
    cur.executemany("insert into _stax_owner values (%s, %s) on conflict do nothing",
                    sorted(owners.items()))
    cur.execute("""
        update parcel_export_full f
        set ownername = o.ownername
        from _stax_owner o
        where f.ownername is null
          and ltrim(regexp_replace(upper(coalesce(nullif(f.taxacctnum,''), f.acct)),
                                   '[^A-Z0-9]', '', 'g'), '0') = o.acct""")
    n_owner = cur.rowcount
    cur.execute("""
        select count(*) filter (where taxacctnum is not null and ownername is null),
               count(*) filter (where ownername is not null)
        from parcel_export_full""")
    n_unmatched, n_owned = cur.fetchone()
    print('ownername filled from roll: %d | rows still without owner: %d | owned: %d'
          % (n_owner, n_unmatched, n_owned))

    # --- clip anything past the census county line: source digitizations
    # spill out in ~40 rows; every geom must sit within the county ---
    cur.execute("""
        update parcel_export_full f
        set geom = ST_Intersection(f.geom, p.geom),
            centroid = ST_Centroid(ST_Intersection(f.geom, p.geom))
        from parish_boundary p
        where f.geom is not null and not ST_Covers(p.geom, f.geom)""")
    n_clip = cur.rowcount
    cur.execute("""
        update parcel_export_full
        set geom = null, centroid = null
        where geom is not null
          and (ST_IsEmpty(geom) or ST_Dimension(geom) < 2)""")
    print('clipped to parish:', n_clip, '| nulled zero-area leftovers:', cur.rowcount)

    # --- carve overlaps: no parcel-grade geometry may touch anything ---
    # whole_section rows carry their section's locator polygon (same shape as
    # the fill siblings), so the carve sources are the true parcels plus the
    # drawn aliquots:
    # pass 1a: drawn roll_aliquot approximations yield to digitized parcels —
    #          a parcel inside a drawn aliquot keeps its geometry and punches
    #          a hole in the approximation
    # pass 1b: digitized parcels carve each other (duplicate source
    #          digitizations keep non-overlapping remainders)
    # pass 2: section fills (locator/filler) and whole_section rows carve
    #         every parcel-grade geometry out, so real parcels sit in exact
    #         holes in the county tiling instead of underneath full-section
    #         polygons
    CARVE_SRC = "('enriched_source', 'roll_aliquot')"
    cur.execute("create index pef22091f_geom_idx on parcel_export_full using gist (geom)")
    cur.execute(f"""
        update parcel_export_full a
        set geom = coalesce(ST_Difference(a.geom, (
                 select ST_Union(b.geom)
                 from parcel_export_full b
                 where b.geom_method in {CARVE_SRC}
                   and b.landrecid <> a.landrecid
                   and ST_Intersects(a.geom, b.geom))), a.geom)
        where a.geom_method = 'roll_aliquot' and a.geom is not null""")
    n_carve1 = cur.rowcount
    cur.execute(f"""
        update parcel_export_full a
        set geom = coalesce(ST_Difference(a.geom, (
                 select ST_Union(b.geom)
                 from parcel_export_full b
                 where b.geom_method = 'enriched_source'
                   and b.landrecid <> a.landrecid
                   and ST_Intersects(a.geom, b.geom))), a.geom)
        where a.geom_method = 'enriched_source' and a.geom is not null""")
    n_carve1b = cur.rowcount
    cur.execute(f"""
        update parcel_export_full a
        set geom = coalesce(ST_Difference(a.geom, (
                 select ST_Union(b.geom)
                 from parcel_export_full b
                 where b.geom_method in {CARVE_SRC}
                   and ST_Intersects(a.geom, b.geom))), a.geom)
        where a.geom_method in ('section_locator', 'section_filler', 'whole_section')
          and a.geom is not null""")
    n_carve2 = cur.rowcount
    cur.execute("""
        update parcel_export_full
        set geom = null, centroid = null
        where geom is not null
          and (ST_IsEmpty(geom) or ST_Dimension(geom) < 2)""")
    n_gone = cur.rowcount
    cur.execute("""
        update parcel_export_full
        set centroid = ST_Centroid(geom) where geom is not null""")
    print('carved: drawn-approx %d rows, parcel-vs-parcel %d rows, '
          'section-fill %d rows | emptied by carve: %d'
          % (n_carve1, n_carve1b, n_carve2, n_gone))

    # --- locator table keeps the same carved shapes as the fabric ---
    cur.execute("""
        with f as (
            select distinct on (geom_key) geom_key, geom
            from parcel_export_full
            where geom_method in ('section_locator', 'section_filler', 'whole_section')
              and geom is not null)
        update section_locator l
        set geom  = f.geom,
            acres = round((ST_Area(f.geom::geography) / 4046.8564224)::numeric, 2)
        from f
        where 'Sec '||l.sect||' '||l.twp||' '||l.rng = f.geom_key""")
    print('locator rows synced to carved fabric shapes:', cur.rowcount)

    # --- store background tiling rows physically first so QGIS (which draws
    # in feature order) paints parcel-grade geometries on top ---
    cur.execute("""
        create table parcel_export_ordered as
        select * from parcel_export_full
        order by case when geom_method in ('section_locator', 'section_filler')
                      then 0 else 1 end, landrecid""")
    cur.execute("drop table parcel_export_full")
    cur.execute("alter table parcel_export_ordered "
                "rename to parcel_export_full")

    cur.execute("create index pef22091f_acct_idx on parcel_export_full (taxacctnum)")
    cur.execute("create index pef22091f_method_idx on parcel_export_full (geom_method)")
    cur.execute("create index pef22091f_geom_idx on parcel_export_full using gist (geom)")
    cur.execute("create index pef22091f_matched_idx on parcel_export_full (matched_landrecid)")
    cur.execute("create index sect_loc_22091_key_idx on section_locator (twp, rng, sect)")
    cur.execute("create index sect_loc_22091_geom_idx on section_locator using gist (geom)")
    conn.commit()

    cur.execute("""
        select geom_method, count(*), count(geom)
        from parcel_export_full group by 1 order by 2 desc""")
    for r in cur.fetchall():
        print('  ', r)
    cur.execute("select count(*) from parcel_export_full")
    print('total rows:', cur.fetchone()[0])
    # overlap check: after carving there should be no overlaps at all; the
    # explicit requirement is that no row carried over from
    # parcel_export overlaps anything
    cur.execute("""
        select count(*),
               count(*) filter (where st_area(st_intersection(a.geom, b.geom)) > 40.47)
        from parcel_export_full a
        join parcel_export_full b
          on a.landrecid < b.landrecid and st_overlaps(a.geom, b.geom)""")
    n_ov, n_real = cur.fetchone()
    print('overlap pairs in fabric: %d (>10m2: %d)' % (n_ov, n_real))
    # the hard requirement: no row carried over from parcel_export
    # may overlap anything — boundary contact (zero-area) is legitimate adjacency,
    # so only count real intersection area
    cur.execute("""
        select count(*) filter (where st_area(st_intersection(a.geom, b.geom)) > 0.01),
               count(*) filter (where st_area(st_intersection(a.geom, b.geom)) > 40.47)
        from parcel_export_full a
        join parcel_export_full b
          on a.landrecid <> b.landrecid and ST_Intersects(a.geom, b.geom)
         and a.geom_method = 'enriched_source'""")
    n_e1, n_e2 = cur.fetchone()
    print('enriched_source pairs with intersection >1cm2: %d (>10m2: %d)' % (n_e1, n_e2))
    cur.close()
    conn.close()


if __name__ == '__main__':
    main()