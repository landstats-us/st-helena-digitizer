"""Section-aware orthogonal grid regularizer, SONRIS section-line snapper, collinear face
de-staircaser, shared-wall gap closer, and T-junction vertex noder for parcels
in EPSG:3452 (NAD83 / Louisiana South ftUS).

Key geometric invariants:
1. Exact SONRIS section orientation (no sign inversion):
   - In EPSG:3452, clockwise azimuth from +Y (Grid North) is `az = degrees(atan2(dx, dy))`.
   - An edge tilted clockwise by `theta_deg` from +Y/Grid-East becomes exact horizontal/vertical
     when rotated COUNTER-CLOCKWISE by `+theta_deg` (`shapely.affinity.rotate(g, +theta_deg)`),
     and returns to the exact SONRIS section frame via `rotate(g_rot, -theta_deg)`.
2. Direct SONRIS section-line boundary locking:
   - Vertices and edges near (`<= 28 ft` for surveyed parcels, `<= 45 ft` for PAD-US tracts) and
     nearly parallel (`<= 5.0 deg`) to a SONRIS section line (`sections_ref`)
     project directly onto the SONRIS section boundary so parcels bordering the section grid
     align flush with SONRIS MapServer/13.
3. Multi-parcel collinear face & shared-wall clustering (no staircase jaggedness or tiny gaps):
   - Instead of flattening each parcel independently around its own centroid (which turns a row
     of adjacent lots along a slightly angled line into a sawtooth staircase), all horizontal
     and vertical edges of neighboring parcels in the section's orthogonal frame are clustered
     jointly so:
       (a) collinear North/South or East/West faces across adjacent lots lock to ONE continuous
           straight line, and
       (b) facing parallel walls across adjacent parcels within `<= 22 ft` (not crossing a TIGER
           public road centerline) weld to ONE shared wall with zero awkward sliver gaps.
4. Planar T-junction vertex noding before transforming back to EPSG:4326.
"""
import argparse
import json
import math
import os
from collections import defaultdict

from shapely import wkb
from shapely.affinity import rotate
from shapely.geometry import LineString, MultiPolygon, Point, Polygon
from shapely.ops import nearest_points, snap, unary_union
from shapely.strtree import STRtree

from .sthelena_cogo import (
    SQFT_PER_ACRE,
    analyze_section_3452,
    clean_multipolygon,
    collapse_spurious_multipolygon_3452,
    get_conn,
    to_4326,
)

CONF_PRIO = {'high': 0, 'medium': 1, 'low': 2}
TABLE_PRIO = {
    'plats': 0,
    'corrections': 0,
    'sonris_state_land': 0,
    'partitions': 1,
    'right_of_way_pdf': 1,
    'padus': 1,
    'deed_pdf': 2,
    'deeds': 2,
}


def merge_collinear_ring_coords(coords, max_angle_deg=0.35, max_sag_ft=0.5):
    """Remove redundant near-collinear interior vertices AND micro-spike/hairpin comb teeth along parcel walls.

    Keep the angle/sag tolerances tight so smooth surveyed arcs (e.g. R~990 ft highway curves with
    ~1 deg deflection per vertex and tiny sagitta) are preserved instead of collapsing to chords.
    """
    pts = list(coords)[:-1]
    if len(pts) <= 3:
        return coords
    changed = True
    while changed and len(pts) > 3:
        changed = False
        out = []
        n = len(pts)
        for i in range(n):
            p_prev = pts[(i - 1) % n]
            p_cur = pts[i]
            p_next = pts[(i + 1) % n]
            L1 = math.hypot(p_cur[0] - p_prev[0], p_cur[1] - p_prev[1])
            L2 = math.hypot(p_next[0] - p_cur[0], p_next[1] - p_cur[1])
            chord = math.hypot(p_next[0] - p_prev[0], p_next[1] - p_prev[1])
            if L1 < 0.75:
                changed = True
                continue
            if L2 < 0.75:
                out.append(p_cur)
                continue
            # Remove narrow comb-tooth spikes/notches created by repeated vertex snapping
            if (L1 <= 16.0 or L2 <= 16.0) and chord < 0.45 * (L1 + L2):
                changed = True
                continue
            a1 = math.degrees(math.atan2(p_cur[1] - p_prev[1], p_cur[0] - p_prev[0]))
            a2 = math.degrees(math.atan2(p_next[1] - p_cur[1], p_next[0] - p_cur[0]))
            da = abs((a2 - a1 + 180.0) % 360.0 - 180.0)
            sag = LineString([p_prev, p_next]).distance(Point(p_cur))
            if da <= max_angle_deg and sag <= max_sag_ft:
                changed = True
                continue
            if da <= 0.75 and sag <= 1.0 and (L1 <= 18.0 or L2 <= 18.0):
                changed = True
                continue
            out.append(p_cur)
        if len(out) >= 3:
            pts = out
        else:
            break
    return pts + [pts[0]]


def despike_polygon_3452(poly):
    """Strip micro-comb vertices and ratcheted T-junction jags while keeping true parcel corners intact."""
    poly = clean_multipolygon(poly)
    if poly.is_empty:
        return poly
    out_polys = []
    for p in poly.geoms:
        # Do not run shapely simplify here: even a 0.6 ft tolerance collapses smooth surveyed
        # highway arcs whose individual vertex sagitta is only a few hundredths of a foot.
        p_s = p
        ext = merge_collinear_ring_coords(list(p_s.exterior.coords), max_angle_deg=0.5, max_sag_ft=0.75)
        if len(ext) < 4:
            continue
        holes = []
        for h in p_s.interiors:
            hc = merge_collinear_ring_coords(list(h.coords), max_angle_deg=0.5, max_sag_ft=0.75)
            if len(hc) >= 4:
                holes.append(hc)
        cand = clean_multipolygon(Polygon(ext, holes))
        if not cand.is_empty:
            out_polys.append(cand)
    return clean_multipolygon(unary_union(out_polys)) if out_polys else poly


def snap_ring_to_reference_segments(coords, ref_lines, max_dist_ft=28.0, max_angle_deg=5.5):
    """Project vertices of edges that run nearly parallel and close to a reference line (e.g. SONRIS
    section boundary) directly onto that reference line so border edges sit flush on the section grid.
    """
    if not ref_lines or len(coords) < 4:
        return coords
    pts = [list(p) for p in coords[:-1]]
    n = len(pts)
    for i in range(n):
        j = (i + 1) % n
        x1, y1 = pts[i]
        x2, y2 = pts[j]
        L = math.hypot(x2 - x1, y2 - y1)
        if L < 15.0:
            continue
        ang_e = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
        mid = Point(0.5 * (x1 + x2), 0.5 * (y1 + y2))
        best_seg = None
        best_d = max_dist_ft
        for seg, ang_r in ref_lines:
            d_mid = seg.distance(mid)
            if d_mid > best_d:
                continue
            da = abs(ang_e - ang_r)
            da = min(da, 180.0 - da)
            if da <= max_angle_deg:
                # Both endpoints must also be reasonably close or project near the segment
                if seg.distance(Point(x1, y1)) <= max_dist_ft * 1.35 and seg.distance(Point(x2, y2)) <= max_dist_ft * 1.35:
                    best_d = d_mid
                    best_seg = seg
        if best_seg is not None:
            p1_proj = nearest_points(best_seg, Point(pts[i][0], pts[i][1]))[0]
            p2_proj = nearest_points(best_seg, Point(pts[j][0], pts[j][1]))[0]
            pts[i] = [p1_proj.x, p1_proj.y]
            pts[j] = [p2_proj.x, p2_proj.y]
    return pts + [pts[0]]


def cluster_and_regularize_group(poly_map, theta_deg, sec_boundary=None, road_union=None,
                                 max_tilt_deg=4.5, weld_tol_ft=20.0, sec_snap_ft=28.0):
    """Jointly regularize and weld a group of parcels sharing a section/local orthogonal frame:
    - Rotates by +theta_deg (CCW) around a single shared group origin so clockwise-tilted SONRIS
      section edges become exact X/Y axes (0 deg / 90 deg).
    - Clusters all near-horizontal and near-vertical edges across ALL parcels + SONRIS section
      edges simultaneously so collinear North/South faces never stair-step and facing neighbor
      walls close tiny gaps to 0.00 ft.
    - Rotates back by -theta_deg around the same shared origin.
    """
    if not poly_map:
        return {}

    all_geoms = list(poly_map.values())
    u_bounds = unary_union(all_geoms).bounds
    origin = (0.5 * (u_bounds[0] + u_bounds[2]), 0.5 * (u_bounds[1] + u_bounds[3]))

    # Extract SONRIS section reference segments (both in original 3452 and in rotated frame)
    sec_segs_orig = []
    sec_h_anchors = []  # (y_coord, x_min, x_max)
    sec_v_anchors = []  # (x_coord, y_min, y_max)
    if sec_boundary is not None and not sec_boundary.is_empty:
        lines = [sec_boundary] if sec_boundary.geom_type == 'LineString' else list(getattr(sec_boundary, 'geoms', []))
        for ls in lines:
            cs = list(ls.coords)
            for k in range(len(cs) - 1):
                L = math.hypot(cs[k + 1][0] - cs[k][0], cs[k + 1][1] - cs[k][1])
                if L >= 30.0:
                    seg = LineString([cs[k], cs[k + 1]])
                    ang = math.degrees(math.atan2(cs[k + 1][1] - cs[k][1], cs[k + 1][0] - cs[k][0])) % 180.0
                    sec_segs_orig.append((seg, ang))
        rot_sec = rotate(sec_boundary, +theta_deg, origin=origin)
        rlines = [rot_sec] if rot_sec.geom_type == 'LineString' else list(getattr(rot_sec, 'geoms', []))
        for ls in rlines:
            cs = list(ls.coords)
            for k in range(len(cs) - 1):
                x1, y1 = cs[k]
                x2, y2 = cs[k + 1]
                L = math.hypot(x2 - x1, y2 - y1)
                if L < 40.0:
                    continue
                ang = abs(math.degrees(math.atan2(y2 - y1, x2 - x1)))
                if min(ang, abs(180.0 - ang)) <= max_tilt_deg:
                    sec_h_anchors.append((0.5 * (y1 + y2), min(x1, x2), max(x1, x2)))
                elif abs(ang - 90.0) <= max_tilt_deg:
                    sec_v_anchors.append((0.5 * (x1, x2) if False else 0.5 * (x1 + x2), min(y1, y2), max(y1, y2)))

    rot_roads = rotate(road_union, +theta_deg, origin=origin) if (road_union is not None and not road_union.is_empty) else None

    # Prepare rotated exterior rings for each polygon part
    # ring_records: list of (uid, part_idx, pts_list, holes_rot, orig_part_area, is_padus)
    ring_records = []
    h_edges = []  # dict: rec_idx, v1, v2, coord (y), smin (xmin), smax (xmax), length, weight
    v_edges = []  # dict: rec_idx, v1, v2, coord (x), smin (ymin), smax (ymax), length, weight

    for uid, mp in poly_map.items():
        is_padus = uid.startswith('PADUS-')
        snap_d = 45.0 if is_padus else sec_snap_ft
        parts = list(mp.geoms) if mp.geom_type == 'MultiPolygon' else [mp]
        for p_idx, part in enumerate(parts):
            c_merged = merge_collinear_ring_coords(list(part.exterior.coords))
            if sec_segs_orig:
                c_merged = snap_ring_to_reference_segments(c_merged, sec_segs_orig, max_dist_ft=snap_d, max_angle_deg=5.5)
            p_pre = Polygon(c_merged, [ list(h.coords) for h in part.interiors ])
            if not p_pre.is_valid or p_pre.is_empty:
                p_pre = part
            p_rot = rotate(p_pre, +theta_deg, origin=origin)
            if p_rot.geom_type == 'MultiPolygon':
                p_rot = max(p_rot.geoms, key=lambda x: x.area)
            pts = [list(c) for c in list(p_rot.exterior.coords)[:-1]]
            holes = [list(h.coords) for h in p_rot.interiors]
            rec_idx = len(ring_records)
            ring_records.append([uid, p_idx, pts, holes, part.area, is_padus])

            n = len(pts)
            for i in range(n):
                j = (i + 1) % n
                x1, y1 = pts[i]
                x2, y2 = pts[j]
                dx, dy = x2 - x1, y2 - y1
                L = math.hypot(dx, dy)
                if L < 8.0:
                    continue
                ang = abs(math.degrees(math.atan2(dy, dx)))
                w = L * (0.25 if is_padus else 1.0)
                if min(ang, abs(180.0 - ang)) <= max_tilt_deg:
                    h_edges.append({
                        'rec': rec_idx, 'i': i, 'j': j,
                        'coord': 0.5 * (y1 + y2),
                        'smin': min(x1, x2), 'smax': max(x1, x2),
                        'len': L, 'w': w,
                    })
                elif abs(ang - 90.0) <= max_tilt_deg:
                    v_edges.append({
                        'rec': rec_idx, 'i': i, 'j': j,
                        'coord': 0.5 * (x1 + x2),
                        'smin': min(y1, y2), 'smax': max(y1, y2),
                        'len': L, 'w': w,
                    })

    def _cluster_axis_edges(edges, sec_anchors, is_horizontal):
        """Union-find cluster parallel edges that either overlap in span or touch end-to-end
        (collinear multi-lot walls!) within weld_tol_ft, without crossing a public road centerline.
        """
        m = len(edges)
        if m == 0:
            return
        parent = list(range(m))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        for a in range(m):
            ea = edges[a]
            for b in range(a + 1, m):
                eb = edges[b]
                if abs(ea['coord'] - eb['coord']) > weld_tol_ft:
                    continue
                # Span overlap or collinear end-to-end touch (within 25 ft)
                span_gap = max(ea['smin'], eb['smin']) - min(ea['smax'], eb['smax'])
                if span_gap > 25.0:
                    continue
                # Never weld two walls across a public road right-of-way!
                if rot_roads is not None and abs(ea['coord'] - eb['coord']) > 2.5:
                    s_mid = 0.5 * (max(ea['smin'], eb['smin']) + min(ea['smax'], eb['smax']))
                    if is_horizontal:
                        bridge = LineString([(s_mid, ea['coord']), (s_mid, eb['coord'])])
                    else:
                        bridge = LineString([(ea['coord'], s_mid), (eb['coord'], s_mid)])
                    if bridge.intersects(rot_roads):
                        continue
                union(a, b)

        groups = defaultdict(list)
        for idx in range(m):
            groups[find(idx)].append(edges[idx])

        for grp in groups.values():
            w_sum = sum(e['w'] for e in grp)
            target = sum(e['coord'] * e['w'] for e in grp) / max(w_sum, 1e-6)
            g_smin = min(e['smin'] for e in grp)
            g_smax = max(e['smax'] for e in grp)
            # If a SONRIS section boundary anchor aligns within sec_snap_ft, lock directly to SONRIS!
            best_sec = None
            best_d = sec_snap_ft
            for sc, s0, s1 in sec_anchors:
                if max(g_smin, s0) - min(g_smax, s1) <= 35.0:
                    d = abs(target - sc)
                    if d <= best_d:
                        best_d = d
                        best_sec = sc
            if best_sec is not None:
                target = best_sec
            for e in grp:
                pts = ring_records[e['rec']][2]
                if is_horizontal:
                    pts[e['i']][1] = target
                    pts[e['j']][1] = target
                else:
                    pts[e['i']][0] = target
                    pts[e['j']][0] = target

    _cluster_axis_edges(h_edges, sec_h_anchors, is_horizontal=True)
    _cluster_axis_edges(v_edges, sec_v_anchors, is_horizontal=False)

    # Reconstruct polygons in original EPSG:3452 frame (-theta_deg)
    by_uid = defaultdict(list)
    for uid, p_idx, pts, holes, orig_area, is_padus in ring_records:
        cand_rot = Polygon(pts + [pts[0]], holes)
        if not cand_rot.is_valid:
            cand_rot = clean_multipolygon(cand_rot)
        tol_frac = 0.12 if is_padus else 0.07
        if cand_rot.is_empty or abs(cand_rot.area - orig_area) > max(tol_frac * orig_area, 1500.0):
            # Fallback to original part if regularization altered area excessively
            parts = list(poly_map[uid].geoms) if poly_map[uid].geom_type == 'MultiPolygon' else [poly_map[uid]]
            by_uid[uid].append(parts[p_idx])
        else:
            back = rotate(cand_rot, -theta_deg, origin=origin)
            by_uid[uid].append(back)

    out = {}
    for uid, plist in by_uid.items():
        g = clean_multipolygon(unary_union(plist))
        out[uid] = g if not g.is_empty else poly_map[uid]
    return out


def close_adjacent_vertex_gaps(geoms_dict, road_union=None, snap_ft=14.0):
    """Snap nearby vertices/edges across adjacent parcels (<= snap_ft) when no road separates them."""
    uids = list(geoms_dict.keys())
    if len(uids) <= 1:
        return geoms_dict
    items = [geoms_dict[u] for u in uids]
    tree = STRtree(items)
    out = {}
    for idx, uid in enumerate(uids):
        g = items[idx]
        cand_idxs = tree.query(g.buffer(snap_ft * 1.5))
        nbr_bounds = []
        for j in cand_idxs:
            if j == idx:
                continue
            ng = items[j]
            d = g.distance(ng)
            if d <= snap_ft:
                if d > 1.5 and road_union is not None and not road_union.is_empty:
                    p1, p2 = nearest_points(g, ng)
                    if LineString([p1, p2]).intersects(road_union):
                        continue
                nbr_bounds.append(ng.boundary)
        if nbr_bounds:
            sn = clean_multipolygon(snap(g, unary_union(nbr_bounds), snap_ft))
            if not sn.is_empty and abs(sn.area - g.area) <= max(0.06 * g.area, 1200.0):
                g = sn
        out[uid] = g
    return out


def insert_tjunction_vertices(geoms_dict, tol_ft=0.5):
    """Insert neighbor vertices lying within tol_ft of an edge so touching parcels share exact nodes."""
    uids = list(geoms_dict.keys())
    if len(uids) <= 1:
        return geoms_dict
    items = [geoms_dict[u] for u in uids]
    tree = STRtree(items)
    out = {}
    for idx, uid in enumerate(uids):
        g = items[idx]
        cand_idxs = tree.query(g.buffer(tol_ft * 2.0))
        nbr_pts = []
        for j in cand_idxs:
            if j == idx:
                continue
            ng = items[j]
            if g.distance(ng) <= tol_ft * 2.0:
                nbr_pts.append(ng.boundary)
        if nbr_pts:
            snapped = clean_multipolygon(snap(g, unary_union(nbr_pts), tol_ft))
            out[uid] = snapped if not snapped.is_empty else g
        else:
            out[uid] = g
    return out


def run_grid_fit(section_filter=None, dry_run=False, refresh_padus=False):
    """Jointly align parcels to SONRIS section grids, de-staircase collinear faces, close non-road
    gaps between adjacent parcels, resolve duplicate/parent overlaps safely, and node T-junctions.
    """
    conn = get_conn()
    try:
        cur = conn.cursor()

        if refresh_padus and not dry_run:
            cur.execute("DELETE FROM parcels WHERE source_table = 'padus'")
            from .sthelena_cogo import seed_padus_and_state_parcels
            seed_padus_and_state_parcels(cur)

        # Load SONRIS section geometries and exact dominant orthogonal skews
        cur.execute("""
            SELECT twp, rng, sect, ST_AsBinary(geom_3452)
            FROM sections_ref
        """)
        sec_geoms = {}
        sec_skews = {}
        for twp, rng, sect, swkb in cur.fetchall():
            sg = wkb.loads(bytes(swkb))
            sec_geoms[(twp, rng, sect)] = sg
            info = analyze_section_3452(sg)
            sec_skews[(twp, rng, sect)] = info['dominant_skew_deg']

        # Load TIGER public road centerlines in EPSG:3452 so we never weld across a public road
        cur.execute("""
            SELECT ST_AsBinary(ST_Union(ST_Transform(the_geom, 3452)))
            FROM tiger.edges
            WHERE statefp = '22' AND countyfp = '091' AND roadflg = 'Y'
        """)
        r_road = cur.fetchone()
        road_union = wkb.loads(bytes(r_road[0])) if (r_road and r_road[0]) else None

        where_sql = 'WHERE NOT is_superseded'
        params = []
        if section_filter:
            twp_f, rng_f, sec_f = section_filter
            where_sql += ' AND township = %s AND range = %s AND section = %s'
            params.extend([twp_f, rng_f, int(sec_f)])

        cur.execute(f"""
            SELECT parcel_uid, source_table, recorded_date, confidence,
                   township, range, section, stated_acres,
                   ST_AsBinary(ST_Transform(geom, 3452))
            FROM parcels
            {where_sql}
            ORDER BY recorded_date ASC NULLS LAST, parcel_uid ASC
        """, params)
        rows = cur.fetchall()
        if not rows:
            return {'checked': 0, 'updated': 0, 'overlaps_resolved': 0}

        by_sec = defaultdict(dict)
        meta = {}
        for puid, stbl, rdt, conf, twp, rng, sect, sac, gwkb in rows:
            g = despike_polygon_3452(wkb.loads(bytes(gwkb)))
            if g.is_empty:
                continue
            trs = (twp, rng, sect)
            by_sec[trs][puid] = g
            meta[puid] = {
                'source_table': stbl,
                'recorded_date': rdt,
                'confidence': conf or 'medium',
                'trs': trs,
                'stated_acres': sac,
                'orig_area': g.area,
            }

        # Step 1: Section-by-section joint orthogonal regularization, collinear face de-staircasing,
        #         and SONRIS section-line boundary snapping
        geoms = {}
        all_sonris_boundaries = unary_union([sg.boundary for sg in sec_geoms.values()]) if sec_geoms else None
        for trs, pmap in by_sec.items():
            sgeom = sec_geoms.get(trs)
            theta = sec_skews.get(trs, 0.0)
            # Irregular Spanish/British headrights (Sec >= 37) often have 30-55 deg diagonal outer
            # lines while interior lots use cardinal bearings; never tilt cardinal lots to a diagonal headright.
            if abs(theta) > 2.2:
                theta = 0.0
            # For multi-section PADUS parcels, include all intersecting SONRIS section boundaries
            local_sec_bound = sgeom.boundary if sgeom is not None else None
            if any(u.startswith('PADUS-') for u in pmap) and all_sonris_boundaries is not None:
                grp_env = unary_union(list(pmap.values())).buffer(60.0)
                local_sec_bound = all_sonris_boundaries.intersection(grp_env)
            local_roads = road_union.intersection(unary_union(list(pmap.values())).buffer(60.0)) if road_union else None
            reg_map = cluster_and_regularize_group(
                pmap,
                theta_deg=theta,
                sec_boundary=local_sec_bound,
                road_union=local_roads,
                max_tilt_deg=3.2,
                weld_tol_ft=8.0,
                sec_snap_ft=20.0,
            )
            geoms.update(reg_map)

        # Step 2: Close remaining tiny adjacent corner gaps (<= 3.0 ft, non-road) without comb-tooth snapping
        geoms = close_adjacent_vertex_gaps(geoms, road_union=road_union, snap_ft=3.0)
        geoms = {u: despike_polygon_3452(g) for u, g in geoms.items()}

        # Step 3: Safe overlap resolution (never shredding peer parcels into sub-acre shards)
        uids = list(geoms.keys())
        tree = STRtree([geoms[u] for u in uids])
        overlaps_resolved = 0

        def _eff_ord(m):
            if m['recorded_date']:
                return m['recorded_date'].toordinal()
            if m['source_table'] in ('padus', 'sonris_state_land'):
                return 738886  # 2024-01-01
            return 0

        def _prio_tuple(u):
            m = meta[u]
            neg_ord = -_eff_ord(m)
            # Always respect chronological supersession first across recorded land instruments
            # so a newer recorded plat/partition/deed is never carved by a decades-older parent!
            is_bg = 1 if m['source_table'] in ('padus', 'sonris_state_land') else 0
            return (
                is_bg,
                neg_ord,
                TABLE_PRIO.get(m['source_table'], 3),
                CONF_PRIO.get(m['confidence'], 2),
                u,
            )

        ordered_uids = sorted(uids, key=_prio_tuple)
        pre_step3_geoms = dict(geoms)
        kept_geoms = {}
        superseded_uids = []

        for u in ordered_uids:
            g = geoms[u]
            if g.is_empty:
                continue
            cand_idxs = tree.query(g.buffer(15.0))
            for idx in cand_idxs:
                v = uids[idx]
                if v == u or v not in kept_geoms:
                    continue
                vg = kept_geoms[v]
                if g.intersects(vg):
                    ix = g.intersection(vg)
                    if ix.area > 4.0:
                        frac_g = ix.area / max(g.area, 1.0)
                        frac_v = ix.area / max(vg.area, 1.0)
                        if frac_g >= 0.55 and frac_v >= 0.45:
                            g = Polygon()
                            superseded_uids.append((u, v))
                            overlaps_resolved += 1
                            break
                        elif frac_v >= 0.78 and g.area >= 1.75 * vg.area:
                            rem = clean_multipolygon(g.difference(vg), min_area_sqft=200.0)
                            overlaps_resolved += 1
                            if rem.is_empty or rem.area < 0.05 * g.area:
                                g = Polygon()
                                superseded_uids.append((u, v))
                                break
                            g = rem
                        elif frac_g >= 0.78 and vg.area >= 1.75 * g.area and _eff_ord(meta[u]) > _eff_ord(meta[v]):
                            rem_v = clean_multipolygon(vg.difference(g), min_area_sqft=200.0)
                            if not rem_v.is_empty and rem_v.area >= 0.05 * vg.area:
                                kept_geoms[v] = rem_v
                                overlaps_resolved += 1
                        elif _eff_ord(meta[v]) > _eff_ord(meta[u]) and ix.area > 25.0:
                            # Older historical parcel overlapping a newer parcel (including across multiple newer children!)
                            rem = clean_multipolygon(g.difference(vg), min_area_sqft=400.0)
                            if not meta[u]['source_table'] in ('padus', 'sonris_state_land'):
                                rem = collapse_spurious_multipolygon_3452(rem, allow_multipart=False)
                            overlaps_resolved += 1
                            if rem.is_empty or rem.area < max(0.08 * meta[u]['orig_area'], 0.12 * SQFT_PER_ACRE):
                                g = Polygon()
                                superseded_uids.append((u, v))
                                break
                            g = rem
                        elif frac_g <= 0.14 and ix.area <= 0.75 * SQFT_PER_ACRE:
                            rem = clean_multipolygon(g.difference(vg), min_area_sqft=400.0)
                            if not rem.is_empty:
                                g = collapse_spurious_multipolygon_3452(
                                    rem,
                                    allow_multipart=(meta[u]['source_table'] in ('padus', 'sonris_state_land')),
                                )
                                overlaps_resolved += 1
                        elif meta[u]['source_table'] == 'padus' and _eff_ord(meta[v]) >= 737425:
                            rem = clean_multipolygon(g.difference(vg), min_area_sqft=400.0)
                            g = rem if not rem.is_empty else Polygon()
                            overlaps_resolved += 1
            if not g.is_empty:
                g = collapse_spurious_multipolygon_3452(
                    g,
                    allow_multipart=(meta[u]['source_table'] in ('padus', 'sonris_state_land')),
                )
            if not g.is_empty:
                kept_geoms[u] = g

        # Safety net: never silently lose a substantial portion of a parcel unless a newer active
        # parcel actually covers the missing area. Protects against transient/mis-anchored overlaps
        # and over-aggressive multipart collapsing halving valid lots.
        superseded_set = {su for su, _ in superseded_uids}
        guard_restored = 0
        for u, g in list(kept_geoms.items()):
            if u in superseded_set or meta[u]['source_table'] in ('padus', 'sonris_state_land'):
                continue
            pre = pre_step3_geoms.get(u)
            if pre is None or pre.is_empty or pre.area <= 0:
                continue
            if g.area >= 0.70 * pre.area:
                continue
            my_ord = _eff_ord(meta[u])
            newer_overlap = 0.0
            for v, vg in kept_geoms.items():
                if v == u or _eff_ord(meta[v]) <= my_ord:
                    continue
                if g.intersects(vg) or pre.intersects(vg):
                    newer_overlap += pre.intersection(vg).area
            if newer_overlap < 0.15 * pre.area:
                kept_geoms[u] = pre
                guard_restored += 1

        # Step 4: Insert planar T-junction vertices in EPSG:3452 so adjacent edges share exact nodes
        kept_geoms = insert_tjunction_vertices(kept_geoms, tol_ft=0.5)

        updated = 0
        if not dry_run:
            for u, by_v in superseded_uids:
                cur.execute("""
                    UPDATE parcels
                    SET is_superseded = true, superseded_by = %s, updated_at = now()
                    WHERE parcel_uid = %s
                """, (by_v, u))
                updated += 1
            for u, g3452 in kept_geoms.items():
                g4326 = clean_multipolygon(to_4326(g3452), min_area_sqft=1e-12)
                if g4326.is_empty:
                    continue
                cur.execute("""
                    UPDATE parcels
                    SET geom = ST_SetSRID(%s::geometry, 4326),
                        grid_snapped = true,
                        updated_at = now()
                    WHERE parcel_uid = %s
                """, (g4326.wkb_hex, u))
                updated += 1
            conn.commit()

        return {
            'checked': len(rows),
            'active_kept': len(kept_geoms),
            'superseded_dups': len(superseded_uids),
            'overlaps_resolved': overlaps_resolved,
            'guard_restored': guard_restored,
            'updated': updated,
        }
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(description='Regularize and grid-fit parcels')
    ap.add_argument('--twp', default=None)
    ap.add_argument('--rng', default=None)
    ap.add_argument('--sec', type=int, default=None)
    ap.add_argument('--refresh-padus', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    sfilt = (args.twp, args.rng, args.sec) if (args.twp and args.rng and args.sec) else None
    print(json.dumps(run_grid_fit(section_filter=sfilt, dry_run=args.dry_run, refresh_padus=args.refresh_padus), indent=2))


if __name__ == '__main__':
    main()
