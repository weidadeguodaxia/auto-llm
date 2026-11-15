#!/usr/bin/env python3
"""Summarize a captured Codex picker observation offline, without exposing raw values."""
import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sys


EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
SOURCES = {"affected_window", "isolated_probe", "offline_fixture"}


def boolean(value):
    return value if type(value) is bool else None


def result(value):
    if not isinstance(value, dict) or "error" in value:
        return {}
    value = value.get("result", value)
    return value if isinstance(value, dict) else {}


def summarize(capture):
    """Only allowlisted enums, booleans, counts and per-report HMAC references leave here.

    The random HMAC key is not saved. References match within one report only;
    even a secret put into a model ID, display name or provider ID is not echoed.
    This observes supplied lists; it does not implement or guess the desktop filter.
    """
    if not isinstance(capture, dict):
        raise ValueError("invalid_capture")
    salt = secrets.token_bytes(32)

    def ref(value):
        if not isinstance(value, str) or not value:
            return None
        return hmac.new(salt, value.encode(), hashlib.sha256).hexdigest()[:24]

    def effort(value):
        return value if isinstance(value, str) and value in EFFORTS else None

    def models(value, *, native=False, has_more=False):
        if not isinstance(value, list):
            return {"captured": False}
        rows = []
        for item in value:
            item = item if isinstance(item, dict) else {}
            levels = item.get("supported_reasoning_levels" if native else "supportedReasoningEfforts")
            levels = levels if isinstance(levels, list) else []
            visibility = item.get("visibility")
            rows.append({
                "model_ref": ref(item.get("slug" if native else "id")),
                "display_name_ref": ref(item.get("display_name" if native else "displayName")),
                "visibility": visibility if isinstance(visibility, str) and visibility in {"list", "hide", "hidden"} else None,
                "hidden": boolean(item.get("hidden")),
                "is_default": boolean(item.get("isDefault")),
                "efforts": [e for level in levels if isinstance(level, dict)
                            if (e := effort(level.get("effort" if native else "reasoningEffort"))) is not None],
                "default_effort": effort(item.get("default_reasoning_level" if native else "defaultReasoningEffort")),
            })
        ids = [row["model_ref"] for row in rows]
        valid = all(ids) and len(set(ids)) == len(ids)
        return {"captured": True, "count": len(rows), "has_more": has_more,
                "identities_valid": valid, "models": rows}

    config = result(capture.get("config_read")).get("config")
    config_known = isinstance(config, dict)
    config = config if config_known else {}
    providers = config.get("model_providers")
    providers = providers if isinstance(providers, dict) else {}
    provider_id = config.get("model_provider")
    provider = providers.get(provider_id) if isinstance(provider_id, str) else None
    provider = provider if isinstance(provider, dict) else {}
    file_set = isinstance(config.get("model_catalog_json"), str) and bool(config["model_catalog_json"])
    url_set = isinstance(provider.get("model_catalog_url"), str) and bool(provider["model_catalog_url"])
    source = capture.get("source")
    source = source if isinstance(source, str) and source in SOURCES else "unknown"
    picker = capture.get("picker")
    picker = picker if isinstance(picker, dict) else {}
    model_list = result(capture.get("model_list"))
    report = {
        "schema_version": 1,
        "source": source,
        "root_cause": "unconfirmed",
        "versions": {},
        "config": {
            "captured": config_known, "provider_ref": ref(provider_id),
            "selected_model_ref": ref(config.get("model")),
            "selected_provider_definition_present": bool(provider) if config_known else None,
            "model_catalog_json_set": file_set if config_known else None,
            "model_catalog_url_set": url_set if config_known else None,
        },
        "recognition": {field: boolean(picker.get(field)) for field in
                        ("custom_catalog_recognized", "custom_provider_recognized")},
        "catalog": models(result(capture.get("catalog")).get("models"), native=True),
        "model_list": models(model_list.get("data"), has_more=(model_list["nextCursor"] is not None)
                             if "nextCursor" in model_list else None),
        "picker_before": models(picker.get("before")),
        "picker_after": models(picker.get("after")),
    }
    versions = capture.get("versions")
    if isinstance(versions, dict):
        for name in ("desktop", "app_server"):
            value = versions.get(name)
            if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", value):
                report["versions"][name] = value

    def compare(before, after):
        a, b = report[before], report[after]
        if not all(row.get("captured") and row.get("identities_valid") and row.get("has_more") is False for row in (a, b)):
            return {"comparable": False}
        ids_a = {row["model_ref"] for row in a["models"]}
        ids_b = {row["model_ref"] for row in b["models"]}
        return {"comparable": True, "removed": sorted(ids_a - ids_b), "added": sorted(ids_b - ids_a),
                "all_removed": bool(ids_a) and not ids_b}

    report["comparisons"] = {
        "catalog_to_model_list": compare("catalog", "model_list"),
        "model_list_to_picker_before": compare("model_list", "picker_before"),
        "picker_before_to_after": compare("picker_before", "picker_after"),
    }
    missing = []
    if source != "affected_window":
        missing.append("affected_window_capture")
    for section in ("config", "model_list", "picker_before", "picker_after"):
        if not report[section]["captured"]:
            missing.append(section)
    if report["model_list"].get("has_more"):
        missing.append("remaining_model_list_pages")
    if report["model_list"].get("captured") and report["model_list"]["has_more"] is None:
        missing.append("model_list_pagination")
    for section in ("model_list", "picker_before", "picker_after"):
        if report[section].get("captured") and not report[section]["identities_valid"]:
            missing.append(section + "_valid_identities")
    for name, value in report["recognition"].items():
        if value is None:
            missing.append(name)
    report["missing_evidence"] = missing
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="Local JSON capture; no network or credential lookup")
    parser.add_argument("--output", type=Path, help="Create a new 0600 report; never overwrite a capture")
    args = parser.parse_args(argv)
    try:
        report = summarize(json.loads(args.capture.read_text(encoding="utf-8")))
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
        else:
            sys.stdout.write(text)
    except (OSError, ValueError, RecursionError):
        # Never echo JSON decoder excerpts, filesystem paths or exception strings.
        print("diagnostic_failed: invalid input or report could not be created", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
