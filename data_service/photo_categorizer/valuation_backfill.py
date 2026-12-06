"""Refresh Flip Finder valuations and underwriting from the offline MLS sales inventory."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from hashlib import sha256
from pathlib import Path
from statistics import median
import fcntl
import gzip
import json
import os
import re

from pymongo import MongoClient, ReplaceOne

from active_listing import monthly_hoa
from arv_pilot import SALES_PROJECTION, SUBJECT_PROJECTION, facts, remarks_evidence
from buyer_atlas import AtlasCatalog
from buyer_investment import (DEFAULTS, VERSION as FINANCIAL, recommendation_projection,
                              room_gallery_fingerprint, subject_fingerprint)
from buyer_live_feed import BAY_COUNTY_QUERY, integer_amount, read_stamp
from investment_pilot import preview, write_preview
from kitchen_backfill_v3 import DB_NAME, LOCAL_MONGO, env_uri
from kitchen_v3_evidence import gallery_fingerprint
from market_valuation import METHODS, VERSION, MarketSales, sale_valid


RESTRICTED = re.compile(r'\b(?:below.market.rate (?:housing|program|unit|home|condo)|'
                        r'deed.restricted (?:housing|unit|home|resale)|income.restricted (?:housing|unit|home)|'
                        r'fractional ownership|resale price restrictions)\b', re.IGNORECASE)


def sales_inventory(collection, output, stamp, refresh=False, visuals=None):
    cache = output / 'valuation-sales.json.gz'
    if cache.exists() and not refresh:
        with gzip.open(cache, 'rt') as handle:
            known = json.load(handle)
        if known['as_of'] == stamp.isoformat():
            return known['sales']
    rows = []
    with collection.find({'RAW_STATUS': 'SLD', 'COUNTY_OR_PARISH': BAY_COUNTY_QUERY},
                         SALES_PROJECTION, batch_size=750, max_time_ms=180_000) as cursor:
        for doc in cursor:
            if not doc.get('SOURCE_MLS') or not doc.get('LISTING_ID'):
                continue
            detail = doc.get('details') or {}
            closed = read_stamp(detail.get('CLOSE_DATE')) or read_stamp(doc.get('CLOSE_DATE'))
            if not closed or not 0 < (stamp - closed.date()).days <= 1150:
                continue
            row = geographic_facts(doc)
            row.update(price=integer_amount(detail.get('CLOSE_PRICE') or doc.get('CLOSE_PRICE')),
                       sale_date=closed.date().isoformat(), remarks=remarks_evidence(detail.get('PUBLIC_REMARKS')),
                       visuals=(visuals or {}).get((row['source'], row['listing']), {}))
            if sale_valid(row):
                rows.append(row)
    temporary = cache.with_suffix('.next')
    with gzip.open(temporary, 'wt') as handle:
        json.dump({'as_of': stamp.isoformat(), 'sales': rows}, handle, separators=(',', ':'))
    temporary.replace(cache)
    return rows


def geographic_facts(doc):
    remarks = (doc.get('details') or {}).get('PUBLIC_REMARKS')
    return {**facts(doc), 'county': ' '.join(str(doc.get('COUNTY_OR_PARISH') or '').casefold().split()),
            'restricted': isinstance(remarks, str) and bool(RESTRICTED.search(remarks))}


def active_inventory(catalog, scores, stamp, ids=None):
    ranks = {(row['source_mls'], row['mls_id']): row['rank'] for row in scores['scores']}
    population = scores['population']
    query = catalog._eligible_candidates('sale')
    if ids is not None:
        query['LISTING_ID'] = {'$in': sorted({listing for _, listing in ids})}
    result = []
    with catalog.collection.find(query, SUBJECT_PROJECTION, batch_size=250) as cursor:
        for doc in cursor:
            identity = (doc['SOURCE_MLS'], doc['LISTING_ID'])
            if ids is not None and identity not in ids:
                continue
            home, _, _ = next(catalog._project([doc], stamp, summary=True, include_gallery=False,
                                                search_summary=True), (None, None, None))
            if not home or home['market'] != 'sale':
                continue
            rule = catalog.rules[identity[0]]
            allowed = rule.get('internet_display_values', {}).get(doc['details'].get('INTERNET_DISPLAY'), ())
            if not {'address', 'media'} <= set(allowed):
                continue
            rank = ranks.get(identity)
            group = next((label for pct, label in ((5, 'Top 5%'), (10, 'Next 5%'), (25, 'Next 15%'))
                          if rank and rank <= 1 + (population - 1) * pct // 100), 'Other scored' if rank else 'Unscored')
            result.append((rank or population + 1, home['id'], {'doc': doc, 'home': home, 'rank': rank, 'group': group}))
    return [row for _, _, row in sorted(result, key=lambda item: item[:2])]


def compute(row, previous, market, stamp, kitchen=None):
    doc, home = row['doc'], row['home']
    subject = geographic_facts(doc)
    gallery = gallery_fingerprint(doc)
    fingerprint = subject_fingerprint(doc)
    rooms = room_gallery_fingerprint(doc, gallery)
    saved = previous if previous else {}
    same_scope = bool(saved and saved['gallery'] == gallery and saved.get('room_gallery') == rooms)
    old_valuation = saved.get('arv') if saved.get('subject') == fingerprint else None
    arv = market.valuation(subject, old_valuation)
    hoa, hoa_basis = monthly_hoa(doc)
    budget = saved['budget'] if same_scope else {'base': None, 'low': None, 'high': None, 'items': [], 'partial': True}
    assumptions = {**DEFAULTS, 'purchase': home['price'], 'resale': (arv['estimates'] or {}).get('base'),
                   'renovation': budget['base'], 'hoa_monthly': round(hoa, 2) if hoa is not None else None}
    record = {**(saved if same_scope else {}), '_id': home['id'], 'source': subject['source'],
              'listing': subject['listing'], 'city': subject['raw_city'], 'property_type': home.get('property_type'),
              'rank': row['rank'], 'priority_group': row['group'], 'price': home['price'],
              'gallery': gallery, 'room_gallery': rooms, 'subject': fingerprint,
              'gallery_checked': read_stamp(doc.get('photo_gallery_fetched')),
              'budget': budget, 'arv': arv, 'assumptions': assumptions, 'rooms': saved.get('rooms', {}) if same_scope else {},
              'hoa_basis': hoa_basis, 'inspection': saved.get('inspection', []) if same_scope else [], 'scenarios': {},
              'calculated_at': stamp, 'financial_version': FINANCIAL,
              'valuation_refresh': VERSION, 'valuation_refresh_date': market.as_of.isoformat()}
    if not record.get('kitchen') and not record.get('kitchen_hidden') and kitchen and kitchen.get('gallery') == gallery:
        record['kitchen'] = kitchen.get('features')
    model = recommendation_projection(preview(record), home['price'])
    evidence = model['result'] or {}
    record.update(results=evidence or None, underwriting={'offer': evidence.get('offer'), 'renovation':
                  model['inputs']['renovation'], 'profit': evidence.get('result'), 'roi': evidence.get('roi'),
                  'confidence': arv['quality'], 'asking': home['price'],
                  'minimum': model['minimum'], 'target': model['inputs']['target']},
                  analysis_status='complete', recommendation_available=bool(evidence.get('offer')))
    return record


def holdout(sales, stamp):
    """Use earlier closed sales at every cutoff and compare to the withheld transaction."""
    sales = [{**row, 'visuals': {}} for row in sales]
    errors = defaultdict(list)
    natural = defaultdict(int)
    last = stamp - timedelta(days=75)
    for cutoff in (last - timedelta(days=120), last - timedelta(days=60), last):
        market = MarketSales(sales, cutoff)
        pool = [row for row in sales if 14 <= (date.fromisoformat(row['sale_date']) - cutoff).days <= 45
                and row['property_type'] in ('detached', 'condo', 'townhouse')]
        sample = sorted(pool, key=lambda row: sha256(row['id'].encode()).digest())[:60]
        for row in sample:
            predicted = market.valuation(row)
            natural[predicted['tier']] += 1
            for tier in METHODS:
                comparable = predicted if predicted['tier'] == tier else market.valuation(row, first_tier=tier)
                if comparable['tier'] == tier:
                    errors[tier].append(abs(comparable['estimates']['base'] / row['price'] - 1) * 100)
    summary = {tier: {'evaluated': len(values), 'median_ape': round(median(values), 1),
                      'over_30': sum(x > 30 for x in values), 'largest': round(max(values), 1)}
               for tier, values in errors.items() if values}
    return {'natural': {str(key): value for key, value in natural.items()}, 'error': summary}


def report(output, results, historical, before, stamp):
    records = [row for row in results.values() if row.get('pilot')]
    after = sum(row['recommendation_available'] for row in records)
    lines = [f'# Flip Finder valuation pilot · {stamp.isoformat()}', '',
             f'Recommendations increased from **{before}/{len(records)}** to **{after}/{len(records)}**.',
             'Market-based estimates use closed-sale evidence with no renovation premium. Confidence describes evidence quality.',
             '', '| Property | Method | Confidence | Low / base / high | Offer |',
             '| --- | --- | --- | --- | --- |']
    def money(amount):
        return f'${amount:,}' if amount is not None else '—'
    for row in records:
        arv = row['arv']
        amounts = arv['estimates'] or {}
        method = arv['method'] or arv.get('limitation')
        offer = row['underwriting']['offer']
        if offer is None and amounts:
            method = f'{method}. No positive offer meets the profit target.'
        link = f"https://flips.roozbeh.realtor/homes/{row['_id']}"
        lines.append(f"| [{row.get('city') or row['_id'][:6]}]({link}) | {method} | {arv['quality'] or '—'} | "
                     f"{' / '.join(money(amounts.get(key)) for key in ('low', 'base', 'high'))} | {money(offer)} |")
    lines += ['', '## Chronological closed-sale holdout', '',
              'Each method was evaluated separately using only earlier sales. A method may return no estimate for a holdout.',
              'Sale prices are the observed outcomes. Coverage and error are reported separately.',
              '', '| Method | Natural selections | Tested estimates | Median APE | Errors above 30% | Largest error |',
              '| --- | ---: | ---: | ---: | ---: | ---: |']
    for tier, method in METHODS.items():
        row = historical['error'].get(tier, {})
        lines.append(f"| {method} | {historical['natural'].get(str(tier), 0)} | {row.get('evaluated', 0)} | "
                     f"{str(row['median_ape']) + '%' if row else '—'} | {row.get('over_30', 0)} | "
                     f"{str(row['largest']) + '%' if row else '—'} |")
    lines += ['', f"Holdouts without a natural estimate: {historical['natural'].get('None', 0)}.",
              'Historical illustration uses saved listing facts and public remark claims where available. '
              'It cannot establish renovation costs or quantify the effect of unobserved property features.',
              'The largest errors include a documented fixer and properties with unusual lots or large price differences. '
              'Condition-matched estimates can exceed an as-is transaction price.']
    (output / 'valuation-coverage-report.md').write_text('\n'.join(lines) + '\n')


def inventory_report(output, totals):
    file = output / 'valuation-coverage-report.md'
    pilot_report = file.read_text().split('\n## Active inventory', 1)[0].rstrip()
    count = totals['recommendations']
    total = totals['eligible']
    lines = ['', '## Active inventory', '',
             f'{count:,} recommendations across {total:,} eligible listings ({count / max(1, total):.1%}). '
             f'{totals["completed"]:,} completed valuation screens.',
             'Counts describe the eligible inventory checked by the worker. Live listing permissions and updates still apply.',
             '', '| V3 priority | Eligible | Recommendations |',
             '| --- | ---: | ---: |']
    for label, (eligible, offers) in totals['priority'].items():
        lines.append(f'| {label} | {eligible:,} | {offers:,} |')
    lines += ['', '| Valuation method | Recommendations |', '| --- | ---: |']
    lines += [f'| {label} | {count:,} |' for label, count in totals['methods'].items()]
    lines += ['', 'Remaining screens by reason.', '']
    lines += [f'- {label} · {count:,}' for label, count in totals['missing'].items()]
    file.write_text(pilot_report + '\n' + '\n'.join(lines) + '\n')


def inventory_totals(records):
    methods, missing = Counter(), Counter()
    priority = {}
    for row in records:
        bucket = priority.setdefault(row['priority_group'], [0, 0])
        bucket[0] += 1
        if row['recommendation_available']:
            methods[row['arv']['method']] += 1
            bucket[1] += 1
        else:
            reason = ('The target profit has no positive purchase price.' if row['arv'].get('estimates')
                      else row['arv'].get('limitation') or 'Valuation unavailable.')
            missing[reason] += 1
    return {'eligible': len(records), 'completed': len(records), 'recommendations': sum(methods.values()),
            'priority': priority, 'methods': dict(methods), 'missing': dict(missing)}


def main():
    os.umask(0o077)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, default=Path('output/investment-pilot/publication/live-policy.json'))
    parser.add_argument('--output', type=Path, default=Path('output/investment-pilot'))
    parser.add_argument('--inventory', action='store_true')
    parser.add_argument('--refresh-sales', action='store_true')
    parser.add_argument('--publish', action='store_true')
    args = parser.parse_args()
    stamp = datetime.now(timezone.utc)
    as_of = date.fromisoformat(os.environ.get('FLIP_VALUATION_DATE', stamp.astimezone(ZoneInfo('America/Los_Angeles')).date().isoformat()))
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    with (output / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with MongoClient(env_uri(Path('data_service/env')), serverSelectionTimeoutMS=15000) as atlas, \
             MongoClient(LOCAL_MONGO, serverSelectionTimeoutMS=8000) as local:
            db = local.flip_finder_investment
            collection = atlas.mls.mls_listings
            catalog = AtlasCatalog(collection, json.loads(args.policy.read_text()),
                                   args.policy.with_name('public-id-key').read_bytes().strip(), output)
            visual_rows = {(obs['source'], obs['listing']): obs['visuals'] for obs in
                           db.comp_observations.find({'visuals': {'$exists': True}},
                                                     {'source': 1, 'listing': 1, 'visuals': 1})
                           if obs.get('source') and obs.get('listing')}
            sales = sales_inventory(collection, output, as_of, args.refresh_sales, visual_rows)
            print(f'{len(sales):,} closed sales loaded.', flush=True)
            market = MarketSales(sales, as_of)
            version_id = f'{VERSION}:{as_of}'
            if not db.runs.find_one({'_id': f'market-stats:{version_id}'}):
                operations = [ReplaceOne({'_id': row['_id']}, row, upsert=True) for row in market.materialize()]
                for start in range(0, len(operations), 500):
                    db.market_statistics.bulk_write(operations[start:start + 500], ordered=False)
                db.runs.replace_one({'_id': f'market-stats:{version_id}'},
                                    {'_id': f'market-stats:{version_id}', 'groups': len(operations), 'created_at': stamp},
                                    upsert=True)
                print(f'{len(operations):,} market statistic groups persisted.', flush=True)
            pilot_ids = set(db.runs.find_one({'_id': 'pilot-panel'})['ids'])
            if args.inventory and not db.runs.find_one({'_id': 'valuation-pilot-validation',
                                                      'version': VERSION, 'as_of': as_of.isoformat(),
                                                      'eligible': len(pilot_ids)}):
                raise SystemExit('Validate the saved pilot on this valuation version before the inventory run.')
            stored = {row['_id']: row for row in db.analyses.find({})}
            ids = None if args.inventory else {(stored[key]['source'], stored[key]['listing']) for key in pilot_ids}
            rows = active_inventory(catalog, json.loads(Path('output/flip-scores/v3-active.json').read_text()), stamp, ids)
            prior_validation = db.runs.find_one({'_id': 'valuation-pilot-validation'})
            baseline = (prior_validation['previous'] if prior_validation else
                        sum(bool((stored[key].get('arv') or {}).get('estimates')) for key in pilot_ids))
            evidence = {(row['source'], row['listing']): row for row in local[DB_NAME].observations.find(
                {'role': 'active', 'status': 'complete'}, {'source': 1, 'listing': 1, 'gallery': 1, 'features': 1})}
            eligible_ids = {item['home']['id'] for item in rows}
            current = {key: row for key, row in stored.items() if key in eligible_ids}
            run = stamp.isoformat()
            print(f'Processing {len(rows):,} eligible listings in V3 priority order.', flush=True)
            # Saved valuations and analysis records make interrupted runs resumable.
            for index, item in enumerate(rows, 1):
                key = item['home']['id']
                old = stored.get(key)
                if (args.inventory and old and old.get('valuation_refresh') == VERSION
                        and old.get('valuation_refresh_date') == as_of.isoformat()
                        and old.get('price') == item['home']['price']
                        and old['subject'] == subject_fingerprint(item['doc'])
                        and old['gallery'] == gallery_fingerprint(item['doc'])
                        and old.get('room_gallery') == room_gallery_fingerprint(item['doc'], old['gallery'])):
                    fresh = old
                else:
                    doc = item['doc']
                    fresh = compute(item, old, market, stamp, evidence.get((doc['SOURCE_MLS'], doc['LISTING_ID'])))
                    fresh['pilot'] = key in pilot_ids
                    db.analyses.replace_one({'_id': key}, fresh, upsert=True)
                current[key] = fresh
                if args.inventory and (index == 1 or index % 125 == 0 or index == len(rows)):
                    published = sum(r.get('recommendation_available', False) for r in current.values())
                    print(f'{index:,}/{len(rows):,} checked · {published:,} recommendations · {item["group"]}', flush=True)
                    if args.publish:
                        write_preview(run, current.values(), output / 'preview.json')
            if not args.inventory:
                historical = holdout(sales, as_of)
                report(output, current, historical, baseline, as_of)
                db.runs.replace_one({'_id': 'valuation-pilot-validation'},
                                    {'_id': 'valuation-pilot-validation', 'version': VERSION, 'as_of': as_of.isoformat(),
                                     'holdout': {**historical, 'error': {str(k): v for k, v in historical['error'].items()}},
                                     'previous': baseline, 'eligible': len(rows), 'supported': sum(
                                         r['recommendation_available'] for r in current.values())}, upsert=True)
                if args.publish:
                    write_preview(run, current.values(), output / 'preview.json')
                else:
                    write_preview(run, current.values(), output / 'valuation-preview.json', publish=False)
            else:
                totals = inventory_totals(list(current.values()))
                db.runs.replace_one({'_id': 'valuation-inventory'},
                                    {'_id': 'valuation-inventory', 'version': VERSION, 'as_of': as_of.isoformat(),
                                     **totals}, upsert=True)
                inventory_report(output, totals)


if __name__ == '__main__':
    main()
