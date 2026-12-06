"""Frozen cohorts for the private visual experiment, using the Phase 2 outcome rules."""
from collections import Counter, defaultdict
from datetime import date
from hashlib import sha256
import math

from . import flip_opportunities as v1
from . import phase2_history as phase2
from .normalize import first_value

PAIR_FILTER = {'active': True, 'record_type': 'observed_short_hold_resale',
               'source.database': 'mls', 'source.collection': 'mls_listings'}
LABELS = {'positive': 1, 'observed_below_target': 0, 'observed_late_resale': 0}
CUTOFF = date(2025, 7, 1)
CANDIDATE_CUTOFFS = (CUTOFF, date(2025, 8, 1), date(2025, 9, 1), date(2025, 10, 1))


def listing_identity(doc):
    source, key = doc.get('SOURCE_MLS'), doc.get('LISTING_ID')
    return (source, key) if isinstance(source, str) and source and isinstance(key, str) and key else None


def historical_candidates(listings, now):
    docs = list(listings.find(phase2.CLOSED_QUERY, phase2.PROJECTION, batch_size=750))
    quality = Counter()
    groups, _ = v1.sales_by_property(
        (doc for doc in docs if doc.get('MLS_STATUS') in v1.CLOSED), now)
    events = phase2.transactions(docs, now, quality)
    labels = phase2.improved_labels(events, groups, now, quality)
    sources = defaultdict(set)
    contracts = {}
    for doc in docs:
        key = listing_identity(doc)
        if key:
            sources[key[1]].add(key[0])
            contracts[key] = v1.day(first_value(doc, 'details.PURCHASE_CONTRACT_DATE'))
    rows = []
    for parcel, purchases in groups.items():
        observed, _ = phase2.collapse_events(events.get(parcel, ()), Counter())
        follow = {a[0]: b[0] for a, b in zip(observed, observed[1:])}
        dates = set()
        for sale in sorted(purchases, key=lambda row: row.listing_id):
            if (not sale.features or sale.day in dates or
                    len(sources[sale.listing_id]) != 1):
                continue
            dates.add(sale.day)
            source = next(iter(sources[sale.listing_id]))
            kind = labels.get((parcel, sale.day), 'unknown_timeline')
            contract = contracts.get((source, sale.listing_id))
            rows.append({
                'source': source, 'listing': sale.listing_id, 'parcel': parcel, 'listed': sale.listed.isoformat(),
                'closed': sale.day.isoformat(), 'contract': contract.isoformat() if contract else None,
                'resale': follow[sale.day].isoformat() if sale.day in follow and kind in LABELS else None,
                'kind': kind, 'label': LABELS.get(kind),
                'features': {k: None if isinstance(v, float) and not math.isfinite(v) else v
                             for k, v in sale.features.items()},
                'summary_seen_precontract': sale.summary_observed_before_contract,
            })
    return rows, quality


def stable_order(row):
    return sha256(f"kitchen-v2-cohort-v1:{row['source']}:{row['listing']}".encode()).hexdigest()


def choose_ordinary(rows, paired, maximum=600):
    """Round-robin by outcome, county, and pre/post-cutoff, without filling unknowns as negatives."""
    strata = defaultdict(list)
    for row in rows:
        if row['listing'] not in paired and row.get('gallery_count') and row['label'] is not None:
            strata[(row['kind'], row['features']['county'], row['listed'] >= CUTOFF.isoformat())].append(row)
    for values in strata.values():
        values.sort(key=lambda row: (not row.get('kitchen_count'), stable_order(row)), reverse=True)
    selected = []
    while strata and len(selected) < maximum:
        for key in sorted(strata):
            selected.append(strata[key].pop())
            if not strata[key]:
                del strata[key]
            if len(selected) == maximum:
                break
    return selected


def split(rows, as_of, cutoff=CUTOFF):
    """Hold out later launches and all their parcels. Only observed outcomes enter fitting."""
    test = [row for row in rows if row['label'] is not None and
            cutoff <= date.fromisoformat(row['listed']) and
            date.fromisoformat(row['closed']) + v1.HORIZON <= as_of]
    held_parcels = {tuple(row['parcel']) for row in test}
    train = [row for row in rows if row['label'] is not None and row.get('resale') and
             date.fromisoformat(row['resale']) < cutoff and date.fromisoformat(row['closed']) < cutoff
             and tuple(row['parcel']) not in held_parcels]
    return train, test


def freeze_cutoff(rows, as_of):
    """Choose a date by class support, before opening predictions or measuring performance."""
    choices = []
    for cutoff in CANDIDATE_CUTOFFS:
        train, test = split(rows, as_of, cutoff)
        a, b = Counter(row['label'] for row in train), Counter(row['label'] for row in test)
        support = min(a[0], a[1], b[0], b[1])
        choices.append(((support, min(len(train), len(test))), cutoff, a, b))
    return max(choices, key=lambda item: item[0])[1]
