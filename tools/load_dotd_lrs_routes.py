import json
import urllib.parse
import urllib.request
from src.sthelena_plss.sthelena_cogo import get_conn

URL = "https://services.arcgis.com/Ie0K5n4UyLAfvdiX/arcgis/rest/services/LaDOTD_StatewideLRS/FeatureServer/0/query"
BBOX = "-90.92,30.64,-90.54,31.01"

def fetch_all():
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
            "returnM": "true",
            "outSR": "4326",
            "resultOffset": str(offset),
            "resultRecordCount": "1000",
            "f": "json",
        })
        req = urllib.request.Request(f"{URL}?{params}", headers={"User-Agent": "landstats/1.0"})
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

def to_multilinestringm_wkt(geom):
    paths = geom.get("paths", [])
    if not paths:
        return None
    parts = []
    for path in paths:
        coords = []
        for pt in path:
            x, y = pt[0], pt[1]
            m = pt[2] if len(pt) > 2 and pt[2] is not None else 0.0
            coords.append(f"{x} {y} {m}")
        parts.append(f"({', '.join(coords)})")
    return f"MULTILINESTRING M ({', '.join(parts)})"

def main():
    feats = fetch_all()
    print(f"Fetched {len(feats)} LaDOTD_StatewideLRS features")
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        DROP TABLE IF EXISTS dotd_lrs_routes;
        CREATE TABLE dotd_lrs_routes (
            objectid integer PRIMARY KEY,
            route_id text,
            route_name_full text,
            shape_length double precision,
            props jsonb NOT NULL DEFAULT '{}'::jsonb,
            geom geometry(MultiLineStringM, 4326) NOT NULL,
            geom_3452 geometry(MultiLineStringM, 3452) NOT NULL
        );
    """)
    inserted = 0
    for f in feats:
        attrs = f.get("attributes", {})
        wkt = to_multilinestringm_wkt(f.get("geometry", {}))
        if not wkt:
            continue
        oid = int(attrs["OBJECTID"])
        rid = attrs.get("RouteID")
        rname = attrs.get("RouteNameFull")
        slen = attrs.get("Shape__Length")
        cur.execute("""
            INSERT INTO dotd_lrs_routes (objectid, route_id, route_name_full, shape_length, props, geom, geom_3452)
            VALUES (%s, %s, %s, %s, %s::jsonb, ST_GeomFromText(%s, 4326), ST_Transform(ST_GeomFromText(%s, 4326), 3452))
            ON CONFLICT (objectid) DO UPDATE SET
                route_id = EXCLUDED.route_id,
                route_name_full = EXCLUDED.route_name_full,
                shape_length = EXCLUDED.shape_length,
                props = EXCLUDED.props,
                geom = EXCLUDED.geom,
                geom_3452 = EXCLUDED.geom_3452
        """, (oid, rid, rname, slen, json.dumps(attrs), wkt, wkt))
        inserted += 1
    cur.execute("""
        CREATE INDEX dotd_lrs_routes_rid_idx ON dotd_lrs_routes (route_id);
        CREATE INDEX dotd_lrs_routes_geom_gist ON dotd_lrs_routes USING gist (geom);
        CREATE INDEX dotd_lrs_routes_geom3452_gist ON dotd_lrs_routes USING gist (geom_3452);
    """)
    conn.commit()
    print(f"Inserted {inserted} rows into dotd_lrs_routes")

if __name__ == "__main__":
    main()
