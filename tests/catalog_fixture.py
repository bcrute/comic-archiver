"""Tapas's published catalog shapes, with two synthetic sitemap-only series."""
import json
from urllib.parse import parse_qs, urlsplit


def document(url, limit, *, comic='comic', novel='novel', mature_id=None):
    parsed = urlsplit(url)
    ns = 'http://www.sitemaps.org/schemas/sitemap/0.9'
    if parsed.path == '/sitemap.xml':
        entries = ''.join(f'<sitemap><loc>https://tapas.io/sitemap-{name}.xml</loc></sitemap>'
                          for name in ('comic', 'novel'))
        return f'<sitemapindex xmlns="{ns}">{entries}</sitemapindex>'.encode()
    if parsed.path in ('/sitemap-comic.xml', '/sitemap-novel.xml'):
        slug = comic if parsed.path == '/sitemap-comic.xml' else novel
        return f'<urlset xmlns="{ns}"><url><loc>https://tapas.io/series/{slug}</loc><lastmod>2026-01-01</lastmod></url></urlset>'.encode()
    if parsed.hostname != 'story-api.tapas.io' or parsed.path != '/cosmos/api/v1/landing/genre':
        raise AssertionError('Unexpected catalog request')
    args = parse_qs(parsed.query)
    section = args['category_type'][0]
    cards = ([{'seriesId': mature_id, 'title': 'Mature comic', 'category': {'key': section}}]
             if mature_id and section == 'MATURE_COMIC' else [])
    return json.dumps({'data': {'items': cards, 'selectedGenre': {'value': 'All'}, 'selectedBm': {'key': 'ALL'}},
                       'meta': {'pagination': {'page': 0, 'size': 25, 'totalCount': len(cards), 'last': True}}}).encode()
