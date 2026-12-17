import io
import subprocess
import unittest
from unittest.mock import Mock, patch

from comic_archive.cloud import Transfer
from comic_archive.cloud_errors import CloudTransferError, MESSAGES, safe_code, transfer_failure
from comic_archive.models import ArchiveError
from comic_archive.network import NetworkPolicyHold


class CloudErrorTests(unittest.TestCase):
    def test_known_provider_reasons_are_fixed_hints_without_private_diagnostics(self):
        for reason, code in (
            ('storageQuotaExceeded', 'cloud_space'),
            ('insufficient_space', 'cloud_space'),
            ('storage_cap_exceeded', 'cloud_cap'),
            ('transaction_cap_exceeded', 'cloud_cap'),
            ('cap_exceeded', 'cloud_cap'),
            ('expired_auth_token', 'cloud_login_required'),
            ('bad_auth_token', 'cloud_login_required'),
            ('too_many_write_operations', 'cloud_rate_limited'),
            ('too_many_requests', 'cloud_rate_limited'),
            ('invalid_access_token', 'cloud_login_required'),
            ('expired_access_token', 'cloud_login_required'),
            ('missing_scope', 'cloud_permission'),
            ('no_write_permission', 'cloud_permission'),
            ('userRateLimitExceeded', 'cloud_rate_limited'),
            ('rateLimitExceeded', 'cloud_rate_limited'),
            ('authError', 'cloud_login_required'),
            ('invalid_grant', 'cloud_login_required'),
            ('invalid_token', 'cloud_login_required'),
            ('Invalid access token (Code=401, Status=401)', 'cloud_login_required'),
            ('Incorrect login credentials', 'cloud_login_required'),
            ('insufficientFilePermissions', 'cloud_permission'),
        ):
            with self.subTest(reason=reason):
                diagnostic = io.BytesIO(('PRIVATE_PATH PRIVATE_TOKEN '+reason).encode())
                error = transfer_failure(diagnostic, 7)
                self.assertEqual(safe_code(error), code)
                self.assertEqual(str(error), MESSAGES[code])
                self.assertNotIn('PRIVATE', str(error))
        # An ambiguous "quota" message does not distinguish storage from API limits.
        self.assertEqual(safe_code(transfer_failure(io.BytesIO(b'quota exceeded PRIVATE'), 7)), 'cloud_unknown')

    def test_the_error_rclone_stopped_on_decides_over_errors_it_retried(self):
        expired = b'ERROR : PRIVATE_PATH: expired_auth_token (401 PRIVATE)\n'
        # B2 sign-ins expire and rclone signs in again: a later temporary failure is waited out, not a repair.
        self.assertEqual(safe_code(transfer_failure(io.BytesIO(expired + b'Failed to copy: i/o timeout\n'), 5)),
                         'cloud_connection')
        # The same when rclone's own timeout ran out and it exited 1.
        self.assertEqual(safe_code(transfer_failure(io.BytesIO(expired + b'Failed to copy: i/o timeout\n'), 1)),
                         'cloud_connection')
        # A reason on the last line decides, whatever came before and whatever the exit code.
        for exit_code in (1, 5, 7):
            with self.subTest(exit_code=exit_code):
                capped = io.BytesIO(expired + b'Failed to copy: storage_cap_exceeded (403 PRIVATE)\n')
                self.assertEqual(safe_code(transfer_failure(capped, exit_code)), 'cloud_cap')
        # Earlier lines still give the reason when the last names none and rclone did not call it temporary.
        quota = b'ERROR : PRIVATE_PATH: storageQuotaExceeded\nFailed to copy: PRIVATE\n'
        self.assertEqual(safe_code(transfer_failure(io.BytesIO(quota), 7)), 'cloud_space')
        self.assertEqual(safe_code(transfer_failure(io.BytesIO(quota), 5)), 'cloud_connection')

    def test_network_failures_wait_and_retry_instead_of_holding_the_download(self):
        for reason in (
                'Failed to copy: Post "https://pod-000-1234-05.backblaze.com/b2api/v2/b2_upload_file": read tcp 10.0.0.2:52044->1.2.3.4:443: i/o timeout',
                'Failed to copy: context deadline exceeded',
                'Failed to copy: read tcp 10.0.0.2:52044->1.2.3.4:443: read: connection reset by peer',
                'Failed to copy: write tcp 10.0.0.2:52044->1.2.3.4:443: write: broken pipe',
                'Failed to copy: Post "https://pod-000-1234-05.backblaze.com/b2api/v2/b2_upload_file": unexpected EOF',
                'Failed to copy: net/http: TLS handshake timeout',
                'Failed to copy: net/http: timeout awaiting response headers',
                'Failed to copy: dial tcp 1.2.3.4:443: connect: network is unreachable',
                'Failed to copy: service_unavailable (503 c001_v0001234_t0042 is too busy)',
                'Failed to copy: request_timeout (408 PRIVATE)'):
            with self.subTest(reason=reason):
                error = transfer_failure(io.BytesIO(('PRIVATE_PATH\n' + reason + '\n').encode()), 1)
                self.assertEqual(safe_code(error), 'cloud_connection')
                self.assertNotIn('PRIVATE', str(error))
        retried = b'Attempt 1/2: low level retry 1/2: i/o timeout\n'
        # A failure the person must fix wins over an earlier retried timeout.
        self.assertEqual(safe_code(transfer_failure(io.BytesIO(retried + b'Failed to copy: storage_cap_exceeded'), 1)),
                         'cloud_cap')
        # Only the last line counts.
        unknown = retried + b'Failed to copy: bad_request (400 PRIVATE)\n'
        self.assertEqual(safe_code(transfer_failure(io.BytesIO(unknown), 1)), 'cloud_unknown')
        # A bad proxy, name server or config file stays held.
        for reason in (b'Failed to copy: proxyconnect tcp: dial tcp 127.0.0.1:8080: connect: connection refused',
                       b'Failed to copy: dial tcp: lookup api.backblazeb2.com: no such host',
                       b'Failed to load config file "PRIVATE/connection.conf": unexpected EOF'):
            self.assertEqual(safe_code(transfer_failure(io.BytesIO(reason), 1)), 'cloud_unknown')
        # Other exit codes keep their meaning.
        for exit_code, code in ((7, 'cloud_unknown'), (8, 'cloud_transfer_limit')):
            with self.subTest(exit_code=exit_code):
                stopped = io.BytesIO(b'Failed to copy: i/o timeout')
                self.assertEqual(safe_code(transfer_failure(stopped, exit_code)), code)

    def test_exit_codes_are_temporary_or_transfer_limits_without_claiming_cloud_quota(self):
        for exit_code, code in ((5,'cloud_connection'), (8,'cloud_transfer_limit'), (10,'cloud_transfer_limit'),
                                (1,'cloud_unknown'), (6,'cloud_unknown'), (7,'cloud_unknown'), (9,'cloud_unknown')):
            self.assertEqual(safe_code(transfer_failure(io.BytesIO(b'PRIVATE'), exit_code)),code)

    def test_diagnostics_are_bounded_and_foreign_error_attributes_are_not_trusted(self):
        class Bounded(io.BytesIO):
            def read(self, amount=-1):
                self.amount = amount
                return super().read(amount)
        diagnostic = Bounded(b'invalid_grant PRIVATE'+b'x'*65536)
        self.assertEqual(safe_code(transfer_failure(diagnostic, 1)),'cloud_unknown')
        self.assertEqual(diagnostic.amount,65536)
        error = ArchiveError('PRIVATE');error.cloud_code='cloud_space'
        self.assertEqual(safe_code(error),'cloud_unknown')
        for code in ('PRIVATE', [], None):
            self.assertEqual(safe_code(CloudTransferError(code)),'cloud_unknown')
        self.assertEqual(safe_code(NetworkPolicyHold('PRIVATE')),'cloud_network_held')

    def test_subprocess_diagnostics_timeout_and_failed_verification_use_typed_safe_errors(self):
        transfer=object.__new__(Transfer);transfer.binary='/fixture/rclone';transfer.config='/fixture/private-config'
        def failure(command, **options):
            options['stderr'].write(b'PRIVATE_PATH PRIVATE_TOKEN storageQuotaExceeded')
            return subprocess.CompletedProcess(command,7)
        with patch('comic_archive.cloud.subprocess.run',side_effect=failure):
            with self.assertRaises(CloudTransferError) as caught:transfer.run('copyto','PRIVATE','b2:PRIVATE')
            self.assertEqual(safe_code(caught.exception),'cloud_space')
            self.assertNotIn('PRIVATE',str(caught.exception))
        with patch('comic_archive.cloud.subprocess.run',side_effect=OSError('PRIVATE')):
            with self.assertRaises(CloudTransferError) as caught:transfer.run('listremotes')
            self.assertEqual(safe_code(caught.exception),'cloud_connection')
        transfer.provider='b2';transfer.target={'remote':'b2'};transfer.run=Mock(return_value=b'b'*64)
        with self.assertRaises(CloudTransferError) as caught:transfer.verify('own/episode.cbz','a'*64)
        self.assertEqual(safe_code(caught.exception),'cloud_verification')
