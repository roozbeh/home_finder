"""Matched-population retrospective ablations and opt-in active scores."""
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median

from joblib import dump, load
from scipy.stats import spearmanr
import sklearn

from . import flip_opportunities as v1
from .classifier_snapshot import atomic_write, build_snapshot
from .kitchen_v2_cohort import split
from .phase2_history import price_band

VISUAL = ('finish', 'color', 'floor', 'counter_surface')
VARIANTS = {
    'structured': (),
    'structured_modernity': ('modernity',),
    'structured_concrete': VISUAL,
    'structured_both': ('modernity', *VISUAL),
}
ACTIVE_MODEL = 'structured_both'
MIN_TRAIN_PER_CLASS = 10
MIN_TEST_PER_CLASS = 8
V1_ARTIFACT = Path('output/flip-scores/model.joblib')
V2_SNAPSHOT = Path('output/flip-scores/v2-active.json')


def put_json(path, data):
    atomic_write(path, lambda handle: handle.write((json.dumps(data, allow_nan=False, indent=2) + '\n').encode()))


def get_json(path):
    return json.loads(path.read_text()) if path.exists() else {}


def features_with_kitchen(features, observation, fields):
    values = (observation or {}).get('features', {})
    return {**features, **{field: values.get(field, {}).get('value', 'unknown') for field in fields}}


def usable_visual(row):
    return bool(row and any(row['features'].get(field, {}).get('state') == 'agrees' for field in VISUAL))


def historical_observations(db, plan):
    keys = [task['key'] for task in plan['tasks'] if task['stage'] in ('purchase', 'ordinary')
            and 'resale' not in task['roles']]
    rows = db.listings.find({'_id': {'$in': keys}, 'recipe': plan['recipe'],
                             'status': {'$in': ['complete', 'finished_with_errors']}},
                            {'source': 1, 'listing': 1, 'features': 1, 'roles': 1, 'provenance': 1})
    return {(r['source'], r['listing']): r for r in rows if 'resale' not in r['roles'] and usable_visual(r)}


def examples(rows, visual, fields):
    result = []
    for row in rows:
        kitchen = visual[row['source'], row['listing']]
        features = features_with_kitchen(row['features'], kitchen, fields)
        purchase = v1.Sale(row['listing'], date.fromisoformat(row['closed']), None, features,
                           date.fromisoformat(row['listed']), row['summary_seen_precontract'])
        result.append(v1.Example(tuple(row['parcel']), purchase, date.fromisoformat(row['resale']),
                                 row['label'], row['kind']))
    return result


def correlation(a, b):
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if len(pairs) < 3 or len({x for x, _ in pairs}) < 2 or len({y for _, y in pairs}) < 2:
        return None
    value = float(spearmanr(*zip(*pairs)).statistic)
    return round(value, 3) if math.isfinite(value) else None


def bias_profile(features, predicted):
    prices = [math.exp(r['log_original_ask']) for r in features]
    segments = defaultdict(list)
    for i, row in enumerate(features):
        segments[(row['city'], price_band(prices[i]))].append(i)
    within = []
    for group in segments.values():
        if len(group) >= 5:
            rho = correlation([features[i]['log_ask_per_sqft'] for i in group], [predicted[i] for i in group])
            if rho is not None:
                within.append((len(group), rho))
    top = sorted(range(len(predicted)), key=lambda i: -predicted[i])[:25]
    years = [features[i]['year_built'] for i in top if features[i]['year_built'] is not None]
    return {
        'asking_price_spearman': correlation(prices, predicted),
        'asking_price_per_sqft_spearman': correlation([r['log_ask_per_sqft'] for r in features], predicted),
        'year_built_spearman': correlation([r['year_built'] for r in features], predicted),
        'within_market_price_spearman': round(sum(n * rho for n, rho in within) / sum(n for n, _ in within), 3)
        if within else None,
        'within_market_comparable_groups': len(within),
        'top_25_median_ask': round(median(prices[i] for i in top)),
        'all_median_ask': round(median(prices)),
        'top_25_median_year': median(years) if years else None,
        'top_25_counties': dict(Counter(features[i]['county'] for i in top)),
        'test_counties': dict(Counter(r['county'] for r in features)),
    }


def weights(model, categorical):
    fitted = model.steps[0][1].named_transformers_['location']
    names = [*v1.NUMERIC, *fitted.get_feature_names_out(categorical)]
    return dict(sorted(zip(names, model.steps[-1][1].coef_[0].tolist()), key=lambda item: -abs(item[1]))[:12])


def train_experiment(db, plan, output):
    visual = historical_observations(db, plan)
    common = [row for row in plan['historical'] if (row['source'], row['listing']) in visual]
    as_of = date.fromisoformat(plan['as_of'][:10])
    cutoff = date.fromisoformat(plan['summary']['cutoff'])
    train, test = split(common, as_of, cutoff)
    a, b = (Counter(str(row['label']) for row in rows) for rows in (train, test))
    outcome = {
        'status': 'blocked', 'reason': '', 'recipe': plan['recipe'], 'plan_as_of': plan['as_of'],
        'cutoff': cutoff.isoformat(), 'train': dict(a), 'test': dict(b), 'historical_visual_coverage': len(common),
        'target': '30% gross markup within 365 days', 'verified_precontract_photo_rows': 0,
        'evaluation_grade': 'retrospective_only', 'sklearn': sklearn.__version__,
        'min_train_per_class': MIN_TRAIN_PER_CLASS, 'min_test_per_class': MIN_TEST_PER_CLASS,
    }
    report_path = output / 'experiment.json'
    model_path = output / 'v2-provisional.joblib'
    if min(a['0'], a['1']) < MIN_TRAIN_PER_CLASS or min(b['0'], b['1']) < MIN_TEST_PER_CLASS:
        outcome['reason'] = 'Too few observed outcomes with usable purchase gallery features in the time-separated cohort.'
        put_json(report_path, outcome)
        print(f"Experimental fit gate blocked. Train {dict(a)}, test {dict(b)}", flush=True)
        return False
    signature = sha256(json.dumps([common, sorted((k, r['features']) for k, r in visual.items())],
                                  sort_keys=True).encode()).hexdigest()
    if get_json(report_path).get('signature') == signature and model_path.exists():
        return True
    models = {}
    results = {}
    labels = [row['label'] for row in test]
    for name, fields in VARIANTS.items():
        categorical = (*v1.CATEGORICAL, *fields)
        fitted = v1.train(examples(train, visual, fields), v1.NUMERIC, categorical)
        population = [features_with_kitchen(row['features'], visual[row['source'], row['listing']], fields)
                      for row in test]
        predictions = v1.scores(fitted, population, v1.NUMERIC, categorical)
        results[name] = {'ranking': v1.ranking_metrics(labels, predictions),
                         'bias': bias_profile(population, predictions), 'largest_coefficients': weights(fitted, categorical)}
        models[name] = fitted
    cheap = v1.ranking_metrics(labels, [-row['features']['log_ask_per_sqft'] for row in test])
    artifact = {'version': 2, 'flavor': 'provisional_retrospective', 'recipe': plan['recipe'],
                'signature': signature, 'numeric': v1.NUMERIC, 'categorical': v1.CATEGORICAL,
                'features_by_variant': VARIANTS, 'active_model': ACTIVE_MODEL, 'models': models,
                'counties': sorted({row['features']['county'] for row in train}),
                'sklearn': sklearn.__version__}
    atomic_write(model_path, lambda handle: dump(artifact, handle))
    outcome.update(status='provisional retrospective model fitted', signature=signature, results=results,
                   cheap_baseline_ap=cheap['average_precision'],
                   reason='Historical kitchen bytes lack independent pre-contract timestamps. This experiment cannot support prospective claims.',
                   train_identities=[[row['source'], row['listing']] for row in train],
                   test_identities=[[row['source'], row['listing']] for row in test])
    put_json(report_path, outcome)
    print(f"Provisional model fitted. Train {dict(a)}, test {dict(b)}", flush=True)
    return True


def ranked(rows, field):
    return [{**row, 'rank': i} for i, row in enumerate(
        sorted(rows, key=lambda r: (-r[field], r['source_mls'], r['mls_id'])), 1)]


def score_active(atlas, db, plan, output):
    from kitchen_pilot import kitchen_refs
    artifact = load(output / 'v2-provisional.joblib')
    if artifact['recipe'] != plan['recipe']:
        raise ValueError('Provisional model recipe differs from queue')
    v1_artifact = load(V1_ARTIFACT)
    if v1_artifact['version'] != 1:
        raise ValueError('Existing V1 artifact has an unexpected version')
    stamp = datetime.now(timezone.utc)
    projection = {k: v for k, v in v1.PROJECTION.items() if k != '_history'}
    projection.update({'photos': 1, 'gallery_photo_labels': 1, 'details.PRIMARY_PHOTO_URI': 1})
    docs = list(atlas.mls.mls_listings.find({'MLS_STATUS': {'$in': v1.ACTIVE}}, projection, batch_size=500))
    current = {(r.get('SOURCE_MLS'), r.get('LISTING_ID')): r for r in docs}
    v1_rows, _ = v1.active_candidates(docs, stamp, v1_artifact['model'], set(v1_artifact['counties']),
                                     include_remarks=False, round_scores=False)
    keys = [task['key'] for task in plan['tasks'] if task['stage'] == 'active']
    observations = db.listings.find({'_id': {'$in': keys}, 'stage': 'active', 'recipe': plan['recipe'],
                                      'status': {'$in': ['complete', 'finished_with_errors']}},
        {'source': 1, 'listing': 1, 'features': 1, 'observations.photo_id': 1, 'observations.status': 1})
    cache = {(r['source'], r['listing']): r for r in observations if usable_visual(r)}
    candidates = []
    matrix = []
    for row in v1_rows:
        key = row['source_mls'], row['mls_id']
        doc, stored = current.get(key), cache.get(key)
        if doc is None or stored is None or row['county'] not in artifact['counties']:
            continue
        photo_ids = {r['photo_id'] for r in stored['observations'] if r['status'] == 'ok'}
        if not photo_ids or not photo_ids.issubset(kitchen_refs(doc)):
            continue
        structured = v1.original_features(doc, v1.day(doc['details'].get('LISTING_CONTRACT_DATE')))
        if structured is None:
            continue
        matrix.append(features_with_kitchen(structured, stored, VARIANTS[ACTIVE_MODEL]))
        kept = {k: row[k] for k in ('mls_id', 'source_mls', 'city', 'current_ask', 'county', 'year_built')}
        candidates.append({**kept, 'v1_score': row['score'], 'v1_global_rank': row['rank']})
    if not candidates:
        print('No eligible matched active V1/V2 population yet', flush=True)
        return False
    scores = v1.scores(artifact['models'][ACTIVE_MODEL], matrix, v1.NUMERIC, (*v1.CATEGORICAL, *VARIANTS[ACTIVE_MODEL]))
    for row, score in zip(candidates, scores):
        row['v2_score'] = score
        row['score'] = score
    a, b = ranked(candidates, 'v1_score'), ranked(candidates, 'v2_score')
    snapshot = build_snapshot(b, len(b), stamp.isoformat())
    snapshot.update(version=2, flavor='provisional_retrospective', recipe=plan['recipe'])
    put_json(output / 'active.json', snapshot)
    put_json(V2_SNAPSHOT, snapshot)
    keys_a = {(row['source_mls'], row['mls_id']) for row in a[:25]}
    keys_b = {(row['source_mls'], row['mls_id']) for row in b[:25]}
    put_json(output / 'active-comparison.json', {'as_of': stamp.isoformat(), 'common_population': len(b),
            'v1_full_population': len(v1_rows), 'top_25_overlap': len(keys_a & keys_b),
            'v1_top': a[:25], 'v2_top': b[:25],
            'v1_full_top': [{k: row[k] for k in ('mls_id', 'source_mls', 'city', 'rank')} for row in v1_rows[:25]],
            'bias': {name: bias_profile(matrix, [row[field] for row in candidates])
                     for name, field in [('v1', 'v1_score'), ('v2', 'v2_score')]}})
    print(f'Published private experimental active snapshot for {len(b)} common properties', flush=True)
    return True
