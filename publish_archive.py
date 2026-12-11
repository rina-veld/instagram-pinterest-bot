"""Publish one archived Instagram image to Pinterest via Zernio."""
import argparse
import hashlib
import json
import mimetypes
import os
import random
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
BASE = os.getenv('ZERNIO_API_BASE', 'https://zernio.com/api/v1').rstrip('/')
BOARD = 'Dollhouse miniatures'


def load_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def images():
    result = []
    for item in load_json(ROOT / 'archive/manifest.json'):
        path = (ROOT / item['file']).resolve()
        if (path.is_relative_to(ROOT / 'archive/images') and path.is_file()
                and path.suffix.lower() in {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
                and 0 < path.stat().st_size <= 32 * 1024 * 1024
                and item.get('instagram_url', '').startswith('https://www.instagram.com/')):
            result.append(item)
    if len(result) < 6:
        raise RuntimeError('Fewer than six usable archive images')
    return sorted(result, key=lambda x: x['id'])


def seo_pairs(data):
    if isinstance(data, dict):
        if isinstance(data.get('title'), str) and isinstance(data.get('description'), str):
            yield data['title'].strip(), data['description'].strip()
        elif isinstance(data.get('titles'), list) and isinstance(data.get('descriptions'), list):
            for title, description in zip(data['titles'], data['descriptions']):
                if isinstance(title, str) and isinstance(description, str):
                    yield title.strip(), description.strip()
        else:
            for value in data.values():
                yield from seo_pairs(value)
    elif isinstance(data, list):
        if len(data) == 2 and all(isinstance(x, str) for x in data):
            yield data[0].strip(), data[1].strip()
        else:
            for value in data:
                yield from seo_pairs(value)


def choose_image(pool, schedule):
    if not schedule:
        return random.choice(pool)
    hour = int(schedule.split()[1])
    if hour not in range(0, 24, 4):
        raise RuntimeError('Unexpected schedule')
    now = datetime.now(timezone.utc)
    day = now.date() if now.hour >= hour else (now - timedelta(days=1)).date()
    seed = int.from_bytes(hashlib.sha256(f'archive:{day.isoformat()}'.encode()).digest(), 'big')
    return random.Random(seed).sample(pool, 6)[hour // 4]


def api(session, method, endpoint, **kwargs):
    response = session.request(method, BASE + endpoint, timeout=90, **kwargs)
    if not response.ok:
        raise RuntimeError(f'Zernio {method} {endpoint}: HTTP {response.status_code}; {response.text[:600]}')
    return response.json()


def find_board(session):
    accounts = api(session, 'GET', '/accounts', params={'platform': 'pinterest'})['accounts']
    matches = []
    for account in accounts:
        if account.get('platform') != 'pinterest' or account.get('isActive') is False:
            continue
        aid = account.get('_id') or account.get('id')
        if not aid:
            continue
        boards = api(session, 'GET', f'/accounts/{aid}/pinterest-boards')['boards']
        for board in boards:
            if board.get('name', '').strip().casefold() == BOARD.casefold():
                matches.append((aid, str(board['id'])))
    if len(matches) != 1:
        raise RuntimeError(f'Expected exactly one Pinterest board named {BOARD!r}, found {len(matches)}')
    return matches[0]


def publish(item, title, description):
    token = os.environ.get('ZERNIO_API_KEY')
    if not token:
        raise RuntimeError('ZERNIO_API_KEY is missing')
    with requests.Session() as session:
        session.headers.update({'Authorization': f'Bearer {token}', 'Accept': 'application/json'})
        aid, bid = find_board(session)
        path = ROOT / item['file']
        mime = mimetypes.guess_type(path.name)[0]
        presign = api(session, 'POST', '/media/presign', json={
            'filename': path.name, 'contentType': mime, 'size': path.stat().st_size})
        # Do not send the API token to the storage provider.
        with path.open('rb') as f:
            upload = requests.put(presign['uploadUrl'], data=f, headers={'Content-Type': mime}, timeout=120)
        if not upload.ok:
            raise RuntimeError(f'Media upload failed: HTTP {upload.status_code}')
        response = api(session, 'POST', '/posts', json={
            'content': description,
            'mediaItems': [{'type': 'image', 'url': presign['publicUrl']}],
            'platforms': [{'platform': 'pinterest', 'accountId': aid,
                           'platformSpecificData': {'boardId': bid, 'title': title,
                                                    'link': item['instagram_url']}}],
            'publishNow': True,
        })
        post = response.get('post', {})
        targets = post.get('platforms', [])
        if post.get('status') != 'published' or not any(
                p.get('platform') == 'pinterest' and p.get('status') == 'published' for p in targets):
            raise RuntimeError(f'Publication not confirmed. Zernio post ID: {post.get("_id")}; status: {post.get("status")}; targets: {[(p.get("status"), p.get("errorMessage")) for p in targets]}. Check Zernio before rerunning.')
        print('Published:', post.get('_id'), [p.get('platformPostUrl') for p in targets], flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true', help='Validate local data without publishing')
    args = parser.parse_args()
    pool = images()
    pairs = [(t, d) for t, d in seo_pairs(load_json(ROOT / 'seo.json'))
             if 0 < len(t) <= 100 and 0 < len(d) <= 800]
    if not pairs:
        raise RuntimeError('No valid title/description pairs found in seo.json')
    item = choose_image(pool, os.environ.get('ARCHIVE_SCHEDULE', ''))
    title, description = random.choice(pairs)
    print(f'{len(pool)} usable images; {len(pairs)} valid SEO pairs', flush=True)
    print(f'Selected {item["file"]}\nTitle: {title}\nSource: {item["instagram_url"]}', flush=True)
    if not args.check:
        publish(item, title, description)


if __name__ == '__main__':
    main()
