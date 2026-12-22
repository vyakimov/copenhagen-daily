"""Resolve a spec into an edition contract. Sources come from evidence, never from the editor's hand."""

from __future__ import annotations

import datetime as dt
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from .bundle import Bundle
from .contract import schema_pointer, validate_edition
from .files import write_atomic
from .paths import SPEC_SCHEMA_PATH
from .wire import wire_agency

TITLE = "copenhagen-daily"
TIMEZONE = "Europe/Copenhagen"
LANGUAGE = "en"


class BuildError(Exception):
    pass


@lru_cache(maxsize=1)
def _spec_validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SPEC_SCHEMA_PATH.read_text(encoding="utf8")), format_checker=FormatChecker())


def validate_spec(spec: Any) -> list[str]:
    return sorted(f"{schema_pointer(e)}: {e.message}" for e in _spec_validator().iter_errors(spec))


# What a writing session hands back: the copy of one story and nothing the desk decides. The shape is
# the spec's story with the desk's fields removed, so a story.json plus the selection row is a spec entry.
COPY_FIELDS = ("headline", "headline_short", "deck", "lede", "extended", "standard", "short", "callouts")
DESK_FIELDS = ("id", "role", "kicker", "kicker_secondary", "sources", "device", "fallback", "partial")


@lru_cache(maxsize=1)
def _copy_validator() -> Draft202012Validator:
    spec_schema = json.loads(SPEC_SCHEMA_PATH.read_text(encoding="utf8"))
    story = spec_schema["$defs"]["story"]
    schema = {
        "$schema": spec_schema["$schema"],
        "type": "object",
        "additionalProperties": False,
        "required": ["headline"],
        "properties": {
            **{k: v for k, v in story["properties"].items() if k in COPY_FIELDS},
            # Explanations the writer took from its own knowledge, each with the article that confirms it.
            "definitions": {
                "type": "array",
                "maxItems": 16,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["term", "definition", "wikipedia"],
                    "properties": {
                        "term": {"$ref": "#/$defs/text"},
                        "definition": {"$ref": "#/$defs/text"},
                        "wikipedia": {"type": "string", "pattern": "^(da:)?\\S.*$", "maxLength": 300},
                    },
                },
            },
        },
        "$defs": spec_schema["$defs"],
    }
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate_story_copy(copy: Any, role: str) -> list[str]:
    """Schema problems with a writer's answer, plus the one rule per role the schema cannot say: a
    brief is a lede, a lead or secondary has a standard body."""
    problems = sorted(f"{schema_pointer(e)}: {e.message}" for e in _copy_validator().iter_errors(copy))
    if problems:
        return problems
    if role == "brief" and "lede" not in copy:
        problems.append("lede: a brief is its lede")
    if role in ("lead", "secondary") and "standard" not in copy:
        problems.append(f"standard: a {role} needs a standard body")
    return problems


@lru_cache(maxsize=1)
def _selection_validator() -> Draft202012Validator:
    spec_schema = json.loads(SPEC_SCHEMA_PATH.read_text(encoding="utf8"))
    edition = spec_schema["properties"]["edition"]["properties"]
    story = spec_schema["$defs"]["story"]["properties"]
    schema = {
        "$schema": spec_schema["$schema"],
        "properties": {
            "edition": {"properties": {k: edition[k] for k in ("presentation", "note")}},
            "stories": {"items": {"properties": {k: story[k] for k in DESK_FIELDS}}},
        },
        "$defs": spec_schema["$defs"],
    }
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate_selection_fields(selection: Any) -> list[str]:
    """Schema problems with what the spec takes over from the desk's selection. The desk's own notes beside
    those fields (the cluster, the reasons, the rejected) are its business."""
    return sorted(f"{schema_pointer(e)}: {e.message}" for e in _selection_validator().iter_errors(selection))


def spec_story(selection_row: dict[str, Any], copy: dict[str, Any]) -> dict[str, Any]:
    """One spec entry: the desk's decision from selection.json and the writer's copy."""
    entry: dict[str, Any] = {k: selection_row[k] for k in DESK_FIELDS if k in selection_row}
    entry.update({k: copy[k] for k in COPY_FIELDS if k in copy})
    return entry


def _ts(value: str) -> str:
    return value if "." in value else value.replace("Z", ".000000Z")


class Resolver:
    def __init__(self, bundle: Bundle, window: dict[str, Any] | None):
        self.articles = bundle.articles
        self.by_key = {(a["source"], a["source_id"]): a for a in bundle.articles}
        self.by_number = {}
        if window:
            for row in window["articles"]:
                self.by_number[row["n"]] = (row["source"], row["source_id"])

    def resolve(self, ref: Any, story_id: str) -> dict[str, Any]:
        if isinstance(ref, int):
            key = self.by_number.get(ref)
            if key is None or key not in self.by_key:
                raise BuildError(f"{story_id}: source [{ref}] is not in the window")
            return self.by_key[key]
        publisher, suffix = ref.split(":", 1)
        hits = [a for a in self.articles if a["source"] == publisher and suffix and a["source_id"].endswith(suffix)]
        if len(hits) != 1:
            raise BuildError(f"{story_id}: source {ref!r} resolves to {len(hits)} articles, not one")
        return hits[0]


def _https(url: str) -> str:
    # Block 1 keeps the scheme a feed gave, and some feeds link their own https pages over http
    # (Jyllands-Posten's Ritzau imports). The edition cites every source over https.
    return "https://" + url[len("http://"):] if url.startswith("http://") else url


def _source(article: dict[str, Any], input_id: str, primary: bool, wire: dict[str, str]) -> dict[str, Any]:
    source = {
        "source": article["source"],
        "source_id": article["source_id"],
        "input_id": input_id,
        "original_title": article["title"],
        "url": _https(article["canonical_url"]),
        "published_at": _ts(article["published_at"]),
        "content_hash": article["content_hash"],
        "primary": primary,
    }
    # Wire copy keeps its carrier as the source, so the link and the evidence trail are the outlet's;
    # the agency is named beside it and block 3 credits it.
    agency = wire_agency(article, wire)
    if agency:
        source["wire"] = agency
    return source


def _story(
    spec: dict[str, Any], resolver: Resolver, input_id: str, scoring: set[str], corroborating: set[str], wire: dict[str, str]
) -> dict[str, Any]:
    story_id = spec["id"]
    articles = [resolver.resolve(ref, story_id) for ref in spec["sources"]]
    seen: set[tuple[str, str]] = set()
    for a in articles:
        key = (a["source"], a["source_id"])
        if key in seen:
            raise BuildError(f"{story_id}: source {key[0]}:{key[1]} listed twice")
        seen.add(key)
    sources = [_source(a, input_id, primary=(i == 0), wire=wire) for i, a in enumerate(articles)]
    publishers = [s["source"] for s in sources]
    cited = set(publishers)
    danish = scoring | corroborating
    if sources[0]["source"] not in scoring:
        raise BuildError(f"{story_id}: the primary source must be a scoring publisher, not {sources[0]['source']}")

    def para(item: list[Any], where: str) -> dict[str, Any]:
        text, cites = item
        for c in cites:
            if c not in cited:
                raise BuildError(f"{story_id}: {where} cites {c}, which is not among the story's sources")
        return {"text": text, "sources": list(dict.fromkeys(cites))}

    copy: dict[str, Any] = {"headline": spec["headline"], "body": {}}
    for key in ("headline_short", "deck"):
        if key in spec:
            copy[key] = spec[key]
    if "lede" in spec:
        copy["lede"] = para(spec["lede"], "lede")
    for variant in ("extended", "standard", "short"):
        if variant in spec:
            copy["body"][variant] = [para(p, f"{variant}[{i}]") for i, p in enumerate(spec[variant])]
    for k, callout in enumerate(spec.get("callouts", [])):
        if callout["kind"] == "quote" and callout["attribution_source"] not in cited:
            raise BuildError(f"{story_id}: callouts[{k}] attributes a quote to {callout['attribution_source']}, not a source")
    limitations = ["digest_of_rss_description"]
    if any(p in danish for p in publishers):
        limitations.append("translated_from_source_language")
    if not articles[0].get("description"):
        limitations.append("headline_only")
    if spec.get("partial"):
        limitations.append("partial_source_coverage")
    story = {
        "id": story_id,
        "device_participation": spec.get("device"),
        "role": spec["role"],
        "kicker": spec["kicker"],
        "copy": copy,
        "callouts": spec.get("callouts", []),
        "sources": sources,
        "limitations": limitations,
    }
    if spec["role"] == "secondary" and spec.get("fallback"):
        story["fallback_role"] = "brief"
    if "kicker_secondary" in spec:
        story["kicker_secondary"] = spec["kicker_secondary"]
    return story


# The desk makes no device decisions. The lead is required on the kitchen screen and every other story
# is optional in prominence order: block 3 fits the page with as many of the most prominent stories as
# fit, omitting from the least prominent end when the page is full. The desk writes no shorter forms
# for the screen, so it never marks a story required that the page might not be able to hold. A spec
# that names a story's participation explicitly keeps it.
def assign_device_participation(stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for story in stories:
        if story.get("device_participation"):
            continue
        story["device_participation"] = "required" if story["role"] == "lead" else "optional"
    return stories


def build_edition(
    spec: dict[str, Any],
    bundle: Bundle,
    feeds: list[dict[str, Any]],
    window: dict[str, Any] | None = None,
    memory: dict[str, Any] | None = None,
    scoring: set[str] | None = None,
    corroborating: set[str] | None = None,
    wire_agencies: dict[str, str] | None = None,
) -> dict[str, Any]:
    errors = validate_spec(spec)
    if errors:
        raise BuildError("spec does not match its schema: " + "; ".join(errors[:5]))
    if memory:
        published = {s["id"]: e["id"] for e in memory["editions"] for s in e["stories"]}
        for story in spec["stories"]:
            if story["id"] in published:
                raise BuildError(f"{story['id']}: already published in {published[story['id']]}; a story id is minted once")
    from .paths import POLICY_PATH
    from .policy import load_policy

    if scoring is None or corroborating is None or wire_agencies is None:
        policy = load_policy(POLICY_PATH)
        scoring = set(policy.scoring_publishers) if scoring is None else scoring
        corroborating = set(policy.corroborating_publishers) if corroborating is None else corroborating
        wire_agencies = policy.wire_agencies if wire_agencies is None else wire_agencies
    edition = spec["edition"]
    resolver = Resolver(bundle, window)
    stories = [_story(s, resolver, edition["input_id"], scoring, corroborating, wire_agencies) for s in spec["stories"]]
    feeds = sorted(feeds, key=lambda f: f["feed_id"])
    generated_at = edition.get("generated_at") or dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    doc = {
        "schema_version": 2,
        "title": TITLE,
        "edition": {
            "id": edition["id"],
            "number": edition["number"],
            "name": edition["name"],
            "date": edition["date"],
            "timezone": TIMEZONE,
            "language": LANGUAGE,
            "cutoff_at": _ts(edition["cutoff_at"]),
            "generated_at": generated_at,
        },
        "presentation": edition["presentation"],
        "coverage": {
            "status": "complete" if feeds and all(f["outcome"] == "checked" for f in feeds) else ("partial" if feeds else "unknown"),
            "checked_from": _ts(edition["checked_from"]),
            "checked_until": _ts(edition["cutoff_at"]),
            "feeds": feeds,
            "note": edition["note"],
        },
        "inputs": [{"id": edition["input_id"], "sha256": bundle.manifest_sha256}],
        "stories": assign_device_participation(stories),
        "fit_policy": {
            "allow_role_fallback": True,
            "allow_composition_substitution": True,
            "reserve_story_ids": [s["id"] for s in stories if s["device_participation"] == "reserve"],
            "omittable_story_ids": [s["id"] for s in stories if s["device_participation"] == "optional"],
        },
    }
    problems = validate_edition(doc)
    if problems:
        raise BuildError("the built edition fails the contract: " + "; ".join(problems[:5]))
    return doc


def write_edition(edition: dict[str, Any], path: Path) -> Path:
    return write_atomic(path, json.dumps(edition, ensure_ascii=False, indent=2) + "\n")
