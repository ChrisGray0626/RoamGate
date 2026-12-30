"""区分客户端取消播放和音源中断。"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientPayloadError

from roamgate.gateway import relay


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_reading_after_client_disconnect(self):
        async def chunks(size):
            yield b"audio"
            self.fail("客户端断开后仍在读取音源")

        upstream = SimpleNamespace(status=206, headers={}, content=SimpleNamespace(iter_chunked=chunks))
        with patch("roamgate.gateway.web.StreamResponse") as response:
            out = response.return_value
            out.prepare = AsyncMock()
            out.write = AsyncMock(side_effect=ConnectionError("Connection lost"))
            self.assertIs(await relay(Mock(method="GET"), upstream), out)
            out.write.assert_awaited_once_with(b"audio")

    async def test_upstream_failure_is_not_a_client_disconnect(self):
        async def chunks(size):
            yield b"audio"
            raise ClientPayloadError("incomplete stream")

        upstream = SimpleNamespace(status=200, headers={}, content=SimpleNamespace(iter_chunked=chunks))
        with patch("roamgate.gateway.web.StreamResponse") as response:
            response.return_value.prepare = AsyncMock()
            response.return_value.write = AsyncMock()
            with self.assertRaises(ClientPayloadError):
                await relay(Mock(method="GET"), upstream)
