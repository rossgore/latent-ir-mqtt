"""Unmodified Mosquitto brokers for the acceptance suite.

Two sources are supported. If MQTT_BROKERS is set, for example
"broker1:1883,broker2:1883", the suite uses those brokers. This is how the
Docker Compose services are reached. Each must be fresh and isolated, and
the suite waits until each accepts connections. Otherwise the suite starts
its own brokers on loopback ports from the binary named by MOSQUITTO, or
`mosquitto` on PATH.

Either way, the version is read from each broker's own `$SYS/broker/version`
topic, not from the harness.
"""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
import time

from mqtt_wire import Client, parse_publish

CONFIG = """listener {port} 127.0.0.1
allow_anonymous true
persistence false
"""


def _free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def _wait(address, seconds=60, server=None, log=None):
    deadline = time.monotonic() + seconds
    while True:
        if server is not None and server.poll() is not None:
            log.seek(0)
            raise RuntimeError('broker exited: ' + log.read())
        try:
            Client(address, 'latent-ir-ready', clean=True, timeout=2).disconnect()
            return
        except OSError:
            if time.monotonic() > deadline:
                raise RuntimeError(f'timed out waiting for the broker at {address}')
            time.sleep(.05)


def broker_version(address):
    """The version string the broker publishes about itself."""
    reader = Client(address, 'latent-ir-version', clean=True)
    reader.subscribe('$SYS/broker/version')
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for message in reader.ping():
            name, value = parse_publish(message)
            if name == '$SYS/broker/version':
                reader.disconnect()
                return value.decode()
        time.sleep(.1)
    reader.disconnect()
    return 'unknown'


@contextmanager
def _local(executable):
    with TemporaryDirectory(prefix='latent-mqtt-') as folder:
        port = _free_port()
        config = Path(folder) / 'mosquitto.conf'
        config.write_text(CONFIG.format(port=port))
        log = (Path(folder) / 'broker.log').open('w+')
        server = subprocess.Popen([executable, '-c', str(config)],
                                  stdout=log, stderr=subprocess.STDOUT)
        try:
            _wait(('127.0.0.1', port), 10, server, log)
            yield ('127.0.0.1', port)
        finally:
            server.terminate()
            try:
                server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            log.close()


def external_addresses():
    given = os.environ.get('MQTT_BROKERS', '').strip()
    if not given:
        return None
    out = []
    for item in given.split(','):
        host, _, port = item.strip().rpartition(':')
        out.append((host, int(port)))
    return out


@contextmanager
def brokers(count):
    """Yield `count` broker addresses and the version each one reports."""
    external = external_addresses()
    with ExitStack() as stack:
        if external is not None:
            if len(external) < count:
                raise RuntimeError(f'MQTT_BROKERS lists {len(external)} brokers, '
                                   f'{count} requested')
            addresses = external[:count]
            for address in addresses:
                _wait(address)
        else:
            executable = os.environ.get('MOSQUITTO', 'mosquitto')
            addresses = [stack.enter_context(_local(executable)) for _ in range(count)]
        yield addresses, [broker_version(a) for a in addresses]


@contextmanager
def isolated_broker():
    """One broker. Kept for callers that need a single address."""
    with brokers(1) as (addresses, versions):
        yield addresses[0], versions[0]
