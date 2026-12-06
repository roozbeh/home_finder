"""Chronological retrospective V3 training and refresh from a frozen artifact."""
from collections import Counter
from datetime import date
from pathlib import Path

from joblib import dump, load

from . import flip_opportunities as v1
from .classifier_snapshot import atomic_write, build_snapshot
from .kitchen_v2_cohort import listing_identity, split
from .kitchen_v2_training import (
    MIN_TEST_PER_CLASS, MIN_TRAIN_PER_CLASS, bias_profile, features_with_kitchen, get_json,
    historical_observations, put_json, ranked, weights,
)
from .normalize import first_value

from kitchen_backfill_v2 import batches, identity, now
from kitchen_v3_evidence import gallery_fingerprint

V2_ROOT = Path('output/kitchen-backfill-v2')
V1_PATH = Path('output/flip-scores/model.joblib')


def key(row):
    return row['source'], row['listing']


def values(row, observation, fields):
    features = (observation or {}).get('features', {})
    return {**row, **{field: features.get(field, 'unknown') for field in fields}}


def usable(observation):
    return bool(observation and any(value != 'unknown' for value in observation.get('features', {}).values()))


def observations(db, recipe, identities, role_for):
    lookup = {identity(recipe, source, listing, role_for[source, listing]): (source, listing)
              for source, listing in identities}
    result = {}
    for batch in batches(lookup):
        for observation in db.observations.find({'_id': {'$in': batch}, 'status': 'complete'},
                                                {'features': 1, 'gallery': 1, 'photos': 1}):
            result[lookup[observation['_id']]] = observation
    return result


def class_counts(rows):
    counts = Counter(str(row['label']) for row in rows)
    return {label: counts[label] for label in ('0', '1')}


def examples(rows, visual, fields):
    result = []
    for row in rows:
        # Deterministically mask one fifth of available kitchens during fitting so the
        # same model has training support for properties with no visual evidence.
        photo = visual.get(key(row)) if int(identity(*key(row)), 16) % 5 else None
        features = values(row['features'], photo, fields)
        purchase = v1.Sale(row['listing'], date.fromisoformat(row['closed']), None, features,
                           date.fromisoformat(row['listed']), row['summary_seen_precontract'])
        result.append(v1.Example(tuple(row['parcel']), purchase, date.fromisoformat(row['resale']),
                                 row['label'], row['kind']))
    return result


def evaluate(rows, models, visual, fields, v2_visual=None):
    if len({r['label'] for r in rows}) < 2:
        return {}
    inputs = [r['features'] for r in rows]
    labels = [r['label'] for r in rows]
    predictions = {
        'lower_original_ask': [-r['log_original_ask'] for r in inputs],
        'lower_original_ask_per_sqft': [-r['log_ask_per_sqft'] for r in inputs],
    }
    for model_name, (model, numeric, categorical) in models.items():
        matrix = inputs
        if model_name == 'V3':
            matrix = [values(row['features'], visual.get(key(row)), fields) for row in rows]
        if model_name == 'V2 frozen':
            visual_fields = tuple(field for field in categorical if field not in v1.CATEGORICAL)
            matrix = [features_with_kitchen(row['features'], v2_visual[key(row)], visual_fields) for row in rows]
        predictions[model_name] = v1.scores(model, matrix, numeric, categorical)
    return {name: {'ranking': v1.ranking_metrics(labels, prediction),
                   'bias': bias_profile(inputs, prediction)}
            for name, prediction in predictions.items()}


def frozen_comparison(db, test, models, visual, fields):
    plan = get_json(V2_ROOT / 'plan.json')
    experiment = get_json(V2_ROOT / 'experiment.json')
    model_path = V2_ROOT / 'v2-provisional.joblib'
    if not plan or not experiment.get('signature') or not model_path.is_file():
        return {'reason': 'V2 model or its evaluation provenance is unavailable.'}
    artifact = load(model_path)
    if artifact['signature'] != experiment['signature']:
        return {'reason': 'V2 model does not match its saved training provenance.'}
    allowed = {tuple(item) for item in experiment['test_identities']}
    v2_visual = historical_observations(db.client.flip_finder_kitchen_v2, plan)
    common = [r for r in test if key(r) in allowed and key(r) in v2_visual and usable(visual.get(key(r)))]
    family = artifact['active_model']
    categorical = (*artifact['categorical'], *artifact['features_by_variant'][family])
    frozen = {**models, 'V2 frozen': (artifact['models'][family], artifact['numeric'], categorical)}
    result = {'test': class_counts(common), 'population': len(common),
              'results': evaluate(common, frozen, visual, fields, v2_visual),
              'v1_independence': 'Frozen V1 was fitted on all observed outcomes at its artifact date. Its row-level training membership was not saved.'}
    if V1_PATH.is_file():
        frozen_v1 = load(V1_PATH)
        result['v1_descriptive_only'] = evaluate(common, {
            'V1 frozen (training overlap possible)': (frozen_v1['model'], v1.NUMERIC, v1.CATEGORICAL)
        }, visual, fields)
    return result


def train_v3(db, plan, output):
    history = plan['history']
    recipe = plan['recipe']
    fields = tuple(plan['configuration']['schema'])
    roles = {tuple(task[:2]): task[2] for role in ('purchase', 'ordinary') for task in plan['groups'][role]}
    visual = observations(db, recipe, [key(row) for row in history], roles)
    cutoff = date.fromisoformat(plan['cutoff'])
    train, test = split(history, date.fromisoformat(plan['as_of'][:10]), cutoff)
    visual_train = [r for r in train if usable(visual.get(key(r)))]
    visual_test = [r for r in test if usable(visual.get(key(r)))]
    outcome = {'status': 'blocked', 'recipe': recipe, 'cutoff': cutoff.isoformat(),
               'target': 'At least 30% gross resale markup within 365 days',
               'evaluation_grade': 'provisional retrospective', 'verified_precontract_photo_rows': 0,
               'summary_observed_precontract': sum(r['summary_seen_precontract'] for r in history),
               'training_population': class_counts(train), 'test_population': class_counts(test),
               'training_with_usable_kitchens': class_counts(visual_train),
               'test_with_usable_kitchens': class_counts(visual_test),
               'historical_cohort': plan['summary'], 'usable_historical_kitchens': sum(map(usable, visual.values()))}
    model_path = output / 'v3-provisional.joblib'
    outcome_path = output / 'experiment.json'
    if (min(outcome['training_with_usable_kitchens'].values()) < MIN_TRAIN_PER_CLASS or
            min(outcome['test_with_usable_kitchens'].values()) < MIN_TEST_PER_CLASS):
        outcome['reason'] = (f'At least {MIN_TRAIN_PER_CLASS} training and {MIN_TEST_PER_CLASS} held-out '
                             'purchase kitchens per observed class are required for this provisional fit.')
        put_json(outcome_path, outcome)
        print(outcome['reason'], flush=True)
        return

    signature = identity(recipe, cutoff.isoformat(), train, test,
                         sorted((k, row['features']) for k, row in visual.items()))
    previous = get_json(outcome_path)
    if previous.get('signature') == signature and previous['status'] == 'fitted' and model_path.is_file():
        return
    categorical = (*v1.CATEGORICAL, *fields)
    v3 = v1.train(examples(train, visual, fields), v1.NUMERIC, categorical)
    refit = v1.train(examples(train, visual, ()), v1.NUMERIC, v1.CATEGORICAL)
    models = {'V3': (v3, v1.NUMERIC, categorical),
              'structured-only refit': (refit, v1.NUMERIC, v1.CATEGORICAL)}
    outcome.update(status='fitted', signature=signature,
                   all_held_out=evaluate(test, models, visual, fields),
                   held_out_with_kitchens=evaluate(visual_test, models, visual, fields),
                   common_v2_holdout=frozen_comparison(db, test, models, visual, fields),
                   largest_coefficients=weights(v3, categorical),
                   train_identities=[key(r) for r in train], test_identities=[key(r) for r in test])
    artifact = {'version': 3, 'flavor': 'provisional_retrospective', 'recipe': recipe, 'signature': signature,
                'model': v3, 'fields': fields, 'numeric': v1.NUMERIC, 'categorical': categorical,
                'counties': sorted({r['features']['county'] for r in train})}
    atomic_write(model_path, lambda handle: dump(artifact, handle))
    put_json(outcome_path, outcome)


def publish_active(db, docs, output, score_dir):
    stamp = now()
    plan = get_json(output / 'historical-plan.json')
    outcome = get_json(output / 'experiment.json')
    current = {listing_identity(doc): doc for doc in docs}
    saved = observations(db, plan['recipe'], current, dict.fromkeys(current, 'active'))
    evidence = {}
    for listing, row in saved.items():
        gallery = gallery_fingerprint(current[listing])
        if row['gallery'] != gallery:
            continue
        evidence[listing] = {'gallery': gallery, 'features': row['features'],
                             'photos': [p['sha256'] for p in row['photos']],
                             'visual_evidence': usable(row)}
    grouped = {}
    for (origin, listing), row in evidence.items():
        grouped.setdefault(origin, {})[listing] = row
    put_json(score_dir / 'v3-kitchens.json', {'version': 3, 'as_of': stamp.isoformat(), 'listings': grouped})

    if outcome.get('status') != 'fitted':
        put_json(score_dir / 'v3-active.json', {'version': 3, 'population': 0, 'scores': [], 'as_of': stamp.isoformat()})
        return []
    artifact = load(output / 'v3-provisional.joblib')
    if artifact['recipe'] != plan['recipe'] or artifact['signature'] != outcome['signature']:
        raise ValueError('V3 model does not match the verified local fit')
    v1_model = load(score_dir / 'model.joblib')
    # Use the existing active population rules and duplicate-property resolution.
    base_rows, _ = v1.active_candidates(docs, stamp, v1_model['model'], set(artifact['counties']),
                                       include_remarks=False, round_scores=False)
    matrix = []
    for row in base_rows:
        listing = row['source_mls'], row['mls_id']
        doc = current[listing]
        features = v1.original_features(doc, v1.day(first_value(doc, 'details.LISTING_CONTRACT_DATE')))
        matrix.append(values(features, evidence.get(listing), artifact['fields']))
        row['visual_evidence'] = bool(evidence.get(listing, {}).get('visual_evidence'))
    if not base_rows:
        put_json(score_dir / 'v3-active.json', {'version': 3, 'population': 0, 'scores': [], 'as_of': stamp.isoformat()})
        return []
    for row, score in zip(base_rows, v1.scores(artifact['model'], matrix, artifact['numeric'], artifact['categorical'])):
        row['score'] = score
    rows = ranked(base_rows, 'score')
    snapshot = build_snapshot(rows, len(rows), stamp.isoformat())
    for item, row in zip(snapshot['scores'], rows):
        item['visual_evidence'] = row['visual_evidence']
    snapshot.update(version=3, flavor=artifact['flavor'], recipe=artifact['recipe'],
                    model_signature=artifact['signature'])
    put_json(score_dir / 'v3-active.json', snapshot)
    return rows
