"""LLM reads a St. Helena LA legal description into structured fields. It does NOT draw geometry.

The model only reports what the text states. Code (not the model) decides whether the result
can become a parcel: it must be a single-section aliquot with a stated acreage, and the
aliquot must map onto stored PLSS quarter-quarter pieces.

Usage:  python3 src/sthelena_legal_extract.py [--model MODEL] < descriptions.txt   (one per line)
"""
import json
import os
import re
import sys
import urllib.request

ENV = {}
for _l in open(os.path.join(os.path.dirname(__file__), '..', '.env')):
    if '=' in _l and not _l.startswith('#'):
        _k, _v = _l.split('=', 1)
        ENV[_k.strip()] = _v.strip().strip('"')
BASE = ENV['LLM_BASE_URL'].rstrip('/')

SCHEMA = {
    'type': 'object',
    'properties': {
        'acres_written': {'type': ['number', 'null']},
        'single_section': {'type': 'boolean', 'description': 'true only if the whole parcel is inside ONE section'},
        'section': {'type': ['string', 'null']},
        'township': {'type': ['string', 'null'], 'description': 'e.g. 4S'},
        'range': {'type': ['string', 'null'], 'description': 'e.g. 6E'},
        'aliquot_chain': {'type': ['string', 'null'],
                          'description': 'quarter/half chain exactly as written, e.g. "S/2 OF SW/4 OF SE/4"; null if not a pure aliquot'},
        'is_multi_tract': {'type': 'boolean'},
        'has_exclusions': {'type': 'boolean', 'description': 'less, except, portion, part, off, lot, metes-and-bounds'},
        'confidence': {'type': 'string', 'enum': ['high', 'medium', 'low']},
        'reason': {'type': 'string', 'description': 'one short sentence'},
    },
    'required': ['acres_written', 'single_section', 'section', 'township', 'range', 'aliquot_chain',
                 'is_multi_tract', 'has_exclusions', 'confidence', 'reason'],
    'additionalProperties': False,
}

SYSTEM = ('You read Louisiana tax-roll legal descriptions. Report only what the text literally says. '
          'Do not guess a section, township, or range that is not written. If the text lists several tracts, '
          'set is_multi_tract true. If it says less/except/portion/part/off/lot or gives calls, set has_exclusions true. '
          'Return JSON only.')


def extract(text, model='quality-nothink'):
    body = {
        'model': model,
        'temperature': 0,
        'max_tokens': 600,
        'messages': [{'role': 'system', 'content': SYSTEM},
                     {'role': 'user', 'content': text}],
        'response_format': {'type': 'json_schema',
                            'json_schema': {'name': 'legal', 'schema': SCHEMA, 'strict': True}},
    }
    req = urllib.request.Request(BASE + '/chat/completions', data=json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json', 'Authorization': 'Bearer EMPTY'})
    with urllib.request.urlopen(req, timeout=300) as r:
        content = json.load(r)['choices'][0]['message']['content']
    m = re.search(r'\{.*\}', content, re.S)
    return json.loads(m.group(0) if m else content)


if __name__ == '__main__':
    model = 'quality-nothink'
    if len(sys.argv) > 2 and sys.argv[1] == '--model':
        model = sys.argv[2]
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            print(json.dumps({'text': line[:160], **extract(line, model)}))
        except Exception as e:
            print(json.dumps({'text': line[:160], 'error': str(e)[:200]}))
