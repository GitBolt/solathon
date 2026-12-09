"""Stream live Solana Devnet slot notifications over multiplexed WebSockets."""

from __future__ import annotations

import asyncio
import os

from solathon import AsyncWebSocketClient

RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.devnet.solana.com")


async def main() -> None:
    async with AsyncWebSocketClient(RPC_URL) as ws:
        async with await ws.slot_subscribe() as slots:
            for i in range(3):
                event = await slots.recv(timeout=15.0)
                print(
                    f"[{i + 1}/3] slot={event['slot']} parent={event['parent']} root={event['root']}"
                )


if __name__ == "__main__":
    asyncio.run(main())
