"""The Colab CLI, but reaching Google over IPv4 where there is a choice. Runs in the CLI's own Python.

The CLI's websocket takes the first address it is given, which is IPv6. That path can be far slower than IPv4 on the same
line, and everything between this computer and the machine goes through this one connection.
"""

import socket
import sys

lookup = socket.getaddrinfo


def ipv4_first(*args, **kw):
    return sorted(lookup(*args, **kw), key=lambda row: row[0] != socket.AF_INET)


def prefer_ipv4():
    socket.getaddrinfo = ipv4_first


if __name__ == "__main__":
    from colab_cli.cli import main
    prefer_ipv4()
    sys.argv[0] = "colab"
    sys.exit(main())
