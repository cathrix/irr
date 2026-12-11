#!/usr/bin/env python3
import argparse
import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ASN = re.compile(r"AS([0-9]+)$")
SET = re.compile(r"(?:AS[0-9]+:|AS-[A-Z0-9_-]+:)*AS-[A-Z0-9_-]+$")
RIR_SOURCES = 'ARIN,RIPE,APNIC,AFRINIC,LACNIC'


def validate_set(value):
    if not isinstance(value, str) or not SET.fullmatch(value):
        raise ValueError(f"Invalid AS-SET: {value!r}")
    return value


def validate_asns(values):
    if any(type(n) is not int or not 0 < n < 4294967295 for n in values):
        raise ValueError('Invalid ASN')
    return values


def load_config(path):
    cfg = json.loads(Path(path).read_text())
    validate_set(cfg['full_set'])
    validate_set(cfg['self_set'])
    validate_set(cfg['customer_set'])
    validate_set(cfg['indirect_set'])
    return cfg


def read_reply(stream):
    status = stream.readline().strip()
    if status in (b'C', b'D'):
        return status, b''
    if not status.startswith(b'A') or not status[1:].isdigit():
        raise RuntimeError('Unexpected IRRd response')
    # IRRd replies "A<bytes>" followed by exactly that many bytes of data.
    size = int(status[1:])
    if size > 16 * 1024 * 1024:
        raise RuntimeError('IRRd response too large')
    data = stream.read(size)
    if len(data) != size or stream.readline().strip() != b'C':
        raise RuntimeError('Incomplete IRRd response')
    return status, data


def select_rir_sources(sock, stream):
    sock.sendall(f'!!\n!s{RIR_SOURCES}\n'.encode('ascii'))
    if stream.readline().strip() != b'C':
        raise RuntimeError(f'IRRd did not accept the required sources: {RIR_SOURCES}')


def direct_members(cfg, set_name):
    with socket.create_connection((cfg['irr_host'], cfg.get('irr_port', 43)), timeout=30) as sock:
        with sock.makefile('rb') as stream:
            select_rir_sources(sock, stream)
            sock.sendall(f'!i{set_name}\n'.encode('ascii'))
            status, data = read_reply(stream)
            if status == b'D':
                # IRRd returns D both for a missing set and for an existing set
                # without direct members; ask for the object to tell them apart.
                sock.sendall(('!mas-set,' + set_name + '\n').encode('ascii'))
                object_status, _ = read_reply(stream)
                if object_status == b'D':
                    raise RuntimeError(f'AS-SET {set_name} missing from IRR')
                return []
            if status == b'C':
                return []
            return data.decode('ascii').upper().split()


def input_asns(cfg):
    asns = set()
    for set_name in dict.fromkeys((cfg['customer_set'], cfg['indirect_set'], cfg['self_set'])):
        for member in direct_members(cfg, set_name):
            match = ASN.fullmatch(member)
            if match:
                asns.add(int(match[1]))
            else:
                # Accept AS-SET references as input, but only use direct ASN members.
                validate_set(member)
    return sorted(validate_asns(asns))


def origin_routes(cfg, asns):
    if not asns:
        return
    with socket.create_connection((cfg['irr_host'], cfg.get('irr_port', 43)), timeout=30) as sock:
        with sock.makefile('rb') as stream:
            select_rir_sources(sock, stream)
            # Pipeline bounded batches, preserving an ordered IPv4/IPv6 pair per ASN.
            for start in range(0, len(asns), 64):
                batch = asns[start:start + 64]
                sock.sendall(''.join(f'!gAS{asn}\n!6AS{asn}\n' for asn in batch).encode('ascii'))
                for asn in batch:
                    _, v4 = read_reply(stream)
                    _, v6 = read_reply(stream)
                    yield asn, set(v4.split()), set(v6.split())


def prefixes(values, family):
    networks = {ipaddress.ip_network(value.decode('ascii'), strict=True) for value in values}
    if any(net.version != family for net in networks):
        raise ValueError('Unexpected prefix family')
    return sorted(networks, key=lambda n: (int(n.network_address), n.prefixlen))


def bird_define(name, values):
    if not values:
        return f'define {name} = [];\n'
    return f'define {name} = [\n  ' + ',\n  '.join(map(str, values)) + '\n];\n'


def irr_conf(all_asns, v4, v6, generated_at):
    return (f'# Generated at {generated_at}\n\n'
            + bird_define('ALL_ASNS', all_asns) + '\n'
            + bird_define('ALL_PREFIXES_V4', v4) + '\n'
            + bird_define('ALL_PREFIXES_V6', v6))


def result_data(generated_at, counts, previous):
    previous = previous or {}
    return {
        'generated_at': generated_at,
        'counts': counts,
        'deltas': {key: count - previous.get(key, count) for key, count in counts.items()},
    }


def result_report(result):
    lines = [f'Generated at {result["generated_at"]}', '']
    for key, label in (('asns', 'ASNs'), ('v4', 'IPv4 Prefixes'), ('v6', 'IPv6 Prefixes')):
        lines.append(f'{label}: {result["counts"][key]} ({result["deltas"][key]:+d})')
    return '\n'.join(lines) + '\n'


def previous_counts(path):
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    found = {}
    for key, label in (('asns', 'ASNs'), ('v4', 'IPv4 Prefixes'), ('v6', 'IPv6 Prefixes')):
        match = re.search(rf'^{label}: (\d+)', text, re.MULTILINE)
        if not match:
            return None
        found[key] = int(match.group(1))
    return found


def generate(cfg, output):
    output.mkdir(parents=True, exist_ok=True)
    previous = previous_counts(output / 'result.txt')
    all_asns = input_asns(cfg)
    if not all_asns:
        raise RuntimeError('No direct ASNs in the input AS-SETs; refusing to generate or publish an empty set')
    routes4, routes6 = set(), set()
    for _, v4, v6 in origin_routes(cfg, all_asns):
        routes4.update(v4)
        routes6.update(v6)
    v4, v6 = prefixes(routes4, 4), prefixes(routes6, 6)
    generated_at = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    counts = {'asns': len(all_asns), 'v4': len(v4), 'v6': len(v6)}
    result = result_data(generated_at, counts, previous)
    (output / 'irr.conf').write_text(irr_conf(all_asns, v4, v6, generated_at))
    (output / 'result.txt').write_text(result_report(result))
    (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(f'Generated {len(all_asns)} ASNs, {len(v4)} IPv4 and {len(v6)} IPv6 prefixes')
    return all_asns


def arin_error(exc):
    try:
        body = exc.read().decode('utf-8', 'replace')
    except (OSError, ValueError):
        return f'HTTP {exc.code}'
    code = re.search(r'code\s*:?\s*>?\s*([A-Z][A-Z_]+)', body)
    message = re.search(r'message\s*:?\s*>?\s*([^<\n]+)', body)
    parts = [f'HTTP {exc.code}']
    if code:
        parts.append(code.group(1).strip())
    if message:
        parts.append(message.group(1).strip())
    return ' '.join(parts)


ARIN_NS = 'http://www.arin.net/regrws/core/v1'
POC_LABELS = {'AD': 'Admin', 'T': 'Tech', 'R': 'Routing'}


def arin_request(method, path, key, body=None):
    # ARIN only serves application/xml.
    headers = {'Authorization': 'ApiKey ' + key, 'Accept': 'application/xml'}
    if body is not None:
        headers['Content-Type'] = 'application/xml'
    request = urllib.request.Request('https://reg.arin.net/rest/irr/' + path,
                                     data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode()
    except urllib.error.HTTPError as exc:
        if method == 'GET' and exc.code == 404:
            return None
        raise RuntimeError(f'ARIN {method} failed: {arin_error(exc)}') from None


def parse_as_set(xml_text, expected_name):
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f'ARIN returned unparsable XML: {exc}') from None

    def tag(child):
        return f'{{{ARIN_NS}}}{child}'

    name = root.findtext(tag('name'))
    if (name or '').strip().upper() != expected_name.upper():
        raise ValueError(f'ARIN returned {name!r} instead of {expected_name!r}')
    return {
        'org_handle': (root.findtext(tag('orgHandle')) or '').strip(),
        'description': [(line.text or '') for line in root.findall(f'{tag("description")}/{tag("line")}')],
        'pocs': [(p.get('function'), p.get('handle')) for p in root.findall(f'{tag("pocLinks")}/{tag("pocLinkRef")}')],
        'remarks': [(line.text or '') for line in root.findall(f'{tag("remarks")}/{tag("line")}')],
    }


def as_set_xml(name, org_handle, description, pocs, remarks, asns):
    def lines(parent, tag_name, values):
        if values:
            block = ET.SubElement(parent, f'{{{ARIN_NS}}}{tag_name}')
            for index, value in enumerate(values):
                ET.SubElement(block, f'{{{ARIN_NS}}}line', {'number': str(index)}).text = value

    ET.register_namespace('', ARIN_NS)
    root = ET.Element(f'{{{ARIN_NS}}}asSet')
    ET.SubElement(root, f'{{{ARIN_NS}}}orgHandle').text = org_handle
    lines(root, 'description', description)
    if pocs:
        links = ET.SubElement(root, f'{{{ARIN_NS}}}pocLinks')
        for function, handle in pocs:
            ET.SubElement(links, f'{{{ARIN_NS}}}pocLinkRef',
                          {'description': POC_LABELS.get(function, function),
                           'function': function, 'handle': handle})
    lines(root, 'remarks', remarks)
    ET.SubElement(root, f'{{{ARIN_NS}}}source').text = 'ARIN'
    members = ET.SubElement(root, f'{{{ARIN_NS}}}members')
    for asn in asns:
        ET.SubElement(members, f'{{{ARIN_NS}}}member', {'name': f'AS{asn}'})
    ET.SubElement(root, f'{{{ARIN_NS}}}name').text = name
    # ARIN's XML payloads are ASCII-only; reject anything else instead of sending escapes.
    body = ET.tostring(root, encoding='unicode').encode('ascii')
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + body


def upload(cfg, set_name, asns):
    asns = sorted(asns)
    if not asns:
        raise ValueError('Refusing empty ASN set')
    validate_asns(asns)
    key = os.environ.get('ARIN_API_KEY')
    if not key:
        raise ValueError('ARIN_API_KEY is required')
    path = 'as-set/' + urllib.parse.quote(set_name, safe='')
    current = arin_request('GET', path, key)
    if current is None:
        raise RuntimeError(f'{set_name} does not exist in ARIN; create it first')
    # Only members change; description, POCs and remarks stay as they are in ARIN.
    meta = parse_as_set(current, set_name)
    payload = as_set_xml(set_name, meta['org_handle'], meta['description'],
                         meta['pocs'], meta['remarks'], asns)
    arin_request('PUT', path, key, payload)
    print(f"Synchronized {set_name} with {len(asns)} ASNs")


def sync(cfg, output, publish):
    asns = generate(cfg, output)
    if publish:
        upload(cfg, cfg['full_set'], asns)
    else:
        print('Skipping ARIN upload (not enabled for this run)')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['sync', 'generate'])
    parser.add_argument('--config', default='config/irr.json')
    parser.add_argument('--output', type=Path, default=Path('generated'))
    parser.add_argument('--publish', action='store_true',
                        help='also synchronize the full AS-SET with ARIN')
    args = parser.parse_args()
    cfg = load_config(args.config)
    if args.command == 'generate':
        generate(cfg, args.output)
    else:
        sync(cfg, args.output, args.publish)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'Error: {exc}', file=sys.stderr)
        sys.exit(1)
