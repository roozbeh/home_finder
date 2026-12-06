"""Offline valuation from condition matches, structurally similar sales, or market statistics."""
from collections import defaultdict
from datetime import date
from math import floor, isfinite, log, radians, cos, exp
from statistics import median

from arv_comparables import (STRONG, context, distinct_sales, estimate, rank_similarity,
                             ranked_sales, selection_reason)

VERSION = 'investment-market-3'
METHODS = {
    1: 'Renovated comparable sales',
    2: 'General comparable sales',
    3: 'Expanded comparable sales',
    4: 'ZIP code market valuation',
    5: 'City market valuation',
    6: 'Regional structured valuation',
}
GRID = .04
WINDOWS = (365, 730)
EXPANDED = ((4, 540, .36, 2, 55, 4), (6, 730, .45, 2, 70, 5), (8, 900, .50, 2, 80, 6))


def percentile(values, fraction):
    ordered = sorted(values)
    index = fraction * (len(ordered) - 1)
    start = int(index)
    return ordered[start] + (ordered[min(start + 1, len(ordered) - 1)] - ordered[start]) * (index - start)


def distribution(rows, key):
    values = [row[key] for row in rows if row.get(key) is not None]
    if values:
        return {label: round(percentile(values, q), 2) for label, q in (('p10', .1), ('median', .5), ('p90', .9))}
    return None


def sale_valid(row):
    area, price = row.get('sqft'), row.get('price')
    return (row.get('property_type') and not row.get('restricted') and type(area) in (int, float) and 200 <= area <= 30_000
            and type(price) is int and 25_000 <= price <= 100_000_000
            and 35 <= price / area <= 10_000 and row.get('sale_date'))


def same_property(subject, row):
    if row['id'] == subject['id']:
        return True
    return any(subject.get(key) and subject[key] == row.get(key) for key in ('parcel_id', 'address_key'))


def size_band(area):
    return floor(log(area / 1000, 1.25))


def range_for(low, base, high, padding):
    return {'low': max(5_000, floor(min(low, base * (1 - padding)) / 5_000) * 5_000),
            'base': round(base / 5_000) * 5_000,
            'high': max(round(high / 5_000) * 5_000, round(base * (1 + padding) / 5_000) * 5_000)}


def result(tier, as_of, values, confidence, *, evidence=(), statistics=None, limitation=None):
    return {'version': VERSION, 'as_of': as_of.isoformat(), 'tier': tier,
            'method': METHODS.get(tier), 'kind': 'after_repair' if tier == 1 else 'market',
            'quality': confidence, 'estimates': values, 'comps': list(evidence),
            'sample_size': statistics['count'] if statistics else len(evidence), 'statistics': statistics,
            'limitation': limitation, 'basis': METHODS.get(tier),
            'missing_reason': None if values else 'insufficient_market_evidence'}


def preferred(valuation):
    evidence = valuation.get('comps', ())
    return {**valuation, 'tier': 1, 'kind': 'after_repair', 'method': METHODS[1],
            'quality': 'High' if valuation['quality'] in (STRONG, 'High') else 'Medium',
            'sample_size': len(evidence)}


def cell(lat, lon):
    return floor(lat / GRID), floor(lon / GRID)


def weighted_middle(observations):
    total = sum(weight for _, weight in observations)
    weight_so_far = 0
    for value, weight in sorted(observations):
        weight_so_far += weight
        if weight_so_far >= total / 2:
            return value
    raise ValueError('Expected valuation observations')


class MarketSales:
    """Build one as-of sales index for a complete offline inventory refresh."""

    def __init__(self, sales, as_of):
        self.as_of = as_of
        self.grid = defaultdict(list)
        self.groups = defaultdict(list)
        self.statistics = {}
        self.regional_models = {}
        for source in sales:
            if not sale_valid(source):
                continue
            age = (as_of - date.fromisoformat(source['sale_date'])).days
            if not 0 < age <= 900:
                continue
            row = {**source, 'ppsft': source['price'] / source['sqft']}
            subtype = row['property_type']
            coordinates = row.get('coordinates')
            if coordinates and all(isfinite(x) for x in coordinates):
                self.grid[(subtype, *cell(*coordinates))].append(row)
            for geography in ('zip', 'city', 'county'):
                if row.get(geography):
                    self.groups[(geography, row[geography], subtype)].append(row)

    def near(self, subject):
        if not subject.get('coordinates'):
            return []
        latitude, longitude = subject['coordinates']
        origin, east = cell(latitude, longitude)
        lat_pad = int(8 / (69 * GRID)) + 1
        lon_pad = int(8 / (69 * cos(radians(latitude)) * GRID)) + 1
        subtype = subject['property_type']
        return [row for north in range(origin - lat_pad, origin + lat_pad + 1)
                for x in range(east - lon_pad, east + lon_pad + 1)
                for row in self.grid.get((subtype, north, x), ())
                if not same_property(subject, row)]

    def _group_statistics(self, key, window, band):
        cache_key = (*key, window, band)
        if cache_key not in self.statistics:
            rows = [row for row in self.groups.get(key, ())
                    if (self.as_of - date.fromisoformat(row['sale_date'])).days <= window
                    and (band is None or abs(size_band(row['sqft']) - band) <= 1)]
            rows = distinct_sales(sorted(rows, key=lambda row: (row['sale_date'], row['id']), reverse=True), len(rows))
            self.statistics[cache_key] = ({
                'count': len(rows), 'first_sale': min(row['sale_date'] for row in rows),
                'last_sale': max(row['sale_date'] for row in rows),
                **{key: distribution(rows, key) for key in ('price', 'ppsft', 'sqft', 'lot', 'beds', 'baths', 'year')},
            } if rows else None)
        return self.statistics[cache_key]

    def valuation(self, subject, previous=None, *, first_tier=1):
        if subject.get('restricted'):
            return result(None, self.as_of, None, None,
                          limitation='Documented restricted ownership or resale terms require a separate valuation.')
        if first_tier == 1 and previous and previous.get('estimates') and previous.get('kind', 'after_repair') == 'after_repair':
            return preferred(previous)
        if not subject.get('sqft') or not subject.get('property_type'):
            return result(None, self.as_of, None, None, limitation='Living area or property subtype is unavailable.')
        close = self.near(subject) if first_tier <= 3 else []
        ranked = ranked_sales(subject, close, self.as_of) if first_tier <= 2 else []
        if first_tier == 1:
            best = estimate(subject, ranked, self.as_of)
            if best['estimates']:
                return preferred(best)
        for tier, rows in self._comparable_groups(subject, ranked, close):
            estimates, confidence, dispersion = self._comparable_range(subject, tier, rows)
            limitation = 'Renovation-specific ARV is unavailable. The screen uses comparable market sales.'
            if dispersion >= .35:
                limitation += ' Sale prices vary widely.'
            return {**result(tier, self.as_of, estimates, confidence, evidence=rows, limitation=limitation),
                    'spread': dispersion}
        for tier, geography in ((4, 'zip'), (5, 'city')):
            if tier >= first_tier and (valuation := self._aggregate_valuation(subject, tier, geography)):
                return valuation
        if valuation := self._regional_valuation(subject, close or self.near(subject)):
            return valuation
        return result(None, self.as_of, None, None,
                      limitation='Too few compatible closed sales support a defensible market estimate.')

    def _comparable_groups(self, subject, ranked, close):
        for tier in range(4):
            selected = distinct_sales([row for row in ranked if row['tier'] <= tier], 8)
            if len(selected) >= 3:
                yield 2, [{**row, 'reason': selection_reason(row)} for row in selected]
                return
        pairs = [(row, context(subject, row, self.as_of)) for row in close]
        for miles, days, size, rooms, years, lot_limit in EXPANDED:
            candidates = []
            for row, info in pairs:
                if (info['distance'] is None or info['distance'] > miles or info['days'] > days
                        or info['size'] > size or (info['beds'] or 0) > rooms or (info['baths'] or 0) > rooms
                        or (info['year'] or 0) > years or (info['stories'] or 0) > 2):
                    continue
                lot_ratio = info['lot_ratio']
                if subject['property_type'] == 'detached':
                    if lot_ratio and not 1 / lot_limit <= lot_ratio <= lot_limit:
                        continue
                    unusual_lot = 0 < (subject.get('lot') or 0) < 2500 or (subject.get('lot') or 0) >= 45_000
                    if unusual_lot and (not lot_ratio or not .40 <= lot_ratio <= 2.6):
                        continue
                similarity = rank_similarity(info, subject['property_type'] == 'detached')
                mismatch = (.20 if subject.get('zip') != row.get('zip') else 0) + (.35 if subject['city'] != row['city'] else 0)
                candidates.append({**row, **info, 'similarity': similarity + mismatch,
                                   'reason': f"Expanded search · same subtype · {info['size']:.0%} size difference"})
            selected = distinct_sales(sorted(candidates, key=lambda row: (row['similarity'], row['id'])), 8)
            if len(selected) >= 2 and any(row['distance'] <= 1.5 or row['city'] == subject['city']
                                          or row['zip_match'] for row in selected):
                yield 3, selected
                return

    def _comparable_range(self, subject, tier, rows):
        # A partial scale adjustment reflects decreasing marginal value per square foot.
        values = [row['price'] * (subject['sqft'] / row['sqft']) ** .75 for row in rows]
        midpoint = weighted_middle([(price, 1 / (.75 + row['similarity'])) for price, row in zip(values, rows)])
        spread = (max(values) - min(values)) / midpoint
        solid = (tier == 2 and len(rows) >= 4 and median(row['distance'] for row in rows) <= 1.25
                 and median(row['days'] for row in rows) <= 365 and median(row['size'] for row in rows) <= .2
                 and spread <= .30)
        confidence = 'Medium' if solid else 'Very low' if spread > .60 or len(rows) == 2 else 'Low'
        floor_padding = {'Medium': .12, 'Low': .20, 'Very low': .29}[confidence]
        tails = (min(values), max(values)) if spread > .35 else (percentile(values, .1), percentile(values, .9))
        return range_for(tails[0], midpoint, tails[1], floor_padding), confidence, spread

    def _aggregate_valuation(self, subject, tier, geography):
        key = (geography, subject.get(geography), subject['property_type'])
        band = size_band(subject['sqft'])
        minimum = 8 if tier == 4 else 14
        if not key[1]:
            return None
        for window, chosen_band in ((365, band), (730, band), (365, None), (730, None)):
            stats = self._group_statistics(key, window, chosen_band)
            if not stats or stats['count'] < minimum:
                continue
            # A different neighborhood or size mix is reflected in the evidence and range.
            anchor = stats['sqft']['median']
            ratio = subject['sqft'] / anchor
            if not .65 <= ratio <= 1.55:
                continue
            if subject['property_type'] == 'detached' and subject.get('lot') and stats['lot']:
                if not .35 <= subject['lot'] / stats['lot']['median'] <= 3:
                    continue
            scale = anchor * ratio ** .75
            prices = stats['ppsft']
            base = prices['median'] * scale
            spread = (prices['p90'] - prices['p10']) / prices['median']
            confidence = 'Low' if tier == 4 and chosen_band is not None and spread <= .55 else 'Very low'
            padding = (.22 if confidence == 'Low' else .30) + (abs(log(ratio)) * .15)
            estimates = range_for(prices['p10'] * scale, base, prices['p90'] * scale, padding)
            return {**result(tier, self.as_of, estimates, confidence, statistics=stats,
                             limitation='Area market statistics provide a screening range. Renovation-specific ARV is unavailable.'),
                    'spread': spread, 'geography': geography, 'window_days': window, 'size_band': chosen_band}

    def _regional_valuation(self, subject, nearby):
        key = ('county', subject.get('county'), subject.get('property_type'))
        if not key[1] or not subject.get('coordinates') or not nearby:
            return None
        if key not in self.regional_models:
            from market_regression import RegionalRegression

            self.regional_models[key] = RegionalRegression(self.groups.get(key, ()), self.as_of, key[2])
        model = self.regional_models[key]
        # Bound the market radius before checking physical support.
        neighborhood = [row for row in nearby if context(subject, row, self.as_of)['distance'] <= 7]
        detail = model.estimate(subject, neighborhood)
        if not detail:
            return None
        base = detail['base']
        if not isfinite(base) or not 25_000 <= base <= 100_000_000:
            return None
        bounds = range_for(base * exp(detail['residual_low']), base, base * exp(detail['residual_high']), .33)
        return result(6, self.as_of, bounds, 'Very low', statistics=detail,
                      limitation='A chronologically tested regional model supports this screening range. '
                                 'Renovation-specific ARV is unavailable.')

    def materialize(self):
        """Persist bounded statistics documents rather than repeatedly aggregating citywide sales."""
        for key, rows in self.groups.items():
            for band in (None, *sorted({size_band(row['sqft']) for row in rows})):
                for window in WINDOWS:
                    if stats := self._group_statistics(key, window, band):
                        yield {'_id': ':'.join(map(str, (*key, window, band))), 'version': VERSION,
                               'as_of': self.as_of.isoformat(), 'geography': key[0], 'location': key[1],
                               'subtype': key[2], 'window_days': window, 'size_band': band, **stats}
