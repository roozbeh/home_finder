"""Public calculator inputs and private, loopback pilot display projection."""
from decimal import ROUND_FLOOR
from functools import lru_cache
from hashlib import sha256
import json

from buyer_analysis import decimal, purchase_scenario
from buyer_v3 import listing_entry

VERSION = 'investment-ledger-1'
SNAPSHOT_VERSION = 1
KITCHEN_FIELDS = {
    'cabinet_door_style': 'Cabinet door style', 'cabinet_finish': 'Cabinet finish',
    'cabinet_color': 'Cabinet color', 'countertop_appearance': 'Countertop appearance',
    'appliance_facade': 'Appliance facade', 'backsplash': 'Backsplash',
    'flooring_appearance': 'Flooring appearance',
}
INPUTS = {
    'purchase': ('Purchase price ($)', 1, 100_000_000, 1),
    'resale': ('Estimated resale / ARV ($)', 1, 100_000_000, 1),
    'renovation': ('Renovation budget ($)', 0, 20_000_000, 1),
    'months': ('Holding period (months)', 1, 60, 1),
    'target': ('Desired profit ($)', 0, 20_000_000, 1),
    'loan_percent': ('Purchase price financed (%)', 0, 100, .01),
    'interest_percent': ('Annual loan interest (%)', 0, 50, .01),
    'points_percent': ('Loan points (% of loan)', 0, 20, .01),
    'purchase_percent': ('Purchase closing costs (%)', 0, 20, .01),
    'sale_percent': ('Sale closing costs (%)', 0, 25, .01),
    'tax_percent': ('Annual property tax (%)', 0, 10, .01),
    'contingency_percent': ('Renovation contingency (%)', 0, 100, .01),
    'hoa_monthly': ('Monthly HOA ($)', 0, 20_000, .01),
    'insurance_monthly': ('Monthly insurance ($)', 0, 20_000, .01),
    'utilities_monthly': ('Monthly utilities and other hold costs ($)', 0, 20_000, .01),
}
DEFAULTS = dict(months=10, target=50_000, loan_percent=80, interest_percent=10, points_percent=0,
                purchase_percent=1, sale_percent=6.5, tax_percent=1.1, contingency_percent=10,
                insurance_monthly=250, utilities_monthly=350)
ALLOWANCE_OPTIONS = (0, 25_000, 50_000, 100_000)
REFERENCE_CASES = ('Conservative', 'Base', 'Optimistic')


def calculate(inputs):
    if not isinstance(inputs, dict):
        raise ValueError('Enter scenario inputs.')
    numbers = {}
    for key, (label, low, high, step) in INPUTS.items():
        value = inputs.get(key)
        if key == 'hoa_monthly' and value in (None, ''):
            continue
        if isinstance(value, str) and len(value) > 20:
            raise ValueError('Enter a valid ' + label.lower())
        number = decimal(value)
        if not low <= number <= high or number % decimal(step):
            raise ValueError('Enter a valid ' + label.lower())
        numbers[key] = number
    n = numbers
    months = n['months']
    raw_allowance = inputs.get('additional_renovation', 0)
    if isinstance(raw_allowance, str) and len(raw_allowance) > 20:
        raise ValueError('Enter a whole-dollar additional renovation allowance.')
    allowance = decimal(raw_allowance)
    if not 0 <= allowance <= 20_000_000 or allowance % 1:
        raise ValueError('Enter a whole-dollar additional renovation allowance.')
    extras = {
        'Contingency': (n['renovation'] + allowance) * n['contingency_percent'] / 100,
        'Insurance': months * n['insurance_monthly'], 'Utilities': months * n['utilities_monthly'],
        'HOA': months * n['hoa_monthly'] if 'hoa_monthly' in n else None,
        'Renovation financing': 0, 'Staging': 0, 'Marketing': 'resale_bundle',
        'Photography': 'resale_bundle', 'Notary': 'purchase_bundle',
        'Title and escrow': 'purchase_bundle', 'Transfer costs': 'resale_bundle',
        'Attorney': 0,
    }
    assumptions = dict(months=months, annual_interest=n['interest_percent'] / 100,
                       loan_fraction=n['loan_percent'] / 100, loan_points=n['points_percent'] / 100,
                       annual_tax=n['tax_percent'] / 100, purchase_fee=n['purchase_percent'] / 100,
                       sale_fee=n['sale_percent'] / 100, extras=extras)
    if 'additional_renovation' in inputs:
        assumptions['additional_renovation'] = allowance
    return purchase_scenario(n['purchase'], n['resale'], n['renovation'], n['renovation'], n['target'],
                             assumptions, ceiling_rounding=ROUND_FLOOR)


def reference_calculations(inputs, bands, allowance_only=False):
    if (not isinstance(inputs, dict) or not isinstance(bands, dict) or set(bands) != set(REFERENCE_CASES)
            or type(allowance_only) is not bool):
        raise ValueError('Reference scenarios are unavailable.')
    results = {}
    for name in REFERENCE_CASES:
        band = bands[name]
        if not isinstance(band, dict) or type(band.get('resale')) is not int or band['resale'] <= 0:
            raise ValueError('A supported reference resale range is required.')
        renovation = band.get('renovation')
        if renovation is None and not allowance_only:
            results[name] = None
            continue
        results[name] = calculate({**inputs, 'resale': band['resale'],
                                   'renovation': 0 if renovation is None else renovation})
    return results


def reference_bands(arv, scope):
    if not isinstance(arv, dict) or any(type(arv.get(band)) is not int or arv[band] <= 0
                                       for band in ('low', 'base', 'high')):
        return {}
    return {
        plan['id']: {name: {'resale': arv[sale], 'renovation': plan[cost]}
                     for name, sale, cost in zip(REFERENCE_CASES, ('low', 'base', 'high'), ('high', 'base', 'low'))}
        for plan in scope['plans'] if not plan.get('unavailable')
    }


def score_card(snapshot, source, listing, grants, gallery):
    if not snapshot:
        return {}
    row = listing_entry(snapshot, source, listing)
    count, rank = snapshot['population'], row.get('rank')
    card = {}
    if {'flip_potential', 'facts'} <= grants and type(rank) is int and 1 <= rank <= count:
        percentile = 100 * (count - rank) / (count - 1) if count > 1 else 100
        card.update(percentile=round(percentile), rank=rank, population=count,
                    band=next((f'Top {band}%' for band in (5, 10, 25)
                               if rank <= 1 + (count - 1) * band // 100), None))
    if gallery and {'kitchen_type', 'media'} <= grants and gallery == row.get('gallery'):
        if row.get('modernity') in {'dated', 'mixed', 'contemporary'}:
            card['kitchen'] = row['modernity'].title()
    return card


def published_investment(home):
    """Reuse the current publisher's approved scope and comparable projections."""
    scopes, sales = home.get('scopes'), home.get('sales')
    if not scopes or not sales or len(sales) < 3 or not home.get('resale'):
        return {}
    budget = next((item for item in scopes['budgets'] if item['choices'] == scopes['default']), None)
    if not budget or budget['low'] is None:
        return {}
    inputs = {**DEFAULTS, 'purchase': home['price'], 'resale': home['resale'], 'hoa_monthly': None,
              'renovation': round((budget['low'] + budget['high']) / 2)}
    lines = [{'task': line['task'], 'low': line['low'], 'high': line['high'],
              'base': round((line['low'] + line['high']) / 2), 'unit': line['unit'],
              'source': line['source'], 'priced_total': True}
             for room in budget['rooms'] for line in room['items']]
    try:
        result = calculate(inputs)
    except (ValueError, ArithmeticError):
        return {}
    return dict(inputs=inputs, result=result, comps_count=len(sales), comp_rows=sales,
                budget=dict(items=lines, partial=scopes['partial']), hoa_basis='HOA costs require verification')


def read_pilot_snapshot(path, *, limit=512_000):
    try:
        state = path.stat()
        if state.st_size <= limit:
            return _read_pilot_snapshot(path, state.st_ino, state.st_mtime_ns, state.st_size)
    except OSError:
        pass
    return None


@lru_cache(maxsize=2)
def _read_pilot_snapshot(path, inode, modified, size):
    try:
        snapshot = json.loads(path.read_text())
        if snapshot['version'] == SNAPSHOT_VERSION and isinstance(snapshot['listings'], dict):
            return snapshot
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def read_operator_snapshot(path):
    if path is not None:
        snapshot = read_pilot_snapshot(path, limit=32_000_000)
        if snapshot and snapshot.get('publication') == 'flip-finder-investment':
            return snapshot
    return None


def investment_projection(snapshot, home, gallery, subject, room_gallery=None):
    if not snapshot:
        return {}
    row = snapshot['listings'].get(home['id'])
    if not isinstance(row, dict) or row.get('gallery') != gallery or row.get('subject') != subject:
        return {}
    if row.get('financial_version') != VERSION:
        return {}
    if row.get('room_gallery') and row['room_gallery'] != room_gallery:
        return {}
    if not isinstance(row.get('inputs'), dict):
        return {}
    inputs = {**row['inputs'], 'purchase': home['price']}
    try:
        result = calculate(inputs)
    except (ValueError, ArithmeticError):
        result = None
    return {**row, 'inputs': inputs, 'result': result}


def subject_fingerprint(doc):
    fields = ('LATITUDE', 'LONGITUDE', 'CITY', 'SQFT', 'BEDROOMS_TOTAL', 'BATHROOMS_FULL',
              'BATHS_DISPLAY', 'YEAR_BUILT', 'BUILDING_TYPE', 'PROPERTY_TYPE',
              'PROPERTY_SUBTYPE', 'PROPERTY_SUB_TYPE')
    detail_fields = (*fields, 'BATHROOMS_HALF', 'PROPERTY_TYPE_DISPLAY', 'HOA', 'HOA_FEE', 'FREQ')
    details = doc.get('details') or {}
    values = [*[doc.get(key) for key in fields], *[details.get(key) for key in detail_fields]]
    return sha256(json.dumps(values, default=str, separators=(',', ':')).encode()).hexdigest()


def room_gallery_fingerprint(doc, gallery):
    labels = sorted({(row['photo_id'], row['category']) for row in doc.get('gallery_photo_labels') or ()
                     if isinstance(row, dict) and isinstance(row.get('photo_id'), str)
                     and isinstance(row.get('category'), str)})
    return sha256(json.dumps([gallery, labels], separators=(',', ':')).encode()).hexdigest()


UNDERWRITING_MINIMUM = 100_000
UNDERWRITING_TARGET = 50_000
OFFER_INCREMENT = 1_000
LEDGER_LABELS = {
    'Asking price': 'Property purchase price',
    'Purchase closing bundle': 'Purchase closing costs',
    'Selected renovation work': 'Renovation budget',
    'Contingency': 'Renovation contingency',
    'Acquisition loan interest': 'Cost of money',
    'Property tax': 'Property taxes',
    'Insurance': 'Insurance',
    'HOA': 'HOA fees',
    'Utilities': 'Utilities and other holding costs',
    'Resale closing bundle': 'Sale closing costs',
    'Whole-dollar rounding': 'Rounding',
}


def underwriting_budget(priced_scope, minimum=UNDERWRITING_MINIMUM):
    return max(minimum, priced_scope or 0)


def recommendation_calculation(inputs, asking, priced_scope=None, basis='asking'):
    """Present the shared ledger using one purchase basis at a time."""
    if not isinstance(inputs, dict) or basis not in ('asking', 'recommended', 'entered'):
        raise ValueError('Enter valid recommendation assumptions.')
    if priced_scope is not None and (type(priced_scope) is not int or not 0 <= priced_scope <= INPUTS['renovation'][2]):
        raise ValueError('Enter a valid priced renovation subtotal.')
    raw_total = inputs.get('renovation')
    if isinstance(raw_total, str) and len(raw_total) > 20:
        raise ValueError('Enter a valid total renovation budget.')
    total = decimal(raw_total)
    if not 0 <= total <= INPUTS['renovation'][2] or total % 1:
        raise ValueError('Enter a valid total renovation budget.')
    priced_in_scenario = min(total, priced_scope or 0)
    allowance = total - priced_in_scenario
    scenario = {**inputs, 'renovation': priced_in_scenario, 'additional_renovation': allowance}
    at_asking = calculate({**scenario, 'purchase': asking})
    exact = at_asking['target_offer']
    offer = (exact // OFFER_INCREMENT * OFFER_INCREMENT or exact) if exact > 0 else None
    if basis == 'asking':
        ledger = at_asking
    elif basis == 'recommended':
        ledger = calculate({**scenario, 'purchase': offer}) if offer else None
    else:
        ledger = calculate(scenario)
    costs = []
    amounts = {row['label']: row['amount'] for row in (ledger or {}).get('ledger', ())}
    for key, label in LEDGER_LABELS.items():
        if key not in amounts or (key == 'HOA' and amounts[key] == 0):
            continue
        if key == 'Selected renovation work':
            costs.append({'label': label, 'amount': int(total), 'renovation': True})
        else:
            costs.append({'label': label, 'amount': amounts[key]})
    return {
        'offer': offer, 'exact_offer': exact if exact > 0 else None,
        'gap': offer - at_asking['asking'] if offer is not None else None,
        'break_even': at_asking['break_even'] if at_asking['break_even'] > 0 else None,
        'asking': at_asking['asking'], 'result': at_asking['result'], 'roi': at_asking['roi'],
        'target': at_asking['target'], 'resale': at_asking['resale'], 'basis': basis,
        'ledger_price': ledger['asking'] if ledger else None, 'costs': costs,
        'total_cost': ledger['total_cost'] if ledger else None, 'ledger_profit': ledger['result'] if ledger else None,
        'allowance': int(allowance), 'priced_scope': priced_scope, 'renovation': int(total),
    }


def recommendation_projection(investment, asking, *, minimum=UNDERWRITING_MINIMUM,
                              target=UNDERWRITING_TARGET):
    """Apply underwriting defaults to approved saved estimates at display time."""
    inputs = {**DEFAULTS, 'hoa_monthly': None, **(investment.get('inputs') or {}),
              'purchase': asking, 'target': target}
    scope = investment.get('scope') or {}
    plans = {plan['id']: plan for plan in scope.get('plans', ()) if not plan.get('unavailable')}
    if not plans:
        base = inputs.get('renovation')
        plans = {'saved': {'label': 'Saved renovation scope', 'low': base, 'base': base, 'high': base}}
    preferred = 'standard' if 'standard' in plans else scope.get('recommended')
    default_plan = preferred if preferred in plans else next(iter(plans))
    arv = investment.get('arv_range') or {}
    reference = arv.get('base') or inputs.get('resale')
    settings = {}
    for key, plan in plans.items():
        settings[key] = {
            'label': plan['label'],
            'cases': {name: {'resale': arv.get(sale, reference), 'priced_scope': plan.get(cost),
                             'renovation': underwriting_budget(plan.get(cost), minimum)}
                      for name, sale, cost in zip(REFERENCE_CASES, ('low', 'base', 'high'), ('high', 'base', 'low'))},
        }
    base = settings[default_plan]['cases']['Base']
    inputs.update(resale=base['resale'], renovation=base['renovation'])
    result = None
    if inputs['resale']:
        try:
            result = recommendation_calculation(inputs, asking, base['priced_scope'])
        except (ValueError, ArithmeticError):
            pass
    return {'inputs': inputs, 'result': result, 'plan': default_plan, 'settings': settings,
            'minimum': minimum, 'allowances': ALLOWANCE_OPTIONS,
            'quality': investment.get('arv_quality'), 'range': arv,
            'valuation_method': investment.get('valuation_method'),
            'market_based': investment.get('valuation_kind') == 'market',
            'scenarios': REFERENCE_CASES if arv else (),
            'preliminary': bool(scope or not investment or investment.get('budget', {}).get('partial')
                                or investment.get('arv_quality') != 'Strong comparable evidence')}
