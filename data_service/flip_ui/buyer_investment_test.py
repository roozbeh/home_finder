from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from buyer_investment import DEFAULTS, VERSION, calculate, investment_projection, read_pilot_snapshot, score_card
from investment_evidence import estimate_resale, load_catalog, price_scope


def test_shared_ledger_reconciles_screenshot_and_bid_limits():
    inputs = {**DEFAULTS, 'purchase': 460_000, 'resale': 545_000, 'renovation': 50_000,
              'loan_percent': 100, 'insurance_monthly': 0, 'utilities_monthly': 0,
              'contingency_percent': 0, 'hoa_monthly': 0}
    result = calculate(inputs)
    assert result['total_cost'] == 592_575
    assert result['result'] == -47_575
    assert round(result['roi'], 4) == -.0803
    assert result['break_even'] == 416_848
    assert result['target_offer'] == 371_496
    assert sum(line['amount'] or 0 for line in result['ledger']) == result['total_cost']
    for metric, target in [('break_even', 0), ('target_offer', inputs['target'])]:
        at_ceiling = calculate({**inputs, 'purchase': result[metric]})
        above = calculate({**inputs, 'purchase': result[metric] + 1})
        assert inputs['resale'] * at_ceiling['roi'] / (1 + at_ceiling['roi']) >= target
        assert inputs['resale'] * above['roi'] / (1 + above['roi']) < target


def test_costs_use_financed_amount_months_hoa_and_contingency():
    inputs = {**DEFAULTS, 'purchase': 800_000, 'resale': 1_000_000, 'renovation': 40_000,
              'loan_percent': 75, 'interest_percent': 12, 'points_percent': 2,
              'months': 6, 'hoa_monthly': 400}
    result = calculate(inputs)
    ledger = {line['label']: line['amount'] for line in result['ledger']}
    assert ledger['Acquisition loan interest'] == 48_000
    assert ledger['Property tax'] == 4400
    assert ledger['Insurance'] == 1500
    assert ledger['Utilities'] == 2100
    assert ledger['HOA'] == 2400
    assert ledger['Contingency'] == 4000
    missing = calculate({**inputs, 'hoa_monthly': ''})
    assert missing['incomplete'] and missing['result'] - result['result'] == 2400


def test_bundles_and_unpriced_or_hoa_work():
    tasks = [dict(task=task, requires_inspection=inspect, scope_verified=True) for task, inspect in (
        ('full_kitchen', False), ('paint_cabinets', False), ('replace_countertops', False),
        ('replace_vanity', True), ('paint_exterior', False))]
    budget = price_scope(tasks, load_catalog(), partial=False, common_area=True)
    assert [item['id'] for item in budget['items']] == ['full_kitchen']
    assert (budget['low'], budget['base'], budget['high']) == (30000, 49000, 78000)
    assert budget['partial']
    assert price_scope([], load_catalog(), partial=True, common_area=False)['base'] is None


def test_finish_match_needs_three_distinct_recent_sales():
    subject = dict(id='s', property_type='detached', coordinates=[37.4, -122.1],
                   sqft=1100, beds=3, baths=2, year=1970)
    candidates = [
        {**subject, 'id': str(i), 'parcel_id': str(i), 'price': 1_000_000 + 25_000*i,
         'sale_date': '2026-11-01', 'finish': 'updated' if i else None}
        for i in range(4)
    ]
    as_of = date(2026, 12, 1)
    assert estimate_resale(subject, candidates[:3], as_of)['estimates'] is None
    estimate = estimate_resale(subject, candidates, as_of)
    assert estimate['estimates'] == {'low': 1_025_000, 'base': 1_050_000, 'high': 1_075_000}
    candidates[1]['sale_date'] = '2027-01-01'
    assert estimate_resale(subject, candidates, as_of)['estimates'] is None


def test_snapshot_replacement_and_versions_are_checked():
    with TemporaryDirectory() as root:
        path = Path(root) / 'snapshot.json'
        snapshot = {'version': 1, 'listings': {'opaque': {'gallery': 'gallery', 'subject': 'subject',
                    'financial_version': VERSION, 'inputs': {**DEFAULTS, 'resale': 600_000,
                                                            'renovation': 20000}}}}
        path.write_text(json.dumps(snapshot))
        saved = read_pilot_snapshot(path)
        home = dict(id='opaque', price=400_000)
        assert investment_projection(saved, home, 'gallery', 'subject')['result']['asking'] == 400_000
        assert not investment_projection(saved, home, 'different', 'subject')
        assert not investment_projection(saved, home, 'gallery', 'different')
        snapshot['listings']['opaque']['financial_version'] = 'outdated'
        replacement = path.with_suffix('.next')
        replacement.write_text(json.dumps(snapshot))
        replacement.replace(path)
        assert not investment_projection(read_pilot_snapshot(path), home, 'gallery', 'subject')


def test_v3_rank_and_kitchen_permissions_are_independent():
    snapshot = {'population': 101, 'listings': {'SRC': {'id': {'rank': 5, 'modernity': 'dated', 'gallery': 'a'}}}}
    grants = {'facts', 'flip_potential', 'kitchen_type', 'media'}
    assert score_card(snapshot, 'SRC', 'id', grants, 'a') == {
        'percentile': 96, 'rank': 5, 'population': 101, 'band': 'Top 5%', 'kitchen': 'Dated'}
    assert 'kitchen' not in score_card(snapshot, 'SRC', 'id', grants, 'other')
    assert score_card(snapshot, 'SRC', 'missing', grants, 'a') == {}
    assert score_card(snapshot, 'SRC', 'id', {'media', 'facts'}, 'a') == {}


def test_divergent_resale_evidence_is_visible_without_default_arv():
    subject = dict(id='s', property_type='condo', coordinates=[37.4, -122.1], sqft=1100)
    candidates = [
        {**subject, 'id': str(i), 'parcel_id': str(i), 'price': price,
         'sale_date': '2026-11-01', 'finish': 'updated'}
        for i, price in enumerate((500_000, 1_000_000, 1_100_000))
    ]
    value = estimate_resale(subject, candidates, date(2026, 12, 1))
    assert len(value['comps']) == 3
    assert value['estimates'] is None
    assert 'vary widely' in value['limitation']


def test_saved_gallery_labels_invalidate_renovation_evidence():
    from buyer_investment import room_gallery_fingerprint

    doc = {'gallery_photo_labels': [{'photo_id': 'a', 'category': 'bedroom'},
                                   {'photo_id': 'b', 'category': 'bathroom'}]}
    before = room_gallery_fingerprint(doc, 'same-gallery')
    doc['gallery_photo_labels'].reverse()
    assert before == room_gallery_fingerprint(doc, 'same-gallery')
    doc['gallery_photo_labels'][0]['category'] = 'laundry'
    assert before != room_gallery_fingerprint(doc, 'same-gallery')


def test_pricing_preserves_inspection_and_scope_uncertainty():
    tasks = [dict(task='cosmetic_bath', requires_inspection=False, observation='Fresh sealant or grout cleaning'),
             dict(task='refinish_hardwood', requires_inspection=False, observation='Visible wood-like flooring'),
             dict(task='replace_vanity', requires_inspection=False, observation='Dated visible vanity')]
    budget = price_scope(tasks, load_catalog(), partial=False, common_area=False)
    assert [line['id'] for line in budget['items']] == ['replace_vanity']
    assert len(budget['unpriced']) == 2
    assert budget['partial']


def test_additional_allowance_changes_every_financial_outcome_with_contingency():
    inputs = {**DEFAULTS, 'purchase': 885_000, 'resale': 1_170_000, 'renovation': 8_500}
    baseline = calculate(inputs)
    result = calculate({**inputs, 'additional_renovation': 25_000})
    lines = {line['label']: line['amount'] for line in result['ledger']}
    assert lines['Additional renovation allowance'] == 25_000
    assert lines['Selected renovation work'] == 8_500
    assert lines['Contingency'] == 3_350
    assert result['result'] == baseline['result'] - 27_500
    assert result['total_cost'] == baseline['total_cost'] + 27_500
    assert result['roi'] < baseline['roi']
    assert result['break_even'] < baseline['break_even']
    assert result['target_offer'] < baseline['target_offer']


def test_reference_sensitivity_preserves_comparable_bands_and_missing_costs():
    import pytest
    from buyer_investment import reference_bands, reference_calculations

    scope = {'plans': [{'id': 'standard', 'low': 5_000, 'base': 8_500, 'high': 12_000},
                       {'id': 'unpriced', 'low': None, 'base': None, 'high': None}]}
    arv = {'low': 1_100_000, 'base': 1_170_000, 'high': 1_240_000}
    bands = reference_bands(arv, scope)
    inputs = {**DEFAULTS, 'purchase': 885_000, 'resale': '', 'renovation': '', 'additional_renovation': 50_000}
    results = reference_calculations(inputs, bands['standard'])
    assert [row['resale'] for row in results.values()] == [1_100_000, 1_170_000, 1_240_000]
    assert results['Conservative']['result'] < results['Base']['result'] < results['Optimistic']['result']
    assert all(row is None for row in reference_calculations(inputs, bands['unpriced']).values())
    fallback = reference_calculations(inputs, bands['unpriced'], True)['Base']
    assert fallback['result'] == calculate({**inputs, 'resale': arv['base'], 'renovation': 0})['result']
    assert reference_bands(None, scope) == {}
    with pytest.raises(ValueError):
        reference_calculations(inputs, {})
    with pytest.raises(ValueError):
        reference_calculations({**inputs, 'additional_renovation': -1}, bands['standard'])


def test_underwriting_policy_uses_standard_scope_and_floors_without_changing_scope():
    from buyer_investment import recommendation_projection

    for priced, expected, allowance in [(None, 100_000, 100_000), (8_500, 100_000, 91_500),
                                        (45_000, 100_000, 55_000), (115_000, 115_000, 0)]:
        plans = [
            {'id': 'light', 'label': 'Light', 'low': 1, 'base': 20, 'high': 30},
            {'id': 'standard', 'label': 'Standard', 'low': priced, 'base': priced, 'high': priced},
        ]
        saved = {'inputs': {**DEFAULTS, 'hoa_monthly': 0}, 'scope': {'recommended': 'light', 'plans': plans},
                 'arv_range': {'low': 900_000, 'base': 1_170_000, 'high': 1_335_000}}
        model = recommendation_projection(saved, 885_000)
        assert model['plan'] == 'standard' and model['inputs']['target'] == 50_000
        assert model['inputs']['renovation'] == expected
        assert model['result']['allowance'] == allowance
        assert model['result']['costs'][3]['amount'] == expected // 10
        assert plans[1]['base'] == priced
        configured = recommendation_projection(saved, 885_000, minimum=120_000, target=65_000)
        assert configured['minimum'] == configured['inputs']['renovation'] == 120_000
        assert configured['result']['target'] == 65_000


def test_recommendation_rounding_break_even_and_ledger_purchase_basis():
    from buyer_investment import recommendation_calculation

    inputs = {**DEFAULTS, 'purchase': 800_000, 'resale': 1_170_000, 'renovation': 100_000, 'hoa_monthly': 0}
    at_asking = recommendation_calculation(inputs, 885_000, 8_500)
    assert at_asking['offer'] == 854_000
    assert at_asking['exact_offer'] == 854_597
    assert at_asking['offer'] < at_asking['break_even'] == 900_644
    assert at_asking['ledger_price'] == 885_000 == at_asking['asking']
    assert at_asking['result'] == 16_987
    at_offer = recommendation_calculation(inputs, 885_000, 8_500, 'recommended')
    assert at_offer['ledger_price'] == at_asking['offer']
    assert at_offer['ledger_profit'] >= inputs['target']
    assert at_offer['result'] == at_asking['result']
    assert at_offer['total_cost'] == sum(line['amount'] or 0 for line in at_offer['costs'])
    assert recommendation_calculation(inputs, 885_000, 8_500, 'entered')['ledger_price'] == 800_000
    for key, target in [('break_even', 0), ('exact_offer', 50_000)]:
        ceiling = at_asking[key]
        assert recommendation_calculation(inputs, ceiling, 8_500)['result'] >= target
        assert recommendation_calculation(inputs, ceiling + 1, 8_500)['result'] <= target


def test_recommendation_manual_budget_and_negative_or_unattainable_returns():
    from buyer_investment import recommendation_calculation, recommendation_projection

    inputs = {**DEFAULTS, 'purchase': 900_000, 'resale': 700_000, 'renovation': 5_000, 'hoa_monthly': 0}
    manual = recommendation_calculation(inputs, 900_000, 8_500)
    assert manual['renovation'] == 5_000 and manual['allowance'] == 0 and manual['priced_scope'] == 8_500
    assert manual['result'] < 0 and manual['roi'] < 0
    assert manual['costs'][3]['amount'] == 500
    infeasible = recommendation_calculation({**inputs, 'resale': 40_000}, 900_000, 8_500, 'recommended')
    assert infeasible['offer'] is None and infeasible['break_even'] > 0
    assert infeasible['ledger_price'] is None
    manual_only = recommendation_projection({}, 900_000)
    assert manual_only['inputs']['resale'] is None and manual_only['result'] is None
