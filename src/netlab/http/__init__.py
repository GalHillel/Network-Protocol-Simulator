"""A small HTTP/1.1 file server and client, written on TCP sockets."""

from .client import HTTPError, HTTPResult, download
from .server import HTTPServer

__all__ = ["HTTPError", "HTTPResult", "HTTPServer", "download"]
