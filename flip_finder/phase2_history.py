"""Read-only audit of launch evidence, resale labels, and price bias."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
from zoneinfo import ZoneInfo

from pymongo import MongoClient
from pymongo.errors import PyMongoError
from scipy.stats import spearmanr

from . import flip_opportunities as old
from . import flip_opportunity_validation as validation
from .classifier_snapshot import atomic_write
from .flips import property_key
from .normalize import first_value, normalize_mongo_listing, parse_datetime

STATUS = {'MLS_STATUS': {'$in': old.CLOSED}}
CLOSED_QUERY = {'$or': [STATUS, {'details.status': {'$in': old.CLOSED}}]}
PROJECTION = {**validation.PROJECTION, **dict.fromkeys((
    'STREET_NUMBER', 'STREET_NAME', 'STREET_SUFFIX', 'UNIT_NUMBER',
    'details.STREET_NUMBER', 'details.STREET_NAME', 'details.STREET_SUFFIX', 'details.UNIT_NUMBER',
    'details.COUNTY_OR_PARISH', 'details.LIST_PRICE',
), 1)}
DAYS = 365
LOCAL_ZONE = ZoneInfo('America/Los_Angeles')


@dataclass(frozen=True)
class Transaction:
    key: tuple[str, str]
    listing_id: str
    source: str
    closed: date | None
    price: float | None
    address: tuple[str, str, str] | None
    conflict: bool
    size_conflict: bool


def clean(value):
    return re.sub(r'[^A-Z0-9]', '', str(value or '').upper())


def address(doc):
    street = clean(first_value(doc, 'STREET_NAME', 'details.STREET_NAME'))
    number = clean(first_value(doc, 'STREET_NUMBER', 'details.STREET_NUMBER'))
    unit = clean(first_value(doc, 'UNIT_NUMBER', 'details.UNIT_NUMBER'))
    return (number, street, unit) if street and number else None


def large_difference(a, b):
    return bool(a and b and abs(a - b) > max(100, .2 * min(a, b)))


def transactions(documents, as_of, counts):
    grouped = defaultdict(list)
    for doc in documents:
        if not old.for_sale(doc):
            continue
        listing = normalize_mongo_listing(doc)
        key = property_key(listing)
        county = str(doc.get('COUNTY_OR_PARISH') or '').strip().lower()
        if county not in old.BAY_COUNTIES or not key or key[0] != 'apn' or not listing.listing_id:
            counts['outside_parcel_scope'] += 1
            continue
        details = doc.get('details') or {}
        local_apn = clean(doc.get('PARCEL_NUMBER') or doc.get('APN'))
        detailed_apn = clean(details.get('PARCEL_NUMBER') or details.get('APN'))
        detailed_county = str(details.get('COUNTY_OR_PARISH') or '').strip().lower()
        detail_close, summary_close = old.day(details.get('CLOSE_DATE')), old.day(doc.get('CLOSE_DATE'))
        detail_price, summary_price = old.amount(details.get('CLOSE_PRICE')), old.amount(doc.get('CLOSE_PRICE'))
        closed = detail_close or summary_close
        if closed and closed > as_of:
            counts['future_close_date'] += 1
            continue
        listed, contract = old.day(details.get('LISTING_CONTRACT_DATE')), old.day(details.get('PURCHASE_CONTRACT_DATE'))
        date_conflict = bool(detail_close and summary_close and detail_close != summary_close)
        price_conflict = bool(detail_price and summary_price and detail_price != summary_price)
        conflicting_parcel = bool(local_apn and detailed_apn and local_apn != detailed_apn)
        conflicting_county = bool(detailed_county and detailed_county != county)
        if date_conflict or price_conflict:
            counts['summary_detail_close_disagreement'] += 1
        if conflicting_parcel or conflicting_county:
            counts['summary_detail_parcel_disagreement'] += 1
        summary_area = old.amount(doc.get('SQFT'))
        detail_area = old.amount(details.get('SQFT'))
        size_conflict = large_difference(summary_area, detail_area)
        counts['summary_detail_area_disagreement'] += size_conflict
        counts['recorded_area_above_10000_sqft'] += bool((summary_area or detail_area or 0) > 10_000)
        conflict = (date_conflict or price_conflict or conflicting_parcel or conflicting_county
                    or bool(closed and ((listed and listed > closed) or (contract and contract > closed))))
        row = Transaction((county, key[1]), listing.listing_id, str(doc.get('SOURCE_MLS') or ''),
                          closed, detail_price or summary_price, address(doc), conflict, size_conflict)
        grouped[row.key].append(row)
        # Quarantine both potentially affected parcel timelines when raw identities disagree.
        alternate = (detailed_county or county, detailed_apn or key[1])
        if (conflicting_parcel or conflicting_county) and alternate != row.key:
            grouped[alternate].append(row)
    return grouped


def collapse_events(entries, counts):
    events = defaultdict(list)
    for entry in entries:
        events[entry.closed].append(entry)
    undated = events.pop(None, [])
    for day, rows in events.items():
        signature = {(row.address, row.price) for row in rows}
        if len(rows) > 1:
            eligible = len(signature) == 1 and rows[0].address and rows[0].price and not any(row.conflict for row in rows)
            counts['duplicate_rows_collapsed' if eligible else 'ambiguous_rows_on_same_day'] += len(rows) - 1
        else:
            eligible = not rows[0].conflict
        if not eligible:
            events[day] = None
    return sorted(events.items()), bool(undated)


def improved_labels(grouped, legacy_groups, as_of, counts):
    labels = {}
    for key, purchases in legacy_groups.items():
        events, undated = collapse_events(grouped.get(key, []), counts)
        positions = {day: index for index, (day, _) in enumerate(events)}
        eligible = sorted((row for row in purchases if row.features), key=lambda row: row.listing_id)
        seen_days = set()
        for purchase in eligible:
            if purchase.day in seen_days:
                continue
            seen_days.add(purchase.day)
            outcome = 'unknown_timeline'
            pos = positions.get(purchase.day)
            if pos is not None and not undated:
                buy_rows = events[pos][1]
                buy = next((row for row in buy_rows or [] if row.listing_id == purchase.listing_id), None)
                if buy and buy.price and buy.address and not buy.size_conflict:
                    if pos + 1 == len(events):
                        outcome = 'unknown_mature' if (as_of - purchase.day).days >= DAYS else 'unknown_immature'
                    else:
                        closed, resale = events[pos + 1]
                        held = (closed - purchase.day).days
                        if not resale or resale[0].address != buy.address or not resale[0].price:
                            outcome = 'unknown_resale_match'
                        elif held < old.MIN_HOLD:
                            outcome = 'unknown_very_short'
                        elif held > DAYS:
                            outcome = 'observed_late_resale'
                        else:
                            outcome = 'positive' if 10 * (resale[0].price - buy.price) >= 3 * buy.price else 'observed_below_target'
                elif buy and buy.size_conflict:
                    outcome = 'unknown_purchase_area_conflict'
            labels[key, purchase.day] = outcome
    return labels


REWIND_FIELDS = ('LIST_PRICE', 'SQFT', 'LOT_SQFT', 'YEAR_BUILT', 'BEDROOMS_TOTAL',
                 'BUILDING_TYPE', 'CITY', 'COUNTY_OR_PARISH', 'RAW_STATUS')


def local_day(value):
    stamp = parse_datetime(value)
    return stamp.astimezone(LOCAL_ZONE).date() if stamp else None


def rewind_summary(doc, listed):
    """Recover candidate values from a consistent log. The log is incomplete by design."""
    inserted = local_day(doc.get('_inserted_at'))
    if not inserted or inserted > listed:
        return {}, set()
    fields = {field: doc[field] for field in REWIND_FIELDS if field in doc}
    rolled_back, invalid = set(), set()
    for event in reversed(doc.get('_history') or []):
        field = event.get('field')
        if field not in REWIND_FIELDS or field in invalid:
            continue
        changed = local_day(event.get('timestamp'))
        if changed is None or (changed > listed and ('new_value' not in event or fields.get(field) != event['new_value'])):
            fields.pop(field, None)
            invalid.add(field)
            rolled_back.discard(field)
        elif changed > listed:
            fields[field] = event.get('old_value')
            rolled_back.add(field)
    return fields, rolled_back


def launch_evidence(docs, launch_observations):
    counts = Counter()
    for doc in docs:
        details = doc.get('details') or {}
        listed = old.day(details.get('LISTING_CONTRACT_DATE'))
        if not listed:
            continue
        counts['records_with_launch_date'] += 1
        first_obs = launch_observations.get((doc.get('SOURCE_MLS'), doc.get('LISTING_ID')))
        if first_obs and first_obs[0].astimezone(LOCAL_ZONE).date() == listed:
            facts = first_obs[1]
            if (facts.get('RAW_STATUS') == 'ACTV' and old.amount(facts.get('LIST_PRICE'))
                    and old.amount(facts.get('SQFT'))):
                counts['verified_launch_day_asking_price_and_area'] += 1
        inserted = local_day(doc.get('_inserted_at'))
        if inserted and inserted <= listed:
            counts['summary_first_seen_by_launch'] += 1
            approximated, rolled_back = rewind_summary(doc, listed)
            counts['prelaunch_summary_with_rewindable_field_candidates'] += bool(rolled_back - {'RAW_STATUS'})
            if approximated.get('RAW_STATUS') == 'ACTV' and old.amount(approximated.get('SQFT')) and old.amount(approximated.get('LIST_PRICE')):
                counts['approximated_launch_summary_with_asking_price_and_area'] += 1
        fetched = validation.detail_day(doc.get('details_fetched'))
        counts['current_detail_at_or_before_launch'] += bool(fetched and fetched <= listed)
    return dict(counts)


def journal_observations(path):
    if path is None:
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute("SELECT source, listing_id, observed_at, facts FROM observations WHERE stage='active_summary'")
        return {(source, key): (datetime.fromisoformat(stamp), json.loads(facts)) for source, key, stamp, facts in rows}


def price_band(price):
    return sum(price >= upper for upper in (750_000, 1_250_000, 2_000_000))


def selection_profile(groups, labels, prior):
    county, bands = defaultdict(Counter), defaultdict(Counter)
    for parcel, sales in groups.items():
        purchases = {}
        for row in sorted(sales, key=lambda item: item.listing_id):
            if row.features:
                purchases.setdefault(row.day, row.features)
        for day, features in purchases.items():
            key = parcel, day
            for counts in (county[features['county']], bands[price_band(math.exp(features['log_original_ask']))]):
                counts['eligible'] += 1
                counts['legacy_labeled'] += key in prior
                counts['phase2_observed_outcome'] += not labels[key].startswith('unknown')
                counts['phase2_positive'] += labels[key] == 'positive'
    return {'by_county': dict(county), 'by_price_band': dict(bands)}


def price_comparison(groups, before, labels, as_of):
    windows = []
    for start, end in validation.WINDOWS:
        pool = {}
        for parcel, sales in groups.items():
            for sale in sorted(sales, key=lambda row: row.listing_id):
                if sale.features and start <= sale.listed < end and validation.full_followup(sale, as_of):
                    pool.setdefault((parcel, sale.day), sale.features)
        strata = defaultdict(list)
        for key, row in pool.items():
            strata[row['city'], price_band(math.exp(row['log_original_ask']))].append(key)
        local_ranks = {}
        for keys in strata.values():
            if len(keys) >= 10:
                for i, key in enumerate(sorted(keys, key=lambda k: (pool[k]['log_ask_per_sqft'], k))):
                    local_ranks[key] = i / (len(keys) - 1)
        eligible = sorted(local_ranks)
        def hits(order):
            ranked = sorted(eligible, key=order)
            return {str(k): {
                'legacy_confirmed': sum(before.get(key) == 'positive' for key in ranked[:k]),
                'phase2_observed': sum(labels.get(key) == 'positive' for key in ranked[:k]),
            } for k in (25, 100, 250) if len(eligible) >= k}
        windows.append({'from': str(start), 'before': str(end), 'mature_purchases': len(pool),
                        'same_city_price_band_pool': len(eligible),
                        'known_positives_in_comparison_pool': sum(labels.get(key) == 'positive' for key in eligible),
                        'cheapest_ask': hits(lambda k: pool[k]['log_original_ask']),
                        'cheapest_per_sqft': hits(lambda k: pool[k]['log_ask_per_sqft']),
                        'relative_cheapness_per_sqft': hits(local_ranks.get)})
    return windows


def active_bias(report, active_docs):
    scores = {(row['source_mls'], row['mls_id']): row for row in report['scores']}
    strata = defaultdict(list)
    rows = []
    for doc in active_docs:
        rank = scores.get((doc.get('SOURCE_MLS'), doc.get('LISTING_ID')))
        price = old.amount(first_value(doc, 'details.ORIGINAL_LIST_PRICE'))
        sqft = old.amount(doc.get('SQFT'))
        year = old.amount(doc.get('YEAR_BUILT'), minimum=1700)
        city = str(doc.get('CITY') or '').strip().upper()
        if rank and price and sqft and city:
            item = (rank['score'], price, price / sqft, year, rank['rank'])
            rows.append(item)
            strata[city, price_band(price)].append(item)
    def rho(items, column):
        pairs = [(row[0], row[column]) for row in items if row[column] is not None]
        if not pairs:
            return None
        x, y = zip(*pairs)
        if len(set(x)) > 1 and len(set(y)) > 1:
            return float(spearmanr(x, y)[0])
        return None
    def med(items, pos):
        values = [row[pos] for row in items if row[pos] is not None]
        return median(values) if values else None
    selected = [row for row in rows if row[4] <= math.ceil(.05 * report['population'])]
    result = {'matched_active_scores': len(rows), 'matched_top_5_percent': len(selected)}
    if rows and selected:
        result.update({name: {'all_median': med(rows, i), 'top_5_percent_median': med(selected, i),
                              'spearman_score_correlation': rho(rows, i)}
                       for name, i in [('original_ask', 1), ('original_ask_per_sqft', 2), ('year_built', 3)]})
    for key, column in [('original_ask', 1), ('original_ask_per_sqft', 2)]:
        estimates = [(len(group), rho(group, column)) for group in strata.values() if len(group) >= 20]
        valid = [(n, value) for n, value in estimates if value is not None]
        result[f'within_city_and_price_band_{key}'] = {'strata': len(valid), 'rows': sum(n for n, _ in valid),
            'mean_spearman_weighted_by_size': sum(n * value for n, value in valid) / sum(n for n, _ in valid) if valid else None}
    return result


def run(uri, as_of, snapshot, scores):
    with MongoClient(uri, serverSelectionTimeoutMS=15000) as client:
        listings = client.mls.mls_listings
        docs = list(listings.find(CLOSED_QUERY, PROJECTION, batch_size=1000))
        pairs = list(client.flip_finder.flipdb.find({'active': True, 'record_type': 'observed_short_hold_resale',
                           'source.database': 'mls', 'source.collection': 'mls_listings'}, old.PAIR_PROJECTION))
        bias = active_bias(scores, listings.find({'MLS_STATUS': {'$in': old.ACTIVE}},
            dict.fromkeys(('SOURCE_MLS', 'LISTING_ID', 'SQFT', 'YEAR_BUILT', 'CITY', 'details.ORIGINAL_LIST_PRICE'), 1))) if scores else None
    legacy_docs = [doc for doc in docs if doc.get('MLS_STATUS') in old.CLOSED]
    groups, legacy_counts = old.sales_by_property(legacy_docs, as_of)
    prior = old.observed_examples(groups, pairs, as_of, legacy_counts)
    quality = Counter()
    settled = transactions(docs, as_of, quality)
    labels = improved_labels(settled, groups, as_of, quality)
    before = {(item.property_id, item.purchase.day): {'short_positive': 'positive',
                 'short_negative': 'observed_below_target', 'observed_late_resale': 'observed_late_resale'}[item.kind]
              for item in prior}
    combined = Counter((before.get(key, 'unknown'), value) for key, value in labels.items())
    return {'as_of': as_of.isoformat(), 'closed_summary_or_detail_rows': len(docs), 'closed_summary_rows': len(legacy_docs),
            'legacy_counts': dict(legacy_counts), 'data_quality': dict(quality), 'phase2_labels': dict(Counter(labels.values())),
            'label_transitions': {f'{a} -> {b}': n for (a, b), n in combined.items()},
            'launch_evidence': launch_evidence(legacy_docs, journal_observations(snapshot)),
            'selection_profile': selection_profile(groups, labels, before),
            'closed_rows_by_building_type': dict(Counter(str(doc.get('BUILDING_TYPE') or 'missing') for doc in legacy_docs).most_common(12)),
            'retrospective_price_baselines': price_comparison(groups, before, labels, as_of), 'active_frozen_score_bias': bias}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--journal', type=Path, help='optional forward-capture observation file')
    parser.add_argument('--scores', type=Path, help='existing active score snapshot for descriptive analysis')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    uri = os.getenv('MONGODB_URI') or os.getenv('MONGO_URI')
    if not uri and args.env_file:
        from dotenv import dotenv_values
        values = dotenv_values(args.env_file)
        uri = values.get('MONGODB_URI') or values.get('MONGO_URI')
    if not uri:
        parser.error('Set MONGODB_URI or MONGO_URI.')
    try:
        report = run(uri, datetime.now(timezone.utc).date(), args.journal,
                     json.loads(args.scores.read_text()) if args.scores else None)
    except PyMongoError as error:
        parser.exit(1, f'Atlas read failed ({type(error).__name__}).\n')
    atomic_write(args.output, lambda handle: handle.write((json.dumps(report, indent=2, allow_nan=False) + '\n').encode()))


if __name__ == '__main__':
    main()
