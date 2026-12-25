import json
import urllib.parse
import urllib.request
from src.sthelena_plss.sthelena_cogo import get_conn

URL = "http://gisweb.dotd.la.gov/ArcGIS/rest/services/MapServicesCached/BenchMarks/MapServer/0/query"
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

def main():
    feats = fetch_all()
    print(f"Fetched {len(feats)} BenchMarks features")
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        DROP TABLE IF EXISTS dotd_benchmarks;
        CREATE TABLE dotd_benchmarks (
            objectid integer PRIMARY KEY,
            props jsonb NOT NULL DEFAULT '{}'::jsonb,
            geom geometry(Point, 4326) NOT NULL,
            geom_3452 geometry(Point, 3452) NOT NULL
        );
    """)
    inserted = 0
    for f in feats:
        attrs = f.get("attributes", {})
        g = f.get("geometry", {})
        if "x" not in g or "y" not in g:
            continue
        oid = int(attrs["OBJECTID"])
        wkt = f"POINT({g['x']} {g['y']})"
        cur.execute("""
            INSERT INTO dotd_benchmarks (objectid, props, geom, geom_3452)
            VALUES (%s, %s::jsonb, ST_GeomFromText(%s, 4326), ST_Transform(ST_GeomFromText(%s, 4326), 3452))
            ON CONFLICT (objectid) DO UPDATE SET
                props = EXCLUDED.props,
                geom = EXCLUDED.geom,
                geom_3452 = EXCLUDED.geom_3452
        """, (oid, json.dumps(attrs), wkt, wkt))
        inserted += 1
    cur.execute("""
        CREATE INDEX dotd_benchmarks_geom_gist ON dotd_benchmarks USING gist (geom);
        CREATE INDEX dotd_benchmarks_geom3452_gist ON dotd_benchmarks USING gist (geom_3452);
    """)
    conn.commit()
    print(f"Inserted {inserted} rows into dotd_benchmarks")

if __name__ == "__main__":
    main()
