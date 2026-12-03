from contextlib import nullcontext
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile
import base64
import os
import xml.etree.ElementTree as ET

from comic_archive.adapters.tapas_http import TapasHTTPAdapter, access_state
from comic_archive.publication import PublicationStore as Store
from comic_archive.archive import digest, verify, verify_episode, verify_episode_contents
from comic_archive.audit import audit_library
from comic_archive.errors import AccessDenied, UnsupportedContent
from comic_archive.fast_import import FAST_METADATA_INTERVAL
from comic_archive.inventory import Inventory
from comic_archive.jobs import archive_discovered, sync, DownloadBudget
from comic_archive.models import ArchiveError, Episode, Manifest, Series
from comic_archive.novels import EPUB_FILES, NovelHTML, epub_entries, epub_files
from scripts.offline_restore import passive_xml, restore
from test_archive import jpeg


INFO = {'id': 81, 'title': 'Chapter & one', 'scene': 1, 'book': True, 'free': True,
        'unlocked': False, 'must_pay': False, 'scheduled': False, 'closing_date': None}
HTML = '''<script>var seriesId=42;</script><div id="episode-82"><div id="epub-82"
class="ep-epub-content"><p>Other chapter.</p></div></div><div id="episode-81">
<p>Reader header</p><article class="viewer__body ep-epub-contents">
<div id="epub-81" class="ep-epub-content"><div><p>First &amp; second.</p>
<p><span style="font-style: italic; background: url(https://invalid.example/secret)">Words</span>
<strong>bold</strong><br/>尾声<sup>1</sup></p></div></div></article>
<div>Comments and account controls.</div></div>'''
ARTICLE = '<article class="viewer__body js-episode-article main__body--book ep-html-contents">'


def fragment():
    parser = NovelHTML('81')
    parser.feed(HTML)
    return parser.text()


def envelope(value):
    return json.dumps({'data': value, 'error_details': None}).encode()


class NovelAdapter:
    supports_novels = True
    supports_comic_series_classification = True
    supports_series_metadata = False

    def __init__(self):
        self.denied = set()
        self.calls = []
        self.access = {'81': 'tapas_free', '82': 'tapas_unlocked'}
        self.series = Series('novel', 'Novel', platform_id='42')

    def account_identity(self):
        return '11'

    def episode_url(self, key):
        return 'https://tapas.io/episode/' + key

    def episode_access(self, url):
        key = url.rsplit('/', 1)[1]
        if key in self.denied:
            raise AccessDenied('Current access denied.')
        return {'access_state': self.access[key]}

    def capture_automatic(self, url):
        key = url.rsplit('/', 1)[1]
        self.calls.append(key)
        access = self.episode_access(url)['access_state']
        chapter = Episode(key, self.series.id, 'Chapter ' + key, int(key)-80,
                          (), access, url, content_type='novel', text_html=fragment())
        return Manifest(self.series, (chapter,))

    def retrieve(self, *args, **kwargs):
        raise AssertionError('Text chapters must not request comic assets.')

    def inspect_series(self, key, strict_order=False, comic_only=False):
        if comic_only:
            raise AssertionError('Novel-capable discovery must enumerate novel series.')
        return {'authenticated': True, 'complete': True, 'source_series_id': key,
                'title': 'Novel', 'episodes': [
                    {'id': k, 'title': 'Chapter ' + k, 'order': int(k)-80, 'access_state': access}
                    for k, access in self.access.items()]}


class NovelTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name) / 'Library'
        self.adapter = NovelAdapter()

    def test_observed_font_and_table_chapters_preserve_all_text_in_verified_epubs(self):
        fixtures = Path(__file__).parent / 'fixtures/provider-replay-v1'
        cases = json.loads((fixtures / 'chapter-structures.json').read_text())['cases']
        for name, expected in cases.items():
            with self.subTest(name=name):
                parser = NovelHTML('81')
                parser.feed((fixtures / name).read_text())
                with self.assertLogs('comic_archive.download', level='INFO') as logged:
                    text = parser.text()
                root = ET.fromstring('<div>' + text + '</div>')
                words = ''.join(root.itertext())
                for number in range(1, expected['text_tokens'] + 1):
                    self.assertEqual(words.count(f'Fixture text {number}.'), 1)
                self.assertNotIn('<font', text)
                self.assertEqual(len(list(root.iter('table'))), expected['observed_tag_counts'].get('table', 0))
                self.assertNotIn('face=', text)
                self.assertNotIn('color=', text)
                self.assertIn('chapter_complete=true', ' '.join(logged.output))
                chapter = Episode('81', self.adapter.series.id, 'Chapter', 1, (), 'tapas_free',
                                  'https://tapas.io/episode/81', content_type='novel', text_html=text)
                target = self.root / name.removesuffix('.html')
                store = Store(target)
                try:
                    store.archive(Manifest(self.adapter.series, (chapter,)), self.adapter, progress=lambda _: None)
                finally:
                    store.close()
                self.assertEqual(verify(target, decode_images=True), [])
                path = next(target.rglob('*.epub'))
                with zipfile.ZipFile(path) as packet:
                    self.assertIn('Fixture text 1.', packet.read('EPUB/chapter.xhtml').decode())
                if folder := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
                    (Path(folder) / name.replace('.html', '.epub')).write_bytes(path.read_bytes())

    def test_table_spans_survive_sanitization_and_invalid_spans_hold(self):
        from comic_archive.novels import validate_fragment
        body = '<table><colgroup><col span="2" /></colgroup><thead><tr><th colspan="02">Head</th></tr></thead>'
        body += '<tbody><tr><td rowspan="0">Cell</td><td>Other</td></tr></tbody></table>'
        parser = NovelHTML('81')
        parser.feed('<div id="episode-81"><div id="epub-81" class="ep-epub-content">' + body + '</div></div>')
        text = parser.text()
        self.assertIn('colspan="2"', text)
        self.assertIn('rowspan="0"', text)
        validate_fragment(text)
        # The saved chapter passes the same check that reads it back, spans included.
        chapter = Episode('81', self.adapter.series.id, 'Chapter', 1, (), 'tapas_free',
                          'https://tapas.io/episode/81', content_type='novel', text_html=text)
        store = Store(self.root)
        try:
            store.archive(Manifest(self.adapter.series, (chapter,)), self.adapter, progress=lambda _: None)
        finally:
            store.close()
        self.assertEqual(verify(self.root, decode_images=True), [])
        with zipfile.ZipFile(next(self.root.rglob('*.epub'))) as packet:
            saved = packet.read('EPUB/chapter.xhtml').decode()
        for span in ('<col span="2"', 'colspan="2"', 'rowspan="0"'):
            self.assertIn(span, saved)
        for value in ('-1', '1001', '1; color:red', '', None):
            markup = body.replace('colspan="02"', 'colspan' if value is None else f'colspan="{value}"')
            with self.subTest(value=value):
                with self.assertRaises(UnsupportedContent) as refused:
                    parser = NovelHTML('81')
                    parser.feed('<div id="episode-81"><div id="epub-81" class="ep-epub-content">' + markup + '</div></div>')
                self.assertEqual(refused.exception.novel_reason, 'table_span_invalid')

    def test_novel_diagnostics_report_fixed_markup_reasons_without_content(self):
        from comic_archive.novels import novel_diagnostics
        parser = NovelHTML('81')
        with self.assertRaises(UnsupportedContent) as refused:
            parser.feed('<div id="episode-81"><div id="epub-81" class="ep-epub-content"><script>PRIVATE</script>')
        self.assertEqual(novel_diagnostics(refused.exception), {'reason': 'unsupported_tag', 'tag': 'script'})
        error = UnsupportedContent('PRIVATE')
        error.novel_reason, error.novel_tag = {'PRIVATE': True}, 'PRIVATE'
        self.assertEqual(novel_diagnostics(error), {})

    def test_unsupported_novel_job_logs_the_markup_reason_without_chapter_data(self):
        self.seed()

        def refused(url):
            parser = NovelHTML('81')
            parser.feed('<div id="episode-81"><div id="epub-81" class="ep-epub-content">'
                        '<script data-private="PRIVATE_SECRET">PRIVATE_CHAPTER</script>')

        self.adapter.capture_automatic = refused
        with patch('builtins.print') as output:
            result = archive_discovered(self.adapter, self.root)
        self.assertEqual(sorted(result['unsupported_episode_ids']), ['81', '82'])
        lines = '\n'.join(' '.join(str(value) for value in call.args) for call in output.call_args_list)
        self.assertIn('reason=unsupported_tag tag=script', lines)
        self.assertNotIn('PRIVATE_', lines)

        from comic_archive.support_log import site_records
        records = site_records('Tapas', Path(self.work.name) / 'session', self.root)
        self.assertIn('=== Tapas: EPUB failure details', records)
        self.assertIn('series 42 episode 81: reason=unsupported_tag tag=script', records)
        self.assertNotIn('PRIVATE_', records)
        with Inventory(self.root) as inventory:
            inventory.mark('81', 'archived')
            self.assertNotIn('81', [row['id'] for row in inventory.novel_failures(10)])

    def test_bare_announcement_anchor_preserves_text_but_links_and_hidden_elements_stay_held(self):
        from comic_archive.novels import novel_diagnostics
        def parse(body):
            parser = NovelHTML('81')
            parser.feed('<div id="episode-81"><div id="epub-81" class="ep-epub-content">' + body + '</div></div>')
            return parser.text()
        self.assertEqual(parse('<p>Before <a><span>visible &amp; complete</span></a> after</p>'),
                         '<p>Before <span><span>visible &amp; complete</span></span> after</p>')
        for markup, reason, tag, context in (
                ('<a href="https://private.example/secret">', 'unsupported_tag', 'a', 'anchor_web'),
                ('<a name="private">', 'unsupported_tag', 'a', 'anchor_no_href'),
                ('<a href="">', 'unsupported_tag', 'a', 'anchor_empty_href'),
                ('<a href="#private">', 'unsupported_tag', 'a', 'anchor_fragment'),
                ('<a href="private">', 'unsupported_tag', 'a', 'anchor_relative'),
                ('<a href="mailto:private">', 'unsupported_tag', 'a', 'anchor_other_scheme'),
                ('<span style="display:none">', 'hidden_content', 'span', 'child_display'),
                ('<div hidden>', 'hidden_content', 'div', 'child_hidden_attribute')):
            with self.subTest(context=context), self.assertRaises(UnsupportedContent) as caught:
                parse(markup)
            self.assertEqual(novel_diagnostics(caught.exception), dict(reason=reason, tag=tag, context=context))
        with self.assertRaises(UnsupportedContent):
            parse('<a><span>truncated</a>')
        with self.assertRaises(UnsupportedContent) as caught:
            parser = NovelHTML('81')
            parser.feed('<div id="episode-81"><div id="epub-81" class="ep-epub-content" style="opacity:0">')
        self.assertEqual(novel_diagnostics(caught.exception)['context'], 'body_opacity')

    def test_legacy_anchor_failure_gets_one_retry_and_new_diagnostics_survive_log_rotation(self):
        from comic_archive.support_log import site_records
        self.seed()
        with Inventory(self.root) as inv:
            inv.mark('81', 'unsupported', 'novel_manifest_incomplete',
                     novel_failure={'reason': 'unsupported_tag', 'tag': 'a'})
            inv.mark('82', 'unsupported', 'novel_manifest_incomplete',
                     novel_failure={'reason': 'hidden_content'})
            with inv.db:
                inv.db.execute('DROP TABLE novel_failure_context')
                inv.db.execute("DELETE FROM settings WHERE key='tapas_bare_anchor_recheck'")
        with Inventory(self.root, read_only=True) as inv:
            self.assertIsNone(inv.novel_failures(2)[0]['context'])
        with Inventory(self.root) as inv:
            self.assertEqual([item['id'] for item in inv.pending()], ['81'])
            inv.mark('81', 'unsupported', 'novel_manifest_incomplete', novel_failure={
                'reason': 'unsupported_tag', 'tag': 'a', 'context': 'anchor_fragment'})
        with Inventory(self.root) as inv:
            self.assertEqual(list(inv.pending()), [])
        records = site_records('Tapas', Path(self.work.name) / 'session', self.root)
        self.assertIn('episode 81: reason=unsupported_tag tag=a context=anchor_fragment', records)

    def test_old_hidden_chapter_gets_one_selected_retry_to_collect_its_missing_context(self):
        from comic_archive import comic_selection
        from comic_archive.support_log import site_records
        self.seed()
        with Inventory(self.root) as inv:
            inv.mark('81', 'unsupported', 'novel_manifest_incomplete', novel_failure={'reason': 'hidden_content'})
            inv.mark('82', 'unsupported', 'novel_manifest_incomplete', novel_failure={
                'reason': 'hidden_content', 'tag': 'span', 'context': 'child_display'})
            comic_selection.change_episode(inv.db, False, '42', '81')
            with inv.db:
                inv.db.execute("DELETE FROM settings WHERE key='tapas_hidden_context_recheck'")

        with Inventory(self.root) as inv:
            self.assertEqual(list(inv.pending()), [])
            comic_selection.change_episode(inv.db, True, '42', '81')
            self.assertEqual([row['id'] for row in inv.pending()], ['81'])

        def read_chapter(url):
            NovelHTML('81').feed(HTML.replace('<strong>', '<strong hidden>'))

        self.adapter.capture_automatic = Mock(side_effect=read_chapter)
        result = archive_discovered(self.adapter, self.root)
        self.assertEqual(result['unsupported_episode_ids'], ['81'])
        self.assertEqual(result['archived_episode_ids'], [])
        archive_discovered(self.adapter, self.root)
        self.adapter.capture_automatic.assert_called_once_with(self.adapter.episode_url('81'))
        records = site_records('Tapas', Path(self.work.name) / 'session', self.root)
        self.assertIn('episode 81: reason=hidden_content tag=strong context=child_hidden_attribute', records)

    def seed(self, legacy=False):
        with Inventory(self.root) as inventory:
            inventory.observe('42', 'Novel', [
                {'id': key, 'title': 'Chapter ' + key, 'order': int(key)-80,
                 'access_state': 'unavailable_or_unverified' if legacy else access,
                 'authorization_reason': 'novel' if legacy else None}
                for key, access in self.adapter.access.items()], 'sync')
            if legacy:
                inventory.record_novel_series_hold('42')

    def test_exact_closed_scope_preserves_unicode_paragraphs_and_inline_formatting(self):
        text = fragment()
        self.assertIn('First &amp; second.', text)
        self.assertIn('font-style: italic', text)
        self.assertIn('<strong>bold</strong><br />尾声<sup>1</sup>', text)
        for unrelated in ('Other chapter', 'Reader header', 'Comments', 'account', 'invalid.example'):
            self.assertNotIn(unrelated, text)

    def test_html_chapter_stays_inside_its_episode_and_requires_one_complete_body(self):
        other = '<div id="episode-82">' + ARTICLE + '<p>Other episode</p></article></div>'
        body = '<p>First &amp; second.</p><hr><div><em>尾声</em><br>End</div>'
        def reader(contents):
            return other + '<div id="episode-81">' + contents + '</div><p>Comments</p>'
        parser = NovelHTML('81')
        parser.feed(reader(other + ARTICLE + body + '</article>'))
        self.assertEqual(parser.text(), body.replace('<hr>', '<hr />').replace('<br>', '<br />'))
        for contents, reason in (
                (other, 'missing_chapter_body'),
                (ARTICLE.replace('ep-html-contents', 'ep-html-contents--left') + body + '</article>', 'missing_chapter_body'),
                ((ARTICLE + body + '</article>') * 2, 'duplicate_chapter_body'),
                (ARTICLE + '<div id="epub-81" class="ep-epub-content">', 'duplicate_chapter_body'),
                (ARTICLE + other, 'reader_scope_mismatch'),
                (ARTICLE + '<div id="epub-82">', 'reader_scope_mismatch'),
                (ARTICLE.replace('>', ' hidden>') + body + '</article>', 'hidden_content'),
                (ARTICLE + '<script>extra</script></article>', 'unsupported_tag'),
                (ARTICLE + '<p>Truncated</article>', 'unbalanced_chapter_markup')):
            with self.subTest(reason=reason), self.assertRaises(UnsupportedContent) as caught:
                parser = NovelHTML('81')
                parser.feed(reader(contents))
                parser.text()
            self.assertEqual(caught.exception.novel_reason, reason)

    def test_old_missing_body_retries_once_and_selected_html_chapter_is_saved(self):
        from comic_archive import comic_selection
        self.seed()
        with Inventory(self.root) as inv:
            for key in ('81', '82'):
                inv.mark(key, 'unsupported', 'novel_manifest_incomplete',
                         novel_failure={'reason': 'missing_chapter_body'})
            inv.observe('42', 'Novel', [dict(id='83', title='Other failure', order=3,
                                             access_state='tapas_free')], 'sync')
            inv.mark('83', 'unsupported', 'novel_manifest_incomplete', novel_failure={'reason': 'hidden_content'})
            comic_selection.change_episode(inv.db, False, '42', '82')
            with inv.db:
                inv.db.execute("DELETE FROM settings WHERE key='tapas_html_chapter_recheck'")
        transport = Mock()
        chapter = '<p>Restored <em>chapter</em>.</p>'
        document = '<script>var seriesId=42;</script><div id="episode-81">' + ARTICLE + chapter + '</article></div>'
        transport.get.side_effect = [envelope(INFO), document.encode(),
                                    envelope(dict(id=42, title='Novel', url='novel', book=True, comic=False))]
        self.adapter.capture_automatic = TapasHTTPAdapter(transport=transport).capture
        result = archive_discovered(self.adapter, self.root)
        self.assertEqual(result['archived_episode_ids'], ['81'])
        path, = self.root.glob('*/*.epub')
        self.assertEqual(verify_episode(path), [])
        with zipfile.ZipFile(path) as epub:
            self.assertIn(chapter.encode(), epub.read('EPUB/chapter.xhtml'))
        with Inventory(self.root) as inv:
            self.assertEqual(dict(inv.db.execute('SELECT id,status FROM episodes')),
                             {'81': 'archived', '82': 'queued', '83': 'unsupported'})
            comic_selection.change_episode(inv.db, True, '42', '82')
            self.assertEqual([row['id'] for row in inv.pending()], ['82'])
            inv.mark('82', 'unsupported', 'novel_manifest_incomplete', novel_failure={'reason': 'missing_chapter_body'})
        with Inventory(self.root) as inv:
            self.assertEqual(list(inv.pending()), [])

    def test_zero_padded_jpeg_illustrations_remain_byte_exact_in_epub_and_standalone_restore(self):
        data = jpeg() + b'\0' * 65536 + b'preserved source trailer\xff'
        chapter = Episode('81', self.adapter.series.id, 'Chapter', 1, (), 'tapas_free',
                          'https://tapas.io/episode/81', content_type='novel',
                          text_html='<p>Text<img src="images/0001.jpg" /></p>', illustrations=(data,))
        store = Store(self.root)
        try:
            store.archive(Manifest(self.adapter.series, (chapter,)), self.adapter, progress=lambda _: None)
        finally:
            store.close()
        self.assertEqual(verify(self.root, decode_images=True), [])
        destination = Path(self.work.name) / 'Restore'
        report = restore(self.root, destination, decode=True)
        self.assertEqual(report['image_count'], 1)
        self.assertEqual(report['original_image_bytes'], len(data))
        for root in (self.root, destination):
            with zipfile.ZipFile(next(root.glob('**/*.epub'))) as archive:
                self.assertEqual(archive.read('EPUB/images/0001.jpg'), data)

    def test_missing_wrong_duplicate_truncated_hidden_and_media_chapters_hold(self):
        for html in (HTML.replace('epub-81', 'epub-99'),
                     HTML.replace('episode-81', 'episode-99'),
                     HTML[:HTML.index('</div></article>')],
                     HTML + HTML,
                     HTML.replace('<strong>', '<img src="https://invalid.example/a"/><strong>'),
                     HTML.replace('<strong>', '<script>run()</script><strong>'),
                     HTML.replace('<strong>', '<iframe src="https://invalid.example"/><strong>'),
                     HTML.replace('<strong>', '<strong hidden>'),
                     HTML.replace('<strong>', '<strong style="display:none">')):
            with self.subTest(html=html[-80:]):
                parser = NovelHTML('81')
                with self.assertRaises(UnsupportedContent) as error:
                    parser.feed(html)
                    parser.text()
                self.assertEqual(error.exception.code, 'novel_manifest_incomplete')

    def test_novel_diagnostics_distinguish_missing_unclosed_and_hidden_bodies(self):
        cases = (
            ('<div id="episode-81"></div>', 'missing_chapter_body'),
            ('<div id="episode-81"><div id="epub-81" class="ep-epub-content"><p>Unclosed',
             'unclosed_chapter_body'),
            ('<div id="episode-81"><div id="epub-81" class="ep-epub-content" style="display:none">',
             'hidden_content'),
        )
        for markup, reason in cases:
            with self.subTest(reason=reason):
                parser = NovelHTML('81')
                with self.assertRaises(UnsupportedContent) as error:
                    parser.feed(markup)
                    parser.text()
                self.assertEqual(error.exception.novel_reason, reason)

    def test_embedded_illustrations_preserve_bytes_and_strikethrough_offline(self):
        from PIL import Image
        pixels = io.BytesIO()
        Image.new('RGB', (2, 3), 'red').save(pixels, format='PNG')
        image = pixels.getvalue()
        source = 'data:image/png;base64,' + base64.b64encode(image).decode()
        html = HTML.replace('<strong>bold</strong>', f'<strike>old</strike><img src="{source}" alt="A &amp; B"/>')
        parser = NovelHTML('81')
        parser.feed(html)
        chapter = Episode('81', 'novel', 'Illustrated', 1, (), 'tapas_free',
                          content_type='novel', text_html=parser.text(), illustrations=tuple(parser.illustrations))
        self.assertEqual(chapter.illustrations, (image,))
        self.assertIn('<strike>old</strike>', chapter.text_html)
        self.assertNotIn('data:image', chapter.text_html)
        self.assertIn('images/0001.png', chapter.text_html)
        store = Store(self.root)
        try:
            store.archive(Manifest(self.adapter.series, (chapter,)), self.adapter, progress=lambda _: None)
        finally:
            store.close()
        path = next(self.root.glob('*/*.epub'))
        self.assertEqual(verify(self.root, decode_images=True), [])
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(archive.read('EPUB/images/0001.png'), image)
            self.assertIn(b'media-type="image/png"', archive.read('EPUB/package.opf'))
        restored = restore(self.root, Path(self.work.name) / 'Restore', decode=True)
        self.assertEqual(restored['image_count'], 1)
        self.assertEqual(restored['novel_chapter_count'], 1)
        self.assertEqual(restored['original_image_bytes'], len(image))
        budget = DownloadBudget(self.adapter, max_pages=1)
        with self.assertRaises(ArchiveError):
            budget.consume_novel(chapter)
        budget = DownloadBudget(self.adapter, max_pages=2, max_bytes=len(image)+len(chapter.text_html.encode()))
        budget.consume_novel(chapter)
        self.assertEqual(budget.pages, 2)
        self.assertEqual(budget.chapters, 1)

    def test_embedded_media_requires_complete_declared_supported_images(self):
        for source in ('data:image/png;base64,%%%%', 'data:image/png;base64,SGVsbG8=',
                       'https://tapas.io/remote.png', 'data:image/svg+xml;base64,PHN2Zy8+'):
            parser = NovelHTML('81')
            with self.assertRaises(UnsupportedContent):
                parser.feed(HTML.replace('<strong>', f'<img src="{source}"/><strong>'))
                parser.text()

    def test_illustration_failure_diagnostics_explain_holds_without_payloads(self):
        html = HTML.replace('<strong>', '<img src="data:image/png;base64,SGVsbG8="/><strong>')
        with self.assertRaises(UnsupportedContent) as error:
            self.fragment_of(html)
        self.assertEqual(error.exception.novel_reason, 'illustration_format_incomplete')
        self.assertNotIn('SGVsbG8', str(error.exception))
        self.assertNotIn('Hello', str(error.exception))

    def test_mislabeled_embedded_bitmap_uses_its_original_verified_format(self):
        from PIL import Image
        pixels = io.BytesIO()
        Image.new('RGB', (2, 3), 'red').save(pixels, format='PNG')
        data = pixels.getvalue()
        source = 'data:image/jpeg;base64,' + base64.b64encode(data).decode()
        parser = NovelHTML('81')
        parser.feed(HTML.replace('<strong>', f'<img src="{source}"/><strong>'))
        self.assertIn('images/0001.png', parser.text())
        self.assertEqual(tuple(parser.illustrations), (data,))

    def test_illustration_reference_must_match_the_complete_ordered_manifest(self):
        from comic_archive.novels import validate_fragment
        with self.assertRaises(ArchiveError):
            validate_fragment('<p>Text<img src="images/0001.png" /></p>')
        with self.assertRaises(ArchiveError):
            Episode('81', 'novel', 'Chapter', 1, (), 'tapas_free', content_type='novel',
                    text_html='<p>Text</p>', illustrations=(b'not an image',))

    def test_novel_bulk_hints_do_not_override_authenticated_reader_access(self):
        self.assertEqual(access_state(INFO), 'tapas_free')
        self.assertEqual(access_state(INFO | {'free': False, 'unlocked': True}), 'tapas_unlocked')
        for updates in ({'free': False}, {'free': False, 'must_pay': True}):
            self.assertEqual(access_state(INFO | updates), 'unavailable_or_unverified')
        for updates in ({'scheduled': True}, {'closing_date': 'temporary'}, {'unlocked': 1}):
            transport = Mock()
            transport.get.side_effect = [envelope(INFO | updates), HTML.encode(),
                envelope({'id': 42, 'title': 'Novel', 'url': 'novel', 'book': True, 'comic': False})]
            self.assertEqual(TapasHTTPAdapter(transport=transport).capture('https://tapas.io/episode/81').episodes[0].text_html, fragment())

    def test_http_capture_checks_identity_access_and_novel_series_before_export(self):
        transport = Mock()
        transport.get.side_effect = [envelope(INFO), HTML.encode(),
                                    envelope({'id': 42, 'title': 'Novel', 'url': 'novel', 'book': True, 'comic': False})]
        manifest = TapasHTTPAdapter(transport=transport).capture('https://tapas.io/episode/81')
        self.assertEqual(manifest.episodes[0].content_type, 'novel')
        self.assertEqual(manifest.episodes[0].pages, ())
        self.assertEqual(manifest.episodes[0].text_html, fragment())
        self.assertNotIn('First &', repr(manifest))
        # The sign-in is checked when the step starts, not before each episode.
        self.assertEqual([c.args[0] for c in transport.get.call_args_list], [
            'https://tapas.io/episode/81/info', 'https://tapas.io/episode/81', 'https://tapas.io/series/42'])

    def test_reader_refusal_and_wrong_series_content_stop_novel_capture(self):
        for updates in ({'free': False, 'must_pay': True}, {'free': False}, {'scheduled': True}):
            transport = Mock()
            refused = ArchiveError('Provider refused the reader.')
            refused.source_http_status = 403
            transport.get.side_effect = [envelope(INFO | updates), refused]
            with self.assertRaises(ArchiveError):
                TapasHTTPAdapter(transport=transport).capture('https://tapas.io/episode/81')
            self.assertEqual(transport.get.call_count, 2)
        transport = Mock()
        transport.get.side_effect = [envelope(INFO), HTML.encode(),
                                    envelope({'id': 42, 'title': 'Comic', 'url': 'comic', 'book': False, 'comic': True})]
        with self.assertRaises(ArchiveError):
            TapasHTTPAdapter(transport=transport).capture('https://tapas.io/episode/81')

    def test_unexpected_series_content_flags_hold_before_metadata_html(self):
        for flags in ({'book': {}, 'comic': False}, {'book': True, 'comic': []},
                      {'book': True, 'comic': True}, {'book': 1, 'comic': False}):
            transport = Mock()
            transport.get.side_effect = [envelope({'user': {'id': 11}}),
                                        envelope({'id': 42, 'title': 'Novel', 'url': 'novel'} | flags)]
            with self.assertRaises(UnsupportedContent):
                TapasHTTPAdapter(transport=transport).series_metadata('42')
            self.assertEqual(transport.get.call_count, 2)

    @patch('builtins.print')
    def test_legacy_novel_holds_require_fresh_authorization_and_never_grant_access(self, output):
        self.seed(legacy=True)
        self.adapter.denied.add('82')
        result = archive_discovered(self.adapter, self.root, download_workers=2)
        self.assertEqual(result['archived_episode_ids'], ['81'])
        self.assertEqual(result['unavailable_episode_ids'], ['82'])
        self.assertEqual(result['downloaded_chapters'], 1)
        self.assertEqual(result['downloaded_pages'], 1)
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(dict(inventory.db.execute('SELECT id,status FROM episodes')), {'81': 'archived', '82': 'unavailable'})
            self.assertEqual(inventory.status()['series_without_scan_checkpoint_count'], 1)
        self.assertEqual(verify(self.root, decode_images=True), [])

    @patch('builtins.print')
    def test_chapter_limit_and_byte_limit_retain_unfinished_candidates(self, output):
        self.seed()
        first = archive_discovered(self.adapter, self.root, max_pages=1, download_workers=2)
        self.assertEqual(first['archived_episode_ids'], ['82'])
        self.assertEqual(first['downloaded_chapters'], 1)
        second = archive_discovered(self.adapter, self.root, max_bytes=1)
        self.assertEqual(second['archived_episode_ids'], [])
        self.assertEqual(second['downloaded_pages'], 0)
        self.assertEqual(second['downloaded_bytes'], 0)
        third = archive_discovered(self.adapter, self.root, max_bytes=len(fragment().encode()))
        self.assertEqual(third['archived_episode_ids'], ['81'])
        self.assertEqual(third['downloaded_chapters'], 1)
        self.assertEqual(verify(self.root), [])

    @patch('builtins.print')
    def test_novel_series_discovery_removes_the_old_hold_and_daily_preserves_only_free(self, output):
        self.seed(legacy=True)
        result = sync(self.adapter, self.root, refresh_lists=False, free_only=True)
        self.assertEqual(result['archived_episode_ids'], ['81'])
        self.assertEqual(result['refresh']['successful_series_checks'], 1)
        self.assertEqual(result['refresh']['series_scan_gaps'], [])
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.pending()[0]['id'], '82')

    @patch('builtins.print')
    def test_fast_metadata_scan_preserves_access_checks_without_assets_and_restores_pacing(self, output):
        self.seed()
        self.adapter.metadata_interval = 2.5
        intervals = []
        original = self.adapter.inspect_series
        def inspect(*args, **kwargs):
            intervals.append(self.adapter.metadata_interval)
            return original(*args, **kwargs)
        self.adapter.inspect_series = inspect
        result = sync(self.adapter, self.root, refresh_lists=False, scan_only=True, metadata_speed='fast')
        self.assertEqual(intervals, [FAST_METADATA_INTERVAL])
        self.assertEqual(self.adapter.metadata_interval, 2.5)
        self.assertEqual(result['archived_episode_ids'], [])
        self.assertEqual(result['downloaded_pages'], 0)
        with self.assertRaises(ArchiveError):
            sync(self.adapter, self.root, refresh_lists=False, metadata_speed='fast')

    @patch('builtins.print')
    def test_novel_export_is_portable_verified_and_reruns_keep_bytes_and_import_time(self, output):
        self.seed()
        archive_discovered(self.adapter, self.root, limit=1)
        path = next(self.root.glob('*/*.epub'))
        before = (path.read_bytes(), path.with_suffix('.json').read_bytes())
        with zipfile.ZipFile(path) as z:
            self.assertEqual(z.namelist(), list(EPUB_FILES))
            self.assertEqual(z.getinfo('mimetype').compress_type, zipfile.ZIP_STORED)
            self.assertIn('尾声'.encode(), z.read('EPUB/chapter.xhtml'))
            self.assertNotIn(b'https://invalid', z.read('EPUB/chapter.xhtml'))
        store = Store(self.root)
        try:
            store.archive(self.adapter.capture_automatic('https://tapas.io/episode/82'), self.adapter, progress=lambda _: None)
        finally:
            store.close()
        self.assertEqual((path.read_bytes(), path.with_suffix('.json').read_bytes()), before)
        self.assertEqual(verify_episode(path), [])

    @patch('builtins.print')
    def test_novel_integrity_failure_and_unsafe_output_are_detected(self, output):
        self.seed()
        archive_discovered(self.adapter, self.root, limit=1)
        path = next(self.root.glob('*/*.epub'))
        metadata = json.loads(path.with_suffix('.json').read_text())
        with zipfile.ZipFile(path) as z:
            members = {name: z.read(name) for name in z.namelist()}
        members['EPUB/chapter.xhtml'] = members['EPUB/chapter.xhtml'].replace(b'<strong>', b'<script>')
        with zipfile.ZipFile(path, 'w') as z:
            for name, data in members.items():
                z.writestr(name, data)
        for item in metadata['content_hashes']:
            item.update(size=len(members[item['file']]), sha256=digest(members[item['file']]))
        path.with_suffix('.json').write_text(json.dumps(metadata))
        self.assertTrue(verify_episode(path))
        with Inventory(self.root) as inventory:
            inventory.reconcile(full=True)
            self.assertEqual(inventory.pending()[0]['error_code'], 'archive_corrupt')

    @patch('builtins.print')
    def test_novel_audit_verifies_every_saved_chapter(self, output):
        self.seed()
        archive_discovered(self.adapter, self.root)
        audit = audit_library(self.root)
        self.assertEqual(audit['verified_inventory_episode_count'], 2)
        self.assertTrue(audit['archive_integrity_passed'])

    def test_model_refuses_active_or_empty_text_and_mixed_comic_text(self):
        for text in ('', '<p></p>', '<script>bad()</script>', '<p onclick="bad()">Text</p>'):
            with self.assertRaises(ArchiveError):
                Episode('81', '42', 'E', 1, (), 'tapas_free', content_type='novel', text_html=text)

    def test_text_and_illustration_limits_refuse_oversized_unreferenced_and_misordered_data(self):
        from test_archive import png
        from comic_archive import novels
        from comic_archive.novels import MAX_ILLUSTRATION_BYTES, MAX_TEXT_BYTES, illustration_names, validate_fragment
        with self.assertRaises(ArchiveError): validate_fragment('<p>' + 'a' * MAX_TEXT_BYTES + '</p>')
        with self.assertRaises(ArchiveError): validate_fragment(b'<p>text</p>')
        for bad in ([png(1)], (b'',), ('text',), (b'\0' * (MAX_ILLUSTRATION_BYTES + 1),)):
            with self.subTest(bad=str(bad)[:30]), self.assertRaises(ArchiveError): illustration_names(bad)
        one, two = png(1), png(2)
        with patch.object(novels, 'MAX_ILLUSTRATIONS', 1), self.assertRaises(ArchiveError):
            illustration_names((one, one))
        with patch.object(novels, 'MAX_ILLUSTRATION_BYTES', len(one) * 2 - 1), self.assertRaises(ArchiveError):
            illustration_names((one, one))
        self.assertEqual(illustration_names((one, one)), ['images/0001.png', 'images/0002.png'])
        validate_fragment('<p>Text<img src="images/0001.png" /><img src="images/0002.png" /></p>', (one, two))
        for fragment_text, images in (('<p>Text</p>', (one,)),
                ('<p><img src="images/0002.png" /><img src="images/0001.png" /></p>', (one, two)),
                ('<p style="color: red">Text</p>', ())):
            with self.subTest(fragment=fragment_text), self.assertRaises(ArchiveError):
                validate_fragment(fragment_text, images)
        validate_fragment('<p style="font-style: italic">Text</p>')

    def test_ambiguous_invalid_or_too_many_embedded_images_hold_the_chapter_with_a_reason(self):
        from test_archive import png
        from comic_archive import novels
        source = 'data:image/png;base64,' + base64.b64encode(png(1)).decode()
        image = f'<img src="{source}"/>'
        cases = (('illustration_source_ambiguous', f'<img src="{source}" srcset="https://invalid.example/a.png"/>', None, 0),
                 ('illustration_base64_invalid', '<img src="data:image/png;base64,AAAAA"/>', None, 0),
                 ('illustration_count_limit', image + image, 'MAX_ILLUSTRATIONS', 1),
                 ('illustration_size_limit', image, 'MAX_ILLUSTRATION_BYTES', 30))
        for reason, markup, constant, value in cases:
            html = HTML.replace('<strong>', markup + '<strong>')
            limit = patch.object(novels, constant, value) if constant else nullcontext()
            with self.subTest(reason=reason), limit:
                with self.assertRaises(UnsupportedContent) as error:
                    parser = NovelHTML('81')
                    parser.feed(html)
                self.assertEqual(error.exception.novel_reason, reason)

    def test_hidden_deeply_nested_or_mismatched_chapter_markup_holds_but_stray_outside_tags_do_not(self):
        container = '<div id="epub-81" class="ep-epub-content">'
        for html in (HTML.replace(container, container[:-1] + ' hidden>'),
                     HTML.replace('<p>First &amp; second.</p>',
                                  '<div>' * 130 + '<p>First &amp; second.</p>' + '</div>' * 130),
                     HTML.replace('<strong>bold</strong>', '<strong>bold</em>')):
            with self.subTest(html=html[-60:]), self.assertRaises(UnsupportedContent) as error:
                parser = NovelHTML('81')
                parser.feed(html)
                parser.text()
            self.assertEqual(error.exception.code, 'novel_manifest_incomplete')
        noisy = '</section>' + HTML.replace('<p>Reader header</p>', '<p>Reader header</i></p></b>')
        self.assertEqual(self.fragment_of(noisy), fragment())

    def fragment_of(self, html):
        parser = NovelHTML('81')
        parser.feed(html)
        return parser.text()

    def test_self_closed_text_tags_stay_balanced_and_an_empty_chapter_is_held(self):
        self.assertIn('<span></span>bold<br />', self.fragment_of(HTML.replace('<strong>bold</strong>', '<span/>bold')))
        empty = '<div id="episode-81"><div id="epub-81" class="ep-epub-content">  </div></div>'
        with self.assertRaises(UnsupportedContent) as error:
            self.fragment_of(empty)
        self.assertEqual(error.exception.code, 'novel_manifest_incomplete')

    def epub_parts(self):
        series = Series('42', 'Novel')
        episode = Episode('81', '42', 'Chapter', 1, (), 'tapas_free', content_type='novel',
                          text_html='<p>Hello <em>world</em>.</p>')
        text = episode.text_html.encode()
        meta = {'format': 'epub', 'source': 'tapas', 'series_id': '42', 'source_episode_id': '81', 'page_count': 0,
                'chapter_count': 1, 'content_type': 'novel', 'character_count': len('Hello world.'),
                'text_sha256': digest(text), 'text_size': len(text)}
        return epub_entries(series, episode, '2026-01-01T00:00:00Z'), meta

    def verify_package(self, entries, meta, deflate_mimetype=False):
        meta = meta | {'content_hashes': [{'file': name, 'sha256': digest(data), 'size': len(data)}
                                          for name, data in entries.items()]}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as z:
            for name, data in entries.items():
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                if deflate_mimetype and name == 'mimetype': info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, data)
        buffer.seek(0)
        return verify_episode_contents(buffer, meta)

    def test_characters_xml_cannot_hold_are_left_out_of_titles_creators_and_chapter_text(self):
        _, meta = self.epub_parts()
        entries = epub_entries(Series('42', 'Novel\x01', ('Writer\x0b',)),
                               Episode('81', '42', 'Chapter\x0c\ufffe', 1, (), 'tapas_free', content_type='novel',
                                       text_html='<p>Hello <em>world</em>.</p>'), '2026-01-01T00:00:00Z')
        self.assertEqual(self.verify_package(entries, meta), [])
        self.assertIn(b'<dc:creator>Writer</dc:creator>', entries['EPUB/package.opf'])
        self.assertIn(b'<h1>Chapter</h1>', entries['EPUB/chapter.xhtml'])
        self.assertIn('<p>First second.</p>', self.fragment_of(HTML.replace('First &amp; second.', 'First\x08 &#8;second.')))

    def test_standalone_xml_parser_permits_declarations_but_refuses_other_instructions(self):
        declaration = b'<?xml version="1.0" encoding="UTF-8"?>'
        self.assertEqual(passive_xml(declaration + b'<p>Saved text.</p>').text, 'Saved text.')
        for document in (declaration + b'<?extension value?><p/>',
                         declaration + b'<p><?extension value?></p>'):
            with self.subTest(document=document), self.assertRaisesRegex(ValueError, 'Processing instructions'):
                passive_xml(document)

    def test_epub_with_correct_hashes_but_altered_structure_or_metadata_fails_verification(self):
        corrupt = ['Unreadable, incomplete or corrupt archive/metadata']
        entries, meta = self.epub_parts()
        self.assertEqual(self.verify_package(entries, meta), [])
        def edited(name, old, new):
            entries, meta = self.epub_parts()
            self.assertIn(old, entries[name])
            entries[name] = entries[name].replace(old, new, 1)
            return entries, meta
        entries, meta = self.epub_parts()
        cases = {'mimetype stored compressed': (entries, meta, True),
                 'two chapters claimed': (entries, meta | {'chapter_count': 2}, False),
                 'doctype in nav': (*edited('EPUB/nav.xhtml', b'?>', b'?><!DOCTYPE html>'), False),
                 'package from another path': (*edited('META-INF/container.xml', b'EPUB/package.opf', b'EPUB/other.opf'), False),
                 'package version': (*edited('EPUB/package.opf', b'version="3.0"', b'version="2.0"'), False),
                 'identity of another episode': (entries, meta | {'source_episode_id': '82'}, False),
                 'chapter container renamed': (*edited('EPUB/chapter.xhtml', b'<div id="chapter">', b'<div id="other">'), False),
                 'wrong character count': (entries, meta | {'character_count': 99}, False),
                 'wrong text hash': (entries, meta | {'text_sha256': '0' * 64}, False),
                 'wrong text size': (entries, meta | {'text_size': 1}, False),
                 'script in nav': (*edited('EPUB/nav.xhtml', b'</nav>', b'<script></script></nav>'), False),
                 'unsafe style in nav': (*edited('EPUB/nav.xhtml', b'<li>', b'<li style="color: red">'), False),
                 'unknown attribute in nav': (*edited('EPUB/nav.xhtml', b'<li>', b'<li onclick="x()">'), False),
                 'span on a tag that takes none': (*edited('EPUB/nav.xhtml', b'<li>', b'<li colspan="2">'), False),
                 'span not written as a plain number': (*edited(
                     'EPUB/nav.xhtml', b'</nav>', b'<table><tr><td colspan="02">x</td></tr></table></nav>'), False)}
        self.assertEqual(self.verify_package(*edited(
            'EPUB/nav.xhtml', b'</nav>', b'<table><tr><td colspan="2">x</td></tr></table></nav>')), [])
        for name, (package, metadata, deflate) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.verify_package(package, metadata, deflate), corrupt)
        for member in EPUB_FILES[1:]:
            with self.subTest(member=member):
                self.assertEqual(self.verify_package(*edited(member, b'?>', b'?><?sample instruction?>')), corrupt)

    def test_epub_file_list_rejects_inconsistent_illustration_metadata(self):
        base = [{'file': name, 'size': 1, 'sha256': '0'} for name in EPUB_FILES]
        def image(index, extension='png', size=5):
            return {'file': f'EPUB/images/{index:04d}.{extension}', 'size': size, 'sha256': '0'}
        self.assertEqual(epub_files({'content_hashes': base}), list(EPUB_FILES))
        self.assertEqual(epub_files({'content_hashes': base + [image(1)], 'illustration_count': 1}),
                         [*EPUB_FILES, 'EPUB/images/0001.png'])
        for meta in ({'content_hashes': base, 'illustration_count': -1}, {'content_hashes': base, 'illustration_count': True},
                     {'content_hashes': base, 'illustration_count': 1001}, {'content_hashes': base + [image(1)]},
                     {'content_hashes': base + [image(2)], 'illustration_count': 1},
                     {'content_hashes': base + [image(1, 'bmp')], 'illustration_count': 1},
                     {'content_hashes': base + [image(1, size=0)], 'illustration_count': 1},
                     {'content_hashes': base + [image(1, size=True)], 'illustration_count': 1},
                     {'content_hashes': base + [image(1, size=10 * 1024 * 1024 + 1)], 'illustration_count': 1}):
            with self.subTest(meta=str(meta)[-60:]), self.assertRaises(ValueError):
                epub_files(meta)


if __name__ == '__main__':
    unittest.main()
