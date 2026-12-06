"""Read the public property catalog directly from the MLS collection."""
from collections import Counter, deque
from datetime import datetime, timezone
from heapq import nsmallest
from threading import Lock
from itertools import islice
import json
from pathlib import Path
import re

from pymongo import MongoClient

from buyer_investment import (UNDERWRITING_MINIMUM, UNDERWRITING_TARGET, investment_projection, published_investment, read_operator_snapshot, read_pilot_snapshot,
                              recommendation_projection, room_gallery_fingerprint, score_card, subject_fingerprint)
from buyer_listing_facts import FACT_KEYS
from buyer_live_feed import ACTIVE, BAY_COUNTY_QUERY, MAPPED, PHOTO_LABEL_PROJECTION, PROJECTION, manifest_for, publication_id, read_stamp
from buyer_property_types import PROPERTY_GROUPS, normalized, type_filter
from buyer_publish import expire_payload, project, rights
from buyer_v3 import V3_FILTERS, candidate_identities, listing_entry, matches_v3, read_snapshot
from kitchen_v3_evidence import gallery_fingerprint


GALLERY_PROJECTION = {
    'photos': 1,
    'details.PRIMARY_PHOTO_URI': 1,
    **PHOTO_LABEL_PROJECTION,
}
DETAIL_PROJECTION = {
    **PROJECTION,
    **GALLERY_PROJECTION,
    **dict.fromkeys(('details.status', 'details.BATHROOMS_HALF', 'details.BATHS_DISPLAY',
                     'details.YEAR_BUILT', 'details.LOT_SQFT', 'details.SQFT',
                     'details.BEDROOMS_TOTAL', 'BATHS_DISPLAY'), 1),
    '_id': 0,
}
SEARCH_PROJECTION = {
    field: include for field, include in DETAIL_PROJECTION.items()
    if field not in {
        *FACT_KEYS, *(f'details.{key}' for key in FACT_KEYS),
        'details.PUBLIC_REMARKS', 'details.LANAMEBIZCARD.html', 'details.LIST_OFFICE_BCARD.html',
        'details.REPORT_LIST_AGENT_PHONE', 'details.LOPHONENO',
    }
}
# Some fact fields also supply search filters and the card summary.
SEARCH_PROJECTION.update(dict.fromkeys((
    *MAPPED.values(), 'BATHS_DISPLAY', 'BUILDING_TYPE', 'details.BUILDING_TYPE',
    'PROPERTY_SUBTYPE', 'details.PROPERTY_SUBTYPE', 'details.PROPERTY_TYPE_DISPLAY',
    'details.BEDROOMS_TOTAL', 'details.SQFT', 'details.LOT_SQFT', 'details.YEAR_BUILT',
    'details.BATHROOMS_FULL', 'details.BATHROOMS_HALF', 'details.BATHS_DISPLAY',
), 1))

# Exact visibility, city facets, price bounds and pagination can be checked
# without fetching card facts or coordinates on a broad list-only scan.
LIST_PROJECTION = {**dict.fromkeys((
    'SOURCE_MLS', 'LISTING_ID', 'RAW_STATUS', 'CITY', '_updated_at', 'details_fetched',
    'SALE_OR_RENT', 'details.SALE_OR_RENT', 'details.INTERNET_DISPLAY', 'details.INTERNET_SITES',
    'details.status', 'LIST_PRICE', 'ORIGINAL_PRICE', 'CLOSE_PRICE', 'details.CLOSE_PRICE',
    'details.CLOSE_DATE', 'DAYS_ON_MARKET', 'details.DAYS_ON_MARKET',
), 1), '_id': 0}


def matches(home, filters):
    if filters.get('city') and home.get('city') != filters['city']:
        return False
    for name, field in (
        ('min_price', 'price'), ('beds', 'beds'), ('baths', 'baths'),
        ('min_sqft', 'sqft'), ('min_lot', 'lot_sqft'), ('min_year', 'year_built'),
        ('dom', 'days_on_market'),
    ):
        minimum = filters.get(name)
        if minimum is not None and (home.get(field) is None or home[field] < minimum):
            return False
    maximum = filters.get('max_price')
    if maximum is not None and home['price'] > maximum:
        return False
    selected = filters.get('property_type') or ()
    if isinstance(selected, str):
        selected = (type_filter(selected),)
    if selected and not any(
        home.get('property_type_group') == value if value in PROPERTY_GROUPS
        else normalized(home.get('property_type', '')) == normalized(value)
        for value in selected
    ):
        return False
    for name, field in (('photos_only', 'photos'), ('reduced', 'reduced'),
                        ('auction', 'auction'), ('bank_owned', 'bank_owned')):
        if filters.get(name) and not home.get(field):
            return False
    for name, field in (('photo_categories', 'photo_groups'), ('purchase_recommendation', 'detailed_recommendation')):
        if (choice := filters.get(name)) and bool(home.get(field)) != (choice == 'yes'):
            return False
    if choice := filters.get('good_investment'):
        recommendation = home.get('recommendation')
        if not recommendation or recommendation.get('profitable') != (choice == 'yes'):
            return False
    return True


class AtlasCatalog:
    def __init__(self, collection, config, id_key, asset_dir, *, clock=None, v3_path=None, operator_path=None):
        if len(id_key) < 32:
            raise RuntimeError('Public Atlas access requires the existing public listing ID key')
        self.collection = collection
        self.rules = {name: rule for name, rule in config['sources'].items()
                      if rule.get('production_approved') is True}
        self.reviewed = config.get('reviewed_listings') or {}
        self.approved_sales = config.get('sales') or []
        self.underwriting = {}
        self.id_key = id_key
        self.asset_dir = asset_dir
        self.v3_path = v3_path
        self.operator_path = operator_path
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._identities = {}
        self._identity_lock = Lock()

    @classmethod
    def from_environment(cls, uri, policy_path, key):
        if not uri or not policy_path:
            raise RuntimeError('Public Atlas access requires BUYER_ATLAS_URI and BUYER_ATLAS_POLICY')
        path = Path(policy_path)
        config = json.loads(path.read_text())
        id_key = key.encode() if key else path.with_name('public-id-key').read_bytes().strip()
        client = MongoClient(uri, connect=False, serverSelectionTimeoutMS=8000)
        return cls(client['mls']['mls_listings'], config, id_key, path.parent / 'media',
                   v3_path=path.with_name('public-v3.json'), operator_path=path.with_name('operator-investment.json'))

    def _eligible_candidates(self, market=None):
        branches = []
        for source, rule in self.rules.items():
            if market == 'sold' and rule.get('sold_search_days', 0) <= 0:
                continue
            allowed = [display for display, fields in rule.get('internet_display_values', {}).items()
                       if isinstance(fields, list) and {'internet', 'price'} <= set(fields)]
            branches.append({
                'SOURCE_MLS': source,
                'details.INTERNET_DISPLAY': {'$in': allowed},
                'details.INTERNET_SITES': {'$in': list(rule.get('internet_sites_values', ('Yes - All Sites',)))},
            })
        if not branches:
            return {'_id': {'$exists': False}}
        statuses = ['SLD'] if market == 'sold' else list(ACTIVE) if market else [*ACTIVE, 'SLD']
        query = {'COUNTY_OR_PARISH': BAY_COUNTY_QUERY, 'RAW_STATUS': {'$in': statuses}, '$or': branches}
        if market in ('sale', 'rent'):
            query['LIST_PRICE'] = {'$gt': 0}
        return query

    def recommendation(self, home):
        return recommendation_projection(home.get('investment') or {}, home['price'], **self.underwriting)

    def _homes(self, query, now, *, projection=DETAIL_PROJECTION, summary=False, filters=None, v3=None,
               include_gallery=True, search_summary=False, recommendation=False, pilot_path=None):
        with self.collection.find(query, projection) as cursor:
            while batch := list(islice(cursor, 100)):
                yield from self._project(batch, now, summary=summary, filters=filters, v3=v3,
                                         include_gallery=include_gallery, search_summary=search_summary,
                                         recommendation=recommendation, pilot_path=pilot_path)

    def _investment_snapshot(self, pilot_path):
        return read_pilot_snapshot(pilot_path, limit=96_000_000) if pilot_path else read_operator_snapshot(self.operator_path)

    def _quote(self, row):
        quote = row.get('underwriting')
        if (quote and quote.get('minimum') == self.underwriting.get('minimum', UNDERWRITING_MINIMUM)
                and quote.get('target') == self.underwriting.get('target', UNDERWRITING_TARGET)):
            return quote
        return None

    def _project(self, docs, now, *, summary=False, filters=None, v3=None, include_gallery=True,
                 search_summary=False, investment=False, recommendation=False, pilot_path=None):
        manifest = manifest_for(
            docs, self.rules, self.id_key, now=now, live_inventory=True,
            reviewed=self.reviewed, summary=summary, include_gallery=include_gallery, search_summary=search_summary,
        )
        if not search_summary:
            manifest['sales'] = self.approved_sales
        now_iso = now.isoformat()
        snapshot = self._investment_snapshot(pilot_path) if investment or recommendation else None
        kitchen = bool(filters and filters.get('kitchen_type'))
        by_identity = {(doc.get('SOURCE_MLS'), doc.get('LISTING_ID')): doc for doc in docs} if kitchen or investment or snapshot else {}
        for row in manifest['homes']:
            if filters or investment or recommendation:
                document = by_identity.get((row['source'], row['credit']['mls_id']))
                grants, _ = rights(manifest, row, now=now_iso)
                if filters and not matches_v3(v3, filters, grants, row, document):
                    continue
            result, assets = project(manifest, row, self.asset_dir, now=now_iso, search_summary=search_summary)
            if result:
                home = expire_payload(result[0], now_iso)
                if (investment or recommendation) and row['market'] == 'sale':
                    entry = listing_entry(v3, row['source'], row['credit']['mls_id']) if investment else {}
                    can_display = snapshot and {'media', 'address'} <= grants
                    saved = snapshot['listings'].get(home['id'], {}) if can_display else {}
                    has_pilot = bool(saved)
                    quote = self._quote(saved)
                    if search_summary and recommendation:
                        current = (quote and saved['subject'] == subject_fingerprint(document)
                                   and read_stamp(saved.get('gallery_checked')) ==
                                   read_stamp(document.get('photo_gallery_fetched')))
                        home['detailed_recommendation'] = bool(current and quote['offer'])
                        yield home, assets, (row['source'], row['credit']['mls_id'])
                        continue
                    stale = home.get('inventory_stale')
                    if has_pilot or not stale:
                        has_kitchen = entry.get('gallery') and {'kitchen_type', 'media', 'address'} <= grants
                        gallery = gallery_fingerprint(document) if has_pilot or has_kitchen else None
                        if investment:
                            home['flip_score'] = score_card(v3, row['source'], row['credit']['mls_id'], grants, gallery)
                            if stale and v3 and home['flip_score']:
                                home['flip_score']['snapshot_date'] = (v3.get('as_of') or '')[:10]
                        if not stale:
                            home['investment'] = published_investment(home)
                        if has_pilot:
                            pilot = investment_projection(
                                snapshot, home, gallery, subject_fingerprint(document),
                                room_gallery_fingerprint(document, gallery))
                            if pilot:
                                home['investment'] = pilot
                    if recommendation and home.get('investment'):
                        if quote:
                            home['investment_budget'] = quote['renovation']
                            home['detailed_recommendation'] = bool(quote['offer'])
                            if quote['offer'] and quote['asking'] == home['price']:
                                home['investment_summary'] = quote
                        else:
                            result = self.recommendation(home)['result']
                            home['detailed_recommendation'] = bool(result and result['offer'])
                # Keep the same public payload as the catalog reader.
                yield home, assets, (row['source'], row['credit']['mls_id'])

    def _recommendation_candidates(self, pilot_path):
        ids = {}
        if self.approved_sales:
            for identity, approved in self.reviewed.items():
                source, sep, listing = identity.partition(':')
                if sep and approved.get('cost_items'):
                    ids.setdefault(source, set()).add(listing)
        snapshot = self._investment_snapshot(pilot_path)
        for public_id, row in (snapshot or {}).get('listings', {}).items():
            if not ((row.get('arv_range') or {}).get('base') or (row.get('inputs') or {}).get('resale')):
                continue
            quote = self._quote(row)
            if quote and not quote['offer']:
                continue
            identity = row.get('listing_identity')
            if identity and publication_id(self.id_key, *identity) == public_id:
                source, listing = identity
            else:
                try:
                    source, listing = self._resolve_id(public_id)
                except LookupError:
                    continue
            ids.setdefault(source, set()).add(listing)
        return ids

    def _search_candidates(self, filters, *, include_all_cities=False, v3_filters=None, v3=None, pilot_path=None):
        market = filters.get('market', 'sale')
        query = self._eligible_candidates(market)
        if filters.get('city') and not include_all_cities:
            query['CITY'] = filters['city']
        if market in ('sale', 'rent') and not include_all_cities:
            if (minimum := filters.get('min_price')) is not None:
                query['LIST_PRICE']['$gte'] = minimum
            if (maximum := filters.get('max_price')) is not None:
                query['LIST_PRICE']['$lte'] = maximum
        restricted = []
        if v3_filters:
            restricted.append(candidate_identities(v3, v3_filters))
        if filters.get('purchase_recommendation') == 'yes':
            restricted.append(self._recommendation_candidates(pilot_path) if market == 'sale' else {})
        for ids in restricted:
            branches = []
            for branch in query.get('$or', ()):
                listings = set(ids.get(branch['SOURCE_MLS'], ()))
                if 'LISTING_ID' in branch:
                    listings.intersection_update(branch['LISTING_ID']['$in'])
                if listings:
                    branches.append({**branch, 'LISTING_ID': {'$in': sorted(listings)}})
            if not branches:
                return None
            query['$or'] = branches
        return query

    def _summaries(self, filters, now, *, include_gallery=False, include_all_cities=False, v3_filters=None, v3=None, pilot_path=None):
        market = filters.get('market', 'sale')
        query = self._search_candidates(filters, include_all_cities=include_all_cities, v3_filters=v3_filters, v3=v3, pilot_path=pilot_path)
        if query is None:
            return
        projection = SEARCH_PROJECTION if include_gallery else {
            field: value for field, value in SEARCH_PROJECTION.items() if field not in GALLERY_PROJECTION
        }
        choice = filters.get('purchase_recommendation')
        snapshot = self._investment_snapshot(pilot_path) if choice else None
        excluded = set()
        if choice == 'no' and (snapshot or self.approved_sales):
            approved = {**filters, 'purchase_recommendation': 'yes'}
            excluded = {home['id'] for home, _ in self._summaries(
                approved, now, include_all_cities=include_all_cities,
                v3_filters=v3_filters, v3=v3, pilot_path=pilot_path,
            ) if home.get('detailed_recommendation')}
        recommendation = choice == 'yes'
        quoted = bool(recommendation and snapshot and not self.approved_sales
                      and all(self._quote(row) for row in snapshot['listings'].values()))
        compact = not (recommendation or filters.get('good_investment'))
        if recommendation and snapshot:
            if quoted:
                projection = {field: value for field, value in DETAIL_PROJECTION.items()
                              if field not in GALLERY_PROJECTION and field != 'details.PUBLIC_REMARKS'}
            else:
                projection = DETAIL_PROJECTION
            projection = {**projection, 'photo_gallery_fetched': 1}
        extra_facts = filters.get('property_type') or any(filters.get(key) is not None
            for key in ('beds', 'baths', 'min_sqft', 'min_lot', 'min_year'))
        if include_all_cities and compact and not include_gallery and not extra_facts:
            projection = LIST_PROJECTION
        if (v3_filters and v3_filters.get('kitchen_type')) or (quoted and include_gallery):
            projection = {**projection, **GALLERY_PROJECTION, 'photo_gallery_fetched': 1}
        if compact:
            projection = {field: value for field, value in projection.items()
                          if field not in ('details.MODIFICATION_TIMESTAMP', 'CITY_STATE_ZIP')}
        for home, _, key in self._homes(query, now, projection=projection, summary=True,
                                        filters=v3_filters, v3=v3, include_gallery=include_gallery, search_summary=compact or quoted,
                                        recommendation=recommendation, pilot_path=pilot_path):
            if home['market'] == market and home['id'] not in excluded:
                yield home, key

    def _v3(self, filters):
        if any(filters.get(field) for field in V3_FILTERS):
            return filters, read_snapshot(self.v3_path) if self.v3_path else None
        return None, None

    def search(self, mode, filters, page, size=12, *, pilot_path=None):
        if mode != 'approved':
            return [], [], [0, 0, 0, 0], 0
        now = self.clock()
        cities = Counter()
        capabilities = [0, 0, 0, 0]
        count = 0
        gallery_filter = bool(filters.get('photos_only') or filters.get('photo_categories'))
        v3_filters, v3 = self._v3(filters)

        def matching():
            nonlocal count
            for home, identity in self._summaries(filters, now, include_gallery=gallery_filter, include_all_cities=True,
                                                   v3_filters=v3_filters, v3=v3, pilot_path=pilot_path):
                cities[home.get('city')] += 1
                for index, field in enumerate(('days_on_market', 'reduced', 'auction', 'bank_owned')):
                    capabilities[index] += field in home
                if matches(home, filters):
                    count += 1
                    yield home, identity

        if size:
            offset = (page - 1) * size
            selected = nsmallest(offset + size, matching(), key=lambda item: (item[0]['price'], item[0]['id']))[offset:]
        else:
            deque(matching(), maxlen=0)
            selected = []
        homes = []
        if selected:
            market = filters.get('market', 'sale')
            ids = {}
            for _, (origin, listing) in selected:
                ids.setdefault(origin, []).append(listing)
            query = self._eligible_candidates(market)
            if '$or' in query:
                query['$or'] = [{**branch, 'LISTING_ID': {'$in': ids[branch['SOURCE_MLS']]}}
                                for branch in query['$or'] if branch['SOURCE_MLS'] in ids]
            projection = SEARCH_PROJECTION
            detailed_snapshot = self._investment_snapshot(pilot_path)
            recommendation = bool(detailed_snapshot or filters.get('purchase_recommendation'))
            if detailed_snapshot:
                projection = DETAIL_PROJECTION
            if filters.get('kitchen_type') or detailed_snapshot:
                projection = {**projection, 'photo_gallery_fetched': 1}
            current = {home['id']: home for home, _, _ in
                       self._homes(query, now, projection=projection, summary=True, filters=v3_filters, v3=v3,
                                   recommendation=recommendation, pilot_path=pilot_path)
                       if home['market'] == market and matches(home, filters)}
            homes = [current[home['id']] for home, _ in selected if home['id'] in current]
        if homes:
            page_keys = {home['id']: key for home, key in selected}
            with self._identity_lock:
                self._identities.update((home['id'], page_keys[home['id']]) for home in homes)
        return homes, sorted(cities.items(), key=lambda item: item[0] or ''), capabilities, count

    def _matches(self, mode, filters, *, include_gallery=False, pilot_path=None):
        if mode == 'approved':
            gallery = include_gallery or filters.get('photos_only') or filters.get('photo_categories')
            v3_filters, v3 = self._v3(filters)
            for home, _ in self._summaries(filters, self.clock(), include_gallery=gallery,
                                             v3_filters=v3_filters, v3=v3, pilot_path=pilot_path):
                if matches(home, filters):
                    yield home

    def count(self, mode, filters, *, pilot_path=None):
        return sum(1 for _ in self._matches(mode, filters, pilot_path=pilot_path))

    def matching_locations(self, mode, filters, *, pilot_path=None):
        return sorted(
            (home['id'], home['price'], home['location'], home['coordinates'])
            for home in self._matches(mode, filters, pilot_path=pilot_path) if 'coordinates' in home
        )

    def _resolve_id(self, public_id):
        # Resolve a cold batch of opaque links once per worker. These keys are
        # only routing hints and every use rechecks the current MLS document.
        if identity := self._identities.get(public_id):
            return identity
        with self._identity_lock:
            if identity := self._identities.get(public_id):
                return identity
            with self.collection.find(self._eligible_candidates(), {'_id': 0, 'SOURCE_MLS': 1, 'LISTING_ID': 1}) as cursor:
                self._identities = {
                    publication_id(self.id_key, source, listing): (source, listing)
                    for row in cursor if isinstance(source := row.get('SOURCE_MLS'), str)
                    and isinstance(listing := row.get('LISTING_ID'), str)
                }
            if identity := self._identities.get(public_id):
                return identity
        raise LookupError(public_id)

    def _lookup(self, mode, public_id, *, filters=None, v3=None, investment=False,
                recommendation=False, pilot_path=None):
        if mode != 'approved' or not re.fullmatch(r'[0-9a-f]{32}', public_id):
            return None, []
        # An existing HMAC URL cannot be decoded. Only the identity is cached.
        # Always re-read the indexed listing and apply its current display rules.
        try:
            source, listing_id = self._resolve_id(public_id)
        except LookupError:
            return None, []
        query = {**self._eligible_candidates(), 'SOURCE_MLS': source, 'LISTING_ID': listing_id}
        projection = DETAIL_PROJECTION
        if investment or (recommendation and self._investment_snapshot(pilot_path)) or (filters and filters.get('kitchen_type')):
            projection = {**projection, 'photo_gallery_fetched': 1}
        doc = self.collection.find_one(query, projection)
        if not doc:
            return None, []
        home, assets, _ = next(self._project([doc], self.clock(), filters=filters, v3=v3,
                                             investment=investment, recommendation=recommendation, pilot_path=pilot_path), (None, [], None))
        return home, assets

    def get(self, mode, public_id):
        return self._lookup(mode, public_id)[0]

    def detail(self, mode, public_id, *, pilot_path=None):
        snapshot = read_snapshot(self.v3_path) if self.v3_path else None
        return self._lookup(mode, public_id, investment=True, v3=snapshot, pilot_path=pilot_path)[0]

    def map_home(self, mode, filters, public_id, *, pilot_path=None):
        v3_filters, v3 = self._v3(filters)
        home, _ = self._lookup(mode, public_id, filters=v3_filters, v3=v3,
                               recommendation=bool(filters.get('purchase_recommendation')), pilot_path=pilot_path)
        if home and 'coordinates' in home and home['market'] == filters.get('market', 'sale') and matches(home, filters):
            return home
        return None

    def media(self, mode, public_id, media_id):
        _, assets = self._lookup(mode, public_id)
        return next(((content, mime) for _, key, content, mime in assets if key == media_id), None)
