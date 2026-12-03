"""Managed Responses quota lifecycle; no request bodies or credentials in the ledger."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import uuid
import time

import anyio
from fastapi import HTTPException

from backend import quota_pricing
from backend.proxy import ProxyError
from backend.quota import QuotaError


def _unavailable():
    return HTTPException(503, {"code": "quota_unavailable", "message": "额度服务不可用"})


def codex_headers(windows):
    headers = {}
    for period, window in windows.items():
        name, minutes = ('primary', 300) if period == '5h' else ('secondary', 10080)
        pct = min(Decimal(100), Decimal(window['used_usd']) * 100 / Decimal(window['limit_usd']))
        prefix = 'x-codex-' + name
        headers[prefix + '-used-percent'] = str(round(pct, 6))
        headers[prefix + '-window-minutes'] = str(minutes)
        if window['expires_at'] is not None:
            headers[prefix + '-reset-at'] = str(window['expires_at'])
    return headers


def _rejection(error):
    headers = {}
    message = {"quota_exceeded": "虚拟 Key 额度已用尽"}
    detail = {"code": error.code, "message": message.get(error.code, "额度检查未通过")}
    if error.detail is not None:
        detail["detail"] = error.detail
        if error.code == "quota_exceeded":
            periods = [f"{w['period']} 至 {datetime.fromtimestamp(w['expires_at'], timezone.utc):%Y-%m-%d %H:%M UTC}"
                       for w in error.detail['windows']]
            detail['message'] += '：' + '；'.join(periods)
            exhausted = {w['period']: w for w in error.detail['windows']}
            headers = codex_headers(exhausted)
            headers['Retry-After'] = str(max(1, max(w['expires_at'] for w in exhausted.values()) - int(time.time())))
    return HTTPException(error.status, detail, headers=headers)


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
    def check(cls, usage_store, quota_store, key_id, request_id=None, image_generation=False):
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
        return cls(usage, ledger, key_id, request_id or uuid.uuid4().hex, image_generation=image_generation)

    def __init__(self, usage, ledger, key_id, request_id, *, image_generation=False):
        self.usage, self.ledger = usage, ledger
        self.image_generation = image_generation
        self.key_id, self.request_id = key_id, request_id
        self.rate = None
        self.amount = None  # None is unknown. Zero is a valid, known charge.
        self.admitted = False
        self.headers = {}
        self.saw_search = False

    async def settled_headers(self):
        try:
            status = await anyio.to_thread.run_sync(self.ledger.status, self.key_id)
            return codex_headers(status['windows'])
        except QuotaError:
            return {}  # Optional display must never turn a completed response into a retry.

    async def admit(self, body):
        def prepare():
            try:
                document = quota_pricing.pricing_document(self.usage)
                self.rate = quota_pricing.quote(document, body['model'], body, allow_reference=True)
                if self.image_generation and self.rate.get('kind') != 'image':
                    raise quota_pricing.QuotaPriceError('独立生图接口需要图像模型费率，不能按文本价格结算')
                windows = self.ledger.admit(self.key_id, self.request_id)
                self.amount = Decimal(0)  # Cancellation while SQLite commits: not sent yet.
                self.admitted = True
                self.headers = codex_headers(windows)
            except quota_pricing.UnsupportedMedia as error:
                raise HTTPException(400, {"code": "unsupported_input_modality", "message": str(error)}) from None
            except quota_pricing.QuotaPriceError as error:
                raise HTTPException(422, {"code": "quota_price_unavailable", "message": str(error)}) from None
            except QuotaError as error:
                raise _rejection(error) from None
            except Exception:
                raise _unavailable() from None
        await _write(prepare)
        self.amount = None  # Next operation is the non-replayed HTTP send.

    def waive(self):
        # Customer quota policy, not a claim about the provider invoice.
        self.amount = Decimal(0)

    def terminal(self, upstream_response):
        # Only validated Responses terminal bodies reach here, before public-model rewriting.
        if upstream_response.get('status') in ('failed', 'cancelled') or upstream_response.get('error') is not None:
            self.waive()
            return
        try:
            self.amount = quota_pricing.charge(self.rate, upstream_response, saw_search=self.saw_search)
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
                        # settled row. Otherwise preserve the discrepancy for reconciliation.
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
