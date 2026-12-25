"""St. Helena Parish, LA (22091) digitization, COGO surveying, SONRIS section anchoring,
and atomic queue/table writer for parallel subagents.
"""
import argparse
import datetime
import json
import math
import os
import pickle
import re
import sys
from collections import defaultdict

import psycopg2
import psycopg2.extras
from pyproj import Transformer
from shapely import wkb
from shapely.affinity import rotate, translate
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.ops import nearest_points, snap, transform, unary_union
from shapely.strtree import STRtree
from shapely.validation import make_valid

ALLOWED_SOURCE_TABLES = {
    'plats',
    'partitions',
    'deeds',
    'corrections',
    'right_of_way_pdf',
    'deed_pdf',
    'padus',
    'sonris_state_land',
    'stax_roll_2026',
}
TABLE_PREFIX = {
    'plats': 'PLAT',
    'partitions': 'PART',
    'deeds': 'CSALE',
    'corrections': 'CORR',
    'right_of_way_pdf': 'ROW',
    'deed_pdf': 'DEED',
    'padus': 'PADUS',
    'sonris_state_land': 'STATE',
    'stax_roll_2026': 'STAX',
}

SQFT_PER_ACRE = 43560.0
FT_PER_CHAIN = 66.0
FT_PER_ROD = 16.5
FT_PER_ARPENT = 191.835

_TO_3452 = Transformer.from_crs('EPSG:4326', 'EPSG:3452', always_xy=True).transform
_TO_4326 = Transformer.from_crs('EPSG:3452', 'EPSG:4326', always_xy=True).transform

STAX_ROLL_DEFAULT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    'data', 'stax_roll_2026_22091.json',
)
_HOST_PAGE_DIR = os.environ.get('STHELENA_HOST_PAGE_DIR', '')
_LOCAL_PAGE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    'data', 'pages',
)
DEFAULT_PAGE_DIR = os.environ.get('STHELENA_PAGE_DIR') or (
    _HOST_PAGE_DIR if os.path.isdir(_HOST_PAGE_DIR) else _LOCAL_PAGE_DIR
)


def get_conn():
    return psycopg2.connect(host=os.getenv('PGHOST', 'localhost'), user=os.getenv('PGUSER', 'postgres'), dbname=os.getenv('PGDATABASE', 'landstats'))


def to_3452(geom_4326):
    return transform(_TO_3452, geom_4326)


def to_4326(geom_3452):
    return transform(_TO_4326, geom_3452)


def clean_multipolygon(g, min_area_sqft=4.0):
    """Return a valid MultiPolygon (or empty Polygon) keeping parts >= min_area_sqft."""
    if g is None or g.is_empty:
        return Polygon()
    if not g.is_valid:
        g = make_valid(g)
    polys = []

    def _collect(obj):
        if obj is None or obj.is_empty:
            return
        if obj.geom_type == 'Polygon':
            if obj.area >= min_area_sqft:
                polys.append(obj)
        elif obj.geom_type in ('MultiPolygon', 'GeometryCollection'):
            for sub in obj.geoms:
                _collect(sub)

    _collect(g)
    if not polys:
        return Polygon()
    u = unary_union(polys).buffer(0)
    if u.is_empty:
        return Polygon()
    if u.geom_type == 'Polygon':
        return MultiPolygon([u])
    if u.geom_type == 'MultiPolygon':
        kept = [p for p in u.geoms if p.area >= min_area_sqft]
        return MultiPolygon(kept) if kept else Polygon()
    return clean_multipolygon(u, min_area_sqft=min_area_sqft)


def collapse_spurious_multipolygon_3452(g, allow_multipart=False):
    """Keep only the primary polygon part unless allow_multipart is True (e.g. PADUS/state land)
    or a secondary part is a genuine substantial portion of the parcel (not a thin sliver).
    Prevents difference()/carve operations from leaving detached border slices and sliver triangles
    without ever silently discarding a substantial part (which previously halved valid parcels).
    """
    if g is None or g.is_empty:
        return Polygon()
    if g.geom_type == 'Polygon':
        return MultiPolygon([g])
    if g.geom_type != 'MultiPolygon' or len(g.geoms) <= 1:
        return g
    parts = sorted(g.geoms, key=lambda p: p.area, reverse=True)
    if allow_multipart:
        kept = [p for p in parts if p.area >= 400.0]
        return MultiPolygon(kept) if kept else MultiPolygon([parts[0]])
    primary = parts[0]
    total_area = sum(p.area for p in parts)
    kept = [primary]
    for p in parts[1:]:
        iso_q = (4.0 * math.pi * p.area) / max(p.length ** 2, 1e-6)
        # Drop only tiny detached bits or low-compactness slivers that are also a small share
        # of the parcel. Keep any substantial secondary part so carve operations cannot halve a
        # valid parcel (e.g. a 5 ac lot cut into two 2.5 ac pieces must not lose one half).
        if p.area < 400.0:
            continue
        if p.area < max(0.08 * total_area, 1.0 * SQFT_PER_ACRE) and p.area < 0.25 * primary.area and iso_q < 0.35:
            continue
        kept.append(p)
    return MultiPolygon(kept)


def _effective_record_date(recorded_date, source_table):
    if recorded_date:
        if isinstance(recorded_date, str):
            try:
                return datetime.date.fromisoformat(recorded_date[:10])
            except ValueError:
                pass
        return recorded_date
    if source_table in ('padus', 'sonris_state_land'):
        return datetime.date(2024, 1, 1)
    return datetime.date(1900, 1, 1)


def _is_subset_or_partition_overlap(fn, fo, old_area, new_area):
    """True when a newer parcel is geometrically a child/subdivision/partition of an older one.

    fn = overlap / newer-parcel area; fo = overlap / older-parcel area. The first clause catches
    contained lots; the remaining clauses catch small partitions/corner lots whose older parent
    geometry is slightly misaligned so the child extends partially outside the parent boundary.
    """
    return (
        (fn >= 0.65 and new_area <= 1.05 * old_area)
        or (fn >= 0.25 and old_area >= 1.5 * new_area)
        or (fn >= 0.15 and old_area >= 3.0 * new_area)
        or (fo >= 0.65 and new_area >= 0.75 * old_area)
        # A newer parcel that covers at least half of an older parcel is replacing/partitioning it
        # even if it also spans adjacent older lots (e.g. a later survey tract over older lots).
        or (fo >= 0.50 and fn >= 0.05)
    )


def _should_supersede_old(fo, fn, old_area, new_area):
    """True when a newer parcel replaces/supersedes most of an older parcel rather than merely
    carving a child out of it."""
    return (
        (fo >= 0.75 and new_area >= 0.85 * old_area)
        or (fo >= 0.65 and new_area >= 1.25 * old_area)
    )


def reconcile_active_overlaps(cur, dry_run=False, backup_path=None, lock_table=True, log=print):
    """Chronologically reconcile active parcel overlaps by carving older parent parcels by newer
    subsets/subdivisions/partitions and superseding older parcels that are substantially replaced.

    Unlike a full grid_fit run this pass does NOT regularize/snap geometries; it only subtracts
    newer active parcel geometries from older active parcels. PAD-US/state background parcels are
    neither carved nor used as carvers. The newest parcel wins; same-date ties put the smaller
    parcel first so a contained lot wins over its larger same-plat parent.
    """
    if not dry_run and lock_table:
        cur.execute("LOCK TABLE parcels IN SHARE ROW EXCLUSIVE MODE")

    cur.execute("""
        SELECT parcel_uid, source_table, recorded_date, stated_acres, geom_acres,
               grid_snapped, build_notes, updated_at, superseded_by,
               ST_AsBinary(ST_Transform(geom, 3452))
        FROM parcels
        WHERE NOT is_superseded
    """)
    rows = {}
    for (uid, stbl, rd, sac, gac, snapped, notes, ua, sup_by, wkb_bytes) in cur.fetchall():
        if wkb_bytes is None:
            continue
        g = wkb.loads(bytes(wkb_bytes))
        if g.is_empty:
            continue
        rows[uid] = {
            'uid': uid,
            'stbl': stbl,
            'rd': rd,
            'sac': sac,
            'gac': gac,
            'snapped': snapped,
            'notes': notes or '',
            'ua': ua,
            'sup_by': sup_by,
            'g': g,
        }

    if not dry_run:
        if not backup_path:
            raise ValueError('backup_path is required when applying overlap reconciliation')
        backup = []
        for uid, r in rows.items():
            backup.append({
                'parcel_uid': uid,
                'source_table': r['stbl'],
                'recorded_date': r['rd'],
                'stated_acres': r['sac'],
                'geom_acres': r['gac'],
                'grid_snapped': r['snapped'],
                'build_notes': r['notes'],
                'updated_at': r['ua'],
                'superseded_by': r['sup_by'],
                'is_superseded': False,
                'geom_3452_wkb': r['g'].wkb,
            })
        with open(backup_path, 'wb') as fh:
            pickle.dump(backup, fh)
        if log:
            log(f'wrote backup of {len(backup)} active parcels to {backup_path}')

    background = {
        uid for uid, r in rows.items()
        if r['stbl'] in ('padus', 'sonris_state_land')
    }
    nonbg = [uid for uid in rows if uid not in background]
    nonbg.sort(key=lambda u: (
        -_effective_record_date(rows[u]['rd'], rows[u]['stbl']).toordinal(),
        rows[u]['g'].area,
        u,
    ))

    tree = STRtree([rows[u]['g'] for u in nonbg]) if nonbg else None
    kept = {}           # uid -> {'g': geom, 'orig_area': area, 'carved_by': [uids]}
    superseded = {}     # old uid -> newer uid
    changed = {}        # old uid -> summary dict

    for u in nonbg:
        p = rows[u]
        g0 = p['g']
        orig_area = g0.area
        newer = []
        if tree is not None:
            for idx in tree.query(g0):
                v = nonbg[int(idx)]
                if v == u or v not in kept:
                    continue
                ng = kept[v]['g']
                if not g0.intersects(ng):
                    continue
                ix = g0.intersection(ng)
                if ix.area <= 25.0:
                    continue
                newer.append((v, ng, ix))

        if not newer:
            kept[u] = {'g': g0, 'orig_area': orig_area, 'carved_by': []}
            continue

        # 1) Supersede old parcel when newer parcel replaces most/all of it.
        superseded_by = None
        sup_ix_area = 0.0
        for v, ng, ix in newer:
            fn = ix.area / max(ng.area, 1.0)
            fo = ix.area / max(orig_area, 1.0)
            if _should_supersede_old(fo, fn, orig_area, ng.area) and ix.area > sup_ix_area:
                superseded_by = v
                sup_ix_area = ix.area
        if superseded_by:
            superseded[u] = superseded_by
            continue

        # 2) Subtract newer child/subdivision/partition parcels from the older parent.
        carve_pairs = []
        for v, ng, ix in newer:
            fn = ix.area / max(ng.area, 1.0)
            fo = ix.area / max(orig_area, 1.0)
            if _is_subset_or_partition_overlap(fn, fo, orig_area, ng.area):
                carve_pairs.append((v, ng, ix))

        if not carve_pairs:
            kept[u] = {'g': g0, 'orig_area': orig_area, 'carved_by': []}
            continue

        carved_by = [v for v, _, _ in carve_pairs]
        carved_set = set(carved_by)
        rem = clean_multipolygon(g0.difference(unary_union([ng for _, ng, _ in carve_pairs])), min_area_sqft=1.0)
        rem = collapse_spurious_multipolygon_3452(rem, allow_multipart=False)

        # If the remainder is tiny, the newer children effectively covered the old parcel.
        if rem.is_empty or rem.area < max(0.05 * orig_area, 0.05 * SQFT_PER_ACRE):
            v_big = max(carve_pairs, key=lambda x: x[2].area)[0]
            superseded[u] = v_big
            continue

        # 3) After carving, if the remainder is mostly covered by another newer parcel, carve it too.
        extra = []
        for v, ng, ix in newer:
            if v in carved_set:
                continue
            if not rem.intersects(ng):
                continue
            ixr = rem.intersection(ng)
            if ixr.area > 25.0 and ixr.area / max(rem.area, 1.0) >= 0.65:
                extra.append((v, ng, ixr))
        if extra:
            for v, _, _ in extra:
                carved_by.append(v)
            rem = clean_multipolygon(rem.difference(unary_union([ng for _, ng, _ in extra])), min_area_sqft=1.0)
            rem = collapse_spurious_multipolygon_3452(rem, allow_multipart=False)
            if rem.is_empty or rem.area < max(0.05 * orig_area, 0.05 * SQFT_PER_ACRE):
                v_big = max(extra, key=lambda x: x[2].area)[0]
                superseded[u] = v_big
                continue

        kept[u] = {'g': rem, 'orig_area': orig_area, 'carved_by': carved_by}
        changed[u] = {
            'orig_ac': orig_area / SQFT_PER_ACRE,
            'new_ac': rem.area / SQFT_PER_ACRE,
            'carved_by': carved_by,
            'parts': len(rem.geoms) if rem.geom_type == 'MultiPolygon' else 1,
        }

    # Residual overlaps among final active parcels (diagnostic; background parcels excluded from
    # carving but included here so reported totals match DB reality).
    final_geoms = {u: kept[u]['g'] for u in kept}
    for u in background:
        final_geoms[u] = rows[u]['g']
    final_uids = list(final_geoms)
    residual_pairs = []
    residual_area = 0.0
    if final_uids:
        ftree = STRtree([final_geoms[u] for u in final_uids])
        for i, u in enumerate(final_uids):
            gu = final_geoms[u]
            for j in ftree.query(gu):
                j = int(j)
                v = final_uids[j]
                if v <= u:
                    continue
                gv = final_geoms[v]
                if not gu.intersects(gv):
                    continue
                ix = gu.intersection(gv)
                if ix.area > 25.0:
                    residual_pairs.append((u, v, ix.area / SQFT_PER_ACRE))
                    residual_area += ix.area / SQFT_PER_ACRE

    applied_sup = 0
    applied_carve = 0
    if not dry_run:
        for u, by_v in superseded.items():
            note = f' [reconciled supersede by {by_v}]'
            cur.execute("""
                UPDATE parcels
                SET is_superseded = true,
                    superseded_by = %s,
                    build_notes = COALESCE(build_notes, '') || %s,
                    updated_at = now()
                WHERE parcel_uid = %s
            """, (by_v, note, u))
            applied_sup += 1
        for u, c in changed.items():
            rem = kept[u]['g']
            rem_4326 = clean_multipolygon(to_4326(rem), min_area_sqft=1e-12)
            if rem_4326.is_empty:
                continue
            carved_names = c['carved_by']
            shown = ', '.join(carved_names[:5])
            if len(carved_names) > 5:
                shown += f', +{len(carved_names) - 5} more'
            note = f' [reconciled carve by {len(carved_names)} newer: {shown}]'
            cur.execute("""
                UPDATE parcels
                SET geom = ST_SetSRID(%s::geometry, 4326),
                    grid_snapped = false,
                    build_notes = COALESCE(build_notes, '') || %s,
                    updated_at = now()
                WHERE parcel_uid = %s
            """, (rem_4326.wkb_hex, note, u))
            applied_carve += 1
        if log:
            log(f'applied: superseded={applied_sup} carved={applied_carve}')

    return {
        'active_before': len(rows),
        'background_skipped': len(background),
        'nonbg_processed': len(nonbg),
        'superseded_count': len(superseded),
        'carved_count': len(changed),
        'carve_pairs': sum(len(c['carved_by']) for c in changed.values()),
        'final_active': len(kept) + len(background),
        'residual_overlap_pairs': len(residual_pairs),
        'residual_overlap_acres': round(residual_area, 2),
        'superseded': superseded,
        'changed': changed,
        'residual_pairs': residual_pairs,
        'applied_superseded': applied_sup,
        'applied_carved': applied_carve,
    }


def untwist_quad_shell(shell):
    """If a 4-vertex ring was listed in self-crossing bowtie order (A->B->D->C->A),
    reorder the 4 corners counter-clockwise around their centroid instead of dropping half into a triangle.
    """
    pts = list(shell)
    if len(pts) >= 2 and pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(pts) == 4:
        raw = Polygon(pts + [pts[0]])
        if not raw.is_valid:
            cx = sum(p[0] for p in pts) / 4.0
            cy = sum(p[1] for p in pts) / 4.0
            pts_sorted = sorted(pts, key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
            cand = Polygon(pts_sorted + [pts_sorted[0]])
            if cand.is_valid and cand.area > 0:
                return pts_sorted + [pts_sorted[0]]
    return shell

_BEARING_RE = re.compile(
    r'^\s*([NS])\s*[.:°d\-\s]*(\d{1,3})?'
    r'(?:\s*[°d:.\-\s]+\s*(\d{1,2}))?'
    r'(?:\s*[\'′m:.\-\s]+\s*(\d{1,2}(?:\.\d+)?))?'
    r'\s*["″s]?\s*([EW])\s*$',
    re.IGNORECASE,
)
_CARDINAL_AZ = {
    'N': 0.0, 'NORTH': 0.0, 'DUE NORTH': 0.0, 'NORTHERLY': 0.0,
    'NE': 45.0, 'NORTHEAST': 45.0,
    'E': 90.0, 'EAST': 90.0, 'DUE EAST': 90.0, 'EASTERLY': 90.0,
    'SE': 135.0, 'SOUTHEAST': 135.0,
    'S': 180.0, 'SOUTH': 180.0, 'DUE SOUTH': 180.0, 'SOUTHERLY': 180.0,
    'SW': 225.0, 'SOUTHWEST': 225.0,
    'W': 270.0, 'WEST': 270.0, 'DUE WEST': 270.0, 'WESTERLY': 270.0,
    'NW': 315.0, 'NORTHWEST': 315.0,
}


def parse_bearing_az(text):
    """Parse quadrant bearing ('N 89°38'36\" W', 'S 9 W', 'DUE EAST') or numeric azimuth -> degrees [0, 360)."""
    if isinstance(text, (int, float)):
        return float(text) % 360.0
    t = str(text or '').strip().upper()
    t = (t.replace('’', "'").replace('′', "'").replace('“', '"').replace('”', '"')
          .replace('″', '"').replace('DEG', '°').replace('MIN', "'").replace('SEC', '"'))
    t = re.sub(r'\s+', ' ', t).strip(' .,;')
    if t in _CARDINAL_AZ:
        return _CARDINAL_AZ[t]
    if re.fullmatch(r'[+-]?\d+(?:\.\d+)?', t):
        return float(t) % 360.0
    # A unit symbol on the last given component ("S 89°35' E", "S 45° E") leaves the
    # regex nothing to match after it; drop it so the component reads as plain digits.
    t = re.sub(r'\s*[°\'"]\s*([EW])$', r' \1', t)
    m = _BEARING_RE.match(t)
    if not m:
        raise ValueError(f'Cannot parse bearing: {text!r}')
    ns, deg, mnt, sec, ew = m.groups()
    if deg is None:
        angle = 45.0
    else:
        angle = float(deg) + (float(mnt) / 60.0 if mnt else 0.0) + (float(sec) / 3600.0 if sec else 0.0)
    ns = ns.upper()
    ew = ew.upper()
    if ns == 'N' and ew == 'E':
        return angle % 360.0
    if ns == 'S' and ew == 'E':
        return (180.0 - angle) % 360.0
    if ns == 'S' and ew == 'W':
        return (180.0 + angle) % 360.0
    return (360.0 - angle) % 360.0


def format_quadrant_bearing(az):
    """Convert clockwise-from-north azimuth [0,360) to quadrant string e.g. N 89°38'36\" W."""
    az = az % 360.0
    if az <= 90.0:
        ns, ew, ang = 'N', 'E', az
    elif az <= 180.0:
        ns, ew, ang = 'S', 'E', 180.0 - az
    elif az <= 270.0:
        ns, ew, ang = 'S', 'W', az - 180.0
    else:
        ns, ew, ang = 'N', 'W', 360.0 - az
    d = int(ang)
    rem = (ang - d) * 60.0
    m = int(rem)
    s = (rem - m) * 60.0
    if s >= 59.95:
        s = 0.0
        m += 1
    if m >= 60:
        m = 0
        d += 1
    return f"{ns} {d:02d}°{m:02d}'{s:04.1f}\"{ew}"


def parse_distance_ft(val, unit='ft'):
    """Parse distance in feet, chains ('ch'), rods/poles ('rod'), or arpents ('arp')."""
    if isinstance(val, (int, float)):
        num = float(val)
        u = (unit or 'ft').lower()
    else:
        s = str(val).strip().lower().replace(',', '')
        m = re.match(r'^([+-]?\d+(?:\.\d+)?)\s*([a-z\'\"]*)', s)
        if not m:
            raise ValueError(f'Cannot parse distance: {val!r}')
        num = float(m.group(1))
        u = m.group(2) or (unit or 'ft').lower()
    if u in ('ch', 'chain', 'chains'):
        return num * FT_PER_CHAIN
    if u in ('rod', 'rods', 'pole', 'poles', 'perch'):
        return num * FT_PER_ROD
    if u in ('arp', 'arpent', 'arpents'):
        return num * FT_PER_ARPENT
    if u in ('m', 'meter', 'meters'):
        return num / 0.3048006096012192
    return num


def step_xy(x, y, bearing, distance, unit='ft', rot_deg=0.0):
    """Advance (x, y) in EPSG:3452 US survey feet along bearing + rot_deg (clockwise azimuth shift)."""
    az = (parse_bearing_az(bearing) + rot_deg) % 360.0
    dist_ft = parse_distance_ft(distance, unit=unit)
    rad = math.radians(az)
    return x + dist_ft * math.sin(rad), y + dist_ft * math.cos(rad)


def build_traverse_polygon(pob_xy, calls, rot_deg=0.0, bowditch=True):
    """Build a closed Polygon in EPSG:3452 from POB (x0, y0) and ordered calls.

    Each call can be:
      - [bearing, distance] or [bearing, distance, unit]
      - {"bearing": ..., "distance": ..., "unit": "ft"}
      - {"arc_chord_bearing": ..., "chord_distance": ..., "radius": ..., "side": "left"|"right", "n_pts": 12}
      - {"to_xy": [x, y]} (explicit target vertex, e.g. along known section/neighbor line)

    Returns (polygon_3452, stats_dict).
    """
    x0, y0 = float(pob_xy[0]), float(pob_xy[1])
    pts = [(x0, y0)]
    leg_lengths = []

    for c in calls:
        cx, cy = pts[-1]
        if isinstance(c, (list, tuple)):
            b, d = c[0], c[1]
            u = c[2] if len(c) >= 3 else 'ft'
            nx, ny = step_xy(cx, cy, b, d, unit=u, rot_deg=rot_deg)
            pts.append((nx, ny))
            leg_lengths.append(math.hypot(nx - cx, ny - cy))
        elif isinstance(c, dict):
            if 'to_xy' in c:
                nx, ny = float(c['to_xy'][0]), float(c['to_xy'][1])
                pts.append((nx, ny))
                leg_lengths.append(math.hypot(nx - cx, ny - cy))
            elif 'arc_chord_bearing' in c or 'radius' in c:
                cb = c.get('arc_chord_bearing') or c.get('bearing')
                cd = parse_distance_ft(c.get('chord_distance') or c.get('distance'), c.get('unit', 'ft'))
                rad_ft = float(c['radius']) if c.get('radius') else 0.0
                nx, ny = step_xy(cx, cy, cb, cd, unit='ft', rot_deg=rot_deg)
                if rad_ft > 0 and cd < 2.0 * rad_ft:
                    side = str(c.get('side', 'right')).lower()
                    n_seg = max(6, int(c.get('n_pts', 12)))
                    mx, my = 0.5 * (cx + nx), 0.5 * (cy + ny)
                    dx, dy = nx - cx, ny - cy
                    chord = math.hypot(dx, dy)
                    h = math.sqrt(max(0.0, rad_ft * rad_ft - (0.5 * chord) ** 2))
                    # Right normal of chord vector (dx, dy) is (dy/chord, -dx/chord)
                    rx, ry = dy / chord, -dx / chord
                    # For curve turning right (convex to left of travel), center is to right (+rx, +ry)
                    sign = 1.0 if side == 'right' else -1.0
                    ox, oy = mx + sign * h * rx, my + sign * h * ry
                    a0 = math.atan2(cy - oy, cx - ox)
                    a1 = math.atan2(ny - oy, nx - ox)
                    da = a1 - a0
                    while da > math.pi:
                        da -= 2 * math.pi
                    while da < -math.pi:
                        da += 2 * math.pi
                    prev_x, prev_y = cx, cy
                    for k in range(1, n_seg + 1):
                        ak = a0 + da * (k / n_seg)
                        px = ox + rad_ft * math.cos(ak)
                        py = oy + rad_ft * math.sin(ak)
                        pts.append((px, py))
                        leg_lengths.append(math.hypot(px - prev_x, py - prev_y))
                        prev_x, prev_y = px, py
                else:
                    pts.append((nx, ny))
                    leg_lengths.append(math.hypot(nx - cx, ny - cy))
            else:
                b = c['bearing']
                d = c['distance']
                u = c.get('unit', 'ft')
                nx, ny = step_xy(cx, cy, b, d, unit=u, rot_deg=rot_deg)
                pts.append((nx, ny))
                leg_lengths.append(math.hypot(nx - cx, ny - cy))
        else:
            raise ValueError(f'Unsupported call format: {c!r}')

    ex, ey = pts[-1][0] - x0, pts[-1][1] - y0
    closure_ft = math.hypot(ex, ey)
    perim_ft = sum(leg_lengths)
    ratio_str = 'exact' if closure_ft < 0.05 else f'1:{int(round(perim_ft / max(closure_ft, 1e-6)))}'

    if bowditch and perim_ft > 0 and closure_ft > 0.001:
        adj = [(x0, y0)]
        cum = 0.0
        for i, L in enumerate(leg_lengths):
            cum += L
            frac = cum / perim_ft
            px, py = pts[i + 1]
            adj.append((px - ex * frac, py - ey * frac))
        adj[-1] = (x0, y0)
        pts = adj
    else:
        if closure_ft <= 0.5:
            pts[-1] = (x0, y0)
        else:
            pts.append((x0, y0))

    poly = clean_multipolygon(Polygon(pts))
    acres = poly.area / SQFT_PER_ACRE if not poly.is_empty else 0.0
    return poly, {
        'closure_ft': round(closure_ft, 3),
        'perimeter_ft': round(perim_ft, 2),
        'closure_ratio': ratio_str,
        'computed_acres': round(acres, 4),
    }


# ---------------------------------------------------------------------------
# SONRIS Section Geometry Helpers (Corners, Edges, Aliquots, Orientation)
# ---------------------------------------------------------------------------

def normalize_twp_rng(twp, rng):
    t = str(twp).strip().upper().replace(' ', '')
    r = str(rng).strip().upper().replace(' ', '')
    mt = re.match(r'^T?0*(\d+)([NS])$', t)
    mr = re.match(r'^R?0*(\d+)([EW])$', r)
    if not mt or not mr:
        raise ValueError(f'Invalid twp/rng: {twp!r}, {rng!r}')
    return f"T{int(mt.group(1)):02d}{mt.group(2)}", f"R{int(mr.group(1)):02d}{mr.group(2)}"


def analyze_section_3452(geom_3452):
    """Extract named directional corners (NW, NE, SE, SW) and simplified outer boundary edges."""
    if geom_3452.geom_type == 'MultiPolygon':
        main_poly = max(geom_3452.geoms, key=lambda p: p.area)
    else:
        main_poly = geom_3452

    # Simplify slight 1-2 ft digitization jitter along straight section lines to get clean edges
    simp = main_poly.simplify(3.5, preserve_topology=True)
    coords = list(simp.exterior.coords)
    raw_coords = list(main_poly.exterior.coords)[:-1]
    minx, miny, maxx, maxy = main_poly.bounds

    # Named directional corners using distance to bounding box corners on actual vertices
    def _nearest_vertex(tx, ty):
        best = min(raw_coords, key=lambda pt: (pt[0] - tx) ** 2 + (pt[1] - ty) ** 2)
        return [round(best[0], 2), round(best[1], 2)]

    # Also compute extreme cardinal vertices (northernmost, easternmost, southernmost, westernmost)
    # which are critical for diamond/tilted Spanish headrights!
    north_most = max(raw_coords, key=lambda p: (p[1], -p[0]))
    south_most = min(raw_coords, key=lambda p: (p[1], p[0]))
    east_most = max(raw_coords, key=lambda p: (p[0], p[1]))
    west_most = min(raw_coords, key=lambda p: (p[0], -p[1]))

    corners = {
        'NW': _nearest_vertex(minx, maxy),
        'NE': _nearest_vertex(maxx, maxy),
        'SE': _nearest_vertex(maxx, miny),
        'SW': _nearest_vertex(minx, miny),
        'NORTH_MOST': [round(north_most[0], 2), round(north_most[1], 2)],
        'EAST_MOST': [round(east_most[0], 2), round(east_most[1], 2)],
        'SOUTH_MOST': [round(south_most[0], 2), round(south_most[1], 2)],
        'WEST_MOST': [round(west_most[0], 2), round(west_most[1], 2)],
    }

    edges = []
    for i in range(len(coords) - 1):
        x1, y1 = coords[i]
        x2, y2 = coords[i + 1]
        L = math.hypot(x2 - x1, y2 - y1)
        if L < 15.0:
            continue
        az = math.degrees(math.atan2(x2 - x1, y2 - y1)) % 360.0
        edges.append({
            'idx': len(edges),
            'from': [round(x1, 2), round(y1, 2)],
            'to': [round(x2, 2), round(y2, 2)],
            'length_ft': round(L, 2),
            'azimuth_deg': round(az, 4),
            'bearing': format_quadrant_bearing(az),
            'reverse_bearing': format_quadrant_bearing((az + 180.0) % 360.0),
        })

    # Dominant orthogonal orientation mod 90 deg weighted by edge length
    # Using double-angle circular mean mod 90 deg (4 * theta)
    s4 = sum(e['length_ft'] * math.sin(math.radians(4.0 * e['azimuth_deg'])) for e in edges)
    c4 = sum(e['length_ft'] * math.cos(math.radians(4.0 * e['azimuth_deg'])) for e in edges)
    dom_mod90 = (0.25 * math.degrees(math.atan2(s4, c4))) % 90.0
    if dom_mod90 > 45.0:
        dom_mod90 -= 90.0  # in (-45, +45]

    return {
        'bounds_3452': [round(minx, 2), round(miny, 2), round(maxx, 2), round(maxy, 2)],
        'area_acres': round(geom_3452.area / SQFT_PER_ACRE, 3),
        'dominant_skew_deg': round(dom_mod90, 4),
        'corners': corners,
        'edges': edges,
    }


def build_aliquot_3452(section_geom_3452, chain):
    """Build nested aliquot (e.g. 'S/2 OF NE/4 OF SW/4' or 'N 20 AC OF NW/4') inside a section polygon.

    Uses bilinear corner interpolation on 4-corner regular sections when possible so slight
    section tilt/trapezoid shape is respected exactly, falling back to oriented bounding box clip.
    """
    tokens = [t.strip().upper() for t in re.split(r'\s+OF\s+(?:THE\s+)?', chain.strip()) if t.strip()]
    info = analyze_section_3452(section_geom_3452)
    ang = info['dominant_skew_deg']
    cx, cy = section_geom_3452.centroid.x, section_geom_3452.centroid.y
    # Rotate into section-aligned frame (+ang CCW removes +ang clockwise tilt!) so tilted sections split cleanly!
    rot_sec = rotate(section_geom_3452, +ang, origin=(cx, cy))
    minx, miny, maxx, maxy = rot_sec.bounds

    for tok in reversed(tokens):
        m_frac = re.fullmatch(r'([NSEW]{1,2})\s*/\s*([24])', tok)
        if m_frac:
            dirs, denom = m_frac.group(1), int(m_frac.group(2))
            if denom == 2 and len(dirs) == 1:
                if dirs == 'N':
                    miny = 0.5 * (miny + maxy)
                elif dirs == 'S':
                    maxy = 0.5 * (miny + maxy)
                elif dirs == 'E':
                    minx = 0.5 * (minx + maxx)
                elif dirs == 'W':
                    maxx = 0.5 * (minx + maxx)
            elif denom == 4 and len(dirs) == 2:
                if 'N' in dirs:
                    miny = 0.5 * (miny + maxy)
                if 'S' in dirs:
                    maxy = 0.5 * (miny + maxy)
                if 'E' in dirs:
                    minx = 0.5 * (minx + maxx)
                if 'W' in dirs:
                    maxx = 0.5 * (minx + maxx)
            else:
                raise ValueError(f'Unsupported aliquot token: {tok!r}')
        else:
            # Strip by exact acreage e.g. "N 20 AC" or "W 15.5 ACRES"
            m_ac = re.fullmatch(r'([NSEW]|NORTH|SOUTH|EAST|WEST)\s+(\d+(?:\.\d+)?)\s*(?:AC|ACRES?)', tok)
            if not m_ac:
                raise ValueError(f'Unsupported aliquot token: {tok!r}')
            d_char = m_ac.group(1)[0]
            target_sqft = float(m_ac.group(2)) * SQFT_PER_ACRE
            cur_region = box(minx, miny, maxx, maxy).intersection(rot_sec)
            if cur_region.area <= target_sqft:
                continue
            # Binary search cut line for exact target acreage!
            lo, hi = (miny, maxy) if d_char in ('N', 'S') else (minx, maxx)
            for _ in range(36):
                mid = 0.5 * (lo + hi)
                if d_char == 'N':
                    test = box(minx, mid, maxx, maxy).intersection(rot_sec)
                    if test.area > target_sqft:
                        lo = mid
                    else:
                        hi = mid
                elif d_char == 'S':
                    test = box(minx, miny, maxx, mid).intersection(rot_sec)
                    if test.area > target_sqft:
                        hi = mid
                    else:
                        lo = mid
                elif d_char == 'E':
                    test = box(mid, miny, maxx, maxy).intersection(rot_sec)
                    if test.area > target_sqft:
                        lo = mid
                    else:
                        hi = mid
                else:  # W
                    test = box(minx, miny, mid, maxy).intersection(rot_sec)
                    if test.area > target_sqft:
                        hi = mid
                    else:
                        lo = mid
            mid = 0.5 * (lo + hi)
            if d_char == 'N':
                miny = mid
            elif d_char == 'S':
                maxy = mid
            elif d_char == 'E':
                minx = mid
            else:
                maxx = mid

    piece_rot = box(minx, miny, maxx, maxy).intersection(rot_sec)
    piece_3452 = rotate(piece_rot, -ang, origin=(cx, cy))
    return clean_multipolygon(piece_3452)


def fetch_section_context(cur, twp, rng, sect):
    """Fetch full SONRIS section info, roads, existing digitized parcels, and prior enriched rows."""
    twp_n, rng_n = normalize_twp_rng(twp, rng)
    sect_i = int(sect)
    cur.execute("""
        SELECT section_key, twp, rng, sect, source, is_regular, area_acres,
               ST_AsBinary(geom_3452)
        FROM sections_ref
        WHERE twp = %s AND rng = %s AND sect = %s
    """, (twp_n, rng_n, sect_i))
    row = cur.fetchone()
    if not row:
        return None
    skey, twp_v, rng_v, sect_v, src, is_reg, area_ac, wkb_3452 = row
    g3452 = wkb.loads(bytes(wkb_3452))
    analysis = analyze_section_3452(g3452)

    # Fetch named roads from the local St. Helena road table (roads,
    # loaded from roads.geojsonl, FIPS 22091) within 150 ft of this section.
    roads = []
    sec_boundary = g3452.boundary
    area_3452 = g3452.buffer(150.0)
    cur.execute("""
        SELECT fullname, alt_fullname, route_num, line_code,
               ST_AsBinary(geom_3452)
        FROM roads
        WHERE geom_3452 && ST_Expand(ST_SetSRID(%s::geometry, 3452), 250)
          AND ST_Intersects(geom_3452, ST_Expand(ST_SetSRID(%s::geometry, 3452), 250))
        ORDER BY fullname NULLS LAST, route_num NULLS LAST, objectid
    """, (g3452.wkb_hex, g3452.wkb_hex))
    for rname, alt_name, rnum, lcode, rwkb in cur.fetchall():
        rg = wkb.loads(bytes(rwkb))
        clipped = rg.intersection(area_3452)
        if clipped.is_empty:
            continue
        crossings = []
        ix = rg.intersection(sec_boundary)
        if not ix.is_empty:
            pts = [ix] if ix.geom_type == 'Point' else list(getattr(ix, 'geoms', []))
            for p in pts:
                if p.geom_type == 'Point':
                    crossings.append([round(p.x, 2), round(p.y, 2)])
        b = clipped.bounds
        # Include clipped centerline vertices so workers can anchor directly to the road line.
        verts = []
        for part in getattr(clipped, 'geoms', [clipped]):
            if part.geom_type in ('LineString', 'LinearRing'):
                simp = part.simplify(1.0)
                for x, y in list(simp.coords):
                    if len(verts) < 24:
                        verts.append([round(x, 2), round(y, 2)])
        roads.append({
            'name': rname or alt_name or lcode or '',
            'alt_name': alt_name or None,
            'route_num': rnum or None,
            'line_code': lcode or None,
            'kind': 'road',
            'source': 'roads',
            'bounds_3452': [round(b[0], 1), round(b[1], 1), round(b[2], 1), round(b[3], 1)],
            'vertices_3452': verts,
            'section_boundary_crossings_3452': crossings[:8],
        })

    # Keep named streams from TIGER hydrography (the local roads table has no water features).
    try:
        cur.execute("""
            SELECT DISTINCT coalesce(fullname, mtfcc) AS name, mtfcc,
                   ST_AsBinary(ST_Transform(the_geom, 3452))
            FROM tiger.edges
            WHERE statefp = '22' AND countyfp = '091'
              AND hydroflg = 'Y'
              AND ST_Intersects(
                  the_geom,
                  ST_Transform(ST_Expand(ST_SetSRID(%s::geometry, 3452), 200), 4269)
              )
        """, (g3452.wkb_hex,))
        for rname, mtfcc, rwkb in cur.fetchall():
            rg = wkb.loads(bytes(rwkb))
            clipped = rg.intersection(area_3452)
            if clipped.is_empty:
                continue
            b = clipped.bounds
            roads.append({
                'name': rname,
                'kind': 'water',
                'source': 'tiger_hydro',
                'bounds_3452': [round(b[0], 1), round(b[1], 1), round(b[2], 1), round(b[3], 1)],
            })
    except Exception:
        pass

    # Section/grant boundary lines from sections (sections.geojsonl)
    # intersecting or within 100 ft of this section, for anchoring along section lines.
    section_lines = []
    cur.execute("""
        SELECT boundary, ST_AsBinary(ST_Intersection(geom_3452, ST_Expand(ST_SetSRID(%s::geometry, 3452), 100)))
        FROM sections
        WHERE geom_3452 && ST_Expand(ST_SetSRID(%s::geometry, 3452), 100)
          AND ST_Intersects(geom_3452, ST_Expand(ST_SetSRID(%s::geometry, 3452), 100))
        ORDER BY boundary, objectid
    """, (g3452.wkb_hex, g3452.wkb_hex, g3452.wkb_hex))
    for btype, lwkb in cur.fetchall():
        if not lwkb:
            continue
        lg = wkb.loads(bytes(lwkb))
        if lg.is_empty:
            continue
        b = lg.bounds
        verts = []
        for part in getattr(lg, 'geoms', [lg]):
            if part.geom_type in ('LineString', 'LinearRing'):
                simp = part.simplify(1.0)
                for x, y in list(simp.coords):
                    if len(verts) < 12:
                        verts.append([round(x, 2), round(y, 2)])
        section_lines.append({
            'boundary': btype,
            'source': 'sections',
            'bounds_3452': [round(b[0], 1), round(b[1], 1), round(b[2], 1), round(b[3], 1)],
            'vertices_3452': verts,
        })

    # Existing active parcels in parcels in or intersecting this section
    cur.execute("""
        SELECT parcel_uid, source_table, document_id, recorded_date::text, tract_label,
               owner_name, stated_acres, geom_acres,
               ST_AsBinary(ST_Transform(geom, 3452))
        FROM parcels
        WHERE NOT is_superseded
          AND ((township = %s AND range = %s AND section = %s)
               OR ST_Intersects(geom, ST_Transform(ST_SetSRID(%s::geometry, 3452), 4326)))
        ORDER BY recorded_date ASC NULLS LAST, parcel_uid ASC
        LIMIT 80
    """, (twp_n, rng_n, sect_i, g3452.wkb_hex))
    neighbors = []
    for puid, stbl, docid, rdt, tlbl, oname, sac, gac, pwkb in cur.fetchall():
        pg = wkb.loads(bytes(pwkb))
        pb = pg.bounds
        # Extract simplified vertices so subagent can anchor directly to neighbor corners!
        mp = max(pg.geoms, key=lambda x: x.area) if pg.geom_type == 'MultiPolygon' else pg
        vts = [[round(x, 2), round(y, 2)] for x, y in list(mp.simplify(1.5).exterior.coords)[:-1]][:16]
        neighbors.append({
            'parcel_uid': puid,
            'source_table': stbl,
            'document_id': docid,
            'recorded_date': rdt,
            'tract_label': tlbl,
            'owner_name': oname,
            'stated_acres': sac,
            'geom_acres': round(gac, 4) if gac else None,
            'bounds_3452': [round(pb[0], 2), round(pb[1], 2), round(pb[2], 2), round(pb[3], 2)],
            'vertices_3452': vts,
        })

    return {
        'section_key': skey,
        'twp': twp_v,
        'rng': rng_v,
        'sect': sect_v,
        'source': src,
        'is_regular': is_reg,
        **analysis,
        'public_plss': fetch_public_plss_for_section(cur, twp_n, rng_n, sect_i, analysis['area_acres']),
        'roads_and_water': roads[:40],
        'section_lines': section_lines[:40],
        'existing_parcels': neighbors,
    }


def fetch_public_plss_for_section(cur, twp_n, rng_n, sect_i, sonris_acres):
    """Query plss_sections for BLM section corners, qsec/qqsec, and govlots.
    Drops mislabeled township-scale (>800 ac) BLM polygons that disagree with SONRIS.
    """
    tno = f"{int(twp_n[1:-1]):03d}"
    tdir = twp_n[-1]
    rno = f"{int(rng_n[1:-1]):03d}"
    rdir = rng_n[-1]
    cur.execute("""
        SELECT qsec, qqsec, govlot, gisacre,
               ST_AsBinary(ST_Transform(shape, 3452))
        FROM plss_sections
        WHERE twnshpno = %s AND twnshpdir = %s
          AND rangeno = %s AND rangedir = %s
          AND ltrim(frstdivno, '0') = %s
    """, (tno, tdir, rno, rdir, str(sect_i)))
    rows = cur.fetchall()
    if not rows:
        return None
    parts = []
    govlots = []
    qqsecs = []
    for qsec, qqsec, glot, gac, gwkb in rows:
        pg = clean_multipolygon(wkb.loads(bytes(gwkb)))
        if pg.is_empty:
            continue
        parts.append(pg)
        ac = round(pg.area / SQFT_PER_ACRE, 3)
        b = [round(v, 2) for v in pg.bounds]
        if glot and str(glot).strip():
            govlots.append({'govlot': str(glot).strip(), 'acres': ac, 'bounds_3452': b})
        if qqsec and str(qqsec).strip():
            qqsecs.append({'qsec': (qsec or '').strip(), 'qqsec': str(qqsec).strip(), 'acres': ac, 'bounds_3452': b})
    if not parts:
        return None
    u = clean_multipolygon(unary_union(parts))
    plss_ac = u.area / SQFT_PER_ACRE
    # Guard against the 8 mislabeled township-scale polygons (>800 ac where SONRIS disagrees)
    if plss_ac > 800.0 and sonris_acres and plss_ac > 1.5 * sonris_acres:
        return {'dropped_mislabeled_township_poly_acres': round(plss_ac, 1)}
    p_info = analyze_section_3452(u)
    return {
        'area_acres': p_info['area_acres'],
        'corners': p_info['corners'],
        'govlots': govlots,
        'qqsecs': qqsecs,
    }


def fetch_govlot_or_qqsec_3452(cur, twp_n, rng_n, sect_i, token):
    """Fetch exact BLM Government Lot ('GOVLOT 3' / 'LOT 3') or qqsec ('SWSE') from plss_sections."""
    tno = f"{int(twp_n[1:-1]):03d}"
    tdir = twp_n[-1]
    rno = f"{int(rng_n[1:-1]):03d}"
    rdir = rng_n[-1]
    tok = token.strip().upper()
    m_gl = re.fullmatch(r'(?:GOV(?:ERNMENT)?\s*)?LOT\s*(\d+)', tok)
    if m_gl:
        cur.execute("""
            SELECT ST_AsBinary(ST_Transform(shape, 3452))
            FROM plss_sections
            WHERE twnshpno = %s AND twnshpdir = %s
              AND rangeno = %s AND rangedir = %s
              AND ltrim(frstdivno, '0') = %s
              AND trim(govlot) = %s
        """, (tno, tdir, rno, rdir, str(sect_i), m_gl.group(1)))
    else:
        cur.execute("""
            SELECT ST_AsBinary(ST_Transform(shape, 3452))
            FROM plss_sections
            WHERE twnshpno = %s AND twnshpdir = %s
              AND rangeno = %s AND rangedir = %s
              AND ltrim(frstdivno, '0') = %s
              AND upper(trim(qqsec)) = %s
        """, (tno, tdir, rno, rdir, str(sect_i), tok))
    geoms = [wkb.loads(bytes(r[0])) for r in cur.fetchall()]
    return clean_multipolygon(unary_union(geoms)) if geoms else Polygon()


def seed_padus_and_state_parcels(cur):
    """Seed compact PAD-US conservation/WMA parcels (excluding thin river-channel strips iso_q < 0.12)
    and SONRIS state facility parcels into parcels.
    """
    cur.execute("""
        WITH parish AS (SELECT geom FROM parish_boundary LIMIT 1),
        clipped AS (
            SELECT
                row_number() OVER (ORDER BY ST_Area(ST_Intersection(p.geom, c.geom)::geography) DESC, p.placename) AS rn,
                p.ownername,
                p.parceltype,
                p.placename,
                p.placetype,
                ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Intersection(p.geom, c.geom)), 3)) AS g4326
            FROM protected_lands p
            CROSS JOIN parish c
            WHERE p.geoid = '22091'
              AND ST_Intersects(p.geom, c.geom)
        )
        SELECT rn, ownername, parceltype, placename, placetype,
               ST_Area(ST_Transform(g4326, 3452)) / 43560.0 AS ac,
               4 * pi() * ST_Area(ST_Transform(g4326, 3452))
                 / NULLIF(power(ST_Perimeter(ST_Transform(g4326, 3452)), 2), 0) AS iso_q,
               ST_AsBinary(ST_Transform(g4326, 3452))
        FROM clipped
        WHERE ST_Area(ST_Transform(g4326, 3452)) > 4356.0
    """)
    inserted = []
    for rn, oname, ptype, pname, pltype, ac, iso_q, wkb3452 in cur.fetchall():
        # Filter out linear river water channels (Amite River iso_q=0.0072, 0.0909)
        if iso_q is None or float(iso_q) < 0.12:
            continue
        g3452 = clean_multipolygon(wkb.loads(bytes(wkb3452)))
        if g3452.is_empty:
            continue
        # Find primary intersecting SONRIS section
        cur.execute("""
            SELECT twp, rng, sect
            FROM sections_ref
            WHERE ST_Intersects(geom_3452, ST_SetSRID(%s::geometry, 3452))
            ORDER BY ST_Area(ST_Intersection(geom_3452, ST_SetSRID(%s::geometry, 3452))) DESC
            LIMIT 1
        """, (g3452.wkb_hex, g3452.wkb_hex))
        srow = cur.fetchone()
        twp, rng, sect = srow if srow else (None, None, None)
        uid = f'PADUS-22091-{rn:02d}'
        g4326 = clean_multipolygon(to_4326(g3452), min_area_sqft=1e-12)
        cur.execute("""
            INSERT INTO parcels (
                parcel_uid, geom, source_table, document_id, tract_label, subdivision_name,
                owner_name, section, township, range, stated_acres, anchor_type, anchor_detail,
                confidence, legal_desc, build_method, build_notes, agent_id
            ) VALUES (
                %s, ST_SetSRID(%s::geometry, 4326), 'padus', %s, %s, %s,
                %s, %s, %s, %s, %s, 'padus_polygon', %s,
                'medium', %s, 'padus_public_land', %s, 'seed-padus'
            )
            ON CONFLICT (parcel_uid) DO NOTHING
        """, (
            uid, g4326.wkb_hex, f'PADUS-{rn:02d}', pname, pltype,
            oname, sect, twp, rng, round(float(ac), 3),
            f'PAD-US {pltype} ({ptype}), iso_q={float(iso_q):.3f}',
            f'{pname} ({pltype}) - {oname}',
            f'Compact PAD-US parcel ({float(ac):.2f} ac, iso_q={float(iso_q):.3f})',
        ))
        inserted.append(uid)

    # Also seed the 4 SONRIS state facility parcels (DOTD maintenance units & towers)
    cur.execute("""
        SELECT landrecid, ownername, taxacres, section, township, range, legaldesc,
               ST_AsBinary(ST_Transform(geom, 3452))
        FROM parcel_export
        WHERE source_table = 'sonris_state_land' AND geom IS NOT NULL
        ORDER BY taxacres DESC NULLS LAST
    """)
    for idx, (lrid, oname, tac, sec, twp, rng, ldesc, wkb3452) in enumerate(cur.fetchall(), 1):
        g3452 = clean_multipolygon(wkb.loads(bytes(wkb3452)))
        if g3452.is_empty:
            continue
        tn, rn_s = (None, None)
        if twp and rng:
            try:
                tn, rn_s = normalize_twp_rng(twp, rng)
            except Exception:
                pass
        sec_i = int(sec) if sec and str(sec).isdigit() else None
        uid = f'STATE-22091-{idx:02d}'
        g4326 = clean_multipolygon(to_4326(g3452), min_area_sqft=1e-12)
        cur.execute("""
            INSERT INTO parcels (
                parcel_uid, geom, source_table, document_id, tract_label,
                owner_name, section, township, range, stated_acres, anchor_type, anchor_detail,
                confidence, legal_desc, build_method, build_notes, agent_id
            ) VALUES (
                %s, ST_SetSRID(%s::geometry, 4326), 'sonris_state_land', %s, %s,
                %s, %s, %s, %s, %s, 'sonris_state_facility', 'SONRIS State Land Office parcel',
                'high', %s, 'sonris_state_land', 'State facility parcel from SONRIS', 'seed-padus'
            )
            ON CONFLICT (parcel_uid) DO NOTHING
        """, (
            uid, g4326.wkb_hex, lrid, ldesc,
            oname or 'STATE OF LOUISIANA', sec_i, tn, rn_s, tac, ldesc,
        ))
        inserted.append(uid)
    return inserted


# ---------------------------------------------------------------------------
# Snapping, Neighbor Topology, Parent Carving & STAX Roll Matching
# ---------------------------------------------------------------------------

_STAX_CACHE = None


def _get_stax_index():
    global _STAX_CACHE
    if _STAX_CACHE is not None:
        return _STAX_CACHE
    by_bp = {}
    by_owner = defaultdict(list)
    if os.path.exists(STAX_ROLL_DEFAULT):
        try:
            with open(STAX_ROLL_DEFAULT, encoding='utf-8') as fh:
                rows = json.load(fh).get('TaxRoll', [])
            for r in rows:
                acct = str(r.get('AssessmentNo') or '').strip()
                name = str(r.get('TaxpayerName') or '').strip().upper()
                if not acct or not name:
                    continue
                toks = [w for w in re.split(r'[^A-Z0-9]+', name) if len(w) >= 3]
                if toks:
                    by_owner[toks[0]].append((acct, name))
        except Exception:
            pass
    _STAX_CACHE = (by_bp, by_owner)
    return _STAX_CACHE


def snap_and_integrate_parcel_3452(cur, poly_3452, twp=None, rng=None, sect=None, snap_tol_ft=12.0, new_rec_date=None, parcel_uid=None):
    """Snap a candidate parcel in EPSG:3452 to SONRIS section lines and nearby active neighbor
    vertices/edges, node shared T-junction vertices, and enforce chronological recorded_date integration.

    When re-submitting/upserting an existing parcel_uid, exclude that row from nearby active parcels so
    the new geometry is never trimmed/superseded by its own stale prior geometry.
    """
    poly_3452 = clean_multipolygon(poly_3452)
    if poly_3452.is_empty:
        return poly_3452, False, [], None

    ref_geoms = []
    if twp and rng and sect:
        try:
            tn, rn = normalize_twp_rng(twp, rng)
            cur.execute("""
                SELECT ST_AsBinary(geom_3452)
                FROM sections_ref
                WHERE twp = %s AND rng = %s AND sect = %s
            """, (tn, rn, int(sect)))
            r = cur.fetchone()
            if r:
                ref_geoms.append(wkb.loads(bytes(r[0])).boundary)
        except Exception:
            pass

    # Nearby active parcels within 50 ft in EPSG:3452
    env_4326 = to_4326(box(*poly_3452.buffer(60.0).bounds))
    if parcel_uid:
        cur.execute("""
            SELECT parcel_uid, stated_acres, geom_acres, confidence, source_table, recorded_date,
                   ST_AsBinary(ST_Transform(geom, 3452))
            FROM parcels
            WHERE NOT is_superseded
              AND parcel_uid <> %s
              AND geom && ST_SetSRID(%s::geometry, 4326)
        """, (parcel_uid, env_4326.wkb_hex))
    else:
        cur.execute("""
            SELECT parcel_uid, stated_acres, geom_acres, confidence, source_table, recorded_date,
                   ST_AsBinary(ST_Transform(geom, 3452))
            FROM parcels
            WHERE NOT is_superseded
              AND geom && ST_SetSRID(%s::geometry, 4326)
        """, (env_4326.wkb_hex,))
    nearby = []
    for puid, sac, gac, conf, stbl, rdt, nwkb in cur.fetchall():
        ng = wkb.loads(bytes(nwkb))
        nearby.append((puid, sac, gac, conf, stbl, rdt, ng))
        ref_geoms.append(ng.boundary)

    snapped_flag = False
    if ref_geoms:
        ref_u = unary_union(ref_geoms)
        cand = clean_multipolygon(snap(poly_3452, ref_u, snap_tol_ft))
        # Accept snap only if area changes by < 6% and polygon remains clean
        if not cand.is_empty and abs(cand.area - poly_3452.area) <= max(0.06 * poly_3452.area, 1200.0):
            poly_3452 = cand
            snapped_flag = True

    # Check overlaps against existing active parcels, strictly respecting recorded_date chronology
    parent_updates = []
    self_superseded_by = None
    new_date = _effective_record_date(new_rec_date, '')

    for puid, sac, gac, conf, stbl, rdt, ng in nearby:
        if stbl in ('padus', 'sonris_state_land'):
            # Background PAD-US/state geometry is protected from private-parcel carve/supersede
            # churn and is not used to supersede private parcels.
            continue
        if poly_3452.is_empty or not poly_3452.intersects(ng):
            continue
        ix = clean_multipolygon(poly_3452.intersection(ng), min_area_sqft=1.0)
        if ix.is_empty:
            continue
        ix_sqft = ix.area
        if ix_sqft < 25.0:  # < 25 sq ft trivial touch
            poly_3452 = clean_multipolygon(poly_3452.difference(ng))
            continue

        old_date = _effective_record_date(rdt, stbl)
        new_area = poly_3452.area
        old_area = ng.area
        frac_of_new = ix_sqft / max(new_area, 1.0)   # overlap share of submitted/new parcel
        frac_of_old = ix_sqft / max(old_area, 1.0)   # overlap share of existing/old parcel
        # On equal recorded dates keep the smaller parcel (same-plat child lot wins over parent).
        new_loses = (new_date < old_date) or (
            new_date == old_date and new_area > old_area + 1e-6
        )

        if new_loses:
            # Existing parcel is the newer/smaller winner; it may supersede or carve the submitted
            # older parcel.
            if _should_supersede_old(frac_of_new, frac_of_old, new_area, old_area):
                self_superseded_by = puid
            elif _is_subset_or_partition_overlap(frac_of_old, frac_of_new, new_area, old_area):
                trimmed = clean_multipolygon(poly_3452.difference(ng), min_area_sqft=1.0)
                trimmed = collapse_spurious_multipolygon_3452(trimmed, allow_multipart=False)
                if trimmed.is_empty or trimmed.area < max(0.05 * new_area, 0.05 * SQFT_PER_ACRE):
                    self_superseded_by = puid
                else:
                    poly_3452 = trimmed
            elif frac_of_new <= 0.14 and ix_sqft < 0.5 * SQFT_PER_ACRE:
                trimmed = clean_multipolygon(poly_3452.difference(ng))
                if not trimmed.is_empty:
                    poly_3452 = trimmed
        else:
            # Submitted parcel is the newer/smaller winner: supersede or carve the existing older
            # parcel when the new parcel is a subset/subdivision/partition of it.
            if _should_supersede_old(frac_of_old, frac_of_new, old_area, new_area):
                parent_updates.append(('supersede', puid, None))
            elif _is_subset_or_partition_overlap(frac_of_new, frac_of_old, old_area, new_area):
                rem = clean_multipolygon(ng.difference(poly_3452), min_area_sqft=1.0)
                rem = collapse_spurious_multipolygon_3452(rem, allow_multipart=False)
                if rem.is_empty or rem.area < max(0.05 * old_area, 0.05 * SQFT_PER_ACRE):
                    parent_updates.append(('supersede', puid, None))
                else:
                    parent_updates.append(('carve_parent', puid, rem))
            elif frac_of_new <= 0.14 and ix_sqft < 0.5 * SQFT_PER_ACRE:
                trimmed = clean_multipolygon(poly_3452.difference(ng))
                if not trimmed.is_empty:
                    poly_3452 = trimmed

    return poly_3452, snapped_flag, parent_updates, self_superseded_by


def _anchor_section_key(spec, twp, rng, sect):
    """Section whose corner a tie starts from: `anchor_section` when given, else the parcel's own.

    `anchor_section` may be {"township","range","section"}, [twp, rng, sec] or "T2S R5E S45";
    a tie to a neighboring section's corner (e.g. Sec 45 for a Sec 46 tract) needs it.
    """
    a = spec.get('anchor_section')
    if not a:
        return twp, rng, sect
    if isinstance(a, dict):
        at, ar, asec = a.get('township') or twp, a.get('range') or rng, a.get('section')
    elif isinstance(a, (list, tuple)):
        at, ar, asec = a
    else:
        m = re.match(r'^\s*T?\s*(\d+\s*[NS])\W*R?\s*(\d+\s*[EW])\W*S(?:EC(?:TION)?)?\.?\s*(\d+)\s*$', str(a), re.I)
        if not m:
            raise ValueError(f'Cannot parse anchor_section: {a!r}')
        at, ar, asec = m.groups()
    at, ar = normalize_twp_rng(at, ar)
    return at, ar, int(asec)


def build_spec_polygon_3452(cur, spec, twp, rng, sect):
    """Build a parcel spec's polygon in EPSG:3452 before snapping. Returns (polygon, stats).

    Shared by submit and dry-traverse so a spec checks the same way it will be written.
    """
    stats = {}
    if 'polygon_3452_coords' in spec:
        rings = spec['polygon_3452_coords']
        shell = untwist_quad_shell(rings[0])
        holes = rings[1:] if len(rings) > 1 else []
        poly_3452 = collapse_spurious_multipolygon_3452(clean_multipolygon(Polygon(shell, holes)))
    elif 'wkt_3452' in spec:
        from shapely import wkt as swkt
        poly_3452 = clean_multipolygon(swkt.loads(spec['wkt_3452']))
    elif 'wkt_4326' in spec:
        from shapely import wkt as swkt
        poly_3452 = clean_multipolygon(to_3452(swkt.loads(spec['wkt_4326'])))
    elif 'aliquot_chain' in spec:
        if not (twp and rng and sect):
            raise ValueError('aliquot_chain requires township, range, section')
        # First check exact BLM Government Lot or qqsec in plss_sections
        poly_3452 = fetch_govlot_or_qqsec_3452(cur, twp, rng, sect, spec['aliquot_chain'])
        if poly_3452.is_empty:
            cur.execute("""
                SELECT ST_AsBinary(geom_3452)
                FROM sections_ref
                WHERE twp = %s AND rng = %s AND sect = %s
            """, (twp, rng, sect))
            r = cur.fetchone()
            if not r:
                raise ValueError(f'Section not found in sections_ref: {twp} {rng} Sec {sect}')
            poly_3452 = build_aliquot_3452(wkb.loads(bytes(r[0])), spec['aliquot_chain'])
    elif 'calls' in spec:
        rot_deg = float(spec.get('orientation_deg') or 0.0)
        pob = spec.get('pob_3452')
        if pob is None:
            # Compute POB from anchor corner + tie_calls!
            at, ar, asec = _anchor_section_key(spec, twp, rng, sect)
            if not (at and ar and asec and spec.get('anchor_corner')):
                raise ValueError('calls without pob_3452 requires township, range, section (or anchor_section), anchor_corner')
            ctx = fetch_section_context(cur, at, ar, asec)
            if not ctx:
                raise ValueError(f'Section not found: {at} {ar} Sec {asec}')
            cname = spec['anchor_corner'].upper()
            if cname not in ctx['corners']:
                raise ValueError(f'Unknown anchor_corner {cname!r}; valid: {list(ctx["corners"])}')
            px, py = ctx['corners'][cname]
            for tc in spec.get('tie_calls', []):
                if isinstance(tc, (list, tuple)):
                    px, py = step_xy(px, py, tc[0], tc[1], tc[2] if len(tc) >= 3 else 'ft',
                                     rot_deg=rot_deg if spec.get('rotate_tie', True) else 0.0)
                else:
                    px, py = step_xy(px, py, tc['bearing'], tc['distance'], tc.get('unit', 'ft'),
                                     rot_deg=rot_deg if tc.get('rotate', spec.get('rotate_tie', True)) else 0.0)
            pob = [px, py]
        poly_3452, stats = build_traverse_polygon(
            pob,
            spec['calls'],
            rot_deg=rot_deg,
            bowditch=bool(spec.get('bowditch', True)),
        )
    else:
        raise ValueError('Parcel spec must include calls, aliquot_chain, polygon_3452_coords, wkt_3452, or wkt_4326')

    return poly_3452, stats


def write_parcel_record(cur, spec, agent_id='cli'):
    """Write one digitized parcel to parcels (handling geometry build or direct WKT/coords)."""
    source_table = spec['source_table']
    if source_table not in ALLOWED_SOURCE_TABLES:
        raise ValueError(f'Invalid source_table: {source_table}')
    doc_id = str(spec['document_id'])
    tract_label = str(spec.get('tract_label') or '1').strip()
    slug = re.sub(r'[^A-Z0-9]+', '-', tract_label.upper()).strip('-') or '1'
    parcel_uid = spec.get('parcel_uid') or f"{TABLE_PREFIX[source_table]}-{doc_id}-{slug}"

    twp = spec.get('township')
    rng = spec.get('range')
    sect = int(spec['section']) if spec.get('section') is not None else None
    if twp and rng:
        twp, rng = normalize_twp_rng(twp, rng)

    poly_3452, stats = build_spec_polygon_3452(cur, spec, twp, rng, sect)

    if poly_3452.is_empty:
        raise ValueError(f'Constructed polygon is empty for {parcel_uid}')

    # Fetch document metadata defaults from source table BEFORE chronological snap/integration
    if source_table == 'stax_roll_2026':
        dmeta = (None, None, None, None, None, None)
    else:
        cur.execute(f"""
            SELECT max(instrument_number), min(recorded_date), max(book_type), max(book_page),
                   max(grantors::text), max(grantees::text)
            FROM {source_table}
            WHERE geoid = '22091' AND document_id = %s
        """, (doc_id,))
        dmeta = cur.fetchone() or (None, None, None, None, None, None)
    inst_no, rec_dt, btype, bpage, grantors_js, grantees_js = dmeta
    eff_rec_dt = spec.get('recorded_date') or rec_dt

    # Snap to SONRIS section & neighbors and integrate chronological parent carves
    poly_3452, snapped_flag, parent_updates, self_superseded_by = snap_and_integrate_parcel_3452(
        cur, poly_3452, twp=twp, rng=rng, sect=sect,
        snap_tol_ft=float(spec.get('snap_tol_ft', 12.0)),
        new_rec_date=eff_rec_dt,
        parcel_uid=parcel_uid,
    )
    if poly_3452.is_empty:
        raise ValueError(f'Polygon became empty after snap/integration for {parcel_uid}')

    poly_3452 = collapse_spurious_multipolygon_3452(
        poly_3452,
        allow_multipart=(source_table in ('padus', 'sonris_state_land')),
    )
    poly_4326 = clean_multipolygon(to_4326(poly_3452), min_area_sqft=1e-12)
    geom_acres = poly_3452.area / SQFT_PER_ACRE

    def _first_party(js_txt):
        if not js_txt:
            return None
        names = re.findall(r'"fullName"\s*:\s*"([^"]+)"', js_txt)
        return '; '.join(dict.fromkeys(n.strip() for n in names if n.strip()))[:200] or None

    grantor = spec.get('grantor') or _first_party(grantors_js)
    grantee = spec.get('grantee') or _first_party(grantees_js)
    owner_name = spec.get('owner_name') or grantee or grantor

    # Attempt lightweight STAX 2026 roll match if owner + acreage match a roll row in same section
    acct = spec.get('acct')
    roll_owner = spec.get('roll_owner')
    if not acct and owner_name and twp and rng and sect:
        surname = next((w for w in re.split(r'[^A-Z0-9]+', owner_name.upper()) if len(w) >= 3), None)
        if surname:
            cur.execute("""
                SELECT parcelid, ownername, taxacres
                FROM published_parcels
                WHERE ownername ILIKE %s
                  AND legaldesc ILIKE %s
                LIMIT 10
            """, (f'{surname}%', f'%Sec%{sect}%'))
            cands = cur.fetchall()
            best = []
            target_ac = spec.get('stated_acres') or geom_acres
            for pid, rname, rac in cands:
                if rac and target_ac and abs(float(rac) - float(target_ac)) <= max(0.5, 0.08 * float(target_ac)):
                    best.append((pid, rname))
            if len(best) == 1:
                acct, roll_owner = best[0][0], best[0][1]

    closure_ft = spec.get('closure_ft', stats.get('closure_ft'))
    closure_ratio = spec.get('closure_ratio', stats.get('closure_ratio'))

    cur.execute("""
        INSERT INTO parcels (
            parcel_uid, geom, source_table, document_id, instrument_number, recorded_date,
            book_type, book_page, tract_label, subdivision_name, acct, owner_name,
            grantor, grantee, roll_owner, section, township, range, aliquot,
            stated_acres, closure_ft, closure_ratio, anchor_type, anchor_detail,
            orientation_deg, grid_snapped, confidence, legal_desc, build_method,
            build_notes, calls_json, agent_id
        ) VALUES (
            %s, ST_SetSRID(%s::geometry, 4326), %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s
        )
        ON CONFLICT (parcel_uid) DO UPDATE SET
            geom = EXCLUDED.geom,
            tract_label = EXCLUDED.tract_label,
            subdivision_name = EXCLUDED.subdivision_name,
            acct = COALESCE(EXCLUDED.acct, parcels.acct),
            owner_name = COALESCE(EXCLUDED.owner_name, parcels.owner_name),
            grantor = COALESCE(EXCLUDED.grantor, parcels.grantor),
            grantee = COALESCE(EXCLUDED.grantee, parcels.grantee),
            roll_owner = COALESCE(EXCLUDED.roll_owner, parcels.roll_owner),
            section = EXCLUDED.section,
            township = EXCLUDED.township,
            range = EXCLUDED.range,
            aliquot = EXCLUDED.aliquot,
            stated_acres = EXCLUDED.stated_acres,
            closure_ft = EXCLUDED.closure_ft,
            closure_ratio = EXCLUDED.closure_ratio,
            anchor_type = EXCLUDED.anchor_type,
            anchor_detail = EXCLUDED.anchor_detail,
            orientation_deg = EXCLUDED.orientation_deg,
            grid_snapped = EXCLUDED.grid_snapped,
            confidence = EXCLUDED.confidence,
            is_superseded = false,
            superseded_by = NULL,
            legal_desc = EXCLUDED.legal_desc,
            build_method = EXCLUDED.build_method,
            build_notes = EXCLUDED.build_notes,
            calls_json = EXCLUDED.calls_json,
            agent_id = EXCLUDED.agent_id,
            updated_at = now()
    """, (
        parcel_uid,
        poly_4326.wkb_hex,
        source_table,
        doc_id,
        spec.get('instrument_number') or inst_no,
        spec.get('recorded_date') or rec_dt,
        spec.get('book_type') or btype,
        spec.get('book_page') or bpage,
        tract_label,
        spec.get('subdivision_name'),
        acct,
        roll_owner or owner_name,
        grantor,
        grantee,
        roll_owner,
        sect,
        twp,
        rng,
        spec.get('aliquot') or spec.get('aliquot_chain'),
        spec.get('stated_acres'),
        closure_ft,
        closure_ratio,
        spec.get('anchor_type'),
        spec.get('anchor_detail'),
        spec.get('orientation_deg'),
        snapped_flag,
        spec.get('confidence', 'medium'),
        spec.get('legal_desc'),
        spec.get('build_method', 'cogo_traverse'),
        spec.get('build_notes'),
        json.dumps(spec.get('calls')) if spec.get('calls') is not None else None,
        agent_id,
    ))

    if self_superseded_by and self_superseded_by != parcel_uid:
        cur.execute("""
            UPDATE parcels
            SET is_superseded = true, superseded_by = %s,
                build_notes = COALESCE(build_notes, '') || %s,
                updated_at = now()
            WHERE parcel_uid = %s
        """, (self_superseded_by, f' [superseded by existing {self_superseded_by}]', parcel_uid))

    # Apply chronological parent carve / supersession updates (only when not self-superseded)
    for action, puid, rem_3452 in ([] if self_superseded_by else parent_updates):
        if puid == parcel_uid:
            continue
        if action == 'supersede':
            cur.execute("""
                UPDATE parcels
                SET is_superseded = true, superseded_by = %s,
                    build_notes = COALESCE(build_notes, '') || %s,
                    updated_at = now()
                WHERE parcel_uid = %s
            """, (parcel_uid, f' [superseded by {parcel_uid}]', puid))
        elif action == 'carve_parent' and rem_3452 is not None and not rem_3452.is_empty:
            rem_3452 = collapse_spurious_multipolygon_3452(
                rem_3452,
                allow_multipart=puid.startswith(('PADUS-', 'STATE-')),
            )
            rem_4326 = clean_multipolygon(to_4326(rem_3452), min_area_sqft=1e-12)
            if not rem_4326.is_empty:
                cur.execute("""
                    UPDATE parcels
                    SET geom = ST_SetSRID(%s::geometry, 4326),
                        grid_snapped = false,
                        build_notes = COALESCE(build_notes, '') || %s,
                        updated_at = now()
                    WHERE parcel_uid = %s
                """, (rem_4326.wkb_hex, f' [carved {parcel_uid}]', puid))

    return {
        'parcel_uid': parcel_uid,
        'geom_acres': round(geom_acres, 4),
        'stated_acres': spec.get('stated_acres'),
        'closure_ft': closure_ft,
        'closure_ratio': closure_ratio,
        'grid_snapped': snapped_flag,
        'parent_updates': [(a, u) for a, u, _ in parent_updates],
    }


def write_error_record(cur, spec, agent_id='cli'):
    """Write a troubled/undigitizable parcel or document to parcels_error."""
    source_table = spec['source_table']
    if source_table not in ALLOWED_SOURCE_TABLES:
        raise ValueError(f'Invalid source_table: {source_table}')
    doc_id = str(spec['document_id'])
    tract_label = str(spec.get('tract_label') or 'DOC').strip()
    slug = re.sub(r'[^A-Z0-9]+', '-', tract_label.upper()).strip('-') or 'DOC'
    error_uid = spec.get('error_uid') or f"ERR-{TABLE_PREFIX[source_table]}-{doc_id}-{slug}"

    twp = spec.get('township')
    rng = spec.get('range')
    if twp and rng:
        try:
            twp, rng = normalize_twp_rng(twp, rng)
        except Exception:
            pass
    sect = int(spec['section']) if spec.get('section') is not None else None

    cur.execute(f"""
        SELECT max(instrument_number), min(recorded_date), max(book_type), max(book_page),
               max(grantors::text), max(grantees::text), left(string_agg(ocr_text, E'\\n' ORDER BY page_number), 1000)
        FROM {source_table}
        WHERE geoid = '22091' AND document_id = %s
    """, (doc_id,))
    inst_no, rec_dt, btype, bpage, gr_js, ge_js, ocr_ex = cur.fetchone() or (None,) * 7

    def _first_party(js_txt):
        if not js_txt:
            return None
        names = re.findall(r'"fullName"\s*:\s*"([^"]+)"', js_txt)
        return '; '.join(dict.fromkeys(n.strip() for n in names if n.strip()))[:200] or None

    grantor = spec.get('grantor') or _first_party(gr_js)
    grantee = spec.get('grantee') or _first_party(ge_js)
    owner_name = spec.get('owner_name') or grantee or grantor

    geom_hex = None
    if spec.get('wkt_4326'):
        from shapely import wkt as swkt
        g = clean_multipolygon(swkt.loads(spec['wkt_4326']), min_area_sqft=1e-12)
        if not g.is_empty:
            geom_hex = g.wkb_hex
    elif spec.get('wkt_3452'):
        from shapely import wkt as swkt
        g = clean_multipolygon(to_4326(swkt.loads(spec['wkt_3452'])), min_area_sqft=1e-12)
        if not g.is_empty:
            geom_hex = g.wkb_hex

    cur.execute("""
        INSERT INTO parcels_error (
            error_uid, geom, source_table, document_id, instrument_number, recorded_date,
            book_type, book_page, tract_label, owner_name, grantor, grantee,
            section, township, range, stated_acres, computed_acres, closure_ft,
            error_category, error_detail, calls_json, ocr_excerpt, agent_id
        ) VALUES (
            %s, CASE WHEN %s::text IS NULL THEN NULL ELSE ST_SetSRID(%s::geometry, 4326) END,
            %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s
        )
        ON CONFLICT (error_uid) DO UPDATE SET
            geom = COALESCE(EXCLUDED.geom, parcels_error.geom),
            error_category = EXCLUDED.error_category,
            error_detail = EXCLUDED.error_detail,
            stated_acres = COALESCE(EXCLUDED.stated_acres, parcels_error.stated_acres),
            computed_acres = COALESCE(EXCLUDED.computed_acres, parcels_error.computed_acres),
            closure_ft = COALESCE(EXCLUDED.closure_ft, parcels_error.closure_ft),
            calls_json = COALESCE(EXCLUDED.calls_json, parcels_error.calls_json),
            agent_id = EXCLUDED.agent_id,
            updated_at = now()
    """, (
        error_uid,
        geom_hex, geom_hex,
        source_table,
        doc_id,
        spec.get('instrument_number') or inst_no,
        spec.get('recorded_date') or rec_dt,
        spec.get('book_type') or btype,
        spec.get('book_page') or bpage,
        tract_label,
        owner_name,
        grantor,
        grantee,
        sect,
        twp,
        rng,
        spec.get('stated_acres'),
        spec.get('computed_acres'),
        spec.get('closure_ft'),
        spec.get('error_category', 'trouble_digitizing'),
        spec['error_detail'],
        json.dumps(spec.get('calls')) if spec.get('calls') is not None else None,
        spec.get('ocr_excerpt') or ocr_ex,
        agent_id,
    ))
    return {'error_uid': error_uid, 'error_category': spec.get('error_category', 'trouble_digitizing')}


# ---------------------------------------------------------------------------
# Queue Claim, Image Dump & Context Packet Builder
# ---------------------------------------------------------------------------

_SEC_DETECT_RE = re.compile(
    r'(?:SEC(?:TION|S)?|HR|HEADRIGHT)[.:\s,#-]*(\d{1,3}(?:\s*(?:,|&|AND)\s*\d{1,3})*)'
    r'[^A-Z0-9]{0,35}?T(?:OWNSHIP|WN)?[.:\s-]*0*(\d)\s*([NS])'
    r'[^A-Z0-9]{0,20}?R(?:ANGE|NG)?[.:\s-]*0*(\d)\s*([EW])',
    re.IGNORECASE,
)
_IDX_TWN_RE = re.compile(
    r'SECT(?:ION)?:\s*(\d{1,3})\s+T(?:OWNSHIP|WN):\s*0*(\d)\s*([NS])?\s+RANGE:\s*0*(\d)\s*([EW])?',
    re.IGNORECASE,
)


def detect_candidate_sections(text):
    u = (text or '').upper()
    found = []
    for m in _SEC_DETECT_RE.finditer(u):
        secs = re.findall(r'\d{1,3}', m.group(1))
        twp = f"T0{int(m.group(2))}{m.group(3)}"
        rng = f"R0{int(m.group(4))}{m.group(5)}"
        for s in secs:
            k = (twp, rng, int(s))
            if k not in found and 1 <= int(s) <= 140:
                found.append(k)
    for m in _IDX_TWN_RE.finditer(u):
        s, t, td, r, rd = m.groups()
        twp = f"T0{int(t)}{td or 'S'}"
        rng = f"R0{int(r)}{rd or 'E'}"
        k = (twp, rng, int(s))
        if k not in found and 1 <= int(s) <= 140:
            found.append(k)
    return found[:6]


def inspect_or_dump_doc(cur, source_table, doc_id, page_dir=DEFAULT_PAGE_DIR, dump_images=True):
    """Build complete inspection packet for one document, dumping clean PNGs to scratch."""
    if source_table not in ALLOWED_SOURCE_TABLES:
        raise ValueError(f'Invalid source_table: {source_table}')
    os.makedirs(page_dir, exist_ok=True)
    cur.execute(f"""
        SELECT page_number, total_pages, is_plat_page, page_rule, ink_span,
               instrument_number, recorded_date::text, document_date::text,
               book_type, book_page, description, grantors::text, grantees::text,
               ocr_text, COALESCE(image_data_clean, image_data)
        FROM {source_table}
        WHERE geoid = '22091' AND document_id = %s
        ORDER BY page_number ASC
    """, (str(doc_id),))
    rows = cur.fetchall()
    if not rows:
        return None

    pages = []
    combined_text = []
    meta = None
    for (pno, tpages, is_plat, prule, ink, inst, rdt, ddt, btype, bpage,
         descr, gr_js, ge_js, ocr, img_bytes) in rows:
        if meta is None:
            meta = {
                'source_table': source_table,
                'document_id': str(doc_id),
                'instrument_number': inst,
                'recorded_date': rdt,
                'document_date': ddt,
                'book_type': btype,
                'book_page': bpage,
                'total_pages': tpages,
                'index_description': descr,
                'grantors_raw': gr_js,
                'grantees_raw': ge_js,
            }
            if descr:
                combined_text.append(descr)
        img_path = os.path.join(page_dir, f'{source_table}_{doc_id}_p{pno}.png')
        if dump_images and img_bytes is not None and not os.path.exists(img_path):
            with open(img_path, 'wb') as fh:
                fh.write(bytes(img_bytes))
        if ocr:
            combined_text.append(ocr)
        pages.append({
            'page_number': pno,
            'is_plat_page': is_plat,
            'page_rule': prule,
            'ink_span': round(float(ink), 3) if ink is not None else None,
            'image_path': img_path if img_bytes is not None else None,
            'ocr_text': ocr or '',
        })

    # Check if parcel_export has any prior partial/full digitization of this document
    cur.execute("""
        SELECT landrecid, ownername, taxacres, section, township, range, legaldesc, extras,
               ST_AsText(ST_Transform(geom, 3452))
        FROM parcel_export
        WHERE geoid = '22091'
          AND (extras->>'document_id' = %s OR sourceurl LIKE %s)
          AND geom IS NOT NULL
    """, (str(doc_id), f'%/{doc_id}'))
    prior_hints = []
    for lrid, oname, tac, sec, twp, rng, ldesc, extras, wkt3452 in cur.fetchall():
        prior_hints.append({
            'landrecid': lrid,
            'ownername': oname,
            'taxacres': tac,
            'section': sec,
            'township': twp,
            'range': rng,
            'legaldesc': ldesc,
            'extras': extras,
            'wkt_3452': wkt3452,
        })
        if twp and rng and sec and str(sec).isdigit():
            combined_text.append(f'SEC {sec} T{twp} R{rng}')

    cand_secs = detect_candidate_sections('\n'.join(combined_text))
    sec_contexts = []
    for twp, rng, sect in cand_secs:
        ctx = fetch_section_context(cur, twp, rng, sect)
        if ctx:
            sec_contexts.append(ctx)

    meta['pages'] = pages
    meta['prior_digitization_hints'] = prior_hints
    meta['candidate_sonris_sections'] = sec_contexts
    return meta


def claim_next_batch(cur, agent_id, stage=None, batch_size=3, page_dir=DEFAULT_PAGE_DIR):
    """Atomically claim next oldest pending documents (reclaiming stale >25m claims first)."""
    cur.execute("""
        UPDATE doc_queue
        SET status = 'pending', claimed_by = NULL, claimed_at = NULL
        WHERE status = 'claimed' AND claimed_at < now() - interval '25 minutes'
    """)
    stage_clause = 'AND stage = %s' if stage is not None else ''
    params = [batch_size] if stage is None else [stage, batch_size]
    cur.execute(f"""
        WITH picked AS (
            SELECT queue_id
            FROM doc_queue
            WHERE status = 'pending' {stage_clause}
            ORDER BY queue_id ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE doc_queue q
        SET status = 'claimed', claimed_by = %s, claimed_at = now()
        FROM picked
        WHERE q.queue_id = picked.queue_id
        RETURNING q.queue_id, q.stage, q.source_table, q.document_id
    """, ([agent_id] + params) if False else (params + [agent_id]) if False else
         (([stage, batch_size, agent_id]) if stage is not None else ([batch_size, agent_id])))
    claimed = cur.fetchall()
    claimed.sort(key=lambda r: r[0])
    packets = []
    for qid, stg, stbl, doc_id in claimed:
        pkt = inspect_or_dump_doc(cur, stbl, doc_id, page_dir=page_dir, dump_images=True)
        if pkt is not None:
            pkt['queue_id'] = qid
            pkt['stage'] = stg
            packets.append(pkt)
    return packets


def submit_document_result(cur, payload, agent_id='cli'):
    """Atomically write all digitized parcels and/or error rows for a document and complete its queue row."""
    source_table = payload['source_table']
    doc_id = str(payload['document_id'])
    parcels = payload.get('parcels') or []
    errors = payload.get('errors') or []
    non_parcel_reason = payload.get('non_parcel_reason')

    written_parcels = []
    written_errors = []
    for p in parcels:
        p.setdefault('source_table', source_table)
        p.setdefault('document_id', doc_id)
        written_parcels.append(write_parcel_record(cur, p, agent_id=agent_id))

    for e in errors:
        e.setdefault('source_table', source_table)
        e.setdefault('document_id', doc_id)
        written_errors.append(write_error_record(cur, e, agent_id=agent_id))

    if written_parcels:
        q_status = 'digitized'
    elif non_parcel_reason and not written_errors:
        q_status = 'non_parcel'
    else:
        q_status = 'error'
        if not written_errors:
            written_errors.append(write_error_record(cur, {
                'source_table': source_table,
                'document_id': doc_id,
                'error_category': payload.get('error_category', 'trouble_digitizing'),
                'error_detail': payload.get('notes') or 'No parcel or error detail supplied',
            }, agent_id=agent_id))

    cur.execute("""
        UPDATE doc_queue
        SET status = %s,
            completed_at = now(),
            parcels_written = %s,
            errors_written = %s,
            notes = %s,
            claimed_by = COALESCE(claimed_by, %s)
        WHERE source_table = %s AND document_id = %s
    """, (
        q_status,
        len(written_parcels),
        len(written_errors),
        payload.get('notes') or non_parcel_reason,
        agent_id,
        source_table,
        doc_id,
    ))
    return {
        'source_table': source_table,
        'document_id': doc_id,
        'queue_status': q_status,
        'parcels_written': written_parcels,
        'errors_written': written_errors,
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description='St. Helena Parish digitization COGO & queue helper')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_claim = sub.add_parser('claim', help='Claim next N oldest pending documents and dump PNGs')
    p_claim.add_argument('--agent', required=True)
    p_claim.add_argument('--stage', type=int, default=None)
    p_claim.add_argument('--batch', type=int, default=3)

    p_insp = sub.add_parser('inspect', help='Inspect a specific document without changing queue status')
    p_insp.add_argument('--table', required=True)
    p_insp.add_argument('--doc', required=True)

    p_sec = sub.add_parser('section', help='Get SONRIS section corners, edges, roads, and existing parcels')
    p_sec.add_argument('--twp', required=True)
    p_sec.add_argument('--rng', required=True)
    p_sec.add_argument('--sec', type=int, required=True)

    p_test = sub.add_parser('dry-traverse', help='Test a traverse JSON spec without writing to DB')
    p_test.add_argument('--spec-json', required=True, help='Inline JSON or @/path/to/spec.json')

    p_sub = sub.add_parser('submit', help='Submit digitized parcels / errors for one document')
    p_sub.add_argument('--agent', required=True)
    p_sub.add_argument('--json', required=True, help='Inline JSON or @/path/to/payload.json')

    p_stat = sub.add_parser('status', help='Print overall St. Helena digitization progress')
    sub.add_parser('seed-padus', help='Seed compact PAD-US and SONRIS state land parcels')
    p_rec = sub.add_parser(
        'reconcile-overlaps',
        help='Chronologically carve older active parcels by newer subsets/subdivisions/partitions',
    )
    p_rec.add_argument('--dry-run', action='store_true')
    p_rec.add_argument('--backup', default=None, help='Path to write pre-update active-parcel backup (required to apply)')
    p_rec.add_argument('--quiet', action='store_true')

    args = ap.parse_args()

    def _load_json_arg(val):
        if val.startswith('@'):
            with open(val[1:], encoding='utf-8') as fh:
                return json.load(fh)
        return json.loads(val)

    conn = get_conn()
    try:
        cur = conn.cursor()
        if args.cmd == 'claim':
            pkts = claim_next_batch(cur, agent_id=args.agent, stage=args.stage, batch_size=args.batch)
            conn.commit()
            print(json.dumps({'claimed_count': len(pkts), 'documents': pkts}, indent=2, default=str))
        elif args.cmd == 'inspect':
            pkt = inspect_or_dump_doc(cur, args.table, args.doc)
            print(json.dumps(pkt, indent=2, default=str))
        elif args.cmd == 'section':
            ctx = fetch_section_context(cur, args.twp, args.rng, args.sec)
            print(json.dumps(ctx, indent=2, default=str))
        elif args.cmd == 'dry-traverse':
            spec = _load_json_arg(args.spec_json)
            twp, rng = spec.get('township'), spec.get('range')
            if twp and rng:
                twp, rng = normalize_twp_rng(twp, rng)
            sect = int(spec['section']) if spec.get('section') is not None else None
            poly, st = build_spec_polygon_3452(cur, spec, twp, rng, sect)
            out = {**st, 'computed_acres': round(poly.area / SQFT_PER_ACRE, 4) if not poly.is_empty else 0.0,
                   'bounds_3452': [round(v, 2) for v in poly.bounds] if not poly.is_empty else None}
            if spec.get('stated_acres'):
                out['stated_acres'] = spec['stated_acres']
                out['acres_diff_pct'] = round(100.0 * (out['computed_acres'] / float(spec['stated_acres']) - 1.0), 2)
            print(json.dumps(out, indent=2, default=str))
        elif args.cmd == 'submit':
            payload = _load_json_arg(args.json)
            res = submit_document_result(cur, payload, agent_id=args.agent)
            conn.commit()
            print(json.dumps(res, indent=2))
        elif args.cmd == 'seed-padus':
            uids = seed_padus_and_state_parcels(cur)
            conn.commit()
            print(json.dumps({'seeded_count': len(uids), 'parcel_uids': uids}, indent=2))
        elif args.cmd == 'reconcile-overlaps':
            res = reconcile_active_overlaps(
                cur,
                dry_run=args.dry_run,
                backup_path=args.backup,
                log=None if args.quiet else print,
            )
            if not args.dry_run:
                conn.commit()
            summary = {
                k: v for k, v in res.items()
                if k not in ('superseded', 'changed', 'residual_pairs')
            }
            print(json.dumps(summary, indent=2, default=str))
        elif args.cmd == 'status':
            cur.execute("""
                SELECT stage, source_table,
                       count(*) AS total,
                       count(*) FILTER (WHERE status = 'pending') AS pending,
                       count(*) FILTER (WHERE status = 'claimed') AS claimed,
                       count(*) FILTER (WHERE status = 'digitized') AS digitized,
                       count(*) FILTER (WHERE status = 'error') AS err_docs,
                       count(*) FILTER (WHERE status = 'non_parcel') AS non_parcel
                FROM doc_queue
                GROUP BY stage, source_table
                ORDER BY stage, min(queue_id)
            """)
            rows = [
                dict(zip(['stage', 'source_table', 'total', 'pending', 'claimed', 'digitized', 'err_docs', 'non_parcel'], r))
                for r in cur.fetchall()
            ]
            cur.execute("""
                SELECT count(*) AS total_parcels,
                       count(*) FILTER (WHERE NOT is_superseded) AS active_parcels,
                       count(*) FILTER (WHERE is_superseded) AS superseded_parcels,
                       round(coalesce(sum(geom_acres) FILTER (WHERE NOT is_superseded), 0)::numeric, 2) AS active_acres
                FROM parcels
            """)
            p_tot, p_act, p_sup, p_ac = cur.fetchone()
            cur.execute("SELECT count(*) FROM parcels_error")
            e_tot = cur.fetchone()[0]
            print(json.dumps({
                'parcels_total': p_tot,
                'parcels_active': p_act,
                'parcels_superseded': p_sup,
                'active_acres': float(p_ac),
                'error_rows': e_tot,
                'queue_by_table': rows,
            }, indent=2))
    finally:
        conn.close()


if __name__ == '__main__':
    main()
