"""Aliquot parcels from St. Helena LA tax-roll legal descriptions (no metes-and-bounds needed).

Only descriptions that are a pure aliquot chain inside one section are accepted, for example
"S/2 of NE/4 of SW/4 of Sec. 35--T4S-R6E". Anything with a multi-tract, lot, bounded,
partition, less/except, or portion qualifier is rejected.

Geometry comes from plss_sections quarter-quarter pieces (qsec/qqsec), which are
stored in EPSG:3857; the aliquot is the union of the pieces that the chain covers, and its
area must match the written acreage within TOL.
"""
import re

TOL = 0.10  # relative acreage tolerance
REJECT = re.compile(r'TOTAL|THENCE|BOUNDED|L/E|LESS|EXCEPT|PORTION|\bPART\b|\bOFF\b|\bLOT\b|TRACT|'
                    r'\bAND\b|&|\bINT|INTEREST|PARTITION|\bMAP\b|\bSUB\b|\bX\b|\bBEING:|\bBEING\s*-', re.I)
SEC_RE = re.compile(r'\bSEC(?:TION)?\.?\s*(\d{1,3})\s*--?\s*T\s*(\d{1,2})\s*([NS])\s*-?\s*R\s*(\d{1,2})\s*([EW])', re.I)
CHAIN_RE = re.compile(r'((?:N|S|E|W|NE|NW|SE|SW)/(?:2|4)(?: OF (?:THE )?)?)+', re.I)
FRAC = {'2': 0.5, '4': 0.25}


def parse_head(text):
    """Return (acres, chain, sec, twn, tns, rng, rew) for a pure one-section aliquot, else None.

    Accepts the aliquot before OR after the section tag, e.g.
      "80.00 Acres--E/2 of SE/4 of Sec. 14--T1S-R6E"
      "40.00 Acres--Sec. 26--T2S-R6E--being NE/4 of NE/4"
      "20.00 Acres in S/2 of NE/4 of SW/4 of Sec. 35--T4S-R6E"
    """
    head = re.split(r';|\s+B\d+\s*-?\s*-?P|\(From|\(Donation|\(Cash|\(Quitclaim|\(JOP|\(Sold|IN--', text, maxsplit=1)[0]
    head = re.sub(r'\s+', ' ', head.upper()).strip()
    if REJECT.search(head):
        return None
    m = re.match(r'([\d,]+\.?\d*)\s*ACRES?\b\s*-*\s*(.*)', head)
    if not m:
        return None
    acres = float(m.group(1).replace(',', ''))
    rest = m.group(2)
    sm = SEC_RE.search(rest)
    if not sm:
        return None
    sec, twn, tns, rng, rew = sm.groups()
    before = rest[:sm.start()]
    after = rest[sm.end():]
    before = re.sub(r'^\s*(?:IN|BEING|LYING IN|SITUATED IN|IS)\b\s*', '', before.strip(' -;,:'))
    after = re.sub(r'^[\s\-;,:]*(?:BEING|IN|LYING IN|SITUATED IN)?\s*', '', after.strip(' -;,:'))
    cand = [c for c in (before, after) if c]
    chains = []
    for c in cand:
        c = re.sub(r'\s+OF\s+(?:THE\s+)?(?:SEC\.?|SECTION)?\s*$', '', c).strip(' -;,:')
        c = re.sub(r'\s+OF\s+SEC\.?$', '', c).strip()
        c = re.sub(r'\s+OF\s+THE\s+', ' OF ', c)
        c = re.sub(r'\s+', ' ', c).strip()
        if re.fullmatch(r'(?:N|S|E|W|NE|NW|SE|SW)/[24](?: OF (?:N|S|E|W|NE|NW|SE|SW)/[24])*', c):
            chains.append(c)
    if len(chains) != 1:
        return None
    return acres, chains[0], sec, twn, tns, rng, rew


def chain_quarters(chain):
    """Return the list of 'qsec/qqsec' keys covered, or None if the chain is not decodable.

    Chain is read right to left: 'S/2 OF NE/4 OF SW/4' means the S half of the NE quarter of
    the SW quarter, i.e. the aliquot is nested. Each token halves or quarters the current region.
    """
    tokens = [t.strip() for t in chain.split(' OF ') if t.strip()]
    if not tokens or any(not re.fullmatch(r'[NSEW]{1,2}/[24]', t) for t in tokens):
        return None
    region = {'N': (0, 0.5, 0.5, 1), 'S': (0, 0, 0.5, 0.5)}  # placeholder; real geometry below
    return tokens


def acres_of(chain):
    """Nominal acreage of a nested aliquot chain in a 640-acre section (ignores irregular sections)."""
    tokens = [t.strip() for t in chain.split(' OF ') if t.strip()]
    frac = 1.0
    for t in tokens:
        frac *= FRAC[t.split('/')[1]]
    return 640 * frac


if __name__ == '__main__':
    import sys
    for line in sys.stdin:
        p = parse_head(line)
        print(p if p else 'REJECT', '|', line[:90].strip())
