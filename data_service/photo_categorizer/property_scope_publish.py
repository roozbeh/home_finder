"""Price saved property scopes and refresh the private pilot projection without inference."""
from argparse import ArgumentParser
from pathlib import Path
import fcntl
import os

from pymongo import MongoClient

from investment_pilot import write_preview
from kitchen_backfill_v3 import LOCAL_MONGO, identity, now
from property_scope import (AREAS, STATUSES, VERSION, comp_alignment, financial_cases, make_plans,
                            scope_catalog, verify_claims)


def price_capture(capture, catalog):
    plans, recommended = make_plans(capture['findings'], capture['facts'], catalog)
    return {'_id': identity(capture['_id'], capture['created_at'].isoformat(), catalog['version']),
            'capture': capture['_id'], 'source': capture['source'], 'listing': capture['listing'],
            'capture_at': capture['created_at'], 'gallery': capture['gallery'], 'scope_version': VERSION,
            'catalog_version': catalog['version'], 'model_digest': capture['model_digest'],
            'recommended': recommended, 'plans': plans, 'created_at': now()}


def project_saved_scope(pricing, capture, saved):
    arv = saved['arv']
    pricing.update(arv_version=arv['version'], arv_as_of=arv['as_of'],
                   prior_budget=saved['budget']['base'], prior_financial=saved.get('results'))
    plans = []
    for plan in pricing['plans']:
        if plan.get('unavailable'):
            plans.append(plan)
            continue
        blocker = comp_alignment(capture['findings'], arv, plan)
        finance = financial_cases(plan, saved['assumptions'], arv, blocker)
        plan.update(arv_blocker=blocker, financial=finance)
        plans.append({**plan, 'financial': {
            key: {k: case[k] for k in ('inputs', 'result')} for key, case in finance.items()
        }})
    coverage = [{'label': AREAS[area][0], 'status': STATUSES[row['status']],
                 'note': row['note'], 'gap': ' '.join(row[key] for key in ('coverage_note','inspection_note') if row.get(key)),
                 'bath_rooms': [{'label': room['room_label'], 'note': room['note'], 'status': STATUSES[room['status']]}
                                for room in row.get('bath_rooms', ())]}
                for area,row in capture['findings'].items()]
    assessed = sum(row['status'] in ('keep','work') and not row.get('coverage_gap')
                   for row in capture['findings'].values())
    return {'version': VERSION, 'catalog': pricing['catalog_version'], 'gallery': saved['gallery'],
            'arv_version': arv['version'], 'arv_as_of': arv['as_of'], 'plans': plans,
            'recommended': pricing['recommended'], 'coverage': coverage,
            'resolved': assessed, 'total': len(coverage)}


def main():
    os.umask(0o077)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--output', default=Path('output/investment-pilot'), type=Path)
    args = parser.parse_args()
    with (args.output / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with MongoClient(LOCAL_MONGO, serverSelectionTimeoutMS=8000) as local:
            db = local.flip_finder_investment
            run = db.scope_runs.find_one({'version': VERSION}, sort=[('completed_at',-1)])
            catalog = scope_catalog()
            db.catalogs.replace_one({'_id': catalog['version']}, {'_id': catalog['version'], **catalog}, upsert=True)
            for key in [*run['ids'], *run['pair_ids']]:
                capture = db.property_scopes.find_one({'_id': key})
                capture = {**capture, 'findings': verify_claims(capture['findings'])}
                pricing = price_capture(capture, catalog)
                if capture['role'] == 'active':
                    saved = db.analyses.find_one({'_id': key})
                    if not saved or saved['gallery'] != capture['gallery']:
                        raise ValueError(f"Subject evidence changed for {key}")
                    projection = project_saved_scope(pricing, capture, saved)
                    audit = db.scope_gallery_audits.find_one({'_id': key, 'gallery': saved['gallery']})
                    if audit:
                        projection['gallery_audit'] = {field: audit[field] for field in
                                                       ('version', 'reviewed', 'corrected', 'summary')}
                    db.analyses.update_one({'_id': key}, {'$set': {'scope_reassessment': projection}})
                    print(key, projection['recommended'], projection['resolved'], '/', projection['total'],
                          [(p['id'],p.get('base'),p.get('arv_blocker')) for p in projection['plans']])
                db.scope_pricing.replace_one({'_id': pricing['_id']}, pricing, upsert=True)
            ids = db.runs.find_one({'_id': 'pilot-panel'})['ids']
            records = [db.analyses.find_one({'_id': key}) for key in ids]
            write_preview(now().isoformat(), records, args.output / 'preview.json')


if __name__ == '__main__':
    main()
