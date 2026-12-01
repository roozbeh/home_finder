"""Read the narrow V3 filter snapshot from the private publication input mount."""
import json
from functools import lru_cache

from kitchen_v3_evidence import gallery_fingerprint

FLIP_POTENTIAL = {'5': 'Top 5%', '10': 'Top 10%', '25': 'Top 25%'}
KITCHEN_TYPES = ('dated', 'mixed', 'contemporary')
V3_FILTERS = ('flip_potential', 'kitchen_type')


def read_snapshot(path):
    try:
        stat = path.stat()
        return _read_snapshot(path, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


@lru_cache(maxsize=4)
def _read_snapshot(path, inode, modified, size):
    try:
        snapshot = json.loads(path.read_text())
        if (snapshot['version'] == 3 and type(snapshot['population']) is int
                and snapshot['population'] >= 0 and isinstance(snapshot['listings'], dict)):
            return snapshot
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def matches_v3(snapshot, filters, grants, row, document=None):
    potential = filters.get('flip_potential')
    kitchens = filters.get('kitchen_type')
    if not potential and not kitchens:
        return True
    if row.get('market') != 'sale' or snapshot is None:
        return False
    origin = snapshot['listings'].get(row['source'])
    entry = origin.get(row['credit']['mls_id']) if isinstance(origin, dict) else None
    if not isinstance(entry, dict):
        return False
    if potential:
        rank = entry.get('rank')
        population = snapshot['population']
        cutoff = 1 + ((population - 1) * int(potential)) // 100
        if not {'flip_potential', 'facts'} <= grants or type(rank) is not int or not 1 <= rank <= cutoff:
            return False
    if kitchens:
        if (not {'kitchen_type', 'media'} <= grants or entry.get('modernity') not in kitchens
                or document is None or entry.get('gallery') != gallery_fingerprint(document)):
            return False
    return True
