"""Bounded local pilot for structured kitchen evidence. Atlas is read-only."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import as_completed
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from statistics import median
from tempfile import NamedTemporaryFile
from time import perf_counter

import requests
from dotenv import dotenv_values
from PIL import Image
from pymongo import MongoClient

from bulk_moondream import (PROJECTION, classification_urls, download_with_retry, parallel_classifier,
                           photo_references, trusted_photo)
from photo_inference import Inference, InferenceError, parse_response

RUBRIC = ("Judge only the visible kitchen. If this is not a kitchen or the view is too limited, return unknowns. "
          "Outdated: yes for visibly aged finishes or fixtures, no for clearly current finishes, unknown if unclear. "
          "Quality: 0-2 unusable or very basic, 3-4 basic, 5-6 standard, 7-8 upgraded, 9-10 high-end finish; "
          "null if finish quality cannot be judged. Do not lower quality solely for an older style. "
          "Condition: poor when visibly damaged, fair when visibly worn, good when visibly intact, unknown if unclear. "
          "Cosmetic potential: high for visibly outdated or worn finishes with no visible major damage, "
          "medium for some visible cosmetic opportunity, low for intact updated finishes, unknown if unclear. "
          "Do not infer hidden defects or renovation costs.")
OUTPUT = ('Return only JSON with keys outdated (yes/no/unknown), quality (integer 0-10 or null), '
          'condition (poor/fair/good/unknown), cosmetic_potential (low/medium/high/unknown).')
PROMPTS = {'direct-v1': f'{RUBRIC} {OUTPUT}',
           'observe-first-v1': f'Inspect cabinets, counters, backsplash, flooring and appliances before scoring. {RUBRIC} {OUTPUT}'}
LOCAL_URLS = {'http://127.0.0.1:11434', 'http://localhost:11434', 'http://host.docker.internal:11434'}


def valid_features(value):
    if not isinstance(value, dict) or set(value) != {'outdated', 'quality', 'condition', 'cosmetic_potential'}:
        raise ValueError('Wrong kitchen response fields')
    quality = value['quality']
    if (value['outdated'] not in ('yes', 'no', 'unknown')
            or (quality is not None and (type(quality) is not int or not 0 <= quality <= 10))
            or value['condition'] not in ('poor', 'fair', 'good', 'unknown')
            or value['cosmetic_potential'] not in ('low', 'medium', 'high', 'unknown')):
        raise ValueError('Invalid kitchen score or category')
    return value


def aggregate(rows):
    result = {}
    for key in ('outdated', 'condition', 'cosmetic_potential'):
        counts = Counter(row[key] for row in rows if row[key] != 'unknown')
        ordered = counts.most_common(2)
        result[key] = ordered[0][0] if ordered and (len(ordered) == 1 or ordered[0][1] > ordered[1][1]) else 'unknown'
    qualities = [row['quality'] for row in rows if row['quality'] is not None]
    result['quality'] = median(qualities) if qualities else None
    result['quality_range'] = [min(qualities), max(qualities)] if qualities else None
    result['photo_count'] = len(rows)
    return result


def stable_key(value):
    return sha256(value.encode()).hexdigest()


def kitchen_refs(doc):
    urls, _ = photo_references(doc)
    variants = classification_urls(urls)
    saved_kitchens = {row.get('photo_id') for row in doc.get('gallery_photo_labels') or []
                      if isinstance(row, dict) and row.get('category') == 'kitchen'}
    return {key: choices for key, choices in variants.items() if key in saved_kitchens}


def mls_day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        for pattern in ('%m/%d/%Y', '%B %d %Y %I:%M%p'):
            try:
                return datetime.strptime(value, pattern).date()
            except ValueError:
                pass
        try:
            return datetime.fromisoformat(value).date()
        except ValueError:
            pass
    return None


def historical_provenance(doc):
    contract = mls_day((doc.get('details') or {}).get('PURCHASE_CONTRACT_DATE'))
    observed = mls_day(doc.get('photo_gallery_fetched'))
    if observed and contract and observed > contract:
        return 'gallery_observed_after_contract'
    if observed and contract and observed < contract:
        return 'gallery_timestamp_before_contract_photo_identity_unverified'
    return 'gallery_timing_unknown'


def choose(client, size):
    mls, research = client.mls.mls_listings, client.flip_finder
    pairs = list(research.flipdb.find({'active': True, 'record_type': 'observed_short_hold_resale',
                                    'source.database': 'mls', 'source.collection': 'mls_listings'},
                                   {'buy_mls': 1, 'sell_mls': 1}))
    ids = {role: {row.get(key) for row in pairs if isinstance(row.get(key), str)}
           for role, key in [('purchase', 'buy_mls'), ('resale', 'sell_mls')]}
    projection = {**PROJECTION, 'photo_gallery_fetched': 1, 'details.PURCHASE_CONTRACT_DATE': 1}
    linked = defaultdict(list)
    for doc in mls.find({'LISTING_ID': {'$in': sorted(ids['purchase'] | ids['resale'])}}, projection):
        linked[doc['LISTING_ID']].append(doc)
    coverage, sample = {}, []
    kitchen_listings = {}
    closed_matches = {'MLS_STATUS': 'SLD', 'BUILDING_TYPE': {'$in': ['Detached', 'DE']},
                      'LISTING_ID': {'$nin': sorted(ids['purchase'] | ids['resale'])},
                      'gallery_photo_labels.category': 'kitchen'}
    candidates = {
        'comparison': list(mls.aggregate([{'$match': closed_matches}, {'$sample': {'size': 20}}, {'$project': projection}])),
        'active': list(mls.find({'MLS_STATUS': 'ACTV', 'BUILDING_TYPE': {'$in': ['Detached', 'DE']},
                                  'gallery_photo_labels.category': 'kitchen'}, projection).limit(40)),
    }
    for role, keys in ids.items():
        candidates[role] = [linked[key][0] for key in sorted(keys) if len(linked[key]) == 1]
    for group_index, role in enumerate(('purchase', 'resale', 'comparison', 'active')):
        galleries = []
        provenance = Counter()
        for doc in candidates[role]:
            refs = kitchen_refs(doc)
            if not refs:
                continue
            timing = 'current_active_gallery' if role == 'active' else historical_provenance(doc)
            provenance[timing] += 1
            galleries.append((doc, refs, timing))
        coverage[role] = {'requested_listing_ids': len(ids[role]) if role in ids else None,
                          'listings_examined': len(candidates[role]), 'listings_with_current_kitchen_labels': len(galleries),
                          'photo_timing': dict(provenance)}
        kitchen_listings[role] = {doc['LISTING_ID'] for doc, _, _ in galleries}
        galleries.sort(key=lambda entry: stable_key(entry[0]['LISTING_ID']))
        quota = size // 4 + int(group_index < size % 4)
        options = []
        for doc, refs, timing in galleries:
            for photo_id, urls in list(refs.items())[:2]:
                options.append({'side': role, 'source_mls': doc.get('SOURCE_MLS'), 'listing_id': doc['LISTING_ID'],
                                'timing': timing, 'photo_id': photo_id, 'urls': urls})
            if len(options) >= quota:
                break
        sample.extend(options[:quota])
    coverage['room_review_records'] = research.photo_reviews.count_documents({'category': 'kitchen'})
    coverage['pairs_with_kitchen_labels_on_both_sides'] = sum(
        row.get('buy_mls') in kitchen_listings['purchase'] and row.get('sell_mls') in kitchen_listings['resale']
        for row in pairs
    )
    return coverage, sample[:size]


def local_model(engine):
    engine.verify_vision()
    with engine.session.get(f'{engine.ollama_url}/api/tags', timeout=10, allow_redirects=False) as response:
        response.raise_for_status()
        tags = response.json()['models']
    return next(row['digest'] for row in tags if row['name'] == engine.model)


def infer(engine, prompt, image):
    if engine.model.startswith('gemma'):
        return valid_features(engine.json(prompt, image=image, tokens=128))
    reply = engine._local_request('/api/generate', {'model': engine.model, 'stream': False,
        'keep_alive': '10m', 'prompt': prompt, 'images': [image['data']],
        'options': {'temperature': 0, 'num_predict': 96}}, timeout=engine.ollama_timeout)
    if reply.get('done_reason') == 'length':
        raise ValueError('Truncated response')
    return valid_features(parse_response(reply.get('response'), 'Ollama'))


def score_photo(http, engine, photo_id, urls, digest, *, cache_path):
    started = perf_counter()
    for url in urls:
        try:
            image = download_with_retry(http, url)
            break
        except (requests.RequestException, ValueError, OSError, Image.DecompressionBombError):
            continue
    else:
        return {'download': 'unavailable', 'seconds': perf_counter() - started, 'prompts': {}}
    image_hash = stable_key(image['data'])
    results = {}
    with closing(sqlite3.connect(cache_path, timeout=10)) as db:
        for version, prompt in PROMPTS.items():
            key = stable_key(json.dumps([photo_id, image_hash, engine.model, digest, version, prompt]))
            existing = db.execute('SELECT features FROM scores WHERE key=?', (key,)).fetchone()
            if existing:
                results[version] = {'status': 'cached', 'features': json.loads(existing[0])}
                continue
            try:
                features = infer(engine, prompt, image)
            except InferenceError:
                results[version] = {'status': 'inference_error'}
                continue
            except ValueError:
                results[version] = {'status': 'invalid_response'}
                continue
            with db:
                db.execute('INSERT OR IGNORE INTO scores VALUES (?, ?)', (key, json.dumps(features)))
            results[version] = {'status': 'valid', 'features': features}
    return {'download': 'ok', 'seconds': perf_counter() - started, 'image_hash': image_hash,
            'prompts': results, 'source_photo_url': url}


def write(path, data):
    with NamedTemporaryFile('w', dir=path.parent, delete=False) as temporary:
        json.dump(data, temporary, indent=2, allow_nan=False)
        name = temporary.name
    os.replace(name, path)


def human_agreement(pilot, reviews):
    by_id = {row['id']: row for row in pilot['photos'] if row['download'] == 'ok'}
    paired = []
    for row in reviews:
        if row['review'] is None:
            continue
        photo = by_id.get(row['id'])
        if not photo or row.get('image_hash') != photo['image_hash']:
            raise ValueError('A reviewed photo does not match the pilot image hash.')
        paired.append((photo, valid_features(row['review'])))
    if len({row['id'] for row, _ in paired}) != len(paired):
        raise ValueError('Review a photo only once.')
    result = {}
    for version in pilot['prompts']:
        metrics = {key: {'compared': 0, 'matches': 0} for key in ('outdated', 'condition', 'cosmetic_potential')}
        differences = []
        quality_expected = 0
        for photo, reference in paired:
            predicted = photo['prompts'].get(version, {}).get('features', {})
            for key, counts in metrics.items():
                if reference[key] != 'unknown':
                    counts['compared'] += 1
                    counts['matches'] += predicted.get(key) == reference[key]
            if reference['quality'] is not None:
                quality_expected += 1
                if predicted.get('quality') is not None:
                    differences.append(abs(predicted['quality'] - reference['quality']))
        result[version] = {**metrics, 'quality': {'human_scores': quality_expected,
            'model_scores': len(differences), 'mean_absolute_error': sum(differences) / len(differences) if differences else None}}
    return {'photos_reviewed': len(paired), 'agreement': result}


def active_preview(pilot):
    """Show conservative prompt consensus for the small current-active pilot."""
    grouped = defaultdict(dict)
    for row in pilot['photos']:
        if (row['side'] != 'active' or row['timing'] != 'current_active_gallery'
                or not row.get('source_mls')):
            continue
        answers = [entry['features'] for entry in row['prompts'].values() if 'features' in entry]
        if len(answers) != len(pilot['prompts']):
            continue
        features = {}
        for field in ('outdated', 'condition', 'cosmetic_potential'):
            values = {answer[field] for answer in answers}
            features[field] = values.pop() if len(values) == 1 else 'unknown'
        quality = [answer['quality'] for answer in answers]
        features['quality'] = median(quality) if None not in quality and max(quality) - min(quality) <= 1 else None
        grouped[row['source_mls'], row['listing_id']].setdefault(row['image_hash'], (row['photo_id'], features))
    listings = [{'source_mls': source, 'listing_id': listing, 'photo_ids': [photo_id for photo_id, _ in rows.values()],
                 **aggregate([features for _, features in rows.values()])} for (source, listing), rows in grouped.items()]
    return {'version': 1, 'as_of': pilot['as_of'], 'model': pilot['model'], 'model_digest': pilot['model_digest'],
            'prompt_versions': list(pilot['prompts']), 'listings': listings}


def run(uri, endpoint, model, size, workers, directory, reference=None):
    now = datetime.now(timezone.utc)
    with MongoClient(uri, serverSelectionTimeoutMS=15000) as client:
        coverage, sample = choose(client, size)
    if reference:
        sample = json.loads(reference.read_text())
        if (not isinstance(sample, list) or not 1 <= len(sample) <= size
                or any(not row['urls'] or not all(map(trusted_photo, row['urls']))
                       or row['photo_id'] not in classification_urls(row['urls']) for row in sample)):
            raise ValueError('Reference manifest must contain matching trusted gallery photos within the sample limit.')
    write(directory / 'coverage.json', coverage)
    write(directory / 'sample.json', sample)
    cache_path = directory / 'cache.sqlite3'
    fd = os.open(cache_path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(cache_path)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS scores (key TEXT PRIMARY KEY, features TEXT NOT NULL)')
    make_engine = partial(Inference, local=True, model=model, ollama_url=endpoint, ollama_timeout=45)
    with ExitStack() as stack:
        control = make_engine()
        stack.callback(control.session.close)
        digest = local_model(control)
        classify, pool = parallel_classifier(stack, make_engine, workers, partial(score_photo, cache_path=cache_path))
        started = perf_counter()
        jobs = {pool.submit(classify, row['photo_id'], row['urls'], digest): (i, row)
                for i, row in enumerate(sample, 1)}
        records = []
        for future in as_completed(jobs):
            i, row = jobs[future]
            result = future.result()
            records.append({'id': i, **{key: value for key, value in row.items() if key != 'urls'}, **result})
            print(f'Kitchen pilot {len(records)}/{len(sample)} photographs complete', flush=True)
        elapsed = perf_counter() - started
    features = defaultdict(dict)
    for row in records:
        for prompt, result in row['prompts'].items():
            if 'features' in result:
                features[row['side'], row['source_mls'], row['listing_id'], prompt].setdefault(row['image_hash'], result['features'])
    write(directory / 'human-review-template.json', [
        {'id': row['id'], 'photo_url': row.pop('source_photo_url'), 'image_hash': row['image_hash'], 'review': None}
        for row in sorted(records, key=lambda row: row['id']) if row['download'] == 'ok'
    ])
    listings = [{'side': key[0], 'source_mls': key[1], 'listing_id': key[2], 'prompt_version': key[3], **aggregate(rows.values())}
                for key, rows in sorted(features.items())]
    stats = {v: dict(Counter(row['prompts'].get(v, {}).get('status', 'download_unavailable') for row in records)) for v in PROMPTS}
    both = [row for row in records if all('features' in row['prompts'].get(v, {}) for v in PROMPTS)]
    agreement = {field: sum(row['prompts'][next(iter(PROMPTS))]['features'][field] ==
                           row['prompts']['observe-first-v1']['features'][field] for row in both)
                 for field in ('outdated', 'quality', 'condition', 'cosmetic_potential')}
    write(directory / 'pilot.json', {'as_of': now.isoformat(), 'model': model, 'model_digest': digest, 'prompts': PROMPTS,
         'workers': workers, 'elapsed_seconds': elapsed, 'coverage': coverage, 'prompt_outcomes': stats,
         'both_prompts_valid': len(both), 'exact_agreement_by_field': agreement,
         'photos': sorted(records, key=lambda row: row['id']), 'listing_features': listings})
    print(json.dumps({'sample': len(records), 'elapsed_seconds': round(elapsed, 1), 'prompt_outcomes': stats, 'agreement': agreement}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--model', default='moondream:latest')
    parser.add_argument('--ollama-url', default='http://127.0.0.1:11434')
    parser.add_argument('--sample', type=int, default=12)
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--reference', type=Path, help='replay a previous private sample.json manifest')
    parser.add_argument('--reviewed', type=Path, help='compare completed human review with output-dir/pilot.json')
    parser.add_argument('--export-active-preview', type=Path, help='write the unreviewed active pilot to a private UI snapshot')
    args = parser.parse_args()
    if args.reviewed:
        pilot_file = args.output_dir / 'pilot.json'
        reviewed = human_agreement(json.loads(pilot_file.read_text()), json.loads(args.reviewed.read_text()))
        write(args.output_dir / 'human-agreement.json', reviewed)
        print(json.dumps(reviewed, indent=2))
        return
    if args.export_active_preview:
        pilot = json.loads((args.output_dir / 'pilot.json').read_text())
        preview = active_preview(pilot)
        if not preview['listings']:
            parser.error('The pilot contains no usable active previews.')
        write(args.export_active_preview, preview)
        print(f"Exported {len(preview['listings'])} unreviewed active pilot listings.")
        return
    if args.ollama_url not in LOCAL_URLS or not 4 <= args.sample <= 40 or not 1 <= args.workers <= 8:
        parser.error('Use the local Ollama host, a sample of 4–40 photos, and 1–8 workers.')
    uri = os.getenv('MONGODB_URI') or os.getenv('MONGO_URI')
    if not uri and args.env_file:
        values = dotenv_values(args.env_file)
        uri = values.get('MONGODB_URI') or values.get('MONGO_URI')
    if not uri:
        parser.error('Set MONGODB_URI or MONGO_URI.')
    args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    run(uri, args.ollama_url, args.model, args.sample, args.workers, args.output_dir, args.reference)


if __name__ == '__main__':
    main()
