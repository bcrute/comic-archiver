"""Observed response shapes through real adapters; transport never contacts a provider."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from comic_archive.adapters.tapas_http import TapasHTTPAdapter
from comic_archive.adapters.pagination import EpisodeCountMismatch
from comic_archive.transport import Transport
from test_transport_session import Response

FIXTURES = Path(__file__).parent / 'fixtures/provider-replay-v1'


def payload(name):
    return json.loads((FIXTURES / name).read_text())


def observations():
    return payload('metadata-observations.json')['cases']


class RecordedHTTP:
    def __init__(self, responses):
        self.responses, self.calls = responses, []

    def stream(self, method, url, headers):
        if method != 'GET' or url not in self.responses:
            raise AssertionError('Unexpected replay request')
        self.calls.append(url)
        return Response(data=json.dumps(self.responses[url]).encode())

    def close(self):
        pass


@patch('comic_archive.transport.Transport._wait', lambda self, seconds: self._check_budget())
class ProviderReplayTests(unittest.TestCase):
    def test_observed_tapas_envelope_preserves_sparse_order_access_and_total(self):
        address = 'https://tapas.io/series/42/episodes?page=1&max_limit=20'
        client = RecordedHTTP({address: payload('tapas-episode-list.json')})
        transport = Transport(client=client)
        self.addCleanup(transport.close)
        reader = TapasHTTPAdapter(transport=transport)
        rows = reader.enumerate_episodes(42)
        expected = observations()['tapas-episode-list.json']
        self.assertEqual(len(rows), expected['episode_count'])
        self.assertEqual([row['scene'] for row in rows], expected['scenes'])
        self.assertEqual(dict(Counter(row['access_state'] for row in reader._episode_summaries(rows))),
                         expected['access_counts'])
        self.assertEqual(client.calls, [address])

    def test_changed_tapas_total_is_a_mismatch_not_a_complete_list(self):
        body = payload('tapas-episode-list.json')
        body['data']['pagination']['total'] += 1  # Constructed fault, not a captured response.
        client = RecordedHTTP({'https://tapas.io/series/42/episodes?page=1&max_limit=20': body})
        transport = Transport(client=client)
        self.addCleanup(transport.close)
        with self.assertRaises(EpisodeCountMismatch):
            TapasHTTPAdapter(transport=transport).enumerate_episodes(42)

    def test_observed_fixture_checksums_match_the_provenance(self):
        for name, metadata in observations().items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest(),
                                 metadata['sanitized_sha256'])
