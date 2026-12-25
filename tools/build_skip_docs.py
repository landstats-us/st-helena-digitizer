#!/usr/bin/env python3
"""Write one markdown note per skipped St. Helena (geoid 22091) deed under docs/sthelena/.

Inputs
  skip_ledger.json    worker outcomes: {doc_id: {"status": "SKIPPED"|"INSERTED", "worker_text": "..."}}
  section_presence.json  [[twp, "S"/"N", rng, "E"/"W", "sec"], ...] sections present in the DOTD/BLM layers
  parcel_export and deeds (via psql)

Run:  python3 docs/sthelena/build_skip_docs.py [--rows 1-850]
Output: docs/sthelena/<doc_id>.md and docs/sthelena/README.md (an index table).

Rules: a deed is a skip note if it is in the row range, has no parcel row (no document_id link),
and the ledger does not say INSERTED. Re-run after each batch; it overwrites its own files only.
"""
import argparse, json, os, re, subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
PSQL = ['psql', '-U', os.getenv('PGUSER', 'postgres'), '-h', os.getenv('PGHOST', 'localhost'), '-d', os.getenv('PGDATABASE', 'landstats'), '-tA']


def sql(q):
    r = subprocess.run(PSQL + ['-c', q], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(r.stderr.strip()[:800])
    return r.stdout


def load_presence():
    return set(tuple(x) for x in json.load(open(os.path.join(HERE, 'section_presence.json'))))


def batch_docs(lo, hi):
    q = f"""
    with d as (select distinct document_id from deeds where geoid='22091'),
    r as (select document_id, row_number() over (order by document_id) rn from d),
    g as (select document_id, max(description) dsc, max(total_pages) tp,
                 max(instrument_number) inst, max(recorded_date)::text rd, max(amount)::text amt,
                 string_agg(distinct coalesce(grantors::text,''), ' ') gr,
                 string_agg(distinct coalesce(grantees::text,''), ' ') ge
          from deeds where geoid='22091' group by 1)
    select json_agg(json_build_object('rn',r.rn,'doc',g.document_id,'dsc',g.dsc,'tp',g.tp,
        'inst',g.inst,'rd',g.rd,'amt',g.amt,'gr',g.gr,'ge',g.ge,
        'nrows',(select count(*) from parcel_export p where p.geoid='22091'
                 and (p.sourceurl like '%/'||r.document_id or p.extras->>'document_id'=r.document_id))))
    from r join g using(document_id) where r.rn between {lo} and {hi}"""
    out = sql(q).strip()
    return json.loads(out) if out and out != '' else []


def names(js):
    names_ = re.findall(r'"fullName": "([^"]+)"', js or '')
    seen = []
    for n in names_:
        if n not in seen:
            seen.append(n)
    return '; '.join(seen[:4]) or '(not parsed)'


def classify(d, present):
    m = re.match(r'SEC ([\d,]+), T(\d+)([NS]), R(\d+)([EW])', d['dsc'] or '')
    if not m:
        return 'no_section', None
    secs = m.group(1).split(',')
    t, r = int(m.group(2)), int(m.group(4))
    if (t, r) == (3, 5) and '5' in secs and len(secs) == 1:
        return 'sec5', None
    there = [s for s in secs if (t, 'S', r, 'E', s) in present]
    if there:
        return 'present_worker', there
    return 'absent', [s for s in secs]


def what_is_needed(cat, d, secs, worker):
    tw = (d['dsc'] or '').replace('SEC ', '')
    if cat == 'no_section':
        base = ("The clerk index gives no section, township or range. Needed: read the legal description on the "
                "page image for section, township and range. If it names a town or subdivision, the recorded plat "
                "of that subdivision is needed (search plats).")
    elif cat == 'absent':
        base = (f"Section(s) {', '.join(secs)} of the index's township/range are not in the DOTD or BLM layers "
                f"(see section_presence.json). Needed: the GLO survey plat for that township, or the claim survey "
                f"the section was surveyed under; or a recorded plat of an adjoining tract tied to a found monument. "
                f"Index label: {tw}.")
    elif cat == 'sec5':
        base = ("Section 5 of T3S-R5E: the federal record is malformed (overlaps Section 8; see "
                "docs/sthelena/blm-natl-plss-mapserver note in memory). Needed: a corrected Section 5 polygon or the "
                "GLO plat of T3S-R5E Section 5.")
    else:
        base = "Present section; the skip is for a description or survey reason (see worker report below)."
    extra = []
    w = (worker or '').lower()
    if re.search(r'undivided|interest', w):
        extra.append("Undivided interest in an unlocated parent tract: needed is the parent tract's survey.")
    if re.search(r'\blot\b|town|block|subdivision|square', w):
        extra.append("Lot or town/subdivision: needed is the recorded plat (plats).")
    if re.search(r'hwy|highway|road|r/w|right-of-way|centerline', w):
        extra.append("Road check: TIGER centerline may be used for DOTD right-of-way strips (low confidence, see DECISIONS.md, 2026-11-08).")
    if re.search(r'misclos|closure|typo|does not close|doesn.t close', w):
        extra.append("Traverse does not close: needed is the original survey map to resolve the call.")
    if re.search(r'quarter|midpoint|irregular|fractional', w):
        extra.append("Quarter corner in an irregular section: needed is the GLO plat or a found corner (no midpoint guess).")
    if re.search(r'duplicate|same land|covered|already', w):
        extra.append("Land is already represented by another row; check the cited row before any action.")
    if re.search(r'not land|lease|power of attorney|stock|insurance|inventory|mortgage notes', w):
        extra.append("Not a land conveyance; no parcel expected.")
    return base, extra


def write_note(d, status, cat, secs, worker, outdir):
    doc = d['doc']
    base, extra = what_is_needed(cat, d, secs, worker)
    title = (d['dsc'] or '(no index description)')
    lines = [
        f"# Deed {doc}: {title}",
        "",
        f"- **Parish:** St. Helena (geoid 22091)",
        f"- **Instrument:** {d.get('inst') or '(none)'}, recorded {d.get('rd') or '(unknown)'}",
        f"- **Amount:** {d.get('amt') or '(none)'}   **Pages:** {d.get('tp')}",
        f"- **Grantors:** {names(d.get('gr'))}",
        f"- **Grantees:** {names(d.get('ge'))}",
                "",
        f"**Status:** {status} (no parcel row linked to this document)",
        "",
        "## Why it was not digitized",
        "",
        base,
        "",
    ]
    if extra:
        lines += ["## What would unblock it", ""] + [f"- {e}" for e in extra] + [""]
    if worker:
        lines += ["## Worker report (verbatim)", "", worker, ""]
    lines += ["## Still to do", "",
              "- Re-run `python3 docs/sthelena/build_skip_docs.py` after the blocker is resolved; the deed moves to the "
              "digitize queue when a section or plat becomes available.", ""]
    open(os.path.join(outdir, f'{doc}.md'), 'w').write('\n'.join(lines))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--rows', default='1-850')
    a = ap.parse_args()
    lo, hi = (int(x) for x in a.rows.split('-'))
    ledger = json.load(open(os.path.join(HERE, 'skip_ledger.json')))
    present = load_presence()
    docs = batch_docs(lo, hi)
    index_rows = []
    for d in docs:
        if d['nrows'] > 0:
            continue
        led = ledger.get(d['doc'], {})
        if led.get('status') == 'INSERTED':
            continue
        cat, secs = classify(d, present)
        worker = led.get('worker_text')
        status = 'SKIPPED'
        write_note(d, status, cat, secs, worker, HERE)
        index_rows.append((d['doc'], d.get('dsc') or '', cat, (worker or '')[:90].replace('|', '/')))
    lines = ["# St. Helena deed digitizing: skipped deeds", "",
             "One note per skipped deed. Each says why it was not digitized and what would unblock it.",
             "Regenerate after each batch: (1) `python3 docs/sthelena/extract_ledger.py <session tasks dir>`, (2) `python3 docs/sthelena/build_skip_docs.py`.", "",
             "| Deed | Index description | Category | Worker reason (start) |", "|---|---|---|---|"]
    lines += [f"| [{doc}]({doc}.md) | {dsc} | {cat} | {w} |" for doc, dsc, cat, w in index_rows]
    open(os.path.join(HERE, 'README.md'), 'w').write('\n'.join(lines) + '\n')
    print('wrote', len(index_rows), 'notes')


if __name__ == '__main__':
    main()
