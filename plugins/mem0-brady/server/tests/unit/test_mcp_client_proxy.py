"""Tests for the MCP client under a proxied environment.

A sandboxed agent session exports ALL_PROXY=socks5h://… with a NO_PROXY that
exempts loopback. httpx builds a transport for every proxy when the client is
constructed, before NO_PROXY is consulted, so a missing ``socksio`` raised on
construction and every hook call to a loopback MCP server failed open.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import httpx

SANDBOX_ENV = {
    "ALL_PROXY": "socks5h://localhost:1",
    "all_proxy": "socks5h://localhost:1",
    "NO_PROXY": "localhost,127.0.0.1,::1",
    "no_proxy": "localhost,127.0.0.1,::1",
}


class TestSocksProxyEnvironment:
    def test_client_constructs_with_socks_all_proxy(self):
        # Without socksio this raises ImportError("Using SOCKS proxy, but the
        # 'socksio' package is not installed") — the exact failure hooks hit.
        with patch.dict(os.environ, SANDBOX_ENV, clear=True):
            with httpx.Client() as client:
                assert client is not None

    def test_loopback_bypasses_the_proxy(self):
        # NO_PROXY must still send the MCP server's loopback URL direct; routing
        # it through the sandbox's SOCKS proxy would just fail differently.
        with patch.dict(os.environ, SANDBOX_ENV, clear=True):
            with httpx.Client() as client:
                url = httpx.URL("http://127.0.0.1:8788/mcp")
                assert client._transport_for_url(url) is client._transport
