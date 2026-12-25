import json
import urllib.parse
import urllib.request
from src.sthelena_plss.sthelena_cogo import get_conn

BASE = "https://gis.dotd.la.gov/road/rest/services/Roads_and_Highways_OpenData/MapServer"
BBOX = "-90.92,30.64,-90.54,31.01"

def fetch_layer(layer_id, return_m=False):
    features = []
    offset = 0
    while True:
        params = urllib.parse.urlencode({
            "where": "1=1",
            "geometry": BBOX,
            "geometryType": "esriGeometryEnvelope",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "*",
            "returnGeometry": "true",
            "returnM": "true" if return_m else "false",
            "outSR": "4326",
            "resultOffset": str(offset),
            "resultRecordCount": "1000",
            "f": "json",
        })
        req = urllib.request.Request(f"{BASE}/{layer_id}/query?{params}", headers={"User-Agent": "landstats/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        batch = data.get("features", [])
        if not batch:
            break
        features.extend(batch)
        if not data.get("exceededTransferLimit"):
            break
        offset += len(batch)
    return features

def to_multiline_wkt(geom, has_m=False):
    paths = geom.get("paths", [])
    if not paths:
        return None
    parts = []
    for path in paths:
        coords = []
        for pt in path:
            if has_m:
                m = pt[2] if len(pt) > 2 and pt[2] is not None else 0.0
                coords.append(f"{pt[0]} {pt[1]} {m}")
            else:
                coords.append(f"{pt[0]} {pt[1]}")
        parts.append(f"({', '.join(coords)})")
    prefix = "MULTILINESTRING M" if has_m else "MULTILINESTRING"
    return f"{prefix}({', '.join(parts)})"

def load_points(cur, table, layer_id):
    feats = fetch_layer(layer_id, return_m=False)
    cur.execute(f"""
        DROP TABLE IF EXISTS {table};
        CREATE TABLE {table} (
            objectid integer PRIMARY KEY,
            props jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            geom geometry(Point, 4326) NOT NULL,
            geom_3452 geometry(Point, 3452) NOT NULL
        );
    """)
    n = 0
    for f in feats:
        attrs = f.get("attributes", {})
        g = f.get("geometry", {})
        if "x" not in g or "y" not in g:
            continue
        oid = int(attrs.get("OBJECTID") or attrs.get("OBJECTID_1") or (n + 1))
        wkt = f"POINT({g['x']} {g['y']})"
        cur.execute(f"""
            INSERT INTO {table} (objectid, props, geom, geom_3452)
            VALUES (%s, %s::jsonb, ST_GeomFromText(%s, 4326), ST_Transform(ST_GeomFromText(%s, 4326), 3452))
            ON CONFLICT (objectid) DO NOTHING
        """, (oid, json.dumps(attrs), wkt, wkt))
        n += 1
    cur.execute(f"CREATE INDEX ON {table} USING gist (geom); CREATE INDEX ON {table} USING gist (geom_3452);")
    print(f"{table}: {n} rows")

def load_lines(cur, table, layer_id, has_m=False):
    feats = fetch_layer(layer_id, return_m=has_m)
    gtype = "MultiLineStringM" if has_m else "MultiLineString"
    cur.execute(f"""
        DROP TABLE IF EXISTS {table};
        CREATE TABLE {table} (
            objectid integer PRIMARY KEY,
            props jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            geom geometry({gtype}, 4326) NOT NULL,
            geom_3452 geometry({gtype}, 3452) NOT NULL
        );
    """)
    n = 0
    for f in feats:
        attrs = f.get("attributes", {})
        wkt = to_multiline_wkt(f.get("geometry", {}), has_m=has_m)
        if not wkt:
            continue
        oid = int(attrs.get("OBJECTID") or attrs.get("OBJECTID_1") or (n + 1))
        cur.execute(f"""
            INSERT INTO {table} (objectid, props, geom, geom_3452)
            VALUES (%s, %s::jsonb, ST_GeomFromText(%s, 4326), ST_Transform(ST_GeomFromText(%s, 4326), 3452))
            ON CONFLICT (objectid) DO NOTHING
        """, (oid, json.dumps(attrs), wkt, wkt))
        n += 1
    cur.execute(f"CREATE INDEX ON {table} USING gist (geom); CREATE INDEX ON {table} USING gist (geom_3452);")
    print(f"{table}: {n} rows")

def main():
    conn = get_conn()
    cur = conn.cursor()
    load_lines(cur, "dotd_lrs_routes", 108, has_m=True)
    load_points(cur, "dotd_mileposts", 130)
    load_lines(cur, "dotd_roadway_projects", 127, has_m=False)
    load_points(cur, "dotd_intersections", 131)
    conn.commit()
    print("All DOTD OpenData layers loaded.")

if __name__ == "__main__":
    main()
