"""Publish private active scores from a frozen model or an existing report."""
from __future__ import annotations

import argparse
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


def build_snapshot(rows, population, as_of):
    if type(population) is not int or not 0 < len(rows) <= population:
        raise ValueError('Expected a nonempty score set and its original population size.')
    timestamp = datetime.fromisoformat(as_of.replace('Z', '+00:00'))
    if timestamp.tzinfo is None:
        raise ValueError('Scores require a timestamp with time zone.')
    scores, keys = [], set()
    for row in rows:
        source, listing, score, rank = (row[key] for key in ('source_mls', 'mls_id', 'score', 'rank'))
        key = source, listing
        if (not all(isinstance(value, str) and value for value in key) or key in keys
                or type(rank) is not int or not 1 <= rank <= population
                or type(score) not in (int, float) or not math.isfinite(score)):
            raise ValueError('Invalid score row or duplicate listing identity.')
        keys.add(key)
        scores.append({'source_mls': source, 'mls_id': listing, 'rank': rank, 'score': score})
    return {'version': 1, 'as_of': timestamp.astimezone(timezone.utc).isoformat(),
            'population': population, 'scores': scores}


def from_report(path):
    report = json.loads(path.read_text())
    return build_snapshot(report.get('shortlist', report.get('flagged')), report['active']['scored'], report['as_of'])


def from_model(path, uri, now):
    from joblib import load
    from pymongo import MongoClient
    from . import flip_opportunities as classifier

    artifact = load(path)
    if artifact['version'] != 1:
        raise ValueError('Unsupported frozen classifier version.')
    projection = {key: value for key, value in classifier.PROJECTION.items() if key != '_history'}
    with MongoClient(uri, serverSelectionTimeoutMS=15000) as client:
        active = client.mls.mls_listings.find({'MLS_STATUS': {'$in': classifier.ACTIVE}}, projection, batch_size=1000)
        rows, _ = classifier.active_candidates(active, now, artifact['model'], set(artifact['counties']),
                                               include_remarks=False, round_scores=False)
    return build_snapshot(rows, len(rows), now.isoformat())


def atomic_write(path, write):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=f'.{path.name}.', delete=False) as temp:
        try:
            write(temp)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--report', type=Path, help='previous report containing saved scores')
    mode.add_argument('--model', type=Path, help='trusted, locally generated frozen model artifact')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--env-file', type=Path)
    args = parser.parse_args()
    if args.report:
        snapshot = from_report(args.report)
    else:
        uri = os.getenv('MONGODB_URI') or os.getenv('MONGO_URI')
        if not uri and args.env_file:
            from dotenv import dotenv_values
            values = dotenv_values(args.env_file)
            uri = values.get('MONGODB_URI') or values.get('MONGO_URI')
        if not uri:
            parser.error('Set MONGODB_URI or MONGO_URI.')
        from pymongo.errors import PyMongoError
        try:
            snapshot = from_model(args.model, uri, datetime.now(timezone.utc))
        except PyMongoError as error:
            parser.exit(1, f'Atlas read failed ({type(error).__name__}). Existing snapshot retained.\n')
    atomic_write(args.output, lambda handle: handle.write((json.dumps(snapshot, allow_nan=False) + '\n').encode()))
    print(f"Saved {len(snapshot['scores']):,} of {snapshot['population']:,} scores.")


if __name__ == '__main__':
    main()
