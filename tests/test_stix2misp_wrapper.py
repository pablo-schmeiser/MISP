"""Contract of app/files/scripts/stix2/stix2misp.py as MISP's PHP side calls it.

Event::convertStixToMisp() runs the wrapper as a subprocess, JSON-decodes the
last stdout line and shows its ``error`` value to whoever started the import.
That value therefore has to say what went wrong in operator terms, not name a
Python exception class.

Runs against whatever misp-stix the interpreter running the tests can import,
exactly as the real call does.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1]
          / 'app' / 'files' / 'scripts' / 'stix2' / 'stix2misp.py')
NIL_UUID = '00000000-0000-0000-0000-000000000000'


def run_import(path, *options):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), '-i', str(path),
         '--distribution', '0', '--org-uuid', NIL_UUID, *options],
        capture_output=True, text=True, timeout=300,
    )
    last_line = result.stdout.strip().splitlines()[-1]
    return result.returncode, json.loads(last_line)


class Stix2ImportWrapperContract(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def assert_error(self, path, expected_prefix):
        returncode, payload = run_import(path)
        self.assertEqual(returncode, 1)
        self.assertIn('error', payload)
        self.assertTrue(
            payload['error'].startswith(expected_prefix),
            f'{payload["error"]!r} does not start with {expected_prefix!r}',
        )

    def test_malformed_json_is_reported_as_unparseable(self):
        path = self.dir / 'malformed.json'
        path.write_text('{not json')
        self.assert_error(path, 'The STIX 2 document is not valid JSON: ')

    def test_document_without_stix_content_is_reported_as_unloadable(self):
        path = self.dir / 'empty.json'
        path.write_text('{}')
        self.assert_error(path, 'The STIX 2 document could not be loaded: ')

    def test_oversized_input_is_reported_as_too_large(self):
        # A sparse file: the size check reads stat(), not the content.
        path = self.dir / 'huge.json'
        with open(path, 'wb') as f:
            f.truncate(101 * 1024 * 1024)
        self.assert_error(path, 'The STIX 2 document is too large to import: ')

    def assert_stix_version(self, bundle, expected):
        path = self.dir / 'bundle.json'
        path.write_text(json.dumps(bundle))
        returncode, payload = run_import(path)
        self.assertEqual(returncode, 0, payload)
        self.assertEqual(payload.get('stix_version'), expected)

    def test_stix20_bundle_is_reported_as_stix20(self):
        self.assert_stix_version(
            {
                'type': 'bundle',
                'id': 'bundle--5b2ea4b4-8d8a-4a1d-8b4e-0c1b0d5a6f01',
                'spec_version': '2.0',
                'objects': [{
                    'type': 'indicator',
                    'id': 'indicator--5b2ea4b4-8d8a-4a1d-8b4e-0c1b0d5a6f02',
                    'created': '2026-01-01T00:00:00.000Z',
                    'modified': '2026-01-01T00:00:00.000Z',
                    'labels': ['malicious-activity'],
                    'pattern': "[ipv4-addr:value = '198.51.100.1']",
                    'valid_from': '2026-01-01T00:00:00Z'
                }]
            },
            '2.0'
        )

    def test_stix21_bundle_is_reported_as_stix21(self):
        self.assert_stix_version(
            {
                'type': 'bundle',
                'id': 'bundle--5b2ea4b4-8d8a-4a1d-8b4e-0c1b0d5a6f03',
                'objects': [{
                    'type': 'indicator',
                    'spec_version': '2.1',
                    'id': 'indicator--5b2ea4b4-8d8a-4a1d-8b4e-0c1b0d5a6f04',
                    'created': '2026-01-01T00:00:00.000Z',
                    'modified': '2026-01-01T00:00:00.000Z',
                    'pattern': "[ipv4-addr:value = '198.51.100.1']",
                    'pattern_type': 'stix',
                    'valid_from': '2026-01-01T00:00:00Z'
                }]
            },
            '2.1'
        )

    def test_separate_events_keep_each_report_and_its_metadata(self):
        def stix(object_type, number, **fields):
            return {
                'type': object_type, 'spec_version': '2.1',
                'id': (
                    f'{object_type}--'
                    f'5b2ea4b4-8d8a-4a1d-8b4e-0000000000{number}'
                ),
                'created': '2026-01-01T00:00:00.000Z',
                'modified': '2026-01-02T00:00:00.000Z', **fields
            }

        def indicator(number, **fields):
            return stix(
                'indicator', number, pattern_type='stix',
                pattern=f"[ipv4-addr:value = '198.51.100.{number}']",
                valid_from='2026-01-01T00:00:00Z', **fields
            )

        author = stix(
            'identity', 10, name='Author', identity_class='organization'
        )
        shared = indicator(20, indicator_types=['benign'], revoked=True)
        listed, unlisted = indicator(21), indicator(22)
        malware = stix('malware', 30, name='Unlisted malware', is_family=True)
        actor = stix('threat-actor', 31, name='Actor')
        reports = [
            stix(
                'report', number, name=f'Report {number}',
                created_by_ref=author['id'], report_types=['malware'],
                published='2025-12-31T00:00:00Z', object_refs=[
                    stix_object['id'] for stix_object in objects
                ],
                external_references=[
                    {'source_name': 'blog', 'url': 'https://example.org/'}
                ]
            )
            for number, objects in (
                (40, [shared, actor]), (41, [shared, listed])
            )
        ]
        objects = [
            author, shared, listed, unlisted, malware, actor, *reports,
            stix(
                'relationship', 50, relationship_type='indicates',
                source_ref=listed['id'], target_ref=malware['id']
            ),
            stix(
                'relationship', 51, relationship_type='uses',
                source_ref=actor['id'], target_ref=malware['id']
            ),
            stix(
                'note', 52, content='About two Reports',
                object_refs=[listed['id'], unlisted['id']]
            )
        ]
        path = self.dir / 'bundle.json'
        path.write_text(json.dumps({
            'type': 'bundle', 'objects': objects,
            'id': 'bundle--5b2ea4b4-8d8a-4a1d-8b4e-000000000099'
        }))
        returncode, payload = run_import(path, '--separate-events')
        self.assertEqual(returncode, 0, payload)
        first, second, rest = json.loads(
            Path(f'{path}.out').read_text()
        )

        def addresses(event):
            return [
                attribute['value'][-2:] for attribute in event['Attribute']
                if attribute['type'].startswith('ip')
            ]

        self.assertEqual(addresses(first), ['20'])
        self.assertEqual(addresses(second), ['20', '21'])
        self.assertEqual(addresses(rest), ['22'])
        self.assertEqual(
            [event['uuid'][-2:] for event in (first, second, rest)],
            ['40', '41', '99']
        )
        self.assertEqual(first['info'], 'Report 40')
        self.assertEqual(first['date'], '2025-12-31')
        self.assertEqual(first['Orgc'], {
            'name': 'Author', 'uuid': author['id'].split('--')[1]
        })
        self.assertNotIn('Orgc', rest)
        self.assertIn(
            {'name': 'stix:report-type="malware"'}, first['Tag']
        )
        self.assertIn(
            'https://example.org/',
            [attribute['value'] for attribute in first['Attribute']]
        )
        # Only an indicator brings along what no Report lists
        self.assertNotIn('Unlisted malware', json.dumps(first))
        self.assertIn('Unlisted malware', json.dumps(second))
        self.assertIn('About two Reports', json.dumps(second))
        self.assertIn('About two Reports', json.dumps(rest))
        revoked = next(
            attribute for attribute in first['Attribute']
            if attribute['uuid'].endswith('20')
        )
        self.assertFalse(revoked['to_ids'])
        self.assertIn(
            {'name': 'stix:indicator-type="benign"'}, revoked['Tag']
        )

    def test_separate_events_keep_patterns_values_would_misstate(self):
        mapped = "[file:name = 'a.exe' AND file:hashes.MD5 = '%s']" % ('0' * 32)
        verbatim = [
            r"[file:name = 'not\_valid']",
            "[url:value LIKE '%/probe-%']",
            "[(file:name = 'a' AND file:parent_directory_ref.path = '/tmp')"
            " OR directory:path = '/tmp/a']",
        ]
        path = self.dir / 'bundle.json'
        path.write_text(json.dumps({
            'type': 'bundle',
            'id': 'bundle--5b2ea4b4-8d8a-4a1d-8b4e-000000000098',
            'objects': [{
                'type': 'indicator', 'spec_version': '2.1',
                'id': f'indicator--5b2ea4b4-8d8a-4a1d-8b4e-00000000006{n}',
                'created': '2026-01-01T00:00:00.000Z',
                'modified': '2026-01-01T00:00:00.000Z',
                'pattern': pattern, 'pattern_type': 'stix',
                'valid_from': '2026-01-01T00:00:00Z'
            } for n, pattern in enumerate([mapped, *verbatim])]
        }))
        returncode, payload = run_import(path, '--separate-events')
        self.assertEqual(returncode, 0, payload)
        event, = json.loads(Path(f'{path}.out').read_text())
        self.assertFalse(event.get('Attribute'))
        self.assertEqual(
            {
                misp_object['uuid'][-1]: misp_object['name']
                for misp_object in event['Object']
            },
            {'0': 'file', **dict.fromkeys('123', 'stix2-pattern')}
        )
        self.assertEqual(
            [
                attribute['value'] for misp_object in event['Object']
                for attribute in misp_object['Attribute']
                if attribute['type'] == 'stix2-pattern'
            ],
            verbatim
        )

    def test_separate_events_refuse_malformed_documents(self):
        for document in ('[]', '{}', '{"objects": [{"type": "report"}]}'):
            path = self.dir / 'malformed.json'
            path.write_text(document)
            returncode, payload = run_import(path, '--separate-events')
            self.assertEqual(returncode, 1)
            self.assertIn('could not be loaded', payload['error'])


if __name__ == '__main__':
    unittest.main()
