"""Private V3 gallery identity and evidence snapshot."""
from hashlib import sha256
from pathlib import Path
import json
import os
import re


HASH = re.compile(r'[0-9a-f]{64}')
GALLERY_FIELDS = {'photos': 1, 'details.PRIMARY_PHOTO_URI': 1, 'gallery_photo_labels': 1,
                  'photo_gallery_fetched': 1}


def gallery_fingerprint(doc):
    labels = sorted({row['photo_id'] for row in doc.get('gallery_photo_labels') or []
                     if isinstance(row, dict) and row.get('category') == 'kitchen'
                     and isinstance(row.get('photo_id'), str)})
    refreshed = doc.get('photo_gallery_fetched')
    # Atlas returns naive UTC datetimes by default in both readers.
    payload = [doc.get('photos'), (doc.get('details') or {}).get('PRIMARY_PHOTO_URI'),
               labels, str(refreshed) if refreshed else None]
    return sha256(json.dumps(payload, separators=(',', ':'), default=str).encode()).hexdigest()


def evidence_path(digest):
    path = os.environ.get('FLIP_SCORE_SNAPSHOT')
    if path and isinstance(digest, str) and HASH.fullmatch(digest):
        return Path(path).with_name('v3-evidence') / f'{digest}.jpg'
    return None


def load_v3_evidence(doc):
    path = os.environ.get('FLIP_SCORE_SNAPSHOT')
    if not path:
        return None
    try:
        snapshot = json.loads(Path(path).with_name('v3-kitchens.json').read_text())
        source, listing = doc.get('SOURCE_MLS'), doc.get('LISTING_ID')
        if snapshot.get('version') != 3 or not isinstance(source, str):
            return None
        row = snapshot['listings'].get(source, {}).get(listing)
        if row and row['gallery'] == gallery_fingerprint(doc):
            return row
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return None
