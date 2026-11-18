"""Image cost reporting; synthetic prices, responses and temporary statistics only."""
from copy import deepcopy
import json
import time
from unittest import TestCase
from unittest.mock import patch

import httpx

from backend.test_access_api import AccessApiFixture, main
from backend.test_streaming_api import SyntheticStream
from backend.usage import UsageCapture, UsageStore


IMAGE = "up-a-sol"
TEXT = "up-a-luna"
DOC = {
    "version": "fixture",
    "models": {TEXT: {"input": 3, "cached_input": 1, "output": 5}},
    "image_models": {IMAGE: {"text": {"input": 2, "cached_input": 1, "output": 4},
                             "image": {"input": 10, "cached_input": 3, "output": 20}}},
}
TOOLS = [{"type": "image_generation", "model": IMAGE}]
PROMPT = "sensitive-fixture-prompt"
PIXELS = "sensitive-fixture-image"


def image_usage():
    return {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5, "cached_tokens": 0,
            "input_tokens_details": {"text_tokens": 1, "image_tokens": 1},
            "output_tokens_details": {"text_tokens": 0, "image_tokens": 3}}


def terminal(tool=False):
    response = {"id": "synthetic", "model": "public-alias", "status": "completed", "object": "response",
                "usage": image_usage(), "output": []}
    if tool:
        response.update(usage={"input_tokens": 4, "output_tokens": 2, "input_tokens_details": {"cached_tokens": 1}},
                        tools=deepcopy(TOOLS), tool_usage={"image_gen": image_usage()},
                        output=[{"type": "image_generation_call", "status": "completed", "result": PIXELS}])
    return response


def capture(model, **options):
    cap = UsageCapture({}, {"name": "test", "id": "test"})
    cap.price_snapshot = deepcopy(DOC)
    cap.fields.update(upstream_model=model, requested_model="public-alias")
    cap.outbound({"model": model, "input": PROMPT, **options})
    return cap


class ImageCaptureTests(TestCase):
    def test_only_a_quoted_terminal_is_priced_and_payload_is_not_retained(self):
        for tool, model in [(False, IMAGE + "-2026-11-18"), (True, TEXT)]:
            for stream in (False, True):
                with self.subTest(tool=tool, stream=stream):
                    cap = capture(model, tools=TOOLS if tool else [])
                    cap.fields["request_type"] = "stream" if stream else "sync"
                    self.assertNotIn(PROMPT, repr(vars(cap)))
                    response = terminal(tool)
                    cap.event({"type": "response.in_progress", "response": {**response, "status": "in_progress"}})
                    self.assertIsNone(cap.fields["cost_usd"])
                    # Neither a later catalog update nor response.model can change the pinned rate.
                    cap.price_snapshot["image_models"][IMAGE]["image"]["output"] = 900
                    cap.event({"type": "response.completed", "response": response} if stream else response)
                    self.assertEqual(cap.fields["cost_usd"], (92 if tool else 72) / 1_000_000)
                    self.assertEqual(cap.finish()["price_version"], "fixture")
                    self.assertNotIn(PIXELS, repr(vars(cap)))

    def test_no_partial_estimate_when_quote_or_terminal_usage_is_ambiguous(self):
        for model, options, response in (
            (IMAGE, {}, {**terminal(), "usage": {"input_tokens": 2, "output_tokens": 3}}),
            (IMAGE, {}, {**terminal(), "svg_usage": {"extra": 1}}),
            (TEXT, {"tools": TOOLS}, {**terminal(True), "tool_usage": {}}),
            (TEXT, {"tools": TOOLS}, {**terminal(True), "svg_usage": {"extra": 1}}),
            (TEXT, {"tools": [{"type": "image_generation"}]}, terminal(True)),
        ):
            with self.subTest(model=model, options=options):
                cap = capture(model, **options)
                cap.event(response)
                self.assertIsNone(cap.finish()["cost_usd"])
        cap = capture(IMAGE)
        cap.event({"type": "response.in_progress", "response": {**terminal(), "status": "in_progress"}})
        self.assertIsNone(cap.finish()["cost_usd"])

    def test_zero_is_distinct_from_unknown_and_contract_is_not_an_official_price(self):
        cap = capture(IMAGE)
        cap.event({**terminal(), "usage": {"input_tokens": 0, "output_tokens": 0}})
        self.assertEqual(cap.finish()["cost_usd"], 0)
        cap = capture(TEXT)
        cap.price_snapshot["contract_rates"] = {"other": DOC["models"][TEXT]}
        with patch("backend.quota_pricing.quote") as quote:
            cap.fields["upstream_model"] = "other"
            cap.outbound({"model": "other", "tools": TOOLS})
            cap.event(terminal(True))
        quote.assert_not_called()
        self.assertIsNone(cap.finish()["cost_usd"])
        self.assertIn("主模型官方", cap.fields["cost_note"])


class ImageCaptureApiTests(AccessApiFixture):
    async def test_mapped_model_cost_reaches_statistics_without_payload(self):
        store = UsageStore(self.directory / "usage.sqlite3")
        self.addCleanup(store.close)
        self.stack.enter_context(patch.object(main, "_usage_store", return_value=store))
        store.save_prices(DOC)
        key = await self.make_key()
        for stream in (False, True):
            result = await self.post(key["api_key"], {"model": "auto-luna", "input": PROMPT, "tools": TOOLS,
                                                       "stream": stream})
            self.assertEqual(result.status_code, 200, result.text)
            if not stream:
                self.assertEqual(result.json()["model"], "auto-luna")
        data = store.query(start=0, end=time.time())
        self.assertCountEqual([(r["upstream_model"], r["request_type"], r["cost_usd"]) for r in data["records"]],
                              [(TEXT, "sync", 0.000092), (TEXT, "stream", 0.000092)])
        self.assertEqual(data["stats"]["unpriced"], 0)
        for path in store.path.parent.glob("usage.sqlite3*"):
            raw = path.read_bytes()
            for private in (PROMPT, PIXELS):
                self.assertNotIn(private.encode(), raw)

    def upstream(self, request):
        body = json.loads(request.content)
        self.assertEqual(body["model"], TEXT)
        response = {**terminal(True), "model": TEXT}
        if body.get("stream"):
            async def chunks():
                event = {"type": "response.completed", "response": response}
                yield f"data: {json.dumps(event)}\n\n".encode()
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SyntheticStream(chunks))
        return httpx.Response(200, json=response)
