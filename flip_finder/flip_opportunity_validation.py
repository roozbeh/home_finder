"""Audit launch evidence and evaluate structured flip rankings on mature MLS cohorts."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

import numpy as np
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from . import flip_opportunities as legacy
from .flips import property_key
from .normalize import first_value, normalize_mongo_listing

WINDOWS = ((date(2025, 5, 1), date(2025, 7, 1)),
           (date(2025, 7, 1), date(2025, 9, 1)),
           (date(2025, 9, 1), date(2025, 10, 15)))
COMPACT_NUMERIC = ('log_ask_per_sqft', 'log_living_sqft', 'lot_to_living_ratio', 'age_at_launch')
COMPACT_CATEGORICAL = ('county',)
PROJECTION = {**legacy.PROJECTION, **dict.fromkeys((
    '_updated_at', 'details_fetched', 'details.SQFT', 'details.BUILDING_TYPE',
), 1)}


def detail_day(value):
    parsed = legacy.day(value)
    if parsed is None and isinstance(value, str):
        try:
            return datetime.strptime(value, '%B %d %Y %I:%M%p').date()
        except ValueError:
            pass
    return parsed


def archive_evidence(doc, sale):
    """Conservative calendar-day bounds on the archived inputs used by v1."""
    inserted = legacy.day(doc.get('_inserted_at'))
    updated = legacy.day(doc.get('_updated_at'))
    details = detail_day(doc.get('details_fetched'))
    first_by_launch = bool(inserted and inserted <= sale.listed)
    summary_by_launch = bool(first_by_launch and updated and inserted <= updated <= sale.listed)
    details_by_launch = bool(details and details <= sale.listed)
    return {
        'summary_first_seen_by_launch': first_by_launch,
        'current_summary_timestamp_by_launch': summary_by_launch,
        'current_details_timestamp_by_launch': details_by_launch,
        'both_archived_input_timestamps_by_launch': summary_by_launch and details_by_launch,
    }


@dataclass(frozen=True)
class Comparable:
    closed: date
    observed: date
    parcel: str
    sqft: float
    price: float


def market_key(doc):
    county = str(doc.get('COUNTY_OR_PARISH') or '').strip().lower()
    zip_code = str(first_value(doc, 'POSTAL_CODE', 'ZIP', 'ZIP_CODE', 'details.POSTAL_CODE') or '')
    match = re.match(r'^\s*(\d{5})(?:\D|$)', zip_code)
    return (county, match[1]) if match else None


def close_snapshot(doc):
    closed = legacy.day(first_value(doc, 'details.CLOSE_DATE'))
    observed = detail_day(doc.get('details_fetched'))
    if closed and observed and closed <= observed and first_value(doc, 'details.status') in legacy.CLOSED:
        return closed, observed
    return None


def comparable_index(docs):
    index = defaultdict(list)
    for doc in docs:
        key = market_key(doc)
        subtype = first_value(doc, 'details.BUILDING_TYPE', 'BUILDING_TYPE')
        snapshot = close_snapshot(doc)
        if (not key or key[0] not in legacy.BAY_COUNTIES or not snapshot or not legacy.for_sale(doc)
                or str(subtype or '').strip().lower() not in legacy.DETACHED):
            continue
        price = legacy.amount(first_value(doc, 'details.CLOSE_PRICE'), minimum=10_000)
        sqft = legacy.amount(first_value(doc, 'details.SQFT'), minimum=100)
        parcel = property_key(normalize_mongo_listing(doc))
        if price and sqft and parcel and parcel[0] == 'apn':
            index[key].append(Comparable(*snapshot, parcel[1], sqft, price))
    for comps in index.values():
        comps.sort(key=lambda comp: (comp.closed, comp.observed, comp.parcel, comp.price, comp.sqft), reverse=True)
    return index


def nearby_price(comps, as_of, parcel, sqft):
    """Same ZIP, last six months, size within 25%, five distinct other parcels."""
    values = {}
    earliest = as_of - timedelta(days=180)
    for comp in comps:
        if comp.closed < earliest:
            break
        if (comp.observed >= as_of or comp.parcel == parcel
                or not 0.75 <= comp.sqft / sqft <= 1.25):
            continue
        values.setdefault(comp.parcel, comp.price / comp.sqft)
    return len(values), median(values.values()) if len(values) >= 5 else None


def compact_features(features, listed):
    return {**features, 'age_at_launch': max(0, listed.year - features['year_built'])
            if math.isfinite(features['year_built']) else np.nan}


def sale_key(parcel, sale):
    return parcel, sale.day, sale.listing_id


def full_followup(sale, as_of):
    return sale.day + legacy.HORIZON <= as_of


def evaluation_metrics(pool, labels, predictions):
    ordered = sorted(zip(predictions, pool), key=lambda row: -row[0])
    confirmed = sum(labels.values())
    prevalence = confirmed / len(labels)
    known = [(labels[key], score) for score, (key, _) in ordered if key in labels]
    truth, scores = zip(*known)
    result = legacy.ranking_metrics(truth, scores)
    for entry in result['top_k'].values():
        entry['lift_vs_labeled_prevalence'] = entry['precision'] / prevalence
    broad = {}
    for k in (25, 100, 250):
        if len(ordered) >= k:
            top = [labels.get(key) for _, (key, _) in ordered[:k]]
            hits = top.count(1)
            expected = k * confirmed / len(pool)
            broad[str(k)] = {'confirmed_hits': hits, 'observed_negatives': top.count(0),
                             'unknown': top.count(None), 'expected_confirmed_hits_under_random_order': expected,
                             'confirmed_hit_enrichment_vs_random': hits / expected}
    return {'labeled_only': result, 'broad_pool': broad}


def compare_window(groups, examples, start, end, as_of, snapshots):
    launched = [(sale_key(parcel, sale), sale) for parcel, sales in groups.items()
                for sale in sales if sale.features and start <= sale.listed < end]
    mature = sorted((row for row in launched if full_followup(row[1], as_of)),
                    key=lambda row: (row[1].listed, row[0]))
    purchases = {}
    for key, sale in mature:
        purchases.setdefault(key[:2], (key, sale))
    pool = list(purchases.values())
    test_keys = {key for key, _ in pool}
    test_parcels = {key[0] for key in test_keys}
    test = [row for row in examples if sale_key(row.property_id, row.purchase) in test_keys]
    training = [row for row in examples if row.resale_day < start and row.property_id not in test_parcels]
    labels = {sale_key(row.property_id, row.purchase): row.label for row in test}
    stored_at_cutoff = sum(
        any(closed == row.resale_day and stamp < start for closed, stamp in snapshots[row.property_id])
        and any(closed == row.purchase.day and stamp < start for closed, stamp in snapshots[row.property_id])
        for row in training
    )
    result = {
        'listing_launch_from': str(start), 'listing_launch_before': str(end),
        'eligible_closed_listing_records': len(launched), 'mature_candidate_pool': len(pool),
        'duplicate_mature_parcel_close_days': len(mature) - len(pool),
        'training_label_kinds': dict(Counter(row.kind for row in training)),
        'training_with_365_day_followup_at_fit': sum(full_followup(row.purchase, start) for row in training),
        'training_with_both_archive_close_snapshots_before_fit': stored_at_cutoff,
        'mature_test_label_kinds': dict(Counter(row.kind for row in test)),
        'mature_test_unknown': len(pool) - len(test),
        'mature_pool_by_county': dict(Counter(sale.features['county'] for _, sale in pool)),
        'labeled_test_by_county': dict(Counter(row.purchase.features['county'] for row in test)),
    }
    if set(labels.values()) != {0, 1} or {row.label for row in training} != {0, 1}:
        return result
    features = [sale.features for _, sale in pool]
    result['original_ask_per_sqft_medians'] = {
        'labeled': round(median(math.exp(sale.features['log_ask_per_sqft'])
                                for key, sale in pool if key in labels), 2),
        'unknown': round(median(math.exp(sale.features['log_ask_per_sqft'])
                                for key, sale in pool if key not in labels), 2)
        if len(pool) > len(labels) else None,
    }
    compact_training = [replace(row, purchase=replace(
        row.purchase, features=compact_features(row.purchase.features, row.purchase.listed),
    )) for row in training]
    compact = legacy.train(compact_training, COMPACT_NUMERIC, COMPACT_CATEGORICAL)
    result['rankings'] = {
        name: evaluation_metrics(pool, labels, scores)
        for name, scores in {
            'lowest_original_ask_per_sqft': [-row['log_ask_per_sqft'] for row in features],
            'existing_logistic': legacy.scores(legacy.train(training), features),
            'compact_logistic': legacy.scores(compact, [compact_features(s.features, s.listed) for _, s in pool],
                                              COMPACT_NUMERIC, COMPACT_CATEGORICAL),
        }.items()
    }
    return result


def run(uri, now, top):
    with MongoClient(uri, serverSelectionTimeoutMS=15_000) as client:
        listings = client.mls.mls_listings
        pairs = list(client[legacy.FLIPDB_DATABASE][legacy.FLIPDB_COLLECTION].find({
            'active': True, 'record_type': 'observed_short_hold_resale',
            'source.database': 'mls', 'source.collection': 'mls_listings',
        }, {**legacy.PAIR_PROJECTION, 'first_seen_at': 1}))
        docs = list(listings.find({'MLS_STATUS': {'$in': legacy.CLOSED}}, PROJECTION, batch_size=1000))
        groups, counts = legacy.sales_by_property(docs, now.date())
        examples = legacy.observed_examples(groups, pairs, now.date(), counts)
        active_projection = {k: v for k, v in PROJECTION.items() if k != '_history'}
        active = list(listings.find({'MLS_STATUS': {'$in': legacy.ACTIVE}}, active_projection, batch_size=1000))

    document_counts = Counter(str(doc.get('LISTING_ID') or doc.get('DCID') or '') for doc in docs)
    indexed_docs = {key: doc for doc in docs
                    if (key := str(doc.get('LISTING_ID') or doc.get('DCID') or '')) and document_counts[key] == 1}
    labeled = {sale_key(row.property_id, row.purchase) for row in examples}
    archive, labeled_archive, snapshots = Counter(), Counter(), defaultdict(set)
    launch_comps = Counter()
    comps = comparable_index(docs)
    for parcel, sales in groups.items():
        for sale in sales:
            doc = indexed_docs.get(sale.listing_id)
            if doc is None:  # An ambiguous source ID supplies no verifiable timestamp.
                continue
            snapshot = close_snapshot(doc)
            if snapshot:
                snapshots[parcel].add(snapshot)
            if sale.features is None:
                continue
            evidence = archive_evidence(doc, sale)
            archive.update({key: int(value) for key, value in evidence.items()})
            is_labeled = sale_key(parcel, sale) in labeled
            if is_labeled:
                labeled_archive.update({key: int(value) for key, value in evidence.items()})
            sqft = math.exp(sale.features['log_living_sqft'])
            if nearby_price(comps.get(market_key(doc), ()), sale.listed, parcel[1], sqft)[1] is not None:
                launch_comps['eligible_with_five_historically_observable_comps'] += 1
                launch_comps['labeled_with_five_historically_observable_comps'] += int(is_labeled)

    windows = [compare_window(groups, examples, start, end, now.date(), snapshots)
               for start, end in (*WINDOWS, (date(2026, 1, 1), date(2026, 5, 1)))]
    ranking, active_counts = legacy.active_candidates(
        active, now, legacy.train(examples), {row.purchase.features['county'] for row in examples},
        include_remarks=False,
    )
    active_docs = {(doc.get('SOURCE_MLS'), doc.get('LISTING_ID')): doc for doc in active}
    sizes = [math.exp(row.purchase.features['log_living_sqft']) for row in examples]
    min_size, max_size = round(min(sizes), 6), round(max(sizes), 6)
    for lead in ranking[:top]:
        doc = active_docs[(lead['source_mls'], lead['mls_id'])]
        parcel = property_key(normalize_mongo_listing(doc))
        sqft = lead['living_sqft']
        n, local_median = nearby_price(comps.get(market_key(doc), ()), now.date(), parcel[1] if parcel else None, sqft)
        detail_sqft = legacy.amount(first_value(doc, 'details.SQFT'))
        lead.update({
            'current_ask_per_sqft': round(lead['current_ask'] / sqft, 2),
            'local_sale_comps': n, 'local_median_closed_price_per_sqft': round(local_median, 2) if local_median else None,
            'current_ask_pct_vs_local_median': round(100 * (lead['current_ask'] / sqft / local_median - 1), 1)
            if local_median else None,
            'area_outside_labeled_sample': not min_size <= sqft <= max_size,
            'summary_detail_area_difference_pct': round(100 * (detail_sqft / sqft - 1), 1) if detail_sqft else None,
        })
    return {
        'as_of': now.isoformat(), 'label_audit': dict(counts), 'eligible_purchases': sum(
            sale.features is not None for sales in groups.values() for sale in sales
        ), 'launch_evidence_all': dict(archive), 'launch_evidence_labeled': dict(labeled_archive),
        'historical_comps_coverage': dict(launch_comps),
        'flipdb_pairs_materialized_before_window_starts': {
            str(start): sum(bool(stamp and stamp < start) for stamp in
                            (legacy.day(row.get('first_seen_at')) for row in pairs))
            for start, _ in WINDOWS
        },
        'strict_launch_evaluation': 'blocked' if not labeled_archive['both_archived_input_timestamps_by_launch']
        else 'requires field-level verification of timestamp candidates',
        'retrospective_windows': windows, 'active': dict(active_counts),
        'scored_active_by_county': dict(Counter(row['county'] for row in ranking)),
        'active_ranking': 'existing_logistic_provisional_with_structured_review_fields', 'shortlist': ranking[:top],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--top', type=int, default=25)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.top < 1:
        parser.error('--top must be positive')
    uri = os.getenv('MONGODB_URI') or os.getenv('MONGO_URI')
    if not uri and args.env_file:
        from dotenv import dotenv_values

        values = dotenv_values(args.env_file)
        uri = values.get('MONGODB_URI') or values.get('MONGO_URI')
    if not uri:
        parser.error('Set MONGODB_URI or MONGO_URI in the environment or --env-file.')
    try:
        report = run(uri, datetime.now(timezone.utc), args.top)
    except PyMongoError as error:
        parser.exit(1, f'Atlas read failed ({type(error).__name__}). Check database access and connectivity.\n')
    args.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as output:
        json.dump(report, output, indent=2, allow_nan=False)
        output.write('\n')


if __name__ == '__main__':
    main()
