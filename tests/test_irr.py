import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location('irr', Path(__file__).resolve().parents[1] / 'scripts/irr.py')
irr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(irr)


def members_by_set(mapping):
    def stub(cfg, set_name):
        return mapping[set_name]
    return stub


class GenerationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = irr.load_config(Path(__file__).resolve().parents[1] / 'config/irr.json')

    def test_generate_merges_recursive_customers_with_own(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)

            def bgpq(cfg, flags, objects):
                self.assertEqual(objects, ['AS112', 'AS62748', 'AS64500', 'AS150289'])
                self.assertNotIn('-A', flags)
                return [{'prefix': '192.0.2.0/24', 'exact': True}] if '-4' in flags else []

            stub = members_by_set({
                self.cfg['customer_set']: ['AS112', 'AS-CHILD'],
                'AS-CHILD': ['AS150289', 'AS-DEEPER'],
                'AS-DEEPER': ['AS64500'],
                self.cfg['self_set']: ['AS62748', self.cfg['target_set']],
            })
            with patch.object(irr, 'direct_members', side_effect=stub) as query, patch.object(irr, 'bgpq', side_effect=bgpq):
                state = irr.generate(self.cfg, output)
            self.assertEqual(state['customers'], {112, 64500, 150289})
            self.assertEqual(state['own'], {62748})
            self.assertEqual([call.args[1] for call in query.call_args_list],
                             [self.cfg['customer_set'], 'AS-CHILD', 'AS-DEEPER', self.cfg['self_set']])

            conf = (output / 'irr.conf').read_text()
            self.assertIn('define ALL_ASNS = [\n  112,\n  62748,\n  64500,\n  150289\n];', conf)
            self.assertIn('define ALL_PREFIXES_V6 = [];', conf)

            report = (output / 'result.txt').read_text()
            self.assertIn('ASNs: 4 (+0)', report)
            self.assertIn('IPv4 Prefixes: 1 (+0)', report)
            self.assertIn('IPv6 Prefixes: 0 (+0)', report)
            self.assertEqual(sorted(p.name for p in output.iterdir()), ['irr.conf', 'result.txt'])

    def test_customer_sets_expand_recursively_and_parse_each_once(self):
        stub = members_by_set({
            self.cfg['customer_set']: ['AS112', 'AS-CHILD', 'AS-CHILD', 'AS150289:AS-CUST'],
            'AS-CHILD': ['AS112', 'AS150289', 'AS-GRANDCHILD', self.cfg['customer_set']],
            'AS-GRANDCHILD': ['AS64500'],
            'AS150289:AS-CUST': ['AS150289', 'AS-CHILD'],
        })
        with patch.object(irr, 'direct_members', side_effect=stub) as query:
            asns = irr.customer_asns(self.cfg)
        self.assertEqual(asns, {112, 64500, 150289})
        self.assertEqual([call.args[1] for call in query.call_args_list],
                         [self.cfg['customer_set'], 'AS-CHILD', 'AS150289:AS-CUST', 'AS-GRANDCHILD'])

    def test_result_report_delta_and_round_trip(self):
        previous = {'asns': 320, 'v4': 1500, 'v6': 9231}
        report = irr.result_report('2026-11-06T23:55:11Z', [1] * 324, [1] * 1421, [1] * 9000, previous)
        self.assertEqual(report.splitlines(), [
            'Generated at 2026-11-06T23:55:11Z', '',
            'ASNs: 324 (+4)',
            'IPv4 Prefixes: 1421 (-79)',
            'IPv6 Prefixes: 9000 (-231)',
        ])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'result.txt'
            path.write_text(report)
            self.assertEqual(irr.previous_counts(path), {'asns': 324, 'v4': 1421, 'v6': 9000})
            self.assertIsNone(irr.previous_counts(Path(directory) / 'missing.txt'))
            path.write_text('garbage')
            self.assertIsNone(irr.previous_counts(path))

    def test_irr_conf_layout(self):
        conf = irr.irr_conf([112, 62748], [], [], '2026-11-06T23:25:49Z')
        self.assertEqual(conf.splitlines()[:2], ['# Generated at 2026-11-06T23:25:49Z', ''])
        self.assertIn('define ALL_ASNS = [\n  112,\n  62748\n];', conf)
        self.assertTrue(conf.index('ALL_ASNS') < conf.index('ALL_PREFIXES_V4') < conf.index('ALL_PREFIXES_V6'))

    def test_empty_result_is_not_published(self):
        with tempfile.TemporaryDirectory() as directory:
            stub = members_by_set({self.cfg['customer_set']: [], self.cfg['full_set']: ['AS62748']})
            with patch.object(irr, 'direct_members', side_effect=stub):
                with self.assertRaises(RuntimeError):
                    irr.generate(self.cfg, Path(directory))

    def test_irrd_byte_framing(self):
        data = b'AS-CHILD AS112\n'
        stream = io.BytesIO(b'A' + str(len(data)).encode() + b'\n' + data + b'C\n')
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.makefile.return_value = stream
        with patch.object(irr.socket, 'create_connection', return_value=connection):
            self.assertEqual(irr.direct_members(self.cfg, 'AS-CATHRIX-CUST'), ['AS-CHILD', 'AS112'])
        connection.sendall.assert_called_once_with(b'!!\n!iAS-CATHRIX-CUST\n')

    def test_existing_but_empty_set_has_no_members(self):
        data = b'as-set:         AS-MEEBO\ndescr:          Google\nsource:         RADB\n'
        stream = io.BytesIO(b'D\nA' + str(len(data)).encode() + b'\n' + data + b'C\n')
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.makefile.return_value = stream
        with patch.object(irr.socket, 'create_connection', return_value=connection):
            self.assertEqual(irr.direct_members(self.cfg, 'AS-MEEBO'), [])
        self.assertEqual([call.args[0] for call in connection.sendall.call_args_list],
                         [b'!!\n!iAS-MEEBO\n', b'!mas-set,AS-MEEBO\n'])

    def test_missing_set_raises(self):
        stream = io.BytesIO(b'D\nD\n')
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.makefile.return_value = stream
        with patch.object(irr.socket, 'create_connection', return_value=connection):
            with self.assertRaises(RuntimeError):
                irr.direct_members(self.cfg, 'AS-NOT-A-REAL-SET')

    def test_upload_replaces_members_and_preserves_metadata(self):
        current = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<asSet xmlns="http://www.arin.net/regrws/core/v1">'
                   '<description><line number="0">Cathrix Network Inc.</line></description>'
                   '<orgHandle>CN-578</orgHandle>'
                   '<pocLinks><pocLinkRef description="Tech" function="T" handle="CNOC24-ARIN"/>'
                   '<pocLinkRef description="Admin" function="AD" handle="CNOC24-ARIN"/></pocLinks>'
                   '<source>ARIN</source><name>AS-CATHRIX</name></asSet>')
        with patch.dict(irr.os.environ, {'ARIN_API_KEY': 'test'}), \
                patch.object(irr, 'arin_request', side_effect=[current, 'ok']) as api:
            irr.upload(self.cfg, self.cfg['full_set'], {112, 62748})
        method, path, key, payload = api.call_args.args
        self.assertEqual((method, path), ('PUT', 'as-set/AS-CATHRIX'))
        self.assertIn(b'Cathrix Network Inc.', payload)
        self.assertIn(b'CNOC24-ARIN', payload)
        self.assertIn(b'<member name="AS112"', payload)
        self.assertIn(b'<member name="AS62748"', payload)

    def _run_sync(self, publish):
        def bgpq(cfg, flags, objects):
            if '-t' in flags:
                return []
            return [{'prefix': '192.0.2.0/24', 'exact': True}] if '-4' in flags else []

        stub = members_by_set({
            self.cfg['customer_set']: ['AS-CHILD'],
            'AS-CHILD': ['AS112', 'AS-DEEPER'],
            'AS-DEEPER': ['AS64500'],
            self.cfg['self_set']: ['AS62748'],
        })
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(irr, 'direct_members', side_effect=stub), \
                patch.object(irr, 'bgpq', side_effect=bgpq), \
                patch.object(irr, 'upload') as up:
            irr.sync(self.cfg, Path(directory), publish=publish)
        return up

    def test_sync_publishes_full_and_flattened_customer_sets(self):
        up = self._run_sync(publish=True)
        self.assertEqual(up.call_count, 2)
        full, target = up.call_args_list
        self.assertEqual(full.args[1], self.cfg['full_set'])
        self.assertEqual(full.args[2], [112, 62748, 64500])
        self.assertEqual(full.kwargs.get('forbidden', ()), ())
        self.assertEqual(target.args[1], self.cfg['target_set'])
        self.assertEqual(target.args[2], {112, 64500})
        self.assertEqual(target.args[3], {62748})

    def test_sync_without_publish_skips_arin(self):
        self._run_sync(publish=False).assert_not_called()

    def test_get_omits_content_type_and_parses_errors(self):
        seen = {}

        def fake_urlopen(request, timeout=None):
            seen['headers'] = {k.lower(): v for k, v in request.header_items()}
            raise urllib.error.HTTPError(
                request.full_url, 406, 'Not Acceptable', {},
                io.BytesIO(b'code:  E_AUTHENTICATION\nmessage:  The API key was invalid.\n'))

        with patch.object(irr.urllib.request, 'urlopen', side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError) as caught:
                irr.arin_request('GET', 'as-set/AS-CR', 'secret-key')
        self.assertNotIn('content-type', seen['headers'])
        self.assertEqual(seen['headers']['authorization'], 'ApiKey secret-key')
        text = str(caught.exception)
        self.assertIn('E_AUTHENTICATION', text)
        self.assertNotIn('secret-key', text)

    def test_own_asn_is_never_published_to_target_set(self):
        with patch.dict(irr.os.environ, {'ARIN_API_KEY': 'test'}), \
                patch.object(irr, 'arin_request') as api:
            with self.assertRaises(ValueError) as caught:
                irr.upload(self.cfg, self.cfg['target_set'], {112, 62748}, {62748})
            api.assert_not_called()
        self.assertIn('AS62748', str(caught.exception))

    def test_missing_object_is_not_created(self):
        with patch.dict(irr.os.environ, {'ARIN_API_KEY': 'test'}), \
                patch.object(irr, 'arin_request', side_effect=[None]) as api:
            with self.assertRaises(RuntimeError):
                irr.upload(self.cfg, self.cfg['target_set'], {112})
        self.assertEqual(api.call_count, 1)

    def test_arin_uses_xml_media_type(self):
        seen = {}

        def fake_urlopen(request, timeout=None):
            seen['headers'] = {k.lower(): v for k, v in request.header_items()}
            raise urllib.error.HTTPError(request.full_url, 500, 'err', {}, io.BytesIO(b''))

        with patch.object(irr.urllib.request, 'urlopen', side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError):
                irr.arin_request('GET', 'as-set/AS-CR', 'k')
        self.assertEqual(seen['headers']['accept'], 'application/xml')
        self.assertNotIn('content-type', seen['headers'])

    def test_poc_functions_map_to_correct_labels(self):
        payload = irr.as_set_xml('AS-CR', 'CN-578', ['x'],
                                 [('T', 'A-ARIN'), ('R', 'B-ARIN'), ('AD', 'C-ARIN')], [], [112])
        for expected in (b'description="Tech" function="T"',
                         b'description="Routing" function="R"',
                         b'description="Admin" function="AD"'):
            self.assertIn(expected, payload)

    def test_payload_is_ascii_only(self):
        self.assertIn(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                      irr.as_set_xml('AS-CR', 'CN-578', ['x'], [], [], [112]))
        with self.assertRaises(UnicodeEncodeError):
            irr.as_set_xml('AS-CR', 'CN-578', ['\u6d4b\u8bd5'], [], [], [112])

    def test_parse_as_set_rejects_wrong_object(self):
        xml = ('<asSet xmlns="http://www.arin.net/regrws/core/v1"><name>AS-OTHER</name></asSet>')
        with self.assertRaises(ValueError):
            irr.parse_as_set(xml, 'AS-CR')


if __name__ == '__main__':
    unittest.main()
