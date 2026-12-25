import argparse
import hashlib
import io
import json
import os
import re
from pathlib import Path
from PIL import Image
from src.sthelena_plss.sthelena_cogo import get_conn

ROOT = Path(os.getenv("STHELENA_PARTITIONS_DIR", "./data/partitions"))
FOLDER_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(\S+)\s+(.*)$")
PAGE_RE = re.compile(r"page\s+(\d+)\s+of\s+(\d+)", re.IGNORECASE)


def parse_folder(name):
    m = FOLDER_RE.match(name)
    if not m:
        return None
    rec_date, ref, parties = m.groups()
    book_page = None
    inst = None
    if "-" in ref:
        book_page = ref.replace("-", "/")
    else:
        inst = ref
    grantor, grantee = parties, ""
    if " to " in parties:
        grantor, grantee = parties.split(" to ", 1)
    return {
        "recorded_date": rec_date,
        "ref": ref,
        "book_page": book_page,
        "instrument_number": inst,
        "grantor": grantor.strip(),
        "grantee": grantee.strip(),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    conn = get_conn()
    cur = conn.cursor()

    # Load existing 22091 dedupe keys
    cur.execute("""
        SELECT DISTINCT recorded_date::text, book_page, ltrim(coalesce(instrument_number, ''), '0')
        FROM partitions
        WHERE geoid = '22091'
    """)
    existing_bp = set()
    existing_inst = set()
    for rdate, bp, inst in cur.fetchall():
        if bp:
            existing_bp.add((rdate, bp.strip()))
        if inst:
            existing_inst.add((rdate, inst.strip()))

    cur.execute("SELECT DISTINCT image_sha256 FROM partitions WHERE geoid = '22091' AND image_sha256 IS NOT NULL")
    existing_shas = {r[0] for r in cur.fetchall()}

    folders = sorted(p for p in ROOT.glob("*/*") if p.is_dir())
    total_folders = len(folders)
    dup_meta = 0
    dup_sha = 0
    new_docs = 0
    new_pages = 0
    unparsed = 0

    for folder in folders:
        meta = parse_folder(folder.name)
        if not meta:
            unparsed += 1
            continue
        rdate = meta["recorded_date"]
        if meta["book_page"] and (rdate, meta["book_page"]) in existing_bp:
            dup_meta += 1
            continue
        if meta["instrument_number"] and (rdate, meta["instrument_number"].lstrip("0")) in existing_inst:
            dup_meta += 1
            continue

        files = sorted(f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".tif", ".tiff"))
        if not files:
            continue

        pages_data = []
        any_sha_dup = False
        for idx, fpath in enumerate(files, 1):
            raw = fpath.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            if sha in existing_shas:
                any_sha_dup = True
                break
            pm = PAGE_RE.search(fpath.name)
            pnum = int(pm.group(1)) if pm else idx
            tot = int(pm.group(2)) if pm else len(files)
            with Image.open(io.BytesIO(raw)) as im:
                w, h = im.size
            ctype = "image/jpeg" if fpath.suffix.lower() in (".jpg", ".jpeg") else "image/png"
            pages_data.append((pnum, tot, raw, w, h, sha, ctype, fpath.name))

        if any_sha_dup:
            dup_sha += 1
            continue

        new_docs += 1
        new_pages += len(pages_data)

        if args.apply:
            doc_id = f"ZIP-{rdate}-{meta['ref']}"
            # Ensure unique if same date+ref appears twice
            cur.execute("SELECT 1 FROM partitions WHERE geoid='22091' AND document_id=%s LIMIT 1", (doc_id,))
            if cur.fetchone():
                doc_id = f"{doc_id}-{hashlib.sha1(folder.name.encode()).hexdigest()[:6]}"
            grantors_js = json.dumps([{"fullName": meta["grantor"]}] if meta["grantor"] else [])
            grantees_js = json.dumps([{"fullName": meta["grantee"]}] if meta["grantee"] else [])
            src_rec = json.dumps({"source": "sthelena_partitions_zip", "folder": folder.name})
            for pnum, tot, raw, w, h, sha, ctype, fname in pages_data:
                cur.execute("""
                    INSERT INTO partitions (
                        geoid, document_id, instrument_number, recorded_date, document_type,
                        book_type, book_page, grantors, grantees, total_pages, page_number,
                        is_plat_page, page_rule, content_type, image_data, image_width,
                        image_height, image_sha256, source_record
                    )
                    VALUES (
                        '22091', %s, %s, %s::date, 'PARTITION',
                        %s, %s, %s::jsonb, %s::jsonb, %s, %s,
                        false, 'all_pages', %s, %s, %s,
                        %s, %s, %s::jsonb
                    )
                    ON CONFLICT (geoid, document_id, page_number) DO NOTHING
                """, (
                    doc_id, meta["instrument_number"], rdate,
                    "COB" if meta["book_page"] else None, meta["book_page"],
                    grantors_js, grantees_js, tot, pnum,
                    ctype, raw, w, h, sha, src_rec
                ))
                existing_shas.add(sha)

    if args.apply:
        conn.commit()

    print(json.dumps({
        "applied": args.apply,
        "total_folders": total_folders,
        "unparsed": unparsed,
        "dup_by_date_ref": dup_meta,
        "dup_by_sha256": dup_sha,
        "new_docs": new_docs,
        "new_pages": new_pages,
    }, indent=2))


if __name__ == "__main__":
    main()
