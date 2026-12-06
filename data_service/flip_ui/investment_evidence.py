"""Price selected visible work and estimate resale from qualified closed sales."""
from json import loads
from pathlib import Path
import re
from statistics import median

from buyer_analysis import matching_sales, match_projection
from renovation_costs import calculate_budget

ARV_VERSION = 'investment-comps-2'
CATALOG_PATH = Path(__file__).with_name('renovation_catalog.json')
SCOPE_PRICING_VERSION = 'visible-scope-pricing-2'
LIGHT_BATH_WORK = re.compile(r'\b(?:sealant|caulk(?:ing)?|grout clean(?:ing)?|clean(?:ing)? (?:the )?grout)\b', re.I)
BUNDLES = {
    'full_kitchen': {'paint_cabinets', 'replace_cabinets', 'replace_cabinet_hardware',
                     'replace_countertops', 'install_backsplash', 'replace_appliances'},
    'replace_cabinets': {'paint_cabinets', 'replace_cabinet_hardware'},
    'paint_cabinets': {'replace_cabinet_hardware'},
    'full_bath': {'cosmetic_bath', 'replace_vanity', 'replace_bath_fixtures'},
    'cosmetic_bath': {'replace_vanity', 'replace_bath_fixtures'},
    'replace_flooring': {'refinish_hardwood'},
}


def load_catalog():
    return loads(CATALOG_PATH.read_text())


def pricing_condition(task, evidence, kitchen):
    if evidence['requires_inspection'] or evidence.get('uncertainty') == 'high':
        return 'Scope requires verification'
    if task == 'refinish_hardwood':
        return 'Verify that the existing flooring can be refinished'
    if kitchen and kitchen.get('modernity') == 'contemporary' and task in (
        'full_kitchen', 'paint_cabinets', 'replace_cabinets', 'replace_countertops', 'replace_appliances',
    ):
        return 'Saved features show contemporary styling. Verify the need for this work'
    if kitchen and task == 'replace_appliances':
        return 'Appliance facade alone cannot establish age or condition'
    if task in {'full_kitchen', 'full_bath'} and not evidence.get('scope_verified'):
        return 'Verify full replacement scope in person'
    if (task == 'cosmetic_bath' and not evidence.get('scope_verified')
            and LIGHT_BATH_WORK.search(evidence.get('observation') or '')):
        return 'Limited cleaning or sealant work requires a smaller itemized allowance'
    return None


def price_scope(tasks, catalog, *, partial, common_area, kitchen=None):
    proposed = {item['task']: item for item in tasks if item['task'] in catalog['tasks']}
    eligible, unpriced = {}, []
    for task, evidence in proposed.items():
        reason = pricing_condition(task, evidence, kitchen)
        if common_area and catalog['tasks'][task][1] == 'exterior':
            reason = 'Verify HOA responsibility'
        if reason:
            unpriced.append(dict(task=catalog['tasks'][task][0], reason=reason,
                                 observation=evidence.get('observation')))
            continue
        eligible[task] = evidence
    included = eligible.keys() - set().union(*(BUNDLES.get(task, set()) for task in eligible))
    lines = []
    for task, evidence in eligible.items():
        label, room, unit, low, base, high = catalog['tasks'][task]
        if task not in included:
            continue
        reference = catalog.get('references', {}).get(task)
        lines.append({**evidence, 'id': task, 'task': label, 'room': room, 'unit': unit, 'quantity': 1,
                      'unit_low': low, 'base': base, 'unit_high': high,
                      'source': reference['name'] + ' · Provisional allowance' if reference else catalog['source'],
                      'reference': reference, 'geography': catalog['geography'],
                      'source_date': catalog['updated'], 'verified': catalog['verified'],
                      'quantity_basis': 'Catalog allowance. Verify measured scope.'})
    costs = calculate_budget(lines, {})
    totals = {key: int(costs[key]) if lines else None for key in ('low', 'high')}
    return {**totals, 'base': sum(item['base'] for item in lines) if lines else None,
            'partial': partial or bool(unpriced) or not lines, 'catalog_version': catalog['version'],
            'pricing_version': SCOPE_PRICING_VERSION, 'unpriced': unpriced,
            'items': [{**item, 'low': int(item['low']), 'high': int(item['high'])} for item in costs['items']]}


def estimate_resale(subject, candidates, as_of):
    ranked = matching_sales(subject, candidates, as_of)
    qualifying, seen = [], set()
    for match in ranked:
        comp = match[-1]
        if (as_of - match[1]).days > 365 or match[3] > 2 or not match[5]:
            continue
        if (subject.get('baths') is not None and comp.get('baths') is not None
                and abs(subject['baths'] - comp['baths']) > 1):
            continue
        if (subject.get('year') and comp.get('year') and abs(subject['year'] - comp['year']) > 40):
            continue
        key = comp.get('parcel_id') or comp.get('address_key')
        if not key or key in seen or key == subject.get('address_key'):
            continue
        seen.add(key)
        qualifying.append({**comp, **match_projection(match)})
        if len(qualifying) == 5:
            break
    values = sorted(comp['price'] / comp['sqft'] * subject['sqft'] for comp in qualifying)
    estimates = None
    spread = (values[-1] - values[0]) / median(values) if len(values) >= 3 else None
    if spread is not None and spread <= .40:
        estimates = dict(low=round(values[0] / 1000) * 1000,
                         base=round(median(values) / 1000) * 1000,
                         high=round(values[-1] / 1000) * 1000)
    limitation = None
    if spread is None:
        limitation = 'Too few finish-matched sales to establish a default ARV.'
    elif spread > .40:
        limitation = 'Comparable values vary widely. Enter a reviewed ARV to calculate a scenario.'
    elif spread >= .25:
        limitation = 'Comparable values have a wide range. Review local condition and the conservative scenario.'
    return {'version': ARV_VERSION, 'as_of': as_of.isoformat(), 'comps': qualifying,
            'matching_count': len(ranked), 'estimates': estimates, 'spread': spread, 'limitation': limitation,
            'confidence': 'preliminary' if estimates else 'insufficient evidence for a default'}
