"""Whose fault is a failed call over the network? Standard library only."""

import http.client
import socket
import urllib.error


def down(e):
    """Is this exception one of the connection: none could be made, it was cut, or no answer came in time? A wrong address is not."""
    if isinstance(e, urllib.error.URLError):
        return isinstance(e.reason, OSError)  # a text when the address was wrong
    return isinstance(e, (ConnectionError, TimeoutError, socket.gaierror, http.client.IncompleteRead))
