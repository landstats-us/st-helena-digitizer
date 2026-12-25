import argparse
import json
from src.sthelena_plss.sthelena_cogo import get_conn, write_parcel_record


def init_table(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS taxroll_analysis (
            tax_year integer NOT NULL,
            fips text NOT NULL,
            assessment_no text NOT NULL,
            status text NOT NULL DEFAULT 'pending',
            reason_category text,
            notes text,
            parcel_uids jsonb NOT NULL DEFAULT '[]'::jsonb,
            claimed_by text,
            claimed_at timestamptz,
            completed_at timestamptz,
            PRIMARY KEY (tax_year, fips, assessment_no)
        );
        CREATE INDEX IF NOT EXISTS taxroll_analysis_status_idx
            ON taxroll_analysis (status, assessment_no);
    """)
    cur.execute("""
        INSERT INTO taxroll_analysis (tax_year, fips, assessment_no, status, reason_category, completed_at)
        SELECT t.tax_year, t.fips, t.assessment_no,
               CASE WHEN EXISTS (
                   SELECT 1 FROM parcels p
                   WHERE NOT p.is_superseded AND p.acct = t.assessment_no
               ) THEN 'already_digitized' ELSE 'pending' END,
               CASE WHEN EXISTS (
                   SELECT 1 FROM parcels p
                   WHERE NOT p.is_superseded AND p.acct = t.assessment_no
               ) THEN 'matched_acct' ELSE NULL END,
               CASE WHEN EXISTS (
                   SELECT 1 FROM parcels p
                   WHERE NOT p.is_superseded AND p.acct = t.assessment_no
               ) THEN now() ELSE NULL END
        FROM taxroll t
        ON CONFLICT (tax_year, fips, assessment_no) DO NOTHING;
    """)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")

    p_claim = sub.add_parser("claim")
    p_claim.add_argument("--agent", required=True)
    p_claim.add_argument("--batch", type=int, default=25)

    p_sub = sub.add_parser("submit")
    p_sub.add_argument("--agent", required=True)
    p_sub.add_argument("--json", required=True)

    sub.add_parser("status")
    args = ap.parse_args()

    conn = get_conn()
    cur = conn.cursor()

    if args.cmd == "init":
        init_table(cur)
        conn.commit()
        cur.execute("SELECT status, count(*) FROM taxroll_analysis GROUP BY 1 ORDER BY 1")
        print(json.dumps({"counts": dict(cur.fetchall())}, indent=2))

    elif args.cmd == "claim":
        cur.execute("""
            UPDATE taxroll_analysis
            SET status = 'pending', claimed_by = NULL, claimed_at = NULL
            WHERE status = 'claimed' AND claimed_at < now() - interval '25 minutes'
        """)
        cur.execute("""
            WITH picked AS (
                SELECT tax_year, fips, assessment_no
                FROM taxroll_analysis
                WHERE status = 'pending'
                ORDER BY assessment_no
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            UPDATE taxroll_analysis a
            SET status = 'claimed', claimed_by = %s, claimed_at = now()
            FROM picked
            WHERE a.tax_year = picked.tax_year AND a.fips = picked.fips AND a.assessment_no = picked.assessment_no
            RETURNING a.tax_year, a.fips, a.assessment_no
        """, (args.batch, args.agent))
        keys = cur.fetchall()
        rows = []
        if keys:
            anos = [k[2] for k in keys]
            cur.execute("""
                SELECT tax_year, fips, assessment_no, taxpayer_name, situs_address,
                       subdivision_name, legal_description, legal_block, legal_lot,
                       deed_page, stated_acres, section, township, range, values_lines
                FROM taxroll
                WHERE assessment_no = ANY(%s)
                ORDER BY assessment_no
            """, (anos,))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        conn.commit()
        print(json.dumps({"claimed_count": len(rows), "accounts": rows}, indent=2, default=str))

    elif args.cmd == "submit":
        path = args.json[1:] if args.json.startswith("@") else args.json
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        results = payload.get("results", [])
        written_parcels = 0
        updated_rows = 0
        for item in results:
            ano = str(item["assessment_no"])
            st = item["status"]
            if st not in ("already_digitized", "digitized", "skipped"):
                raise ValueError(f"Invalid status {st} for {ano}")
            uids = []
            for spec in item.get("parcels", []):
                spec.setdefault("source_table", "stax_roll_2026")
                spec.setdefault("document_id", ano)
                spec.setdefault("acct", ano)
                spec.setdefault("recorded_date", "1900-01-01")
                res = write_parcel_record(cur, spec, agent_id=args.agent)
                uids.append(res["parcel_uid"])
                written_parcels += 1
            cur.execute("""
                UPDATE taxroll_analysis
                SET status = %s,
                    reason_category = %s,
                    notes = %s,
                    parcel_uids = %s::jsonb,
                    completed_at = now()
                WHERE assessment_no = %s
            """, (st, item.get("reason_category"), item.get("notes"), json.dumps(uids), ano))
            updated_rows += 1
        conn.commit()
        print(json.dumps({"updated_rows": updated_rows, "written_parcels": written_parcels}, indent=2))

    elif args.cmd == "status":
        cur.execute("SELECT status, count(*) FROM taxroll_analysis GROUP BY 1 ORDER BY 1")
        st_counts = dict(cur.fetchall())
        cur.execute("SELECT reason_category, count(*) FROM taxroll_analysis WHERE reason_category IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 20")
        reasons = dict(cur.fetchall())
        print(json.dumps({"status": st_counts, "top_reasons": reasons}, indent=2))


if __name__ == "__main__":
    main()
