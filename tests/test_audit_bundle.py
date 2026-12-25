import json
import copy
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.audit_bundle import accepted_imagemath_finding, audit, dependencies


class BundleAuditTests(unittest.TestCase):
    def test_every_shipped_third_party_distribution_is_pinned_and_the_local_project_is_excluded(self):
        self.assertEqual(dependencies('comic-archive==0.1.5\nPySide6==6.11.2\nhttpx==0.28.1\n'),
                         'PySide6==6.11.2\nhttpx==0.28.1\n')
        for text in ('', 'comic-archive==0.1.5', 'httpx>=0.27', '-e /private/project', 'package @ https://example.test/a.whl'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                dependencies(text)

    def test_a_vulnerability_failed_scanner_or_empty_report_stops_packaging(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); requirements = root / 'frozen.txt'; report = root / 'audit.json'
            requirements.write_text('comic-archive==0.1.5\nhttpx==0.28.1\n')
            for vulnerable in (False, True, None):
                def scanner(args, **kwargs):
                    selected = Path(args[-1]).read_text()
                    self.assertEqual(selected, 'httpx==0.28.1\n')
                    self.assertTrue(kwargs['check'])
                    value = {'dependencies': [] if vulnerable is None else [
                        {'name':'httpx', 'version':'0.28.1', 'vulns':[{'id':'synthetic'}] if vulnerable else []}]}
                    Path(args[args.index('--output') + 1]).write_text(json.dumps(value))
                with patch('scripts.audit_bundle.subprocess.run', side_effect=scanner):
                    if vulnerable is False:
                        audit(requirements, report)
                    else:
                        with self.assertRaises(RuntimeError):
                            audit(requirements, report)
            # A distribution the scanner skipped, left out or added was not audited as listed.
            requirements.write_text('comic-archive==0.1.5\nhttpx==0.28.1\nTyping_Extensions==4.15.0\n')
            clean = [{'name':'httpx', 'version':'0.28.1', 'vulns':[]}, {'name':'typing-extensions', 'version':'4.15.0', 'vulns':[]}]
            for found, passes in ((clean, True), (clean[:1], False), (clean + [{'name':'other', 'version':'1', 'vulns':[]}], False),
                                  ([clean[0], {**clean[1], 'skip_reason':'not on the index'}], False),
                                  ([clean[0], {**clean[1], 'version':'4.15.1'}], False),
                                  ([clean[0], {'name':'typing-extensions', 'vulns':[]}], False),
                                  ([clean[0], {'name':'typing-extensions', 'version':'4.15.0'}], False),
                                  ([clean[0], 'typing-extensions'], False), ({'httpx':clean[0]}, False)):
                with self.subTest(found=found), patch('scripts.audit_bundle.subprocess.run',
                        side_effect=lambda args, found=found, **kwargs: Path(args[args.index('--output') + 1]).write_text(json.dumps({'dependencies':found}))):
                    if passes:
                        audit(requirements, report)
                    else:
                        with self.assertRaises(RuntimeError):
                            audit(requirements, report)
            with patch('scripts.audit_bundle.subprocess.run', side_effect=subprocess.CalledProcessError(1, ['audit'])):
                with self.assertRaises(subprocess.CalledProcessError):
                    audit(requirements, report)

    def test_only_release_specific_unused_imagemath_finding_is_accepted(self):
        issue = {'id': 'CVE-2026-137940', 'aliases': ['GHSA-rr9w-vmjp-9cg9'], 'fix_versions': []}
        row = {'name': 'pillow', 'version': '13.0.0', 'vulns': [issue]}
        report = {'dependencies': [row]}
        self.assertTrue(accepted_imagemath_finding(report, '0.6.4'))
        self.assertFalse(accepted_imagemath_finding(report, '0.6.5'))
        for key, value in [('name', 'other'), ('version', '12.0.0'), ('vulns', [issue, issue]),
                           ('id', 'other'), ('aliases', []), ('fix_versions', ['13.0.1'])]:
            changed = copy.deepcopy(row)
            (changed if key in row else changed['vulns'][0])[key] = value
            self.assertFalse(accepted_imagemath_finding({'dependencies': [changed]}, '0.6.4'))
        self.assertFalse(accepted_imagemath_finding({'dependencies': [row, row]}, '0.6.4'))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            frozen, output = root / 'requirements.txt', root / 'audit.json'
            frozen.write_text('Pillow==13.0.0\n')

            def scanner(args, **kwargs):
                Path(args[args.index('--output') + 1]).write_text(json.dumps(report))
                raise subprocess.CalledProcessError(1, args)

            with patch('scripts.audit_bundle.subprocess.run', side_effect=scanner), \
                    patch('scripts.audit_bundle.tomllib.loads', return_value={'project': {'version': '0.6.4'}}):
                audit(frozen, output)
                self.assertEqual(json.loads(output.read_text()), report)
                frozen.write_text('Pillow==13.0.0\nhttpx==0.28.1\n')
                with self.assertRaises(RuntimeError):
                    audit(frozen, output)
