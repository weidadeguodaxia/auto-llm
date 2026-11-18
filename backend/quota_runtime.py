"""Managed Responses quota lifecycle; no request bodies or credentials in the ledger."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import uuid

import anyio
from fastapi import HTTPException

from backend import quota_pricing
from backend.proxy import ProxyError
from backend.quota import QuotaError


def _unavailable():
    return HTTPException(503, {"code": "quota_unavailable", "message": "额度服务不可用"})


def _rejection(error):
    message = {"quota_exceeded": "虚拟 Key 额度已用尽", "quota_pending": "虚拟 Key 有请求待核账"}
    detail = {"code": error.code, "message": message.get(error.code, "额度检查未通过")}
    if error.detail is not None:
        detail["detail"] = error.detail
        if error.code == "quota_exceeded":
            periods = [f"{w['period']} 至 {datetime.fromtimestamp(w['expires_at'], timezone.utc):%Y-%m-%d %H:%M UTC}"
                       for w in error.detail['windows']]
            detail['message'] += '：' + '；'.join(periods)
    return HTTPException(error.status, detail)


async def _write(operation):
    # _run_connected uses Task.cancel(), not just AnyIO cancel scopes. A SQLite
    # commit in a worker cannot be cancelled: join it before relinquishing ownership.
    with anyio.CancelScope(shield=True):
        task = asyncio.create_task(asyncio.to_thread(operation))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        result = task.result()
        if cancelled:
            raise asyncio.CancelledError
        return result


class RequestQuota:
    @classmethod
    def check(cls, usage_store, quota_store, key_id, request_id=None):
        """Snapshot activation at authentication, not the optional statistics price snapshot."""
        try:
            usage = usage_store()
            active = quota_pricing.enabled(usage.path)
            if active is False:
                return None
            if active is not True:
                raise _unavailable()
            ledger = quota_store()
            ledger.check(key_id)
        except QuotaError as error:
            raise _rejection(error) from None
        except Exception:
            raise _unavailable() from None
        return cls(usage, ledger, key_id, request_id or uuid.uuid4().hex)

    def __init__(self, usage, ledger, key_id, request_id):
        self.usage, self.ledger = usage, ledger
        self.key_id, self.request_id = key_id, request_id
        self.rate = None
        self.amount = None  # None is unknown. Zero is a valid, known charge.
        self.admitted = False

    async def admit(self, body):
        def prepare():
            try:
                document = quota_pricing.pricing_document(self.usage)
                self.rate = quota_pricing.quote(document, body['model'], body)
                self.ledger.admit(self.key_id, self.request_id)
                self.amount = Decimal(0)  # Cancellation while SQLite commits: not sent yet.
                self.admitted = True
            except quota_pricing.QuotaPriceError as error:
                raise HTTPException(503, {"code": "quota_price_unavailable", "message": str(error)}) from None
            except QuotaError as error:
                raise _rejection(error) from None
            except Exception:
                raise _unavailable() from None
        await _write(prepare)
        self.amount = None  # Next operation is the non-replayed HTTP send.

    def rejected(self):
        self.amount = Decimal(0)

    def terminal(self, upstream_response):
        # Only validated Responses terminal bodies reach here, before public-model rewriting.
        try:
            self.amount = quota_pricing.charge(self.rate, upstream_response)
        except quota_pricing.QuotaPriceError:
            self.amount = None

    async def finish(self):
        if not self.admitted:
            return

        def finalize():
            try:
                if self.amount is None:
                    self.ledger.pending(self.request_id)
                else:
                    try:
                        self.ledger.settle(self.request_id, self.amount)
                    except Exception:
                        # If the commit was ambiguous, pending() never reopens a
                        # settled row. Otherwise block the key until reconciliation.
                        self.ledger.pending(self.request_id)
                        self.admitted = False
                        raise
                self.admitted = False
            except Exception:
                self.ledger.hold(self.key_id, self.request_id)
                # Never acknowledge completion after a failed write. The durable
                # admission remains recoverable even if cleanup also fails.
                raise ProxyError(503, "quota_unavailable") from None
        await _write(finalize)
