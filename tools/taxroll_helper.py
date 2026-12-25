import argparse
import json
from src.sthelena_plss.sthelena_cogo import get_conn, write_parcel_record


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("export")
    p_sub = sub.add_parser("submit")
    p_sub.add_argument("--agent", required=True)
    p_sub.add_argument("--json", required=True)
    args = ap.parse_args()

    conn = get_conn()
    cur = conn.cursor()

    if args.cmd == "export":
        cur.execute("""
            SELECT taxacctnum, taxacres, saledate, ownername, section, township, range, book, page, lot, block, legaldesc
            FROM parcel_reftable r
            WHERE legaldesc ~* '(NW/4|NE/4|SW/4|SE/4|N/2|S/2|E/2|W/2|NW4|NE4|SW4|SE4|N2|S2|E2|W2|\\b[NSEW]{1,2}\\s*1/4|\\b[NSEW]\\s*1/2)'
              AND legaldesc ~* '(sec|s)\\s*\\d+'
              AND legaldesc ~* 't\\s*\\d+\\s*[ns]'
              AND legaldesc ~* 'r\\s*\\d+\\s*[ew]'
              AND NOT EXISTS (
                  SELECT 1 FROM parcels p
                  WHERE NOT p.is_superseded AND p.acct = r.taxacctnum
              )
            ORDER BY taxacctnum
        """)
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        print(json.dumps(rows, indent=2, default=str))

    elif args.cmd == "submit":
        path = args.json[1:] if args.json.startswith("@") else args.json
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        written = []
        for spec in payload.get("parcels", []):
            spec.setdefault("source_table", "stax_roll_2026")
            spec.setdefault("recorded_date", "1900-01-01")
            res = write_parcel_record(cur, spec, agent_id=args.agent)
            written.append(res)
        conn.commit()
        print(json.dumps({"written_count": len(written), "written": written}, indent=2, default=str))


if __name__ == "__main__":
    main()
