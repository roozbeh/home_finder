"""Select closed sales for a condition-specific valuation of a saved pilot scope."""
from dataclasses import dataclass
from datetime import date
from math import log
import re
from statistics import median

from buyer_analysis import distance_miles

VERSION = 'investment-comps-5'
STRONG = 'Strong comparable evidence'
LIMITED = 'Limited comparable evidence'
INSUFFICIENT = 'Insufficient comparable evidence'

AREA_RE = {
    'kitchen': r'kitchen',
    'bath': r'bath(?:room)?s?',
    'living': r'(?:interiors?|living (?:room|area)s?|flooring|floors)',
}
UPDATE = r'(?:updated|remodeled|renovated|upgraded|redone|newly (?:installed|refinished))'
BROAD = re.compile(r'\b(?:fully|completely|extensively|recently|beautifully) (?:remodeled|renovated) '
                   r'(?:home|house|condo(?:minium)?|residence|property|interior)\b|'
                   r'\b(?:home|house|condo(?:minium)?|residence|property|interior) (?:was |has been |is )?'
                   r'(?:fully |completely |extensively )?(?:remodeled|renovated)\b|'
                   r'\b(?:updated|remodeled|renovated) throughout\b|\b(?:whole.home|full.interior) (?:remodel|renovation)\b', re.I)
DATED = re.compile(r'\b(?:fixer(?: upper)?|needs (?:work|updating|renovation|tlc)|original (?:condition|kitchen|bathrooms?))\b', re.I)
UNSAFE = re.compile(r'\b(?:concept|rendering|digitally altered|virtually staged|proposed|plans (?:for|to)|potential)\b', re.I)


@dataclass(frozen=True)
class Tier:
    label: str
    miles: float
    days: int
    size: float
    years: int


TIERS = (
    Tier('Close and recent', 1, 365, .20, 30),
    Tier('Nearby sales', 2, 365, .25, 40),
    Tier('Longer sale history', 2, 540, .25, 40),
    Tier('Expanded local search', 3, 730, .33, 55),
)


def remarks_evidence(text):
    """Capture explicit area-level claims. Missing remarks remain unknown."""
    if not isinstance(text, str):
        text = ''
    areas = set()
    broad = False
    dated = False
    for clause in re.split(r'[.!?;\n]', text):
        if UNSAFE.search(clause) or re.search(r'\b(?:not|never|could|would|needs?|ready to)\b', clause, re.I):
            dated |= bool(DATED.search(clause))
            continue
        dated |= bool(DATED.search(clause))
        broad |= bool(BROAD.search(clause))
        for key, noun in AREA_RE.items():
            explicit = rf'\b(?:{UPDATE} (?:the )?{noun}|{noun} (?:has been |was |is )?{UPDATE})\b'
            if re.search(explicit, clause, re.I):
                areas.add(key)
        if re.search(r'\b(?:new|refinished|replaced) (?:hardwood |engineered |vinyl |tile )?(?:floors?|flooring)\b',
                     clause, re.I):
            areas.add('living')
        if re.search(rf'\b{UPDATE} kitchen (?:and|&) (?:\d+ )?bath(?:room)?s?\b', clause, re.I):
            areas.update(('kitchen', 'bath'))
        if re.search(r'\b(?:new|replaced|refinished) (?:kitchen )?cabinets and (?:new )?countertops\b',
                     clause, re.I):
            areas.add('kitchen')
    return {'areas': sorted(areas), 'broad': broad, 'dated': dated}


def finish_rating(remarks, visuals, pair=False):
    """Grade the visible condition. A flip pair and a kitchen each cover limited evidence."""
    reported = set(remarks['areas'])
    # An uncategorized angle can be a room-identification error. Require
    # independent room support before it adds or contradicts finish evidence.
    grounded = {area: row for area, row in visuals.items() if row.get('reviewed') or area in reported
                or row.get('source', '').startswith('V3 ')
                or any(photo.get('category') == area for photo in row.get('photos', ()))}
    updated = {area for area, row in grounded.items() if row['condition'] == 'updated'}
    dated = {area for area, row in grounded.items() if row['condition'] == 'dated'}
    if (dated and (updated or reported or remarks['broad'])) or (remarks['dated'] and updated):
        return 'mixed', 'Condition evidence differs across areas or sources'
    if len(updated) >= 2:
        return 'visual', 'Updated appearance in ' + ' and '.join(sorted(updated))
    if len(updated | reported) >= 2 or (remarks['broad'] and updated):
        return 'corroborated' if updated else 'reported', (
            'Photos and MLS describe updated areas' if updated else 'MLS describes updates across multiple areas')
    if remarks['broad'] and not remarks['dated']:
        return 'reported', 'MLS describes a whole-home or interior renovation'
    if remarks['dated'] or dated:
        return 'dated', 'Dated condition reported or visible in at least one area'
    if updated or reported:
        basis = 'One area appears updated' if updated else 'MLS reports updates to one area'
        return 'single', basis + (' · linked resale' if pair else '')
    return 'unknown', 'Renovation evidence unavailable' + (' · linked resale' if pair else '')


def number_gap(subject, comp, key):
    a, b = subject.get(key), comp.get(key)
    return abs(a - b) if a is not None and b is not None else None


def context(subject, comp, as_of):
    d = distance_miles(subject, comp)
    return {
        'distance': d, 'days': (as_of - date.fromisoformat(comp['sale_date'])).days if comp.get('sale_date') else None,
        'size': abs(comp['sqft'] / subject['sqft'] - 1) if subject.get('sqft') and comp.get('sqft') else None,
        'beds': number_gap(subject, comp, 'beds'), 'baths': number_gap(subject, comp, 'baths'),
        'year': number_gap(subject, comp, 'year'), 'stories': number_gap(subject, comp, 'stories'),
        'subdivision': bool(subject.get('subdivision') and subject['subdivision'] == comp.get('subdivision')),
        'zip_match': bool(subject.get('zip') and subject['zip'] == comp.get('zip')),
        'lot_ratio': comp['lot'] / subject['lot'] if subject.get('lot') and comp.get('lot') else None,
    }


def eligible(subject, comp, info, tier):
    distance, days, size = (info[key] for key in ('distance', 'days', 'size'))
    if not subject.get('property_type') or comp['property_type'] != subject['property_type']:
        return False
    if distance is None or days is None or size is None or not comp.get('price'):
        return False
    if not (0 <= days <= tier.days and distance <= tier.miles and size <= tier.size):
        return False
    if subject['city'] != comp['city'] and not (info['subdivision'] or (info['zip_match'] and distance <= .75)):
        return False
    if any(info[key] is not None and info[key] > limit
           for key, limit in (('beds', 1), ('baths', 1), ('year', tier.years), ('stories', 1))):
        return False
    if subject['property_type'] == 'detached' and subject.get('lot', 0) and subject['lot'] < 2500:
        return info['lot_ratio'] is not None and .45 <= info['lot_ratio'] <= 2.2
    return True


def rank_similarity(info, detached):
    lot_penalty = min(.7, abs(log(info['lot_ratio'])) * .35) if info['lot_ratio'] else .18
    return (info['distance'] * .27 + info['days'] / 1600 + info['size'] * 2
            + (info['beds'] if info['beds'] is not None else .8) * .12
            + (info['baths'] if info['baths'] is not None else .8) * .17
            + (info['year'] if info['year'] is not None else 35) / 180
            + (info['stories'] if info['stories'] is not None else .5) * .09
            + (lot_penalty if detached else 0)
            - (.22 if info['subdivision'] else .10 if info['zip_match'] else 0))


def ranked_sales(subject, candidates, as_of):
    ranked = []
    for comp in candidates:
        if (comp['id'] == subject['id'] or (comp.get('parcel_id') and comp['parcel_id'] == subject.get('parcel_id'))
                or (comp.get('address_key') and comp['address_key'] == subject.get('address_key'))
                or not (comp.get('parcel_id') or comp.get('address_key'))):
            continue
        info = context(subject, comp, as_of)
        tier = next((index for index, scope in enumerate(TIERS) if eligible(subject, comp, info, scope)), None)
        if tier is None:
            continue
        condition, basis = finish_rating(comp['remarks'], comp.get('visuals', {}), bool(comp.get('flip_pair')))
        score = rank_similarity(info, subject['property_type'] == 'detached')
        ranked.append({**comp, **info, 'condition': condition, 'finish_basis': basis, 'tier': tier, 'similarity': score})
    return sorted(ranked, key=lambda row: (row['similarity'], row['id']))


def distinct_sales(rows, limit=6):
    selected, parcels, addresses = [], set(), set()
    for row in rows:
        parcel, address = row.get('parcel_id'), row.get('address_key')
        if (parcel and parcel in parcels) or (address and address in addresses):
            continue
        if parcel:
            parcels.add(parcel)
        if address:
            addresses.add(address)
        selected.append(row)
        if len(selected) >= limit:
            break
    return selected


def selection_reason(row):
    details = [TIERS[row['tier']].label, 'Same property subtype', f"{row['size']:.0%} size difference"]
    if row['subdivision']:
        details.append('Same subdivision')
    elif row['zip_match']:
        details.append('Same ZIP')
    if row['property_type'] == 'detached' and row['lot_ratio']:
        details.append(f"Lot {row['lot_ratio']:.1f}× subject")
    return ' · '.join(details)


def area_adjusted(subject, row):
    return row['price'] * subject['sqft'] / row['sqft']


def rounded_range(low, base, high):
    return {key: round(value / 5000) * 5000 for key, value in
            zip(('low', 'base', 'high'), (low, base, high))}


def market_checked_range(subject, finish, ranked):
    """Two finish anchors can support a band if nearby independent sales corroborate it."""
    if len(finish) != 2 or any(row['tier'] > 2 for row in finish):
        return None
    if not any(row['condition'] in ('visual', 'corroborated') or len(row['remarks']['areas']) >= 2
               for row in finish):
        return None
    anchors = [area_adjusted(subject, row) for row in finish]
    base = median(anchors)
    if (max(anchors) - min(anchors)) / base > .18:
        return None
    checks = [row for row in ranked if row['condition'] in ('unknown', 'single', 'mixed')
              and row['tier'] <= 1 and row['distance'] <= 1.5]
    checked = distinct_sales([*finish, *checks], 4)
    if len(checked) < 4:
        return None
    local = [area_adjusted(subject, row) for row in checked[2:]]
    if any(abs(value / base - 1) > .15 for value in local):
        return None
    low, high = min(anchors + local), max(anchors + local)
    return (rounded_range(low, base, high), (high - low) / base,
            [*finish, *({**row, 'market_check': True} for row in checked[2:])])


def estimate(subject, ranked, as_of, *, as_is=False):
    grades = ('dated',) if as_is else ('visual', 'corroborated', 'reported')
    qualifying = [row for row in ranked if row['condition'] in grades]
    selected, estimates, spread, basis = [], None, None, None
    for tier in range(len(TIERS)):
        selected = distinct_sales([row for row in qualifying if row['tier'] <= tier])
        if len(selected) < 3:
            continue
        prices = sorted(area_adjusted(subject, row) for row in selected)
        spread = (prices[-1] - prices[0]) / median(prices)
        if spread <= .40:
            estimates = rounded_range(prices[0], median(prices), prices[-1])
            basis = 'Condition-matched sales'
            break
        # Adding farther sales can change the leading matches without removing price outliers by hand.
    if not as_is and not estimates and (checked := market_checked_range(subject, selected, ranked)):
        estimates, spread, selected = checked
        basis = 'Two finish-matched sales with two nearby market checks'
    strong = (estimates and len(selected) >= 4 and max(row['tier'] for row in selected) <= 1
              and spread <= .25 and sum(row['condition'] in ('visual', 'corroborated') for row in selected) >= 2
              and not any(row.get('market_check') for row in selected)
              and (subject['property_type'] != 'detached'
                   or all(.55 <= (row['lot_ratio'] or 0) <= 1.8 for row in selected)))
    limitation, missing_reason = None, None
    if not estimates:
        if spread is not None:
            missing_reason = 'dispersion'
            limitation = 'Selected sales vary too widely to support a default.'
        elif len(distinct_sales(ranked, 3)) < 3:
            missing_reason = 'structural_match'
            limitation = ('Too few comparable sales match the home and its small lot.'
                          if subject['property_type'] == 'detached' and 0 < (subject.get('lot') or 0) < 2500
                          else 'Too few similar homes sold within the search limits.')
        else:
            missing_reason = 'condition'
            limitation = 'Too few similar sales have documented comparable condition.'
    elif spread >= .25:
        limitation = 'The selected sales support a wide range. Review condition and the conservative estimate.'
    return {'version': VERSION, 'as_of': as_of.isoformat(),
            'comps': [{**row, 'reason': selection_reason(row)} for row in selected], 'estimates': estimates,
            'spread': spread, 'limitation': limitation, 'missing_reason': missing_reason, 'basis': basis,
            'quality': STRONG if strong else LIMITED if estimates else INSUFFICIENT}


def old_exclusions(subject, candidates, as_of):
    """First failed legacy rule per sale within the audit fetch box."""
    counts = dict.fromkeys(('city', 'distance', 'sale_date', 'subtype', 'living_area', 'beds_baths',
                            'property_age', 'renovation_evidence', 'sale_fields_or_identity', 'eligible'), 0)
    unknown = dated = 0
    for row in candidates:
        info = context(subject, row, as_of)
        if row['raw_city'] != subject['raw_city']:
            reason = 'city'
        elif info['distance'] is None or info['distance'] > 2:
            reason = 'distance'
        elif not row['legacy_date_window']:
            reason = 'sale_date'
        elif not subject.get('property_type') or row['property_type'] != subject['property_type']:
            reason = 'subtype'
        elif not row.get('legacy_sqft') or abs(row['legacy_sqft'] / (subject.get('sqft') or 1) - 1) > .25:
            reason = 'living_area'
        elif (info['beds'] or 0) > 1 or (info['baths'] or 0) > 1:
            reason = 'beds_baths'
        elif (info['year'] or 0) > 40:
            reason = 'property_age'
        elif (not row['legacy_fields'] or row['id'] == subject['id']
              or (row.get('parcel_id') and row['parcel_id'] == subject.get('parcel_id'))
              or (row.get('address_key') and row['address_key'] == subject.get('address_key'))):
            reason = 'sale_fields_or_identity'
        elif not row['legacy_finish']:
            reason = 'renovation_evidence'
            dated += int(row['remarks']['dated'])
            unknown += int(not row['remarks']['dated'] and not row['remarks']['areas'] and not row['remarks']['broad'])
        else:
            reason = 'eligible'
        counts[reason] += 1
    return {'counts': counts, 'unknown_finish': unknown, 'explicit_dated': dated}
