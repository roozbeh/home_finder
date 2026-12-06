"""Local kitchen V2 backfill. Atlas inventory access is read-only."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import as_completed
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from functools import partial
from hashlib import sha256
from itertools import islice
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
import base64
import fcntl
import json
import os
import re

import requests
from dotenv import dotenv_values
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from bulk_moondream import (
    PROJECTION as GALLERY, caption_with_retry, classification_urls, infer_label, parallel_classifier,
    photo_references, trusted_photo,
)
from kitchen_pilot import download_with_retry, historical_provenance, kitchen_refs, write
from photo_inference import Inference, InferenceError, parse_response

SPEC = json.loads(Path(__file__).with_name('kitchen_attributes_v1.json').read_text())
FIELDS = tuple(key for key in SPEC['schema'] if key not in ('cabinet_wear', 'counter_wear'))
MODEL = SPEC['model']
VERSION = SPEC['version']
RECIPE = sha256(json.dumps(SPEC, sort_keys=True).encode()).hexdigest()
ENDPOINT = 'http://127.0.0.1:11434'
LOCAL_MONGO = 'mongodb://127.0.0.1:27029/'
DB_NAME = 'flip_finder_kitchen_v2'
READ_GALLERY = {**GALLERY, 'details.PURCHASE_CONTRACT_DATE': 1, 'photo_gallery_fetched': 1, '_id': 0}
STAGES = ('purchase', 'resale', 'ordinary', 'active')
ROOM_MODEL = 'moondream:latest'
ROOM_DISCOVERY_LIMIT = 12
RECYCLE_BYTES = 12_000_000_000
HARD_LIMIT_BYTES = 14_000_000_000
ROOT = Path('output/kitchen-backfill-v2')
RETRY_HOURS = (0, 1, 6)
HASH = re.compile('[0-9a-f]{64}')


def now():
    return datetime.now(timezone.utc)


def identity(*parts):
    return sha256(json.dumps(parts, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def version_fields():
    return {'recipe': RECIPE, 'pipeline_version': VERSION, 'model': MODEL,
            'model_digest': SPEC['digest'], 'prompt_sha256': SPEC['prompt_sha256'], 'resolution': SPEC['resolution']}


def env_uri(path):
    values = dotenv_values(path)
    uri = (os.getenv('MONGODB_URI') or os.getenv('MONGO_URI') or
           values.get('MONGODB_URI') or values.get('MONGO_URI'))
    if not uri:
        raise ValueError('Missing Atlas connection in the existing environment')
    return uri


def batches(values, size=450):
    values = iter(values)
    while batch := list(islice(values, size)):
        yield batch


def make_plan(atlas, target, ordinary_limit):
    from flip_finder import flip_opportunities as baseline
    from flip_finder.kitchen_v2_cohort import PAIR_FILTER, choose_ordinary, freeze_cutoff, historical_candidates, listing_identity, split
    from flip_finder.normalize import parse_datetime
    as_of = now()
    source = atlas.mls.mls_listings
    pairs = list(atlas.flip_finder.flipdb.find(PAIR_FILTER, {'_id': 0, 'buy_mls': 1, 'sell_mls': 1}))
    buy = {row['buy_mls'] for row in pairs if isinstance(row.get('buy_mls'), str)}
    sell = {row['sell_mls'] for row in pairs if isinstance(row.get('sell_mls'), str)}
    cohort, quality = historical_candidates(source, as_of.date())
    known = {(row['source'], row['listing']): row for row in cohort if row['label'] is not None}
    gallery_counts = {}
    total_galleries = {}
    selected = {stage: [] for stage in STAGES}
    query_ids = sorted(buy | sell | {row['listing'] for row in known.values()})
    for batch in batches(query_ids):
        query = {'LISTING_ID': {'$in': batch}}
        for doc in source.find(query, READ_GALLERY):
            key = listing_identity(doc)
            if key:
                gallery_counts[key] = len(kitchen_refs(doc))
                total_galleries[key] = len(classification_urls(photo_references(doc)[0]))
    for key, row in known.items():
        row['kitchen_count'] = gallery_counts.get(key, 0)
        row['gallery_count'] = total_galleries.get(key, 0)
    ordinary = choose_ordinary(known.values(), buy | sell, ordinary_limit)
    for (origin, key), count in gallery_counts.items():
        if count and key in buy:
            selected['purchase'].append((origin, key, count))
        elif count and key in sell:
            selected['resale'].append((origin, key, count))
    selected['ordinary'] = [(row['source'], row['listing'], row['kitchen_count'] or 3) for row in ordinary]
    active_projection = {**READ_GALLERY, **{k: v for k, v in baseline.PROJECTION.items() if k != '_history'}}
    active_inventory = 0
    for doc in source.find({'MLS_STATUS': {'$in': baseline.ACTIVE}}, active_projection, batch_size=400):
        key = listing_identity(doc)
        listed = baseline.day((doc.get('details') or {}).get('LISTING_CONTRACT_DATE'))
        seen = parse_datetime(doc.get('active_last_seen_at'))
        if (not key or not seen or not as_of - timedelta(days=7) <= seen <= as_of or
                doc.get('active_missing_since') or doc.get('RAW_STATUS') not in baseline.ACTIVE or
                (doc.get('details') or {}).get('status') not in baseline.ACTIVE or
                key[1] in buy | sell or not listed or listed > as_of.date() or
                not baseline.original_features(doc, listed) or not baseline.amount(doc.get('LIST_PRICE'), minimum=10_000)):
            continue
        active_inventory += 1
        if count := len(kitchen_refs(doc)):
            selected['active'].append((*key, count))

    tasks = []
    for stage, entries in selected.items():
        # Start with identifiable historical outcomes for training, then cover the other paired galleries.
        entries.sort(key=lambda row: (row[:2] not in known, identity(stage, row[0], row[1])))
        for source_mls, listing_id, count in entries:
            roles = [role for role, group in [('purchase', buy), ('resale', sell)] if listing_id in group]
            if not roles:
                roles = [stage]
            tasks.append({'source': source_mls, 'listing': listing_id, 'stage': stage, 'roles': roles,
                          'photos_planned': count, 'key': identity(RECIPE, source_mls, listing_id, stage == 'active'),
                          'discover': stage == 'ordinary' and not gallery_counts.get((source_mls, listing_id), 0)})
    modeled_keys = {(t['source'], t['listing']) for t in tasks
                    if t['stage'] in ('purchase', 'ordinary') and 'resale' not in t['roles']}
    history = [row for key, row in known.items() if key in modeled_keys]
    cutoff = freeze_cutoff(history, as_of.date())
    train, test = split(history, as_of.date(), cutoff)
    room_candidates = sum(t['discover'] for t in tasks)
    room_references = sum(min(total_galleries.get((t['source'], t['listing']), 0), ROOM_DISCOVERY_LIMIT)
                          for t in tasks if t['discover'])
    estimate = sum(t['photos_planned'] for t in tasks)
    summary = {
        'pairs': len(pairs), 'buy_listing_ids': len(buy), 'resale_listing_ids': len(sell),
        'phase2_outcomes': dict(Counter(row['kind'] for row in cohort)), 'phase2_quality': dict(quality),
        'active_eligible': active_inventory, 'train_potential': dict(Counter(str(r['label']) for r in train)),
        'test_potential': dict(Counter(str(r['label']) for r in test)),
        'stages': {stage: {'listings': len(rows), 'photos': sum(row[2] for row in rows)}
                   for stage, rows in selected.items()},
        'estimated_photos': estimate, 'benchmark_hours_at_27_6_per_minute': round(estimate / 1656, 2),
        'verified_precontract_photos_available': 0, 'cutoff': cutoff.isoformat(),
        'ordinary_room_discovery_listings': room_candidates, 'ordinary_room_references_upper_bound': room_references,
    }
    plan = {'as_of': as_of.isoformat(), **version_fields(), 'summary': summary, 'tasks': tasks, 'historical': history}
    write(target, plan)
    print(json.dumps(summary, indent=2), flush=True)
    return plan


def valid_values(output):
    if set(output) != set(SPEC['schema']):
        raise ValueError('Missing or extra fields in kitchen response')
    if any(value not in SPEC['schema'][key] for key, value in output.items()):
        raise ValueError('Unexpected kitchen category')
    return {key: output[key] for key in FIELDS}


def seed_benchmark(db, path):
    if not path.exists():
        return 0
    data = json.loads(path.read_text())
    if data['prompts']['named']['sha256'] != SPEC['prompt_sha256']:
        return 0
    count = 0
    for run in data['runs']:
        cfg = run['config']
        if (cfg['model'] != MODEL or cfg['digest'] != SPEC['digest'] or cfg['prompt_id'] != 'named'
                or cfg['options'] != SPEC['options'] or cfg['resolution_px'] != SPEC['resolution']
                or cfg['thinking'] is not False):
            continue
        for observation in run['results']:
            digest = observation['sha256']
            if not observation['strict'] or not HASH.fullmatch(digest):
                continue
            values = valid_values(observation['values'])
            value = {**version_fields(), 'image_sha256': digest, 'values': values, 'inference_origin': 'local_benchmark'}
            count += bool(db.photo_cache.update_one({'_id': identity(RECIPE, digest)},
                                                    {'$setOnInsert': value}, upsert=True).upserted_id)
    return count


def counter_surface(value):
    if value in ('laminate-like', 'solid surface', 'stone-like'):
        return 'continuous'
    return value


def aggregate(observations):
    # Distinct images vote once. A single minority observation is retained and does not get overwritten.
    valid = {r['image_sha256']: r['values'] for r in observations if r['status'] == 'ok'}
    result = {}
    for field in (*FIELDS, 'counter_surface'):
        counts = Counter()
        for values in valid.values():
            value = counter_surface(values['counter']) if field == 'counter_surface' else values[field]
            counts[value] += 1
        known = sorted((v, n) for v, n in counts.items() if v != 'unknown')
        if not known:
            state, feature = 'unknown', 'unknown'
        elif len(known) == 1:
            state, feature = 'agrees', known[0][0]
        else:
            state, feature = 'conflict', 'unknown'
        result[field] = {'value': feature, 'state': state, 'votes': dict(counts)}
    return result


def local_status(engine):
    with engine.session.get(ENDPOINT + '/api/ps', timeout=8) as response:
        response.raise_for_status()
        return response.json()['models']


class MemoryPressure(RuntimeError):
    pass


class OllamaOccupied(RuntimeError):
    pass


def resident_extractor(engine):
    resident = local_status(engine)
    if any(row['name'] != MODEL for row in resident):
        raise OllamaOccupied('Another model is resident in Ollama')
    return next(iter(resident), None)


def recycle_extractor(engine, allocation):
    # Call only between listings or after the worker pool has shut down.
    print(f'Ollama memory recycle at {allocation / 1e9:.2f} GB; saved checkpoints retained', flush=True)
    unload(engine)


def check_budget(engine, *, between_listings=False):
    resident = resident_extractor(engine)
    if not resident:
        return
    allocation = resident['size']
    if between_listings and allocation >= RECYCLE_BYTES:
        recycle_extractor(engine, allocation)
    elif allocation >= HARD_LIMIT_BYTES:
        raise MemoryPressure(f'Gemma allocation reached {allocation / 1e9:.2f} GB')


def recover_memory():
    control = engine_factory()
    with closing(control.session):
        resident = resident_extractor(control)
        if resident:
            recycle_extractor(control, resident['size'])


def extract(http, engine, photo_id, urls, capture, *, db, locks):
    started = monotonic()
    for url in urls:
        if not trusted_photo(url):
            continue
        try:
            image = download_with_retry(http, url)['data']
            break
        except (requests.RequestException, ValueError, OSError):
            continue
    else:
        return {'photo_id': photo_id, 'status': 'media_unavailable', 'seconds': monotonic() - started}
    digest = sha256(base64.b64decode(image)).hexdigest()
    cache_key = identity(RECIPE, digest)
    with locks[int(digest[:2], 16) % len(locks)]:
        cached = db.photo_cache.find_one({'_id': cache_key})
        outcome = 'cache'
        if cached is None:
            body = {'model': MODEL, 'messages': [{'role': 'user', 'content': SPEC['prompt'], 'images': [image]}],
                    'stream': False, 'keep_alive': '10m', 'options': SPEC['options'], 'think': False}
            for delay in (0, 3, 10):
                sleep(delay)
                try:
                    # Check capacity before each new inference, including the first request after a long idle period.
                    check_budget(engine)
                    reply = engine._local_request('/api/chat', body, timeout=120)
                    if reply.get('done_reason') == 'length':
                        raise ValueError('Truncated kitchen response')
                    values = valid_values(parse_response(reply['message']['content'], 'Ollama'))
                    cached = {**version_fields(), 'image_sha256': digest, 'values': values,
                              'inference_origin': 'local_backfill', 'inferred_at': now()}
                    db.photo_cache.update_one({'_id': cache_key}, {'$setOnInsert': cached}, upsert=True)
                    outcome = 'inferred'
                    break
                except (ValueError, InferenceError, KeyError):
                    continue
            if cached is None:
                return {'photo_id': photo_id, 'image_sha256': digest, 'status': 'inference_failed',
                        'seconds': monotonic() - started}
    return {'photo_id': photo_id, 'image_sha256': digest, 'cache_key': cache_key, 'status': 'ok',
            'values': cached['values'], 'inference_origin': cached['inference_origin'],
            'operation': outcome, 'seconds': monotonic() - started,
            **({'example_jpeg': image} if capture else {})}


def process_task(source, db, task, classify, pool, prior, output):
    query = {'SOURCE_MLS': task['source'], 'LISTING_ID': task['listing']}
    doc = source.find_one(query, READ_GALLERY)
    checked = now()
    refs = kitchen_refs(doc) if doc else {}
    discovery = db.room_discovery.find_one({'_id': task['key']}) if task.get('discover') else None
    if discovery and doc:
        current = classification_urls(photo_references(doc)[0])
        refs.update({ref: current[ref] for ref in discovery['kitchen_ids'] if ref in current})
    old = {r['photo_id']: r for r in (prior or {}).get('observations', ()) if r['status'] == 'ok'}
    # Work completed earlier in the same frozen job keeps its recorded byte hash and observation time.
    rows = {key: old[key] for key in refs if key in old}
    missing = (key for key in refs if key not in rows)
    examples = output / 'examples'
    examples.mkdir(mode=0o700, exist_ok=True)
    stem = f"{task['stage']}-{task['key']}"
    capture = not (examples / f'{stem}.json').exists() and len(list(examples.glob(f"{task['stage']}-*.json"))) < 2
    for chunk in batches(missing, 8):
        futures = [pool.submit(classify, key, refs[key], capture) for key in chunk]
        for future in as_completed(futures):
            row = future.result()
            row['observed_at'] = now()
            jpeg = row.pop('example_jpeg', None)
            if capture and jpeg:
                (examples / f'{stem}.jpg').write_bytes(base64.b64decode(jpeg))
                write(examples / f'{stem}.json', {
                    'sha256': row['image_sha256'], 'values': row['values'], 'stage': task['stage'],
                    'source': task['source'], 'listing': task['listing'], 'photo_id': row['photo_id'],
                })
                capture = False
            rows[row['photo_id']] = row
    ordered = [rows[key] for key in refs]
    for row in ordered:
        row['room_source'] = 'targeted_moondream' if discovery and row['photo_id'] in discovery['kitchen_ids'] else 'saved_gallery_label'
    attempts = 1 + (prior or {}).get('attempts', 0)
    failed = sum(row['status'] != 'ok' for row in ordered)
    status = ('retry' if attempts < len(RETRY_HOURS) else 'finished_with_errors') if failed else 'complete'
    result = {**task, **version_fields(), 'attempts': attempts, 'status': status,
              'started_at': (prior or {}).get('started_at', checked), 'updated_at': now(),
              'next_retry_at': now() + timedelta(hours=RETRY_HOURS[min(attempts, len(RETRY_HOURS) - 1)]),
              'photos_found': len(refs), 'observations': ordered, 'features': aggregate(ordered),
              'stats': {**dict(Counter(row['status'] for row in ordered)),
                        'cache': sum(row.get('operation') == 'cache' for row in ordered)},
              'provenance': {'inventory': 'mls.mls_listings', 'gallery_checked_at': checked,
                             'timing': historical_provenance(doc) if doc and task['stage'] != 'active'
                             else 'current_active_gallery' if doc else 'listing_unavailable',
                             'gallery_timestamp_reported': str(doc.get('photo_gallery_fetched') or '') if doc else '',
                             'purchase_contract_reported': str((doc.get('details') or {}).get('PURCHASE_CONTRACT_DATE') or '')
                             if doc else '',
                             'verified_precontract_photo': False}}
    db.listings.replace_one({'_id': task['key']}, result, upsert=True)
    return result


def engine_factory():
    return Inference(local=True, model=MODEL, ollama_url=ENDPOINT)


def verify_engine(engine):
    engine.verify_vision()
    with engine.session.get(ENDPOINT + '/api/tags', timeout=10) as response:
        response.raise_for_status()
        installed = {row['name']: row['digest'] for row in response.json()['models']}
    if installed.get(MODEL) != SPEC['digest'] or 'thinking' not in engine.capabilities:
        raise ValueError('Installed Ollama model differs from the verified benchmark recipe')
    if sha256(SPEC['prompt'].encode()).hexdigest() != SPEC['prompt_sha256']:
        raise ValueError('Kitchen prompt hash differs from the verified benchmark')


def scan_room(http, engine, photo_id, urls, unused):
    for url in urls:
        try:
            image = download_with_retry(http, url)
            room = infer_label(caption_with_retry(engine, image))
            return photo_id, room
        except (requests.RequestException, ValueError, OSError, InferenceError):
            continue
    return photo_id, 'unavailable'


def unload(engine):
    engine._local_request('/api/generate', {'model': engine.model, 'keep_alive': 0, 'stream': False}, timeout=30)


def discover_ordinary(source, db, tasks, control):
    tasks = [task for task in tasks if task.get('discover') and
             not db.room_discovery.find_one({'_id': task['key']}, {'_id': 1})]
    if not tasks:
        return
    if resident_extractor(control):
        unload(control)
    maker = partial(Inference, local=True, model=ROOM_MODEL, ollama_url=ENDPOINT, ollama_timeout=45)
    with ExitStack() as stack:
        room = maker()
        stack.callback(room.session.close)
        room.verify_vision()
        with room.session.get(ENDPOINT + '/api/tags', timeout=10) as response:
            response.raise_for_status()
            digest = next(r['digest'] for r in response.json()['models'] if r['name'] == ROOM_MODEL)
        classify, pool = parallel_classifier(stack, maker, 2, scan_room)
        started = monotonic()
        scans = 0
        try:
            for index, task in enumerate(tasks, 1):
                resident = local_status(room)
                if any(r['name'] != ROOM_MODEL or r['size'] > 6_000_000_000 for r in resident):
                    raise RuntimeError('Ollama room discovery memory budget reached')
                doc = source.find_one({'SOURCE_MLS': task['source'], 'LISTING_ID': task['listing']}, READ_GALLERY) or {}
                refs = classification_urls(photo_references(doc)[0])
                known = {label.get('photo_id') for label in doc.get('gallery_photo_labels') or []
                         if isinstance(label, dict) and label.get('category')}
                keys = [key for key in refs if key not in known]
                # Include early gallery photos and spread the rest across the unscreened inventory.
                first = keys[:min(4, len(keys))]
                rest = keys[len(first):]
                slots = min(ROOM_DISCOVERY_LIMIT - len(first), len(rest))
                sampled = first + ([rest[i * len(rest) // slots] for i in range(slots)] if slots else [])
                futures = [pool.submit(classify, key, refs[key], None) for key in sampled]
                observations = [{'photo_id': key, 'room': label} for key, label in
                                (f.result() for f in futures)]
                scans += len(observations)
                db.room_discovery.replace_one({'_id': task['key']}, {
                    'model': ROOM_MODEL, 'digest': digest, 'recipe': RECIPE, 'observed_at': now(),
                    'kitchen_ids': [row['photo_id'] for row in observations if row['room'] == 'kitchen'],
                    'observations': observations, 'policy': 'up_to_12_gallery_views_v1',
                }, upsert=True)
                if index == len(tasks) or index % 5 == 0:
                    print(f'Ordinary room discovery {index}/{len(tasks)} listings, {scans} references, '
                          f'{scans * 60 / max(1, monotonic() - started):.1f} refs/min', flush=True)
        finally:
            pool.shutdown()
            unload(room)


def execute(atlas, db, plan, output, limit=None):
    from kitchen_backfill_v2_report import progress_report
    control = engine_factory()
    source = atlas.mls.mls_listings
    print(f"Benchmark cache entries imported: {seed_benchmark(db, Path('output/kitchen-features/extraction-results.json'))}", flush=True)
    started = monotonic()
    consumed = 0
    listing_count = 0
    with ExitStack() as stack:
        stack.callback(control.session.close)
        verify_engine(control)
        classify, pool = parallel_classifier(stack, engine_factory, 2, partial(extract, db=db, locks=[Lock() for _ in range(32)]))
        for stage in STAGES:
            print(f'Phase {stage}', flush=True)
            pending_tasks = [task for task in plan['tasks'] if task['stage'] == stage]
            if stage == 'ordinary' and limit is None:
                discover_ordinary(source, db, pending_tasks, control)
            for task in pending_tasks:
                prior = db.listings.find_one({'_id': task['key']})
                if prior and (prior['status'] != 'retry' or prior['next_retry_at'].replace(tzinfo=timezone.utc) > now()):
                    continue
                check_budget(control, between_listings=True)
                saved = process_task(source, db, task, classify, pool, prior, output)
                consumed += saved['photos_found']
                listing_count += 1
                if listing_count <= 5 or listing_count % 10 == 0:
                    minutes = max(.001, (monotonic() - started) / 60)
                    progress = progress_report(db, plan, output, rate=consumed / minutes, refresh_visual=listing_count <= 5 or listing_count % 50 == 0)
                    print(f'{stage}: {progress["listings_done"]}/{len(plan["tasks"])} listings, '
                          f'{progress["photos_ok"]} images, {consumed / minutes:.1f} photos/min this pass, '
                          f'ETA {progress["remaining_hours"]:.1f} h', flush=True)
                if limit and listing_count >= limit:
                    progress_report(db, plan, output, refresh_visual=True)
                    return False
            if stage == 'ordinary' and limit is None:
                from flip_finder.kitchen_v2_training import train_experiment
                train_experiment(db, plan, output)
        progress = progress_report(db, plan, output, refresh_visual=True)
        if progress['listings_pending'] == 0:
            from flip_finder.kitchen_v2_training import train_experiment, score_active
            if train_experiment(db, plan, output):
                score_active(atlas, db, plan, output)
            progress_report(db, plan, output, refresh_visual=True)
            return True
        return False


def main():
    os.umask(0o077)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'smoke', 'run'))
    parser.add_argument('--env-file', type=Path, default=Path('data_service/env'))
    parser.add_argument('--output', type=Path, default=ROOT)
    parser.add_argument('--ordinary-limit', type=int, default=600)
    parser.add_argument('--refresh-plan', action='store_true', help='explicitly refresh a previously estimated local queue')
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = args.output / 'plan.json'
    with (args.output / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # One sequential source reader reuses a single connection pool. The local store serves two workers.
        with MongoClient(env_uri(args.env_file), serverSelectionTimeoutMS=15000) as atlas:
            if args.refresh_plan and args.action != 'plan':
                parser.error('--refresh-plan requires the plan action')
            if target.exists() and args.refresh_plan:
                write(args.output / 'previous-plan-summary.json', json.loads(target.read_text())['summary'])
            plan = json.loads(target.read_text()) if target.exists() and not args.refresh_plan else make_plan(atlas, target, args.ordinary_limit)
            if plan['recipe'] != RECIPE:
                raise ValueError('Use a fresh output directory for a different kitchen recipe')
            if args.action == 'plan':
                print(json.dumps(plan['summary'], indent=2), flush=True)
                return
            with MongoClient(LOCAL_MONGO, serverSelectionTimeoutMS=8000) as local:
                db = local[DB_NAME]
                if args.action == 'smoke':
                    execute(atlas, db, plan, args.output, limit=4)
                    return
                while True:
                    try:
                        if execute(atlas, db, plan, args.output):
                            print('Backfill and experiment workflow finished', flush=True)
                            return
                    except MemoryPressure as exc:
                        print(f'{exc}. Waiting for in-flight requests to settle before recovery.', flush=True)
                        try:
                            recover_memory()
                        except (requests.RequestException, InferenceError, OllamaOccupied) as recovery_error:
                            print(f'Waiting to resume after {type(recovery_error).__name__}', flush=True)
                        else:
                            sleep(10)
                            continue
                    except (PyMongoError, requests.RequestException, InferenceError, RuntimeError) as exc:
                        print(f'Waiting to resume after {type(exc).__name__}', flush=True)
                    sleep(300)


if __name__ == '__main__':
    main()
