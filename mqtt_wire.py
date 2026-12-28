"""Minimal MQTT 3.1.1 client over TCP with no third-party dependencies."""
import socket
import struct


def _varlen(n):
    out = bytearray()
    while True:
        b, n = n % 128, n // 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _str(s):
    data = s.encode('utf-8') if isinstance(s, str) else s
    return struct.pack('!H', len(data)) + data


class Client:
    def __init__(self, address, client_id, will=None, clean=True, keepalive=60, timeout=5):
        """`address` is a (host, port) pair or a port on 127.0.0.1."""
        if isinstance(address, int):
            address = ('127.0.0.1', address)
        self.sock = socket.create_connection(tuple(address), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        flags = 0x02 if clean else 0
        payload = _str(client_id)
        if will is not None:
            topic, message, retain = will
            flags |= 0x04 | (0x20 if retain else 0)
            payload += _str(topic) + _str(message)
        body = _str('MQTT') + bytes((4, flags)) + struct.pack('!H', keepalive) + payload
        self._send(0x10, body)
        kind, data = self.read()
        if kind != 0x20 or data[1] != 0:
            raise RuntimeError(f'CONNACK refused: {data!r}')

    def _send(self, header, body):
        self.sock.sendall(bytes((header,)) + _varlen(len(body)) + body)

    def _exact(self, n):
        data = b''
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError('connection closed by broker')
            data += chunk
        return data

    def read(self):
        header = self._exact(1)[0]
        n, shift = 0, 0
        while True:
            b = self._exact(1)[0]
            n |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                break
        return header & 0xF0, self._exact(n)

    def subscribe(self, topic, pid=1):
        self._send(0x82, struct.pack('!H', pid) + _str(topic) + b'\x00')
        kind, data = self.read()
        if kind != 0x90:
            raise RuntimeError('missing SUBACK')

    def publish(self, topic, message, retain=False):
        self._send(0x30 | (1 if retain else 0), _str(topic) + message)

    def ping(self):
        """Round trip that orders everything this connection sent before it."""
        self._send(0xC0, b'')
        messages = []
        while True:
            kind, data = self.read()
            if kind == 0xD0:
                return messages
            messages.append(data)

    def disconnect(self):
        self._send(0xE0, b'')
        self.sock.close()

    def drop(self):
        self.sock.close()


def parse_publish(data):
    n = struct.unpack('!H', data[:2])[0]
    return data[2:2 + n].decode(), data[2 + n:]
