"""Tests for the Claude Batch API story path (Issue #179). No network: SDK client is mocked."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.story import batch
from src.story.model_provider import (
    build_claude_message_params,
    extract_message_text,
    model_accepts_sampling_params,
    to_create_kwargs,
)


STORY_TEXT = "# 제목: 403호의 소리\n\n밤마다 벽 너머에서 누군가 숫자를 센다."


@pytest.fixture
def config(tmp_path):
    return {
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "temperature": 0.8,
        "effort": None,
        "output_dir": str(tmp_path / "novel"),
    }


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("BATCH_DIR", str(tmp_path / "batches"))
    monkeypatch.delenv("CLAUDE_EFFORT", raising=False)
    monkeypatch.setattr(batch.gen, "AUTO_INJECT_RESEARCH", False)


def _message(text=STORY_TEXT, input_tokens=2000, output_tokens=6000, stop_reason="end_turn", thinking=True):
    blocks = []
    if thinking:
        blocks.append(SimpleNamespace(type="thinking", thinking=""))
    if text is not None:
        blocks.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(
        content=blocks,
        stop_reason=stop_reason,
        stop_details=None,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
    )


def _status(processing_status="ended"):
    return SimpleNamespace(
        id="msgbatch_test",
        processing_status=processing_status,
        request_counts=SimpleNamespace(processing=0, succeeded=2, errored=1, canceled=0, expired=0),
    )


class TestModelParams:
    @pytest.mark.parametrize("model,expected", [
        ("claude-sonnet-4-5-20250929", True),
        ("claude-sonnet-4-6", True),
        ("claude-opus-4-6", True),
        ("claude-haiku-4-5", True),
        ("claude-3-5-sonnet-20241022", True),
        ("claude-opus-4-7", False),
        ("claude-opus-4-8", False),
        ("claude-opus-5", False),
        ("claude-opus-5-5", False),
        ("claude-sonnet-5-5", False),
        ("claude-haiku-5-5", False),
        ("claude-fable-5-2", False),
    ])
    def test_model_accepts_sampling_params(self, model, expected):
        assert model_accepts_sampling_params(model) is expected

    def test_temperature_dropped_for_new_models(self):
        params = build_claude_message_params("claude-opus-5-5", "sys", "usr", 16000, temperature=0.8)
        assert "temperature" not in params
        assert params["messages"] == [{"role": "user", "content": "usr"}]

    def test_temperature_kept_for_legacy_models(self):
        params = build_claude_message_params("claude-sonnet-4-5-20250929", "sys", "usr", 8192, temperature=0.8)
        assert params["temperature"] == 0.8

    def test_effort_maps_to_output_config(self):
        params = build_claude_message_params("claude-opus-5-5", "s", "u", 100, effort="high")
        assert params["output_config"] == {"effort": "high"}
        kwargs = to_create_kwargs(params)
        assert "output_config" not in kwargs
        assert kwargs["extra_body"] == {"output_config": {"effort": "high"}}

    def test_no_effort_no_extra_body(self):
        kwargs = to_create_kwargs(build_claude_message_params("claude-opus-5-5", "s", "u", 100))
        assert "extra_body" not in kwargs


class TestExtractMessageText:
    def test_skips_thinking_blocks(self):
        assert extract_message_text(_message()) == STORY_TEXT

    def test_refusal_raises(self):
        msg = _message(stop_reason="refusal")
        msg.stop_details = SimpleNamespace(category="general_harms")
        with pytest.raises(RuntimeError, match="general_harms"):
            extract_message_text(msg)

    def test_no_text_raises(self):
        with pytest.raises(RuntimeError, match="no text"):
            extract_message_text(_message(text=None, stop_reason="max_tokens"))


class TestPricing:
    def test_batch_is_half_price(self):
        std = batch.estimate_cost("claude-opus-5-5", 1_000_000, 1_000_000, batch=False)
        assert std == pytest.approx(24.0)
        assert batch.estimate_cost("claude-opus-5-5", 1_000_000, 1_000_000, batch=True) == pytest.approx(12.0)

    def test_dated_snapshot_matches_prefix(self):
        assert batch.get_pricing("claude-sonnet-4-5-20250929") == (3.00, 15.00)

    def test_opus_5_does_not_match_opus_5_5(self):
        assert batch.get_pricing("claude-opus-5") == (5.00, 25.00)

    def test_unknown_model(self):
        assert batch.estimate_cost("claude-unknown", 10, 10, batch=True) is None

    def test_summarize_estimate(self):
        per_story = [
            {"input_tokens": 2000, "output_tokens": 6000, "stop_reason": "end_turn"},
            {"input_tokens": 2000, "output_tokens": 10000, "stop_reason": "max_tokens"},
        ]
        report = batch.summarize_estimate("claude-opus-5-5", per_story, planned_count=1000, budget_usd=100)
        # avg 2000 in / 8000 out -> std 0.008 + 0.16 = 0.168, batch 0.084
        assert report["cost_per_story_usd"] == {"messages_api": 0.168, "batch_api": 0.084}
        assert report["projected_batch_cost_usd"] == 84.0
        assert report["stories_within_budget"] == 1190
        assert report["truncated_samples"] == 1


class TestBuildRequests:
    def test_build_story_requests(self, config):
        reqs = batch.build_story_requests(3, config, target_length=2000)
        assert [r["custom_id"] for r in reqs] == ["story-00001", "story-00002", "story-00003"]
        params = reqs[0]["params"]
        assert params["model"] == "claude-opus-5-5"
        assert "temperature" not in params
        assert params["system"]
        assert reqs[0]["meta"]["target_length"] == 2000

    def test_count_must_be_positive(self, config):
        with pytest.raises(ValueError):
            batch.build_story_requests(0, config)


class TestSubmit:
    def test_dry_run_writes_jsonl_without_client(self, config):
        report = batch.submit_batch(2, config, client=None, dry_run=True)
        lines = open(report["requests_file"], encoding="utf-8").read().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["custom_id"] == "story-00001"

    def test_submit_creates_batch_and_manifest(self, config):
        client = MagicMock()
        client.messages.batches.create.return_value = _status("in_progress")
        report = batch.submit_batch(2, config, client=client)
        sent = client.messages.batches.create.call_args.kwargs["requests"]
        assert [r["custom_id"] for r in sent] == ["story-00001", "story-00002"]
        manifest = batch.load_manifest("msgbatch_test")
        assert manifest["count"] == 2
        assert set(manifest["requests"]) == {"story-00001", "story-00002"}
        assert report["batch_id"] == "msgbatch_test"


class TestCollect:
    def _results(self):
        ok1 = SimpleNamespace(custom_id="story-00001", result=SimpleNamespace(type="succeeded", message=_message()))
        ok2 = SimpleNamespace(custom_id="story-00002",
                              result=SimpleNamespace(type="succeeded", message=_message(stop_reason="refusal")))
        err = SimpleNamespace(custom_id="story-00003", result=SimpleNamespace(
            type="errored",
            error=SimpleNamespace(error=SimpleNamespace(type="overloaded_error", message="busy"))))
        return [ok1, ok2, err]

    def test_not_ready(self, config):
        client = MagicMock()
        client.messages.batches.retrieve.return_value = _status("in_progress")
        assert batch.collect_batch("msgbatch_test", config, client=client)["ready"] is False
        client.messages.batches.results.assert_not_called()

    def test_collect_writes_files_and_is_idempotent(self, config, tmp_path):
        client = MagicMock()
        client.messages.batches.retrieve.return_value = _status("ended")
        client.messages.batches.results.side_effect = lambda _id: iter(self._results())

        report = batch.collect_batch("msgbatch_test", config, client=client)
        out = tmp_path / "novel" / "msgbatch_test"
        assert report["written"] == 1
        assert (out / "story-00001.md").read_text(encoding="utf-8").endswith(STORY_TEXT)
        meta = json.loads((out / "story-00001_metadata.json").read_text(encoding="utf-8"))
        assert meta["generation_mode"] == "batch"
        assert meta["cost_usd"] == pytest.approx((2000 * 4 + 6000 * 20) / 1e6 / 2)
        assert "refused" in report["failed"]["story-00002"]
        assert "overloaded_error" in report["failed"]["story-00003"]

        again = batch.collect_batch("msgbatch_test", config, client=client)
        assert again["written"] == 0
        assert again["total_collected"] == 1

    def test_wait_until_ended_polls(self):
        client = MagicMock()
        client.messages.batches.retrieve.side_effect = [_status("in_progress"), _status("ended")]
        sleeps = []
        status = batch.wait_until_ended("msgbatch_test", client, interval=5, sleep=sleeps.append)
        assert status["processing_status"] == "ended"
        assert sleeps == [5]


class TestEstimate:
    def test_run_estimate_measures_usage(self, config, tmp_path):
        client = MagicMock()
        client.messages.create.side_effect = [
            _message(input_tokens=2000, output_tokens=6000),
            _message(input_tokens=2000, output_tokens=10000),
        ]
        report = batch.run_estimate(2, 500, config, client=client)
        assert report["avg_output_tokens"] == 8000
        assert report["projected_batch_cost_usd"] == 42.0
        assert "temperature" not in client.messages.create.call_args.kwargs
        assert all("file" in s for s in report["per_story"])


def test_cli_dry_run(capsys):
    assert batch.main(["submit", "--count", "1", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["count"] == 1
