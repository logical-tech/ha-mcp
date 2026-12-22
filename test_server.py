# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=2,<3", "httpx", "websockets"]
# ///
"""End-to-end check of ha_mcp/server.py over HTTP against a fake Home Assistant. Run: uv run test_server.py"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute

SECRET, HA_PORT, PORT = "s" * 40, 18123, 18099
URL = f"http://127.0.0.1:{PORT}/mcp"


async def ws(sock):
    await sock.accept()
    await sock.send_json({"type": "auth_required"})
    await sock.receive_json()
    await sock.send_json({"type": "auth_ok"})
    cmd = await sock.receive_json()
    await sock.send_json({"id": 1, "type": "result", "success": True, "result": "ok"})
    if cmd["type"] == "subscribe_events":
        await sock.send_json({"id": 1, "type": "event", "event": {"n": 1}})
        await sock.send_json({"id": 1, "type": "event", "event": {"n": 2}})
    await asyncio.sleep(5)


fake_ha = Starlette(routes=[
    Route("/api/config", lambda r: JSONResponse({"auth": r.headers["authorization"]})),
    Route("/api/camera_proxy/camera.x", lambda r: Response(b"\x89PNG", media_type="image/png")),
    Route("/api/blob", lambda r: Response(b"\x00\xff" * 500, media_type="application/x-tar")),
    WebSocketRoute("/api/websocket", ws),
])


async def main():
    server = uvicorn.Server(uvicorn.Config(fake_ha, port=HA_PORT, log_level="error"))
    task = asyncio.create_task(server.serve())
    env = {k: v for k, v in os.environ.items() if k != "SUPERVISOR_TOKEN"}
    env |= {"HA_URL": f"http://127.0.0.1:{HA_PORT}", "HA_TOKEN": "t", "MCP_SECRET": SECRET, "PORT": str(PORT)}
    proc = subprocess.Popen([sys.executable, "ha_mcp/server.py"], env=env)
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            async def post(headers, name="ha_rest", url=URL, **args):
                return await c.post(url, headers={"Accept": "application/json, text/event-stream", **headers}, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})

            async def call(name, **args):
                r = await post({"Authorization": f"Bearer {SECRET}", "Host": "ha.example.com"}, name, **args)
                assert r.status_code == 200, r.text
                line = next(x for x in r.text.splitlines() if x.startswith("data: {"))
                return json.loads(line[6:])["result"]

            async def text(name, **args):
                return (await call(name, **args))["content"][0]["text"]

            for _ in range(100):
                try:
                    await c.get(URL)
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)

            for bad in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {SECRET}"}, {"Authorization": SECRET}):
                assert (await post(bad, method="GET", path="/api/config")).status_code == 401, bad
            assert (await post({}, url=URL.replace("/mcp", f"/{SECRET}"))).status_code == 401

            assert await text("ha_rest", method="GET", path="/api/config") == '200\n{"auth":"Bearer t"}'
            assert (await call("ha_rest", method="GET", path="@evil.example/"))["isError"]
            image = (await call("ha_rest", method="GET", path="/api/camera_proxy/camera.x"))["content"][0]
            assert (image["type"], image["mimeType"], image["data"]) == ("image", "image/png", "iVBORw=="), image
            with tempfile.TemporaryDirectory() as d:
                await call("ha_rest", method="GET", path="/api/blob", save_to=f"{d}/b.tar")
                assert open(f"{d}/b.tar", "rb").read() == b"\x00\xff" * 500

            assert await text("ha_ws", type="get_config") == '"ok"'
            assert json.loads(await text("ha_ws", type="subscribe_events", listen_seconds=0.5)) == [{"n": 1}, {"n": 2}]

            assert await text("ha_shell", command="echo hi; exit 3") == "exit 3\nhi\n"
            start = time.monotonic()
            assert (await call("ha_shell", command="sleep 30 & sleep 30", timeout=1))["isError"]
            assert time.monotonic() - start < 5
    finally:
        proc.terminate()
        proc.wait()
        server.should_exit = True
        await task

    no_secret = subprocess.run([sys.executable, "ha_mcp/server.py"], capture_output=True, text=True, timeout=20,
                               env={k: v for k, v in env.items() if k != "MCP_SECRET"} | {"SUPERVISOR_TOKEN": "x"})
    assert no_secret.returncode == 1 and "secret" in no_secret.stderr
    print("ok")


asyncio.run(main())
