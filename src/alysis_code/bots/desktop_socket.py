"""Push read-only RFB bytes from one owner-bound display, independent of viewer RTT."""

import asyncio
import base64
import hmac
import re
import time
from contextlib import suppress
from uuid import uuid4

from starlette.routing import WebSocketRoute, get_route_path
from starlette.websockets import WebSocketDisconnect

from .desktop_rfb import MAX_INPUT, MAX_OUTPUT

DISPLAY_PATH = re.compile(r"/v1/bots/[a-f0-9]{32}/computer/display/[a-f0-9]{32}")


def install_display_socket(app, settings, store, computers):
    async def display(socket):
        token = socket.headers.get("authorization", "").encode()
        if (
            not settings.token
            or not hmac.compare_digest(token, ("Bearer " + settings.token).encode())
            or not DISPLAY_PATH.fullmatch(get_route_path(socket.scope))
        ):
            await socket.close(code=1008)
            return
        bot, session = socket.path_params["bot_id"], socket.path_params["session"]
        client = uuid4().hex
        sequence = 0
        allowed = getattr(socket.state, "display_allowed", None)
        incoming = None
        opened = False

        def exchange(action, sequence, data=b""):
            packet = {
                "client_id": client,
                "sequence": sequence,
                "action": action,
                "data": base64.b64encode(data).decode(),
            }
            reply = computers.live_display(settings.owner, bot, session, packet)
            pixels = base64.b64decode(reply["data"], validate=True)
            if reply["sequence"] != sequence or len(pixels) > MAX_OUTPUT:
                raise ValueError("Unexpected display sequence.")
            return pixels, reply.get("duplex") is True

        async def check_access():
            if allowed and not await asyncio.to_thread(allowed):
                raise ValueError("Display access ended.")

        def viewer_bytes(message):
            data = message.get("bytes")
            if data is None or len(data) > MAX_INPUT:
                raise ValueError("Invalid display message.")
            return data

        async def read_screen():
            sequence = 0
            last_sent = time.monotonic()
            while True:
                sequence += 1
                pixels, _ = await asyncio.to_thread(exchange, "read", sequence)
                await check_access()
                if pixels or time.monotonic() - last_sent >= 1:
                    await socket.send_bytes(pixels)
                    last_sent = time.monotonic()

        async def write_viewer():
            sequence = 0
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                data = viewer_bytes(message)
                if data:
                    await check_access()
                    sequence += 1
                    await asyncio.to_thread(exchange, "write", sequence, data)

        try:
            await asyncio.to_thread(store.bot, settings.owner, bot)
            pixels, duplex = await asyncio.to_thread(exchange, "open", 0)
            opened = True
            await check_access()
            await socket.accept()
            if duplex:
                await socket.send_bytes(pixels)
                pumps = [asyncio.create_task(read_screen()), asyncio.create_task(write_viewer())]
                try:
                    completed, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                    for task in completed:
                        task.result()
                finally:
                    for task in pumps:
                        task.cancel()
                    await asyncio.gather(*pumps, return_exceptions=True)
                return
            # Already-running guests may support only ordered exchanges.
            incoming = asyncio.create_task(socket.receive())
            last_sent = 0.0
            while True:
                await check_access()
                if pixels or time.monotonic() - last_sent >= 1:
                    await socket.send_bytes(pixels)
                    last_sent = time.monotonic()
                data = b""
                if incoming.done():
                    message = incoming.result()
                    if message["type"] == "websocket.disconnect":
                        return
                    data = viewer_bytes(message)
                    incoming = asyncio.create_task(socket.receive())
                sequence += 1
                pixels, _ = await asyncio.to_thread(exchange, "exchange", sequence, data)
        except (WebSocketDisconnect, OSError):
            return
        except Exception:
            with suppress(WebSocketDisconnect, RuntimeError, OSError):
                await socket.close(code=1008)
        finally:
            if incoming is not None:
                incoming.cancel()
                with suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError, OSError):
                    await incoming
            if opened:
                with suppress(Exception):
                    await asyncio.to_thread(exchange, "close", sequence + 1)

    # This route authenticates the upgrade itself. HTTP routes use the FastAPI dependency.
    app.router.routes.append(
        WebSocketRoute("/v1/bots/{bot_id}/computer/display/{session}", display)
    )
