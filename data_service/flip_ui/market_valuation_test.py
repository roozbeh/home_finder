from datetime import date

from market_valuation import MarketSales


NOW = date(2026, 12, 5)
BASE = dict(id='subject', property_type='detached', city='example', zip='94010',
            county='san mateo', coordinates=[37.5, -122.3], sqft=1500, lot=5000,
            beds=3, baths=2, year=1985, stories=1, subdivision='')
UNKNOWN = {'areas': [], 'broad': False, 'dated': False}


def sale(i, price, **overrides):
    return {**BASE, 'id': str(i), 'address_key': str(i), 'sale_date': '2026-10-01',
            'price': price, 'remarks': UNKNOWN, **overrides}


def test_general_sales_exclude_incompatible_subtypes_and_future_deals():
    sales = [sale(0, 900_000), sale(1, 1_000_000), sale(2, 1_100_000),
             sale(3, 750_000, property_type='condo'), sale(4, 300_000, sale_date='2026-12-06')]
    value = MarketSales(sales, NOW).valuation(BASE)
    assert value['tier'] == 2 and value['kind'] == 'market'
    assert value['estimates']['base'] == 1_000_000
    assert {r['id'] for r in value['comps']} == {'0', '1', '2'}


def test_disperse_sales_produce_wide_range_with_lower_confidence():
    sales = [sale(0, 600_000), sale(1, 1_000_000), sale(2, 2_000_000)]
    value = MarketSales(sales, NOW).valuation(BASE)
    assert value['estimates'] == {'low': 600_000, 'base': 1_000_000, 'high': 2_000_000}
    assert value['quality'] == 'Very low'


def test_aggregate_fallbacks_use_adjusted_area_and_statistics():
    no_location = {**BASE, 'coordinates': None, 'sqft': 1200}
    sales = [sale(i, 1_000_000, coordinates=None) for i in range(15)]
    market = MarketSales(sales, NOW)
    zip_value = market.valuation(no_location)
    assert zip_value['tier'] == 4 and zip_value['sample_size'] == 15
    assert 800_000 < zip_value['estimates']['base'] < 1_000_000
    assert market.valuation({**no_location, 'zip': '94001'})['tier'] == 5
    assert market.valuation({**no_location, 'sqft': 600})['estimates'] is None
    assert any(row['geography'] == 'county' for row in market.materialize())


def test_preserves_renovated_sale_valuations():
    preferred = {'estimates': {'low': 800_000, 'base': 930_000, 'high': 990_000},
                 'quality': 'Limited comparable evidence', 'comps': [{'id': 'original'}]}
    result = MarketSales([], NOW).valuation(BASE, preferred)
    assert result['tier'] == 1 and result['quality'] == 'Medium'
    assert result['estimates'] == preferred['estimates'] and result['comps'] == preferred['comps']


def test_regional_model_needs_earlier_validation_and_nearby_support():
    from datetime import timedelta

    import pytest
    pytest.importorskip('numpy')
    sales = []
    for i in range(190):
        area = 900 + (i % 8) * 125
        sales.append(sale(i, int(1_000_000 * (area / 1500) ** .75), sqft=area,
                          coordinates=[37.50 + (i % 10) * .003, -122.31],
                          sale_date=(NOW - timedelta(days=2 * i + 1)).isoformat()))
    model = MarketSales(sales, NOW)
    result = model.valuation(BASE, first_tier=6)
    assert result['tier'] == 6
    assert result['quality'] == 'Very low'
    assert result['statistics']['validation_count'] >= 20
    assert result['statistics']['median_ape'] < 10
    assert model.valuation({**BASE, 'coordinates': [38.9, -122.3]}, first_tier=6)['estimates'] is None
