from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from flask import Flask

from buyer_atlas import AtlasCatalog
from buyer_live_feed import publication_id
from buyer_media import mls_photo_variant
from public_buyer import register_public


NOW = datetime(2026, 11, 22, 20, tzinfo=timezone.utc)
KEY = b'fixture-opaque-publication-key-000'
PHOTO = 'https://media.mlslmedia.com/property/MLSL/82065431/00000000000000000000000000000001/2/1'
FIELDS = ('internet', 'city', 'price', 'baths', 'beds', 'status', 'address', 'geolocation', 'media',
          'property_type', 'updated', 'credits')


class ListingCollection:
    def __init__(self, listing):
        self.listing = listing

    def find(self, query, projection):
        doc = self.find_one(query, projection)
        return nullcontext(iter([doc] if doc else []))

    def find_one(self, query, projection):
        def value(field):
            result = self.listing
            for key in field.split('.'):
                result = result.get(key, {}) if isinstance(result, dict) else {}
            return result

        def matches(clause):
            for key, expected in clause.items():
                if key == '$or':
                    if not any(matches(branch) for branch in expected):
                        return False
                elif isinstance(expected, dict):
                    if '$in' in expected and value(key) not in expected['$in']:
                        return False
                    if '$gt' in expected and not value(key) > expected['$gt']:
                        return False
                elif value(key) != expected:
                    return False
            return True

        if matches(query):
            doc = {}
            for field, include in projection.items():
                if not include:
                    continue
                head, _, tail = field.partition('.')
                if tail and isinstance(self.listing.get(head), list):
                    labels = self.listing[head]
                    projected = doc.setdefault(head, [{} for _ in labels])
                    for label, entry in zip(labels, projected):
                        if tail in label:
                            entry[tail] = label[tail]
                elif value(field) == {}:
                    continue
                elif tail:
                    doc.setdefault(head, {})[tail] = value(field)
                else:
                    doc[head] = value(field)
            return doc
        return None


class AtlasBuyerTest(TestCase):
    def setUp(self):
        self.listing = {
            'LISTING_ID': 'ML82065431', 'SOURCE_MLS': 'MLSLISTINGS',
            'COUNTY_OR_PARISH': 'San Mateo', 'CITY': 'MENLO PARK', 'RAW_STATUS': 'ACTV',
            'STREET_ADDRESS': '1149 Berkeley', 'LIST_PRICE': 998000, 'BEDROOMS_TOTAL': 3,
            'LATITUDE': 37.4, 'LONGITUDE': -122.2, 'photos': [PHOTO],
            '_updated_at': NOW - timedelta(days=28), 'details_fetched': NOW - timedelta(days=28),
            'details': {'INTERNET_DISPLAY': 'Full Street Address', 'INTERNET_SITES': 'Yes - All Sites',
                        'SALE_OR_RENT': 'For Sale', 'BATHROOMS_FULL': '2', 'BATHROOMS_HALF': '1',
                        'PROPERTY_SUBTYPE': 'Single Family Residence', 'PRIVATE_REMARKS': 'agent only'},
        }
        config = {'sources': {'MLSLISTINGS': {
            'production_approved': True, 'basis': 'Fixture display agreement',
            'effective': (NOW - timedelta(days=30)).isoformat(),
            'refresh_by': (NOW + timedelta(days=30)).isoformat(),
            'listing_refresh_hours': 48, 'permission_refresh_hours': 2160,
            'allow': dict.fromkeys(FIELDS, True), 'publish_source_photos': True,
            'internet_display_values': {'Full Street Address': list(FIELDS),
                                        'No Address': ['internet', 'city', 'price', 'updated']},
        }}}
        self.collection = ListingCollection(self.listing)
        self.catalog = AtlasCatalog(self.collection, config, KEY, Path('.'), clock=lambda: NOW)
        app = Flask(__name__)
        app.secret_key = 'staging-test-secret-more-than-32-bytes'
        app.config['SESSION_COOKIE_SECURE'] = True
        app.jinja_env.globals['csrf_token'] = lambda: 'test-token'
        with patch.dict('os.environ', {'BUYER_ATLAS_POLICY': 'test-policy', 'BUYER_NOINDEX': 'true'}), \
                patch.object(AtlasCatalog, 'from_environment', return_value=self.catalog):
            register_public(app)
        self.assertNotIn('buyer_inbox', app.extensions)
        self.client = app.test_client()
        self.public_id = publication_id(KEY, 'MLSLISTINGS', 'ML82065431')
        self.url = f'/homes/{self.public_id}'

    def test_stale_active_listing_and_next_request_updates(self):
        for path in ('/homes?property_type=houses&baths=2.5', self.url):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            for text in (b'$998,000', b'1149 Berkeley', b'Active', b'Inventory last checked', b'2026-10-25'):
                self.assertIn(text, response.data)
            self.assertNotIn(b'agent only', response.data)
            self.assertIn('noindex', response.headers['X-Robots-Tag'])
        self.assertEqual(self.client.get('/homes/property-type-count?property_type=houses').json, {'count': 1})
        self.assertEqual(self.client.get('/homes/map-data').json[0]['price'], 998000)
        preview = self.client.get(f'{self.url}/map-preview').json
        self.assertTrue(preview['last_checked'].startswith('2026-10-25'))
        old_media = preview['photo']

        self.listing.update(LIST_PRICE=980000, RAW_STATUS='PCH', photos=[PHOTO[:-1] + '2'])
        self.assertIn(b'$980,000', self.client.get(self.url).data)
        self.assertIn(b'Price changed', self.client.get(self.url).data)
        self.assertEqual(self.client.get(old_media).status_code, 404)
        new_media = self.client.get(f'{self.url}/map-preview').json['photo']
        with patch('public_buyer.fetch_mls_photo', return_value=b'sanitized-image'):
            self.assertEqual(self.client.get(new_media).data, b'sanitized-image')

        self.listing['details']['INTERNET_DISPLAY'] = 'No Address'
        self.assertIn(b'MENLO PARK', self.client.get(self.url).data)
        self.assertNotIn(b'1149 Berkeley', self.client.get(self.url).data)
        self.assertEqual(self.client.get('/homes/map-data').json, [])
        self.assertEqual(self.client.get(new_media).status_code, 404)
        self.assertEqual(self.client.get(f'{self.url}/contact').status_code, 410)
        self.assertEqual(self.client.get('/agents/partner').status_code, 410)

    def test_withdrawal_opt_out_and_expired_permission_revoke_all_routes(self):
        photo = self.client.get(f'{self.url}/map-preview').json['photo']
        for doc, field, replacement in (
            (self.listing, 'RAW_STATUS', 'WDN'),
            (self.listing['details'], 'status', 'WDN'),
            (self.listing['details'], 'INTERNET_SITES', 'No'),
            (self.listing, 'details_fetched', NOW - timedelta(days=91)),
        ):
            with self.subTest(field=field), patch.dict(doc, {field: replacement}):
                self.assertEqual(self.client.get('/homes/property-type-count').json, {'count': 0})
                self.assertEqual(self.client.get('/homes/map-data').json, [])
                self.assertNotIn(self.public_id.encode(), self.client.get('/homes').data)
                for path in (self.url, f'{self.url}/map-preview', photo):
                    self.assertEqual(self.client.get(path).status_code, 404)

    def test_embedded_categories_follow_photo_identity_and_hide_floor_plans(self):
        alternate_size = PHOTO.rsplit('/', 2)[0] + '/1/1'
        second_photo, floor_plan = PHOTO[:-1] + '2', PHOTO[:-1] + '3'
        self.listing['photos'] = [alternate_size, second_photo, floor_plan]
        floor_plan_url = f'{self.url}/media/{sha256(floor_plan.encode()).hexdigest()[:24]}'
        self.listing['gallery_photo_labels'] = [
            {'photo_id': mls_photo_variant(url)[0], 'category': category, 'model': 'private provenance'}
            for url, category in ((PHOTO, 'exterior'), (second_photo, 'kitchen'), (floor_plan, 'floor_plan'))
        ]
        response = self.client.get(self.url)
        for text in (b'View all 2 photos by category', b'Exterior', b'Kitchen'):
            self.assertIn(text, response.data)
        self.assertNotIn(b'private provenance', response.data)
        self.assertNotIn(b'Floor plans', response.data)
        self.assertEqual(self.client.get(floor_plan_url).status_code, 404)
        self.assertEqual(self.client.get('/homes/property-type-count?photo_categories=yes').json, {'count': 1})
        self.listing['photos'] = [PHOTO[:-1] + '4']
        self.assertEqual(self.client.get('/homes/property-type-count?photo_categories=yes').json, {'count': 0})

    def test_investment_detail_uses_one_indexed_read_and_calculator_uses_none(self):
        from buyer_investment import DEFAULTS

        self.client.get(self.url)  # Warm the opaque ID routing hints.
        with patch.object(self.collection, 'find', wraps=self.collection.find) as scan, \
                patch.object(self.collection, 'find_one', wraps=self.collection.find_one) as lookup:
            page = self.client.get(self.url)
            assert page.status_code == 200
            assert b'Comparable resale estimate unavailable' in page.data
            assert b'data-flip-calculator="/homes/investment/scenario"' in page.data
            assert lookup.call_count == 1
            assert lookup.call_args.args[0]['LISTING_ID'] == self.listing['LISTING_ID']
            scan.assert_not_called()
            inputs = {**DEFAULTS, 'purchase': 998000, 'resale': 1200000, 'renovation': 40000,
                      'hoa_monthly': 0}
            result = self.client.post('/homes/investment/scenario', json=inputs)
            assert result.status_code == 200
            assert result.json['total_cost'] > inputs['purchase']
            assert self.client.post('/homes/investment/scenario', json={**inputs, 'loan_percent': 101}).status_code == 400
            assert lookup.call_count == 1
            scan.assert_not_called()

    def test_recommendation_filter_requires_reviewed_current_scope_and_sales(self):
        from buyer_analysis_fixtures import cost_items
        from buyer_live_feed import listing_property_type

        self.listing.update(SQFT=1400, _updated_at=NOW, details_fetched=NOW)
        rule = self.catalog.rules['MLSLISTINGS']
        fields = ['derived', 'valuation', 'sold_comps', 'sqft', 'sale_date', 'comp_matching']
        rule['allow'].update(dict.fromkeys(fields, True))
        rule['internet_display_values']['Full Street Address'].extend(fields)
        review = {'allow': dict.fromkeys(fields, True), 'analysis_origin': 'reviewer',
                  'cost_items': cost_items(), 'cost_version': 'fixture', 'cost_dependency_free': True,
                  'analysis_date': NOW.date().isoformat()}
        self.catalog.reviewed['MLSLISTINGS:ML82065431'] = review
        property_type = listing_property_type(self.listing, self.listing['details'])
        self.catalog.approved_sales = [
            {'id': f'closed-{i}', 'source': 'MLSLISTINGS', 'price': 1_400_000 + i * 10_000,
             'subject_id': self.public_id, 'distance_miles': 0.4, 'sqft': 1400, 'finish': 'updated',
             'property_type': property_type, 'sale_date': '2026-10-22',
             'policy': {**rule, 'allow': {**rule['allow'], 'sold_comps': True}}}
            for i in range(3)
        ]
        query = '?purchase_recommendation=yes'
        with patch('buyer_publish.utcnow', return_value=NOW.isoformat()):
            assert self.client.get('/homes/property-type-count' + query).json == {'count': 1}
            assert self.public_id.encode() in self.client.get('/homes' + query).data
            assert self.client.get(f'{self.url}/map-preview' + query).status_code == 200
            assert b'data-value="offer">$' in self.client.get(self.url).data
            self.catalog.approved_sales[0]['policy']['allow']['sold_comps'] = False
            assert self.client.get('/homes/property-type-count' + query).json == {'count': 0}
            assert self.client.get(f'{self.url}/map-preview' + query).status_code == 404

    def test_search_uses_precomputed_market_quote_without_financial_recalculation(self):
        from buyer_atlas import DETAIL_PROJECTION
        from buyer_investment import DEFAULTS, VERSION, room_gallery_fingerprint, subject_fingerprint
        from kitchen_v3_evidence import gallery_fingerprint
        from ops.aws.export_operator_investment import projection

        self.listing.update(_updated_at=NOW, details_fetched=NOW, photo_gallery_fetched=NOW)
        doc = self.collection.find_one({'LISTING_ID': self.listing['LISTING_ID']},
                                       {**DETAIL_PROJECTION, 'photo_gallery_fetched': 1})
        gallery = gallery_fingerprint(doc)
        row = dict(gallery=gallery, room_gallery=room_gallery_fingerprint(doc, gallery),
                   gallery_checked=NOW.isoformat(), listing_identity=['MLSLISTINGS', self.listing['LISTING_ID']],
                   subject=subject_fingerprint(doc), financial_version=VERSION,
                   inputs={**DEFAULTS, 'resale': 1_400_000, 'renovation': None, 'hoa_monthly': 0},
                   budget={'partial': True, 'items': []}, valuation_method='General comparable sales',
                   valuation_kind='market', arv_quality='Low',
                   underwriting={'asking': 998000, 'minimum': 100000, 'target': 50000,
                                 'offer': 1010000, 'renovation': 100000, 'profit': 52000,
                                 'roi': .05, 'confidence': 'Low'})
        with TemporaryDirectory() as temp:
            self.catalog.operator_path = Path(temp) / 'operator-investment.json'
            self.catalog.operator_path.write_text(json.dumps(projection({'version': 1, 'listings': {self.public_id: row}})))
            with patch.object(self.catalog, 'recommendation', side_effect=AssertionError('No financial request-time calculation')):
                page = self.client.get('/homes?purchase_recommendation=yes&photos_only=1')
                assert b'Recommended purchase price $1,010,000' in page.data
                assert b'Underwriting budget $100,000' in page.data
                assert b'Low confidence' in page.data
                assert self.client.get('/homes/property-type-count?purchase_recommendation=yes').json == {'count': 1}

    def test_operator_publication_is_automatic_and_still_checks_mls_display(self):
        from buyer_atlas import DETAIL_PROJECTION
        from buyer_investment import DEFAULTS, VERSION, room_gallery_fingerprint, subject_fingerprint
        from kitchen_v3_evidence import gallery_fingerprint
        from ops.aws.export_operator_investment import projection

        self.listing.update(_updated_at=NOW, details_fetched=NOW)
        doc = self.collection.find_one({'LISTING_ID': self.listing['LISTING_ID']}, DETAIL_PROJECTION)
        gallery = gallery_fingerprint(doc)
        model = dict(gallery=gallery, room_gallery=room_gallery_fingerprint(doc, gallery),
                     subject=subject_fingerprint(doc), financial_version=VERSION,
                     inputs={**DEFAULTS, 'resale': 1_400_000, 'renovation': 50_000, 'hoa_monthly': 0},
                     budget={'partial': True, 'items': []},
                     comp_rows=[{'listing': 'restricted-evidence-id', 'price': 1_400_000}])
        bundle = projection({'version': 1, 'listings': {self.public_id: model}})
        assert 'restricted-evidence-id' not in json.dumps(bundle)
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'operator-investment.json'
            path.write_text(json.dumps(bundle))
            self.catalog.operator_path = path
            public = self.client.get(self.url, base_url='https://public.example')
            assert b'data-value="offer">$' in public.data
            assert b'restricted-evidence-id' not in public.data
            query = '?purchase_recommendation=yes'
            assert self.client.get('/homes/property-type-count' + query).json == {'count': 1}
            assert self.client.get('/homes/property-type-count?purchase_recommendation=no').json == {'count': 0}
            self.listing['details']['INTERNET_DISPLAY'] = 'No Address'
            assert self.client.get('/homes/property-type-count' + query).json == {'count': 0}
            self.listing['details']['INTERNET_SITES'] = 'No'
            assert self.client.get(self.url, base_url='https://public.example').status_code == 404

    def test_private_pilot_projection_renders_only_for_local_preview(self):
        from buyer_atlas import DETAIL_PROJECTION
        from buyer_investment import DEFAULTS, VERSION, room_gallery_fingerprint, subject_fingerprint
        from kitchen_v3_evidence import gallery_fingerprint

        self.listing['_updated_at'] = NOW - timedelta(hours=1)
        self.listing['details_fetched'] = NOW - timedelta(hours=1)
        doc = self.collection.find_one({'LISTING_ID': self.listing['LISTING_ID']}, DETAIL_PROJECTION)
        gallery = gallery_fingerprint(doc)
        inputs = {**DEFAULTS, 'resale': 1_200_000, 'renovation': 50_000, 'hoa_monthly': 0}
        projection = dict(gallery=gallery, room_gallery=room_gallery_fingerprint(doc, gallery),
                          subject=subject_fingerprint(doc), financial_version=VERSION, inputs=inputs,
                          kitchen={'cabinet_door_style': 'raised panel'}, comps_count=3,
                          budget={'items': [{'task': 'Paint cabinets', 'observation': 'Visible wood cabinets',
                                             'base': 5200, 'low': 3200, 'high': 8000, 'unit': 'kitchen'}]},
                          intake={'interior': 'valid', 'bathroom': 'missing'})
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'preview.json'
            path.write_text(json.dumps({'version': 1, 'listings': {self.public_id: projection}}))
            self.catalog.v3_path = Path(temp) / 'public-v3.json'
            self.catalog.v3_path.write_text(json.dumps({
                'version': 3, 'as_of': '2026-11-21T20:00:00+00:00', 'population': 100,
                'listings': {'MLSLISTINGS': {self.listing['LISTING_ID']: {'rank': 1}}},
            }))
            rule = self.catalog.rules['MLSLISTINGS']
            rule['allow'].update(facts=True, flip_potential=True)
            rule['internet_display_values']['Full Street Address'].extend(('facts', 'flip_potential'))
            app = Flask(__name__)
            app.secret_key = 'staging-test-secret-more-than-32-bytes'
            app.config['SESSION_COOKIE_SECURE'] = True
            with patch.dict('os.environ', {'BUYER_ATLAS_POLICY': 'test-policy', 'BUYER_NOINDEX': 'true',
                                           'BUYER_LOCAL_INVESTMENT_PILOT': str(path)}), \
                    patch.object(AtlasCatalog, 'from_environment', return_value=self.catalog):
                register_public(app)
            client = app.test_client()
            local = client.get(self.url)
            assert local.status_code == 200
            assert b'Paint cabinets' in local.data and b'Photo evidence unavailable' in local.data
            assert b'Rank 1 of 100' in local.data
            query = '?purchase_recommendation=yes'
            assert self.public_id.encode() in client.get('/homes' + query).data
            assert client.get('/homes/property-type-count' + query).json == {'count': 1}
            assert len(client.get('/homes/map-data' + query).json) == 1
            assert client.get(f'{self.url}/map-preview' + query).status_code == 200
            assert client.get('/homes/property-type-count' + query, base_url='https://public.example').json == {'count': 0}
            assert client.get('/homes/property-type-count?purchase_recommendation=no').json == {'count': 0}
            external = client.get(self.url, base_url='https://public.example')
            assert b'Paint cabinets' not in external.data
            assert b'Comparable resale estimate unavailable' in external.data

            self.listing['_updated_at'] = NOW - timedelta(days=3)
            local = client.get(self.url)
            assert b'Rank 1 of 100' in local.data
            assert b'Saved V3 ranking from 2026-11-21' in local.data
            assert b'At last recorded asking price' in local.data
            assert b'Paint cabinets' in local.data
            external = client.get(self.url, base_url='https://public.example')
            assert b'Flip Score unavailable.' in external.data
            assert b'Comparable resale estimate unavailable' in external.data

            self.listing['photos'] = [PHOTO[:-1] + '2']
            assert client.get('/homes/property-type-count' + query).json == {'count': 0}
            assert client.get(f'{self.url}/map-preview' + query).status_code == 404
            assert b'Comparable resale estimate unavailable' in client.get(self.url).data
            self.listing['details']['INTERNET_SITES'] = 'No'
            assert client.get(self.url).status_code == 404
