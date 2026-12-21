"""Tiny in-process pub/sub for pushing order status changes to connected browsers (SSE).

Single-instance by design; swap for Redis pub/sub or Postgres LISTEN/NOTIFY to scale out.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict

from . import commerce as C

log = logging.getLogger("twiggy.events")
_subscribers: dict[int, set[asyncio.Queue]] = defaultdict(set)


def subscribe(user_id: int) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    _subscribers[user_id].add(q)
    return q


def unsubscribe(user_id: int, q: asyncio.Queue) -> None:
    _subscribers[user_id].discard(q)


def publish(user_id: int, event: dict) -> None:
    for q in list(_subscribers.get(user_id, ())):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


async def simulator_loop(interval: float = 1.0) -> None:
    """Drive the order lifecycle forward and push every transition to subscribers."""
    while True:
        try:
            changed = await asyncio.to_thread(C.advance_active_orders)
            for uid, order in changed:
                publish(uid, {"type": "order_update", "order": order.model_dump()})
        except Exception:  # keep ticking
            log.exception("simulator tick failed")
        await asyncio.sleep(interval)
