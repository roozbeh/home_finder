"""Local V3 kitchen extraction and the historical-to-active workflow."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep
import base64
import fcntl
import json
import os
import re
import subprocess

from PIL import Image, ImageOps
from pymongo import MongoClient
from pymongo.errors import PyMongoError
import requests

from bulk_moondream import classification_urls, photo_references, trusted_photo
from flip_finder import flip_opportunities as baseline
from flip_finder.classifier_snapshot import atomic_write
from flip_finder.kitchen_v2_cohort import choose_ordinary, freeze_cutoff, historical_candidates, listing_identity, split
from flip_finder.kitchen_v2_training import get_json, put_json
from flip_finder.normalize import parse_datetime
from kitchen_backfill_v2 import DB_NAME as V2_DB_NAME
from kitchen_backfill_v2 import ENDPOINT, LOCAL_MONGO, batches, env_uri, identity, now
from kitchen_pilot import historical_provenance, kitchen_refs
from kitchen_v3_evidence import GALLERY_FIELDS, gallery_fingerprint
from photo_inference import Inference, InferenceError, parse_response

SPEC = get_json(Path(__file__).with_name('kitchen_v3_recipe.json'))
FIELDS = tuple(SPEC['schema'])
MODEL = SPEC['model']
ROOT = Path('output/kitchen-v3')
SCORES = Path('output/flip-scores')
DB_NAME = 'flip_finder_kitchen_v3'
GALLERY = {**GALLERY_FIELDS, 'details.PURCHASE_CONTRACT_DATE': 1, '_id': 0}
ACTIVE_PROJECTION = {**{k: v for k, v in baseline.PROJECTION.items() if k != '_history'},
                     **GALLERY, 'STREET_ADDRESS': 1}
DISCLOSURE = re.compile(r'concept|render|staged|propos|renovat|virtua|illustrat|potential', re.I)
RETRY_DELAYS = (0, 30, 120)


def cache_key(recipe, hashes):
    return identity(recipe, hashes)


def verify_recipe():
    with requests.Session() as http:
        http.trust_env = False
        version = http.get(f'{ENDPOINT}/api/version', timeout=10).json()['version']
        model = next((item for item in http.get(f'{ENDPOINT}/api/tags', timeout=10).json()['models']
                      if item['name'] == MODEL), None)
    if not model:
        raise InferenceError(f'{MODEL} is unavailable in local Ollama')
    engine = Inference(local=True, model=MODEL, ollama_url=ENDPOINT)
    try:
        engine.verify_vision()
        if 'thinking' not in engine.capabilities:
            raise InferenceError(f'{MODEL} did not advertise a thinking control')
    finally:
        engine.session.close()
    recipe = {'configuration': SPEC, 'model_digest': model['digest'], 'ollama_version': version,
              'prompt_sha256': sha256(SPEC['prompt'].encode()).hexdigest()}
    return {**recipe, 'recipe': identity(recipe)}


def seed_cache(db, recipe, path):
    if not path.exists():
        return 0
    prior = get_json(path)
    if any(prior.get(field) != SPEC[field] for field in ('prompt', 'schema', 'options')):
        return 0
    inserted = 0
    for run in prior['runs']:
        config = run['config']
        if (config['model'] != MODEL or config['digest'] != recipe['model_digest']
                or config.get('server') != recipe['ollama_version'] or config.get('thinking') is not False
                or config.get('workers') != SPEC['workers'] or config['prompt'] != 'extract'):
            continue
        for result in run['results']:
            if not result['valid'] or len(result['hashes']) != SPEC['max_images']:
                continue
            values = validate(result['values'])
            key = cache_key(recipe['recipe'], result['hashes'])
            inserted += db.inferences.update_one({'_id': key}, {'$setOnInsert': {
                **recipe, 'features': values, 'hashes': result['hashes'],
                'cached_at': now(), 'origin': 'kitchen-angle-count'}}, upsert=True).upserted_id is not None
    return inserted


def prior_room_labels(db):
    plan = get_json(Path('output/kitchen-backfill-v2/plan.json'))
    lookup = {task['key']: (task['source'], task['listing']) for task in plan.get('tasks', [])
              if task['stage'] == 'ordinary' and task.get('discover')}
    if not lookup:
        return {}
    return {lookup[row['_id']]: row['kitchen_ids'] for batch in batches(lookup)
            for row in db.client[V2_DB_NAME].room_discovery.find(
                {'_id': {'$in': batch}, 'recipe': plan['recipe'], 'model': 'moondream:latest'},
                {'kitchen_ids': 1}) if row.get('kitchen_ids')}


def ordered_kitchens(doc, prior_ids=()):
    if not prior_ids:
        return kitchen_refs(doc)
    kitchen_ids = set(kitchen_refs(doc))
    labeled = {row.get('photo_id') for row in doc.get('gallery_photo_labels') or []
               if isinstance(row, dict) and row.get('category')}
    eligible = kitchen_ids | (set(prior_ids) - labeled)
    return {key: urls for key, urls in classification_urls(photo_references(doc)[0]).items()
            if key in eligible}


def make_history(atlas, recipe, ordinary_limit, prior_labels):
    stamp = now()
    listings = atlas.mls.mls_listings
    buys, resales = set(), set()
    for pair in atlas.flip_finder.flipdb.find({}, {'_id': 0, 'buy_mls': 1, 'sell_mls': 1}):
        for field, side in (('buy_mls', buys), ('sell_mls', resales)):
            if isinstance(pair.get(field), str) and pair[field]:
                side.add(pair[field])
    cohort, quality = historical_candidates(listings, stamp.date())
    known = {(row['source'], row['listing']): row for row in cohort if row['label'] is not None}
    groups = {'purchase': [], 'ordinary': [], 'resale': []}
    counts = {}
    read = {**GALLERY, 'SOURCE_MLS': 1, 'LISTING_ID': 1}
    ids = sorted(buys | resales | {key[1] for key in known})
    for batch in batches(ids):
        for doc in listings.find({'LISTING_ID': {'$in': batch}}, read):
            key = listing_identity(doc)
            if not key:
                continue
            count = counts[key] = len(ordered_kitchens(doc, prior_labels.get(key, ())))
            if key in known:
                known[key].update(kitchen_count=count, gallery_count=count)
            for role, side in (('purchase', buys), ('resale', resales)):
                if key[1] in side:
                    groups[role].append([*key, role])
    ordinary = choose_ordinary(known.values(), buys | resales, ordinary_limit or len(known))
    groups['ordinary'] = [[r['source'], r['listing'], 'ordinary'] for r in ordinary]
    groups['purchase'].sort(key=lambda t: (not counts[tuple(t[:2])], tuple(t[:2]) not in known, t))
    groups['resale'].sort(key=lambda t: (not counts[tuple(t[:2])], t))
    chosen = {tuple(t[:2]) for role in ('purchase', 'ordinary') for t in groups[role]}
    history = [r for key, r in known.items() if key in chosen and key[1] not in resales and r.get('kitchen_count')]
    cutoff = freeze_cutoff(history, stamp.date())
    train, test = split(history, stamp.date(), cutoff)
    return {**recipe, 'plan_version': 2, 'as_of': stamp.isoformat(), 'cutoff': cutoff.isoformat(), 'groups': groups,
            'history': history, 'summary': {'outcomes': dict(Counter(r['kind'] for r in cohort)),
            'quality': dict(quality), 'available_observed': len(known),
            'existing_ordinary_moondream_galleries': len(prior_labels),
            'categorized_observed': sum(bool(r.get('kitchen_count')) for r in known.values()),
            'excluded_resale_role': sum(key in chosen and key[1] in resales for key in known),
            'train_potential': dict(Counter(str(r['label']) for r in train)),
            'test_potential': dict(Counter(str(r['label']) for r in test))}}


def active_inventory(atlas, stamp):
    query = {'MLS_STATUS': {'$in': baseline.ACTIVE}, 'RAW_STATUS': {'$in': baseline.ACTIVE}}
    for doc in atlas.mls.mls_listings.find(query, ACTIVE_PROJECTION, batch_size=350):
        seen = parse_datetime(doc.get('active_last_seen_at'))
        if (listing_identity(doc) and seen and stamp - timedelta(days=7) <= seen <= stamp
                and not doc.get('active_missing_since') and (doc.get('details') or {}).get('status') in baseline.ACTIVE
                and baseline.for_sale(doc)):
            yield doc


def compile_ocr(output):
    source = Path(__file__).with_name('kitchen_v3_ocr.swift')
    binary = output / f'apple-vision-{sha256(source.read_bytes()).hexdigest()[:12]}'
    if not binary.exists():
        subprocess.run(['swiftc', '-module-cache-path', str(output / 'swift-cache'), str(source),
                        '-o', str(binary)], check=True, timeout=180)
    return binary


def fetch_jpeg(http, urls):
    for url in urls:
        if not trusted_photo(url):
            continue
        try:
            with http.get(url, stream=True, allow_redirects=False, timeout=(8, 30)) as response:
                response.raise_for_status()
                if 300 <= response.status_code < 400 or not response.headers.get('Content-Type', '').lower().startswith('image/'):
                    continue
                body = bytearray()
                for chunk in response.iter_content(65_536):
                    body.extend(chunk)
                    if len(body) > 12_000_000:
                        raise ValueError('Media byte limit')
            with Image.open(BytesIO(body)) as original:
                image = ImageOps.exif_transpose(original).convert('RGB')
            image.thumbnail((SPEC['resolution'], SPEC['resolution']))
            output = BytesIO()
            image.save(output, format='JPEG', quality=SPEC['jpeg_quality'], optimize=True)
            return sha256(body).hexdigest(), output.getvalue(), list(image.size)
        except (requests.RequestException, OSError, ValueError, Image.DecompressionBombError):
            continue
    raise ValueError('Kitchen photo download or decode failed')


def save_jpeg(folder, digest, data):
    path = folder / f'{digest}.jpg'
    if not path.is_file():
        atomic_write(path, lambda handle: handle.write(data))
    return path


def disclosed(db, ocr, file, digest, *, version=SPEC['ocr_version'], pattern=DISCLOSURE):
    key = identity(version, digest)
    saved = db.screenings.find_one({'_id': key})
    if saved is not None:
        return saved['excluded']
    result = subprocess.run([str(ocr.resolve()), str(file)], capture_output=True, check=True, timeout=35)
    lines = json.loads(result.stdout).get(digest)
    if lines is None:
        raise ValueError('Apple Vision failed to screen the photo')
    excluded = bool(pattern.search(' '.join(lines)))
    db.screenings.update_one({'_id': key}, {'$setOnInsert': {'excluded': excluded, 'checked_at': now(),
                             'version': version}}, upsert=True)
    return excluded


def validate(values):
    if set(values) != set(FIELDS) or any(values[k] not in SPEC['schema'][k] for k in FIELDS):
        raise ValueError('Gemma response did not match the eight-field schema')
    return values


def infer(jpegs):
    engine = Inference(local=True, model=MODEL, ollama_url=ENDPOINT)
    try:
        request = {'model': MODEL, 'stream': False, 'keep_alive': '5m', 'think': False,
                   'messages': [{'role': 'user', 'content': SPEC['prompt'], 'images': [
                       base64.b64encode(jpeg).decode('ascii') for jpeg in jpegs]}],
                   'options': SPEC['options']}
        reply = engine._local_request('/api/chat', request, timeout=165)
        if reply.get('done_reason') == 'length':
            raise ValueError('Truncated Gemma response')
        return validate(parse_response(reply.get('message', {}).get('content'), 'Ollama'))
    finally:
        engine.session.close()


def extract(db, doc, ocr, media, recipe, prior_ids=(), *, allow_missing=False):
    selected, jpegs = [], []
    seen, source_hashes = set(), set()
    skipped = Counter()
    with requests.Session() as http:
        for photo_id, urls in ordered_kitchens(doc, prior_ids).items():
            try:
                raw_digest, jpeg, dims = fetch_jpeg(http, urls)
            except ValueError:
                if not allow_missing:
                    raise
                skipped['failed_download'] += 1
                continue
            digest = sha256(jpeg).hexdigest()
            if digest in seen or raw_digest in source_hashes:
                skipped['duplicate'] += 1
                continue
            seen.add(digest)
            source_hashes.add(raw_digest)
            path = save_jpeg(media, digest, jpeg)
            if disclosed(db, ocr, path, digest):
                skipped['disclosure'] += 1
                continue
            selected.append({'photo_id': photo_id, 'sha256': digest, 'source_sha256': raw_digest,
                             'dimensions': dims})
            jpegs.append(jpeg)
            if len(selected) == SPEC['max_images']:
                break
    if not selected:
        return {'status': 'failed' if skipped['failed_download'] else 'no_eligible_photos',
                'photos': [], 'skipped': dict(skipped)}
    hashes = [photo['sha256'] for photo in selected]
    key = cache_key(recipe['recipe'], hashes)
    saved = db.inferences.find_one({'_id': key})
    values = saved['features'] if saved else infer(jpegs)
    if not saved:
        db.inferences.update_one({'_id': key}, {'$setOnInsert': {
            **recipe, 'features': values, 'hashes': hashes, 'cached_at': now(),
            'origin': 'v3'}}, upsert=True)
    return {'status': 'complete', 'photos': selected, 'skipped': dict(skipped), 'features': values,
            'cache_hit': bool(saved), 'inference_key': key}


def process(source, db, task, recipe, output, ocr, *, retry_failed=False, active_docs=None, prior_labels=None):
    origin, listing, role = task
    doc = (active_docs[origin, listing] if active_docs is not None else
           source.find_one({'SOURCE_MLS': origin, 'LISTING_ID': listing}, GALLERY))
    prior_ids = (prior_labels or {}).get((origin, listing), ()) if role == 'ordinary' else ()
    gallery = gallery_fingerprint(doc or {})
    if prior_ids:
        gallery = identity(gallery, prior_ids)
    key = identity(recipe['recipe'], origin, listing, role)
    previous = db.observations.find_one({'_id': key}, {'gallery': 1, 'status': 1, 'attempts': 1,
                                                        'retry_at': 1, 'skipped.failed_download': 1})
    attempts = 0
    if previous and previous['gallery'] == gallery:
        status = previous['status']
        partial = status == 'complete' and previous.get('skipped', {}).get('failed_download')
        if status == 'no_eligible_photos' or (status == 'complete' and not partial):
            return 'unchanged'
        if (status == 'failed' or partial) and not retry_failed:
            return 'unchanged'
        if status == 'retry':
            attempts = previous['attempts']
            delay = (previous['retry_at'] - now().replace(tzinfo=None)).total_seconds()
            if delay > 0:
                sleep(delay)
    attempts += 1
    result = {'status': 'no_eligible_photos', 'photos': []}
    try:
        if doc:
            media = SCORES / 'v3-evidence' if role == 'active' else output / 'media'
            result = extract(db, doc, ocr, media, recipe, prior_ids, allow_missing=attempts == len(RETRY_DELAYS))
    except (ValueError, InferenceError, subprocess.SubprocessError) as exc:
        if isinstance(exc, InferenceError):
            # A runner outage should pause the whole stage without consuming listing retries.
            with requests.Session() as http:
                http.trust_env = False
                http.get(f'{ENDPOINT}/api/version', timeout=5).raise_for_status()
        result = {'status': 'retry' if attempts < len(RETRY_DELAYS) else 'failed',
                  'error': type(exc).__name__, 'photos': []}
        if result['status'] == 'retry':
            result['retry_at'] = now() + timedelta(seconds=RETRY_DELAYS[attempts])
    db.observations.replace_one({'_id': key}, {'_id': key, **recipe, **result, 'gallery': gallery,
        'source': origin, 'listing': listing, 'role': role, 'attempts': attempts,
        'gallery_fetched_at': (doc or {}).get('photo_gallery_fetched'),
        'room_label_provenance': 'atlas_plus_saved_moondream_discovery' if prior_ids else 'atlas_gallery_photo_labels',
        'provenance': 'current_active_gallery' if role == 'active' else historical_provenance(doc or {}),
        'precontract_photo_bytes_verified': False, 'extracted_at': now()}, upsert=True)
    return result['status']


def run_stage(source, db, name, tasks, recipe, output, ocr, *, retry_failed=False, active_docs=None, prior_labels=None):
    started = monotonic()
    stats = Counter()
    remaining = list(tasks)
    put_json(output / 'progress.json', {'stage': name, 'stage_total': len(tasks), 'processed': 0,
                                         'remaining': len(tasks), 'as_of': now().isoformat()})
    with ThreadPoolExecutor(max_workers=SPEC['workers']) as pool:
        while remaining:
            retry = []
            done = 0
            for batch in batches(remaining, 6):
                results = pool.map(lambda task: process(source, db, task, recipe, output, ocr,
                                                        retry_failed=retry_failed, active_docs=active_docs, prior_labels=prior_labels), batch)
                for task, status in zip(batch, results):
                    stats[status] += 1
                    if status == 'retry':
                        retry.append(task)
                    done += 1
                pending = len(remaining) - done + len(retry)
                elapsed = max(monotonic() - started, 0.01) / 60
                checked = sum(stats.values())
                row = {'stage': name, 'stage_total': len(tasks), 'processed': len(tasks) - pending,
                       'remaining': pending, 'new_successful': stats['complete'],
                       'unchanged': stats['unchanged'], 'failed': stats['failed'], 'retry_count': stats['retry'],
                       'kitchens_per_minute': round(stats['complete'] / elapsed, 2),
                       'estimated_minutes_remaining': round(pending * elapsed / checked, 1),
                       'as_of': now().isoformat()}
                counts = list(db.observations.aggregate([
                    {'$match': {'recipe': recipe['recipe']}},
                    {'$group': {'_id': '$status', 'listings': {'$sum': 1},
                                'cache_hits': {'$sum': {'$cond': ['$cache_hit', 1, 0]}}}},
                ]))
                row['saved_counts'] = {entry['_id']: entry['listings'] for entry in counts}
                row['cache_hits'] = sum(entry['cache_hits'] for entry in counts)
                put_json(output / 'progress.json', row)
                print(json.dumps(row), flush=True)
            remaining = retry
    return dict(stats)


def workflow(args, output, atlas, db):
    plan_path = output / 'historical-plan.json'
    stage = args.action
    if stage == 'score':
        from flip_finder.kitchen_v3_training import publish_active
        if not plan_path.is_file():
            raise ValueError('Create the historical plan before scoring the active inventory.')
        publish_active(db, list(active_inventory(atlas, now())), output, SCORES)
        return
    recipe = verify_recipe()
    historical = stage in ('plan', 'smoke', 'run')
    plan = get_json(plan_path)
    prior_labels = prior_room_labels(db) if historical else {}
    if historical and plan.get('plan_version') != 2:
        plan = make_history(atlas, recipe, args.ordinary_limit, prior_labels)
        put_json(plan_path, plan)
    if not plan:
        raise ValueError('Create the local historical plan before refreshing active evidence.')
    if plan['recipe'] != recipe['recipe']:
        raise RuntimeError('Model or recipe changed. Use the pinned runner or a new output directory.')
    if stage == 'plan':
        print(json.dumps(plan['summary'], indent=2), flush=True)
        return
    ocr = compile_ocr(output)
    print(f"Seeded {seed_cache(db, recipe, Path('output/kitchen-angle-count/results.json'))} matching caches", flush=True)
    source = atlas.mls.mls_listings
    if stage == 'smoke':
        tasks = (plan['groups']['purchase'][:2] + plan['groups']['ordinary'][:1] + plan['groups']['resale'][:1])
        result = run_stage(source, db, 'smoke', tasks, recipe, output, ocr, prior_labels=prior_labels)
        if not result.get('complete') and not result.get('unchanged'):
            raise RuntimeError('Smoke batch produced no completed observations')
        return
    from flip_finder.kitchen_v3_training import publish_active, train_v3
    from flip_finder.kitchen_v3_report import report
    if stage == 'run':
        for role in ('purchase', 'ordinary', 'resale'):
            run_stage(source, db, role, plan['groups'][role], recipe, output, ocr,
                      retry_failed=args.retry_failed, prior_labels=prior_labels)
        put_json(output / 'progress.json', {'stage': 'training', 'as_of': now().isoformat()})
        train_v3(db, plan, output)
    docs = list(active_inventory(atlas, now()))
    active_docs = {listing_identity(doc): doc for doc in docs}
    tasks = [[*key, 'active'] for key in active_docs]
    run_stage(source, db, 'active', tasks, recipe, output, ocr,
              retry_failed=args.retry_failed, active_docs=active_docs)
    put_json(output / 'progress.json', {'stage': 'scoring', 'as_of': now().isoformat()})
    current = list(active_inventory(atlas, now()))
    rows = publish_active(db, current, output, SCORES)
    live_inventory = {listing_identity(d): {
        'current_ask': ask, 'city': str(d.get('CITY') or '').title(),
        'address': str(d.get('STREET_ADDRESS') or '')}
        for d in current if (ask := baseline.amount(d.get('LIST_PRICE')))}
    report(db, recipe['recipe'], output, SCORES, rows, live_inventory)
    progress = {'stage': 'complete', 'scored': len(rows), 'as_of': now().isoformat()}
    put_json(output / 'progress.json', progress)
    print(json.dumps(progress), flush=True)


def main():
    os.umask(0o077)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'smoke', 'run', 'refresh', 'score'))
    parser.add_argument('--output', type=Path, default=ROOT)
    parser.add_argument('--env-file', type=Path, default=Path('data_service/env'))
    parser.add_argument('--ordinary-limit', type=int, default=0, help='0 uses all categorized, verified-outcome ordinary purchases')
    parser.add_argument('--retry-failed', action='store_true')
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.output / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Reuse one client per store, with the existing V2 server selection bounds.
        with MongoClient(env_uri(args.env_file), serverSelectionTimeoutMS=15000) as atlas, \
                MongoClient(LOCAL_MONGO, serverSelectionTimeoutMS=8000) as local:
            while True:
                try:
                    workflow(args, args.output, atlas, local[DB_NAME])
                    return
                except (PyMongoError, requests.RequestException, InferenceError) as exc:
                    if args.action != 'run':
                        raise
                    print(f'Waiting for infrastructure after {type(exc).__name__}', flush=True)
                    sleep(60)


if __name__ == '__main__':
    main()
