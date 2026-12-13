"""Imported by a CLI subprocess when this directory is on PYTHONPATH: any real connection fails."""

import socket


def _refuse(*args, **kwargs):
    raise AssertionError("test touched the network")


socket.socket.connect = socket.socket.connect_ex = _refuse
socket.getaddrinfo = socket.create_connection = _refuse
