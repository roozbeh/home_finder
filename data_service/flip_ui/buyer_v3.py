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


def listing_entry(snapshot, source, listing):
    origin = snapshot['listings'].get(source) if snapshot else None
    entry = origin.get(listing) if isinstance(origin, dict) else None
    return entry if isinstance(entry, dict) else {}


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


def rank_cutoff(snapshot, potential):
    return 1 + ((snapshot['population'] - 1) * int(potential)) // 100


def candidate_identities(snapshot, filters):
    """Preselect identities. Current MLS grants and gallery are checked after the read."""
    potential = filters.get('flip_potential')
    kitchens = filters.get('kitchen_type')
    if snapshot is None or filters.get('market', 'sale') != 'sale':
        return {}
    cutoff = rank_cutoff(snapshot, potential) if potential else None
    return {
        source: ids for source, entries in snapshot['listings'].items()
        if isinstance(entries, dict) and (ids := [
            listing for listing, row in entries.items() if isinstance(row, dict)
            and (cutoff is None or type(row.get('rank')) is int and 1 <= row['rank'] <= cutoff)
            and (not kitchens or row.get('modernity') in kitchens)
        ])
    }


def matches_v3(snapshot, filters, grants, row, document=None):
    potential = filters.get('flip_potential')
    kitchens = filters.get('kitchen_type')
    if not potential and not kitchens:
        return True
    if row.get('market') != 'sale' or snapshot is None:
        return False
    entry = listing_entry(snapshot, row['source'], row['credit']['mls_id'])
    if not entry:
        return False
    if potential:
        rank = entry.get('rank')
        cutoff = rank_cutoff(snapshot, potential)
        if not {'flip_potential', 'facts'} <= grants or type(rank) is not int or not 1 <= rank <= cutoff:
            return False
    if kitchens:
        if (not {'kitchen_type', 'media'} <= grants or entry.get('modernity') not in kitchens
                or document is None or entry.get('gallery') != gallery_fingerprint(document)):
            return False
    return True
