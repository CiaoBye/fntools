"""Read-only native poster query comparison. Run on NAS; never prints credentials."""
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, '/var/apps/fntools/target/server')
from clients.media import MediaClient

config = json.loads(Path('/var/apps/fntools/var/config.json').read_text())
client = MediaClient(config.get('media_base') or 'http://127.0.0.1:5666', config.get('media_token') or '')
base = {'guid': '0180cfb95c8c4e40945bb3ce817374df', 'category': 'movie', 'photo_type': 'posters'}
results = []
for label, extra in [('default', {}), ('language=en', {'language': 'en'}), ('language=ja', {'language': 'ja'}), ('language=fr', {'language': 'fr'})]:
    response = client.request('/image/temp/getFromCloud', method='POST', body={**base, **extra})
    data = response.data or {}
    if isinstance(data, dict) and 'data' in data:
        data = data['data'] or {}
    images = data.get('images', []) if isinstance(data, dict) else []
    identities = sorted(str(image.get('filename') or image.get('hash_path') or '') for image in images)
    results.append({'case': label, 'ok': response.ok, 'http_status': response.status, 'code': (response.data or {}).get('code') if isinstance(response.data, dict) else None, 'error': response.error if response.error in ('Auth Failed', 'Invalid Params', 'invalid sign') else ('request failed' if not response.ok else ''), 'count': len(images), 'candidate_digest': hashlib.sha256(json.dumps(identities).encode()).hexdigest() if response.ok else None})
print(json.dumps(results, ensure_ascii=False, indent=2))
