"""Atomic, private progress and representative visual evidence for the V2 worker."""
from collections import Counter
from hashlib import sha256
from html import escape
from pathlib import Path
import base64
import json

from flip_finder.classifier_snapshot import atomic_write
from kitchen_backfill_v2 import FIELDS, now, write


def read(path):
    return json.loads(path.read_text()) if path.exists() else {}


def replace_text(path, text):
    atomic_write(path, lambda handle: handle.write(text.encode()))


def progress_report(db, plan, output, *, rate=None, refresh_visual=False):
    state = read(output / 'progress.json')
    if rate is None:
        rate = state.get('photos_per_minute', 0)
    projections = {'source': 1, 'stage': 1, 'status': 1, 'photos_found': 1, 'stats': 1,
                   'features': 1, 'provenance.timing': 1}
    all_rows = db.listings.find({'_id': {'$in': [task['key'] for task in plan['tasks']]}}, projections)
    stages = {k: Counter() for k in plan['summary']['stages']}
    dispositions, timing = Counter(), Counter()
    distributions = {field: Counter() for field in (*FIELDS, 'counter_surface')}
    for row in all_rows:
        k = row['stage']
        stages[k][row['status']] += 1
        stages[k]['photo_refs_seen'] += row['photos_found']
        stages[k].update(row.get('stats', {}))
        dispositions[row['status']] += 1
        timing[row['provenance']['timing']] += 1
        for field, attribute in row['features'].items():
            distributions[field][attribute['state'] if attribute['state'] != 'agrees' else attribute['value']] += 1
    done = dispositions['complete'] + dispositions['finished_with_errors']
    estimated = plan['summary']['estimated_photos']
    photos_ok = sum(counts['ok'] for counts in stages.values())
    refs_seen = sum(counts['photo_refs_seen'] for counts in stages.values())
    remaining = 0
    if done < len(plan['tasks']):
        remaining = max(0, estimated - refs_seen) + sum(
            counts['media_unavailable'] + counts['inference_failed']
            for counts in stages.values() if counts['retry']
        )
    rate_used = rate if rate > 0 else 27.6
    status = {'as_of': now().isoformat(), 'recipe': plan['recipe'], 'listings_done': done,
              'listings_pending': len(plan['tasks']) - done, 'photos_ok': photos_ok, 'estimated_photos': estimated,
              'unique_cached_images': db.photo_cache.count_documents({'recipe': plan['recipe']}),
              'remaining_hours': remaining / rate_used / 60,
              'photos_per_minute': rate, 'stages': {stage: dict(counts) for stage, counts in stages.items()},
              'distributions': {field: dict(counts) for field, counts in distributions.items()},
              'timing': dict(timing)}
    write(output / 'progress.json', status)
    experiment = read(output / 'experiment.json')
    compare = read(output / 'active-comparison.json')
    lines = ['# Kitchen feature backfill and V2 experiment', '',
             f"Updated {status['as_of']}.", '',
             f"**Backfill** {done:,} of {len(plan['tasks']):,} listings finished. {photos_ok:,} successful photo observations. "
             f"Initial inventory estimate {estimated:,} kitchen photo references.", '',
             f"Last pass {rate:.1f} references/minute including cache hits and downloads. "
             f"Estimated processing time remaining {status['remaining_hours']:.1f} hours, plus any scheduled retry waits.", '',
             '| Stage | Listings planned | Photos planned | Listings finished | In retry | Photos OK | Cache hits | Media failures | Inference failures |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for stage, p in plan['summary']['stages'].items():
        s = stages[stage]
        lines.append(f"| {stage} | {p['listings']} | {p['photos']} | {s['complete'] + s['finished_with_errors']} | "
                     f"{s['retry']} | {s['ok']} | {s['cache']} | {s['media_unavailable']} | {s['inference_failed']} |")
    lines += ['', f"Frozen recipe digest `{plan['recipe']}`. Current gallery provenance counts {dict(timing)}.",
              '', '## Feature distributions', '',
              '| Feature | Listing observations by category or state |', '| --- | --- |']
    for field, dist in distributions.items():
        lines.append(f"| {field.replace('_', ' ').title()} | "
                     + ', '.join(f'{value} {n}' for value, n in dist.most_common()) + ' |')
    lines += ['', 'Distinct image hashes each vote once. Conflicting known values are retained and aggregate to unknown. '
              'The benchmark had agreement on cabinet finish and color, and flooring when visible. Modernity remains optional. '
              'Wear and subjective quality are excluded from training.', '',
              '## Historical evaluation', '',
              'The target is at least 30% gross resale markup within 365 days. Unknown outcomes remain unlabeled. '
              'Resale galleries are retrospective evidence. Current historical galleries lack verified pre-contract image bytes. '
              'A matching stable photo identity or older gallery date alone cannot establish when those pixels were available.', '',
              f"Experiment status **{experiment.get('status', 'waiting for historical extraction')}**. "
              f"{experiment.get('reason', '')}",
              f"Planned known-outcome cohort counts before photo filtering. Train {plan['summary']['train_potential']}, "
              f"test {plan['summary']['test_potential']}.", '',
              f"Predeclared date cutoff {plan['summary'].get('cutoff', 'pending')}. Selected date maximizes the smaller class "
              "count across the potential train and test splits before looking at model performance.",
              f"Ordinary room discovery covers {plan['summary'].get('ordinary_room_discovery_listings', 0)} targeted listings, "
              f"with up to {plan['summary'].get('ordinary_room_references_upper_bound', 0)} gallery references.", '']
    if experiment.get('results'):
        lines += ['Matched historical test populations. The structured baseline uses the V1 recipe refit before the cutoff. '
                  'The existing frozen V1 model includes later outcomes and is used for active comparison.', '',
                  '| Variant | Average precision | AP change vs structured | Top-25 hits | Within-market correlation with asking $/sqft | Score correlation with year built |',
                  '| --- | ---: | ---: | ---: | ---: | ---: |']
        baseline_ap = experiment['results']['structured']['ranking']['average_precision']
        for name, metric in experiment['results'].items():
            p = metric['ranking']
            top = p['top_k'].get('25', {}).get('hits', '—')
            within = metric['bias'].get('within_market_price_spearman')
            year = metric['bias'].get('year_built_spearman')
            lines.append(f"| {name} | {p['average_precision']:.3f} | {p['average_precision'] - baseline_ap:+.3f} | {top} | "
                         f"{within if within is not None else '—'} | {year if year is not None else '—'} |")
        lines += ['', f"Training cases {experiment['train']}, test cases {experiment['test']}. "
                  f"Cheapest-per-square-foot baseline AP {experiment['cheap_baseline_ap']:.3f}. "
                  'The markup target provides no direct ground truth for renovation work or net profit.', '',
                  'Largest signed logistic coefficients by absolute value are descriptive effects on this small cohort.', '']
        for name, metric in experiment['results'].items():
            coefficients = list(metric['largest_coefficients'].items())[:5]
            formatted = ', '.join(f'{field} {weight:+.2f}' for field, weight in coefficients)
            lines.append(f'- {name}: {formatted}.')
        lines.append('')
    lines += ['## Active comparison', '', 'V1 remains the default.']
    if compare:
        lines += ['', f"Both ranks use the same {compare['common_population']:,} active properties from "
                  f"{compare['v1_full_population']:,} eligible V1 candidates. The top 25 share "
                  f"{compare['top_25_overlap']} properties.", '',
                  '| Rank | V1 | Provisional V2 |', '| ---: | --- | --- |']
        for rank, (a, b) in enumerate(zip(compare['v1_top'], compare['v2_top']), 1):
            lines.append(f"| {rank} | {a['mls_id']} · {a['city']} · ${a['current_ask']:,.0f} | "
                         f"{b['mls_id']} · {b['city']} · ${b['current_ask']:,.0f} |")
        lines += ['', '| Version | Top-25 median asking price | Median year built | County mix |',
                  '| --- | ---: | ---: | --- |']
        for name, quality in compare['bias'].items():
            lines.append(f"| {name} | ${quality['top_25_median_ask']:,} | {quality['top_25_median_year']} | "
                         f"{quality['top_25_counties']} |")
    else:
        lines += ['', 'Provisional active scores appear after the training gate and the active pass.']
    lines += ['', 'The next validation needs an independently timestamped archive of purchase-side photo bytes plus '
              'verified listing-time structured inputs. Compare prospective rankings within the same market and price ranges.', '']
    replace_text(output / 'report.md', '\n'.join(lines))
    if refresh_visual:
        visual_report(output, status)
    return status


def visual_report(output, status):
    benchmark_root = Path('output/kitchen-features')
    data = read(benchmark_root / 'extraction-results.json')
    benchmark = next((r for r in data.get('runs', []) if r['config']['stage'] == 'comparison'
                      and r['config']['model'] == 'gemma4:e2b'), None)
    predictions = {r['id']: r['values'] for r in benchmark['results']} if benchmark else {}
    cards = []
    for group in ('purchase', 'resale', 'active'):
        selected = [p for p in data.get('panel', []) if p['role'] == group][:2]
        for photo in selected:
            path = (benchmark_root / photo['cached_jpeg']).resolve()
            cache = Path('output/kitchen-v2-eval/photos').resolve()
            if path.parent != cache or not path.is_file():
                continue
            jpeg = path.read_bytes()
            if sha256(jpeg).hexdigest() != photo['sha256']:
                continue
            rows = ''.join(f'<tr><th scope="row">{escape(k.replace("_", " ").title())}</th>'
                           f'<td>{escape(predictions[photo["id"]].get(k, "unknown"))}</td></tr>' for k in FIELDS)
            cards.append(f'<article><img src="data:image/jpeg;base64,{base64.b64encode(jpeg).decode()}" '
                         f'alt="Kitchen {escape(photo["blind_id"])}"><h2>{group.title()} · {escape(photo["blind_id"])}</h2>'
                         f'<table>{rows}</table></article>')
    fresh = []
    for meta_path in sorted((output / 'examples').glob('*.json')):
        example = read(meta_path)
        jpeg = meta_path.with_suffix('.jpg').read_bytes()
        if sha256(jpeg).hexdigest() != example['sha256']:
            continue
        rows = ''.join(f'<tr><th scope="row">{escape(k.replace("_", " ").title())}</th>'
                       f'<td>{escape(example["values"][k])}</td></tr>' for k in FIELDS)
        label = escape(f"{example['stage'].title()} · {example['source']} {example['listing']}")
        fresh.append(f'<article><img src="data:image/jpeg;base64,{base64.b64encode(jpeg).decode()}" '
                     f'alt="Kitchen {label}"><h2>{label}</h2><table>{rows}</table></article>')
    html = ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Kitchen feature backfill</title><style>body{margin:2rem auto;padding:0 1rem;max-width:1050px;'
            'font:16px/1.5 system-ui;background:#121212;color:#f5f3ee}section{display:grid;grid-template-columns:'
            'repeat(auto-fit,minmax(290px,1fr));gap:1rem}article{border:1px solid #555;padding:12px;border-radius:12px}'
            'img{width:100%;aspect-ratio:3/2;object-fit:contain}table{width:100%;text-align:left}th,td{padding:3px;border-bottom:1px solid #434343}</style>'
            '<main><h1>Kitchen feature backfill</h1>'
            f'<p>{status["listings_done"]:,} listings finished and {status["photos_ok"]:,} photos processed successfully.</p>'
            + ('<h2>Backfill examples</h2><section>' + ''.join(fresh) + '</section>' if fresh else '')
            + '<h2>Benchmark examples</h2><p>Hash-verified photos from the benchmark that supplies the extraction recipe.</p>'
            '<section>' + ''.join(cards) + '</section></main></html>')
    replace_text(output / 'visual-examples.html', html)
