"""Positive local IPC witness for the consumer macOS network-only policy."""
import json
from pathlib import Path
import socket
import sys
import tempfile


def unix_handoff():
    # Exercise bind, connect, accept and both stream directions, like the
    # Foundation handoff endpoint that failed under the earlier IP-only rule.
    with tempfile.TemporaryDirectory(prefix="au-") as folder:
        endpoint = Path(folder) / "ipc"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(2)
            listener.bind(str(endpoint))
            listener.listen(1)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(str(endpoint))
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(2)
                    client.sendall(b"release")
                    if connection.recv(7) != b"release":
                        raise RuntimeError("Local handoff request did not arrive")
                    connection.sendall(b"ready")
                    if client.recv(5) != b"ready":
                        raise RuntimeError("Local handoff response did not arrive")
        endpoint.unlink()
    return {"localUnixHandoff": True}


if __name__ == "__main__":
    if sys.platform != "darwin":
        raise RuntimeError("This preflight is for the native macOS policy")
    print(json.dumps(unix_handoff()))
