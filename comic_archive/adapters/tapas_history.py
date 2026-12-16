"""Read the normal transaction pager without retaining financial row contents.

The website's history handler replaces .body-holder with data.body, advances
pagination.index and disables Older only when pagination.has_next is false.
This is candidate discovery, not an independent proof of all account ownership.
"""
import hashlib
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

from ..errors import AuthenticationError, MetadataError
from ..models import ArchiveError

LIMIT = 4 * 1024 * 1024
REASONS = frozenset({'row_structure', 'row_balance', 'row_size', 'response_size', 'response_encoding',
                     'response_shape', 'pagination_shape', 'pagination_index_mismatch',
                     'row_incomplete', 'row_empty', 'page_refused'})


def invalid(reason, message):
    error = MetadataError(message)
    error.history_reason = reason
    return error


VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
CELLS = {'td', 'th'}
SECTIONS = {'thead', 'tbody', 'tfoot'}
CONTENT = re.compile(r'/(?:series/[A-Za-z0-9_-]{1,100}(?:/info)?|episode/[1-9][0-9]{0,19})')


class HistoryRows(HTMLParser):
    """Recognize history rows; never infer an empty history from unknown markup."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.row = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        if tag in CELLS | SECTIONS | {'tr'}:
            self._close_table_tags(CELLS if tag in CELLS else CELLS | {'tr'})
            if tag in SECTIONS:
                self._close_table_tags(SECTIONS)
        attrs = dict(attrs)
        is_row = tag == 'tr' or 'tr' in (attrs.get('class') or '').split()
        if is_row:
            if self.row is not None or len(self.rows) >= 1000:
                raise invalid('row_structure', 'History rows have an unsupported structure or count.')
            self.row = {'text': '', 'links': set(), 'depth': len(self.stack)}
        if self.row is not None and tag == 'a':
            href = attrs.get('href')
            if isinstance(href, str):
                try:
                    parts = urlsplit(urljoin('https://tapas.io/', href))
                except ValueError:
                    parts = None
                if parts and parts.scheme == 'https' and parts.netloc == 'tapas.io' and CONTENT.fullmatch(parts.path):
                    self.row['links'].add(urlunsplit(('https', 'tapas.io', parts.path, '', '')))
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if tag in SECTIONS | {'tr', 'table'}:
            self._close_table_tags(CELLS)
        if tag in SECTIONS | {'table'}:
            self._close_table_tags({'tr'})
        if tag == 'table':
            self._close_table_tags(SECTIONS)
        if not self.stack or self.stack[-1] != tag:
            raise invalid('row_balance', 'History rows have an unbalanced structure.')
        self._finish_tag()

    def _close_table_tags(self, tags):
        while self.stack and self.stack[-1] in tags:
            self._finish_tag()

    def _finish_tag(self):
        self.stack.pop()
        if self.row is not None and len(self.stack) == self.row['depth']:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, text):
        if self.row is not None:
            self.row['text'] += text
            if len(self.row['text']) > 16384:
                raise invalid('row_size', 'A history row exceeds the supported size.')


def _before_round(transactions, round_started_at):
    """Use the whole page, since a rendered link need not line up with one transaction."""
    from ..inventory import observation_epoch
    start = observation_epoch(round_started_at)
    if start is None:
        return False
    for row in transactions:
        created = row.get('created_date')
        if not isinstance(created, str) or not re.fullmatch(
                r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', created):
            return False
        when = observation_epoch(created)
        # Allow five minutes for clock skew between Tapas and the device.
        if when is None or when >= start - 300:
            return False
    return True


def read_page(raw, index, *, round_started_at=None):
    """Validate a server-indexed answer before its cursor or candidates are saved."""
    if not isinstance(raw, bytes) or len(raw) > LIMIT:
        raise invalid('response_size', 'History metadata exceeds the supported response size.')
    try:
        answer = json.loads(raw)
    except (ValueError, UnicodeError):
        raise invalid('response_encoding', 'History metadata is not a readable account response.') from None
    if not isinstance(answer, dict) or type(answer.get('code')) is not int:
        raise invalid('response_shape', 'History metadata has an unsupported response shape.')
    if answer['code'] == 401:
        raise AuthenticationError('Tapas requires a fresh browser login to read purchase history.')
    if answer['code'] != 200:
        message = 'Tapas refused the normal purchase-history read.'
        error = invalid('page_refused', message) if answer['code'] == 400 else ArchiveError(message)
        error.history_response_code = answer['code']
        if answer['code'] in {403, 429, 502, 503, 504}:
            error.source_http_status = answer['code']
        raise error
    data = answer.get('data')
    pagination = data.get('pagination') if isinstance(data, dict) else None
    if (not isinstance(pagination, dict) or type(pagination.get('index')) is not int
            or type(pagination.get('has_next')) is not bool
            or not isinstance(data.get('body'), str)):
        raise invalid('pagination_shape', 'History pagination did not confirm the requested page and boundary.')
    if pagination['index'] != index:
        raise invalid('pagination_index_mismatch', 'Tapas returned a different history page from the one requested.')
    body = data['body']
    parser = HistoryRows()
    parser.feed(body)
    parser.close()
    if parser.stack or parser.row is not None:
        raise invalid('row_incomplete', 'History rows have an incomplete structure.')
    # Older responses omit transactions. When supplied, the rows must also
    # confirm that a blank final page contains no purchases.
    transactions = data.get('transactions', [])
    empty = not body.strip() and not pagination['has_next'] and transactions == []
    result = {'authenticated': True, 'scope_verified': True, 'page_identity': f'index:{index}',
              'record_ids': [], 'links': [], 'unresolved_rows': 0,
              'next_cursor': {'contract': 'tapas-transactions-index-v1', 'index': index + 1} if pagination['has_next'] else None,
              'boundary_verified': not pagination['has_next'], 'empty_verified': empty}
    links = set()
    for row in parser.rows:
        text = ' '.join(row['text'].split())
        row_links = row['links']
        if not text and not row_links:
            raise invalid('row_empty', 'History contains an unreadable transaction row.')
        series = {url for url in row_links if '/series/' in url}
        row_links = series or row_links
        # Ink purchases and support payments do not identify archived episodes.
        # An unassociated content-unlock row must remain visible as incomplete.
        if not row_links and re.search(r'\b(?:episode|chapter|unlocked|unlock|series)\b', text, re.IGNORECASE):
            result['unresolved_rows'] += 1
        identity = json.dumps([text, sorted(row_links)], ensure_ascii=True)
        result['record_ids'].append(hashlib.sha256(identity.encode()).hexdigest())
        links.update(row_links)
    result['links'] = sorted(links)
    # Identical visible rows can represent separate purchases. Only a complete
    # set of server transaction IDs can identify the same transactions.
    if isinstance(transactions, list) and len(transactions) == len(parser.rows) and transactions:
        ids = [row.get('id') if isinstance(row, dict) else None for row in transactions]
        if all(type(key) is int and key > 0 for key in ids) and len(set(ids)) == len(ids):
            result['transaction_fingerprint'] = hashlib.sha256(json.dumps(sorted(ids)).encode()).hexdigest()
            # Rows may move across page boundaries. Keep the actual IDs inside this parser.
            result['transaction_keys'] = [hashlib.sha256(str(key).encode()).hexdigest() for key in ids]
            if not result['unresolved_rows'] and _before_round(transactions, round_started_at):
                result['predates_round'] = True
    return result
