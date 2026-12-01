"""Project the saved V3 snapshots to the public service's filter-only format."""
import argparse
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

KITCHEN_TYPES = {'dated', 'mixed', 'contemporary'}
GALLERY = re.compile(r'[0-9a-f]{64}')


def project(scores, kitchens):
    if (scores.get('version') != 3 or kitchens.get('version') != 3 or not scores.get('as_of')
            or scores['as_of'] != kitchens.get('as_of')):
        raise ValueError('V3 snapshots are from different refreshes. Retry after scoring finishes.')
    population = scores['population']
    if type(population) is not int or population < 0 or len(scores['scores']) != population:
        raise ValueError('Expected all ranks in the eligible scored population.')
    listings = {}
    ranks = set()
    for row in scores['scores']:
        source, listing, rank = row['source_mls'], row['mls_id'], row['rank']
        if (not all(isinstance(value, str) and value for value in (source, listing))
                or type(rank) is not int or not 1 <= rank <= population or rank in ranks):
            raise ValueError('Invalid V3 source, listing or rank.')
        group = listings.setdefault(source, {})
        if listing in group:
            raise ValueError('Duplicate V3 listing.')
        group[listing] = {'rank': rank}
        ranks.add(rank)
    for source, observations in kitchens['listings'].items():
        for listing, observation in observations.items():
            modernity = observation.get('features', {}).get('modernity')
            gallery = observation.get('gallery')
            if modernity in KITCHEN_TYPES and isinstance(gallery, str) and GALLERY.fullmatch(gallery):
                listings.setdefault(source, {}).setdefault(listing, {}).update(modernity=modernity, gallery=gallery)
    return {'version': 3, 'as_of': scores['as_of'], 'population': population, 'listings': listings}


def authorized_projection(snapshot, policy):
    if (snapshot.get('version') != 3 or type(snapshot.get('population')) is not int
            or not isinstance(snapshot.get('listings'), dict)):
        raise ValueError('Invalid public V3 filter snapshot.')
    allowed = {}
    for source, rule in policy['sources'].items():
        if rule.get('production_approved') is not True:
            continue
        fields = rule.get('allow', {})
        displays = rule.get('internet_display_values', {}).values()
        grants = set()
        for feature, prerequisite in (('flip_potential', 'facts'), ('kitchen_type', 'media')):
            required = {feature, prerequisite}
            if all(fields.get(field) is True for field in required) and any(
                    isinstance(display, list) and required <= set(display) for display in displays):
                grants.add(feature)
        if grants:
            allowed[source] = grants
    if not allowed:
        raise ValueError('The installed MLS policy has no public V3 grants.')
    scoped = {}
    for source, grants in allowed.items():
        permitted_fields = set()
        if 'flip_potential' in grants:
            permitted_fields.add('rank')
        if 'kitchen_type' in grants:
            permitted_fields.update(('modernity', 'gallery'))
        scoped[source] = entries = {}
        for listing, observation in snapshot['listings'].get(source, {}).items():
            row = {key: observation[key] for key in permitted_fields if key in observation}
            if row:
                entries[listing] = row
    return {**snapshot, 'listings': scoped}


def write_snapshot(filename, data):
    # The Ubuntu deployment host still uses Python 3.5 for the installer.
    with NamedTemporaryFile(mode='w', dir=str(filename.parent), delete=False) as temp:
        try:
            json.dump(data, temp, separators=(',', ':'))
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, str(filename))
        finally:
            try:
                os.unlink(temp.name)
            except FileNotFoundError:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--score-dir', type=Path, default=Path('output/flip-scores'))
    parser.add_argument('--install', type=Path, help='install a filter snapshot under the adjacent MLS policy')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    if args.install:
        snapshot = json.loads(args.install.read_text())
        policy = json.loads(args.output.with_name('live-policy.json').read_text())
        data = authorized_projection(snapshot, policy)
    else:
        data = project(*(json.loads((args.score_dir / name).read_text())
                         for name in ('v3-active.json', 'v3-kitchens.json')))
    write_snapshot(args.output, data)


if __name__ == '__main__':
    main()
