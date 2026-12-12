"""Local handshake, no simulator or compute libraries."""

import os
import socket
import sys


def server():
    assert os.environ["XLA_PYTHON_CLIENT_PREALLOCATE"] == "false"
    address = os.environ["KEEL_ADDR"], int(os.environ["KEEL_PORT"])
    with socket.socket() as listener:
        listener.bind(address)
        listener.listen()
        listener.settimeout(20)
        print("listening", address, os.environ["CUDA_VISIBLE_DEVICES"])
        while True:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(2)
                if connection.recv(128) == b"request":
                    connection.sendall(b"reply")


def client():
    assert os.environ["MUJOCO_GL"] == "egl"
    assert sys.argv[1] == os.environ["KEEL_SERVER_PORT"]
    address = os.environ["KEEL_SERVER_ADDR"], int(sys.argv[1])
    with socket.create_connection(address, timeout=2) as peer:
        peer.sendall(b"request")
        assert peer.recv(128) == b"reply"
    print("handshake", address, os.environ["CUDA_VISIBLE_DEVICES"])


if __name__ == "__main__":
    (server if os.environ["KEEL_ROLE"] == "server" else client)()
