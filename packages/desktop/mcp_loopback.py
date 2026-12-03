"""One execution-bound MCP listener for the Windows desktop model adapter."""
from __future__ import annotations

import asyncio
from hmac import compare_digest
import secrets
import threading

import uvicorn

from packages.desktop.mcp_server import create_server


class DesktopMcpLoopback:
    def __init__(self, broker):
        self.token = secrets.token_hex(32)
        self._authorization = ('Bearer ' + self.token).encode('ascii')
        self._authority = None
        self._closed = threading.Event()
        sdk = create_server(broker.url, broker.key, broker.row['id'], broker.row['request_hash'])
        self._app = sdk.streamable_http_app(max_request_body_size=256 * 1024, max_sessions=1)
        self._server = uvicorn.Server(uvicorn.Config(
            self._admit, host='127.0.0.1', port=0, loop='asyncio', interface='asgi3', http='h11', ws='none',
            lifespan='on', proxy_headers=False, access_log=False, server_header=False, log_config=None,
            limit_concurrency=16, timeout_keep_alive=2, timeout_graceful_shutdown=3,
        ))
        self._thread = threading.Thread(target=self._serve, name='cirven-mcp-loopback', daemon=True)

    def _serve(self):
        try:
            self._server.run()
        except SystemExit:
            # Uvicorn uses SystemExit for a listener that could not start.
            # start() checks the thread and reports that failure to the owner.
            return

    async def _admit(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            await self._app(scope, receive, send)
            return
        headers = scope['headers']
        host = [value for name, value in headers if name == b'host']
        origin = [value for name, value in headers if name == b'origin']
        token = [value for name, value in headers if name == b'authorization']
        authority = self._authority
        if (self._closed.is_set() or authority is None or scope['path'] != '/mcp' or scope['query_string']
                or host != [authority] or origin not in ([], [b'http://' + authority])
                or len(token) != 1 or not compare_digest(token[0], self._authorization)):
            await send({'type': 'http.response.start', 'status': 403, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})
            return
        await self._app(scope, receive, send)

    async def start(self):
        if self._closed.is_set():
            raise RuntimeError('Desktop MCP listener has already closed')
        self._thread.start()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while not self._server.started:
            if not self._thread.is_alive() or loop.time() >= deadline:
                raise ConnectionError('Desktop MCP listener could not start')
            await asyncio.sleep(.02)
        listener, = (sock for server in self._server.servers for sock in server.sockets)
        host, port = listener.getsockname()
        if host != '127.0.0.1' or not port:
            raise ConnectionError('Desktop MCP listener did not bind to loopback')
        authority = f'{host}:{port}'
        self._authority = authority.encode('ascii')
        return {'type': 'remote', 'url': f'http://{authority}/mcp', 'enabled': True, 'oauth': False,
                'headers': {'Authorization': self._authorization.decode('ascii')}, 'timeout': 120000}

    def close(self):
        self.seal()
        self._server.should_exit = True
        if self._thread.ident is not None:
            self._thread.join(5)
        if not self.close_confirmed:
            raise RuntimeError('Desktop MCP listener shutdown remains unconfirmed')

    def seal(self):
        self._closed.set()

    @property
    def close_confirmed(self):
        return self._closed.is_set() and not self._thread.is_alive()
