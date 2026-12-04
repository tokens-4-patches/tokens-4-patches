"""Report the bound HTTP address when running as a systemd user service."""
import os
import socket


def notify_listening(server):
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    host, port = server.server_address[:2]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.sendto(f"READY=1\nSTATUS=Listening on http://{host}:{port}/".encode(), address)
