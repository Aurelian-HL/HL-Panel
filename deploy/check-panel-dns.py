#!/usr/bin/env python3
"""Select a local DNS address and verify the installed authority over both transports."""
import argparse
from contextlib import ExitStack
import errno
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

SERVICE = 'hl-panel-dns-authority.service'
DNS_UDP_SIZE = 1232
DNS_OPT = struct.pack('!BHHIH', 0, 41, DNS_UDP_SIZE, 0, 0)


def check_ports(address):
    with ExitStack() as stack:
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            listener = stack.enter_context(socket.socket(socket.AF_INET, kind))
            listener.bind((address, 53))


def select_address(public_ip, requested=''):
    address = str(ipaddress.IPv4Address(requested or public_ip))
    ip = ipaddress.ip_address(address)
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
        raise ValueError('DNS 监听地址必须是本机非回环 IPv4')
    try:
        check_ports(address)
        return address
    except OSError as error:
        if requested or error.errno != errno.EADDRNOTAVAIL:
            raise RuntimeError('DNS 监听地址的 TCP 或 UDP 53 已占用或不可用') from None
    # UDP connect selects the source interface without sending a packet.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(('192.0.2.1', 53))
        address = route.getsockname()[0]
    ip = ipaddress.ip_address(address)
    if ip.is_loopback or ip.is_unspecified:
        raise ValueError('无法确认 DNS 本机监听地址，请提供 --dns-listen-ip')
    try:
        check_ports(address)
    except OSError:
        raise RuntimeError('DNS 监听地址的 TCP 或 UDP 53 已占用或不可用') from None
    return address


def read_token(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 258 or (os.name != 'nt' and info.st_mode & 0o137):
        raise ValueError('DNS 同步密钥文件权限或类型无效')
    with path.open('rb') as stream:
        after = os.fstat(stream.fileno())
        if not os.path.samestat(info, after):
            raise ValueError('DNS 同步密钥文件已变化')
        raw = stream.read(259)
    token = raw.decode('ascii').strip()
    if not 32 <= len(token) <= 256 or any(ord(char) < 33 or ord(char) > 126 for char in token):
        raise ValueError('DNS 同步密钥格式无效')
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('DNS 快照请求拒绝重定向')


def read_snapshot(panel_url, token):
    parsed = urllib.parse.urlsplit(panel_url)
    if parsed.scheme != 'http' or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('本机 DNS 验收需要回环 HTTP 地址')
    if not ipaddress.ip_address(parsed.hostname).is_loopback:
        raise ValueError('本机 DNS 验收需要回环 HTTP 地址')
    request = urllib.request.Request(panel_url.rstrip('/') + '/api/v1/dns/authority/snapshot',
                                     headers={'Authorization': 'Bearer ' + token})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=2) as response:
        raw = response.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError('DNS 快照过大')
    return json.loads(raw)


def content(snapshot):
    if not isinstance(snapshot, dict) or snapshot.get('version') != 1 or not snapshot.get('owner'):
        raise ValueError('DNS 快照无效')
    value = dict(snapshot)
    value.pop('revision', None)
    return value


def receive_exact(connection, length):
    data = bytearray()
    while len(data) < length:
        block = connection.recv(length - len(data))
        if not block:
            raise ValueError('DNS TCP 响应不完整')
        data.extend(block)
    return bytes(data)


def nameserver_queries(snapshot, nameserver):
    hosted = any(nameserver == zone['domain'] or nameserver.endswith('.' + zone['domain'])
                 for zone in snapshot.get('zones', []))
    if not hosted:
        # An empty installation or an external NS hostname answers REFUSED.
        return {1: None}
    queries = {}
    for record in snapshot.get('records', []):
        if record['name'] != nameserver or record['type'] not in ('A', 'AAAA'):
            continue
        address = ipaddress.ip_address(record['value'])
        query_type = 1 if record['type'] == 'A' else 28
        if address.version != (4 if query_type == 1 else 6):
            raise ValueError('DNS 快照的 NS 地址类型无效')
        queries.setdefault(query_type, []).append((record['ttl'], address.packed))
    if not queries:
        raise ValueError('DNS 快照缺少域内 NS 的固定地址')
    return queries


def read_name(packet, offset, name_offsets):
    labels, visited = [], set()
    end, length = None, 1
    while True:
        if offset >= len(packet) or offset in visited:
            raise ValueError('DNS 名称不完整或压缩指针循环')
        visited.add(offset)
        size = packet[offset]
        if size & 0xc0 == 0xc0:
            if offset + 1 >= len(packet):
                raise ValueError('DNS 名称压缩指针不完整')
            target = ((size & 0x3f) << 8) | packet[offset + 1]
            if target >= offset or target not in name_offsets:
                raise ValueError('DNS 名称压缩指针无效')
            name_offsets.add(offset)
            if end is None:
                end = offset + 2
            offset = target
            continue
        if size & 0xc0:
            raise ValueError('DNS 名称标签类型无效')
        name_offsets.add(offset)
        offset += 1
        if size == 0:
            return '.'.join(labels), end if end is not None else offset
        if offset + size > len(packet) or length + size + 1 > 255:
            raise ValueError('DNS 名称长度无效')
        labels.append(packet[offset:offset + size].decode('ascii'))
        length += size + 1
        offset += size


def check_query(address, nameserver, tcp, query_type=1, expected=None):
    question = b''.join(bytes([len(label)]) + label.encode('ascii') for label in nameserver.split('.')) + struct.pack('!BHH', 0, query_type, 1)
    transaction = secrets.randbits(16)
    has_opt = expected is not None
    query = struct.pack('!6H', transaction, 0, 1, 0, 0, int(has_opt)) + question
    if has_opt:
        query += DNS_OPT
    kind = socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM
    with socket.socket(socket.AF_INET, kind) as connection:
        connection.settimeout(2)
        connection.connect(address)
        if tcp:
            connection.sendall(struct.pack('!H', len(query)) + query)
            length = struct.unpack('!H', receive_exact(connection, 2))[0]
            if length < 12:
                raise ValueError('DNS TCP 响应长度无效')
            response = receive_exact(connection, length)
        else:
            connection.send(query)
            response = connection.recv(DNS_UDP_SIZE + 1)
    if len(response) < 12:
        raise ValueError('DNS 响应不完整')
    identity, flags, questions, answers, authorities, additional = struct.unpack('!6H', response[:12])
    truncated = not tcp and flags == 0x8600 and has_opt
    complete_size = 12 + len(question) + sum(12 + len(value) for _, value in (expected or [])) + len(DNS_OPT)
    answer_count = 0 if expected is None else len(expected)
    if truncated:
        answer_count = 0
    expected_flags = 0x8005 if expected is None else 0x8400
    if (identity != transaction or (flags != expected_flags and not truncated)
            or (questions, answers, authorities, additional) != (1, answer_count, 0, int(has_opt))
            or not tcp and len(response) > DNS_UDP_SIZE
            or truncated and complete_size <= DNS_UDP_SIZE
            or response[12:12 + len(question)] != question):
        raise ValueError('DNS TCP/UDP 响应未通过校验')
    offset = 12 + len(question)
    name_offsets = set()
    label_offset = 12
    for label in nameserver.split('.'):
        name_offsets.add(label_offset)
        label_offset += len(label) + 1
    name_offsets.add(label_offset)
    actual = []
    for _ in range(answers):
        name, offset = read_name(response, offset, name_offsets)
        if offset + 10 > len(response):
            raise ValueError('DNS 地址记录不完整')
        kind, record_class, ttl, size = struct.unpack('!HHIH', response[offset:offset + 10])
        offset += 10
        if (name != nameserver or kind != query_type or record_class != 1
                or size != (4 if query_type == 1 else 16) or offset + size > len(response)):
            raise ValueError('DNS 地址记录未通过校验')
        actual.append((ttl, response[offset:offset + size]))
        offset += size
    if has_opt:
        if response[offset:] != DNS_OPT:
            raise ValueError('DNS EDNS 响应未通过校验')
        offset += len(DNS_OPT)
    if offset != len(response) or not truncated and sorted(actual) != sorted(expected or []):
        raise ValueError('DNS 地址记录与快照不一致')
    if truncated:
        # Validate the complete RRset before accepting the bounded UDP reply.
        check_query(address, nameserver, True, query_type, expected)


def check_process(binary):
    result = subprocess.run(['systemctl', 'show', '--property=MainPID', '--value', SERVICE],
                            capture_output=True, text=True, timeout=3, check=True)
    pid = int(result.stdout.strip())
    if pid <= 1 or not os.path.samefile(binary, '/proc/' + str(pid) + '/exe'):
        raise ValueError('DNS 服务尚未运行当前发行程序')


def verify(args):
    token = read_token(args.token_file)
    host, port = args.listen.rsplit(':', 1)
    address = (str(ipaddress.IPv4Address(host)), int(port))
    deadline = time.monotonic() + args.timeout
    while True:
        try:
            check_process(args.expected_binary)
            published = read_snapshot(args.panel_url, token)
            cached = json.loads(args.state_file.read_bytes())
            nameserver = (published.get('installed_nameserver')
                          if getattr(args, 'identity_mode', 'explicit') == 'installed' else args.nameserver)
            if (content(published) != content(cached) or not isinstance(nameserver, str)
                    or not nameserver or nameserver not in published.get('nameservers', [])):
                raise ValueError('DNS 当前快照尚未与面板一致')
            for query_type, expected in nameserver_queries(published, nameserver).items():
                for tcp in (False, True):
                    check_query(address, nameserver, tcp, query_type, expected)
            return
        except (OSError, ValueError, subprocess.SubprocessError, urllib.error.URLError):
            if time.monotonic() >= deadline:
                raise RuntimeError('DNS 程序、同步快照或 TCP/UDP 查询未通过本机验收') from None
            time.sleep(0.25)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    select = actions.add_parser('select-address')
    select.add_argument('--public-ip', required=True)
    select.add_argument('--listen-ip', default='')
    check = actions.add_parser('verify')
    check.add_argument('--panel-url', required=True)
    check.add_argument('--token-file', required=True, type=Path)
    check.add_argument('--state-file', required=True, type=Path)
    check.add_argument('--listen', required=True)
    check.add_argument('--nameserver', required=True)
    check.add_argument('--identity-mode', choices=('installed', 'explicit'), default='explicit')
    check.add_argument('--expected-binary', required=True, type=Path)
    check.add_argument('--timeout', type=int, default=30)
    args = parser.parse_args()
    try:
        if args.action == 'select-address':
            print(select_address(args.public_ip, args.listen_ip))
        else:
            verify(args)
            print('DNS 当前程序、同步快照及 TCP/UDP 查询已通过本机验收')
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, str(error) + chr(10))


if __name__ == '__main__':
    main()
