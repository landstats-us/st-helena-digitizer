import json
import urllib.parse
import urllib.request
from src.sthelena_plss.sthelena_cogo import get_conn

URL = "http://gisweb.dotd.la.gov/ArcGIS/rest/services/MapServicesCached/CS_Routes/MapServer/0/query"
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

def to_multilinestring_wkt(geom):
    paths = geom.get("paths", [])
    if not paths:
        return None
    parts = []
    for path in paths:
        coords = ", ".join(f"{pt[0]} {pt[1]}" for pt in path)
        parts.append(f"({coords})")
    return f"MULTILINESTRING({', '.join(parts)})"

def main():
    feats = fetch_all()
    print(f"Fetched {len(feats)} CS_Routes features")
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        DROP TABLE IF EXISTS dotd_cs_routes;
        CREATE TABLE dotd_cs_routes (
            objectid integer PRIMARY KEY,
            cs_code text,
            sde_length double precision,
            shape_length double precision,
            props jsonb NOT NULL DEFAULT '{}'::jsonb,
            geom geometry(MultiLineString, 4326) NOT NULL,
            geom_3452 geometry(MultiLineString, 3452) NOT NULL
        );
    """)
    inserted = 0
    for f in feats:
        attrs = f.get("attributes", {})
        wkt = to_multilinestring_wkt(f.get("geometry", {}))
        if not wkt:
            continue
        oid = int(attrs["OBJECTID"])
        cs_code = attrs.get("CS_CODE")
        sde_len = attrs.get("SdeLength_SHAPE_")
        shp_len = attrs.get("Shape_Length")
        cur.execute("""
            INSERT INTO dotd_cs_routes (objectid, cs_code, sde_length, shape_length, props, geom, geom_3452)
            VALUES (%s, %s, %s, %s, %s::jsonb, ST_GeomFromText(%s, 4326), ST_Transform(ST_GeomFromText(%s, 4326), 3452))
            ON CONFLICT (objectid) DO UPDATE SET
                cs_code = EXCLUDED.cs_code,
                sde_length = EXCLUDED.sde_length,
                shape_length = EXCLUDED.shape_length,
                props = EXCLUDED.props,
                geom = EXCLUDED.geom,
                geom_3452 = EXCLUDED.geom_3452
        """, (oid, cs_code, sde_len, shp_len, json.dumps(attrs), wkt, wkt))
        inserted += 1
    cur.execute("""
        CREATE INDEX dotd_cs_routes_cs_code_idx ON dotd_cs_routes (cs_code);
        CREATE INDEX dotd_cs_routes_geom_gist ON dotd_cs_routes USING gist (geom);
        CREATE INDEX dotd_cs_routes_geom3452_gist ON dotd_cs_routes USING gist (geom_3452);
    """)
    conn.commit()
    print(f"Inserted {inserted} rows into dotd_cs_routes")

if __name__ == "__main__":
    main()
