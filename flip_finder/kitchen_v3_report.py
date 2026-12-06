"""Private technical and visual reports for the V3 kitchen run."""
from collections import Counter
from html import escape
from statistics import median
import base64
import json

from .classifier_snapshot import atomic_write
from .kitchen_v2_training import get_json, put_json


LABELS = {'modernity': 'Overall modernity', 'door': 'Cabinet door style', 'finish': 'Cabinet finish',
          'color': 'Cabinet color', 'counter': 'Countertop appearance', 'appliance': 'Appliance facade',
          'backsplash': 'Backsplash', 'floor': 'Flooring appearance'}


def json_block(value):
    return '```json\n' + json.dumps(value, indent=2) + '\n```\n'


def population(rows, kitchens):
    assessments = [kitchens.get(r['source_mls'], {}).get(r['mls_id'], {}) for r in rows]
    years = [r['year_built'] for r in rows if r.get('year_built')]
    return {'properties': len(rows), 'with_usable_visual_evidence': sum(bool(r.get('visual_evidence')) for r in assessments),
            'median_asking_price': round(median(r['current_ask'] for r in rows)) if rows else None,
            'median_year_built': median(years) if years else None,
            'counties': dict(Counter(r['county'] for r in rows)),
            'modernity': dict(Counter(r.get('features', {}).get('modernity', 'unavailable') for r in assessments))}


def top_size(count, percentile):
    return 1 + ((count - 1) * percentile) // 100 if count else 0


def active_comparison(rows, score_dir, kitchens):
    current = {(r['source_mls'], r['mls_id']): r for r in rows}
    ranks = {'V3': {key: r['rank'] for key, r in current.items()}}
    for model, file in [('V1', 'active.json'), ('V2', 'v2-active.json')]:
        ranks[model] = {(r['source_mls'], r['mls_id']): r['rank'] for r in
                        get_json(score_dir / file).get('scores', [])}
    common = set.intersection(*(set(result) for result in ranks.values()))
    sorted_rows = {name: sorted(common, key=result.__getitem__) for name, result in ranks.items()}
    result = {'shared_active_population': len(common), 'shared_population': population(
        [current[key] for key in common], kitchens), 'ranked_groups': {}}
    for pct in (5, 10, 25):
        top = {name: keys[:top_size(len(common), pct)] for name, keys in sorted_rows.items()}
        result['ranked_groups'][f'top_{pct}_percent'] = {
            **{name: population([current[key] for key in keys], kitchens) for name, keys in top.items()},
            'V3_overlap_with_V1': len(set(top['V3']) & set(top['V1'])),
            'V3_overlap_with_V2': len(set(top['V3']) & set(top['V2'])),
        }
    return result


def rank_text(score, count):
    percentile = 100 * (count - score['rank']) / (count - 1) if count > 1 else 100
    return f"{percentile:.1f} percentile · rank {score['rank']:,} / {count:,}"


def visual_report(output, score_dir, live_docs, kitchens):
    snapshots = {name: get_json(score_dir / file) for name, file in
                 [('V1', 'active.json'), ('V2', 'v2-active.json'), ('V3', 'v3-active.json')]}
    indexed = {name: {(r['source_mls'], r['mls_id']): r for r in snapshot.get('scores', [])}
               for name, snapshot in snapshots.items()}
    sections = []
    for name, snapshot in snapshots.items():
        cards = []
        top = sorted(indexed[name].items(), key=lambda item: item[1]['rank'])
        for key, _ in [item for item in top if item[0] in live_docs][:6]:
            source, listing = key
            current = live_docs[key]
            observation = kitchens.get(source, {}).get(listing, {})
            photos = []
            for n, digest in enumerate(observation.get('photos', []), 1):
                path = score_dir / 'v3-evidence' / f'{digest}.jpg'
                if path.is_file():
                    data = base64.b64encode(path.read_bytes()).decode()
                    photos.append(f'<img src="data:image/jpeg;base64,{data}" alt="Gemma evidence photo {n}" loading="lazy">')
            fields = ''.join(f'<dt>{escape(LABELS[k])}</dt><dd>{escape(v.title())}</dd>'
                             for k, v in observation.get('features', {}).items())
            ranks = ''.join(f'<li>{other} · {rank_text(scores[key], snapshots[other]["population"])}</li>'
                            for other, scores in indexed.items() if key in scores)
            figures = f'<div class="photos">{"".join(photos)}</div><dl>{fields}</dl>' if photos else '<p>Kitchen evidence unavailable.</p>'
            cards.append(f'<article><h3>{escape(current["address"] or listing)}</h3>'
                         f'<p>{escape(current["city"])} · ${current["current_ask"]:,.0f} asking</p>'
                         f'<ul>{ranks}</ul>{figures}</article>')
        stamp = escape(snapshot.get('as_of', 'No scores available'))
        status = ' · provisional' if name != 'V1' else ''
        body = ''.join(cards) if cards else '<p>No current listings with a saved score.</p>'
        sections.append(f'<section><h2>{name}{status}</h2><p>{stamp}</p><div class="cards">{body}</div></section>')
    html = ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<title>Private Flip Score comparison</title><style>'
            'body{font:16px system-ui;margin:auto;max-width:82rem;padding:2rem;background:#f5f4ee;color:#182923}'
            'section{margin:2rem 0}.cards{display:grid;gap:1rem;grid-template-columns:repeat(auto-fit,minmax(min(100%,22rem),1fr))}'
            'article{padding:1rem;background:white;border:1px solid #ddd9cf;border-radius:.4rem}h3{margin-top:0}'
            '.photos{display:grid;grid-template-columns:1fr 1fr;gap:.35rem}img{width:100%;aspect-ratio:4/3;object-fit:contain;background:#eee}'
            'dl{display:grid;grid-template-columns:1fr 1fr;gap:.25rem}dd{margin:0;font-weight:550}</style>'
            '<main><h1>Active Flip Score comparison</h1><p>Private MLS research. Rankings come from each saved model snapshot. '
            'Asking prices reflect the current inventory. Photos and extracted features show the Gemma V3 evidence where available. '
            'Percentiles describe ranking positions.</p>' + ''.join(sections) + '</main></html>')
    atomic_write(output / 'visual-comparison.html', lambda handle: handle.write(html.encode()))


def report(db, recipe, output, score_dir, rows, live_inventory):
    pending = get_json(output / 'experiment.json')
    progress = get_json(output / 'progress.json')
    coverage = {}
    features = {}
    provenance = {}
    for row in db.observations.find({'recipe': recipe}, {'role': 1, 'status': 1, 'features': 1,
                                    'provenance': 1, 'cache_hit': 1, 'attempts': 1}):
        role = row['role']
        counts = coverage.setdefault(role, Counter())
        counts[row['status']] += 1
        counts['cache_hits'] += bool(row.get('cache_hit'))
        counts['retries'] += max(0, row.get('attempts', 1) - 1)
        provenance.setdefault(role, Counter())[row['provenance']] += 1
        for field, value in row.get('features', {}).items():
            features.setdefault(role, {}).setdefault(field, Counter())[value] += 1
    kitchens = get_json(score_dir / 'v3-kitchens.json').get('listings', {})
    summaries = {'all_scored': population(rows, kitchens)}
    for pct in (5, 10, 25):
        # Match the UI's inclusive percentile threshold across the full score snapshot.
        size = top_size(len(rows), pct)
        summaries[f'top_{pct}_percent'] = population(rows[:size], kitchens)
    comparisons = active_comparison(rows, score_dir, kitchens)
    coverage_data = {'coverage': coverage, 'features': features, 'provenance': provenance,
                     'active': summaries, 'matched_active_comparison': comparisons,
                     'current_eligible_active_galleries': len(live_inventory)}
    put_json(output / 'coverage.json', coverage_data)
    cohort = {k: v for k, v in pending.items() if k not in (
        'all_held_out', 'held_out_with_kitchens', 'common_v2_holdout', 'largest_coefficients',
        'train_identities', 'test_identities')}
    parts = ['# Kitchen V3 technical report', f"Generated {progress.get('as_of', 'during refresh')}.",
             '## Extraction and feature coverage', json_block(coverage_data),
             '## Historical cohort and provenance',
             'Only observed outcomes enter the chronological split. Purchase galleries that appear as FlipDB resale evidence are excluded. '
             'Test parcels are held out of the training set. Current historical galleries and byte hashes establish identity. '
             'Historical pre-contract image bytes could not be independently verified. Results remain provisional.',
             'Ordinary purchases are selected from observed outcomes with existing kitchen labels. Properties without an observed follow-up '
             'transaction remain unlabeled. This measured cohort may differ from the full historical market. '
             'The gallery labels identify rooms. They do not identify separate kitchens at the same listing. '
             'The single-kitchen prompt assumes the selected photos show one kitchen.',
             json_block(cohort),
             '## Historical ranking and bias',
             'Average precision and retrieval metrics use the observed held-out labels. Bias measures include age, asking price, '
             'price per square foot, within-city and price-band correlation, and the county composition of top results.',
             json_block({k: pending[k] for k in ('all_held_out', 'held_out_with_kitchens', 'common_v2_holdout',
                                                'largest_coefficients') if k in pending}),
             '## Active rankings',
             'V3 uses the frozen model with unknown visual inputs when current kitchen evidence is unavailable. Rankings use each model’s full '
             'scored inventory. V1 and V2 snapshots keep their original dates and populations. The private visual report shows current asking '
             'prices and V3 kitchen evidence for representative properties still active when this report ran.',
             'The common active cohort reranks properties scored by all three models. Its top groups compare dated-kitchen prevalence, '
             'asking price, age, county composition, and ranking overlap. Modernity comes from Gemma. These are screening characteristics.',
             json_block({'full_v3_population': summaries, 'common_population': comparisons})]
    atomic_write(output / 'technical-report.md', lambda handle: handle.write(('\n\n'.join(parts) + '\n').encode()))
    visual_report(output, score_dir, live_inventory, kitchens)
