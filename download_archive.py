"""Download the original image bytes from an Apify Instagram export into Git."""
import argparse
import concurrent.futures
import hashlib
import io
import json
from pathlib import Path
import subprocess
import time
from urllib.parse import urlparse

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parent
ARCHIVE = ROOT / 'archive'
FORMATS = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp', 'GIF': 'gif'}
MAX_BYTES = 50 * 1024 * 1024


def build_queue(posts):
    queue = []
    seen = set()
    for post in posts:
        code = post['shortCode']
        if post['type'] == 'carousel':
            images = [(n, slide['type'], slide.get('imageUrl'))
                      for n, slide in enumerate(post['slides'], 1)]
        else:
            images = [(1, post['type'], post.get('coverUrl'))]
        for n, kind, url in images:
            key = f'{code}_{n:02d}'
            if key in seen:
                raise ValueError(f'Duplicate image ID: {key}')
            seen.add(key)
            queue.append({'id': key, 'post_id': post['id'], 'shortcode': code,
                          'instagram_url': post['url'], 'date': post['takenAt'],
                          'kind': kind if kind == 'photo' else f'{kind}_cover',
                          'slide': n, 'source_url': url})
    return queue


def inspect_image(data):
    with Image.open(io.BytesIO(data)) as img:
        ext = FORMATS[img.format]
        width, height = img.size
        img.verify()
    return ext, width, height


def download(item):
    key = item['id']
    meta = {k: v for k, v in item.items() if k != 'source_url'}
    directory = ARCHIVE / 'images' / key[:2]
    directory.mkdir(parents=True, exist_ok=True)
    for ext in FORMATS.values():
        path = directory / f'{key}.{ext}'
        if path.is_file():
            try:
                data = path.read_bytes()
                actual, width, height = inspect_image(data)
                if actual != ext:
                    raise ValueError('Wrong extension')
                return {**meta, 'file': path.relative_to(ROOT).as_posix(),
                        'width': width, 'height': height, 'bytes': len(data),
                        'sha256': hashlib.sha256(data).hexdigest()}, None
            except Exception:
                path.unlink()
    url = item['source_url']
    if not url or urlparse(url).scheme != 'https':
        return None, {**meta, 'error': 'Missing or invalid image URL'}
    error = 'Unknown error'
    for attempt in range(3):
        try:
            with requests.get(url, timeout=(10, 30), stream=True,
                              headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'image/*'}) as response:
                if response.status_code in (401, 403, 404, 410):
                    return None, {**meta, 'error': f'HTTP {response.status_code}'}
                if response.status_code != 200:
                    raise RuntimeError(f'HTTP {response.status_code}')
                data = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ValueError('Image exceeds safety size limit')
            data = bytes(data)
            ext, width, height = inspect_image(data)
            path = directory / f'{key}.{ext}'
            temp = path.with_suffix('.part')
            temp.write_bytes(data)
            temp.replace(path)
            return {**meta, 'file': path.relative_to(ROOT).as_posix(),
                    'width': width, 'height': height, 'bytes': len(data),
                    'sha256': hashlib.sha256(data).hexdigest()}, None
        except RuntimeError as exc:
            error = str(exc)
        except Exception as exc:
            error = type(exc).__name__  # do not log signed URLs
        if attempt < 2:
            time.sleep(5 * (2 ** attempt))
    return None, {**meta, 'error': error}


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, check=True)


def checkpoint(success, failed, total, push):
    save_json(ARCHIVE / 'manifest.json', success)
    save_json(ARCHIVE / 'failed.json', failed)
    if push:
        git('add', '--', 'archive')
        changed = subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=ROOT).returncode
        if changed == 1:
            git('commit', '-m', f'Archive images: {len(success)}/{total} checked')
            branch = subprocess.check_output(
                ['git', 'branch', '--show-current'], cwd=ROOT, text=True).strip()
            if not branch:
                raise RuntimeError('Expected checkout of a branch, not detached HEAD')
            # The live publishing bot can commit its history while this job runs.
            # Rebase our archive-only commit on those changes; never force-push.
            for attempt in range(5):
                git('fetch', 'origin', branch)
                git('rebase', 'FETCH_HEAD')
                pushed = subprocess.run(
                    ['git', 'push', 'origin', f'HEAD:refs/heads/{branch}'], cwd=ROOT)
                if pushed.returncode == 0:
                    break
                if attempt == 4:
                    raise RuntimeError('Unable to push archive checkpoint after five attempts')
                time.sleep(3 * (attempt + 1))
        elif changed != 0:
            raise RuntimeError('git diff failed')
    print(f'Checked {len(success)+len(failed)}/{total}; saved {len(success)}; failed {len(failed)}', flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--push', action='store_true')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    sources = sorted(ROOT.glob('dataset_instagram-posts-scraper*.json'))
    if (ROOT / 'instagram_archive_2018_2022.json').is_file():
        sources.append(ROOT / 'instagram_archive_2018_2022.json')
    if len(sources) != 1:
        raise SystemExit('Put exactly one original Apify JSON in the repository root.')
    posts = json.loads(sources[0].read_text(encoding='utf-8-sig'))
    queue = build_queue(posts)
    print(f'{len(posts)} posts; {len(queue)} images', flush=True)
    if args.check:
        return
    # Keep prior successful entries in the manifest even during a resumed run.
    existing = ARCHIVE / 'manifest.json'
    success = {x['id']: x for x in json.loads(existing.read_text(encoding='utf-8'))} if existing.exists() else {}
    failed_file = ARCHIVE / 'failed.json'
    failed = {x['id']: x for x in json.loads(failed_file.read_text(encoding='utf-8'))} if failed_file.exists() else {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for start in range(0, len(queue), 75):
            batch = queue[start:start+75]
            for item, (record, problem) in zip(batch, pool.map(download, batch)):
                key = item['id']
                if record:
                    success[key] = record
                    failed.pop(key, None)
                else:
                    failed[key] = problem
                    success.pop(key, None)
            checkpoint(list(success.values()), list(failed.values()), len(queue), args.push)
    if failed:
        raise SystemExit(f'{len(failed)} images failed; see archive/failed.json. Successful files were retained.')
    print('All images saved.', flush=True)


if __name__ == '__main__':
    main()
