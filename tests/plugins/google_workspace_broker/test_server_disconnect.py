"""A disconnected synthetic client must not remove the broker listener."""
import socket
import threading
import time

from plugins.google_workspace_broker import protocol
from plugins.google_workspace_broker.client import BrokerClient
from plugins.google_workspace_broker.server import serve


def test_server_survives_client_disconnect(tmp_path):
    path = tmp_path / "broker.sock"
    entered = threading.Event()
    release = threading.Event()
    errors = []

    class StubBroker:
        calls = 0

        def handle_wire(self, data):
            self.calls += 1
            if self.calls == 1:
                entered.set()
                assert release.wait(5)
            return protocol.encode_response({"ok": True, "result": {"ok": True}})

    broker = StubBroker()

    def run():
        try:
            serve(path, broker, max_connections=2, allow_0600_unit_bypass=True)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(path))
            client.sendall(protocol.encode_message("calendar.list_calendars", {}))
            client.shutdown(socket.SHUT_WR)
            assert entered.wait(5)
        # Client FD is closed before the server attempts its response.
        release.set()
        result = BrokerClient(path).call("calendar.list_calendars", {})
        assert result == {"ok": True}
        thread.join(5)
        assert not thread.is_alive()
        assert not errors
        assert broker.calls == 2
    finally:
        release.set()
        thread.join(5)
