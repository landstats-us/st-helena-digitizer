#!/usr/bin/env python3
"""Refresh skip_ledger.json from worker transcripts.

Usage: python3 docs/sthelena/extract_ledger.py <tasks-dir>
  <tasks-dir> is the session's subagent output directory (one *.output file per worker). Each worker's
  final report lines look like `11136597 | SKIPPED ...` or `11133597 | INSERTED <id> ...`.
  An INSERTED line always overrides an earlier SKIPPED line for the same deed.
"""
import glob, json, os, re, sys
from collections import Counter

PAT = re.compile(r'(1[01]\d{6})\s*\|\s*(SKIPPED|INSERTED)\b([^\\]{0,700})')

def main(tasks_dir):
    ledger = {}
    for f in sorted(glob.glob(os.path.join(tasks_dir, '*.output'))):
        try:
            s = open(f, encoding='utf-8', errors='replace').read()
        except OSError:
            continue
        for m in PAT.finditer(s):
            doc, status, txt = m.group(1), m.group(2), m.group(3).strip(' .')
            if doc in ledger and ledger[doc]['status'] == 'INSERTED':
                continue
            if status == 'INSERTED' or doc not in ledger:
                ledger[doc] = {'status': status, 'worker_text': txt[:600]}
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'skip_ledger.json')
    json.dump(ledger, open(out, 'w'), indent=1, sort_keys=True)
    print(len(ledger), dict(Counter(v['status'] for v in ledger.values())))

if __name__ == '__main__':
    main(sys.argv[1])
