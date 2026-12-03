"""
Claude Message Batches path for bulk story generation (Issue #179).

Builds story requests with the same prompt pipeline as ``generate_horror_story``
(template skeleton + optional research injection + prompt builder), then:

- ``estimate``: runs a small sample through the Messages API and reports measured
  tokens and USD per story, plus the projected cost of a batch of N stories.
- ``submit``:   creates a Message Batch (50% price) and writes a local manifest.
- ``status``:   shows batch processing status and request counts.
- ``collect``:  downloads results and writes one markdown + metadata JSON per story.

Post-generation steps of the single-story path (semantic summary, similarity
observation, story canonical-key extraction, thumbnail generation) are NOT run here,
so each story costs exactly one Claude request.

The API key is read from the environment (``ANTHROPIC_API_KEY``) by the SDK client.

CLI:
    python -m src.story.batch estimate --samples 2 --count 500
    python -m src.story.batch submit --count 500 [--dry-run]
    python -m src.story.batch status <batch_id>
    python -m src.story.batch collect <batch_id> [--wait]
"""

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from dotenv import load_dotenv

from src.infra.data_paths import get_data_root, get_novel_output_dir

from . import generator as gen
from .model_provider import (
    DEFAULT_CLAUDE_MODEL,
    build_claude_message_params,
    extract_message_text,
    to_create_kwargs,
)

logger = logging.getLogger("horror_story_generator")

# Standard Messages API prices, USD per 1M tokens (input, output). Batch = BATCH_DISCOUNT x these.
PRICING_PER_MTOK: Dict[str, tuple] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
}
BATCH_DISCOUNT = 0.5

MANIFEST_NAME = "manifest.json"


# =============================================================================
# Config / paths
# =============================================================================

def load_batch_config() -> Dict[str, Any]:
    """Load generation settings from the environment. Does not require the API key."""
    load_dotenv()
    output_dir = os.getenv("OUTPUT_DIR") or str(get_novel_output_dir())
    return {
        "model": os.getenv("CLAUDE_MODEL", DEFAULT_CLAUDE_MODEL),
        "max_tokens": int(os.getenv("MAX_TOKENS", "16000")),
        "temperature": float(os.getenv("TEMPERATURE", "0.8")),
        "effort": os.getenv("CLAUDE_EFFORT") or None,
        "output_dir": output_dir,
    }


def get_batch_root() -> Path:
    """Directory holding batch manifests (``BATCH_DIR`` env, default ``data/batches``)."""
    return Path(os.getenv("BATCH_DIR") or (get_data_root() / "batches"))


def _create_client():
    import anthropic
    return anthropic.Anthropic()


# =============================================================================
# Pricing
# =============================================================================

def get_pricing(model: str) -> Optional[tuple]:
    """Return (input, output) USD per 1M tokens, matching dated snapshots by prefix."""
    if model in PRICING_PER_MTOK:
        return PRICING_PER_MTOK[model]
    for name in sorted(PRICING_PER_MTOK, key=len, reverse=True):
        if model.startswith(name + "-"):
            return PRICING_PER_MTOK[name]
    return None


def estimate_cost(model: str, input_tokens: int, output_tokens: int, batch: bool) -> Optional[float]:
    """USD cost for the given token counts, or None if the model has no known price."""
    pricing = get_pricing(model)
    if pricing is None:
        return None
    cost = (input_tokens * pricing[0] + output_tokens * pricing[1]) / 1_000_000
    return cost * BATCH_DISCOUNT if batch else cost


def _usage_dict(usage: Any) -> Dict[str, int]:
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0}
    return {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
    }


# =============================================================================
# Request building
# =============================================================================

def _select_research(skeleton: Optional[Dict[str, Any]]) -> tuple:
    """Same research selection as generate_horror_story. Returns (context, metadata)."""
    metadata: Dict[str, Any] = {"research_used": [], "research_injection_mode": "none"}
    if not (skeleton and gen.RESEARCH_INTEGRATION_AVAILABLE and gen.AUTO_INJECT_RESEARCH):
        return None, metadata
    try:
        exclude_level = gen.DedupLevel.HIGH
        if gen.RESEARCH_INJECT_EXCLUDE_DUP_LEVEL == "MEDIUM":
            exclude_level = gen.DedupLevel.MEDIUM
        selection = gen.select_research_for_template(
            skeleton, max_cards=gen.RESEARCH_INJECT_TOP_K, exclude_level=exclude_level
        )
        if selection.has_matches:
            return (
                gen.build_research_context(selection),
                gen.format_research_for_metadata(selection, injection_mode="auto"),
            )
        metadata["research_selection_reason"] = selection.reason
    except Exception as e:
        logger.warning(f"[Batch] Research selection failed: {e}")
    return None, metadata


def build_story_request(
    index: int,
    config: Dict[str, Any],
    target_length: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Build one story request.

    Returns:
        {"custom_id": str, "params": Messages API params, "meta": per-story metadata}
    """
    skeleton = gen.select_random_template()
    research_context, research_metadata = _select_research(skeleton)

    system_prompt = gen.build_system_prompt(
        None, skeleton=skeleton, research_context=research_context, target_length=target_length
    )
    user_prompt = gen.build_user_prompt(None, None)

    params = build_claude_message_params(
        model=config["model"],
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=config["max_tokens"],
        temperature=config.get("temperature"),
        effort=config.get("effort"),
    )

    skeleton_info = None
    if skeleton:
        skeleton_info = {
            "template_id": skeleton.get("template_id"),
            "template_name": skeleton.get("template_name"),
            "canonical_core": skeleton.get("canonical_core"),
        }

    return {
        "custom_id": f"story-{index:05d}",
        "params": params,
        "meta": {
            "skeleton_template": skeleton_info,
            "target_length": target_length,
            **research_metadata,
        },
    }


def build_story_requests(
    count: int, config: Dict[str, Any], target_length: Optional[int] = None
) -> List[Dict[str, Any]]:
    if count < 1:
        raise ValueError("count must be >= 1")
    return [build_story_request(i + 1, config, target_length) for i in range(count)]


# =============================================================================
# Output
# =============================================================================

def write_story(
    story_text: str,
    output_dir: Path,
    story_id: str,
    metadata: Dict[str, Any],
) -> Path:
    """
    Write ``<story_id>.md`` (blog frontmatter, same fields as save_story) and
    ``<story_id>_metadata.json``. No thumbnail generation, no timestamp-based names,
    so many results collected in the same second never overwrite each other.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    title = gen.extract_title_from_story(story_text)
    description = gen.generate_description(story_text).replace('"', '\\"')
    safe_title = title.replace('"', '\\"')

    frontmatter = (
        "---\n"
        f'title: "{safe_title}"\n'
        f'slug: "{story_id}"\n'
        'category: "Horror"\n'
        f'date: "{datetime.now().strftime("%Y-%m-%d")}"\n'
        f'excerpt: "{description}"\n'
        "tags:\n  - 호러\n  - horror\n"
        f'readTime: "{gen.calculate_read_time(len(story_text))}"\n'
        "featured: false\n"
        'thumbnail: ""\n'
        'genre: "호러"\n'
        f"wordCount: {len(story_text)}\n"
        f'model: "{metadata.get("model", "unknown")}"\n'
        "draft: false\n"
        "---\n\n"
    )

    story_path = output_dir / f"{story_id}.md"
    story_path.write_text(frontmatter + story_text, encoding="utf-8")

    full_metadata = {**metadata, "title": title, "tags": ["호러", "horror"], "description": description}
    (output_dir / f"{story_id}_metadata.json").write_text(
        json.dumps(full_metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return story_path


def _story_metadata(config: Dict[str, Any], meta: Dict[str, Any], usage: Dict[str, int],
                    text: str, mode: str, cost: Optional[float], **extra: Any) -> Dict[str, Any]:
    target_length = meta.get("target_length")
    return {
        "generated_at": datetime.now().isoformat(),
        "model": config["model"],
        "provider": "anthropic",
        "generation_mode": mode,
        "config": {
            "max_tokens": config["max_tokens"],
            "effort": config.get("effort"),
        },
        "word_count": len(text),
        "usage": {**usage, "total_tokens": usage["input_tokens"] + usage["output_tokens"]},
        "cost_usd": cost,
        "generation": {
            "target_length": target_length,
            "actual_length": len(text),
            "length_delta": len(text) - target_length if target_length else None,
        },
        **{k: v for k, v in meta.items() if k != "target_length"},
        **extra,
    }


# =============================================================================
# Estimate
# =============================================================================

def run_estimate(
    samples: int,
    planned_count: int,
    config: Dict[str, Any],
    client: Any = None,
    target_length: Optional[int] = None,
    budget_usd: Optional[float] = None,
    save: bool = True,
) -> Dict[str, Any]:
    """
    Generate ``samples`` stories via the Messages API (full price, synchronous) and
    report measured per-story usage and the projected Batch API cost.
    """
    if samples < 1:
        raise ValueError("samples must be >= 1")
    client = client or _create_client()
    model = config["model"]
    out_dir = Path(config["output_dir"]) / f"estimate-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

    per_story = []
    for i in range(samples):
        req = build_story_request(i + 1, config, target_length)
        message = client.messages.create(**to_create_kwargs(req["params"]))
        usage = _usage_dict(getattr(message, "usage", None))
        stop_reason = getattr(message, "stop_reason", None)
        entry = {"custom_id": req["custom_id"], "stop_reason": stop_reason, **usage}
        try:
            text = extract_message_text(message)
            entry["chars"] = len(text)
            if save:
                cost = estimate_cost(model, usage["input_tokens"], usage["output_tokens"], batch=False)
                path = write_story(text, out_dir, req["custom_id"],
                                   _story_metadata(config, req["meta"], usage, text, "estimate", cost))
                entry["file"] = str(path)
        except RuntimeError as e:
            entry["error"] = str(e)
        per_story.append(entry)
        logger.info(f"[Estimate] {req['custom_id']}: in={usage['input_tokens']} out={usage['output_tokens']} stop={stop_reason}")

    return summarize_estimate(model, per_story, planned_count, budget_usd)


def summarize_estimate(
    model: str,
    per_story: List[Dict[str, Any]],
    planned_count: int,
    budget_usd: Optional[float] = None,
) -> Dict[str, Any]:
    """Aggregate per-sample usage into averages and projections."""
    n = len(per_story)
    avg_in = sum(s["input_tokens"] for s in per_story) / n
    avg_out = sum(s["output_tokens"] for s in per_story) / n
    std_cost = estimate_cost(model, avg_in, avg_out, batch=False)
    batch_cost = estimate_cost(model, avg_in, avg_out, batch=True)

    report: Dict[str, Any] = {
        "model": model,
        "samples": n,
        "avg_input_tokens": round(avg_in),
        "avg_output_tokens": round(avg_out),
        "truncated_samples": sum(1 for s in per_story if s.get("stop_reason") == "max_tokens"),
        "failed_samples": sum(1 for s in per_story if "error" in s),
        "cost_per_story_usd": {
            "messages_api": None if std_cost is None else round(std_cost, 4),
            "batch_api": None if batch_cost is None else round(batch_cost, 4),
        },
        "sample_spend_usd": None if std_cost is None else round(std_cost * n, 4),
        "planned_count": planned_count,
        "projected_batch_cost_usd": None if batch_cost is None else round(batch_cost * planned_count, 2),
        "per_story": per_story,
    }
    if budget_usd is not None and batch_cost:
        report["budget_usd"] = budget_usd
        report["stories_within_budget"] = int(budget_usd // batch_cost)
    if std_cost is None:
        report["warning"] = f"No price known for model '{model}'. Add it to PRICING_PER_MTOK."
    return report


# =============================================================================
# Batch lifecycle
# =============================================================================

def _manifest_path(batch_id: str) -> Path:
    return get_batch_root() / batch_id / MANIFEST_NAME


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_manifest(batch_id: str) -> Optional[Dict[str, Any]]:
    path = _manifest_path(batch_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def submit_batch(
    count: int,
    config: Dict[str, Any],
    client: Any = None,
    target_length: Optional[int] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Build ``count`` story requests and submit them as one Message Batch.

    ``dry_run`` writes the requests to ``<BATCH_DIR>/dry-run-<ts>/requests.jsonl``
    without calling the API (no cost, no API key needed).
    """
    requests = build_story_requests(count, config, target_length)

    if dry_run:
        out = get_batch_root() / f"dry-run-{datetime.now().strftime('%Y%m%d-%H%M%S')}" / "requests.jsonl"
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as f:
            for r in requests:
                f.write(json.dumps({"custom_id": r["custom_id"], "params": r["params"]}, ensure_ascii=False) + "\n")
        return {"dry_run": True, "count": len(requests), "model": config["model"], "requests_file": str(out)}

    client = client or _create_client()
    batch = client.messages.batches.create(
        requests=[{"custom_id": r["custom_id"], "params": r["params"]} for r in requests]
    )
    manifest = {
        "batch_id": batch.id,
        "created_at": datetime.now().isoformat(),
        "model": config["model"],
        "config": {k: config[k] for k in ("max_tokens", "temperature", "effort", "output_dir")},
        "count": len(requests),
        "requests": {r["custom_id"]: r["meta"] for r in requests},
        "collected": [],
        "failed": {},
    }
    _write_json(_manifest_path(batch.id), manifest)
    logger.info(f"[Batch] Submitted {batch.id} with {len(requests)} requests")
    return {
        "batch_id": batch.id,
        "processing_status": getattr(batch, "processing_status", None),
        "count": len(requests),
        "model": config["model"],
        "manifest": str(_manifest_path(batch.id)),
    }


def get_status(batch_id: str, client: Any = None) -> Dict[str, Any]:
    client = client or _create_client()
    batch = client.messages.batches.retrieve(batch_id)
    counts = batch.request_counts
    return {
        "batch_id": batch_id,
        "processing_status": batch.processing_status,
        "request_counts": {
            "processing": counts.processing,
            "succeeded": counts.succeeded,
            "errored": counts.errored,
            "canceled": counts.canceled,
            "expired": counts.expired,
        },
    }


def wait_until_ended(batch_id: str, client: Any, interval: float = 60.0,
                     sleep=time.sleep) -> Dict[str, Any]:
    while True:
        status = get_status(batch_id, client)
        if status["processing_status"] == "ended":
            return status
        logger.info(f"[Batch] {batch_id}: {status['processing_status']} {status['request_counts']}")
        sleep(interval)


def _describe_failure(result: Any) -> str:
    rtype = result.type
    if rtype == "errored":
        error = getattr(result, "error", None)
        inner = getattr(error, "error", error)
        return f"errored: {getattr(inner, 'type', 'unknown')}: {getattr(inner, 'message', '')}".strip()
    return rtype


def collect_batch(
    batch_id: str,
    config: Optional[Dict[str, Any]] = None,
    client: Any = None,
    output_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Write every succeeded result of an ended batch to ``<output_dir>/<batch_id>/``.

    Idempotent: custom_ids already recorded in the manifest are skipped.
    """
    client = client or _create_client()
    status = get_status(batch_id, client)
    if status["processing_status"] != "ended":
        return {"ready": False, **status}

    manifest = load_manifest(batch_id) or {
        "batch_id": batch_id, "requests": {}, "collected": [], "failed": {},
        "model": (config or {}).get("model", "unknown"),
    }
    run_config = {**(config or load_batch_config()), **manifest.get("config", {})}
    run_config["model"] = manifest.get("model", run_config.get("model"))
    out_dir = Path(output_dir or run_config["output_dir"]) / batch_id

    collected = set(manifest.get("collected", []))
    failed: Dict[str, str] = dict(manifest.get("failed", {}))
    written, total_in, total_out = 0, 0, 0
    truncated = 0

    for item in client.messages.batches.results(batch_id):
        cid = item.custom_id
        if cid in collected:
            continue
        result = item.result
        if result.type != "succeeded":
            failed[cid] = _describe_failure(result)
            continue
        message = result.message
        usage = _usage_dict(getattr(message, "usage", None))
        total_in += usage["input_tokens"]
        total_out += usage["output_tokens"]
        try:
            text = extract_message_text(message)
        except RuntimeError as e:
            failed[cid] = str(e)
            continue
        stop_reason = getattr(message, "stop_reason", None)
        if stop_reason == "max_tokens":
            truncated += 1
        cost = estimate_cost(run_config["model"], usage["input_tokens"], usage["output_tokens"], batch=True)
        meta = manifest.get("requests", {}).get(cid, {})
        write_story(text, out_dir, cid,
                    _story_metadata(run_config, meta, usage, text, "batch", cost,
                                    batch_id=batch_id, custom_id=cid, stop_reason=stop_reason))
        collected.add(cid)
        failed.pop(cid, None)
        written += 1

    manifest["collected"] = sorted(collected)
    manifest["failed"] = failed
    manifest["collected_at"] = datetime.now().isoformat()
    _write_json(_manifest_path(batch_id), manifest)

    spend = estimate_cost(run_config["model"], total_in, total_out, batch=True)
    return {
        "ready": True,
        "batch_id": batch_id,
        "written": written,
        "total_collected": len(collected),
        "failed": failed,
        "truncated": truncated,
        "output_dir": str(out_dir),
        "usage_this_run": {"input_tokens": total_in, "output_tokens": total_out},
        "cost_this_run_usd": None if spend is None else round(spend, 4),
    }


# =============================================================================
# CLI
# =============================================================================

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m src.story.batch", description="Claude Batch API story generation")
    sub = p.add_subparsers(dest="command", required=True)

    e = sub.add_parser("estimate", help="Generate a few samples (Messages API) and project batch cost")
    e.add_argument("--samples", type=int, default=2)
    e.add_argument("--count", type=int, default=100, help="Planned batch size for the projection")
    e.add_argument("--budget", type=float, default=None, help="USD budget to convert into a story count")
    e.add_argument("--target-length", type=int, default=None)
    e.add_argument("--no-save", action="store_true", help="Do not write sample stories to disk")

    s = sub.add_parser("submit", help="Submit a Message Batch")
    s.add_argument("--count", type=int, required=True)
    s.add_argument("--target-length", type=int, default=None)
    s.add_argument("--dry-run", action="store_true", help="Write requests.jsonl only, no API call")

    st = sub.add_parser("status", help="Show batch status")
    st.add_argument("batch_id")

    c = sub.add_parser("collect", help="Write results of an ended batch to files")
    c.add_argument("batch_id")
    c.add_argument("--wait", action="store_true", help="Poll until the batch ends")
    c.add_argument("--interval", type=float, default=60.0)
    c.add_argument("--output-dir", default=None)
    return p


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    config = load_batch_config()

    if args.command == "estimate":
        report = run_estimate(args.samples, args.count, config, target_length=args.target_length,
                              budget_usd=args.budget, save=not args.no_save)
    elif args.command == "submit":
        report = submit_batch(args.count, config, target_length=args.target_length, dry_run=args.dry_run)
    elif args.command == "status":
        report = get_status(args.batch_id)
    else:
        client = _create_client()
        if args.wait:
            wait_until_ended(args.batch_id, client, args.interval)
        report = collect_batch(args.batch_id, config, client=client, output_dir=args.output_dir)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
