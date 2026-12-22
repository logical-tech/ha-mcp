# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=2", "httpx", "websockets"]
# ///
"""Home Assistant MCP server: REST + WebSocket passthrough plus a shell, so anything the HA UI can do, the agent can do."""
import asyncio
import functools
import hmac
import json
import os
import signal
import sys

import httpx
import uvicorn
import websockets
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

if os.environ.get("SUPERVISOR_TOKEN"):  # running as an HA app: Supervisor proxies Core, no user token needed
    URL, WS_URL, TOKEN = "http://supervisor/core", "ws://supervisor/core/websocket", os.environ["SUPERVISOR_TOKEN"]
else:  # running on a laptop
    URL = os.environ["HA_URL"].rstrip("/")  # e.g. https://ha.example.com
    TOKEN = os.environ["HA_TOKEN"]  # long-lived access token (Profile > Security)
    WS_URL = "ws" + URL[4:] + "/api/websocket"  # http->ws, https->wss
HEADERS = {"Authorization": f"Bearer {TOKEN}"}

mcp = MCPServer("home-assistant")


def tool(fn):
    """Register fn as a tool; surface real error text to the agent (the SDK hides non-ToolError messages)."""
    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        try:
            return await fn(*a, **kw)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"{type(e).__name__}: {e}") from e
    return mcp.tool()(wrapper)


@tool
async def ha_states(domain: str = "", search: str = "") -> str:
    """Compact list of entities: entity_id | state | friendly_name.
    Filter by domain (e.g. "light") and/or case-insensitive substring of entity_id/name.
    Use ha_rest GET /api/states/<entity_id> for full attributes."""
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(f"{URL}/api/states", headers=HEADERS)
        r.raise_for_status()
    rows = []
    for s in r.json():
        name = s["attributes"].get("friendly_name", "")
        if domain and not s["entity_id"].startswith(domain + "."):
            continue
        if search and search.lower() not in f"{s['entity_id']} {name}".lower():
            continue
        rows.append(f"{s['entity_id']} | {s['state']} | {name}")
    return "\n".join(rows) or "no match"


@tool
async def ha_rest(method: str, path: str, body: dict | list | None = None, save_to: str = "") -> str | Image:
    """Call the Home Assistant REST API. Returns "<status>\\n<body>"; images are returned as images.
    For other binaries (backups, recordings) set save_to to a file path, e.g. "/share/backup.tar".
    Useful paths:
      GET  /api/config, /api/services, /api/states/<entity_id>, /api/error_log
      GET  /api/history/period/<iso>?filter_entity_id=x, /api/logbook/<iso>
      POST /api/services/<domain>/<service>  body: {"entity_id": "...", ...}
      POST /api/template  body: {"template": "{{ states('sun.sun') }}"}
      POST /api/states/<entity_id>  body: {"state": "...", "attributes": {}}
      GET/POST/DELETE /api/config/automation/config/<id>  (automation YAML-as-JSON; reload automation after)
      GET/POST/DELETE /api/config/script/config/<id>, /api/config/scene/config/<id>
      POST /api/config/core/check_config
      GET  /api/camera_proxy/<camera entity_id>  (snapshot image)
      GET  /api/config/config_entries/entry, DELETE or POST .../entry/<entry_id>[/reload]  (integrations)
      POST /api/config/config_entries/flow {"handler": "<domain>"}, then POST .../flow/<flow_id> {fields}  (add integration)
      POST /api/config/config_entries/options/flow {"handler": "<entry_id>"}  (change integration options)
    Supervisor API (HA app mode only): prefix the path with /supervisor, e.g.
      GET  /supervisor/addons, /supervisor/addons/<slug>/info, /supervisor/store, /supervisor/backups
      POST /supervisor/store/repositories {"repository": "<git url>"}, /supervisor/store/reload
      POST /supervisor/store/addons/<slug>/install, /supervisor/addons/<slug>/uninstall|start|stop|restart|update
      POST /supervisor/addons/<slug>/options {"auto_update": true}, /supervisor/backups/new/partial {"name", "addons": [...]}
      GET  /supervisor/backups/<slug>/download  (with save_to)"""
    if not path.startswith("/"):  # "@other.host" would send the token elsewhere
        raise ToolError("path must start with /")
    if path.startswith("/supervisor/"):
        if not os.environ.get("SUPERVISOR_TOKEN"):
            raise ToolError("Supervisor API is only reachable when running as an HA app")
        url = "http://supervisor" + path.removeprefix("/supervisor")
    else:
        url = URL + path
    async with httpx.AsyncClient(timeout=300) as c:  # installs/backups can be slow
        async with c.stream(method.upper(), url, headers=HEADERS, json=body) as r:
            if save_to and r.is_success:
                with open(save_to, "wb") as f:
                    async for chunk in r.aiter_bytes():
                        f.write(chunk)
                return f"{r.status_code}\nsaved {os.path.getsize(save_to)} bytes to {save_to}"
            await r.aread()
    kind = r.headers.get("content-type", "").split(";")[0]
    if r.is_success and kind in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        return Image(data=r.content, format=kind.removeprefix("image/"))
    return f"{r.status_code}\n{r.text}"


@tool
async def ha_ws(type: str, payload: dict | None = None, listen_seconds: float = 0) -> str:
    """Send one Home Assistant WebSocket command and return its result (JSON).
    For subscriptions set listen_seconds (max 300): returns the list of events received in that time, e.g.
    subscribe_events {event_type}, subscribe_trigger {trigger}, render_template {template}, logbook/event_stream.
    `type` is the command, `payload` its extra fields. Covers everything REST doesn't, e.g.:
      config/entity_registry/list | get | update {entity_id, name, area_id, disabled_by, new_entity_id...}
      config/device_registry/list | update {device_id, area_id, name_by_user}
      config/area_registry/list | create {name} | update | delete
      config/floor_registry/list, config/label_registry/list | create
      config_entries/get, config_entries/disable (adding integrations is REST, see ha_rest)
      lovelace/dashboards/list, lovelace/config {url_path}, lovelace/config/save {url_path, config}
      search/related {item_type, item_id}, get_services, get_config, system_health/info
      homeassistant/expose_entity {assistants, entity_ids, should_expose}
      supervisor/api {endpoint: "/addons", method: "get"}  (HA OS / Supervised only)"""
    return json.dumps(await _ws(type, payload, min(listen_seconds, 300)), ensure_ascii=False)


async def _ws(type: str, payload: dict | None = None, listen_seconds: float = 0):
    # ponytail: one connection per call; keep a persistent one if latency ever matters
    async with websockets.connect(WS_URL, max_size=None) as ws:
        await ws.recv()  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": TOKEN}))
        auth = json.loads(await ws.recv())
        if auth["type"] != "auth_ok":
            raise ToolError(f"auth failed: {auth}")
        await ws.send(json.dumps({"id": 1, "type": type, **(payload or {})}))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1 and msg["type"] == "result":
                if not msg["success"]:
                    raise ToolError(json.dumps(msg["error"]))
                break
        if not listen_seconds:
            return msg.get("result")
        events = []
        try:
            async with asyncio.timeout(listen_seconds):
                while True:
                    msg = json.loads(await ws.recv())
                    if msg["type"] == "event":
                        events.append(msg["event"])
        except TimeoutError:
            return events


@tool
async def ha_shell(command: str, timeout: int = 120) -> str:
    """Run a shell command in the HA MCP app container (Debian, Python 3.13 with httpx). Returns exit code and output.
    Use it for everything the APIs don't cover, above all files (all read-write):
      /homeassistant (configuration.yaml, custom_components, www, .storage), /app_configs, /local_apps, /share, /media, /ssl, /backup
    Before changing YAML, copy the file; afterwards run ha_rest POST /api/config/core/check_config, then reload or restart.
    Never edit /homeassistant/.storage while Core runs: it overwrites the files. Use ha_ws or ha_rest instead."""
    p = await asyncio.create_subprocess_shell(
        command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except TimeoutError:
        raise ToolError(f"timed out after {timeout}s, command killed")
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)  # also children left behind on timeout or cancel
        except ProcessLookupError:
            pass
    text = out.decode(errors="replace")
    if len(text) > 100_000:
        text = f"[{len(text) - 100_000} chars cut]\n" + text[-100_000:]
    return f"exit {p.returncode}\n{text}"


@tool
async def home_builder_summary() -> str:
    """Read the 3D house model of the Home Builder panel (custom integration `home_builder`).
    Returns JSON: floors → rooms (id, name, HA area_id, m², center [x,z]), openings (door/window/slidingDoor/garage,
    the room_ids on each side, bindings {contact, cover, lock}), devices (keypad/light/sensor/camera/generic, room_id,
    entity or keypad buttons), plus `unplaced_by_area`: HA entities of each drawn room's area not yet in the model
    ("_other" = areas without a drawn room). Coordinates are metres, plan [x, z], y up.
    Workflow to wire a house: 1) call this; 2) make sure every room has its area_id and every floor its ha_floor_id
    (set_room / set_floor), matching by name; 3) for each room, bind what is in its area: lights → light devices,
    door/window binary_sensors → openings of that room (contact), covers → windows (cover), locks → doors (lock),
    relays/switches → a keypad by the door (bind_keypad, or add_device kind keypad with buttons), temperature/humidity → sensor,
    cameras → camera; reuse existing unbound devices before adding new ones; 4) call home_builder_apply once with all ops.
    The user then only fine-tunes positions in the panel, which updates live."""
    return json.dumps(await _ws("home_builder/layout/summary"), ensure_ascii=False)


@tool
async def home_builder_apply(ops: list[dict]) -> str:
    """Apply edits to the Home Builder 3D house, all-or-nothing (if one op is invalid nothing changes and the error names it).
    Entities are validated against Home Assistant. Ops:
      {"op": "set_floor", "floor_id", "ha_floor_id"}            link a drawn floor to an HA floor (null to unlink)
      {"op": "set_room", "room_id", "area_id"?, "name"?}         link a room to an HA area / rename it
      {"op": "bind_opening", "opening_id", "contact"?, "cover"?, "lock"?}
                       contact = binary_sensor door/window/garage_door/opening, cover = cover.*, lock = lock.*; null unbinds
      {"op": "bind_device", "device_id", "entity"}               light/sensor/camera/generic device ↔ entity (null unbinds)
      {"op": "bind_keypad", "device_id", "buttons": [{"entity", "label"?}, ...]}   replaces all keys (1-12)
      {"op": "add_device", "room_id", "kind", "entity"? | "buttons"?}
                       kind: light | keypad | sensor | camera | generic. Placed automatically and realistically:
                       light on the ceiling centre, keypad on the wall beside the room's door at 1.1 m, sensor on a wall
                       at 1.6 m, camera in a corner looking at the room. Optional "position" [x,y,z] / "rotation_y" override.
      {"op": "move_device", "device_id", "position"?, "rotation_y"?}
      {"op": "remove_device", "device_id"}
    Returns per-op results (add_device returns the new id). Open panels refresh live; the user can undo with Ctrl+Z."""
    return json.dumps(await _ws("home_builder/layout/apply", {"ops": ops}), ensure_ascii=False)


def require_bearer(app, secret: str):
    """ASGI wrapper: answer 401 unless the request carries "Authorization: Bearer <secret>"."""
    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            scheme, _, key = dict(scope["headers"]).get(b"authorization", b"").partition(b" ")
            if scheme.lower() != b"bearer" or not hmac.compare_digest(key.strip(), secret.encode()):
                await send({"type": "http.response.start", "status": 401, "headers": [(b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await app(scope, receive, send)
    return guarded


if __name__ == "__main__":
    opts_file = "/data/options.json"  # HA app options
    opts = json.load(open(opts_file)) if os.path.exists(opts_file) else {}
    secret = opts.get("secret") or os.environ.get("MCP_SECRET")
    if not secret and not os.environ.get("SUPERVISOR_TOKEN"):
        mcp.run()  # stdio, for local MCP clients
        sys.exit()
    if len(secret or "") < 32:
        sys.exit("set a secret of at least 32 chars: anyone who has it controls your home")
    app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, host="0.0.0.0")
    uvicorn.run(require_bearer(app, secret), host="0.0.0.0", port=int(os.environ.get("PORT", 8099)))
