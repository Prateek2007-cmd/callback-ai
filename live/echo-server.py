#!/usr/bin/env python3
"""Temporary echo WebSocket server for Luffy Call live-relay testing ONLY.

Listens on 127.0.0.1:8092. Echoes every text/binary message back unchanged.
Logs the request path Caddy forwards (proves whether handle_path stripped
/luffy-call/live -> /). NOT the real live voice server - stop it when done.
"""
import asyncio
import logging
import sys

import websockets

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")


async def handler(ws):
    logging.info("conn path=%s headers-auth=%s", ws.request.path,
                 "present" if "authorization" in ws.request.headers else "absent")
    try:
        async for msg in ws:
            kind = "text" if isinstance(msg, str) else f"binary:{len(msg)}B"
            logging.info("recv %s", kind)
            await ws.send(msg)
    except websockets.ConnectionClosed as e:
        logging.info("closed %s", e)


async def main():
    async with websockets.serve(handler, "127.0.0.1", 8092):
        logging.info("echo server listening on 127.0.0.1:8092")
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
