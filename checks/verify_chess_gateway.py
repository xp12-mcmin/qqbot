# -*- coding: utf-8 -*-
"""Isolated gateway checks. No live game data or active cloud process is changed."""
import asyncio
import importlib.util
from pathlib import Path
import secrets
import shutil
import sys
import tempfile

import aiohttp
from aiohttp import web

sys.stdout.reconfigure(encoding='utf-8')
ROOT = Path(__file__).resolve().parents[1]
TEMP = Path(tempfile.mkdtemp(prefix='qai-gateway-test-'))
for name in ('web_panel.py', 'chess_service.py', 'chess_launcher.py', 'server无自主训练.py'):
    shutil.copyfile(ROOT / name, TEMP / name)


async def main():
    spec = importlib.util.spec_from_file_location('qai_gateway_check', TEMP / 'chess_service.py')
    svc = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = svc
    spec.loader.exec_module(svc)
    port, gw = svc._free_port(), svc._free_port()
    token = secrets.token_hex(10)
    path = f'/chess/{token}/'
    async def proxy_socket_like_real_server(req):
        if req.headers.get('Upgrade', '').lower() == 'websocket':
            ws = web.WebSocketResponse()
            await ws.prepare(req)
            await ws.send_str('0{"sid":"test-room"}')
            async for packet in ws:
                if packet.type == aiohttp.WSMsgType.TEXT:
                    await ws.send_str('42["error","reply-for-'+packet.data+'"]')
                else:
                    break
            return ws
        return web.Response(status=400, text='not websocket')
    app = web.Application()
    app.router.add_route('*', '/socket.io/{tail:.*}', proxy_socket_like_real_server)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', port).start()
    with svc._LOCK:
        svc._STATE.clear()
        svc._STATE.update(running=True, port=port, gateway_port=gw, token=token, path=path, logs=[])
    await svc._start_gateway(gw)
    try:
        async with aiohttp.ClientSession(trust_env=False) as session:
            for i in range(2):
                async with session.post(f'http://127.0.0.1:{gw}{path}socket.io/?EIO=4&transport=polling',data='40',timeout=aiohttp.ClientTimeout(total=6)) as r:
                    assert r.status == 400 and 'not websocket' in await r.text(), (r.status, await r.text())
            async with session.ws_connect(f'http://127.0.0.1:{gw}{path}socket.io/?EIO=4&transport=websocket', origin=f'http://127.0.0.1:{gw}', timeout=6) as c:
                hello = await c.receive(timeout=4)
                assert hello.data.startswith('0{'), hello
                await c.send_str('42["admin_mute",{}]')
                answer = await c.receive(timeout=4)
                assert answer.data.startswith('42["error","reply-for-42['), answer
        print('Repeated polling and real WebSocket reply passed')
    finally:
        await svc._stop_gateway()
        await runner.cleanup()


try:
    asyncio.run(main())
finally:
    shutil.rmtree(TEMP, ignore_errors=True)
