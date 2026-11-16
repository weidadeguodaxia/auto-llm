"""Bounded admission and transport pooling without shared cookies or credentials."""
from __future__ import annotations

import asyncio
import math
import os

import httpx


def integer_setting(name, default, *, minimum=1):
    try:
        value = int(os.environ.get(name, default))
        if value < minimum:
            raise ValueError
        return value
    except (TypeError, ValueError, OverflowError):
        raise RuntimeError(f'{name} must be an integer >= {minimum}') from None


def seconds_setting(name, default):
    try:
        value = float(os.environ.get(name, default))
        if not math.isfinite(value) or value < 0:
            raise ValueError
        return value
    except (TypeError, ValueError, OverflowError):
        raise RuntimeError(f'{name} must be finite and nonnegative') from None


class AdmissionBusy(Exception):
    pass


class Admission:
    def __init__(self, capacity, *, waiting=512, timeout=5, slots=None):
        if type(capacity) is not int or capacity < 1 or type(waiting) is not int or waiting < 0 or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Invalid admission settings")
        self.capacity, self.waiting, self.timeout = capacity, waiting, timeout
        self.slots = slots if slots is not None else asyncio.Semaphore(capacity)
        self.queued = self.rejected = 0

    async def acquire(self):
        if not self.slots.locked():
            await self.slots.acquire()
            return
        if self.queued >= self.waiting or self.timeout <= 0:
            self.rejected += 1
            raise AdmissionBusy()
        self.queued += 1
        try:
            async with asyncio.timeout(self.timeout):
                await self.slots.acquire()
        except TimeoutError:
            self.rejected += 1
            raise AdmissionBusy() from None
        finally:
            self.queued -= 1

    def release(self):
        self.slots.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *args):
        self.release()

    def status(self):
        return {'limit': self.capacity, 'active': self.capacity-self.slots._value,
                'queued': self.queued, 'queue_limit': self.waiting,
                'queue_timeout_seconds': self.timeout, 'rejected': self.rejected}


class BorrowedTransport(httpx.AsyncBaseTransport):
    def __init__(self, transport):
        self.transport = transport

    async def handle_async_request(self, request):
        return await self.transport.handle_async_request(request)

    async def aclose(self):
        pass  # Response/client closes per request; the lifespan owns the socket pool.


class TransportPool:
    def __init__(self, capacity):
        self.capacity = capacity
        self.keepalive_connections = min(capacity, integer_setting(
            "AUTO_LLM_HTTP_MAX_KEEPALIVE_CONNECTIONS", 64, minimum=0))
        self.keepalive_expiry = seconds_setting("AUTO_LLM_HTTP_KEEPALIVE_EXPIRY_SECONDS", 30)
        self._transport = None

    def borrow(self, ssl_context):
        if self._transport is None:
            self._transport = httpx.AsyncHTTPTransport(verify=ssl_context(), trust_env=False, retries=0,
                limits=httpx.Limits(max_connections=self.capacity,
                                   max_keepalive_connections=self.keepalive_connections,
                                   keepalive_expiry=self.keepalive_expiry))
        return BorrowedTransport(self._transport)

    async def aclose(self):
        transport, self._transport = self._transport, None
        if transport is not None:
            await transport.aclose()
