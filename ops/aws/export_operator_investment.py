"""Publish Flip Finder estimates without comparable records or private source notes."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

INPUTS = (
    'purchase', 'resale', 'renovation', 'target', 'months', 'loan_percent', 'interest_percent',
    'points_percent', 'purchase_percent', 'sale_percent', 'tax_percent', 'contingency_percent',
    'hoa_monthly', 'insurance_monthly', 'utilities_monthly',
)
COST_FIELDS = ('task', 'unit', 'low', 'base', 'high')
PLANS = {'light': 'Light cosmetic refresh', 'standard': 'Standard flip renovation', 'major': 'Major renovation'}
QUALITY = {'Strong comparable evidence', 'Limited comparable evidence', 'Insufficient comparable evidence', 'High', 'Medium', 'Low', 'Very low'}


def select(row, fields):
    return {field: row[field] for field in fields if field in row}


def cost(row):
    return {**select(row, COST_FIELDS), 'source': 'Flip Finder provisional cost catalog'}


def public_scope(scope):
    if not scope:
        return None
    plans = []
    for plan in scope['plans']:
        if plan['id'] not in PLANS:
            continue
        public = {**select(plan, ('id', 'low', 'base', 'high', 'partial')), 'label': PLANS[plan['id']],
                  'priced': [cost(row) for row in plan.get('priced', ())],
                  'allowances': [cost(row) for row in plan.get('allowances', ())],
                  'unresolved': [{'area': row['area'], 'note': 'Cost and scope require verification.'}
                                 for row in plan.get('unresolved', ())]}
        if plan.get('unavailable'):
            public['unavailable'] = 'The saved assessment did not support this plan.'
        if plan.get('arv_blocker'):
            public['arv_blocker'] = 'Verify that the proposed work supports the resale condition.'
        plans.append(public)
    if not plans:
        return None
    return {**select(scope, ('catalog', 'recommended', 'resolved', 'total')), 'plans': plans,
            'coverage': [select(area, ('label', 'status')) for area in scope.get('coverage', ())]}


def projection(snapshot):
    listings = {}
    for public_id, entry in snapshot['listings'].items():
        if not re.fullmatch(r'[0-9a-f]{32}', public_id):
            raise ValueError('Expected opaque publication IDs')
        row = {**select(entry, ('gallery', 'subject', 'room_gallery', 'financial_version', 'arv_as_of', 'comps_count', 'kitchen_type',
                                       'listing_identity', 'gallery_checked', 'valuation_method', 'valuation_kind',
                                       'arv_limitation')),
               'inputs': select(entry['inputs'], INPUTS),
               'budget': {'partial': bool(entry['budget'].get('partial')),
                          'items': [cost(item) for item in entry['budget'].get('items', ())]},
               'hoa_basis': 'Verify applicable HOA dues.',
               'scope': public_scope(entry.get('scope'))}
        for key in ('arv_range', 'as_is_range'):
            if entry.get(key):
                row[key] = select(entry[key], ('low', 'base', 'high'))
        if isinstance(entry.get('underwriting'), dict):
            row['underwriting'] = select(entry['underwriting'], ('offer', 'renovation', 'profit', 'roi', 'confidence',
                                                                 'asking', 'minimum', 'target'))
        if entry.get('arv_quality') in QUALITY:
            row['arv_quality'] = entry['arv_quality']
        listings[public_id] = row
    return {'version': snapshot['version'], 'publication': 'flip-finder-investment',
            'published_at': datetime.now(timezone.utc).isoformat(), 'listings': listings}


INSTALL = """set -eu
umask 077
cd /mnt/extra500/flip_finder/buyer-publisher/input
incoming=$(mktemp .operator-investment.XXXXXXXX)
trap 'rm -f "$incoming"' EXIT
cat > "$incoming"
mv "$incoming" operator-investment.json
"""


def publish(destination, payload):
    if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*', destination):
        raise ValueError('Expected the configured SSH destination in user@host form')
    subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', destination, INSTALL],
                   input=payload.encode(), check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('preview', type=Path)
    parser.add_argument('output', nargs='?', type=Path)
    parser.add_argument('--destination')
    args = parser.parse_args()
    if (args.output is None) == (args.destination is None):
        parser.error('Supply either a local output path or an SSH destination')
    snapshot = projection(json.loads(args.preview.read_text()))
    payload = json.dumps(snapshot, separators=(',', ':'), allow_nan=False)
    if args.destination:
        publish(args.destination, payload)
    else:
        with NamedTemporaryFile('w', dir=str(args.output.parent), delete=False) as temp:
            temp.write(payload)
        Path(temp.name).replace(args.output)


if __name__ == '__main__':
    main()
