import argparse
import json
import sys
from shapely.geometry import Polygon
from src.sthelena_plss.sthelena_cogo import (
    SQFT_PER_ACRE,
    build_traverse_polygon,
    get_conn,
    inspect_or_dump_doc,
)


def init_table(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS parcels_unanchored (
            unanchored_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            source_table text NOT NULL,
            document_id text NOT NULL,
            tract_label text NOT NULL DEFAULT 'TRACT-1',
            section integer,
            township text,
            range text,
            stated_acres double precision,
            computed_acres double precision NOT NULL,
            closure_ft double precision,
            calls jsonb,
            legal_desc text,
            pob_description text,
            local_geom geometry(Polygon, 0) NOT NULL,
            wkt_local text NOT NULL,
            agent_id text,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (source_table, document_id, tract_label)
        );
    """)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    p_insp = sub.add_parser("inspect")
    p_insp.add_argument("--table", required=True)
    p_insp.add_argument("--doc", required=True)
    p_save = sub.add_parser("save")
    p_save.add_argument("--agent", required=True)
    p_save.add_argument("--json", required=True)
    args = ap.parse_args()

    conn = get_conn()
    cur = conn.cursor()
    init_table(cur)

    if args.cmd == "init":
        conn.commit()
        print("Initialized parcels_unanchored")
    elif args.cmd == "inspect":
        pkt = inspect_or_dump_doc(cur, args.table, args.doc)
        print(json.dumps(pkt, indent=2, default=str))
    elif args.cmd == "save":
        path = args.json[1:] if args.json.startswith("@") else args.json
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        stbl = payload["source_table"]
        doc_id = str(payload["document_id"])
        saved = []
        for t in payload.get("tracts", []):
            calls = t.get("calls")
            if calls:
                poly, stats = build_traverse_polygon((0.0, 0.0), calls, rot_deg=0.0, bowditch=True)
                closure_ft = stats.get("closure_ft")
            elif t.get("local_coords"):
                poly = Polygon(t["local_coords"])
                closure_ft = 0.0
            else:
                raise ValueError("Tract must provide calls or local_coords")
            if poly.geom_type == "MultiPolygon" and len(poly.geoms) == 1:
                poly = poly.geoms[0]
            if poly.geom_type == "MultiPolygon" and len(poly.geoms) == 1:
                poly = poly.geoms[0]
            if poly.is_empty or not poly.is_valid or poly.geom_type != "Polygon":
                raise ValueError(f"Invalid local polygon: {poly.geom_type}, valid={poly.is_valid}")
            ac = round(poly.area / SQFT_PER_ACRE, 4)
            wkt = poly.wkt
            label = t.get("tract_label") or "TRACT-1"
            cur.execute("""
                INSERT INTO parcels_unanchored (
                    source_table, document_id, tract_label, section, township, range,
                    stated_acres, computed_acres, closure_ft, calls, legal_desc,
                    pob_description, local_geom, wkt_local, agent_id
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s::jsonb, %s,
                    %s, ST_GeomFromText(%s, 0), %s, %s
                )
                ON CONFLICT (source_table, document_id, tract_label) DO UPDATE SET
                    section = EXCLUDED.section,
                    township = EXCLUDED.township,
                    range = EXCLUDED.range,
                    stated_acres = EXCLUDED.stated_acres,
                    computed_acres = EXCLUDED.computed_acres,
                    closure_ft = EXCLUDED.closure_ft,
                    calls = EXCLUDED.calls,
                    legal_desc = EXCLUDED.legal_desc,
                    pob_description = EXCLUDED.pob_description,
                    local_geom = EXCLUDED.local_geom,
                    wkt_local = EXCLUDED.wkt_local,
                    agent_id = EXCLUDED.agent_id
            """, (
                stbl, doc_id, label, t.get("section"), t.get("township"), t.get("range"),
                t.get("stated_acres"), ac, closure_ft, json.dumps(calls) if calls else None,
                t.get("legal_desc"), t.get("pob_description"), wkt, wkt, args.agent
            ))
            saved.append({"tract_label": label, "computed_acres": ac, "closure_ft": closure_ft})
        conn.commit()
        print(json.dumps({"document_id": doc_id, "saved_count": len(saved), "saved": saved}, indent=2))


if __name__ == "__main__":
    main()
