"""Read-only experiment for ranking detached Bay Area flip research leads."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from .flipdb import FLIPDB_COLLECTION, FLIPDB_DATABASE
from .flips import property_key
from .market_history import HISTORY_PROJECTION
from .normalize import canonical_city, first_value, normalize_mongo_listing, parse_datetime, parse_number
from .signals import classify_description

BAY_COUNTIES = frozenset({
    'alameda', 'contra costa', 'marin', 'napa', 'san francisco', 'san mateo',
    'santa clara', 'solano', 'sonoma',
})
DETACHED = frozenset({'detached', 'de', 'single family', 'single family residence'})
ACTIVE = ('ACTV', 'NEW', 'BOMK', 'PCH')
CLOSED = ('SLD', 'SOLD', 'CLOSED')
HORIZON = timedelta(days=365)
# FlipDB intentionally excludes holds below 14 days as likely transfer artifacts.
MIN_HOLD = 14
NUMERIC = ('log_original_ask', 'log_ask_per_sqft', 'log_living_sqft', 'log_lot_sqft',
           'year_built', 'beds', 'lot_to_living_ratio')
CATEGORICAL = ('county', 'city')
PROJECTION = {
    **HISTORY_PROJECTION,
    **dict.fromkeys(('SOURCE_MLS', 'COUNTY_OR_PARISH', 'LIST_PRICE', 'SQFT', 'LOT_SQFT',
                     'BEDROOMS_TOTAL', 'YEAR_BUILT', '_inserted_at', '_history',
                     'active_last_seen_at', 'active_missing_since', 'SALE_OR_RENT',
                     'details.SALE_OR_RENT', 'details.LISTING_CONTRACT_DATE',
                     'details.PURCHASE_CONTRACT_DATE', 'details.ORIGINAL_LIST_PRICE'), 1),
    '_id': 0,
}
PAIR_PROJECTION = dict.fromkeys(('buy_mls', 'sell_mls', 'buy_date', 'sell_date',
                                 'buy_price', 'sell_price', 'match_method'), 1)


@dataclass
class Sale:
    listing_id: str
    day: date
    price: float | None
    features: dict | None
    listed: date | None
    summary_observed_before_contract: bool


@dataclass
class Example:
    property_id: tuple[str, str]
    purchase: Sale
    resale_day: date
    label: int
    kind: str


def day(value):
    timestamp = parse_datetime(value)
    return timestamp.date() if timestamp else None


def amount(value, *, minimum=1):
    value = parse_number(value)
    return value if value is not None and math.isfinite(value) and value >= minimum else None


def for_sale(doc):
    kind = first_value(doc, 'details.SALE_OR_RENT', 'SALE_OR_RENT')
    return str(kind or '').strip().lower() in {'', 'for sale', 'sale'}


def original_features(doc, listed, contract=None):
    """Use acquisition listing facts and the explicitly original asking price.

    Rewind recorded edits to summary fields made on/after contract. When the
    first observation was after contract, the earliest physical facts are a proxy.
    """
    if not listed or not for_sale(doc):
        return None
    if contract:
        doc = doc.copy()
        fields = {'BUILDING_TYPE', 'SQFT', 'LOT_SQFT', 'BEDROOMS_TOTAL',
                  'YEAR_BUILT', 'CITY', 'COUNTY_OR_PARISH'}
        for change in reversed(doc.get('_history') or []):
            changed = day(change.get('timestamp'))
            field = change.get('field')
            if changed and changed >= contract and field in fields:
                doc[field] = change.get('old_value')
    county = str(doc.get('COUNTY_OR_PARISH') or '').strip().lower()
    subtype = str(doc.get('BUILDING_TYPE') or '').strip().lower()
    city = canonical_city(doc.get('CITY'))
    ask = amount(first_value(doc, 'details.ORIGINAL_LIST_PRICE'), minimum=10_000)
    sqft = amount(doc.get('SQFT'), minimum=100)
    if county not in BAY_COUNTIES or subtype not in DETACHED or not city or ask is None or sqft is None:
        return None
    lot = amount(doc.get('LOT_SQFT'), minimum=100)
    year = amount(doc.get('YEAR_BUILT'), minimum=1700)
    beds = amount(doc.get('BEDROOMS_TOTAL'), minimum=0)
    return {
        'log_original_ask': math.log(ask), 'log_ask_per_sqft': math.log(ask / sqft),
        'log_living_sqft': math.log(sqft), 'log_lot_sqft': math.log(lot) if lot else np.nan,
        'year_built': year if year and year <= listed.year else np.nan,
        'beds': beds if beds is not None else np.nan,
        'lot_to_living_ratio': math.log(lot / sqft) if lot else np.nan,
        'county': county, 'city': city,
    }


def sales_by_property(documents, as_of):
    groups = defaultdict(list)
    counts = Counter()
    for doc in documents:
        if not for_sale(doc):
            continue
        listing = normalize_mongo_listing(doc)
        county = str(doc.get('COUNTY_OR_PARISH') or '').strip().lower()
        if county not in BAY_COUNTIES:
            continue
        counts['closed_records_in_bay_area'] += 1
        key = property_key(listing)
        closed = day(first_value(doc, 'details.CLOSE_DATE', 'CLOSE_DATE'))
        if key is None or key[0] != 'apn' or not closed or closed > as_of or not listing.listing_id:
            counts['missing_parcel_or_valid_close_date'] += 1
            continue
        contract = day(first_value(doc, 'details.PURCHASE_CONTRACT_DATE'))
        listed = day(first_value(doc, 'details.LISTING_CONTRACT_DATE'))
        # A recorded contract date bounds the pre-purchase marketing information.
        features = (original_features(doc, listed, contract)
                    if listed and contract and listed <= contract <= closed else None)
        inserted = day(doc.get('_inserted_at'))
        groups[(county, key[1])].append(Sale(
            listing.listing_id, closed, amount(first_value(doc, 'details.CLOSE_PRICE', 'CLOSE_PRICE')),
            features, listed, bool(inserted and contract and inserted < contract),
        ))
    return groups, counts


def observed_examples(groups, pairs, as_of, counts):
    existing = defaultdict(list)
    for pair in pairs:
        if pair.get('match_method') == 'apn':
            existing[(pair.get('buy_mls'), pair.get('sell_mls'))].append(pair)
    examples = []
    for property_id, events in groups.items():
        events.sort(key=lambda sale: sale.day)
        daily = Counter(sale.day for sale in events)
        for i, buy in enumerate(events):
            if buy.features is None:
                counts['outside_feature_cohort'] += 1
                continue
            sell = events[i + 1] if i + 1 < len(events) else None
            if daily[buy.day] != 1 or not buy.price:
                counts['ambiguous_purchase'] += 1
                continue
            if sell is None:
                reason = 'incomplete_followup' if buy.day + HORIZON > as_of else 'no_observed_resale'
                counts[reason] += 1
                continue
            hold = (sell.day - buy.day).days
            if daily[sell.day] != 1 or not sell.price or hold < MIN_HOLD:
                counts['ambiguous_or_very_short_resale'] += 1
                continue
            if hold <= HORIZON.days:
                matching = existing[(buy.listing_id, sell.listing_id)]
                if len(matching) != 1 or not agrees(matching[0], buy, sell):
                    counts['short_resale_without_agreeing_flipdb_pair'] += 1
                    continue
                label = int(10 * (sell.price - buy.price) >= 3 * buy.price)
                kind = 'short_positive' if label else 'short_negative'
            else:
                label, kind = 0, 'observed_late_resale'
            counts[kind] += 1
            examples.append(Example(property_id, buy, sell.day, label, kind))
    return examples


def agrees(pair, buy, sell):
    return (day(pair.get('buy_date')) == buy.day and day(pair.get('sell_date')) == sell.day
            and amount(pair.get('buy_price')) == buy.price and amount(pair.get('sell_price')) == sell.price)


def feature_matrix(items, numeric=NUMERIC, categorical=CATEGORICAL):
    return [[item[key] for key in (*numeric, *categorical)] for item in items]


def train(examples, numeric=NUMERIC, categorical=CATEGORICAL):
    if {row.label for row in examples} != {0, 1}:
        raise ValueError('Training needs both outcome classes. Check the dataset or date cutoff.')
    transform = ColumnTransformer([
        ('numeric', make_pipeline(SimpleImputer(strategy='median', keep_empty_features=True), StandardScaler()),
         list(range(len(numeric)))),
        ('location', OneHotEncoder(handle_unknown='infrequent_if_exist', min_frequency=15),
         list(range(len(numeric), len(numeric) + len(categorical)))),
    ])
    model = make_pipeline(transform, LogisticRegression(max_iter=500))
    features = feature_matrix((row.purchase.features for row in examples), numeric, categorical)
    return model.fit(features, [row.label for row in examples])


def scores(model, items, numeric=NUMERIC, categorical=CATEGORICAL):
    return model.decision_function(feature_matrix(items, numeric, categorical)).tolist()


def ranking_metrics(labels, predicted):
    order = sorted(range(len(labels)), key=lambda i: -predicted[i])
    found = {str(k): sum(labels[i] for i in order[:k]) for k in (10, 25, 50) if len(labels) >= k}
    return {
        'average_precision': average_precision_score(labels, predicted),
        'top_k': {k: {'hits': hits, 'precision': hits / int(k), 'recall': hits / sum(labels)}
                  for k, hits in found.items()},
    }


def observable_retrieval(groups, training, test, model, cutoff, end):
    """Count confirmed hits in a broad pool without assigning unknowns a label."""
    trained_parcels = {row.property_id for row in training}
    labeled = {(row.property_id, row.purchase.day, row.purchase.listing_id): row.label for row in test}
    pool = sorted((
        ((parcel, sale.day, sale.listing_id), sale) for parcel, sales in groups.items()
        if parcel not in trained_parcels
        for sale in sales if sale.features and cutoff <= sale.listed < end
    ), key=lambda row: (row[1].listed, row[0]))
    features = [sale.features for _, sale in pool]

    def at_budget(predicted):
        ranked = sorted(zip(predicted, pool), key=lambda item: -item[0])
        return {
            str(budget): dict(Counter(
                {1: 'confirmed_positive', 0: 'observed_negative', None: 'unverified'}[labeled.get(key)]
                for _, (key, _) in ranked[:budget]
            ))
            for budget in (25, 100, 250) if len(pool) >= budget
        }

    return {
        'historical_purchases': len(pool),
        'confirmed_positives': sum(labeled.values()),
        'unverified_outcomes': len(pool) - len(labeled),
        'model': at_budget(scores(model, features)),
        'lower_original_ask_per_sqft': at_budget([-row['log_ask_per_sqft'] for row in features]),
    }


def evaluate(examples, groups, cutoff, end):
    # Score from listing launch. Exclude any parcel shared across periods and
    # any training outcome with a closing date on/after the validation cutoff.
    test = sorted((row for row in examples if cutoff <= row.purchase.listed < end),
                  key=lambda row: (row.purchase.listed, row.purchase.listing_id))
    properties = {row.property_id for row in test}
    training = [row for row in examples if row.resale_day < cutoff and row.property_id not in properties]
    model = train(training)
    if {row.label for row in test} != {0, 1}:
        raise ValueError('Validation needs both outcome classes. Adjust --cutoff or --validation-end.')
    features = [row.purchase.features for row in test]
    labels = [row.label for row in test]
    predictions = scores(model, features)
    baseline = [-row['log_ask_per_sqft'] for row in features]
    result = {
        'launch_from': str(cutoff), 'launch_before': str(end),
        'training_outcomes': dict(Counter(row.kind for row in training)),
        'validation_outcomes': dict(Counter(row.kind for row in test)),
        'validation_prevalence': sum(labels) / len(labels),
        'model': ranking_metrics(labels, predictions),
        'lower_original_ask_per_sqft': ranking_metrics(labels, baseline),
        'retrieval_with_unverified_outcomes': observable_retrieval(groups, training, test, model, cutoff, end),
    }
    short = [i for i, row in enumerate(test) if row.kind != 'observed_late_resale']
    subset = [labels[i] for i in short]
    if set(subset) == {0, 1}:
        result['short_resales_only'] = {
            'prevalence': sum(subset) / len(subset),
            'model': ranking_metrics(subset, [predictions[i] for i in short]),
            'lower_original_ask_per_sqft': ranking_metrics(subset, [baseline[i] for i in short]),
        }
    return result


def active_candidates(documents, now, model, known_counties, *, numeric=NUMERIC,
                      categorical=CATEGORICAL, include_remarks=True, round_scores=True):
    candidates = []
    counts = Counter()
    for doc in documents:
        counts['read'] += 1
        seen = parse_datetime(doc.get('active_last_seen_at'))
        if (not seen or not now - timedelta(days=7) <= seen <= now or doc.get('active_missing_since')
                or first_value(doc, 'details.status') not in ACTIVE or doc.get('RAW_STATUS') not in ACTIVE):
            counts['not_recently_confirmed_active'] += 1
            continue
        listed = day(first_value(doc, 'details.LISTING_CONTRACT_DATE'))
        features = original_features(doc, listed)
        current = amount(doc.get('LIST_PRICE'), minimum=10_000)
        if (not features or listed > now.date() or not current or not doc.get('LISTING_ID')
                or features['county'] not in known_counties):
            counts['outside_feature_cohort'] += 1
            continue
        buy_listing = normalize_mongo_listing(doc)
        candidates.append((doc, buy_listing, features, current))
    if not candidates:
        return [], counts
    predictions = scores(model, [features for _, _, features, _ in candidates], numeric, categorical)
    ranked = sorted(zip(predictions, candidates), key=lambda entry: (-entry[0], entry[1][1].listing_id))
    results = []
    seen_properties = set()
    for score, (doc, listing, features, current) in ranked:
        key = property_key(listing)
        identity = (features['county'], key or ('listing', listing.listing_id))
        if identity in seen_properties:
            counts['duplicate_property'] += 1
            continue
        seen_properties.add(identity)
        street = ' '.join(str(first_value(doc, 'STREET_ADDRESS', 'details.STREET_ADDRESS') or '').split())
        original = amount(first_value(doc, 'details.ORIGINAL_LIST_PRICE'))
        result = {
            'rank': len(results) + 1, 'score': round(score, 5) if round_scores else score,
            'mls_id': listing.listing_id,
            'source_mls': doc.get('SOURCE_MLS'), 'address': street,
            'city': listing.city, 'county': features['county'], 'current_ask': current,
            'original_ask': original, 'ask_change_pct': round(100 * (current / original - 1), 2),
            'original_ask_per_sqft': round(math.exp(features['log_ask_per_sqft']), 2),
            'living_sqft': listing.living_sqft, 'year_built': amount(doc.get('YEAR_BUILT')),
            'last_seen': parse_datetime(doc['active_last_seen_at']).isoformat(),
        }
        if include_remarks:
            remarks = listing.description if isinstance(listing.description, str) else ''
            remarks = re.sub(r'\bfire[-‐‑–]damage', 'fire damage', remarks, flags=re.I)
            signals = classify_description(remarks)
            result['remarks_signals'] = {kind: [signal.phrase for signal in signals if signal.kind == kind]
                                         for kind in ('opportunity', 'risk')}
        results.append(result)
    counts['scored'] = len(results)
    return results, counts


def run(uri, cutoff, end, now, top, model_output=None):
    with MongoClient(uri, serverSelectionTimeoutMS=15_000) as client:
        listings = client.mls.mls_listings
        pairs = list(client[FLIPDB_DATABASE][FLIPDB_COLLECTION].find({
            'active': True, 'record_type': 'observed_short_hold_resale',
            'source.database': 'mls', 'source.collection': 'mls_listings',
        }, PAIR_PROJECTION))
        closed = listings.find({'MLS_STATUS': {'$in': CLOSED}}, PROJECTION, batch_size=1000)
        groups, counts = sales_by_property(closed, now.date())
        examples = observed_examples(groups, pairs, now.date(), counts)
        evaluation = evaluate(examples, groups, cutoff, end)
        model = train(examples)
        active_projection = {k: v for k, v in PROJECTION.items() if k != '_history'}
        active_projection['details.PUBLIC_REMARKS'] = 1
        active = listings.find({'MLS_STATUS': {'$in': ACTIVE}},
                               active_projection, batch_size=1000)
        counties = {row.purchase.features['county'] for row in examples}
        candidates, active_counts = active_candidates(active, now, model, counties)
    if model_output:
        from joblib import dump
        from .classifier_snapshot import atomic_write

        artifact = {'version': 1, 'model': model, 'counties': sorted(counties)}
        atomic_write(model_output, lambda handle: dump(artifact, handle))
    transform = model.steps[0][1]
    names = [*NUMERIC, *transform.named_transformers_['location'].get_feature_names_out(CATEGORICAL)]
    return {
        'as_of': now.isoformat(), 'flipdb_active_pairs_read': len(pairs), 'cohort': dict(counts),
        'labeled_with_summary_observed_before_contract': sum(
            row.purchase.summary_observed_before_contract for row in examples
        ),
        'evaluation': evaluation, 'active': dict(active_counts),
        'coefficients': dict(zip(names, model.steps[-1][1].coef_[0].tolist())),
        'flagged': candidates[:top],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cutoff', type=date.fromisoformat, default=date(2026, 1, 1))
    parser.add_argument('--validation-end', type=date.fromisoformat, default=date(2026, 5, 1))
    parser.add_argument('--top', type=int, default=25)
    parser.add_argument('--output', type=Path, help='private local JSON report instead of stdout')
    parser.add_argument('--env-file', type=Path, help='optional dotenv file containing MONGO_URI')
    parser.add_argument('--model-output', type=Path, help='optionally freeze the normally fitted classifier')
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    if not args.cutoff < args.validation_end <= now.date() or args.top < 1:
        parser.error('Use an ordered historical validation window and a positive --top.')
    uri = os.getenv('MONGODB_URI') or os.getenv('MONGO_URI')
    if not uri and args.env_file:
        from dotenv import dotenv_values

        values = dotenv_values(args.env_file)
        uri = values.get('MONGODB_URI') or values.get('MONGO_URI')
    if not uri:
        parser.error('Set MONGODB_URI or MONGO_URI in the environment or --env-file.')
    try:
        report = run(uri, args.cutoff, args.validation_end, now, args.top, args.model_output)
    except PyMongoError as error:
        parser.exit(1, f'Atlas read failed ({type(error).__name__}). Check database access and network connectivity.\n')
    except ValueError as error:
        parser.error(str(error))
    payload = json.dumps(report, indent=2, allow_nan=False) + '\n'
    if args.output:
        args.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Restrict new reports to the local user because they contain MLS research data.
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as file:
            file.write(payload)
    else:
        print(payload, end='')


if __name__ == '__main__':
    main()
