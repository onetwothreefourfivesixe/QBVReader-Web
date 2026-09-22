"""Every page renders through the shared base template with one navbar, the
right link highlighted, and the footer only on flow pages.

Run with `python -m tests.test_pages`.
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as server  # noqa: E402

# path, endpoint expected to be marked active, whether the footer should show
PAGES = [
    ('/', 'landing', True),
    ('/about', None, True),
    ('/install', 'install', True),
    ('/changelog', 'changelog', True),
    ('/privacy-policy', 'privacy_policy', True),
    ('/terms-of-service', 'terms_of_service', True),
    ('/multiplayer', 'multiplayer', True),
    ('/multiplayer?missing=zzzz', 'multiplayer', True),
    ('/play', 'play', False),
]

ENDPOINT_HREF = {
    'landing': '/', 'play': '/play', 'multiplayer': '/multiplayer', 'install': '/install',
    'changelog': '/changelog', 'privacy_policy': '/privacy-policy', 'terms_of_service': '/terms-of-service',
}


async def main():
    server.app.config['TESTING'] = True
    client = server.app.test_client()

    # A multiplayer room page, created up front
    resp = await client.post('/rooms')
    code = (await resp.get_json())['code']
    pages = PAGES + [(f'/room/{code}', 'multiplayer', False)]

    for path, active, has_footer in pages:
        resp = await client.get(path)
        assert resp.status_code == 200, (path, resp.status_code)
        html = (await resp.get_data()).decode()

        assert html.count('<nav ') == 1, f'{path}: expected exactly one navbar'
        assert html.count('navbar-brand') == 1, f'{path}: expected one brand link'
        assert 'css/site.css' in html, f'{path}: shared stylesheet missing'
        assert 'bootstrap.bundle.min.js' in html, f'{path}: shared scripts missing'
        assert html.count('<footer') == (1 if has_footer else 0), f'{path}: footer'
        assert html.count('bootstrap.min.css') == 1, f'{path}: stylesheet linked more than once'

        active_links = [line for line in html.splitlines() if 'nav-link active' in line]
        if active is None:
            assert not active_links, f'{path}: nothing should be highlighted'
        else:
            assert len(active_links) == 1, f'{path}: expected one highlighted link, got {len(active_links)}'
            # The href is on the line after the class attribute
            idx = html.index('nav-link active')
            following = html[idx: idx + 200]
            assert f'href="{ENDPOINT_HREF[active]}"' in following, f'{path}: wrong link highlighted'

    # The changelog cards and policy clauses come from the macros
    html = (await (await client.get('/changelog')).get_data()).decode()
    assert html.count('site-card') == 17, 'every release renders as a card'
    html = (await (await client.get('/terms-of-service')).get_data()).decode()
    assert html.count('site-clause') == 3

    # The solo room page carries its data attributes through the base template
    html = (await (await client.get('/play')).get_data()).decode()
    assert 'data-solo="1"' in html and 'page-app' in html and 'js/room.js' in html
    print('ok    pages')


if __name__ == '__main__':
    asyncio.run(main())
