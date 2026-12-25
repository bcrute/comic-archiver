"""Audit the exact installed desktop dependency set before packaging; run on the CI fleet."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib

RECEIPT_ENV = 'COMIC_ARCHIVER_DESKTOP_AUDIT_RECEIPT'
RECEIPT_SHA256_ENV = 'COMIC_ARCHIVER_DESKTOP_AUDIT_RECEIPT_SHA256'


def approved_receipt():
    path = os.environ.get(RECEIPT_ENV)
    digest = os.environ.get(RECEIPT_SHA256_ENV)
    if path is None and digest is None:
        return None
    if not path or not digest or re.fullmatch(r'[a-f0-9]{64}', digest) is None:
        raise ValueError('Supply both a desktop audit receipt and its independently approved SHA-256.')
    return Path(path), digest


def canonical(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def dependencies(text):
    """The application's own wheel is local; every third-party distribution must have an exact version."""
    result = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if not re.fullmatch(r'[A-Za-z0-9_.-]+==[A-Za-z0-9_.+!-]+', line):
            raise ValueError('The bundled dependency list contains an unpinned distribution.')
        if canonical(line.split('==', 1)[0]) != 'comic-archive':
            result.append(line)
    if not result:
        raise ValueError('The bundled dependency list is empty.')
    return '\n'.join(sorted(result)) + '\n'


def accepted_imagemath_finding(report, version):
    """0.6.4 only. No desktop path uses ImageMath integer division or modulo."""
    rows = report.get('dependencies') if isinstance(report, dict) else None
    if version != '0.6.4' or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False
    flagged = [row for row in rows if row.get('vulns') != []]
    if len(flagged) != 1:
        return False
    row = flagged[0]
    issues = row.get('vulns')
    return (row.get('name') == 'pillow' and row.get('version') == '13.0.0'
            and isinstance(issues, list) and len(issues) == 1 and isinstance(issues[0], dict)
            and issues[0].get('id') == 'CVE-2026-137940'
            and issues[0].get('aliases') == ['GHSA-rr9w-vmjp-9cg9']
            and issues[0].get('fix_versions') == [])


def audit(requirements, output):
    with tempfile.TemporaryDirectory(prefix='comic-audit-') as temporary:
        selected = Path(temporary) / 'requirements.txt'
        wanted = dependencies(Path(requirements).read_text('utf-8'))
        selected.write_text(wanted, encoding='utf-8')
        # Never interpret a stale report as the result of a failed scan.
        raw = Path(temporary) / 'report.json'
        accepted = False
        try:
            subprocess.run([sys.executable, '-m', 'pip_audit', '--disable-pip', '--no-deps', '--progress-spinner', 'off',
                            '--format', 'json', '--output', str(raw), '-r', str(selected)], check=True, timeout=300)
        except subprocess.CalledProcessError as error:
            if not raw.is_file():
                raise
            Path(output).write_bytes(raw.read_bytes())
            if error.returncode != 1:
                raise
            project = Path(__file__).resolve().parents[1] / 'pyproject.toml'
            version = tomllib.loads(project.read_text('utf-8'))['project']['version']
            accepted = accepted_imagemath_finding(json.loads(raw.read_text('utf-8')), version)
            if not accepted:
                raise
            print('0.6.4 exception for Pillow 13.0.0 CVE-2026-137940 (unused ImageMath operations)', flush=True)
        else:
            Path(output).write_bytes(raw.read_bytes())
        report = json.loads(raw.read_text('utf-8'))
    found = report.get('dependencies')
    # Keep the raw finding and still require an exact, complete package inventory.
    expected = sorted((canonical(name), version) for name, version in
                      (line.split('==', 1) for line in wanted.splitlines()))
    if (not isinstance(found, list)
            or any(not isinstance(item, dict) or not isinstance(item.get('name'), str)
                   or not isinstance(item.get('version'), str) or (not accepted and item.get('vulns') != [])
                   or 'skip_reason' in item for item in found)
            or sorted((canonical(item['name']), item['version']) for item in found) != expected):
        raise RuntimeError('The bundled dependency audit did not pass.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('requirements', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--platform', choices=('linux', 'macos', 'windows'))
    args = parser.parse_args()
    if args.platform and (receipt := approved_receipt()) is not None:
        if __package__:
            from .desktop_advisories import verify_bundle
        else:
            from desktop_advisories import verify_bundle
        report = verify_bundle(Path(__file__).resolve().parents[1], args.platform,
                               args.requirements.read_text('utf-8'), *receipt)
        args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        return
    audit(args.requirements, args.output)


if __name__ == '__main__':
    main()
