import json
import os
import random
import re
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout

PROFILE = 'rina_vellichor'
PINTEREST_BOARD = 'Dollhouse miniatures'
SOURCE = f'https://imginn.com/{PROFILE}/'
API = 'https://api.zernio.com/v1'
HISTORY = Path('instagram_history.json')
SEO = Path('seo.json')
POST_RE = re.compile(r'^/p/([A-Za-z0-9_-]+)/?$')
IMAGE_TYPES = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp'}


def api(method, path, **kwargs):
    key = os.environ.get('ZERNIO_API_KEY', '').strip()
    if not key:
        raise RuntimeError('ZERNIO_API_KEY is empty. Check repository Actions secrets.')
    if key.lower().startswith('bearer '):
        raise RuntimeError('Save only the API key, without the Bearer prefix.')
    headers = {'Authorization': 'Bearer ' + key, 'Accept': 'application/json'}
    r = requests.request(method, API + path, headers=headers, timeout=60, **kwargs)
    if r.status_code == 401:
        print('ZERNIO_API_KEY is present. The accounts request was rejected.', flush=True)
        if r.history:
            print('API request was redirected.', flush=True)
        try:
            check = requests.get(API + '/auth/verify', headers=headers, timeout=30)
            print(f'Zernio auth/verify: HTTP {check.status_code}', flush=True)
            if check.status_code == 200:
                print('Credential accepted by auth/verify; check API resource permissions or endpoint access.', flush=True)
            elif check.status_code == 401:
                print('Credential rejected by auth/verify. Check the key status and workspace in Zernio.', flush=True)
        except requests.RequestException:
            print('Credential verification request failed to connect.', flush=True)
    if not r.ok or r.status_code == 207:
        raise RuntimeError(f'Zernio {method} {path}: HTTP {r.status_code}')
    return r.json()


def destination():
    name = PINTEREST_BOARD
    accounts = api('GET', '/accounts?platform=pinterest')['accounts']
    accounts = [a for a in accounts if a.get('platform') == 'pinterest' and a.get('isActive', True)]
    if len(accounts) != 1:
        raise RuntimeError('Expected exactly one connected Pinterest account.')
    account = accounts[0]['_id']
    boards = api('GET', f'/accounts/{account}/pinterest-boards')['boards']
    matches = [b for b in boards if b.get('name', '').strip().casefold() == name.casefold()]
    if len(matches) != 1:
        raise RuntimeError('Pinterest board not found or ambiguous. Check the exact board name.')
    if matches[0].get('privacy', 'PUBLIC').upper() != 'PUBLIC':
        raise RuntimeError('Select a public Pinterest board.')
    return account, matches[0]['id']


def load_history():
    return json.loads(HISTORY.read_text(encoding='utf-8')) if HISTORY.exists() else []


def save_history(history):
    # Persist the selected IDs before sending the publication request, to avoid
    # sending the same pin again if the API accepts it but the runner loses connection.
    HISTORY.write_text(json.dumps(history, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    subprocess.run(['git', 'add', str(HISTORY)], check=True)
    subprocess.run(['git', 'commit', '-m', 'Update Instagram pin history'], check=True)
    subprocess.run(['git', 'push', 'origin', 'HEAD:main'], check=True)


def open_public(page, url):
    response = page.goto(url, wait_until='domcontentloaded', timeout=45000)
    if response and response.status >= 400:
        raise RuntimeError(f'Public source returned HTTP {response.status}. Stopping.')
    if urlparse(page.url).hostname not in {'imginn.com', 'www.imginn.com'}:
        raise RuntimeError('Unexpected redirect from public source.')
    page.wait_for_timeout(1800)


def collect_posts(page):
    open_public(page, SOURCE)
    ids = set()
    stalled = 0
    # Vary browsing depth to reach older posts, rather than always selecting the first page.
    for _ in range(random.randint(8, 40)):
        before = len(ids)
        hrefs = page.locator('a[href]').evaluate_all('(nodes) => nodes.map(n => n.href)')
        for href in hrefs:
            u = urlparse(href)
            if u.hostname in {'imginn.com', 'www.imginn.com'}:
                match = POST_RE.fullmatch(u.path)
                if match:
                    ids.add(match.group(1))
        if len(ids) == before:
            stalled += 1
        else:
            stalled = 0
        if stalled >= 4:
            break
        page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
        more = page.get_by_role('button', name='More', exact=True)
        try:
            if more.count() and more.first.is_visible():
                more.first.click(timeout=2000)
        except BrowserTimeout:
            pass
        page.wait_for_timeout(2200)
    print(f'Public post links found: {len(ids)}')
    return list(ids)


def get_photo(page, shortcode):
    open_public(page, f'https://imginn.com/p/{shortcode}/')
    text = page.locator('body').inner_text(timeout=12000)
    # Confirm the post belongs to the intended public profile.
    if not re.search(r'@' + re.escape(PROFILE) + r'\b', text, re.I):
        return None
    if 'Posted On:' not in text:
        return None
    caption = text.split('Posted On:', 1)[1].split('Comments', 1)[0][:5000]
    # The original caption is used only for choosing a topic; never published.
    links = page.locator('a[href]').evaluate_all('''nodes => nodes.filter(a =>
      a.hasAttribute('download') || /download/i.test((a.innerText || '').trim())
    ).map(a => a.href)''')
    candidates = []
    for link in dict.fromkeys(links):
        u = urlparse(link)
        host = u.hostname or ''
        if u.scheme != 'https' or not (host.endswith('.cdninstagram.com') or host.endswith('.fbcdn.net') or host in {'imginn.com', 'www.imginn.com'}):
            continue
        if re.search(r'\.(mp4|mov|webm)$', u.path, re.I):
            continue
        candidates.append(link)
    random.shuffle(candidates)
    for link in candidates[:4]:
        # Download only the publicly linked original image, not comments or avatars.
        try:
            with requests.get(link, stream=True, timeout=30) as r:
                if not r.ok:
                    continue
                mime = r.headers.get('Content-Type', '').split(';')[0].strip().lower()
                if mime not in IMAGE_TYPES:
                    continue
                data = bytearray()
                for chunk in r.iter_content(65536):
                    data.extend(chunk)
                    if len(data) > 32 * 1024 * 1024:
                        break
                if data and len(data) <= 32 * 1024 * 1024:
                    # Confirm actual image bytes without modifying them.
                    from PIL import Image
                    from io import BytesIO
                    with Image.open(BytesIO(data)) as im:
                        if im.width < 250 or im.height < 250:
                            continue
                        im.verify()
                    return bytes(data), mime, caption
        except (requests.RequestException, OSError, ValueError):
            continue
    return None


def choose_seo(entries, used, caption):
    available = [e for e in entries if e['id'] not in used]
    matched = []
    # Prefer subject-specific matches over general writing. Brand and scale entries
    # require specific context; do not attach these to a random photo.
    for entry in available:
        if entry.get('match_scope') not in {'subject', 'scene', 'technique', 'brand'}:
            continue
        for term in entry.get('match_terms', []):
            term = term.strip()
            if len(term) >= 4 and re.search(r'(?<!\w)' + re.escape(term) + r'(?!\w)', caption, re.I):
                matched.append((len(term), entry))
                break
    if matched:
        best = max(score for score, _ in matched)
        return random.choice([e for score, e in matched if score == best])
    general = [e for e in available if e.get('match_scope') == 'general']
    if general:
        return random.choice(general)
    raise RuntimeError('No unused relevant SEO entry found.')


def main():
    history = load_history()
    today = datetime.now(ZoneInfo('Europe/Kaliningrad')).date().isoformat()
    if sum(h.get('day') == today for h in history) >= 5:
        print('Daily limit reached; no publication.')
        return
    entries = json.loads(SEO.read_text(encoding='utf-8'))
    used_posts = {h['shortcode'] for h in history}
    used_seo = {h['seo_id'] for h in history}
    account, board = destination()
    chosen = None
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 1280, 'height': 900})
        candidates = [i for i in collect_posts(page) if i not in used_posts]
        random.shuffle(candidates)
        for shortcode in candidates[:12]:
            photo = get_photo(page, shortcode)
            if photo is not None:
                data, mime, caption = photo
                try:
                    entry = choose_seo(entries, used_seo, caption)
                except RuntimeError:
                    continue
                chosen = (shortcode, data, mime, entry)
                break
        browser.close()
    if chosen is None:
        raise RuntimeError('No unused public photo with suitable text found. Nothing published.')
    shortcode, data, mime, entry = chosen
    presign = api('POST', '/media/presign', json={
        'filename': f'{shortcode}.{IMAGE_TYPES[mime]}', 'contentType': mime, 'size': len(data)})
    # Upload unchanged image bytes to Zernio, without forwarding the API key.
    uploaded = requests.put(presign['uploadUrl'], data=data, headers={'Content-Type': mime}, timeout=90)
    if not uploaded.ok:
        raise RuntimeError(f'Media upload failed: HTTP {uploaded.status_code}')
    record = {'shortcode': shortcode, 'seo_id': entry['id'], 'day': today, 'status': 'reserved'}
    history.append(record)
    save_history(history)
    result = api('POST', '/posts', json={
        'content': entry['description'],
        'mediaItems': [{'type': 'image', 'url': presign['publicUrl']}],
        'platforms': [{'platform': 'pinterest', 'accountId': account,
                       'platformSpecificData': {'title': entry['title'], 'boardId': board,
                                                'link': f'https://www.instagram.com/p/{shortcode}/'}}],
        'publishNow': True})
    post = result.get('post', {})
    platform = next((v for v in post.get('platforms', []) if v.get('platform') == 'pinterest'), {})
    record['status'] = platform.get('status') or post.get('status') or 'submitted'
    if post.get('_id'):
        record['zernio_id'] = post['_id']
    if platform.get('platformPostUrl'):
        record['pin_url'] = platform['platformPostUrl']
    save_history(history)
    print(f'Zernio status: {record["status"]}. Instagram: https://www.instagram.com/p/{shortcode}/')
    if record.get('pin_url'):
        print('Pin:', record['pin_url'])
    if record['status'] in {'failed', 'error'}:
        raise RuntimeError('Pinterest rejected the publication.')


if __name__ == '__main__':
    main()
