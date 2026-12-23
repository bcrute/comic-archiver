"""The window's pages drawn by Qt off-screen and clicked through, against a stand-in for the library.

Nothing here opens a library, signs in anywhere or starts a downloader: the library's calls are answered by FakeActions,
and the window's own steps (sites, folders, the theme, the browser) are recorded by Shell.
"""
import copy
from itertools import product
import os
from types import SimpleNamespace
import unittest
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
# The offscreen Windows plugin does not discover the system fonts itself.
# Use those fonts so layout checks measure real text rather than missing-glyph boxes.
if os.name == 'nt' and os.environ.get('WINDIR'):
    os.environ.setdefault('QT_QPA_FONTDIR', os.path.join(os.environ['WINDIR'], 'Fonts'))
from PySide6 import QtCore, QtGui, QtWidgets  # noqa: E402

from comic_archive import app_actions, dashboard_model, license_texts, storage_model, window_library, window_pages, window_style  # noqa: E402

Q = SimpleNamespace(QtCore=QtCore, QtGui=QtGui, QtWidgets=QtWidgets)
NOW = 1_000_000.0
TASK = 'job-' + 'a' * 24
ROOT = '/home/someone/Comic Archiver'
FOLDER = ROOT + '/tapas/Library'
LOCATIONS = [{'id': 'device', 'label': 'This device', 'files': 120, 'episodes': 60, 'bytes': 3_000_000_000, 'connected': True},
             {'id': 'b2', 'label': 'Backblaze B2', 'files': 20, 'episodes': 10, 'bytes': 500_000_000, 'connected': True}]
SITES = {'tapas': 'Tapas', 'tappytoon': 'Tappytoon', 'webtoon': 'Webtoon', 'later': 'Elsewhere'}
APP = None


def setUpModule():
    global APP
    APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    families = QtGui.QFontDatabase.families()
    if not families:
        raise RuntimeError('Layout checks require fonts; Qt has no font families loaded.')
    if os.name == 'nt' and os.environ.get('QT_QPA_PLATFORM') == 'offscreen':
        family = 'Segoe UI' if 'Segoe UI' in families else 'Arial'
        if family not in families:
            raise RuntimeError('Offscreen Windows layout checks require the system GUI fonts.')
        APP.setFont(QtGui.QFont(family, 9))


def settle():
    """Let timers set to fire at once (a refresh soon after an action) run."""
    for _ in range(3):
        APP.processEvents()


def pick(combo, data):
    """Choose in a drop-down as a person does: the choice changes, then it is reported."""
    index = combo.findData(data)
    combo.setCurrentIndex(index)
    combo.activated.emit(index)


def type_into(field, text):
    field.setText(text)
    field.textEdited.emit(text)


class FakeActions:
    """The library's calls, answered from plain data; each call is recorded, and any can be made to be refused."""

    def __init__(self, site='tapas'):
        self.site = site
        self.calls, self.refused, self.kept = [], {}, []
        self.cloud_offered, self.summary_fails, self.task_result = True, False, None
        self.reading = {
            'status': {'session_configured': True, 'worker': {'reported_state': 'ready'}, 'episodes_by_status': {'archived': 60}},
            'account': {'status': 'stopped', 'configured': True, 'speed': 'fast'},
            'site_auth': {'status': 'idle'},
            'cloud': {'storage': 'shared', 'pending_test_cleanup': [],
                      'targets': [{'provider': 'b2', 'connected': True, 'tested': True, 'enabled': False,
                                   'bucket': 'comic-library-0123', 'verified': 9, 'pending': 1, 'failed': 0}]},
            'cloud_auth': {'status': 'idle'},
            'network': {'wifi_only': True, 'allowed': True}}

    def record(self, name, *args, **options):
        self.calls.append((name, args, options))
        if name in self.refused:
            raise app_actions.Refused('request_unavailable', self.refused[name])

    def named(self, name):
        return [call for call in self.calls if call[0] == name]

    def context(self):
        self.record('context')
        return {'sites': [{'key': key, 'name': name, 'available': key != 'later', 'current': key == self.site}
                          for key, name in SITES.items()],
                'library_folder': FOLDER, 'library_root': ROOT,
                'cloud_offered': self.cloud_offered, 'workspace_id': '0123456789abcdef0123456789abcdef'}

    def support_records(self):
        self.record('support_records')
        return (f'=== {SITES[self.site]}: episodes not saved\nseries 11 episode 22: failed job_failed\n'
                f'This step stopped in {FOLDER}/x.cbz', FOLDER.rsplit('/', 2)[0])

    def poll(self, task=None, network=True, cloud=True, library=False, refresh=False):
        self.record('poll', task=task, network=network, cloud=cloud, library=library, refresh=refresh)
        value = copy.deepcopy(self.reading)
        if not cloud:
            del value['cloud'], value['cloud_auth']
        if not network:
            del value['network']
        if library:
            value['summary'] = False if self.summary_fails else {'episode_count': 70, 'file_count': 140, 'locations': LOCATIONS}
        if task is not None and self.task_result is not None:
            value['task'] = self.task_result
        return value

    def account(self, **changes):
        self.reading['account'].update(changes)
        return copy.deepcopy(self.reading['account'])

    def go(self):
        self.record('go')
        self.reading['status']['worker'] = {'reported_state': 'busy'}
        return self.account(status='running', phase='archive')

    def pause(self):
        self.record('pause')
        return self.account(status='stopped')

    def signin(self):
        self.record('signin')
        self.reading['site_auth'] = {'status': 'running'}
        return {'status': 'running'}

    def sign_out(self):
        self.record('sign_out')
        self.reading['status']['session_configured'] = False
        return {'status': 'signed_out', 'kept': self.kept}

    def speed(self, value):
        self.record('speed', value)
        return self.account(speed=value)

    def download_types(self, value):
        self.record('download_types', value)
        return self.account(download_types=value)

    def wifi_only(self, value):
        self.record('wifi_only', value)
        self.reading['network'] = {'wifi_only': value, 'allowed': True}

    def choose_storage(self, chosen, targets):
        self.record('choose_storage', chosen, targets)
        for target in self.reading['cloud']['targets']:
            target['enabled'] = target['provider'] == chosen
        return copy.deepcopy(self.reading['cloud'])

    def cloud_confirm(self, provider, use):
        self.record('cloud_confirm', provider, use)
        for target in self.reading['cloud']['targets']:
            target.update(confirmed=True, enabled=target['enabled'] and use)
        return copy.deepcopy(self.reading['cloud'])

    def cloud_storage(self, mode):
        self.record('cloud_storage', mode)
        self.reading['cloud']['storage'] = mode
        self.reading['cloud']['sharing_storage'] = mode
        return copy.deepcopy(self.reading['cloud'])

    def cloud_signin(self, provider, credentials):
        self.record('cloud_signin', provider, credentials)
        self.reading['cloud_auth'] = {'status': 'connected', 'provider': provider}
        return {'status': 'running', 'provider': provider}

    def cloud_cancel(self):
        self.record('cloud_cancel')
        self.reading['cloud_auth'] = {'status': 'cancelled'}
        return {'status': 'cancelled'}

    def cloud_test(self):
        self.record('cloud_test')
        return {'task_id': TASK}

    def cloud_upload(self):
        self.record('cloud_upload')
        return {'task_id': TASK}

    def cloud_cleanup(self, test_id):
        self.record('cloud_cleanup', test_id)
        return {'task_id': TASK}

    def episode_inventory(self, series_id=None, offset=0, provider=None, **options):
        from comic_archive.comic_selection import includes
        self.record('episode_inventory', series_id=series_id, offset=offset, provider=provider, **options)
        saved_only = options.get('saved_only', False)
        if series_id is None:
            return {'initialized': True, 'items': [{'id': '42', 'title': 'Sample series', 'episodes': 1 if saved_only else 2, 'saved': 1,
                                                         'formats': ['CBZ'], 'access_kinds': ['free', 'limited'],
                                                         'selected': includes(
                                                             getattr(self, 'comic_policies', {}).get(provider, {'default': True, 'exceptions': []}), '42')}],
                    'next_offset': None,
                    'comic_selection': getattr(self, 'comic_policies', {}).get(provider, {'default': True, 'exceptions': []})}
        return {'initialized': True, 'items': [
            {'id': '81', 'title': 'First', 'episode_number': 1, 'status': 'archived', 'access_state': 'tapas_free', 'format': 'CBZ', 'access_kind': 'free'},
            *([] if saved_only else [{'id': '82', 'title': 'Second', 'episode_number': 2, 'status': 'queued',
                                     'access_state': 'tapas_limited', 'format': None, 'access_kind': 'limited'}])],
            'next_offset': None}

    def choose_comics(self, chosen, provider=None, series_id=None, **options):
        self.record('choose_comics', chosen, provider=provider, series_id=series_id, **options)
        if not hasattr(self, 'comic_policies'):
            self.comic_policies = {}
        keys = [provider] if provider is not None else ['tapas', 'webtoon', 'tappytoon']
        for key in keys:
            policy = self.comic_policies.setdefault(key, {'default': True, 'exceptions': []})
            if options.get('episode_id'):
                policy.setdefault('episode_choices', {})[options['episode_id']] = (series_id, chosen)
            elif series_id is None:
                self.comic_policies[key] = {'default': chosen, 'exceptions': []}
            else:
                policy['exceptions'] = [] if chosen == policy['default'] else [series_id]
        return keys

    def get_episode_list(self):
        self.record('get_episode_list')
        return self.account(status='running', list_only=True, episode_list_ready=False)

    def library_comic_choices(self):
        policies = getattr(self, 'comic_policies', {})
        return {key: policies.get(key, {'default': True, 'exceptions': []})
                for key in ('tapas', 'webtoon', 'tappytoon')}

    def saved_files(self, **options):
        self.record('saved_files', **options)
        if options.get('summary'):
            if self.summary_fails:
                raise app_actions.Refused('request_unavailable', 'Counts unavailable')
            return {'episode_count': 70, 'file_count': 140, 'locations': LOCATIONS}
        raise AssertionError('The dashboard requests summary counts only')


class Shell:
    """The window around the pages: runs work at once (or holds it, to look at the pages while it runs) and records the
    window's own steps."""

    def __init__(self):
        self.calls, self.held, self.is_dark, self.answer = [], None, False, True
        self.open, self.chosen, self.opens = ['tapas'], 'tapas', False
        self.cleared_lists = {}
        self.refreshing_lists = {}
        self.list_modes = {}

    def episode_list_only(self, workspace, provider):
        return self.list_modes.get((workspace, provider), False)

    def set_episode_list_only(self, workspace, provider, enabled):
        self.list_modes[workspace, provider] = enabled
        return True

    def episode_list_cleared(self, workspace, provider):
        return self.cleared_lists.get((workspace, provider), False)

    def set_episode_list_cleared(self, workspace, provider, cleared):
        self.cleared_lists[workspace, provider] = cleared
        return True

    def episode_list_refreshing(self, workspace, provider):
        return self.refreshing_lists.get((workspace, provider), False)

    def set_episode_list_refreshing(self, workspace, provider, refreshing):
        self.refreshing_lists[workspace, provider] = refreshing
        return True

    def open_sites(self):
        return list(self.open)

    def chosen_site(self):
        return self.chosen

    def run(self, work, done):
        if self.held is not None:
            self.held.append((work, done))
        else:
            self.finish(work, done)

    @staticmethod
    def finish(work, done):
        try:
            value = work()
        except app_actions.Refused as refused:
            done(None, str(refused))
            return
        done(value, None)

    def release(self, order=None):
        held, self.held = self.held, None
        for index in order or range(len(held)):
            self.finish(*held[index])

    def dark(self):
        return self.is_dark

    def toggle_theme(self):
        self.calls.append(('toggle_theme',))
        self.is_dark = not self.is_dark

    def open_url(self, url):
        self.calls.append(('open_url', url))

    def open_folder(self):
        self.calls.append(('open_folder',))

    def show_file(self, path):
        self.calls.append(('show_file', path))

    def choose_site(self, key, then=None):
        """Recorded; with opens set, the site opens and is chosen as the window's does, then then() follows."""
        self.calls.append(('choose_site', key))
        if self.opens:
            self.chosen = key
            if key not in self.open:
                self.open.append(key)
            if then is not None:
                then()

    def choose_location(self):
        self.calls.append(('choose_location',))

    def ask(self, text):
        self.calls.append(('ask', text))
        return self.answer


class PagesCase(unittest.TestCase):
    def setUp(self):
        self.actions, self.shell, self.clock = FakeActions(), Shell(), [NOW]
        self.sites = {'tapas': self.actions, 'tappytoon': FakeActions('tappytoon'), 'webtoon': FakeActions('webtoon')}
        self.window = QtWidgets.QMainWindow()
        self.pages = window_pages.Pages(Q, self.shell, self.sites.__getitem__, now=lambda: self.clock[0])
        self.window.setCentralWidget(self.pages.widget)
        # The shell applies the product stylesheet before showing its window.
        window_pages.paint(Q, self.window, self.shell.dark())
        self.window.resize(1180, 900)
        self.window.show()
        self.addCleanup(self.close)

    def close(self):
        self.window.close()
        self.window.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def open(self, route=None):
        self.pages.reopened()
        if route is not None:
            self.pages.go_to(route)

    @property
    def dashboard(self):
        return self.pages.dashboard

    @property
    def card(self):
        """The chosen site's card."""
        return self.pages.dashboard.cards[self.shell.chosen]

    def fields(self, key=None):
        """A site's card as {field: value}."""
        card = self.pages.dashboard.cards[key or self.shell.chosen]
        return {(name.property('fieldKey') or name.text()): (value.currentText() or value.placeholderText()) if isinstance(value, QtWidgets.QComboBox) else value.text()
                for name, value in card.cells}

    @property
    def settings(self):
        return self.pages.settings



class HelperTests(unittest.TestCase):
    def test_mockup_symbols_paint_visible_distinct_shapes(self):
        from comic_archive.window_art import icon
        setUpModule()
        painted = []
        for name in ('clock', 'storage', 'folder', 'dashboard', 'library', 'settings', 'play', 'pause', 'check'):
            image = icon(Q, name, '#ffffff').pixmap(24, 24).toImage()
            pixels = {(x, y) for x in range(image.width()) for y in range(image.height())
                      if image.pixelColor(x, y).alpha() > 100}
            self.assertGreater(len(pixels), 10, name)
            self.assertNotIn(pixels, painted, name)
            painted.append(pixels)

    def test_single_line_labels_preserve_full_text_and_spaces_in_paths(self):
        label = window_pages.Kit(Q, lambda target: None).single_line('Folder with  two spaces\nNext line')
        self.addCleanup(label.deleteLater)
        expected = 'Folder with  two spaces Next line'
        self.assertEqual(label.text(), expected)
        self.assertEqual(label.toolTip(), expected)
        self.assertEqual(label.accessibleDescription(), expected)

    def test_routes_lead_to_a_page_that_exists_and_a_tab_that_is_offered(self):
        self.assertEqual(window_pages.route_of('settings', True), 'settings/downloads')
        self.assertEqual(window_pages.route_of('settings/storage', True), 'settings/downloads')
        self.assertEqual(window_pages.route_of('settings/b2', True), 'settings/b2')
        self.assertEqual(window_pages.route_of('settings/b2', False), 'settings/downloads')
        self.assertEqual(window_pages.route_of('library', False), 'library')
        self.assertEqual(window_pages.route_of('https://example.com', True), 'dashboard')

    def test_lists_become_lines_and_keys_lose_stray_spaces(self):
        self.assertEqual(window_pages.flat('<ul><li>One</li><li>Two</li></ul>After'),
                         '<br>&nbsp;&nbsp;•&nbsp;One<br>&nbsp;&nbsp;•&nbsp;Two<br>After')
        self.assertEqual(window_pages.clean_key(' K001 abc\n\tdef '), 'K001abcdef')

    def test_rich_text_has_its_lines_spaced_for_reading(self):
        self.assertEqual(window_pages.prose('<ul><li>One</li></ul>'),
                         f'<div style="line-height: {window_style.LINE_HEIGHT}%"><br>&nbsp;&nbsp;•&nbsp;One<br></div>')

    def test_painting_sets_the_style_sheet_and_the_colour_of_links(self):
        setUpModule()
        window = QtWidgets.QWidget()
        self.addCleanup(window.deleteLater)
        for dark in (True, False):
            window_pages.paint(Q, window, dark)
            self.assertEqual(window.styleSheet(), window_style.stylesheet(dark))
            # On the application's palette, which the style sheet builds every widget's own from.
            for role in (QtGui.QPalette.ColorRole.Link, QtGui.QPalette.ColorRole.LinkVisited):
                self.assertEqual(APP.palette().color(role).name(), window_style.colours(dark)['accent'])


class EpisodeLibraryTests(PagesCase):
    def test_search_opens_a_collapsed_site_and_protects_hidden_choices(self):
        self.open('library')
        page = self.pages.library
        page.query.setText('sample')
        page.initial.setCurrentIndex(19)
        page.refresh_view()
        self.assertTrue(page.tree.topLevelItem(0).isExpanded())
        self.assertEqual(self.actions.named('episode_inventory')[-1][2]['initial'], 'S')
        self.assertFalse(page.selection.isEnabled())
        page.choose(False)
        self.assertFalse(self.actions.named('choose_comics'))
        page.order.setCurrentIndex(1)
        page.clear.click()
        page.refresh_view()
        self.assertFalse(page.tree.topLevelItem(0).isExpanded())
        self.assertTrue(page.selection.isEnabled())
        self.assertEqual(page.order.currentData(), 'desc')

    def test_edits_invalidate_a_pending_search_and_folder_change_forgets_it(self):
        self.open('library')
        page = self.pages.library
        self.shell.held = []
        page.query.setText('old')
        page.refresh_view()
        page.query.setText('new')
        self.shell.release()
        self.assertFalse(page.tree.isEnabled())
        page.refresh_view()
        self.assertEqual(self.actions.named('episode_inventory')[-1][2]['query'], 'new')
        page.reset()
        self.assertEqual(page.query.text(), '')
        self.assertTrue(page.selection.isEnabled())

    def test_an_edit_during_checkbox_readback_runs_after_the_debounce_elapsed(self):
        self.open('library')
        page = self.pages.library
        self.shell.held = []
        page.query.setText('old')
        page.refresh_view()
        self.shell.finish(*self.shell.held.pop())
        page.query.setText('latest')
        page.timer.stop()
        page.refresh_view()
        self.shell.release()
        self.assertTrue(page.timer.isActive())
        page.refresh_view()
        self.assertEqual(self.actions.named('episode_inventory')[-1][2]['query'], 'latest')
        self.assertTrue(page.tree.isEnabled())

    def test_last_site_card_opens_after_an_in_flight_library_refresh(self):
        self.open('library')
        page = self.pages.library
        self.shell.held = []
        page.refresh_view()
        self.pages.open_download_library('tapas')
        self.shell.release()
        current = page.tree.currentItem()
        self.assertEqual(page.row_key(current), ('tapas', None, None))
        self.assertTrue(current.isExpanded())
        self.assertGreater(current.childCount(), 0)

    def test_zero_episode_series_says_nothing_has_been_listed_yet(self):
        row = {'title': 'New series', 'episodes': 0, 'saved': 0}
        self.assertEqual(window_library.series_columns(row)[1], 'No episodes listed yet')

    def test_library_series_shows_saved_and_listed_counts_in_that_order(self):
        row = {'title': 'Comic', 'episodes': 12, 'saved': 3}
        self.assertEqual(window_library.series_columns(row)[1], '3 saved · 12 listed')

    def test_library_toolbar_only_offers_refresh(self):
        self.open('library')
        buttons = self.pages.library.widget.findChildren(QtWidgets.QPushButton, 'toolbarAction')
        self.assertEqual(buttons, [self.pages.library.refresh])

    def test_list_completion_refreshes_after_current_library_work(self):
        self.open()
        self.card.selection.menu().actions()[1].trigger()
        self.card.action.click()
        self.pages.go_to('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        self.assertIn('Tapas: Getting episode list', page.list_notice.text())
        page.set_busy(True)
        self.actions.account(status='stopped', episode_list_ready=True, episode_list_partial=True)
        self.pages.poll_site('tapas')
        self.assertIn('Tapas: Partial episode list ready', page.list_notice.text())
        self.assertTrue(page.list_refresh_pending)
        page.set_busy(False)
        self.assertFalse(page.list_refresh_pending)
        self.assertTrue(page.tree.topLevelItem(0).isExpanded())

    def test_series_out_of_view_are_named_above_the_list_which_is_read_again_when_they_change(self):
        self.actions.reading['status'].update(series_count=5, listed_series_count=5)
        self.open('library')
        page = self.pages.library
        page.tree.topLevelItem(0).setExpanded(True)
        self.assertEqual((page.list_notice.text(), len(self.actions.named('episode_inventory'))), ('', 1))
        # Free switched off: two series leave the list, the page says so and reads the open site again.
        self.actions.reading['status'].update(listed_series_count=3)
        self.pages.poll_site('tapas')
        self.assertEqual(page.list_notice.text(),
                         "Tapas: Not shown while Free is off: 2 series known only from the site's free listings or public catalog.")
        self.assertEqual(len(self.actions.named('episode_inventory')), 2)
        # Nothing changed: said still, and not read again.
        self.pages.poll_site('tapas')
        self.assertEqual(len(self.actions.named('episode_inventory')), 2)
        # Free switched on again: nothing is said, and the list is read once more for the series that came back.
        self.actions.reading['status'].update(listed_series_count=5)
        self.pages.poll_site('tapas')
        self.assertEqual((page.list_notice.text(), len(self.actions.named('episode_inventory'))), ('', 3))

    def test_unchecking_an_episode_updates_the_series_and_global_mixed_states(self):
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        series = provider.child(0)
        series.setExpanded(True)
        first, second = series.child(0), series.child(1)
        second.setCheckState(0, QtCore.Qt.CheckState.Unchecked)
        self.assertEqual(first.checkState(0), QtCore.Qt.CheckState.Checked)
        self.assertEqual(second.checkState(0), QtCore.Qt.CheckState.Unchecked)
        self.assertEqual(series.checkState(0), QtCore.Qt.CheckState.PartiallyChecked)
        self.assertEqual(page.selection.checkState(), QtCore.Qt.CheckState.PartiallyChecked)
        self.assertEqual(self.actions.named('go'), [])

    def test_expanding_a_mixed_search_result_never_replaces_the_episode_choice(self):
        self.open('library')
        page = self.pages.library
        page.query.setText('sample')
        page.refresh_view()
        series = page.tree.topLevelItem(0).child(0)
        series.setExpanded(True)
        series.child(1).setCheckState(0, QtCore.Qt.CheckState.Unchecked)
        page.clear.click()
        page.refresh_view()
        page.query.setText('series')
        page.refresh_view()
        series = page.tree.topLevelItem(0).child(0)
        self.assertEqual(series.checkState(0), QtCore.Qt.CheckState.PartiallyChecked)
        series.setExpanded(True)
        self.assertEqual(len(self.actions.named('choose_comics')), 1)
        self.assertEqual(series.checkState(0), QtCore.Qt.CheckState.PartiallyChecked)

    def test_refresh_restores_open_rows_and_the_current_episode(self):
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        series = provider.child(0)
        series.setExpanded(True)
        page.tree.setCurrentItem(series.child(1))

        page.refresh.click()

        provider = page.tree.topLevelItem(0)
        series = provider.child(0)
        self.assertTrue(provider.isExpanded())
        self.assertTrue(series.isExpanded())
        self.assertEqual(series.childCount(), 2)
        self.assertEqual(page.tree.currentItem(), series.child(1))
        self.assertEqual(self.actions.named('choose_comics'), [])

    def test_failed_refresh_keeps_the_open_rows(self):
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        self.actions.refused['episode_inventory'] = 'PRIVATE refusal'

        page.refresh.click()

        self.assertEqual(page.tree.topLevelItem(0), provider)
        self.assertTrue(provider.isExpanded())
        self.assertIn('Could not refresh', page.notice.text())
        self.assertNotIn('PRIVATE', page.notice.text())

    def test_choices_stay_disabled_until_the_saved_checkmarks_are_read_back(self):
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        self.shell.held = []
        provider.child(0).setCheckState(0, QtCore.Qt.CheckState.Unchecked)
        self.assertTrue(page.changing)
        self.assertFalse(page.tree.isEnabled())
        self.assertFalse(page.selection.isEnabled())
        page.selection.click()
        self.assertEqual(self.actions.named('choose_comics'), [])
        # Finish the write while keeping its readback queued, to expose the
        # real asynchronous interval in which stale checks must stay disabled.
        self.shell.finish(*self.shell.held.pop(0))
        self.assertTrue(page.changing)
        self.assertFalse(page.selection.isEnabled())
        self.shell.release()
        self.assertFalse(page.changing)
        self.assertTrue(page.tree.isEnabled())
        self.assertEqual(provider.child(0).checkState(0), QtCore.Qt.CheckState.Unchecked)
        self.assertEqual(len(self.actions.named('choose_comics')), 1)

    def test_failed_comic_write_restores_the_saved_checkmark_without_a_download(self):
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        self.actions.refused['choose_comics'] = 'PRIVATE refusal'
        provider.child(0).setCheckState(0, QtCore.Qt.CheckState.Unchecked)
        self.assertEqual(provider.child(0).checkState(0), QtCore.Qt.CheckState.Checked)
        self.assertIn('Could not apply', page.notice.text())
        self.assertNotIn('PRIVATE', page.notice.text())
        self.assertEqual(self.actions.named('go'), [])

    def test_comic_checkboxes_default_on_and_keep_expanded_episode_rows_when_changed(self):
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        series = provider.child(0)
        series.setExpanded(True)
        self.assertEqual(series.checkState(0), QtCore.Qt.CheckState.Checked)
        polls = len(self.actions.named('poll'))
        series.setCheckState(0, QtCore.Qt.CheckState.Unchecked)
        settle()
        self.assertGreater(len(self.actions.named('poll')), polls)
        self.assertEqual(series.checkState(0), QtCore.Qt.CheckState.Unchecked)
        self.assertTrue(series.isExpanded())
        self.assertEqual(series.childCount(), 2)
        self.assertEqual(len(self.actions.named('choose_comics')), 1)
        self.assertEqual(self.actions.named('go'), [])

    def test_check_and_uncheck_all_update_loaded_rows_without_starting_a_download(self):
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        series = provider.child(0)
        self.assertEqual(page.selection.checkState(), QtCore.Qt.CheckState.Checked)
        self.assertEqual(page.selection.text(), 'Uncheck all')
        page.selection.click()
        self.assertEqual(series.checkState(0), QtCore.Qt.CheckState.Unchecked)
        self.assertEqual(page.selection.checkState(), QtCore.Qt.CheckState.Unchecked)
        self.assertEqual(page.selection.text(), 'Check all')
        page.selection.click()
        self.assertEqual(series.checkState(0), QtCore.Qt.CheckState.Checked)
        self.assertEqual(page.selection.checkState(), QtCore.Qt.CheckState.Checked)
        self.assertEqual(page.selection.text(), 'Uncheck all')
        self.assertEqual(len(self.actions.named('choose_comics')), 2)
        self.assertEqual(self.actions.named('go'), [])

    def test_header_checkbox_reads_mixed_policy_before_expanding_any_provider(self):
        self.actions.comic_policies = {'tapas': {'default': True, 'exceptions': ['42']}}
        self.open('library')
        page = self.pages.library
        self.assertEqual(self.actions.named('episode_inventory'), [])
        self.assertEqual(page.selection.checkState(), QtCore.Qt.CheckState.PartiallyChecked)
        self.assertEqual(page.selection.text(), 'Check all')
        page.selection.click()
        self.assertEqual(page.selection.checkState(), QtCore.Qt.CheckState.Checked)
        self.assertEqual(self.actions.named('choose_comics'),
                         [('choose_comics', (True,), {'provider': None, 'series_id': None})])

    def test_expand_reads_index_lazily_and_dashboard_renders_do_not_rebuild_or_poll_it(self):
        self.open('library')
        page = self.pages.library
        self.assertEqual(self.actions.named('episode_inventory'), [])
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        self.assertEqual(len(self.actions.named('episode_inventory')), 1)
        series = provider.child(0)
        self.assertEqual(series.text(1), '1 saved · 2 listed')
        series.setExpanded(True)
        self.assertEqual([series.child(i).text(1) for i in range(2)], ['Saved', 'Pending'])
        self.assertEqual(series.text(2), 'CBZ')
        self.assertEqual(series.text(3), 'Mixed')
        self.assertEqual(series.child(0).text(2), 'CBZ')
        self.assertEqual(series.child(1).text(2), 'Unknown')
        self.assertEqual(series.child(1).text(3), 'Limited')
        for _ in range(3):
            self.pages.render()
        self.assertTrue(series.isExpanded())
        self.assertEqual(len(self.actions.named('episode_inventory')), 2)
        self.assertEqual(series.child(0).checkState(0), QtCore.Qt.CheckState.Checked)

    def test_more_episodes_append_to_the_same_series_and_replace_the_paging_row(self):
        original = self.actions.episode_inventory
        def paged(series_id=None, offset=0, provider=None):
            result = original(series_id, offset, provider)
            if series_id is not None:
                result['items'] = result['items'][offset:offset + 1]
                result['next_offset'] = 1 if offset == 0 else None
            return result
        self.actions.episode_inventory = paged
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        series = provider.child(0)
        series.setExpanded(True)
        self.assertEqual(series.child(1).text(0), 'More episodes…')
        series.child(1).setExpanded(True)
        self.assertEqual(series.childCount(), 2)
        self.assertEqual([series.child(index).text(1) for index in range(2)], ['Saved', 'Pending'])
        self.assertTrue(series.isExpanded())

    def test_late_index_response_cannot_populate_a_new_library_tree(self):
        self.open('library')
        page = self.pages.library
        self.shell.held = []
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        page.reset()
        self.shell.release()
        self.assertEqual(page.tree.topLevelItem(0).childCount(), 0)
        self.assertFalse(page.tree.topLevelItem(0).isExpanded())

    def test_failed_index_read_retries_on_expansion_without_changing_download_controls(self):
        self.open('library')
        page = self.pages.library
        provider = page.tree.topLevelItem(0)
        self.actions.refused['episode_inventory'] = 'Private refusal'
        provider.setExpanded(True)
        self.assertEqual(provider.text(1), 'Could not read · retry')
        del self.actions.refused['episode_inventory']
        provider.setExpanded(False)
        provider.setExpanded(True)
        self.assertEqual(provider.childCount(), 1)
        self.assertEqual(self.actions.named('go'), [])


class DashboardTests(PagesCase):
    def test_checking_and_saving_estimates_follow_the_chosen_mode(self):
        self.open()
        state = self.pages.state
        state.account.update(configured=True, status='stopped', download_types={'bought': True, 'free': False, 'limited': False, 'unclassified': False})
        state.status.update(listed_series_count=801, series_bulk='on', episodes_by_status={}, estimate={'waiting_episodes': 8824, 'unchecked_series': 618,
            'left_bytes': 473_120_000_000, 'free_bytes': 500_000_000_000,
            'work': {'saves': 8824, 'file_checks': 618, 'list_checks': 618, 'check_pace': 12, 'save_pace': 7.4}})
        for list_only in (False, True):
            with mock.patch.object(self.pages, 'episode_list_only', return_value=list_only):
                self.pages.render()
                settle()
            labels = self.card.work_labels
            self.assertEqual((labels['check'].text(), labels['check_time'].text()), ('618 series to check', '~2 hr'))
            self.assertTrue(self.card.paid_scope.isVisible())
            self.assertIn('Search all 801 series for unlocks', self.card.paid_scope.text())
            self.assertIn('Choose Episode files' if list_only else 'No picks needed', self.card.paid_scope.text())
            self.assertTrue(labels['check'].isVisible())
            self.assertEqual(labels['save'].isVisible(), not list_only)
            self.assertEqual(labels['estimated_space'].isVisible(), not list_only)
            self.assertFalse(any(widget.isVisible() for widget in self.card.legacy_estimates))
            if not list_only:
                self.assertEqual((labels['save'].text(), labels['save_time'].text(), labels['space'].text()),
                                 ('8,824 episodes to save', '~18 hr', '~176 GB'))
            if destination := os.environ.get('COMIC_WORK_LAYOUT_ARTIFACTS'):
                from pathlib import Path
                mode = 'list-only' if list_only else 'downloads'
                self.assertTrue(self.card.widget.grab().save(str(Path(destination) / f'desktop-{mode}.png')))

    def test_the_dashboard_ends_with_the_installed_version(self):
        self.open()
        line, page = self.dashboard.version, self.dashboard.widget.widget()
        self.assertEqual(line.text(), 'Version ' + license_texts.version())
        self.assertTrue(line.isVisibleTo(page))
        # Nothing the page shows comes after it.
        foot = line.mapTo(page, QtCore.QPoint(0, 0)).y()
        after = [label.text() for label in page.findChildren(QtWidgets.QLabel)
                 if label is not line and label.isVisibleTo(page) and label.mapTo(page, QtCore.QPoint(0, 0)).y() > foot]
        self.assertEqual(after, [])

    def test_unreadable_choices_are_not_displayed_as_all_types(self):
        self.actions.account(status='held', code='controller_failed', download_types=None)
        self.open()
        self.assertEqual(self.card.selection.text(), 'Download: Unavailable')
        self.assertTrue(self.card.selection.isEnabled())

    def test_download_choices_are_per_provider_and_do_not_focus_another_card(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open()
        self.window.activateWindow()
        area = self.dashboard.widget
        area.ensureWidgetVisible(self.card.selection)
        self.card.selection.setFocus()
        settle()
        self.assertTrue(self.card.selection.hasFocus())
        position = area.verticalScrollBar().value()
        self.shell.held = []
        choices = dict(bought=True, free=False, limited=False, unclassified=False)
        self.pages.download_types(choices, 'tapas')
        settle()
        self.assertFalse(self.card.selection.isEnabled())
        self.assertFalse(self.dashboard.cards['webtoon'].speed.hasFocus())
        self.assertEqual(area.verticalScrollBar().value(), position)
        self.shell.release()
        settle()
        self.assertEqual(self.actions.named('download_types')[0][1], (choices,))
        self.assertFalse(self.sites['webtoon'].named('download_types'))
        self.assertEqual(self.card.selection.text(), 'Download: Paid series')
        self.assertFalse(self.dashboard.cards['webtoon'].speed.hasFocus())
        self.assertEqual(self.dashboard.cards['webtoon'].selection.text(), 'Download: All types')

    def test_download_choice_dialog_checkbox_save_cancel_and_empty_selection(self):
        self.open()
        choices = dict(bought=True, free=False, limited=False, unclassified=False)
        for accept, use_thorough in ((False, True), (True, False), (True, True)):
            self.actions.account(download_types=dict.fromkeys(choices, True))
            self.pages.poll_site("tapas")
            self.shell.is_dark = accept
            window_pages.paint(Q, self.window, accept)
            self.pages.render()
            observations, errors = [], []
            before = len(self.actions.named('download_types'))

            def close_owned_dialogs():
                for widget in APP.topLevelWidgets():
                    if isinstance(widget, QtWidgets.QDialog) and widget.parentWidget() is self.pages.widget:
                        widget.reject()

            def answer():
                try:
                    dialog = APP.activeModalWidget()
                    self.assertEqual(dialog.grab().toImage().pixelColor(4, 4).name(),
                                     window_style.colours(accept)['page'])
                    checks = {check.objectName().removeprefix('downloadType_'): check
                              for check in dialog.findChildren(QtWidgets.QCheckBox) if check.objectName().startswith('downloadType_')}
                    thorough = dialog.findChild(QtWidgets.QCheckBox, 'thoroughOwnership')
                    self.assertFalse(thorough.isVisible())
                    self.assertEqual(set(checks), set(choices))
                    buttons = dialog.findChild(QtWidgets.QDialogButtonBox)
                    save = buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Save)
                    for check in checks.values():
                        check.setChecked(False)
                    observations.append(save.isEnabled())
                    checks['bought'].setChecked(True)
                    self.assertTrue(thorough.isVisible())
                    self.assertTrue(thorough.isChecked())
                    if not use_thorough:
                        thorough.click()
                    checks['free'].setChecked(True)
                    self.assertFalse(thorough.isVisible())
                    checks['free'].setChecked(False)
                    self.assertEqual(thorough.isChecked(), use_thorough)
                    observations.append(save.isEnabled())
                    buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Save if accept
                                   else QtWidgets.QDialogButtonBox.StandardButton.Cancel).click()
                except Exception as error:
                    errors.append(type(error).__name__)
                    close_owned_dialogs()

            timeout = QtCore.QTimer(self.window)
            timeout.setSingleShot(True)
            timeout.timeout.connect(close_owned_dialogs)
            timeout.start(3000)
            QtCore.QTimer.singleShot(0, self.window, answer)
            try:
                self.pages.open_download_choices('tapas')
            finally:
                timeout.stop()
                timeout.deleteLater()
            settle()
            self.assertEqual(errors, [])
            self.assertEqual(observations, [False, True])
            self.assertEqual(len(self.actions.named('download_types')), before + int(accept))
            if accept:
                expected = choices if use_thorough else choices | {'thorough_ownership': False}
                self.assertEqual(self.actions.named('download_types')[-1][1], (expected,))

    def test_download_menu_opens_the_right_provider_in_library(self):
        from PySide6 import QtTest

        self.shell.open = list(self.sites)
        actions = self.sites['tapas']
        actions.reading['status']['episode_count'] = 60
        self.open()
        button = self.dashboard.cards['tapas'].selection
        menu = button.menu()
        choices = ('Choose comics in Library', 'Download settings…')
        self.assertEqual(tuple(item.text() for item in menu.actions() if not item.isSeparator()),
                         ('Episode files', 'Episode list only', choices[0], 'Clear episode list', choices[1]))
        for shortcut in choices:
            with self.subTest(shortcut=shortcut):
                self.pages.go_to('dashboard')
                settle()
                dialogs = []
                menu.popup(button.mapToGlobal(button.rect().bottomLeft()))
                self.assertTrue(menu.isVisible())
                action = next(item for item in menu.actions() if item.text() == shortcut)
                self.assertTrue(action.isEnabled())
                menu.setActiveAction(action)
                if shortcut == choices[0] and (folder := os.environ.get('COMIC_LAYOUT_ARTIFACTS')):
                    from pathlib import Path
                    self.assertTrue(menu.grab().save(str(Path(folder) / 'download-menu.png')))
                if shortcut == choices[1]:
                    def close_settings():
                        dialog = APP.activeModalWidget()
                        if dialog is not None:
                            dialogs.append(dialog.windowTitle())
                            dialog.reject()
                    QtCore.QTimer.singleShot(0, self.window, close_settings)
                QtTest.QTest.keyClick(menu, QtCore.Qt.Key.Key_Return)
                if shortcut == choices[1]:
                    self.assertEqual(dialogs, ['What to download from Tapas'])
                    self.assertEqual(self.pages.route, 'dashboard')
                else:
                    self.assertEqual(self.pages.route, 'library')
                    tree = self.pages.library.tree
                    self.assertEqual(tree.currentItem().text(0), 'Tapas')
                    self.assertTrue(tree.currentItem().isExpanded())
                for provider in self.sites.values():
                    self.assertEqual(provider.named('download_types'), [])
                    self.assertEqual(provider.named('go'), [])
                    self.assertEqual(provider.named('get_episode_list'), [])

    def test_download_menu_explains_that_choosing_comics_needs_episodes(self):
        status = self.actions.reading['status']
        status.update(series_count=3, episode_count=0, episodes_by_status={})
        self.open()
        settle()
        button = self.card.selection
        menu = button.menu()
        choose = next(item for item in menu.actions() if item.text() == 'Choose comics in Library')
        menu.popup(button.mapToGlobal(button.rect().bottomLeft()))
        self.assertFalse(choose.isEnabled())
        point = menu.actionGeometry(choose).center()
        event = QtGui.QHelpEvent(QtCore.QEvent.Type.ToolTip, point, menu.mapToGlobal(point))
        QtCore.QCoreApplication.sendEvent(menu, event)
        self.assertEqual(QtWidgets.QToolTip.text(), 'Select Episode list only, then press Start.')
        QtWidgets.QToolTip.hideText()
        menu.close()

        status.update(episode_count=1, episodes_by_status={'queued': 1})
        self.actions.account(status='running', list_only=True, episode_list_ready=False)
        self.pages.poll_site('tapas')
        settle()
        menu.popup(button.mapToGlobal(button.rect().bottomLeft()))
        try:
            self.assertTrue(choose.isEnabled())
        finally:
            menu.close()

    def test_episode_list_only_is_saved_per_provider_and_used_by_start_all(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open()
        webtoon = self.sites['webtoon']
        button = self.dashboard.cards['webtoon'].selection
        menu = button.menu()
        files, list_only = menu.actions()[:2]
        settle()
        menu.aboutToShow.emit()
        self.assertTrue(files.isChecked())
        note = self.dashboard.cards['webtoon'].list_note
        self.assertTrue(note.isHidden())
        list_only.trigger()
        self.assertFalse(note.isHidden())
        self.assertIn('can take hours', note.text())
        self.assertEqual(self.pages.route, 'dashboard')
        self.assertEqual(button.text(), 'Download: Episode list only')
        self.assertEqual(webtoon.named('get_episode_list'), [])
        self.assertEqual(webtoon.named('go'), [])

        self.open()
        self.dashboard.go_all.click()
        self.assertEqual(len(self.actions.named('go')), 1)
        self.assertEqual(webtoon.named('go'), [])
        self.assertEqual(len(webtoon.named('get_episode_list')), 1)
        self.assertEqual(self.pages.route, 'dashboard')
        menu.aboutToShow.emit()
        self.assertTrue(list_only.isChecked())
        self.assertFalse(files.isEnabled())

        webtoon.account(status='stopped', episode_list_ready=True)
        self.pages.poll_site('webtoon')
        menu.aboutToShow.emit()
        files.trigger()
        self.assertEqual(button.text(), 'Download: All types')
        self.dashboard.cards['webtoon'].action.click()
        self.assertEqual(len(webtoon.named('go')), 1)

    def test_clear_episode_list_keeps_saved_rows_and_restores_the_list_after_fetch(self):
        self.actions.reading['status'].update(episode_count=2, series_count=1)
        self.actions.account(status='stopped', list_only=True, episode_list_ready=True)
        self.open()
        settle()
        button = self.card.selection
        menu = button.menu()
        menu.popup(button.mapToGlobal(button.rect().bottomLeft()))
        clear = next(item for item in menu.actions() if item.text() == 'Clear episode list')
        self.assertTrue(clear.isEnabled())
        menu.close()
        clear.trigger()
        page = self.pages.library
        self.assertEqual(self.pages.route, 'library')
        self.assertIn('Tapas: List cleared', page.list_notice.text())
        self.open('library')
        provider = page.tree.topLevelItem(0)
        provider.setExpanded(True)
        series = provider.child(0)
        series.setExpanded(True)
        self.assertEqual(series.text(1), '1 saved')
        self.assertEqual(series.childCount(), 1)
        self.assertEqual(series.child(0).text(1), 'Saved')
        self.assertFalse(self.actions.named('choose_comics'))
        self.pages.go_to('dashboard')
        menu.actions()[1].trigger()
        self.card.action.click()
        self.assertTrue(page.is_list_cleared('tapas'))
        self.pages.go_to('library')
        self.actions.account(status='stopped', episode_list_ready=True)
        self.pages.poll_site('tapas')
        self.assertFalse(page.is_list_cleared('tapas'))
        series = page.tree.topLevelItem(0).child(0)
        self.assertEqual(series.text(1), '1 saved · 2 listed')
        self.assertEqual(series.childCount(), 2)

    def clear_recorded_list(self, **account):
        """Tapas with a recorded list, cleared from its card; the Library page is left open on it."""
        self.actions.reading['status'].update(episode_count=2, series_count=1)
        self.actions.account(status='stopped', **account)
        self.open()
        settle()
        self.pages.clear_episode_list('tapas')
        self.assertTrue(self.pages.library.is_list_cleared('tapas'))
        return self.pages.library

    def fetch_cleared_list(self):
        """Choose Episode list only and press Start, then look at the Library while the list is fetched."""
        self.pages.go_to('dashboard')
        self.card.selection.menu().actions()[1].trigger()
        self.card.action.click()
        settle()
        self.assertEqual(len(self.actions.named('get_episode_list')), 1)
        self.pages.go_to('library')

    def listed(self):
        """What the Library says of the sample series under Tapas."""
        provider = self.pages.library.tree.topLevelItem(0)
        provider.setExpanded(True)
        return provider.child(0).text(1)

    def can_choose_comics(self):
        menu = self.card.selection.menu()
        menu.aboutToShow.emit()
        return next(item for item in menu.actions() if item.text() == 'Choose comics in Library').isEnabled()

    def test_a_cleared_list_is_shown_again_when_its_fetch_is_paused_with_series_listed(self):
        page = self.clear_recorded_list(list_only=True, episode_list_ready=True)
        self.fetch_cleared_list()
        # While the list is fetched it stays out of the Library.
        self.assertIn('Tapas: Getting episode list', page.list_notice.text())
        self.assertEqual((self.listed(), self.can_choose_comics()), ('1 saved', False))
        self.actions.account(status='stopped', lists={'checked': 1, 'total': 5, 'since_start': 1})
        self.pages.poll_site('tapas')
        self.assertFalse(page.is_list_cleared('tapas'))
        self.assertEqual((self.listed(), self.can_choose_comics()), ('1 saved · 2 listed', True))
        self.assertEqual(page.list_notice.text(), 'Tapas: Paused')

    def test_a_cleared_list_is_shown_again_when_its_fetch_stopped_on_a_problem_with_series_listed(self):
        page = self.clear_recorded_list(list_only=True, episode_list_ready=True)
        self.fetch_cleared_list()
        self.actions.account(status='held', code='source_refused', lists={'checked': 2, 'total': 5, 'since_start': 2})
        self.pages.poll_site('tapas')
        self.assertFalse(page.is_list_cleared('tapas'))
        self.assertEqual((self.listed(), self.can_choose_comics()), ('1 saved · 2 listed', True))
        self.assertEqual(page.list_notice.text(), 'Tapas: Stopped. See Dashboard.')

    def test_a_cleared_list_stays_cleared_when_its_fetch_stopped_before_listing_anything(self):
        page = self.clear_recorded_list(list_only=True, episode_list_ready=True)
        self.fetch_cleared_list()
        for stopped, said in (({'status': 'stopped'}, 'Tapas: Paused'),
                              ({'status': 'held', 'code': 'source_refused'}, 'Tapas: Stopped. See Dashboard.')):
            with self.subTest(stopped=stopped):
                self.actions.account(**stopped, lists={'checked': 2, 'total': 5, 'since_start': 0})
                self.pages.poll_site('tapas')
                self.assertTrue(page.is_list_cleared('tapas'))
                self.assertEqual((self.listed(), self.can_choose_comics()), ('1 saved', False))
                # The fetch speaks for itself, as Start carries on from it: not "List cleared".
                self.assertEqual(page.list_notice.text(), said)

    def test_a_fetch_of_a_cleared_list_is_still_awaited_after_the_pages_are_rebuilt(self):
        page = self.clear_recorded_list(list_only=True, episode_list_ready=True)
        self.fetch_cleared_list()
        self.open('library')
        self.assertEqual(self.listed(), '1 saved')
        self.actions.account(status='stopped', lists={'checked': 1, 'total': 5, 'since_start': 1})
        self.pages.poll_site('tapas')
        self.assertFalse(page.is_list_cleared('tapas'))
        self.assertEqual((self.listed(), self.can_choose_comics()), ('1 saved · 2 listed', True))

    def test_an_ordinary_start_after_clearing_the_list_shows_it_again(self):
        page = self.clear_recorded_list()
        self.assertEqual((self.listed(), self.can_choose_comics()), ('1 saved', False))
        self.pages.go_to('dashboard')
        self.card.action.click()
        self.assertEqual(len(self.actions.named('go')), 1)
        self.assertFalse(page.is_list_cleared('tapas'))
        self.pages.go_to('library')
        self.assertEqual((self.listed(), self.can_choose_comics()), ('1 saved · 2 listed', True))

    def test_tapas_settings_round_trip_every_checkbox_combination(self):
        labels = {'bought': 'Paid / unlocked', 'free': 'Free', 'limited': 'Limited unlocks',
                  'unclassified': 'Unknown type'}
        previous = dict.fromkeys(labels, True)
        self.shell.open = ['tapas']
        actions = self.sites['tapas']
        actions.account(status='stopped', phase='archive', download_extras={})
        self.open()
        menu = self.dashboard.cards['tapas'].selection.menu()
        settings = next(action for action in menu.actions() if action.text() == 'Download settings…')

        for values in product((True, False), repeat=4):
            with self.subTest(values=values):
                desired = dict(zip(labels, values, strict=True))
                errors = []
                before = len(actions.named('download_types'))

                def choose():
                    dialog = APP.activeModalWidget()
                    try:
                        checks = {check.text(): check for check in dialog.findChildren(QtWidgets.QCheckBox)}
                        self.assertTrue(set(labels.values()) <= set(checks))
                        for key, label in labels.items():
                            self.assertEqual(checks[label].isChecked(), previous[key])
                            if checks[label].isChecked() != desired[key]:
                                checks[label].click()
                        buttons = dialog.findChild(QtWidgets.QDialogButtonBox)
                        save = buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Save)
                        self.assertEqual(save.isEnabled(), any(values))
                        if any(values):
                            save.click()
                        else:
                            buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).click()
                    except Exception as error:
                        errors.append(repr(error))
                        if dialog is not None:
                            dialog.reject()

                QtCore.QTimer.singleShot(0, self.window, choose)
                settings.trigger()
                settle()
                self.assertEqual(errors, [])
                self.assertEqual(len(actions.named('download_types')), before + int(any(values)))
                if any(values):
                    previous = desired
                self.assertEqual(actions.named('download_types')[-1][1], (previous,))
        for key in ('tappytoon', 'webtoon'):
            self.assertFalse(self.sites[key].named('download_types'))

    def test_tapas_download_menu_saves_only_the_free_checkbox_change(self):
        self.shell.open = ['tapas']
        self.sites['tapas'].account(status='running', phase='archive', download_extras={})
        self.open()
        card = self.dashboard.cards['tapas']
        menu = card.selection.menu()
        settings = next(action for action in menu.actions() if action.text() == 'Download settings…')
        for list_only in (True, False):
            self.actions.account(status='running', list_only=list_only)
            self.pages.poll_site('tapas')
            menu.aboutToShow.emit()
            self.assertFalse(settings.isEnabled())
            self.assertIn('Pause', settings.toolTip())
            self.pages.download_types(dict(free=False), 'tapas')
            self.assertFalse(self.actions.named('download_types'))
        card.action.click()
        settle()
        menu.aboutToShow.emit()
        self.assertTrue(settings.isEnabled())
        errors = []

        def choose():
            dialog = APP.activeModalWidget()
            try:
                self.assertIsNotNone(dialog)
                self.assertIn('Tapas', dialog.windowTitle())
                dialog.findChild(QtWidgets.QCheckBox, 'downloadType_free').click()
                buttons = dialog.findChild(QtWidgets.QDialogButtonBox)
                buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Save).click()
            except Exception as error:
                errors.append(repr(error))
                if dialog is not None:
                    dialog.reject()

        QtCore.QTimer.singleShot(0, self.window, choose)
        settings.trigger()
        settle()
        self.assertEqual(errors, [])
        choices = dict(bought=True, free=False, limited=True, unclassified=True)
        self.assertEqual(self.sites['tapas'].named('download_types')[-1][1], (choices,))
        self.assertFalse(self.sites['webtoon'].named('download_types'))
        self.assertEqual(card.selection.text(), 'Download: 3 types')

    def test_download_choices_offer_the_sites_extras_after_the_types_and_save_them_together(self):
        self.actions.reading['account']['download_extras'] = dict(notes=False, music=True, stats=False, comments=False)
        self.open()
        seen, errors = [], []

        def answer():
            try:
                dialog = APP.activeModalWidget()
                found = dialog.findChildren(QtWidgets.QCheckBox)
                names = [check.objectName() for check in found]
                extra = {name.removeprefix('downloadExtra_'): check for name, check in zip(names, found, strict=True)
                         if name.startswith('downloadExtra_')}
                seen.append([name.split('_')[0] for name in names])
                seen.append({key: check.isChecked() for key, check in extra.items()})
                extra['notes'].setChecked(True)
                buttons = dialog.findChild(QtWidgets.QDialogButtonBox)
                # The extras alone never make a choice: one episode type stays needed.
                for name, check in zip(names, found, strict=True):
                    if name.startswith('downloadType_'):
                        check.setChecked(False)
                seen.append(buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Save).isEnabled())
                dialog.findChild(QtWidgets.QCheckBox, 'downloadType_bought').setChecked(True)
                buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Save).click()
            except Exception as error:
                errors.append(repr(error))
                APP.activeModalWidget().reject()

        QtCore.QTimer.singleShot(0, self.window, answer)
        self.pages.open_download_choices('tapas')
        settle()
        self.assertEqual(errors, [])
        self.assertEqual(seen[0], ['downloadType', 'thoroughOwnership'] + ['downloadType'] * 3 + ['downloadExtra'] * 4)
        self.assertEqual(seen[1], dict(notes=False, music=True, stats=False, comments=False))
        self.assertIs(seen[2], False)
        self.assertEqual(self.actions.named('download_types')[-1][1],
                         (dict(bought=True, free=False, limited=False, unclassified=False,
                               notes=True, music=True, stats=False, comments=False),))

    def test_each_provider_extra_checkbox_maps_to_its_own_setting(self):
        from comic_archive.extras import label, offered

        self.shell.open = ['tapas', 'tappytoon', 'webtoon']
        self.open()
        for provider in self.shell.open:
            keys = offered(provider)
            actions = self.sites[provider]
            for toggled in keys:
                with self.subTest(provider=provider, extra=toggled):
                    actions.account(download_types=dict.fromkeys(('bought', 'free', 'limited', 'unclassified'), True),
                                    download_extras=dict.fromkeys(keys, False))
                    self.pages.poll_site(provider)
                    errors = []

                    def choose():
                        dialog = APP.activeModalWidget()
                        try:
                            checkboxes = {box.text(): box for box in dialog.findChildren(QtWidgets.QCheckBox)
                                          if box.objectName().startswith('downloadExtra_')}
                            self.assertEqual(set(checkboxes), {label(key) for key in keys})
                            checkboxes[label(toggled)].click()
                            dialog.findChild(QtWidgets.QDialogButtonBox).button(QtWidgets.QDialogButtonBox.StandardButton.Save).click()
                        except Exception as error:
                            errors.append(repr(error))
                            dialog.reject()

                    QtCore.QTimer.singleShot(0, self.window, choose)
                    self.pages.open_download_choices(provider)
                    settle()
                    self.assertEqual(errors, [])
                    values = actions.named('download_types')[-1][1][0]
                    self.assertEqual({key: values[key] for key in keys}, {key: key == toggled for key in keys})
                    self.assertTrue(all(values[key] for key in ('bought', 'free', 'limited', 'unclassified')))

    def test_download_choices_keep_wrapped_text_and_buttons_accessible_in_a_short_dialog(self):
        self.open()
        for dark in (False, True):
            for pixels in (14, 22):
                window_pages.paint(Q, self.window, dark)
                self.window.setStyleSheet(self.window.styleSheet() +
                    f'QDialog QLabel, QDialog QLabel#muted, QDialog QCheckBox {{ font-size: {pixels}px; }}')
                errors, checked = [], []

                def reject():
                    for widget in APP.topLevelWidgets():
                        if isinstance(widget, QtWidgets.QDialog) and widget.parentWidget() is self.pages.widget:
                            widget.reject()

                def inspect():
                    try:
                        dialog = APP.activeModalWidget()
                        settle()
                        area = dialog.findChild(QtWidgets.QScrollArea)
                        self.assertIsNotNone(area)
                        if pixels == 14:
                            self.assertEqual(area.verticalScrollBar().maximum(), 0)
                        for width in (440, 600):
                            dialog.resize(width, 359)
                            settle()
                            self.assertLessEqual(dialog.height(), 359)
                            area = dialog.findChild(QtWidgets.QScrollArea)
                            self.assertIsNotNone(area)
                            self.assertEqual(area.horizontalScrollBar().maximum(), 0)
                            labels = [label for label in area.widget().findChildren(QtWidgets.QLabel) if label.isVisible()]
                            self.assertEqual(len(labels), 5)
                            for label in labels:
                                self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()), label.text())
                                area.ensureWidgetVisible(label, 0, 0)
                                settle()
                                top = label.mapTo(area.viewport(), QtCore.QPoint(0, 0))
                                self.assertTrue(area.viewport().rect().contains(
                                    QtCore.QRect(top, label.size())), label.text())
                            buttons = dialog.findChild(QtWidgets.QDialogButtonBox)
                            for button in buttons.buttons():
                                top = button.mapTo(dialog, QtCore.QPoint(0, 0))
                                self.assertTrue(dialog.rect().contains(QtCore.QRect(top, button.size())))
                                self.assertGreaterEqual(button.height(), button.sizeHint().height())
                            self.assertGreater(area.verticalScrollBar().maximum(), 0)
                            if folder := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
                                from pathlib import Path
                                target = Path(folder) / f'download-choices-{dark}-{pixels}-{width}.png'
                                self.assertTrue(dialog.grab().save(str(target)))
                        checked.append(True)
                    except Exception as error:
                        errors.append(str(error))
                    finally:
                        reject()

                timeout = QtCore.QTimer(self.window)
                timeout.setSingleShot(True)
                timeout.timeout.connect(reject)
                timeout.start(5000)
                QtCore.QTimer.singleShot(0, self.window, inspect)
                try:
                    self.pages.open_download_choices('tapas')
                finally:
                    timeout.stop()
                    timeout.deleteLater()
                self.assertEqual(errors, [], (dark, pixels))
                self.assertEqual(checked, [True])

    def test_mockup_icons_follow_actions_and_status_in_both_themes(self):
        self.open()
        for dark in (True, False):
            self.shell.is_dark = dark
            window_pages.paint(Q, self.window, dark)
            for status, symbol in (('running', 'spinner'), ('stopped', 'pause'), ('finished', 'check')):
                self.actions.account(status=status, purchase_history={'status': 'checked'})
                self.pages.poll()
                name = next(name for name, _ in self.card.cells if name.property('fieldKey') == 'Status')
                self.assertEqual(name.symbol, symbol)
                self.assertFalse(self.card.action.icon().isNull())
                self.assertIsNotNone(self.card.widget.graphicsEffect())
            self.assertTrue(all(not button.icon().isNull() for button in self.pages.header.nav.values()))
            self.assertFalse(self.dashboard.files.icon().isNull())

    def test_normal_desktop_width_fits_all_cards_global_controls_and_the_visible_total(self):
        self.shell.open = ['tapas', 'webtoon', 'tappytoon']
        self.open()
        self.pages.state.summary['episode_count'] = 24688
        for blocked in (False, True):
            for state in self.pages.states.values():
                state.network = {'wifi_only': True, 'allowed': not blocked, 'reason': 'metered_connection'}
                state.status['estimate'] = {'waiting_episodes': 10, 'seconds': 2700,
                                             'left_bytes': 1_200_000_000, 'free_bytes': 10_000_000_000}
            for width, height in ((1100, 820), (1536, 960)):
                self.window.resize(width, height)
                self.pages.render()
                settle()
                area = self.dashboard.widget
                self.assertEqual(area.horizontalScrollBar().maximum(), 0, (width, blocked))
                number = self.dashboard.metric_cells[0][1]
                self.assertGreaterEqual(number.contentsRect().width(), number.fontMetrics().horizontalAdvance(number.text()))
                for card in self.dashboard.cards.values():
                    for name, value in card.cells:
                        if name.property('fieldKey') in ('Time left', 'Space'):
                            self.assertGreaterEqual(value.contentsRect().width(),
                                                    value.fontMetrics().horizontalAdvance(value.text()))
                for widget in (self.dashboard.go_all, self.dashboard.pause_all,
                               *(card.widget for card in self.dashboard.cards.values())):
                    right = widget.mapTo(area.viewport(), QtCore.QPoint(widget.width(), 0)).x()
                    self.assertLessEqual(right, area.viewport().width(), (width, blocked, widget.objectName()))

    def test_status_colours_match_across_providers_and_update_existing_widgets(self):
        self.shell.open = ['tapas', 'webtoon', 'tappytoon']
        self.open()
        before = {key: [(id(name), id(value)) for name, value in card.cells]
                  for key, card in self.dashboard.cards.items()}
        for dark in (False, True):
            window_pages.paint(Q, self.window, dark)
            for status, extras, expected in (
                ('running', {}, 'active'), ('stopped', {}, 'paused'),
                ('finished', {'purchase_history': {'status': 'checked'}}, 'complete'),
                ('running', {'retry': {'reason': 'source', 'seconds': 60}}, 'waiting'),
                ('held', {'code': 'source_refused'}, 'attention')):
                for key in self.shell.open:
                    self.pages.states[key].account = {'status': status, 'configured': True,
                                                       'progress_age_seconds': 10, **extras}
                self.pages.render()
                settle()
                for key in self.shell.open:
                    card = self.dashboard.cards[key]
                    self.assertEqual(card.widget.property('appearance'), expected)
                    total = next(value for name, value in card.cells if name.property('fieldKey') == 'Saved')
                    self.assertEqual(total.palette().color(QtGui.QPalette.ColorRole.WindowText).name(),
                                     window_style.card_colours(expected, dark)['text'])
                    image = card.widget.grab().toImage()
                    pixel = image.pixelColor(8, image.height() // 2)
                    colours = window_style.card_colours(expected, dark)
                    first, last = QtGui.QColor(colours['surface']), QtGui.QColor(colours['shade'])
                    for channel in ('red', 'green', 'blue'):
                        a, b, actual = getattr(first, channel)(), getattr(last, channel)(), getattr(pixel, channel)()
                        self.assertLessEqual(min(a, b) - 2, actual)
                        self.assertLessEqual(actual, max(a, b) + 2)
                    self.assertEqual([(id(name), id(value)) for name, value in card.cells], before[key])

    def test_paper_cards_keep_estimates_messages_and_global_controls_accessible(self):
        self.shell.open = ['tapas', 'webtoon', 'tappytoon']
        self.open()
        for dark in (False, True):
            window_pages.paint(Q, self.window, dark)
            for key in self.shell.open:
                card = self.dashboard.cards[key]
                self.assertEqual(card.widget.property('provider'), key)
                s = self.pages.states[key]
                s.account.update(status='running', progress_age_seconds=10)
                s.status['estimate'] = {'waiting_episodes': 10, 'seconds': 3600,
                                        'left_bytes': 4_800_000_000, 'free_bytes': 10_000_000_000}
            self.pages.render()
            settle()
            self.assertTrue(self.dashboard.go_all.isVisible())
            self.assertTrue(self.dashboard.pause_all.isVisible())
            self.assertGreater(self.dashboard.pause_all.x(), self.dashboard.go_all.x())
            for key in self.shell.open:
                card = self.dashboard.cards[key]
                self.assertEqual((self.fields(key)['Time left'], self.fields(key)['Space']), ('~an hour', '~4.8 GB'))
                values = {name.property('fieldKey'): value for name, value in card.cells}
                self.assertGreater(values['Saved'].fontMetrics().height(), values['Status'].fontMetrics().height())
                before = (card.action.mapTo(card.widget, QtCore.QPoint(0, 0)).y(),
                          [(id(name), id(value)) for name, value in card.cells])
                self.pages.states[key].account.update(status='held', code='source_refused')
                self.pages.render()
                settle()
                self.assertIn('declined the request', self.fields(key)['Status'])
                self.assertEqual((card.action.mapTo(card.widget, QtCore.QPoint(0, 0)).y(),
                                  [(id(name), id(value)) for name, value in card.cells]), before)
                if folder := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
                    from pathlib import Path
                    self.assertTrue(card.widget.grab().save(str(Path(folder) / f'paper-{key}-{dark}.png')))

    def test_the_whole_dashboard_is_pictured_in_both_themes(self):
        """The pictures shown to people are the real window, taken again on every run that keeps them."""
        self.shell.open = ['tapas', 'webtoon', 'tappytoon']
        self.open()
        states = self.pages.states
        for key, saved in (('tapas', 1240), ('webtoon', 386), ('tappytoon', 512)):
            states[key].status['episodes_by_status'] = {'archived': saved}
            states[key].summary = dict(states[key].summary, episode_count=saved, file_count=saved)
        states['tapas'].account.update(status='running', progress_age_seconds=10)
        states['tapas'].status['estimate'] = {'waiting_episodes': 310, 'seconds': 3600,
                                              'left_bytes': 4_800_000_000, 'free_bytes': 100_000_000_000}
        states['webtoon'].account.update(status='stopped')
        states['tappytoon'].account.update(status='finished', purchase_history={'status': 'checked'})
        for dark in (False, True):
            window_pages.paint(Q, self.window, dark)
            self.pages.render()
            settle()
            self.assertEqual([self.dashboard.cards[key].widget.property('appearance') for key in self.shell.open],
                             ['active', 'paused', 'complete'])
            image = self.window.grab()
            self.assertEqual((image.width() >= 1180, image.height() >= 900), (True, True))
            if destination := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
                from pathlib import Path
                self.assertTrue(image.save(str(Path(destination) / f"dashboard-{'dark' if dark else 'light'}.png")))

    def test_all_provider_cards_hide_internal_backlogs_without_recreating_fields(self):
        self.shell.open = ['tapas', 'webtoon', 'tappytoon']
        self.open()
        original = {key: [(id(name), id(value)) for name, value in card.cells]
                    for key, card in self.dashboard.cards.items()}
        calls = {key: len(actions.calls) for key, actions in self.sites.items()}
        for phase in ('lists', 'series', 'archive', 'verify'):
            for key in self.shell.open:
                state = self.pages.states[key]
                state.account.update(status='running', phase=phase, progress_age_seconds=10)
                state.status.update(scan_remaining_series_count=688,
                                    estimate={'unchecked_series': 688, 'left_bytes': 4_800_000_000,
                                              'seconds': 36000, 'waiting_episodes': 100})
            self.pages.render()
            settle()
            for key in self.shell.open:
                card = self.dashboard.cards[key]
                self.assertEqual(tuple(self.fields(key)), dashboard_model.DASHBOARD_FIELDS)
                self.assertEqual(self.fields(key)['Status'], 'Finishing' if phase == 'verify' else 'Checking and saving your episodes')
                self.assertNotIn('688', str(self.fields(key)))
                self.assertEqual([(id(name), id(value)) for name, value in card.cells], original[key])
        self.assertEqual({key: len(actions.calls) for key, actions in self.sites.items()}, calls)

    def test_initial_counts_show_a_wait_indicator_and_placeholders_until_the_count_finishes(self):
        self.shell.held = []
        self.open()
        self.shell.finish(*self.shell.held.pop())  # Context schedules the separate count and progress reads.
        count, progress = self.shell.held
        d = self.dashboard
        self.assertTrue(d.counting.isVisible())
        self.assertIn('Counting episodes', d.counting.text())
        self.assertEqual([number.text() for _, number in d.metric_cells], ['—'] * 4)
        names = [name for name, _ in d.metric_cells]
        self.shell.finish(*progress)
        self.assertTrue(d.counting.isVisible())
        self.shell.finish(*count)
        self.assertFalse(d.counting.isVisible())
        self.assertEqual([name for name, _ in d.metric_cells], names)
        self.assertEqual([number.text() for _, number in d.metric_cells], ['70', '140', '60', '10'])

    def test_recounts_keep_previous_totals_and_wait_until_every_site_finishes(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open()
        d = self.dashboard
        totals = [number.text() for _, number in d.metric_cells]
        self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
        self.shell.held = []
        self.pages.poll()
        self.assertTrue(d.counting.isVisible())
        self.assertEqual([number.text() for _, number in d.metric_cells], totals)
        first, _, second, _ = self.shell.held
        self.shell.finish(*first)
        self.assertTrue(d.counting.isVisible())
        self.shell.finish(*second)
        self.assertFalse(d.counting.isVisible())

    def test_shared_folder_edit_waits_for_every_site_and_opens_the_existing_picker(self):
        self.shell.open = ['tapas', 'webtoon']
        self.sites['webtoon'].reading['account']['status'] = 'running'
        self.open()
        edit = self.dashboard.change_folder
        self.assertEqual(edit.accessibleName(), 'Change library folder for all sites')
        self.assertFalse(edit.isEnabled())
        edit.click()
        self.assertEqual(self.shell.calls, [])
        self.sites['webtoon'].reading['account']['status'] = 'stopped'
        self.pages.poll_site('webtoon')
        self.assertTrue(edit.isEnabled())
        edit.click()
        self.assertEqual(self.shell.calls, [('choose_location',)])

    def test_hinted_values_expand_when_their_text_changes(self):
        window_pages.paint(Q, self.window, True)
        self.open()
        self.window.resize(1800, 1000)
        texts = ('—', 'an hour', '15 hours', *(f'{n} hours' for n in range(1, 21)))
        for family in ('DejaVu Sans', 'Noto Sans'):
            font = self.window.font(); font.setFamily(family); self.window.setFont(font)
            for field, values in (('Time left', texts), ('Space', ('—', '~4.8 GB', '~409 GB'))):
                for text in values:
                    rows = dashboard_model.card_summary()['rows']
                    next(row for row in rows if row['name'] == field).update(value=text, tip=dashboard_model.ESTIMATE_TIP)
                    self.card._fields(rows)
                    settle()
                    value = dict(((name.property('fieldKey') or name.text()), value) for name, value in self.card.cells)[field]
                    hint = self.card.hints[dashboard_model.DASHBOARD_FIELDS.index(field)]
                    needed = value.fontMetrics().horizontalAdvance(text)
                    self.assertGreaterEqual(value.contentsRect().width(), needed, (text, needed, value.width()))
                    self.assertEqual(value.fontMetrics().elidedText(text, QtCore.Qt.TextElideMode.ElideRight,
                                                                   value.contentsRect().width()), text)
                    self.assertLessEqual(hint.x() - value.geometry().right(), 12)
        if destination := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
            from pathlib import Path
            self.assertTrue(self.card.widget.grab().save(str(Path(destination) / 'hint-value-width.png')))

    def test_no_queued_downloads_are_distinct_from_a_speculative_size(self):
        window_pages.paint(Q, self.window, True)
        self.actions.reading['account'].update(status='running', phase='series', elapsed_seconds=600,
                                              progress_age_seconds=10)
        self.actions.reading['status']['estimate'] = {'waiting_episodes':0,'checking_series':10,
            'left_bytes':0,'free_bytes':1_400_000_000_000,'seconds':0}
        self.open()
        settle()
        self.assertEqual(self.fields()['Status'], 'Checking and saving your episodes')
        self.assertEqual(self.fields()['Space'], 'Estimating…')
        self.assertEqual(self.fields()['Time left'], 'Estimating…')
        self.assertEqual(tuple((name.property('fieldKey') or name.text()) for name, _ in self.card.cells), dashboard_model.DASHBOARD_FIELDS)
        if destination := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
            from pathlib import Path
            self.assertTrue(self.card.widget.grab().save(str(Path(destination) / 'no-downloads-queued.png')))

    def test_local_verification_progress_fits_the_existing_rows(self):
        window_pages.paint(Q, self.window, False)
        self.actions.reading['account'].update(status='running', phase='verify', elapsed_seconds=600,
                                              progress_age_seconds=10)
        self.actions.reading['status']['progress'] = {
            'phase':'verify','status':'running','audit_stage':'archives','archives_checked':1200,
            'archives_total':6000,'archive_bytes_checked':45_000_000_000,'audit_elapsed_seconds':600}
        self.open()
        settle()
        self.assertEqual(self.fields()['Status'], 'Finishing')
        self.assertNotIn('Progress', self.fields())
        self.assertNotIn('Step', self.fields())
        self.assertEqual(tuple((name.property('fieldKey') or name.text()) for name, _ in self.card.cells), dashboard_model.DASHBOARD_FIELDS)
        if destination := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
            from pathlib import Path
            folder = Path(destination); folder.mkdir(parents=True, exist_ok=True)
            self.assertTrue(self.card.widget.grab().save(str(folder / 'local-verification.png')))

    def test_saved_file_check_shows_elapsed_time(self):
        self.window.resize(800, 1000)
        self.open()
        state = self.pages.state
        state.account.update(status='running', phase='verify')
        state.status.update(progress=dict(status='running', phase='verify', audit_stage='folders',
                                          audit_elapsed_seconds=65))
        self.pages.render()
        settle()
        self.assertEqual(self.fields()['Status'], 'Checking saved files · 1m 5s')
        if folder := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
            from pathlib import Path
            Path(folder).mkdir(parents=True, exist_ok=True)
            self.assertTrue(self.card.widget.grab().save(str(Path(folder) / 'saved-files.png')))

    def test_large_purchase_history_shows_progress_on_the_card_and_help_in_details(self):
        self.window.resize(800, 1000)
        self.open()
        self.pages.set_episode_list_only('tapas', True)
        state, card = self.pages.state, self.card
        state.account.update(status='running', phase='series', list_only=True, history_retry_active=True,
                             purchase_history={'status': 'pending', 'pages': 155, 'discovered': 348})
        state.status.update(episodes_by_status={'archived': 48_000},
                            estimate={'work': {'list_checks': 2_500, 'file_checks': 1, 'saves': 110,
                                               'check_pace': 9, 'save_pace': 5}})
        self.pages.render()
        settle()
        self.assertEqual(self.fields()['Status'], 'Purchase history · 155 pages read')
        self.assertEqual(self.fields()['Download speed'], '—')
        self.assertFalse(card.work_panel.isVisible())
        if folder := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
            from pathlib import Path
            self.assertTrue(card.widget.grab().save(str(Path(folder) / 'history-progress.png')))
        card.details.click()
        settle()
        self.assertTrue(card.detail_dialog.isVisible())
        self.assertIn('pause, choose Episode files, then continue', card.detail_text.text())
        self.assertFalse(card.retry_history.isVisible())
        card.detail_dialog.close()

    def test_narrow_card_opens_purchase_history_details_from_the_keyboard(self):
        from PySide6 import QtTest
        self.window.resize(800, 1000)
        self.open()
        state, card = self.pages.state, self.card
        state.account.update(status='finished', purchase_history={'status':'partial', 'code':'history_page_repeated'},
                             can_retry_history=True)
        self.pages.render()
        settle()
        self.assertEqual(self.fields()['Status'], 'Purchase history incomplete')
        self.assertTrue(card.details.isVisible())
        card.details.setFocus()
        QtTest.QTest.keyClick(card.details, QtCore.Qt.Key.Key_Space)
        settle()
        self.assertTrue(card.detail_dialog.isVisible())
        self.assertIn('Some unlocked episodes may be missing.', card.detail_text.text())
        self.assertTrue(card.retry_history.isVisible())
        if folder := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
            from pathlib import Path
            self.assertTrue(card.widget.grab().save(str(Path(folder) / 'history-card.png')))
            self.assertTrue(card.detail_dialog.grab().save(str(Path(folder) / 'history-details.png')))
        QtTest.QTest.keyClick(card.detail_dialog, QtCore.Qt.Key.Key_Escape)
        self.assertFalse(card.detail_dialog.isVisible())

    def test_more_issue_titles_are_read_only_when_the_dialog_requests_them(self):
        from unittest.mock import Mock
        self.open()
        state, card = self.pages.state, self.card
        state.account.update(status='finished', purchase_history={'status': 'partial'})
        state.status.update(unsupported_titles=['Series · First'], unsupported_next_offset=16)
        read = Mock(return_value={'items': ['Series · Last'], 'next_offset': None})
        self.pages.actions_for(card.key).unsupported_titles = read
        self.pages.render()
        card.details.click()
        read.assert_not_called()
        card.more_titles.click()
        read.assert_called_once_with(16)
        self.pages.render()
        self.assertIn('Series · Last', card.detail_text.text())
        self.assertFalse(card.more_titles.isVisible())

    def test_status_changes_keep_the_same_widgets_positions_and_single_line_height(self):
        from pathlib import Path
        window_pages.paint(Q, self.window, False)
        self.open()
        s, card = self.pages.state, self.card
        original = [(id(name), id(value)) for name, value in card.cells]
        for width in (800, 1400):
            self.window.resize(width, 1000)
            settle()
            baseline = None
            for mode in ('loading', 'downloading', 'waiting', 'finished'):
                s.loaded = mode != 'loading'
                s.account = {'status': 'finished' if mode == 'finished' else 'running', 'phase': 'archive',
                             'elapsed_seconds': 3600}
                if mode == 'waiting':
                    s.account['retry'] = {'reason': 'network', 'seconds': 900}
                    s.message = dashboard_model.Message('A long status message ' * 20 + '\nwith a second line', True)
                else:
                    s.message = None
                self.pages.render()
                settle()
                self.assertEqual([(id(name), id(value)) for name, value in card.cells], original)
                self.assertEqual(tuple((name.property('fieldKey') or name.text()) for name, _ in card.cells), dashboard_model.DASHBOARD_FIELDS)
                positions = [(name.y(), value.parentWidget().y(), value.height()) for name, value in card.cells]
                geometry = (card.widget.height(), positions, card.action.mapTo(card.widget, QtCore.QPoint(0, 0)).y(),
                            self.dashboard.updated.geometry().getRect(), self.dashboard.go_all.geometry().getRect())
                self.assertGreater(self.dashboard.pause_all.x(), self.dashboard.go_all.x())
                if baseline is None:
                    baseline = geometry
                self.assertEqual(geometry, baseline, (width, mode))
                for name, value in card.cells:
                    if (name.property('fieldKey') or name.text()) == 'Speed':
                        self.assertIsInstance(value, QtWidgets.QComboBox)
                        continue
                    self.assertGreater(value.width(), value.parentWidget().width() * .8)
                    self.assertFalse(value.wordWrap())
                    self.assertNotIn('\n', value.text())
                    self.assertEqual(value.toolTip(), value.text())
                self.assertFalse(card.message.wordWrap())
                self.assertNotIn('\n', card.message.text())
                if mode == 'waiting':
                    self.assertIn('with a second line', card.message.toolTip())
                    self.assertGreater(card.message.fontMetrics().horizontalAdvance(card.message.text()), card.message.width())
                destination = os.environ.get('COMIC_LAYOUT_ARTIFACTS')
                if destination:
                    folder = Path(destination); folder.mkdir(parents=True, exist_ok=True)
                    self.assertTrue(card.widget.grab().save(str(folder / f'card-{width}-{mode}.png')))

    def test_the_dashboard_shows_the_library_once_it_is_read_and_says_it_is_drawn(self):
        self.assertFalse(self.pages.drawn())
        answers = []
        self.pages.reopened(answers.append)
        self.assertEqual(answers, [True])
        self.assertTrue(self.pages.drawn())
        self.assertEqual([call[0] for call in self.actions.calls], ['context', 'saved_files', 'poll'])
        self.assertFalse(self.actions.named('poll')[0][2]['library'])
        d, c = self.dashboard, self.card
        self.assertEqual(c.pill.text(), 'Paused')
        self.assertEqual(c.pill.property('tone'), 'warning')
        # What is so, a field and its value each; the buttons say what can be done.
        expected = {'Status': 'Paused', 'Saved': '60', 'Time left': '—', 'Space': '—', 'Speed': 'Fast', 'Download speed': '—'}
        self.assertEqual(self.fields(), expected)
        self.assertFalse(c.message.isVisible() or c.allow.isVisible())
        # Download choices precede the main download and provider sign-out controls.
        self.assertEqual([b.text() for b in c.widget.findChildren(QtWidgets.QPushButton) if not b.isHidden()],
                         ['Download: All types', 'Continue', 'Sign out'])
        self.assertTrue(c.action.isEnabled())
        self.assertIn(ROOT, d.save.text())
        self.assertEqual(d.updated.text(), 'Automatic updates paused')
        self.assertEqual(d.library_title.text(), 'All sites')
        self.assertEqual([cell[0] for cell in d.metric_cells],
                         ['Saved episodes', 'Saved files', 'Episodes on this device', 'Cloud episode copies'])
        self.assertEqual([number.text() for _, number in d.metric_cells], ['70', '140', '60', '10'])
        # One total and the folder action make the compact summary; other aggregate data stays in its tooltip.
        self.assertEqual([number.parentWidget().isVisible() for _, number in d.metric_cells], [True, False, False, False])
        self.assertIn('Saved files', d.metric_cells[0][1].parentWidget().toolTip())
        # The counts and the places speak for themselves: no sentence repeats them, nor says what the files are.
        self.assertFalse(d.library_summary.isVisible())
        self.assertNotIn('CBZ', ' '.join(label.text() for label in d.library_card.findChildren(QtWidgets.QLabel)))
        self.assertEqual([b.text() for b in d.place_labels], ['This device | 60 episodes · 120 files', 'Backblaze B2 | 10 episodes · 20 files'])

    def test_every_site_that_works_has_a_card_and_one_not_opened_yet_offers_only_its_sign_in(self):
        self.open()
        d = self.dashboard
        self.assertEqual(list(d.cards), ['tapas', 'tappytoon', 'webtoon'])
        later = d.cards['tappytoon']
        self.assertEqual(later.pill.text(), 'Not signed in')
        self.assertEqual(self.fields('tappytoon'), {r['name']: r['value'] for r in dashboard_model.card_summary()['rows']})
        self.assertEqual((later.action.text(), later.action.isVisible(), later.action.isEnabled(), later.allow.isHidden()),
                         ('Sign in', True, True, True))
        # One sign-in at a time, in the window: the site is chosen (and opened) first, then its sign-in starts.
        self.shell.opens = True
        later.action.click()
        self.assertEqual(self.shell.calls, [('choose_site', 'tappytoon')])
        self.assertEqual(len(self.sites['tappytoon'].named('signin')), 1)
        self.assertEqual(self.actions.named('signin'), [])

    def test_each_site_has_its_own_go_and_pause_and_every_open_site_is_refreshed(self):
        self.shell.open = ['tapas', 'webtoon']
        webtoon = self.sites['webtoon']
        webtoon.reading['account']['status'] = 'finished'
        self.open()
        self.assertEqual([call[0] for call in webtoon.calls], ['context', 'saved_files', 'poll'])
        self.assertEqual(self.dashboard.cards['webtoon'].pill.text(), 'Done')
        self.assertEqual(self.fields('webtoon')['Status'], 'This run is complete')
        self.dashboard.cards['webtoon'].action.click()
        self.assertEqual((len(webtoon.named('go')), len(self.actions.named('go'))), (1, 0))
        self.assertEqual(self.dashboard.cards['webtoon'].pill.text(), 'Working')
        self.assertEqual(self.card.pill.text(), 'Paused')
        self.assertTrue(self.dashboard.pause_all.isVisible())
        self.pages.poll()
        self.assertEqual((len(webtoon.named('poll')), len(self.actions.named('poll'))), (2, 2))

    def test_optional_field_hints_stay_next_to_values_when_present(self):
        window_pages.paint(Q, self.window, False)
        self.actions.reading['status']['estimate'] = {'waiting_episodes': 900, 'seconds': 54_000,
                                                      'left_bytes': 409_000_000_000, 'free_bytes': 473_000_000_000}
        self.open()
        # Exercise the reusable field renderer directly. Estimates are no longer dashboard fields.
        detail = dashboard_model.view(self.pages.state, NOW)
        self.card._fields(detail['rows'])
        self.assertEqual((self.fields()['Time left'], self.fields()['Space']),
                         ('15 hours', '409 GB to go | 473 GB free'))
        hints = dict(zip(((name.property('fieldKey') or name.text()) for name, _ in self.card.cells), self.card.hints, strict=True))
        self.assertEqual([name for name, hint in hints.items() if hint.isVisible()], ['Time left', 'Space'])
        self.assertEqual(hints['Time left'].toolTip(), 'A rough guess, based on the download so far.')
        # The ? follows its data without changing the fixed row height.
        settle()
        for name, value in self.card.cells:
            if (name.property('fieldKey') or name.text()) in ('Time left', 'Space'):
                self.assertLessEqual(value.width(), value.fontMetrics().horizontalAdvance(value.text()) + 4)
                self.assertTrue(hints[(name.property('fieldKey') or name.text())].sizePolicy().retainSizeWhenHidden())
                self.assertLessEqual(hints[(name.property('fieldKey') or name.text())].x() - value.geometry().right(), 12)
        if destination := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
            from pathlib import Path
            self.assertTrue(self.card.widget.grab().save(str(Path(destination) / 'hints-next-to-values.png')))
        # A tap shows what hovering would, for a touch screen with no pointer to hover.
        hints['Space'].click()
        self.assertTrue(QtWidgets.QToolTip.isVisible())
        self.assertEqual(QtWidgets.QToolTip.text(), hints['Space'].toolTip())
        QtWidgets.QToolTip.hideText()
        self.actions.reading['status']['estimate'] = {'waiting_episodes': 900}
        self.pages.poll()
        hints = dict(zip(((name.property('fieldKey') or name.text()) for name, _ in self.card.cells), self.card.hints, strict=True))
        self.assertEqual([name for name, hint in hints.items() if hint.isVisible()], [])

    def test_go_on_all_sites_starts_each_that_can_go_and_pause_all_pauses_each_that_runs(self):
        self.shell.open = ['tapas', 'tappytoon', 'webtoon']
        self.sites['tappytoon'].reading['status']['session_configured'] = False
        self.open()
        d = self.dashboard
        self.assertTrue(d.go_all.isEnabled())
        self.assertFalse(d.pause_all.isVisible())
        d.go_all.click()
        self.assertEqual([len(self.sites[key].named('go')) for key in ('tapas', 'tappytoon', 'webtoon')], [1, 0, 1])
        self.assertTrue(d.pause_all.isVisible())
        self.assertFalse(d.go_all.isEnabled())
        d.pause_all.click()
        self.assertEqual([len(self.sites[key].named('pause')) for key in ('tapas', 'tappytoon', 'webtoon')], [1, 0, 1])
        self.assertFalse(d.pause_all.isVisible())

    def test_cards_use_the_compact_three_two_one_column_layout(self):
        self.open()
        d = self.dashboard
        for width, columns in ((1100, 3), (800, 2), (640, 1)):
            self.window.resize(width, 900)
            settle()
            self.assertEqual(d.columns, columns)
            self.assertEqual(d.grid.getItemPosition(d.grid.indexOf(d.library_card)), (0, 0, 1, columns))
            # The saved total is whole at every width: a narrow page scrolls sideways before it cuts the number.
            number = d.metric_cells[0][1]
            self.assertGreaterEqual(number.width(), number.fontMetrics().horizontalAdvance(number.text()))
            # Start all and Pause all end the top line, or take their own under it when three cards do not fit.
            self.assertEqual(d.go_all.parentWidget(), d.library_actions if columns < 3 else d.library_top)
            self.assertEqual(d.pause_all.parentWidget(), d.go_all.parentWidget())
            self.assertGreater(d.pause_all.x(), d.go_all.x())
            self.assertTrue(d.go_all.isVisible())
            self.assertEqual(d.widget.horizontalScrollBar().maximum(), 0)
            for index, card in enumerate(d.cards.values()):
                self.assertEqual(d.grid.getItemPosition(d.grid.indexOf(card.widget)),
                                 (1 + index // columns, index % columns, 1, 1))
        d._resized(window_pages.CARD_COLUMNS_FROM + d.margins - 1)
        self.assertEqual(d.columns, 1)
        d._resized(window_pages.CARD_THREE_COLUMNS_FROM + d.margins)
        self.assertEqual(d.columns, 3)

    def test_the_all_sites_card_counts_every_open_site(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open()
        self.assertEqual([number.text() for _, number in self.dashboard.metric_cells], ['140', '280', '120', '20'])
        self.assertEqual([b.text() for b in self.dashboard.place_labels],
                         ['This device | 120 episodes · 240 files', 'Backblaze B2 | 20 episodes · 40 files'])
        self.sites['webtoon'].summary_fails = True
        self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
        self.pages.poll()
        # A site that could not be counted is left out; the others still show.
        self.assertEqual([number.text() for _, number in self.dashboard.metric_cells], ['70', '140', '60', '10'])
        # Whatever was replaced on the way is gone from the page at once, not drawn under the new until Qt deletes it.
        d, card = self.dashboard, self.dashboard.cards['tapas']

        def shown(widget, kind, name):
            return sorted(id(w) for w in widget.findChildren(kind)
                          if name in (w.objectName(), w.property('kind')) and not w.isHidden())
        self.assertEqual(shown(card.widget, QtWidgets.QLabel, 'fieldName'), sorted(id(name) for name, _ in card.cells if name.objectName() == 'fieldName' and not name.isHidden()))
        self.assertEqual(shown(d.library_card, QtWidgets.QLabel, 'place'), [])
        self.assertEqual(shown(d.library_card, QtWidgets.QFrame, 'metric'), [id(d.metric_cells[0][1].parentWidget())])
        # Provider availability can rebuild the cards. Before deferred deletion runs,
        # the retired cards must already be hidden so they cannot cover their replacements.
        retired = [item.widget for item in d.cards.values()]
        self.assertTrue(all(not widget.isHidden() for widget in retired))
        d._sites([{'key': 'tapas', 'name': 'Tapas', 'available': True}])
        self.assertTrue(all(widget.isHidden() for widget in retired))
        self.assertFalse(d.cards['tapas'].widget.isHidden())

    def test_go_pause_and_sign_in_ask_the_library_and_show_its_answer(self):
        self.open()
        c = self.card
        c.action.click()
        self.assertEqual(len(self.actions.named('go')), 1)
        self.assertEqual((c.action.text(), c.action.isEnabled()), ('Pause', True))
        self.assertEqual((c.pill.text(), self.fields()['Status']), ('Working', 'Checking and saving your episodes'))
        polls = len(self.actions.named('poll'))
        c.action.click()
        self.assertEqual((len(self.actions.named('pause')), len(self.actions.named('go'))), (1, 1))
        self.assertEqual(c.action.text(), 'Continue')
        settle()
        self.assertEqual(len(self.actions.named('poll')), polls + 1)

    def test_pause_then_switch_to_files_enables_start_as_soon_as_the_worker_is_ready(self):
        self.open()
        self.pages.set_episode_list_only('tapas', True)
        self.actions.account(status='running', list_only=True)
        self.actions.reading['status']['worker'] = {'reported_state': 'busy'}
        self.pages.poll_site('tapas')
        self.card.action.click()
        settle()
        self.pages.set_episode_list_only('tapas', False)
        self.assertFalse(self.card.action.isEnabled())
        self.assertEqual(self.card.message.text(), 'Finishing the current step')
        self.actions.reading['status']['worker'] = {'reported_state': 'ready'}
        count = len(self.actions.named('poll'))
        self.clock[0] += 2
        self.pages.tick()
        self.assertTrue(self.card.action.isEnabled())
        self.assertEqual(self.card.message.text(), '')
        self.clock[0] += 3
        self.pages.tick()
        self.assertEqual(len(self.actions.named('poll')), count + 1)
        self.assertFalse(self.actions.named('go'))

    def test_signing_in_is_offered_when_needed_and_says_where_to_finish(self):
        self.actions.reading['status']['session_configured'] = False
        self.open()
        c = self.card
        self.assertTrue(c.action.isEnabled())
        self.assertEqual((c.action.text(), c.pill.text(), self.fields()['Status']), ('Sign in', 'Sign in', 'Sign in to get started'))
        c.action.click()
        self.assertEqual((len(self.actions.named('signin')), len(self.actions.named('go'))), (1, 0))
        self.assertEqual((c.action.text(), c.action.isEnabled()), ('Signing in…', False))
        self.assertTrue(c.message.text().startswith('Finish signing in to Tapas.'))

    def test_go_then_an_expired_session_shows_signin_instead_of_the_earlier_connected_check(self):
        self.actions.reading['site_auth'] = {'status': 'verified'}
        self.open()
        c = self.card
        self.assertEqual(self.fields()['Status'], 'Paused')
        c.action.click()
        self.actions.account(status='held', code='login_required')
        self.actions.reading['status']['worker'] = {'reported_state': 'ready'}
        self.pages.poll()
        self.assertEqual((c.action.text(), c.action.isEnabled()), ('Sign in', True))
        self.assertNotIn('Account', self.fields())
        self.assertEqual(self.fields()['Status'], 'Sign in to continue')

    def test_go_that_fails_before_it_returns_still_requires_a_new_signin(self):
        self.actions.reading['site_auth'] = {'status': 'verified'}
        self.actions.reading['account'] = {'status': 'held', 'code': 'login_required'}
        self.open()
        self.assertEqual((self.card.action.text(), self.card.action.isEnabled()), ('Continue', True))
        self.actions.go = lambda: self.actions.account(status='held', code='login_required')
        self.card.action.click()
        self.pages.poll()
        self.assertEqual((self.card.action.text(), self.card.action.isEnabled()), ('Sign in', True))

    def test_provider_cards_show_short_nonzero_download_issues(self):
        self.actions.reading['status'].update(episodes_by_status={'archived': 100, 'unavailable': 44,
                                                                 'unsupported': 3, 'failed': 2},
                                              unsupported_by_reason={'scheduled': 1, 'reader_manifest_incomplete': 2})
        self.open('settings/downloads')
        settle()
        self.assertEqual(list(self.settings.provider_cards), ['tapas', 'tappytoon', 'webtoon'])
        card = self.settings.provider_cards['tapas']
        table = card.not_downloaded
        self.assertTrue(table.isVisible())
        self.assertEqual([table.horizontalHeaderItem(i).text() for i in range(2)], ['Issue', 'Episodes'])
        self.assertEqual([(table.item(i, 0).text(), table.item(i, 1).text()) for i in range(table.rowCount())],
                         [('Download errors', '2'), ('Incomplete content', '2')])
        self.assertFalse(table.wordWrap())
        self.assertTrue(card.device_stored.isVisible())
        self.assertGreaterEqual(table.viewport().height(), sum(table.rowHeight(i) for i in range(table.rowCount())))

    def test_provider_storage_card_shows_stable_episode_types(self):
        self.open('settings/downloads')
        card = self.settings.provider_cards['tapas']
        s = self.pages.state
        s.status = dict(s.status or {}, episode_types={
            'free': {'saved': 12, 'waiting': 2}, 'bought': {'saved': 3, 'waiting': 0},
            'limited': {'saved': 4, 'waiting': 1}, 'unclassified': {'saved': 0, 'waiting': 0}})
        card.show(s, dashboard_model.view(s, 1_000_000.0))
        self.assertEqual([cell.text() for cell in card.episode_types['limited']], ['4', '1'])
        self.assertEqual([cell.text() for cell in card.episode_types['bought']], ['3', '0'])
        card.show(None, {})
        self.assertTrue(all(cell.text() == '—' for cells in card.episode_types.values() for cell in cells))

    def test_a_refusal_is_said_on_its_card_and_in_settings_until_the_next_action(self):
        self.open()
        self.actions.refused['go'] = 'An import is active. Try again after this batch finishes.'
        self.card.action.click()
        message = self.card.message
        self.assertEqual((message.text(), message.property('error')), ('An import is active. Try again after this batch finishes.', 'true'))
        self.assertEqual((self.card.action.text(), self.card.action.isEnabled()), ('Continue', True))
        self.pages.go_to('settings')
        self.assertEqual(self.settings.provider_cards['tapas'].choice_status.text(),
                         'An import is active. Try again after this batch finishes.')
        del self.actions.refused['go']
        self.pages.go()
        self.assertIsNone(self.pages.state.message)
        self.assertFalse(self.settings.status.isVisible())

    def test_while_an_action_runs_the_buttons_wait_and_nothing_else_starts(self):
        self.open()
        self.shell.held = []
        self.card.action.click()
        self.assertFalse(self.card.action.isEnabled() or self.dashboard.files.isEnabled())
        self.card.action.click()
        self.pages.go()
        self.pages.poll()
        self.pages.cloud_test()
        self.assertEqual(len(self.shell.held), 1)
        self.shell.release()
        self.assertEqual(len(self.actions.named('go')), 1)
        self.assertTrue(self.dashboard.files.isEnabled())

    def test_a_library_whose_sites_cannot_be_read_is_still_refreshed(self):
        self.actions.refused['context'] = 'The service is temporarily unavailable. Try again shortly.'
        answers = []
        self.pages.reopened(answers.append)
        self.assertEqual((answers, [call[0] for call in self.actions.calls]), ([True], ['context', 'saved_files', 'poll']))
        self.assertEqual(self.card.pill.text(), 'Paused')
        self.pages.go_to('settings/downloads')
        self.assertFalse(self.settings.site_row.isVisible())

    def test_a_failed_refresh_says_it_will_retry_and_the_next_good_one_clears_it(self):
        self.open()
        self.actions.refused['poll'] = 'The service is temporarily unavailable. Try again shortly.'
        answers = []
        self.pages.poll(answers.append)
        self.assertEqual(answers, [False])
        self.assertTrue(self.card.message.text().startswith('Could not refresh progress.'))
        self.assertEqual(self.dashboard.updated.text(), 'Status unavailable · start to refresh')
        self.assertEqual(self.card.pill.text(), 'Offline')
        del self.actions.refused['poll']
        self.clock[0] += 5
        self.pages.poll()
        self.assertFalse(self.card.message.isVisible())
        self.assertEqual(self.card.pill.text(), 'Paused')

    def test_the_timer_leaves_idle_sites_untouched_and_follows_only_started_work(self):
        self.shell.open = ['tapas', 'webtoon', 'tappytoon']
        self.open()
        for key in self.shell.open:
            self.sites[key].calls.clear()
        for _ in range(3):
            self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
            self.pages.poll(automatic=True)
            self.pages.render()
        self.assertTrue(all(not self.sites[key].calls for key in self.shell.open))
        self.assertEqual(self.dashboard.updated.text(), 'Automatic updates paused')
        self.assertNotIn('Reconnecting', [card.pill.text() for card in self.dashboard.cards.values()])
        self.pages.go('tapas')
        self.sites['tapas'].calls.clear()
        self.pages.poll(automatic=True)
        self.assertEqual(len(self.sites['tapas'].named('poll')), 1)
        self.assertFalse(self.sites['webtoon'].calls or self.sites['tappytoon'].calls)
        self.sites['tapas'].reading['account']['status'] = 'finished'
        self.sites['tapas'].reading['status']['worker']['reported_state'] = 'ready'
        self.pages.poll(automatic=True)
        self.assertTrue(self.pages.states['tapas'].summary)
        for key in self.shell.open:
            self.sites[key].calls.clear()
        self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
        self.pages.poll(automatic=True)
        self.assertTrue(all(not self.sites[key].calls for key in self.shell.open))
        # An explicit refresh remains available without starting a download.
        self.pages.poll_site('webtoon')
        self.assertEqual(len(self.sites['webtoon'].named('poll')), 1)

    def test_a_downloader_starting_after_a_sign_in_is_read_on_the_timer_and_once_more_when_its_time_is_up(self):
        self.open()
        self.actions.reading['status']['worker']['reported_state'] = 'offline'
        self.actions.reading['site_auth'] = {'status': 'connected'}
        self.pages.poll_site('tapas')  # The sign-in was kept now; its downloader has not said it is there.
        s = self.pages.states['tapas']
        settle()
        self.actions.calls.clear()
        self.clock[0] += 60
        self.pages.poll(automatic=True)
        self.assertEqual(len(self.actions.named('poll')), 1)
        self.clock[0] += dashboard_model.STARTING_SECONDS - 61
        self.pages.render(); settle()
        self.assertEqual(len(self.actions.named('poll')), 1)  # Not before its time is up.
        # It said it is there just after the last timed read. Its time is up: one look finds it, and no more follow.
        self.actions.reading['status']['worker']['reported_state'] = 'ready'
        self.clock[0] += 1
        self.pages.render(); settle()
        self.assertEqual(len(self.actions.named('poll')), 2)
        self.assertEqual(dashboard_model.worker_state(s, self.clock[0]), 'ready')
        self.actions.reading['status']['worker']['reported_state'] = 'offline'
        self.pages.poll_site('tapas')
        self.actions.calls.clear()
        for _ in range(3):
            self.clock[0] += 1
            self.pages.render(); settle()
        self.pages.poll(automatic=True)
        self.assertEqual(self.actions.calls, [])  # Looked at once for this sign-in; the timer leaves it be again.

    def test_the_clocks_second_draws_the_window_again_only_when_what_it_shows_has_changed(self):
        self.open('settings/downloads')
        with mock.patch.object(self.dashboard, 'show', wraps=self.dashboard.show) as dashboard, \
                mock.patch.object(self.settings, 'show', wraps=self.settings.show) as settings:
            self.pages.tick(); self.pages.tick()
            self.assertEqual((dashboard.call_count, settings.call_count), (0, 0))
            self.pages.state.busy = True  # Something to show has changed.
            self.pages.tick()
            self.assertEqual((dashboard.call_count, settings.call_count), (1, 1))
            self.pages.tick()
            self.assertEqual(dashboard.call_count, 1)
            self.pages.state.choice_message = 'That folder is not there'  # Said only on the one site's own card.
            self.pages.tick(); self.pages.tick()
            self.assertEqual(dashboard.call_count, 2)
            self.pages.counting['tapas'] = self.pages.state
            self.pages.tick()
            self.assertEqual(dashboard.call_count, 3)
            del self.pages.counting['tapas']
            self.pages.render(); self.pages.render()  # Asked for outright, it is always drawn.
            self.assertEqual(dashboard.call_count, 5)
            self.pages.tick()
            self.assertEqual(dashboard.call_count, 5)
            self.pages.go_to('dashboard')
            count = dashboard.call_count
            self.pages.tick()
            self.assertEqual(dashboard.call_count, count)

    def test_buttons_that_are_replaced_leave_the_page_at_once(self):
        self.open('settings/downloads')
        card = self.settings.provider_cards['tapas']
        old = list(card.option_buttons)
        self.assertTrue(old and all(card.options_box.indexOf(button) >= 0 for button in old))
        card._storage_options([{'key': 'device', 'label': 'Only here', 'enabled': True, 'checked': True}])
        self.assertTrue(all(button.isHidden() and card.options_box.indexOf(button) < 0 for button in old))
        self.assertEqual([button.text() for button in card.option_buttons], ['Only here'])
        self.settings._cleanups([{'test_id': 't1', 'text': 'Clean up', 'enabled': True}])
        button, = self.settings.cleanups
        self.assertGreaterEqual(self.settings.cleanup_box.indexOf(button), 0)
        self.settings._cleanups([])
        self.assertTrue(button.isHidden() and self.settings.cleanup_box.indexOf(button) < 0)

    def test_a_pause_finishes_its_inflight_step_then_stops_local_status_reads(self):
        self.open()
        self.actions.reading['account']['status'] = 'stopped'
        self.actions.reading['status']['worker']['reported_state'] = 'busy'
        self.pages.poll_site('tapas')
        self.actions.calls.clear()
        self.pages.poll(automatic=True)
        self.assertEqual(len(self.actions.named('poll')), 1)
        self.actions.reading['status']['worker']['reported_state'] = 'ready'
        self.pages.poll(automatic=True)
        self.assertEqual(len(self.actions.named('poll')), 2)
        self.pages.poll(automatic=True)
        self.assertEqual(len(self.actions.named('poll')), 2)
        self.assertTrue(self.card.action.isEnabled())

    def test_the_saved_files_are_counted_once_more_when_a_paused_download_has_stopped_saving(self):
        self.open()
        self.card.action.click()
        self.card.action.click()
        settle()
        self.assertEqual((len(self.actions.named('go')), len(self.actions.named('pause'))), (1, 1))
        counts = len(self.actions.named('saved_files'))
        # The downloader was still saving when Pause was pressed: its files are counted when it has stopped.
        self.actions.reading['status']['worker']['reported_state'] = 'ready'
        self.clock[0] += 2
        self.pages.tick()
        self.assertEqual(self.actions.named('saved_files')[counts:], [('saved_files', (), {'summary': True, 'refresh': True})])
        # Once: the paused site is then left alone, and the disk is not read again.
        for _ in range(3):
            self.clock[0] += dashboard_model.POLL_SECONDS
            self.pages.tick()
            self.pages.poll(automatic=True)
        self.assertEqual(len(self.actions.named('saved_files')), counts + 1)

    def test_progress_reads_between_hourly_recounts_do_not_scan_saved_files(self):
        self.open()
        initial = len(self.actions.named('saved_files'))
        for _ in range(10):
            self.clock[0] += dashboard_model.POLL_SECONDS
            self.pages.poll()
        self.assertEqual(len(self.actions.named('saved_files')), initial)
        self.clock[0] += dashboard_model.LIBRARY_SECONDS
        self.pages.poll()
        self.assertEqual(len(self.actions.named('saved_files')), initial + 1)

    def test_a_slow_recount_does_not_delay_downloader_progress_or_start_duplicate_counts(self):
        self.open()
        self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
        self.shell.held = []
        self.pages.poll()
        self.assertEqual(len(self.shell.held), 2)
        recount, progress = self.shell.held
        self.shell.held = []
        self.shell.finish(*progress)
        for _ in range(5):
            self.clock[0] += dashboard_model.POLL_SECONDS
            self.actions.reading['account']['status'] = 'running'
            self.pages.poll()
            self.assertEqual(len(self.shell.held), 1)
            self.shell.finish(*self.shell.held.pop())
            self.assertEqual(self.pages.state.refreshed_at, self.clock[0])
            self.assertFalse(self.pages.state.offline)
            self.assertNotIn('reconnect', self.dashboard.updated.text())
        # A newer count request arrives while the first count is still running.
        self.pages.state.library_refresh = True
        self.actions.summary_fails = True
        self.shell.finish(*recount)
        self.assertIs(self.pages.state.summary, False)
        self.assertFalse(self.dashboard.counting.isVisible())
        self.assertTrue(self.dashboard.library_summary.isVisible())
        self.assertTrue(self.pages.state.library_refresh)
        self.assertFalse(self.pages.state.offline)
        self.assertEqual(self.pages.state.refreshed_at, self.clock[0])
        self.pages.poll()
        self.assertEqual(len(self.shell.held), 2)
        self.shell.release()

    def test_a_count_for_an_old_folder_cannot_replace_the_new_folders_counts(self):
        self.open()
        old = self.pages.state
        self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
        self.shell.held = []
        self.pages.poll()
        recount, progress = self.shell.held
        self.shell.held = None
        self.pages.reopened()
        fresh = self.pages.state
        self.assertIsNot(fresh, old)
        fresh.summary = {'episode_count': 999}
        self.shell.finish(*recount)
        self.shell.finish(*progress)
        self.assertEqual(fresh.summary, {'episode_count': 999})
        self.assertFalse(self.pages.polling or self.pages.counting)

    def test_a_refresh_for_a_library_that_was_replaced_meanwhile_is_dropped(self):
        self.open()
        first = self.pages.state
        self.shell.held = []
        self.pages.poll()
        self.pages.reopened()
        self.clock[0] += 10
        self.shell.release()
        self.assertEqual(first.refreshed_at, NOW)
        self.assertIsNot(self.pages.state, first)
        self.assertTrue(self.pages.state.loaded and self.pages.drawn())
        self.assertEqual(self.pages.state.refreshed_at, NOW + 10)

    def test_the_connection_can_be_allowed_from_a_card_when_saving_waits_for_it(self):
        self.actions.reading['network'] = {'wifi_only': True, 'allowed': False, 'reason': 'metered_connection'}
        self.open()
        c = self.card
        self.assertTrue(c.allow.isVisible() and c.allow.isEnabled())
        self.assertFalse(c.action.isVisible())
        self.assertEqual(c.allow.parentWidget(), c.action.parentWidget())
        height = c.widget.sizeHint().height()
        self.assertTrue(self.fields()['Status'].startswith('This connection is metered'))
        c.allow.click()
        self.assertEqual(self.actions.named('wifi_only')[0][1], (False,))
        self.assertFalse(c.allow.isVisible())
        self.assertTrue(c.action.isVisible())
        self.assertEqual(c.widget.sizeHint().height(), height)
        self.assertEqual(self.pages.state.network, {'wifi_only': False, 'allowed': True})

    def test_the_site_list_in_settings_chooses_a_site_and_stops_nothing(self):
        self.open('settings/downloads')
        site = self.settings.site
        self.assertEqual([site.itemText(i) for i in range(site.count())], ['Tapas', 'Tappytoon', 'Webtoon', 'Elsewhere — coming later'])
        self.assertTrue(site.model().item(2).isEnabled()); self.assertFalse(site.model().item(3).isEnabled())
        site.activated.emit(1)
        self.assertEqual(self.shell.calls, [('choose_site', 'tappytoon')])
        self.assertEqual(site.currentData(), 'tapas')
        self.pages.go()
        self.assertTrue(site.isEnabled())
        self.actions.reading['site_auth'] = {'status': 'running'}
        self.pages.poll()
        self.assertFalse(site.isEnabled())

    def test_choosing_an_open_site_shows_its_settings_and_keeps_every_card(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open('settings/downloads')
        self.shell.chosen = 'webtoon'
        self.pages.site_chosen()
        self.assertEqual(self.settings.site.currentData(), 'webtoon')
        self.assertEqual(self.card.speed.accessibleName(), 'Speed on Webtoon')
        self.assertEqual(self.sites['webtoon'].named('context'), [('context', (), {})])
        self.assertTrue(self.pages.states['tapas'].loaded)

    def test_a_site_being_opened_says_so_on_its_card(self):
        self.open()
        s = self.pages.opening('webtoon', 'Opening Webtoon…')
        self.assertEqual(self.dashboard.cards['webtoon'].message.text(), 'Opening Webtoon…')
        self.assertFalse(self.dashboard.cards['webtoon'].action.isEnabled())
        s.busy, s.message = False, None
        self.pages.render()
        self.assertEqual(self.dashboard.cards['webtoon'].pill.text(), 'Not signed in')

    def test_the_library_card_opens_the_folder_and_says_when_it_cannot_count(self):
        self.open()
        cells = [number for _, number in self.dashboard.metric_cells]
        places = list(self.dashboard.place_labels)
        self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
        self.pages.poll()
        self.assertFalse(self.actions.named('poll')[-1][2]['library'])
        self.assertEqual(self.actions.named('saved_files')[-1][2], {'summary': True, 'refresh': False})
        self.assertEqual([number for _, number in self.dashboard.metric_cells], cells)
        self.assertEqual(self.dashboard.place_labels, places)
        self.assertEqual(self.dashboard.files.text(), 'Open library folder')
        self.dashboard.files.click()
        self.assertEqual(self.shell.calls, [('open_folder',)])
        self.assertEqual(self.pages.route, 'dashboard')
        self.actions.summary_fails = True
        self.pages.go_to('dashboard')
        self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
        self.pages.poll()
        self.assertEqual(self.dashboard.library_summary.text(), storage_model.LIBRARY_UNAVAILABLE)
        self.assertTrue(self.dashboard.library_summary.isVisible())
        self.actions.summary_fails = False
        self.clock[0] += dashboard_model.LIBRARY_SECONDS + 1
        self.pages.poll()
        self.assertFalse(self.dashboard.library_summary.isVisible())

    def test_links_open_only_backblazes_own_pages_in_the_browser(self):
        self.open()
        self.pages.link('billing')
        self.assertEqual(self.shell.calls, [('open_url', window_pages.B2_PAGES['billing'])])
        self.pages.go_to('settings')
        self.settings.tabs['b2'].click()
        self.assertEqual(self.pages.route, 'settings/b2')
        self.pages.link('https://example.com/elsewhere')
        self.assertEqual(self.pages.route, 'dashboard')
        self.assertEqual(len(self.shell.calls), 1)
        self.pages.go_to('settings/storage')
        self.assertEqual(self.pages.route, 'settings/downloads')
        self.pages.link('browse')
        self.assertEqual(self.shell.calls[-1], ('open_url', window_pages.B2_PAGES['browse']))

    def test_the_theme_switch_shows_where_it_leads(self):
        self.open()
        theme = self.pages.header.theme
        self.assertEqual((theme.text(), theme.toolTip()), ('☾', 'Switch to dark mode'))
        theme.click()
        self.assertEqual(self.shell.calls, [('toggle_theme',)])
        self.assertEqual((theme.text(), theme.accessibleName()), ('☀', 'Switch to light mode'))


class NavigationTests(PagesCase):
    def test_header_displays_the_launcher_book_in_both_themes(self):
        from pathlib import Path
        from PIL import Image

        self.open()
        launcher = Path(__file__).resolve().parents[1] / 'packaging/windows/comic-archiver.ico'
        with Image.open(launcher) as image:
            book = image.convert('RGB')
        header = self.pages.header.widget
        mark = header.layout().itemAt(0).widget()
        for dark in (False, True):
            window_pages.paint(Q, self.window, dark)
            settle()
            rendered = mark.grab().toImage()
            for x, y in ((0.50, 0.20), (0.32, 0.66), (0.15, 0.20)):
                expected = book.getpixel((int(x * book.width), int(y * book.height)))
                actual = rendered.pixelColor(int(x * rendered.width()), int(y * rendered.height()))
                self.assertEqual(actual.getRgb()[:3], expected)

    def test_the_header_and_the_tabs_lead_to_each_page(self):
        self.open()
        window_pages.paint(Q, self.window, False)
        settle()
        if destination := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
            from pathlib import Path
            self.assertTrue(self.window.grab().save(str(Path(destination) / 'dashboard-no-library.png')))
        nav = self.pages.header.nav
        self.assertEqual(list(nav), ['dashboard', 'library', 'settings'])
        self.assertEqual(self.pages.stack.count(), 3)
        self.assertTrue(hasattr(self.pages, 'library'))
        nav['settings'].click()
        self.assertEqual(self.pages.route, 'settings/downloads')
        self.assertEqual(self.pages.stack.currentWidget(), self.settings.widget)
        self.assertTrue(self.settings.tabs['downloads'].isChecked() and nav['settings'].isChecked())
        self.assertTrue(self.settings.panels['downloads'].isVisible())
        self.assertFalse(self.settings.panels['b2'].isVisible())
        self.settings.tabs['b2'].click()
        self.assertEqual(self.pages.route, 'settings/b2')
        self.assertTrue(self.settings.panels['b2'].isVisible() and not self.settings.panels['downloads'].isVisible())
        nav['dashboard'].click()
        self.assertEqual(self.pages.stack.currentWidget(), self.dashboard.widget)

    def test_the_header_keeps_its_page_names_whole_in_a_narrow_window(self):
        self.open()
        header = self.pages.header
        for width in (1400, 640):
            self.window.resize(width, 900)
            settle()
            self.assertEqual(self.window.width(), width)
            for button in header.nav.values():
                self.assertGreaterEqual(button.width(), button.sizeHint().width())
                self.assertEqual(button.iconSize().width() - button.iconSize().height(), 8)
            self.assertEqual(header.theme.geometry().right(), width - 33)
            self.assertGreater(header.theme.x(), header.nav['settings'].geometry().right())
            self.assertTrue(header.theme.isVisible())

    def test_about_names_the_author_and_shows_every_license_the_app_carries(self):
        self.open()
        self.settings.tabs['about'].click()
        s = self.settings
        self.assertEqual(self.pages.route, 'settings/about')
        self.assertTrue(s.panels['about'].isVisible() and not s.panels['downloads'].isVisible())
        words = ' '.join(label.text() for label in s.panels['about'].findChildren(QtWidgets.QLabel))
        self.assertIn('Ben Crute', words)
        self.assertIn('MIT license', words)
        choice = s.license_choice
        self.assertEqual([choice.itemText(i) for i in range(2)], ['Comic Archiver (MIT license)', 'Third-party notices'])
        self.assertIn('Copyright (c) 2026 Ben Crute', s.license_text.toPlainText())
        self.assertTrue(s.license_text.isReadOnly())
        choice.activated.emit(1)
        self.assertTrue(s.license_text.toPlainText().startswith('# Third-party notices'))

    def test_support_has_its_own_tab_with_one_button_and_about_has_no_support_items(self):
        self.open()
        s = self.settings
        self.assertEqual(list(s.tabs), ['downloads', 'b2', 'support', 'about'])
        s.tabs['support'].click()
        self.assertEqual(self.pages.route, 'settings/support')
        self.assertTrue(s.panels['support'].isVisible() and not s.panels['about'].isVisible())
        buttons = [button.text() for button in s.panels['support'].findChildren(QtWidgets.QPushButton)]
        self.assertEqual(buttons, ['Email support', 'Open r/ComicArchiver'])
        words = ' '.join(label.text() for label in s.panels['support'].findChildren(QtWidgets.QLabel))
        self.assertIn('Need help?', words)
        self.assertIn('ben@comicarchiver.com', words)
        self.assertIn('Comic Archiver subreddit', words)
        self.assertIn('no titles, folder names or sign-in details', words)
        self.assertFalse(s.support_note.isVisible())
        self.assertEqual(s.panels['about'].findChildren(QtWidgets.QPushButton), [s.update_check])
        about = ' '.join(label.text() for label in s.panels['about'].findChildren(QtWidgets.QLabel))
        self.assertNotIn('support', about.lower())

    def test_the_subreddit_button_opens_the_subreddit_in_the_browser(self):
        self.open()
        self.settings.tabs['support'].click()
        self.shell.calls.clear()
        self.settings.subreddit.click()
        self.assertEqual(self.shell.calls, [('open_url', 'https://www.reddit.com/r/ComicArchiver/')])

    def test_a_support_email_names_the_version_and_the_log_to_attach(self):
        from urllib.parse import parse_qs, urlsplit
        url = window_pages.support_email('0.4.2', 'Comic Archiver log 2026-11-14 10.00.00.txt')
        parts = urlsplit(url)
        self.assertEqual((parts.scheme, parts.path), ('mailto', 'ben@comicarchiver.com'))
        asked = parse_qs(parts.query)
        self.assertEqual(asked['subject'], ['Comic Archiver 0.4.2: help'])
        self.assertEqual(asked['body'], ['What happened, and what were you doing at the time?\n\n\n'
                                         'Log: Comic Archiver log 2026-11-14 10.00.00.txt'])
        self.assertNotIn(' ', url)
        # Without a log, the email asks what happened and names no file.
        self.assertEqual(parse_qs(urlsplit(window_pages.support_email('0.4.2', None)).query)['body'],
                         ['What happened, and what were you doing at the time?'])

    def test_email_support_saves_one_log_in_the_downloads_folder_shows_it_then_opens_the_email(self):
        from pathlib import Path
        import tempfile
        from unittest import mock
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        downloads, state = Path(temporary.name) / 'Downloads', Path(temporary.name) / 'state'
        state.mkdir()
        (state / 'desktop.log').write_text(f'2026-11-04 10:00:00,000 INFO the library is open\nopened {FOLDER}\n')
        self.assertTrue(self.pages.downloads())
        self.open()
        self.settings.tabs['support'].click()
        s = self.settings
        with mock.patch.object(self.pages, 'downloads', return_value=str(downloads)), \
                mock.patch('comic_archive.app_runtime.state_dir', return_value=state):
            s.email.click()
        saved, = downloads.iterdir()
        self.assertRegex(saved.name, r'^Comic Archiver log [0-9-]{10} [0-9.]{8}\.txt$')
        text = saved.read_text(encoding='utf-8')
        # The details, every open site's records, then the app's log, in one file.
        self.assertIn('\n== Tapas\nSign-in: signed in', text)
        self.assertIn('\n== Tappytoon\nNot opened yet', text)
        self.assertIn('=== Tapas: episodes not saved\nseries 11 episode 22: failed job_failed', text)
        self.assertIn('INFO the library is open', text)
        self.assertLess(text.index('== Tapas'), text.index('=== Tapas'))
        self.assertLess(text.index('=== Tapas'), text.index('=== The app’s log'))
        self.assertNotIn(FOLDER, text)
        self.assertIn('This step stopped in <library>/tapas/Library/x.cbz', text)
        self.assertEqual(s.support_note.text(), f'Your log is saved in your Downloads folder as “{saved.name}”. '
                                                'Attach it to the email.')
        self.assertTrue(s.support_note.isVisible() and s.email.isEnabled())
        # The log is shown first, then the email opens in front of it.
        self.assertEqual(self.shell.calls[-2:], [('show_file', saved),
                                                 ('open_url', window_pages.support_email(license_texts.version(), saved.name))])
        self.shell.calls.clear()
        # A site that cannot be read is said in the file; a file that cannot be saved is said on the page.
        self.actions.refused['support_records'] = 'No.'
        with mock.patch.object(self.pages, 'downloads', return_value=str(downloads)), \
                mock.patch('comic_archive.app_runtime.state_dir', return_value=state), \
                mock.patch('comic_archive.support_log.save', side_effect=app_actions.Refused('x', 'No.')) as save:
            s.email.click()
        self.assertIn('=== A site could not be read: request_unavailable', save.call_args.args[1])
        self.assertEqual(s.support_note.text(), window_pages.LOG_FAILED)
        self.assertTrue(s.email.isEnabled())
        # Without a log the email still opens, naming no file, and nothing is shown.
        self.assertEqual(self.shell.calls, [('open_url', window_pages.support_email(license_texts.version(), None))])

    def test_without_cloud_storage_there_is_no_backblaze_tab_card_or_offer(self):
        self.actions.cloud_offered = False
        self.open('settings/b2')
        self.assertEqual(self.pages.route, 'settings/downloads')
        self.assertFalse(self.settings.tabs['b2'].isVisible())
        self.assertFalse(self.actions.named('poll')[0][2]['cloud'])
        self.pages.go_to('settings/storage')
        card = self.settings.provider_cards['tapas']
        self.assertFalse(card.cloud_row.isVisible() or card.choice.isVisible())
        self.pages.go_to('dashboard')
        self.assertEqual([cell[0] for cell in self.dashboard.metric_cells], ['Saved episodes', 'Saved files'])
        self.assertIn(ROOT, self.dashboard.save.text())


class DownloadSettingsTests(PagesCase):
    def test_wheeling_over_speed_keeps_scrolling_without_changing_pace_or_focus(self):
        self.shell.open = ['tapas', 'webtoon']
        self.actions.reading['account']['speed'] = 'medium'
        self.open()
        self.window.resize(1180, 420)  # Force overflow even with the compact three-card layout.
        self.window.activateWindow()
        lower = self.dashboard.cards['webtoon'].speed
        lower.setFocus()
        settle()
        speed = self.dashboard.cards['tapas'].speed
        area = self.dashboard.widget
        scroll = area.verticalScrollBar()
        scroll.setValue(speed.mapTo(area.widget(), QtCore.QPoint()).y() - area.viewport().height() // 2)
        settle()
        start = scroll.value()
        self.assertGreater(start, 0)
        self.assertEqual(speed.focusPolicy(), QtCore.Qt.FocusPolicy.StrongFocus)
        for pixel, angle in ((0, 120), (0, 240), (35, 0)):
            before = scroll.value()
            point = speed.rect().center()
            event = QtGui.QWheelEvent(QtCore.QPointF(point), QtCore.QPointF(speed.mapToGlobal(point)),
                                      QtCore.QPoint(0, pixel), QtCore.QPoint(0, angle),
                                      QtCore.Qt.MouseButton.NoButton, QtCore.Qt.KeyboardModifier.NoModifier,
                                      QtCore.Qt.ScrollPhase.NoScrollPhase, False)
            APP.sendEvent(speed, event)
            settle()
            self.assertLessEqual(scroll.value(), before)
            self.assertEqual(speed.currentData(), 'medium')
            self.assertEqual(self.actions.named('speed'), [])
            self.assertTrue(lower.hasFocus())
        self.assertLess(scroll.value(), start)

    def test_each_dashboard_speed_dropdown_changes_only_its_site_without_changing_the_settings_selection(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open('settings/downloads')
        self.shell.chosen = 'webtoon'
        self.pages.site_chosen()
        self.pages.go_to('dashboard')
        speed = self.dashboard.cards['tapas'].speed
        self.assertEqual((speed.accessibleName(), speed.currentData()), ('Speed on Tapas', 'fast'))
        pick(speed, 'medium')
        self.assertEqual(self.actions.named('speed')[0][1], ('medium',))
        self.assertEqual((speed.currentData(), speed.toolTip()), ('medium', 'About half the Fast speed.'))
        self.assertEqual(self.sites['webtoon'].named('speed'), [])
        self.assertEqual(self.dashboard.cards['webtoon'].speed.currentData(), 'fast')
        self.assertEqual((self.shell.chosen, self.settings.site.currentData()), ('webtoon', 'webtoon'))
        self.pages.go_to('settings/downloads')
        self.assertFalse(hasattr(self.settings, 'speed') or hasattr(self.settings, 'speed_row'))

    def test_a_speed_change_shows_its_progress_and_restores_the_saved_value_on_failure(self):
        self.shell.open = ['tapas', 'webtoon']
        self.actions.reading['account']['status'] = 'running'
        self.open()
        self.shell.held = []
        speed = self.card.speed
        self.window.activateWindow()
        speed.setFocus()
        settle()
        self.assertTrue(speed.hasFocus())
        scroll = self.dashboard.widget.verticalScrollBar()
        position = scroll.value()
        pick(speed, 'medium')
        settle()
        self.assertFalse(speed.isEnabled())
        self.assertFalse(self.dashboard.cards['webtoon'].speed.hasFocus())
        self.assertEqual(scroll.value(), position)
        self.assertEqual(self.card.message.text(), 'Changing speed to Medium…')
        self.assertFalse(self.card.action.isEnabled())
        self.actions.refused['speed'] = 'The download is still stopping. The speed was not changed and it remains paused.'
        self.actions.reading['account']['status'] = 'stopped'
        self.shell.release()
        self.assertEqual(speed.currentData(), 'fast')
        self.assertIn('still stopping', self.card.message.text())
        self.assertEqual(self.pages.state.account['status'], 'stopped')
        self.assertEqual(self.card.action.text(), 'Continue')
        self.assertTrue(speed.isEnabled())

    def test_card_actions_do_not_focus_another_provider_or_move_the_scroll_position(self):
        from PySide6 import QtTest
        self.shell.open = ['tapas', 'webtoon', 'tappytoon']
        self.open()
        self.window.resize(800, 700)
        self.window.activateWindow()
        area = self.dashboard.widget
        for key in self.shell.open:
            card = self.dashboard.cards[key]
            for operation in ('go', 'pause', 'sign_out'):
                with self.subTest(provider=key, operation=operation):
                    button = card.signout if operation == 'sign_out' else card.action
                    self.assertTrue(button.isEnabled())
                    if operation != 'sign_out':
                        self.assertEqual(card.doing, operation)
                    area.ensureWidgetVisible(button)
                    button.setFocus()
                    settle()
                    self.assertTrue(button.hasFocus())
                    position = area.verticalScrollBar().value()
                    self.shell.held = []
                    if operation == 'pause':
                        QtTest.QTest.keyClick(button, QtCore.Qt.Key.Key_Space)
                    else:
                        QtTest.QTest.mouseClick(button, QtCore.Qt.MouseButton.LeftButton)
                    settle()
                    self.assertFalse(button.isEnabled())
                    self.assertEqual(area.verticalScrollBar().value(), position)
                    for other, other_card in self.dashboard.cards.items():
                        if other != key:
                            focus = APP.focusWidget()
                            self.assertFalse(focus is not None and other_card.widget.isAncestorOf(focus))
                    if operation == 'pause':
                        self.sites[key].reading['status']['worker'] = {'reported_state': 'ready'}
                    self.shell.release()
                    settle()
                    self.assertEqual(len(self.sites[key].named(operation)), 1)
                    self.assertEqual(area.verticalScrollBar().value(), position)
                    for other, other_card in self.dashboard.cards.items():
                        if other != key:
                            focus = APP.focusWidget()
                            self.assertFalse(focus is not None and other_card.widget.isAncestorOf(focus))

    def test_an_enabled_dashboard_control_keeps_keyboard_focus_during_refresh(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open()
        self.window.activateWindow()
        for control in (self.card.action, self.card.speed, self.card.signout):
            control.setFocus()
            settle()
            self.assertTrue(control.hasFocus())
            self.pages.render()
            settle()
            self.assertTrue(control.hasFocus())

    def test_connection_permission_disappearing_does_not_focus_the_next_card(self):
        self.shell.open = ['tapas', 'webtoon']
        self.actions.reading['network'] = {'wifi_only': True, 'allowed': False, 'reason': 'metered_connection'}
        self.open()
        self.window.resize(800, 700)
        self.window.activateWindow()
        area = self.dashboard.widget
        area.ensureWidgetVisible(self.card.allow)
        self.card.allow.setFocus()
        settle()
        self.assertTrue(self.card.allow.hasFocus())
        position = area.verticalScrollBar().value()
        self.pages.of('tapas').network = {'wifi_only': True, 'allowed': True}
        self.pages.render()
        settle()
        self.assertTrue(self.card.action.isVisible())
        self.assertIsNone(APP.focusWidget())
        self.assertFalse(self.dashboard.cards['webtoon'].speed.hasFocus())
        self.assertEqual(area.verticalScrollBar().value(), position)

    def test_sign_out_asks_first_then_forgets_the_sign_in_and_offers_sign_in_again(self):
        self.open()
        s = self.card
        self.assertTrue(s.signout.isVisible() and s.signout.isEnabled())
        self.assertEqual(s.signout.text(), 'Sign out')
        self.assertEqual(s.signout.accessibleName(), 'Sign out of Tapas')
        self.assertEqual(s.signout.property('kind'), 'destructive')
        self.assertFalse(hasattr(self.settings, 'signout'))
        row = s.primary.parentWidget().layout()
        self.assertEqual(row.indexOf(s.signout), row.indexOf(s.primary) + 1)
        self.assertIn('Signing out removes it from Comic Archiver only.', s.signout.toolTip())
        question = ('ask', window_pages.SIGN_OUT.format(site='Tapas'))
        self.assertIn('This signs out only Comic Archiver, on this computer.', question[1])
        self.shell.answer = False
        s.signout.click()
        self.assertEqual((self.shell.calls, self.actions.named('sign_out')), ([question], []))
        self.shell.answer = True
        s.signout.click()
        self.assertEqual(self.shell.calls, [question, question])
        self.assertEqual(len(self.actions.named('sign_out')), 1)
        # Said at once, before the library is read again.
        self.assertFalse(self.pages.state.status['session_configured'])
        self.assertEqual(self.pages.state.site_auth, {'status': 'idle'})
        self.assertFalse(s.signout.isVisible())
        polls = len(self.actions.named('poll'))
        settle()
        self.assertGreater(len(self.actions.named('poll')), polls)
        self.assertFalse(s.signout.isVisible())
        self.pages.go_to('dashboard')
        self.assertEqual((self.card.action.text(), self.card.action.isEnabled()), ('Sign in', True))
        self.assertEqual(self.card.message.text(), '')

    def test_dashboard_sign_out_uses_its_provider_when_settings_has_another_provider_selected(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open('settings/downloads')
        self.shell.chosen = 'webtoon'
        self.pages.site_chosen()
        self.pages.go_to('dashboard')
        tapas, webtoon = self.dashboard.cards['tapas'], self.dashboard.cards['webtoon']
        self.assertTrue(tapas.signout.isVisible() and webtoon.signout.isVisible())
        tapas.signout.click()
        self.assertEqual(self.shell.calls[-1], ('ask', window_pages.SIGN_OUT.format(site='Tapas')))
        self.assertEqual(len(self.actions.named('sign_out')), 1)
        self.assertEqual(self.sites['webtoon'].named('sign_out'), [])
        self.assertEqual(self.shell.chosen, 'webtoon')
        self.assertFalse(tapas.signout.isVisible())
        self.assertTrue(webtoon.signout.isVisible())
        self.assertTrue(self.pages.of('webtoon').status['session_configured'])

    def test_signing_out_names_the_library_folders_it_could_not_reach(self):
        self.actions.kept = ['/media/drive/Comic Archiver']
        self.open()
        self.shell.answer = True
        self.card.signout.click()
        said = ('Signed out of Tapas, except in this library folder, which Comic Archiver can\'t reach:\n'
                '/media/drive/Comic Archiver\nConnect the drive it\'s on, choose the folder using the edit icon beside '
                'the library folder on the dashboard, and sign out there.')
        self.assertEqual(self.pages.state.message, dashboard_model.Message(said, True))
        settle()  # A refresh keeps it; the next thing the person does clears it.
        self.pages.go_to('dashboard')
        self.assertEqual(self.card.message.text(), ' '.join(said.split()))
        self.assertEqual(window_pages.SIGNED_OUT_AWAY[2].format(site='Tapas', folders='/a\n/b'),
                         'Signed out of Tapas, except in these library folders, which Comic Archiver can\'t reach:\n/a\n/b\n'
                         'Connect the drives they\'re on, choose each folder using the edit icon beside the '
                         'library folder on the dashboard, and sign out there.')

    def test_a_connection_the_library_folder_brought_is_asked_about_once_before_episodes_go_to_it(self):
        target = self.actions.reading['cloud']['targets'][0]
        target.update(enabled=True, confirmed=False)
        self.shell.answer = False
        self.open('dashboard')
        settle()
        question = ('ask', window_pages.CLOUD_CONFIRM.format(bucket='the Backblaze B2 bucket "comic-library-0123"'))
        self.assertIn('This library folder saves new episodes to the Backblaze B2 bucket "comic-library-0123". That '
                      'connection came with the folder', question[1])
        self.assertEqual(self.shell.calls, [question])
        self.assertEqual([call[1] for call in self.actions.named('cloud_confirm')], [('b2', False)])
        self.assertFalse(self.pages.state.cloud['targets'][0]['enabled'])  # Saved here from now on.
        # Asked once in a window, even if the answer was not kept.
        target.update(enabled=True, confirmed=False)
        self.pages.poll(); settle()
        self.assertEqual(self.shell.calls, [question])
        # Another folder opened is asked about; with no bucket name to show when its connection file has none.
        target['bucket'], self.shell.answer = None, True
        self.open('dashboard'); settle()
        self.assertEqual(self.shell.calls[-1], ('ask', window_pages.CLOUD_CONFIRM.format(bucket='a Backblaze B2 bucket')))
        self.assertEqual([call[1] for call in self.actions.named('cloud_confirm')], [('b2', False), ('b2', True)])
        self.assertTrue(self.pages.state.cloud['targets'][0]['enabled'])
        # One set up or agreed to here, or turned off, is never asked about.
        for answer in ({'confirmed': True}, {'confirmed': False, 'enabled': False}):
            target.update({'enabled': True, **answer})
            self.open('dashboard'); settle()
            self.assertEqual(len(self.shell.calls), 2)

    def test_a_reading_asked_for_before_a_change_finished_is_not_shown_and_the_site_is_read_again(self):
        self.open()
        settle()
        polls = len(self.actions.named('poll'))
        self.shell.held = []
        self.pages.poll_site('tapas')  # Asked for first...
        self.pages.go('tapas')
        self.shell.release([1, 0])  # ...and back after Go has finished: older than what Go left.
        settle()
        self.assertEqual(len(self.actions.named('poll')), polls + 2)
        self.assertNotIn('tapas', self.pages.polling)

    def test_something_happening_during_a_reading_brings_one_more_reading_and_the_timer_none(self):
        self.open()
        settle()
        polls = len(self.actions.named('poll'))
        self.shell.held = []
        self.pages.poll_site('tapas')
        self.pages.poll_site('tapas', timed=True)
        self.shell.release()
        settle()
        self.assertEqual(len(self.actions.named('poll')), polls + 1)
        self.shell.held = []
        self.pages.poll_site('tapas')
        for _ in range(2):
            self.pages.poll_soon('tapas')
            settle()
        self.assertEqual(len(self.shell.held), 1)
        self.shell.release()
        settle()
        self.assertEqual(len(self.actions.named('poll')), polls + 3)
        self.assertEqual(self.pages.again, set())

    def test_the_b2_steps_point_at_where_the_choice_of_storage_is_now(self):
        self.assertNotIn('Storage tab', window_pages.B2_STEP6)
        self.assertIn('Downloads &amp; storage tab', window_pages.B2_STEP6)
        self.open('settings/b2')
        buttons = [b for b in self.pages.settings.widget.findChildren(QtWidgets.QPushButton)
                   if b.text() == 'Go to Downloads && storage']
        self.assertEqual(len(buttons), 1)
        buttons[0].click()
        self.assertEqual(self.pages.route, 'settings/downloads')

    def test_a_cloud_question_that_closed_with_the_app_records_nothing_and_is_asked_again(self):
        target = self.actions.reading['cloud']['targets'][0]
        target.update(enabled=True, confirmed=False)
        self.shell.answer = None
        self.open('dashboard')
        settle()
        self.assertEqual(len(self.shell.calls), 1)
        self.assertEqual(self.actions.named('cloud_confirm'), [])
        self.assertTrue(self.pages.state.cloud['targets'][0]['enabled'])
        self.shell.answer = True
        self.pages.poll(); settle()
        self.assertEqual(len(self.shell.calls), 2)
        self.assertEqual([call[1] for call in self.actions.named('cloud_confirm')], [('b2', True)])

    def test_sign_out_waits_for_a_download_and_a_refusal_is_said(self):
        self.actions.reading['account'] = {'status': 'running', 'configured': True, 'phase': 'archive', 'speed': 'fast'}
        self.open()
        s = self.card
        self.assertFalse(s.signout.isEnabled())
        self.assertEqual(s.signout.toolTip(), 'Pause the download to sign out.')
        self.actions.reading['account']['status'] = 'stopped'
        self.actions.refused['sign_out'] = 'Pause the download first.'
        self.open()
        s.signout.click()
        self.assertEqual(len(self.actions.named('sign_out')), 1)
        self.assertTrue(self.pages.state.status['session_configured'])
        self.assertTrue(s.signout.isVisible())
        self.assertIn('Pause the download first.', s.message.text())
        # While another change runs, nothing is asked.
        self.pages.state.busy = True
        self.shell.calls.clear()
        self.pages.sign_out()
        self.assertEqual(self.shell.calls, [])

    def test_the_dashboard_speed_can_change_while_saving_and_signed_out_sites_keep_a_disabled_dropdown(self):
        self.actions.reading['account']['status'] = 'running'
        self.open()
        speed = self.card.speed
        self.assertTrue(speed.isEnabled())
        self.assertIn('briefly pauses and resumes', speed.toolTip())
        self.actions.reading['status']['session_configured'] = False
        self.pages.reopened()
        self.assertFalse(speed.isEnabled())
        self.assertEqual(speed.currentIndex(), -1)
        self.assertIn('Sign in to Tapas', speed.toolTip())
        self.assertTrue(speed.isVisible())

    def test_saving_on_any_connection_can_be_turned_on_in_settings_and_off_again(self):
        self.open('settings/downloads')
        box = self.settings.network
        self.assertTrue(self.settings.connections.isVisible() and box.isEnabled())
        self.assertEqual((box.text(), box.isChecked()), ('Also save on metered and mobile connections', False))
        self.assertIn('waits on a metered or mobile connection', self.settings.network_help.text())
        box.click()
        self.assertEqual(self.actions.named('wifi_only')[0][1], (False,))
        self.assertFalse(self.pages.state.network['wifi_only'])
        self.assertFalse(self.pages.state.network_saving)
        self.assertTrue(box.isChecked() and box.isEnabled())
        self.assertTrue(self.settings.network_help.text().startswith('Saving uses any connection'))
        # Off again: saving waits for Wi-Fi or a wired connection, as it did before.
        box.click()
        self.assertEqual([call[1] for call in self.actions.named('wifi_only')], [(False,), (True,)])
        self.assertTrue(self.pages.state.network['wifi_only'])
        self.assertFalse(box.isChecked())
        self.assertIn('waits on a metered or mobile connection', self.settings.network_help.text())

    def test_a_connection_choice_in_settings_is_read_once_more_by_every_other_open_site(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open('settings/downloads')
        settle()
        webtoon = self.sites['webtoon']
        self.assertTrue(self.pages.states['webtoon'].network['wifi_only'])
        # The rule is kept once for the library folder: every site reads the same one.
        webtoon.reading['network'] = {'wifi_only': False, 'allowed': True}
        webtoon.calls.clear()
        self.settings.network.click()
        settle()
        self.assertEqual(len(webtoon.named('poll')), 1)
        self.assertFalse(self.pages.states['webtoon'].network['wifi_only'])

    def test_a_connection_choice_made_while_another_action_runs_is_put_back(self):
        self.open('settings/downloads')
        self.shell.held = []
        self.pages.go()
        self.assertFalse(self.settings.network.isEnabled())
        self.settings.network.setChecked(True)  # A click that was already on its way.
        self.pages.wifi_choice(True)
        self.assertTrue(self.pages.state.network['wifi_only'])
        self.assertEqual(self.actions.named('wifi_only'), [])
        self.assertFalse(self.pages.state.network_saving)
        self.assertFalse(self.settings.network.isChecked())

    def test_a_refused_connection_choice_shows_the_saved_one_again(self):
        self.open('settings/downloads')
        self.actions.refused['wifi_only'] = 'This action is unavailable. Check the connection and selected library.'
        self.settings.network.click()
        self.assertEqual(len(self.actions.named('wifi_only')), 1)
        self.assertTrue(self.pages.state.network['wifi_only'])
        self.assertFalse(self.settings.network.isChecked())
        self.assertEqual(self.settings.provider_cards['tapas'].choice_status.text(),
                         'This action is unavailable. Check the connection and selected library.')


class StorageSettingsTests(PagesCase):
    def test_provider_cards_do_not_open_or_query_inactive_sites(self):
        self.open('settings/downloads')
        self.assertEqual(list(self.settings.provider_cards), ['tapas', 'tappytoon', 'webtoon'])
        self.assertEqual(self.sites['webtoon'].calls, [])
        self.assertEqual(self.sites['tappytoon'].calls, [])
        self.assertEqual(self.settings.provider_cards['webtoon'].device_stored.text(), '—')
        self.assertEqual(self.settings.provider_cards['webtoon'].issues_status.text(), 'Not checked')

    def test_storage_changes_and_refusals_stay_with_the_clicked_provider(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open('settings/downloads')
        self.shell.chosen = 'webtoon'
        self.pages.site_chosen()
        tapas = self.settings.provider_cards['tapas']
        tapas.option_buttons[1].click()
        self.assertEqual(self.actions.named('choose_storage')[0][1][0], 'b2')
        self.assertEqual(self.sites['webtoon'].named('choose_storage'), [])
        self.assertEqual(self.shell.chosen, 'webtoon')
        self.actions.refused['choose_storage'] = 'Storage unavailable.'
        tapas.option_buttons[0].click()
        self.assertEqual(tapas.choice_status.text(), 'Storage unavailable.')
        self.assertEqual(self.settings.provider_cards['webtoon'].choice_status.text(), '')
        settle()
        self.assertTrue(tapas.option_buttons[1].isChecked())

    def test_cloud_settings_open_for_the_clicked_provider(self):
        self.shell.open = ['tapas', 'webtoon']
        self.open('settings/downloads')
        self.shell.chosen = 'webtoon'
        self.shell.opens = True
        self.pages.site_chosen()
        self.settings.provider_cards['tapas'].b2_setup.click()
        self.assertEqual(self.shell.chosen, 'tapas')
        self.assertEqual(self.pages.route, 'settings/b2')
        self.assertEqual(self.settings.site.currentData(), 'tapas')

    def test_storage_is_chosen_among_the_places_that_passed_their_check(self):
        self.open('settings/storage')
        s = self.settings.provider_cards['tapas']
        self.assertEqual([b.text() for b in s.option_buttons], ['This device', 'Backblaze B2'])
        self.assertTrue(s.option_buttons[0].isChecked() and s.option_buttons[1].isEnabled())
        self.assertEqual(s.choice_help.text(), 'New episodes stay in the save folder.')
        s.option_buttons[1].click()
        chosen, targets = self.actions.named('choose_storage')[0][1]
        self.assertEqual((chosen, [t['provider'] for t in targets]), ('b2', ['b2']))
        self.assertTrue(s.option_buttons[1].isChecked())
        self.assertTrue(s.choice_help.text().startswith('Each new episode is uploaded to Backblaze B2'))
        self.assertIn('Backblaze B2', self.dashboard.destination.text())
        self.assertIn(ROOT, self.dashboard.save.text())

    def test_a_refused_storage_choice_says_why_and_shows_the_kept_one_again(self):
        self.open('settings/storage')
        s = self.settings.provider_cards['tapas']
        self.actions.refused['choose_storage'] = 'This action is unavailable. Check the connection and selected library.'
        s.option_buttons[1].click()
        self.assertEqual((s.choice_status.text(), s.choice_status.property('error')),
                         ('This action is unavailable. Check the connection and selected library.', 'true'))
        polls = len(self.actions.named('poll'))
        settle()
        self.assertEqual(len(self.actions.named('poll')), polls + 1)
        self.assertTrue(s.option_buttons[0].isChecked())

    def test_the_storage_choice_is_locked_while_saving_and_says_why(self):
        self.actions.reading['account']['status'] = 'running'
        self.open('settings/storage')
        s = self.settings.provider_cards['tapas']
        self.assertFalse(any(b.isEnabled() for b in s.option_buttons))
        self.assertTrue(s.choice_lock.text().endswith('Press Pause on the dashboard first.'))
        self.assertFalse(self.dashboard.change_folder.isEnabled())
        self.assertEqual(self.dashboard.change_folder.toolTip(), 'Pause saving before you change the folder.')

    def test_a_choice_made_while_another_action_runs_waits(self):
        self.open('settings/storage')
        self.shell.held = []
        self.pages.go()
        self.pages.choose_storage('b2')
        self.assertEqual(len(self.shell.held), 1)

    def test_the_folder_is_shown_opened_and_changed_through_the_window(self):
        self.open('settings/storage')
        s = self.settings.provider_cards['tapas']
        self.assertFalse(hasattr(s, 'folder') or hasattr(s, 'change_folder'))
        self.pages.go_to('dashboard')
        self.assertIn(ROOT, self.dashboard.save.text())
        self.assertNotIn(FOLDER, self.dashboard.save.text())
        self.assertEqual(s.device_stored.text(), '60 episodes stored · 3.0 GB')
        self.assertEqual((s.b2_pill.text(), s.b2_stored.text(), s.b2_setup.text()), ('Set up', '10 episodes stored · 500 MB', 'Cloud settings'))
        self.dashboard.files.click()
        self.dashboard.change_folder.click()
        self.assertEqual(self.shell.calls, [('open_folder',), ('choose_location',)])
        self.pages.go_to('settings/storage')
        s.b2_setup.click()
        self.assertEqual(self.pages.route, 'settings/b2')


class B2SettingsTests(PagesCase):
    def setUp(self):
        super().setUp()
        self.actions.reading['cloud']['targets'] = []

    def test_a_wide_window_is_filled_and_the_steps_keep_a_width_that_reads_easily(self):
        self.window.resize(1900, 900)
        self.open('settings/b2')
        settle()
        s = self.settings
        self.assertGreater(s.panels['b2'].width(), window_style.READING + 400)
        for part in (s.step3, s.bucket, s.key_id, s.application_key, s.cloud_status):
            self.assertEqual(part.maximumWidth(), window_style.READING)
            self.assertLessEqual(part.width(), window_style.READING)
        # A state box's words sit beside its label and take what the box has.
        words = [label for label in s.b2_state.findChildren(QtWidgets.QLabel) if label.wordWrap()]
        self.assertTrue(words)
        self.assertTrue(all(label.maximumWidth() > window_style.READING for label in words))

    def test_a_mistyped_key_is_named_before_anything_is_sent(self):
        self.open('settings/b2')
        s = self.settings
        self.assertEqual(s.bucket.text(), 'comic-library-0123456789ab')
        self.assertIn('comic-library-0123456789ab', s.step3.text())
        self.assertTrue(s.setup.isVisible() and not s.fold_row.isVisible())
        type_into(s.bucket, 'bad')
        s.connect.click()
        self.assertEqual(s.action_status.text(), 'Type a bucket name of 6 to 63 letters, numbers or hyphens, as in step 2.')
        self.assertEqual(s.action_status.property('error'), 'true')
        self.assertEqual(s.bucket.text(), 'bad')
        type_into(s.bucket, 'my-comics-bucket')
        type_into(s.key_id, 'K0012345abcd')
        type_into(s.application_key, 'short')
        s.connect.click()
        self.assertEqual(s.action_status.text(), 'Paste the keyID and applicationKey exactly as Backblaze shows them.')
        self.assertEqual(self.actions.named('cloud_signin'), [])

    def test_a_key_that_connects_is_sent_once_and_then_forgotten(self):
        self.open('settings/b2')
        s = self.settings
        self.assertEqual(s.application_key.echoMode(), QtWidgets.QLineEdit.EchoMode.Password)
        type_into(s.bucket, 'my-comics-bucket')
        type_into(s.key_id, 'K0012345abcd')
        type_into(s.application_key, 'K001secretsecret')
        s.application_key.returnPressed.emit()
        self.assertEqual(self.actions.named('cloud_signin')[0][1],
                         ('b2', {'key_id': 'K0012345abcd', 'application_key': 'K001secretsecret', 'bucket': 'my-comics-bucket'}))
        self.assertEqual(s.action_status.text(), storage_model.CONNECTING)
        self.assertTrue(s.cancel.isVisible())
        self.assertFalse(s.connect.isEnabled() or s.key_id.isEnabled())
        self.assertEqual(s.key_id.text(), 'K0012345abcd')
        settle()
        self.assertEqual((s.key_id.text(), s.application_key.text()), ('', ''))
        self.assertEqual(s.auth.text(), 'Signed in. Next, click Test cloud connection.')
        self.assertIsNone(self.pages.state.bucket_draft)

    def test_a_refused_key_keeps_the_bucket_as_typed_and_says_why(self):
        self.open('settings/b2')
        s = self.settings
        self.actions.refused['cloud_signin'] = 'This action is unavailable. Check the connection and selected library.'
        type_into(s.bucket, 'my-comics-bucket')
        type_into(s.key_id, 'K0012345abcd')
        type_into(s.application_key, 'K001secretsecret')
        s.connect.click()
        self.assertEqual(s.action_status.text(), 'This action is unavailable. Check the connection and selected library.')
        self.assertEqual(s.bucket.text(), 'my-comics-bucket')

    def test_typed_keys_lose_stray_spaces_and_are_forgotten_on_leaving_the_tab(self):
        self.open('settings/b2')
        s = self.settings
        s.key_id.textEdited.emit(' K001 2345abcd\n')
        self.assertEqual(s.key_id.text(), 'K0012345abcd')
        s.bucket.textEdited.emit('my bucket ')
        self.assertEqual((s.bucket.text(), self.pages.state.bucket_draft), ('mybucket', 'mybucket'))
        self.assertIn('<b>mybucket</b>', s.step3.text())
        type_into(s.application_key, 'K001secretsecret')
        self.pages.go_to('dashboard')
        self.assertEqual((s.key_id.text(), s.application_key.text()), ('', ''))

    def test_connecting_waits_while_saving_even_from_the_enter_key(self):
        self.actions.reading['account']['status'] = 'running'
        self.open('settings/b2')
        s = self.settings
        self.assertFalse(s.connect.isEnabled() or s.application_key.isEnabled())
        s.application_key.returnPressed.emit()
        self.assertEqual(self.actions.named('cloud_signin'), [])
        self.assertFalse(s.action_status.isVisible())

    def test_a_key_check_can_be_cancelled(self):
        self.actions.reading['cloud_auth'] = {'status': 'running', 'provider': 'b2'}
        self.open('settings/b2')
        s = self.settings
        self.assertTrue(s.cancel.isVisible())
        self.assertEqual(s.b2_state_pill.text(), 'Checking your key')
        s.cancel.click()
        self.assertEqual(len(self.actions.named('cloud_cancel')), 1)
        self.assertFalse(s.cancel.isVisible())
        self.assertEqual(s.auth.text(), 'Sign-in canceled. Your saved files are safe.')

    def test_sharing_one_backblaze_setup_is_switched_on_its_tab(self):
        self.open('settings/b2')
        s = self.settings
        self.assertTrue(s.shared.isChecked())
        s.shared.click()
        self.assertEqual(self.actions.named('cloud_storage')[0][1], ('separate',))
        self.assertFalse(s.shared.isChecked())
        self.assertEqual(s.sharing_help.text(), 'Each provider has its own Backblaze settings. Choose a provider below.')

    def test_the_setup_pages_open_in_the_browser(self):
        self.open('settings/b2')
        buttons = {btn.text().replace('&&', '&'): btn for btn in self.settings.setup.findChildren(QtWidgets.QPushButton)}
        destinations = {'Create B2 account': 'signup', 'Sign in to Backblaze': 'signin', 'Open Billing': 'billing',
                        'Open Caps & Alerts': 'caps', 'Open Buckets': 'buckets', 'Open Application Keys': 'keys'}
        for label, key in destinations.items():
            with self.subTest(label=label):
                buttons[label].click()
                self.assertEqual(self.shell.calls[-1], ('open_url', window_pages.B2_PAGES[key]))
        self.assertEqual(len(self.shell.calls), len(destinations))


class ConnectedB2Tests(PagesCase):
    def setUp(self):
        super().setUp()
        self.actions.reading['cloud']['targets'][0]['enabled'] = True

    def test_a_connected_b2_folds_its_steps_and_shows_its_costs_on_request(self):
        self.open('settings/b2')
        s = self.settings
        self.assertFalse(s.setup.isVisible())
        self.assertTrue(s.fold_row.isVisible())
        self.assertEqual((s.b2_state_pill.text(), s.connect.text()), ('Uploading to B2', 'Replace B2 connection'))
        s.fold.click()
        self.assertTrue(s.setup.isVisible())
        self.assertEqual(s.fold.text(), 'Hide the setup steps')
        self.assertEqual(s.bucket.text(), 'comic-library-0123')
        self.assertTrue(s.costs_toggle.text().startswith('Estimated Backblaze cost: free up to 10 GB'))
        self.assertFalse(s.costs_body.isVisible())
        s.costs_toggle.click()
        self.assertTrue(s.costs_body.isVisible())
        s.costs_toggle.click()
        self.assertFalse(s.costs_body.isVisible())

    def test_the_connection_test_starts_a_task_and_says_how_it_ended(self):
        self.open('settings/b2')
        s = self.settings
        self.assertTrue(s.test.isEnabled() and s.retry.isEnabled())
        s.test.click()
        self.assertEqual(len(self.actions.named('cloud_test')), 1)
        self.assertEqual(s.action_status.text(), storage_model.TASK_STARTED['cloud-test'])
        self.assertFalse(s.test.isEnabled() or s.retry.isEnabled())
        self.actions.task_result = {'status': 'ok', 'result': {'verified_episodes': 2}}
        self.pages.poll()
        self.assertEqual(self.actions.named('poll')[-1][2]['task'], TASK)
        self.assertEqual(s.action_status.text(), '2 episodes verified; test copies deleted. Local originals retained.')
        self.assertIsNone(self.pages.state.task)
        self.assertTrue(s.test.isEnabled())

    def test_a_cloud_action_answers_for_the_site_it_was_asked_on_after_another_is_chosen(self):
        self.shell.open.append('webtoon')
        self.open('settings/b2')
        tapas, other = self.pages.of('tapas'), self.pages.of('webtoon')
        for start, name, kind in ((self.pages.cloud_test, 'cloud_test', 'cloud-test'),
                                  (lambda: self.pages.cloud_cleanup('t1'), 'cloud_cleanup', 'cloud-cleanup')):
            with self.subTest(name):
                tapas.task = tapas.task_kind = other.task = other.cloud_message = None
                self.shell.chosen, self.shell.held = 'tapas', []
                start()
                self.shell.chosen = 'webtoon'
                self.shell.release()
                self.assertEqual((len(self.actions.named(name)), self.sites['webtoon'].named(name)), (1, []))
                self.assertEqual((tapas.task, tapas.task_kind, other.task, other.cloud_message), (TASK, kind, None, None))
                self.assertEqual(tapas.cloud_message.text, storage_model.TASK_STARTED[kind])
        tapas.task = None
        self.shell.chosen, self.shell.held = 'tapas', []
        self.pages.share_b2(False); self.shell.chosen = 'webtoon'; self.shell.release()
        self.assertEqual((tapas.cloud['storage'], self.sites['webtoon'].named('cloud_storage')), ('separate', []))
        self.shell.chosen, self.shell.held = 'tapas', []
        self.pages.cloud_cancel(); self.shell.chosen = 'webtoon'; self.shell.release()
        self.assertEqual((tapas.cloud_auth, self.sites['webtoon'].named('cloud_cancel')), ({'status': 'cancelled'}, []))
        self.assertNotEqual(other.cloud_auth, {'status': 'cancelled'})

    def test_a_cloud_task_that_fails_says_why_on_the_tab_and_the_dashboard(self):
        self.open('settings/b2')
        s = self.settings
        s.retry.click()
        self.assertEqual(s.action_status.text(), storage_model.TASK_STARTED['cloud'])
        self.actions.task_result = {'status': 'error', 'code': 'cloud_space'}
        self.pages.poll()
        self.assertTrue(s.action_status.text().startswith('The provider reported insufficient cloud storage.'))
        self.assertEqual(s.action_status.property('error'), 'true')
        self.actions.refused['cloud_upload'] = 'The service is temporarily unavailable. Try again shortly.'
        s.retry.click()
        self.assertEqual(s.action_status.text(), 'The service is temporarily unavailable. Try again shortly.')
        self.assertEqual(self.settings.status.text(), 'The service is temporarily unavailable. Try again shortly.')

    def test_an_unfinished_test_cleanup_is_retried_from_its_own_button(self):
        self.actions.reading['cloud']['pending_test_cleanup'] = [{'test_id': 'c' * 64, 'provider': 'b2', 'error_code': 'cloud_connection'}]
        self.open('settings/b2')
        s = self.settings
        self.assertFalse(s.test.isEnabled())
        self.assertIn('Test cleanup pending:', s.repair.text())
        button, = s.cleanups
        self.assertEqual(button.text(), 'Retry Backblaze B2 test cleanup')
        button.click()
        self.assertEqual(self.actions.named('cloud_cleanup')[0][1], ('c' * 64,))
        self.assertEqual(s.action_status.text(), storage_model.TASK_STARTED['cloud-cleanup'])
        self.actions.reading['cloud']['pending_test_cleanup'] = []
        self.actions.task_result = {'status': 'ok'}
        self.pages.poll()
        self.assertEqual(s.cleanups, [])



if __name__ == '__main__':
    unittest.main()


class UpdateSettingsTests(PagesCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        patcher = mock.patch('comic_archive.app_runtime.state_dir', return_value=Path(temporary.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def test_starting_and_opening_about_make_no_request_by_default(self):
        with mock.patch('comic_archive.updates.fetch') as fetch:
            self.open('settings/about')
            self.pages.check_updates()
            self.assertFalse(self.settings.update_automatic.isChecked())
            self.assertFalse(self.pages.update_banner.isVisible())
            self.assertIn('off', self.settings.update_status.text())
            fetch.assert_not_called()

    def test_manual_check_shows_new_version_and_only_the_official_download_link(self):
        with mock.patch('comic_archive.updates.fetch', return_value='99.0.0'), \
                mock.patch.object(license_texts, 'version', return_value='0.5.4'):
            self.open('settings/about')
            self.settings.update_check.click()
            settle()
            self.assertIn('99.0.0', self.settings.update_status.text())
            self.assertTrue(self.pages.update_banner.isVisible())
            self.assertFalse(self.settings.update_automatic.isChecked())
            self.pages.update_download.click()
            self.assertIn(('open_url', 'https://comicarchiver.com/download.html'), self.shell.calls)

    def test_the_new_version_line_stays_on_one_line_and_starts_where_the_header_starts(self):
        with mock.patch('comic_archive.updates.fetch', return_value='99.0.0'), \
                mock.patch.object(license_texts, 'version', return_value='0.5.4'):
            self.open('settings/about')
            self.settings.update_check.click()
            settle()
            notice, button, bar = self.pages.update_notice, self.pages.update_download, self.pages.update_banner
            self.assertEqual(notice.text(), 'Comic Archiver 99.0.0 is available.')
            self.assertEqual(button.text(), 'Get the update')
            # One line, never squeezed into a narrow column that wraps.
            self.assertFalse(notice.wordWrap())
            self.assertGreaterEqual(notice.width(), notice.fontMetrics().horizontalAdvance(notice.text()))
            # The strip spans the window; its words start under the header's first item, the button follows them.
            self.assertEqual(bar.width(), self.pages.widget.width())
            first = self.pages.header.widget.layout().itemAt(0).widget()
            origin = QtCore.QPoint(0, 0)
            self.assertEqual(notice.mapTo(self.pages.widget, origin).x(), first.mapTo(self.pages.widget, origin).x())
            self.assertGreaterEqual(button.x(), notice.x() + notice.width())
            self.assertEqual(self.settings.update_automatic.text(), 'Check automatically once a day')
            if destination := os.environ.get('COMIC_LAYOUT_ARTIFACTS'):
                from pathlib import Path
                self.pages.go_to('dashboard')
                for dark in (False, True):
                    window_pages.paint(Q, self.window, dark)
                    settle()
                    top = self.window.grab(QtCore.QRect(0, 0, self.window.width(), 220))
                    self.assertTrue(top.save(str(Path(destination) / f"update-line-{'dark' if dark else 'light'}.png")))

    def test_opt_in_and_opt_out_are_saved_and_disable_future_requests(self):
        with mock.patch('comic_archive.updates.fetch', return_value='99.0.0') as fetch:
            self.open('settings/about')
            self.settings.update_automatic.setChecked(True)
            self.assertEqual(fetch.call_count, 1)
            self.settings.update_automatic.setChecked(False)
            self.pages.check_updates()
            self.assertEqual(fetch.call_count, 1)
            self.assertIn('off', self.settings.update_status.text())


class GlobalSharingPageTests(PagesCase):
    def test_provider_picker_is_below_the_single_checkbox_and_only_shown_for_individual_setups(self):
        self.open('settings/b2')
        s=self.settings
        self.assertTrue(s.shared.isChecked())
        self.assertFalse(s.site_row.isVisible())
        s.shared.click();settle()
        self.assertFalse(s.shared.isChecked())
        self.assertTrue(s.site_row.isVisible())
        s.shared.click();settle()
        self.assertFalse(s.site_row.isVisible())

    def test_mixed_legacy_choices_need_an_explicit_global_choice_before_editing(self):
        self.actions.reading['cloud']['sharing_storage']='mixed'
        self.open('settings/b2')
        self.assertEqual(self.settings.shared.checkState(), QtCore.Qt.CheckState.PartiallyChecked)
        self.assertFalse(self.settings.site_row.isVisible() or self.settings.connect.isEnabled())
        # Click the partial checkbox: the global choice becomes shared, never another partial state.
        with mock.patch.object(self.actions,'cloud_storage', wraps=self.actions.cloud_storage):
            self.settings.shared.click()
        self.assertEqual(self.actions.named('cloud_storage')[0][1], ('shared',))
