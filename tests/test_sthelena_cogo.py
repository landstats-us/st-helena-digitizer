import math
from shapely.geometry import box

from src.sthelena_plss.sthelena_cogo import (
    SQFT_PER_ACRE,
    _is_subset_or_partition_overlap,
    _should_supersede_old,
    analyze_section_3452,
    build_aliquot_3452,
    build_traverse_polygon,
    collapse_spurious_multipolygon_3452,
    parse_bearing_az,
    parse_distance_ft,
    snap_and_integrate_parcel_3452,
)


def test_parse_bearing_and_distance():
    assert abs(parse_bearing_az("N 89°38'36\" W") - (360.0 - (89 + 38 / 60 + 36 / 3600))) < 1e-6
    assert abs(parse_bearing_az("S 9 W") - 189.0) < 1e-6
    assert abs(parse_bearing_az("DUE EAST") - 90.0) < 1e-6
    assert abs(parse_distance_ft("10 ch") - 660.0) < 1e-6
    assert abs(parse_distance_ft("1 arp") - 191.835) < 1e-6


def test_traverse_one_acre_square_with_rotation():
    poly, stats = build_traverse_polygon(
        (3500000.0, 840000.0),
        [["N 0 E", 208.71], ["N 90 E", 208.71], ["S 0 E", 208.71], ["S 90 W", 208.71]],
        rot_deg=8.5,
    )
    assert stats["closure_ft"] < 0.01
    assert abs(stats["computed_acres"] - 1.0) < 0.002
    assert poly.geom_type == "MultiPolygon"


def test_aliquot_and_acreage_strip_on_tilted_section():
    # 640-acre square section (5280 x 5280 ft)
    sec = box(3480000.0, 820000.0, 3485280.0, 825280.0)
    q = build_aliquot_3452(sec, "S/2 OF NE/4 OF SW/4")
    assert abs(q.area / SQFT_PER_ACRE - 20.0) < 0.01
    strip = build_aliquot_3452(sec, "N 12.5 AC OF NW/4 OF NW/4")
    assert abs(strip.area / SQFT_PER_ACRE - 12.5) < 0.02
    info = analyze_section_3452(sec)
    assert abs(info["area_acres"] - 640.0) < 0.01


def test_grid_fit_sign_and_collinear_destaircase():
    from shapely.affinity import rotate as s_rotate
    from src.sthelena_plss.sthelena_cogo import clean_multipolygon
    from src.sthelena_plss.sthelena_grid_fit import cluster_and_regularize_group

    # Create a SONRIS section tilted +1.8 deg CLOCKWISE (Shapely angle = -1.8 deg)
    origin = (3480000.0, 850000.0)
    sec = s_rotate(box(3480000.0, 850000.0, 3485280.0, 855280.0), -1.8, origin=origin)
    info = analyze_section_3452(sec)
    assert abs(info["dominant_skew_deg"] - 1.8) < 0.05

    # Create 4 adjacent vertical lots slightly twisted clockwise (+3.2 deg) with 6-ft gaps & staircase offsets
    lots = {}
    for k in range(4):
        x0 = 3480000.0 + k * 405.0
        lot = box(x0, 850000.0 + k * 5.0, x0 + 399.0, 851000.0 + k * 5.0)
        lots[f"LOT-{k+1}"] = clean_multipolygon(s_rotate(lot, -3.2, origin=origin))

    fitted = cluster_and_regularize_group(
        lots,
        theta_deg=info["dominant_skew_deg"],
        sec_boundary=sec.boundary,
        weld_tol_ft=22.0,
        sec_snap_ft=28.0,
    )
    # Rotate fitted lots by +1.8 deg CCW back to horizontal: ALL 4 north faces and ALL 4 south faces
    # must lie on the exact same Y line (0.00 ft staircase!) and have 0.00 ft inter-lot gaps!
    ys_north = []
    ys_south = []
    for k in range(4):
        g_flat = s_rotate(fitted[f"LOT-{k+1}"], +1.8, origin=origin)
        b = g_flat.bounds
        ys_south.append(b[1])
        ys_north.append(b[3])
    assert max(ys_north) - min(ys_north) < 0.05
    assert max(ys_south) - min(ys_south) < 0.05
    assert fitted["LOT-1"].distance(fitted["LOT-2"]) < 0.05


def test_overlap_carve_policy_handles_contained_and_majority_overlap():
    # Contained child lot.
    assert _is_subset_or_partition_overlap(1.0, 0.2, 100.0, 20.0)
    # Smaller child slightly misaligned outside its older parent.
    assert _is_subset_or_partition_overlap(0.3, 0.2, 100.0, 60.0)
    # Newer larger parcel covering >=50% of an older parcel.
    assert _is_subset_or_partition_overlap(0.10, 0.55, 20.0, 110.0)
    # Equal-size partial overlap is not a subset/partition relationship.
    assert not _is_subset_or_partition_overlap(0.3, 0.3, 100.0, 100.0)
    # Supersession only when most of the old parcel is replaced.
    assert _should_supersede_old(0.9, 0.5, 10.0, 18.0)
    assert not _should_supersede_old(0.2, 0.5, 10.0, 4.0)


def test_collapse_guard_drops_tiny_sliver_but_keeps_substantial_part():
    from shapely.geometry import MultiPolygon

    a = box(0, 0, 330, 330)
    b = box(400, 0, 730, 330)
    kept = collapse_spurious_multipolygon_3452(MultiPolygon([a, b]), allow_multipart=False)
    assert len(kept.geoms) == 2
    assert abs(kept.area / SQFT_PER_ACRE - 5.0) < 0.01

    sliver = box(0, 1000, 330, 1001)
    dropped = collapse_spurious_multipolygon_3452(MultiPolygon([a, sliver]), allow_multipart=False)
    assert len(dropped.geoms) == 1
    assert abs(dropped.area / SQFT_PER_ACRE - 2.5) < 0.01


def test_resubmission_excludes_own_prior_geometry_from_neighbors():
    from shapely.geometry import MultiPolygon

    class FakeCursor:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params=None):
            self.calls.append((sql, params))

        def fetchall(self):
            return []

    poly = MultiPolygon([box(3480000.0, 850000.0, 3481000.0, 851000.0)])

    cur = FakeCursor()
    out, snapped, updates, self_sup = snap_and_integrate_parcel_3452(
        cur, poly, parcel_uid="PART-16082702-TRACT-A"
    )
    assert not out.is_empty
    assert not snapped
    assert updates == []
    assert self_sup is None
    sql, params = cur.calls[0]
    assert "parcel_uid <> %s" in sql
    assert params[0] == "PART-16082702-TRACT-A"

    cur_new = FakeCursor()
    snap_and_integrate_parcel_3452(cur_new, poly)
    sql_new, params_new = cur_new.calls[0]
    assert "parcel_uid <>" not in sql_new
    assert len(params_new) == 1

