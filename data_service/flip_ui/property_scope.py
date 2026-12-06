"""Property-level condition coverage and deterministic renovation scenario pricing."""
from collections import Counter
from json import loads
from pathlib import Path
import re

from buyer_investment import calculate

VERSION = 'property-renovation-1'
GROUPS = {
    'kitchen': ('kitchen',),
    'bath': ('bathrooms', 'plumbing'),
    'interior': ('flooring', 'interior_surfaces', 'lighting', 'openings'),
    'exterior': ('exterior', 'roof', 'hvac'),
}
AREAS = {
    'kitchen': ('Kitchen', ('cabinet_tuneup', 'kitchen_finish_refresh', 'kitchen_in_place_renewal')),
    'bathrooms': ('All bathrooms', ('bath_sealant', 'powder_refresh', 'bath_finish_refresh', 'bath_in_place_renewal')),
    'plumbing': ('Plumbing fixtures', ('fixture_plumbing',)),
    'flooring': ('Flooring', ('floor_recoat', 'floor_lvp')),
    'interior_surfaces': ('Paint, drywall, doors and trim', ('interior_touchup', 'interior_repaint')),
    'lighting': ('Lighting and electrical fixtures', ('fixture_lighting',)),
    'openings': ('Windows and exterior doors', ('opening_service', 'opening_replacement')),
    'exterior': ('Exterior and landscaping', ('exterior_tidy', 'exterior_finish')),
    'roof': ('Roof', ()),
    'hvac': ('HVAC', ()),
    'construction': ('Construction, demolition, disposal and permits', ()),
}
STATUSES = {'keep': 'No work indicated in visible areas', 'work': 'Work recommended',
            'inspect': 'Professional inspection required', 'unknown': 'Insufficient evidence'}
SCENARIOS = {
    'light': 'Light cosmetic refresh', 'standard': 'Standard flip renovation', 'major': 'Major renovation',
}
# Standard finish upgrades are elective alternatives to observed light work.
STANDARD = {'cabinet_tuneup': 'kitchen_finish_refresh', 'bath_sealant': 'bath_finish_refresh',
            'interior_touchup': 'interior_repaint'}
LIGHT = {'kitchen_finish_refresh': 'cabinet_tuneup', 'kitchen_in_place_renewal': 'cabinet_tuneup',
         'bath_finish_refresh': 'bath_sealant', 'bath_in_place_renewal': 'bath_sealant',
         'interior_repaint': 'interior_touchup', 'exterior_finish': 'exterior_tidy'}
MAJOR = {'kitchen_in_place_renewal', 'bath_in_place_renewal', 'opening_replacement'}
LIGHT_WORK = {*LIGHT.values(), 'powder_refresh', 'fixture_plumbing', 'fixture_lighting', 'floor_recoat',
              'opening_service'}
INSPECT = ('roof', 'hvac')


def scope_catalog():
    return loads(Path(__file__).with_name('renovation_catalog.json').read_text())['property_scope']


def parse_areas(payload, areas, photos):
    if not isinstance(payload, dict):
        raise ValueError('Expected a condition object')
    findings = {}
    for key in areas:
        row = payload.get(key)
        if not isinstance(row, list) or len(row) != 4:
            continue
        status, task, photo, note = row
        if (status not in STATUSES or type(photo) is not int or not isinstance(note, str)
                or not 3 <= len(note.strip()) <= 240):
            continue
        if status in ('keep', 'work') and not 1 <= photo <= len(photos):
            continue
        if status == 'work' and task not in AREAS[key][1]:
            continue
        findings[key] = {'status': status, 'task': task if status == 'work' else None, 'note': note.strip(),
                         'photo': photos[photo-1] if 1 <= photo <= len(photos) else None}
    return findings


def complete_coverage(findings, baths, bath_angles, common_area):
    result = dict(findings)
    for area in AREAS:
        if area not in result:
            result[area] = dict(status='unknown', task=None, note='No conclusive view for this category.', photo=None)
    for area in INSPECT:
        result[area] = {**result[area], 'status': 'inspect', 'task': None,
                        'note': f"{result[area]['note']} Verify remaining service life and condition on site."}
    result['construction'] = dict(status='inspect', task=None, photo=None,
        note='Confirm construction scope, existing permits and any project approvals before bidding.')
    result['plumbing']['inspection_note'] = 'Inspect concealed supply, drains and water-heater installation.'
    result['lighting']['inspection_note'] = 'Verify electrical panel, concealed wiring and any required permits.'
    if not bath_angles or (baths is None or baths > 1):
        result['bathrooms'] = {**result['bathrooms'], 'coverage_gap': True,
            'coverage_note': 'The photos do not establish the condition of every bathroom in the MLS count.'}
        result['plumbing'] = {**result['plumbing'], 'coverage_gap': True,
            'coverage_note': 'Fixture and concealed plumbing conditions across all rooms remain unverified.'}
    if common_area:
        for area in ('exterior', 'roof', 'openings'):
            result[area] = {**result[area], 'status': 'inspect', 'task': None,
                            'note': 'Confirm unit and common-area responsibilities with the HOA.'}
    return result


def verify_claims(findings):
    """Turn diagnoses inferred from surface appearance into inspection items."""
    operation = re.compile(r'\bfunctional(?: condition)?\b|\boperat(?:es|ional)\b', re.I)
    verified = {}
    for area, row in findings.items():
        note = row['note']
        if re.search(r'\b(?:mold|mildew|active leak|wood rot|asbestos|structural damage|ensure integrity)\b', note, re.I):
            verified[area] = {**row, 'status': 'inspect', 'task': None,
                              'note': 'An appearance concern was flagged. Verify the material, cause and extent on site.'}
        elif operation.search(note):
            visible = [sentence for sentence in re.split(r'(?<=[.!?])\s+', note) if not operation.search(sentence)]
            verified[area] = {**row, 'note': ' '.join([*visible, 'Verify operation on site.'])}
        else:
            verified[area] = row
    return verified


def quantities(code, facts):
    size, baths = facts.get('sqft'), facts.get('baths')
    if code in ('floor_recoat', 'floor_lvp'):
        return (round(size * .65) if size else None, 'Assumption · 65% of MLS living area')
    if code == 'interior_repaint':
        return (size, 'MLS living area proxy for whole-interior paint')
    if code == 'interior_touchup':
        return (round(size * .25) if size else None, 'Assumption · 25% of MLS living area')
    if code in ('bath_finish_refresh', 'bath_in_place_renewal'):
        return (max(1, int(baths)) if baths else None, 'Allowance for each MLS full bathroom')
    if code == 'fixture_lighting':
        return (max(1, round(size / 280)) if size else None, 'Assumption · one fixture per 280 sq ft')
    return (1, 'One observed area or fixture allowance')


def plan_price(findings, facts, catalog, plan):
    priced, allowances, unresolved = [], [], []
    work_rows = []
    for area, row in findings.items():
        label = AREAS[area][0]
        if row['status'] in ('unknown', 'inspect') or row.get('coverage_gap'):
            unresolved.append({'area': label, 'note': row.get('coverage_note') or row['note']})
        if row.get('inspection_note'):
            unresolved.append({'area': label, 'note': row['inspection_note']})
        work_rows.extend((area, detail) for detail in row.get('bath_rooms', (row,)))
    bath_tasks = [row['task'] for area, row in work_rows if area == 'bathrooms' and row.get('task')]
    for area, row in work_rows:
        label = row.get('room_label') or AREAS[area][0]
        task = row.get('task')
        if row['status'] != 'work' or not task:
            continue
        if task in MAJOR and plan == 'light':
            unresolved.append({'area': label, 'note': 'Visible condition may require larger work. Confirm the scope at inspection.'})
            continue
        chosen = LIGHT.get(task, task) if plan == 'light' else STANDARD.get(task, task)
        if plan == 'light' and chosen in {'floor_lvp', 'opening_replacement'}:
            unresolved.append({'area': label, 'note': 'Replacement is outside a light cosmetic scope.'})
            continue
        if area == 'plumbing':
            bath_choices = [LIGHT.get(code, code) if plan == 'light' else STANDARD.get(code, code)
                            for code in bath_tasks]
            if {'bath_finish_refresh', 'bath_in_place_renewal'} & set(bath_choices):
                continue
        entry = catalog['rates'][chosen]
        qty, basis = (1, 'One visually distinct ' + row['room_label'].lower()) if row.get('room_label') else quantities(chosen, facts)
        if not qty:
            unresolved.append({'area': label, 'note': 'Quantity needs a site measurement.'})
            continue
        line = {'task': entry['label'], 'code': chosen, 'observation': row['note'], 'unit': entry['unit'],
                'room_label': row.get('room_label'),
                'qty': qty, 'quantity_basis': basis, 'source': entry['source'],
                'inclusions': entry['inclusions'],
                **{band: round(qty * value) for band, value in zip(('low', 'base', 'high'), entry['rates'])}}
        if chosen == task and basis.startswith('One observed') and not entry.get('bundle'):
            priced.append(line)
        else:
            allowances.append(line)

    lines = priced + allowances
    if lines:
        if any(catalog['rates'][line['code']].get('removal') for line in lines):
            allowances.append(project_line(catalog, 'disposal', catalog['project_costs']['disposal']['rates'],
                                            'Shared protection, site cleanup and haul-away'))
        if plan != 'light' and (len(lines) > 1 or any(line['code'] in MAJOR for line in lines)):
            trade_cost = [sum(item[key] for item in lines) for key in ('low', 'base', 'high')]
            rates = catalog['project_costs']['coordination']['rates']
            allowances.append(project_line(catalog, 'coordination', tuple(round(x * f) for x, f in zip(trade_cost, rates)),
                                            '8–18% of direct trade scope for project coordination and overhead'))
        if plan != 'light' and any(catalog['rates'][line['code']].get('permit') for line in lines):
            allowances.append(project_line(catalog, 'permits', catalog['project_costs']['permits']['rates'],
                                            'Planning allowance pending jurisdiction, permitted scope and fees'))
    total = {band: sum(item[band] for item in priced + allowances) if priced or allowances else None
             for band in ('low','base','high')}
    return {'id': plan, 'label': SCENARIOS[plan], 'priced': priced, 'allowances': allowances,
            'unresolved': unresolved, 'partial': bool(unresolved), **total}


def project_line(catalog, code, values, basis):
    entry = catalog['project_costs'][code]
    return {'task': entry['label'], 'code': code, 'unit': 'project', 'qty': 1, 'quantity_basis': basis,
            'source': entry['source'], **dict(zip(('low', 'base', 'high'), values))}


def make_plans(findings, facts, catalog):
    tasks = {detail.get('task') for row in findings.values() for detail in row.get('bath_rooms',(row,))}
    major = len(tasks & MAJOR) >= 2 or ('floor_lvp' in tasks and bool(tasks & MAJOR))
    plans = [plan_price(findings, facts, catalog, key) for key in ('light', 'standard')]
    plans.append(plan_price(findings, facts, catalog, 'major') if major else
                 {'id': 'major', 'label': SCENARIOS['major'],
                  'unavailable': 'The photos do not justify a major renovation scope.'})
    medium = (tasks - {None}) - LIGHT_WORK
    recommendation = 'major' if major else 'standard' if medium else 'light'
    return plans, recommendation


def comp_alignment(findings, arv, plan):
    if not arv.get('estimates'):
        return 'No supported ARV is available.'
    required = Counter()
    comps = [row for row in arv.get('comps', ()) if not row.get('market_check')]
    mapping = {'kitchen': 'kitchen', 'bath': 'bathrooms', 'living': 'interior_surfaces'}
    for comp in comps:
        evidence = comp.get('remarks', {})
        areas = set(evidence.get('areas', ()))
        if evidence.get('broad'):
            areas.update(mapping)
        areas.update(area for area, visual in comp.get('visuals', {}).items()
                     if visual.get('condition') == 'updated')
        required.update(mapping[area] for area in areas if area in mapping)
    targets = {area for area, n in required.items() if n >= max(1, (len(comps)+1)//2)}
    if not targets:
        return 'The comparable sales do not establish a concrete finish target.'
    codes = {line['code'] for line in plan['priced'] + plan['allowances']}
    finish = {'kitchen': {'kitchen_finish_refresh', 'kitchen_in_place_renewal'},
              'bathrooms': {'bath_finish_refresh', 'bath_in_place_renewal'},
              'interior_surfaces': {'interior_repaint'}}
    missing = []
    for area in sorted(targets):
        finding = findings[area]
        if bath_rooms := finding.get('bath_rooms'):
            covered = {line.get('room_label') for line in plan['priced'] + plan['allowances']
                       if line['code'] in finish[area]}
            matched = all(existing_finish_matches(room) or room['room_label'] in covered for room in bath_rooms)
        else:
            matched = existing_finish_matches(finding) or bool(codes & finish[area])
        if finding.get('coverage_gap') or not matched:
            missing.append(AREAS[area][0])
    if missing:
        return 'Comparable finish is not established for ' + ', '.join(missing).lower() + '.'
    if plan['partial']:
        return 'Visible finish may align. Inspection and unresolved costs still prevent a default ROI projection.'
    return None


def existing_finish_matches(finding):
    text = finding['note'].casefold()
    return bool(finding['status'] == 'keep' and finding.get('photo')
                and re.search(r'\b(?:updated|contemporary|modern|new-looking|refinished)\b', text)
                and not re.search(r'\b(?:dated|worn|older|original|insufficient)\b', text))


def financial_cases(plan, assumptions, arv, blocker):
    cases = {}
    for name, cost, resale in (('Conservative', 'high', 'low'), ('Base', 'base', 'base'),
                               ('Optimistic', 'low', 'high')):
        estimate = (arv.get('estimates') or {}).get(resale)
        inputs = {'renovation': plan[cost], 'resale': estimate if not blocker else None}
        sensitivity = (calculate({**assumptions, **inputs, 'resale': estimate})
                       if estimate and plan[cost] is not None else None)
        cases[name] = {'inputs': inputs, 'result': sensitivity if not blocker else None,
                       'unchanged_arv_sensitivity': sensitivity}
    return cases
