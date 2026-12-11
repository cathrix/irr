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

    def test_generate_merges_direct_asns_and_keeps_all_prefixes(self):
        stub = members_by_set({
            self.cfg['customer_set']: ['AS112', 'AS64500', 'AS-CHILD'],
            self.cfg['indirect_set']: ['AS64500', 'AS64501', 'AS-OTHER-CHILD'],
            self.cfg['self_set']: ['AS62748', 'AS112', 'AS-SELF-CHILD'],
        })
        routes = {
            112: ({b'198.51.100.0/24'}, set()),
            62748: (set(), set()),
            64500: (set(), set()),
            64501: ({f'192.0.2.{n}/32'.encode() for n in range(51)}, {b'2001:db8::/32'}),
        }

        def origin_routes(cfg, asns):
            self.assertEqual(asns, [112, 62748, 64500, 64501])
            return ((asn, *routes[asn]) for asn in asns)

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(irr, 'direct_members', side_effect=stub) as query, \
                patch.object(irr, 'origin_routes', side_effect=origin_routes):
            output = Path(directory)
            self.assertEqual(irr.generate(self.cfg, output), [112, 62748, 64500, 64501])
            conf = (output / 'irr.conf').read_text()
            result = json.loads((output / 'result.json').read_text())

        self.assertEqual([call.args[1] for call in query.call_args_list],
                         [self.cfg['customer_set'], self.cfg['indirect_set'], self.cfg['self_set']])
        self.assertIn('define ALL_ASNS = [\n  112,\n  62748,\n  64500,\n  64501\n];', conf)
        self.assertIn('192.0.2.50/32', conf)
        self.assertIn('2001:db8::/32', conf)
        self.assertEqual(result['counts'], {'asns': 4, 'v4': 52, 'v6': 1})
        self.assertEqual(result['deltas'], {'asns': 0, 'v4': 0, 'v6': 0})

    def test_origin_routes_keeps_responses_paired(self):
        def frame(data):
            return b'A' + str(len(data)).encode() + b'\n' + data + b'C\n'

        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.makefile.return_value = io.BytesIO(
            b'C\n' + frame(b'192.0.2.0/24 192.0.2.0/24\n') + b'D\n'
            + b'C\n' + frame(b'2001:db8::/32\n'))
        with patch.object(irr.socket, 'create_connection', return_value=connection):
            self.assertEqual(list(irr.origin_routes(self.cfg, [112, 64500])), [
                (112, {b'192.0.2.0/24'}, set()),
                (64500, set(), {b'2001:db8::/32'}),
            ])
        self.assertEqual([call.args[0] for call in connection.sendall.call_args_list],
                         [b'!!\n!sARIN,RIPE,APNIC,AFRINIC,LACNIC\n', b'!gAS112\n!6AS112\n!gAS64500\n!6AS64500\n'])

    def test_result_report_delta_and_round_trip(self):
        previous = {'asns': 320, 'v4': 1500, 'v6': 9231}
        counts = {'asns': 324, 'v4': 1421, 'v6': 9000}
        result = irr.result_data('2026-11-06T23:55:11Z', counts, previous)
        report = irr.result_report(result)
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
            stub = members_by_set({
                self.cfg['customer_set']: [], self.cfg['indirect_set']: [], self.cfg['self_set']: [],
            })
            with patch.object(irr, 'direct_members', side_effect=stub):
                with self.assertRaises(RuntimeError):
                    irr.generate(self.cfg, Path(directory))

    def test_irrd_byte_framing(self):
        data = b'AS-CHILD AS112\n'
        stream = io.BytesIO(b'C\nA' + str(len(data)).encode() + b'\n' + data + b'C\n')
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.makefile.return_value = stream
        with patch.object(irr.socket, 'create_connection', return_value=connection):
            self.assertEqual(irr.direct_members(self.cfg, 'AS-CATHRIX-CUST'), ['AS-CHILD', 'AS112'])
        self.assertEqual([call.args[0] for call in connection.sendall.call_args_list],
                         [b'!!\n!sARIN,RIPE,APNIC,AFRINIC,LACNIC\n', b'!iAS-CATHRIX-CUST\n'])

    def test_existing_but_empty_set_has_no_members(self):
        data = b'as-set:         AS-EMPTY\nsource:         ARIN\n'
        stream = io.BytesIO(b'C\nD\nA' + str(len(data)).encode() + b'\n' + data + b'C\n')
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.makefile.return_value = stream
        with patch.object(irr.socket, 'create_connection', return_value=connection):
            self.assertEqual(irr.direct_members(self.cfg, 'AS-EMPTY'), [])
        self.assertEqual([call.args[0] for call in connection.sendall.call_args_list],
                         [b'!!\n!sARIN,RIPE,APNIC,AFRINIC,LACNIC\n',
                          b'!iAS-EMPTY\n', b'!mas-set,AS-EMPTY\n'])

    def test_source_rejection_stops_lookup(self):
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.makefile.return_value = io.BytesIO(b'F Unknown source\n')
        with patch.object(irr.socket, 'create_connection', return_value=connection):
            with self.assertRaisesRegex(RuntimeError, 'did not accept the required sources'):
                irr.direct_members(self.cfg, self.cfg['customer_set'])
        connection.sendall.assert_called_once_with(b'!!\n!sARIN,RIPE,APNIC,AFRINIC,LACNIC\n')

    def test_missing_set_raises(self):
        stream = io.BytesIO(b'C\nD\nD\n')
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
        stub = members_by_set({
            self.cfg['customer_set']: ['AS112'],
            self.cfg['indirect_set']: ['AS62748'],
            self.cfg['self_set']: ['AS54320'],
        })
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(irr, 'direct_members', side_effect=stub), \
                patch.object(irr, 'origin_routes', return_value=[
                    (112, set(), set()), (54320, set(), set()), (62748, set(), set()),
                ]), \
                patch.object(irr, 'upload') as up:
            irr.sync(self.cfg, Path(directory), publish=publish)
        return up

    def test_sync_publishes_only_full_set(self):
        self._run_sync(publish=True).assert_called_once_with(
            self.cfg, self.cfg['full_set'], [112, 54320, 62748])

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
                irr.arin_request('GET', 'as-set/AS-CATHRIX', 'secret-key')
        self.assertNotIn('content-type', seen['headers'])
        self.assertEqual(seen['headers']['authorization'], 'ApiKey secret-key')
        text = str(caught.exception)
        self.assertIn('E_AUTHENTICATION', text)
        self.assertNotIn('secret-key', text)

    def test_missing_object_is_not_created(self):
        with patch.dict(irr.os.environ, {'ARIN_API_KEY': 'test'}), \
                patch.object(irr, 'arin_request', side_effect=[None]) as api:
            with self.assertRaises(RuntimeError):
                irr.upload(self.cfg, self.cfg['full_set'], {112})
        self.assertEqual(api.call_count, 1)

    def test_arin_uses_xml_media_type(self):
        seen = {}

        def fake_urlopen(request, timeout=None):
            seen['headers'] = {k.lower(): v for k, v in request.header_items()}
            raise urllib.error.HTTPError(request.full_url, 500, 'err', {}, io.BytesIO(b''))

        with patch.object(irr.urllib.request, 'urlopen', side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError):
                irr.arin_request('GET', 'as-set/AS-CATHRIX', 'k')
        self.assertEqual(seen['headers']['accept'], 'application/xml')
        self.assertNotIn('content-type', seen['headers'])

    def test_poc_functions_map_to_correct_labels(self):
        payload = irr.as_set_xml('AS-CATHRIX', 'CN-578', ['x'],
                                 [('T', 'A-ARIN'), ('R', 'B-ARIN'), ('AD', 'C-ARIN')], [], [112])
        for expected in (b'description="Tech" function="T"',
                         b'description="Routing" function="R"',
                         b'description="Admin" function="AD"'):
            self.assertIn(expected, payload)

    def test_payload_is_ascii_only(self):
        self.assertIn(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                      irr.as_set_xml('AS-CATHRIX', 'CN-578', ['x'], [], [], [112]))
        with self.assertRaises(UnicodeEncodeError):
            irr.as_set_xml('AS-CATHRIX', 'CN-578', ['\u6d4b\u8bd5'], [], [], [112])

    def test_parse_as_set_rejects_wrong_object(self):
        xml = ('<asSet xmlns="http://www.arin.net/regrws/core/v1"><name>AS-OTHER</name></asSet>')
        with self.assertRaises(ValueError):
            irr.parse_as_set(xml, 'AS-CATHRIX')


if __name__ == '__main__':
    unittest.main()
