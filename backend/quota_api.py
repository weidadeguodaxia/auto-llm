"""Managed-only quota configuration. No usage payloads or key values returned."""
from contextlib import contextmanager
from decimal import Decimal
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from backend import quota_pricing as pricing
from backend.access_runtime import mapping_upstream
from backend.access_store import AccessStoreError
from backend.quota import QuotaError
from backend.price_feed import display_prices


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Plan(Input):
    name: str = Field(min_length=1, max_length=80)
    limit_5h_usd: Decimal = Field(gt=0)
    limit_7d_usd: Decimal = Field(gt=0)


class Selection(Input):
    plan_id: str | None


class Reset(Input):
    reason: str = Field(min_length=1, max_length=300)
    period: Literal['5h', '7d']

class ResetAll(Input):
    confirm: StrictBool

class ResetByPlan(ResetAll):
    plan_id: str | None


class Reconciliation(Input):
    request_id: str = Field(min_length=1, max_length=128)
    amount_usd: Decimal = Field(ge=0)
    reason: str = Field(min_length=1, max_length=300)


class FreeReconciliation(Input):
    request_ids: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(min_length=1)


RateValue = Annotated[Decimal, Field(ge=0, le=1000000, decimal_places=6)]


class TextRate(Input):
    input: RateValue
    cached_input: RateValue | None
    cache_write: RateValue | None = None
    output: RateValue


class Rate(TextRate):
    priority: TextRate | None = None


class Enable(Input):
    confirm: StrictBool


@contextmanager
def errors():
    try:
        yield
    except QuotaError as error:
        messages = {'quota_plan_protected': '默认套餐或仍被虚拟 Key 使用的套餐不可删除',
                    'quota_request_conflict': '请求状态或已结算金额不一致，请刷新后核对',
                    'quota_invalid': '额度、金额或其他参数无效', 'quota_request_not_found': '该 Key 下没有此请求',
                    'quota_plan_not_found': '套餐不存在或已删除'}
        raise HTTPException(error.status, {'code': error.code, 'message': messages.get(error.code, '额度存储暂不可用')}) from None
    except pricing.QuotaPriceError as error:
        raise HTTPException(422, str(error)) from None
    except (AccessStoreError, sqlite3.Error, OSError):
        raise HTTPException(503, '额度或授权存储暂不可用') from None


def own_quota(usage_store, quota_store, key_id):
    from backend.quota_runtime import codex_headers
    with errors():
        if not pricing.enabled(usage_store().path):
            return {'enabled': False, 'windows': {}}, {}
        status = quota_store().status(key_id)
        windows = status['windows']
        blocked = False
        for window in windows.values():
            limit, used = Decimal(window['limit_usd']), Decimal(window['used_usd'])
            remaining = max(Decimal(0), limit - used)
            blocked |= remaining == 0
            window.update(remaining_usd=str(remaining), remaining_percent=float(100 * remaining / limit))
        return {'enabled': True, 'currency': 'USD', 'blocked': blocked, 'windows': windows,
                'inflight_count': status['inflight_count'], 'pending_count': status['pending_count']}, codex_headers(windows)


def build_router(main):
    router = APIRouter(prefix='/api/quota', dependencies=[Depends(main.require_managed_admin)])

    def keys():
        # Do not call public_snapshot(), which reveals each key to produce its suffix.
        return {k['id']: k for k in main._access_store().snapshot()['virtual_keys']}

    def existing(key_id):
        if key_id not in keys():
            raise HTTPException(404, '虚拟 Key 不存在')
        return main._quota_store()

    def coverage(doc, key_rows):
        config, _ = main._config_snapshot()
        active_policies = {k['policy_id'] for k in key_rows.values() if k['enabled'] and k['auto_enabled']}
        automatic = {mid for p in config.policies if p.id in active_policies for mid in p.allowed_models}
        mapped = {m.id: {mapping_upstream(m, effort) for effort in m.upstream_efforts or (None,)}
                  for m in config.models if m.enabled and m.upstream}
        targets = {name for names in mapped.values() for name in names}
        required = {name for mid in automatic for name in mapped.get(mid, ())}

        def rate_for(model):
            try:
                return pricing.model_rate(doc, model, allow_reference=True)
            except pricing.QuotaPriceError:
                return None

        missing, reference_models = set(), set()
        for model in targets:
            rate = rate_for(model)
            if rate is None:
                missing.add(model)
            elif 'reference_model' in rate:
                reference_models.add(rate['reference_model'])
        has_usable_rate = bool(targets - missing)
        if not targets:
            # A bundled reference catalog by itself is not a configured target.
            has_usable_rate = any(rate_for(model) for section in ('models', 'image_models', 'contract_rates')
                                  for model in doc.get(section, {}))
        return has_usable_rate, missing, required & missing, reference_models

    @router.get('')
    def configuration():
        with errors(), main._access_config_lock:
            usage, store = main._usage_store(), main._quota_store()
            rows = keys()
            official = display_prices(pricing.pricing_document(usage))
            has_usable_rate, missing, required_missing, reference_models = coverage(official, rows)
            return {'official_prices': {k: official.get(k, {} if k.endswith('models') else None) for k in (
                        'synced_at', 'collected_at', 'version', 'models', 'long_context_models', 'image_models', 'image_price_note',
                        'fast_models', 'fast_long_context_models', 'fast_collected_at')},
                    'enabled': pricing.enabled(usage.path), 'missing_models': sorted(missing),
                    'reference_priced_models': sorted(reference_models),
                    'has_usable_rate': has_usable_rate, 'unsupported_billing_models': [],
                    'required_missing_models': sorted(required_missing), 'plans': store.plans(),
                    'keys': [{**store.status(k), 'key_name': v['name']} for k, v in rows.items()], 'rates': pricing.rates(usage)}

    @router.get('/reference-prices')
    def reference_prices():
        from backend.reference_prices import catalog
        try:
            return catalog()
        except (OSError, ValueError):
            raise HTTPException(503, '参考价格目录不可用') from None

    @router.post('/enable')
    def enable(payload: Enable):
        if not payload.confirm:
            raise HTTPException(422, '必须明确确认启用全体虚拟 Key 限额')
        with errors(), main._access_config_lock:
            usage = main._usage_store()
            doc = pricing.pricing_document(usage)
            has_usable_rate, _, required_missing, _ = coverage(doc, keys())
            if not has_usable_rate or required_missing:
                raise HTTPException(409, '请先配置可用模型和已启用自动优选策略全部候选模型的费率')
            usage.writer.run(lambda db: db.execute('INSERT INTO quota_settings(id,enabled) VALUES(1,1) '
                                                    'ON CONFLICT(id) DO UPDATE SET enabled=1').rowcount)
            return {'enabled': True}

    @router.post('/plans')
    def create_plan(payload: Plan):
        with errors():
            return main._quota_store().save_plan(None, **payload.model_dump())

    @router.put('/plans/{plan_id}')
    def edit_plan(plan_id: str, payload: Plan):
        with errors():
            return main._quota_store().save_plan(plan_id, **payload.model_dump())

    @router.delete('/plans/{plan_id}')
    def remove_plan(plan_id: str):
        with errors(), main._access_config_lock:
            main._quota_store().delete_plan(plan_id, live_key_ids=set(keys()))
            return {'ok': True}

    @router.put('/keys/{key_id}/plan')
    def assign(key_id: str, payload: Selection):
        with errors(), main._access_config_lock:
            return existing(key_id).assign(key_id, payload.plan_id)

    @router.post('/keys/{key_id}/reset')
    def reset(key_id: str, payload: Reset):
        with errors():
            return existing(key_id).reset(key_id, payload.period, payload.reason, 'managed-admin')

    @router.post('/keys/{key_id}/reset-all')
    def reset_key_all(key_id: str, payload: ResetAll):
        if not payload.confirm:
            raise HTTPException(422, '必须确认重置额度')
        with errors(), main._access_config_lock:
            return existing(key_id).reset_keys([key_id], '管理员重置凭证额度', 'managed-admin')

    @router.post('/reset-all')
    def reset_all(payload: ResetByPlan):
        if not payload.confirm:
            raise HTTPException(422, '必须确认重置额度')
        with errors(), main._access_config_lock:
            return main._quota_store().reset_keys(keys(), '管理员批量重置凭证额度', 'managed-admin',
                                                  plan_id=payload.plan_id)

    @router.get('/keys/{key_id}/audit')
    def audit(key_id: str):
        with errors():
            return {'events': existing(key_id).audit(key_id)}

    @router.get('/keys/{key_id}/pending')
    def pending(key_id: str):
        with errors():
            return {'requests': existing(key_id).list_pending(key_id)}

    @router.post('/keys/{key_id}/reconcile')
    def reconcile(key_id: str, payload: Reconciliation):
        with errors():
            return existing(key_id).reconcile(payload.request_id, payload.amount_usd, payload.reason, 'managed-admin', key_id=key_id)

    @router.post('/keys/{key_id}/reconcile-free')
    def reconcile_free(key_id: str, payload: FreeReconciliation):
        with errors():
            return existing(key_id).reconcile_free(key_id, payload.request_ids, 'managed-admin')

    @router.put('/rates/{model:path}')
    def set_rate(model: str, payload: Rate):
        with errors(), main._access_config_lock:
            pricing.set_rate(main._usage_store(), model, payload.model_dump(exclude_unset=True))
            return {'ok': True}

    @router.delete('/rates/{model:path}')
    def delete_rate(model: str):
        with errors(), main._access_config_lock:
            pricing.set_rate(main._usage_store(), model, None)
            return {'ok': True}

    return router
