from __future__ import annotations

import json
import os
import shutil
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from memory import cli


def test_tokenizer_check_json_uses_config_encoding(tmp_path, monkeypatch, capsys) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("tokenizer:\n  encoding: test_encoding\n", encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "tokenizer_diagnostics",
        lambda encoding: {
            "encoding": encoding,
            "available": False,
            "tokenizer_used": "heuristic",
            "cache_env": None,
            "cache_dir": None,
        },
    )

    exit_code = cli.main(["tokenizer-check", "--config", str(config_path), "--json"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["encoding"] == "test_encoding"


def test_tokenizer_check_encoding_override(tmp_path, capsys, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "tokenizer_diagnostics",
        lambda encoding: {
            "encoding": encoding,
            "available": True,
            "tokenizer_used": f"tiktoken:{encoding}",
            "cache_env": "TIKTOKEN_CACHE_DIR",
            "cache_dir": "D:\\tmp\\tiktoken-cache",
        },
    )

    exit_code = cli.main(
        ["tokenizer-check", "--config", str(config_path), "--encoding", "override"]
    )

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "encoding: override" in output
    assert "tokenizer_used: tiktoken:override" in output
    assert "cache_env: TIKTOKEN_CACHE_DIR" in output


def test_fact_search_cli_json(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    captured = {}

    def fake_fact_search(**kwargs):
        captured.update(kwargs)
        return {
            "status": "ok",
            "results": [
                {
                    "id": "fact-1",
                    "subject": "user",
                    "predicate": "profile_name",
                    "object": "Tyran",
                }
            ],
        }

    monkeypatch.setattr(cli.mvp_ingestion, "fact_search", fake_fact_search)

    exit_code = cli.main(
        [
            "fact-search",
            "--subject",
            "user",
            "--predicate",
            "profile_name",
            "--source-quality",
            "direct_user_statement",
            "--save-intent",
            "explicit_user_request",
            "--save-intent-source",
            "codex",
            "--status",
            "active",
            "--json",
        ]
    )

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["results"][0]["id"] == "fact-1"
    assert captured["predicate"] == "profile_name"
    assert captured["source_quality"] == "direct_user_statement"
    assert captured["save_intent"] == "explicit_user_request"
    assert captured["save_intent_source"] == "codex"
    assert captured["status"] == "active"


def test_profile_get_cli_text(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    captured = {}

    def fake_profile_get(**kwargs):
        captured.update(kwargs)
        return {
            "status": "ok",
            "subject": kwargs["subject"],
            "summary": {
                "text": "profile_name: Tyran",
                "basis": "active_facts",
            },
            "facts": [
                {
                    "id": "fact-1",
                    "predicate": "profile_name",
                    "object": "Tyran",
                }
            ],
        }

    monkeypatch.setattr(cli.mvp_ingestion, "profile_get", fake_profile_get)

    exit_code = cli.main(["profile-get", "--subject", "user", "--predicate", "profile_name"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "subject: user" in output
    assert "summary: profile_name: Tyran" in output
    assert "profile_name: Tyran" in output


def test_fact_supersede_cli_returns_nonzero_when_missing(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "fact_supersede",
        lambda fact_id, superseded_by: {
            "status": "not_found",
            "id": fact_id,
            "superseded_by": superseded_by,
        },
    )

    exit_code = cli.main(["fact-supersede", "fact-old", "fact-new", "--json"])

    assert exit_code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "not_found"


def test_graph_entities_cli_outputs_review_records(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "graph_entity_search",
        lambda **kwargs: {
            "status": "ok",
            "results": [{"id": "entity:1", "entity_type": "project", "name": "Velvet Lantern"}],
        },
    )

    exit_code = cli.main(["graph-entities", "--entity-type", "project"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "entity:1 project: Velvet Lantern" in output


def test_graph_relationships_cli_outputs_review_records(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "graph_relationship_search",
        lambda **kwargs: {
            "status": "ok",
            "results": [
                {
                    "id": "rel:1",
                    "subject": "Velvet Lantern",
                    "predicate": "uses_tool",
                    "object": "PGVector",
                }
            ],
        },
    )

    exit_code = cli.main(["graph-relationships", "--predicate", "uses_tool"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "rel:1 Velvet Lantern uses_tool PGVector" in output


def test_parser_includes_core_commands() -> None:
    help_text = cli.build_parser().format_help()

    assert help_text.startswith("usage: aim")
    commands = (
        "ingest",
        "reindex",
        "import",
        "search",
        "retrieve",
        "ask",
        "serve",
        "health",
        "config-show",
        "storage-check",
        "admin",
    )
    for command in commands:
        assert command in help_text


def test_pi_session_import_cli_defaults_to_variant_autodetection() -> None:
    args = cli.build_parser().parse_args(
        ["import", "pi-session-jsonl", "session.jsonl"]
    )

    assert args.source is None


def test_pyproject_exposes_aim_console_script() -> None:
    with open("pyproject.toml", "rb") as handle:
        pyproject = tomllib.load(handle)

    assert pyproject["project"]["scripts"]["aim"] == "memory.cli:main"


def test_usage_errors_return_stable_exit_code(capsys) -> None:
    exit_code = cli.main(["search", "hello", "--top-k", "not-int"])

    captured = capsys.readouterr()
    assert exit_code == cli.EXIT_USAGE
    assert "usage_error" in captured.err


def test_usage_errors_honor_json_output(capsys) -> None:
    exit_code = cli.main(["search", "hello", "--top-k", "not-int", "--json"])

    captured = capsys.readouterr()
    body = json.loads(captured.out)
    assert exit_code == cli.EXIT_USAGE
    assert body["status"] == "error"
    assert body["error_code"] == "usage_error"
    assert captured.err == ""


def test_ingest_cli_reads_json_file(capsys, monkeypatch, tmp_path) -> None:
    payload_path = tmp_path / "conversation.json"
    payload_path.write_text('{"messages":[{"role":"user","text":"hello"}]}', encoding="utf-8")
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "ingest_messages",
        lambda payload, strict_transcript=False: {
            "status": "ok",
            "id": "memory-1",
            "chunks": 1,
        },
    )

    exit_code = cli.main(["ingest", str(payload_path), "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["id"] == "memory-1"


def test_reindex_cli_recalculates_from_metadata(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    captured = {}

    def fake_reindex(**kwargs):
        captured.update(kwargs)
        return {
            "status": "ok",
            "total": 2,
            "reindexed": 2,
            "chunks": 4,
            "skipped": 0,
            "failed": 0,
            "failures": [],
        }

    monkeypatch.setattr(cli.mvp_ingestion, "reindex_stored_conversations", fake_reindex)

    exit_code = cli.main(
        [
            "reindex",
            "--project-id",
            "local-default",
            "--limit",
            "2",
            "--include-inactive",
            "--json",
        ]
    )

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["reindexed"] == 2
    assert body["chunks"] == 4
    assert captured == {
        "limit": 2,
        "project_id": "local-default",
        "include_inactive": True,
    }


def test_reindex_cli_uses_stored_metadata_payloads(capsys, tmp_path) -> None:
    data_dir = (tmp_path / "data").as_posix()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "\n".join(
            [
                "providers:",
                "  embeddings: local",
                "  embedding_dimension: 32",
                "  metadata_db: sqlite",
                "  vector_db: lancedb",
                "paths:",
                f"  data_dir: {data_dir}",
            ]
        ),
        encoding="utf-8",
    )
    payload_path = tmp_path / "conversation.json"
    payload_path.write_text(
        json.dumps(
            {
                "source": "codex",
                "timestamp": "2026-01-01T00:00:00Z",
                "messages": [{"role": "user", "text": "remember the reindex test"}],
            }
        ),
        encoding="utf-8",
    )

    ingest_code = cli.main(["ingest", str(payload_path), "--config", str(config_path), "--json"])
    _ = json.loads(capsys.readouterr().out)
    reindex_code = cli.main(["reindex", "--config", str(config_path), "--json"])
    body = json.loads(capsys.readouterr().out)

    assert ingest_code == 0
    assert reindex_code == 0
    assert body["total"] == 1
    assert body["reindexed"] == 1
    assert body["chunks"] == 1
    assert body["failed"] == 0


def test_manual_import_cli_ingests_unified_payload(capsys, monkeypatch, tmp_path) -> None:
    transcript_path = tmp_path / "copilot.txt"
    transcript_path.write_text("You: Remember the blue deployment.\nCopilot: Noted.", encoding="utf-8")
    captured_payloads = []
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "ingest_messages",
        lambda payload: captured_payloads.append(payload)
        or {"status": "ok", "id": "memory-1", "chunks": 2},
    )

    exit_code = cli.main(
        [
            "import",
            "manual",
            str(transcript_path),
            "--source",
            "vscode-copilot",
            "--title",
            "Deployment chat",
            "--json",
        ]
    )

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["imported"] == 1
    assert body["results"][0]["id"] == "memory-1"
    assert captured_payloads == [
        {
            "source": "vscode-copilot",
            "title": "Deployment chat",
            "messages": [
                {"role": "user", "text": "Remember the blue deployment."},
                {"role": "assistant", "text": "Noted."},
            ],
                "metadata": {
                    "importer": "manual",
                    "import_parser": "manual",
                    "import_schema_applied": False,
                },
        }
    ]


@pytest.mark.parametrize(
    ("importer", "fixture_name", "expected_count"),
    [
        ("claude-code-session-jsonl", "claude_code_session_anonymized.jsonl", 1),
        ("codex-rollout-jsonl", "codex_rollout_anonymized.jsonl", 1),
        ("copilot-activity-csv", "copilot_activity_anonymized.csv", 2),
        (
            "copilot-cli-events-jsonl",
            "copilot_cli_events_v1_anonymized.jsonl",
            1,
        ),
        (
            "deepseek-harness-session-jsonl",
            "deepseek_harness_session_v4_anonymized.jsonl",
            1,
        ),
        ("droid-exec-json", "droid_exec_one_shot_anonymized.json", 1),
        ("deepseek-share-json", "deepseek_share_anonymized.json", 1),
        (
            "gemini-cli-session-json",
            "gemini_cli_export_session_anonymized.json",
            1,
        ),
        ("hermes-session-jsonl", "hermes_sessions_anonymized.jsonl", 2),
        ("opencode-session-json", "opencode_session_anonymized.json", 1),
        ("pi-session-jsonl", "pi_session_anonymized.jsonl", 1),
        (
            "qwen-code-session-export",
            "qwen_code_session_anonymized.json",
            1,
        ),
        (
            "qwen-code-session-export",
            "qwen_code_session_anonymized.jsonl",
            1,
        ),
    ],
)
def test_export_import_cli_ingests_anonymized_fixtures(
    capsys,
    monkeypatch,
    importer: str,
    fixture_name: str,
    expected_count: int,
) -> None:
    fixture_path = Path(__file__).parents[1] / "fixtures" / "importers" / fixture_name
    captured_payloads = []
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "ingest_messages",
        lambda payload: captured_payloads.append(payload)
        or {"status": "ok", "id": f"memory-{len(captured_payloads)}", "chunks": 1},
    )

    exit_code = cli.main(["import", importer, str(fixture_path), "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["importer"] == importer
    assert body["imported"] == expected_count
    assert body["processed"] == expected_count
    assert body["inserted"] == expected_count
    assert len(captured_payloads) == expected_count
    assert all(payload["metadata"]["importer"] == importer for payload in captured_payloads)


def test_deepseek_share_cli_rejects_account_export_without_echoing_content(capsys) -> None:
    fixture = (
        Path(__file__).parents[1]
        / "fixtures"
        / "importers"
        / "deepseek_account_export_shape_synthetic.json"
    )

    exit_code = cli.main(["import", "deepseek-share-json", str(fixture), "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert body["error_code"] == "validation_error"
    assert "account data exports are not supported" in body["error_message"]
    assert "Synthetic" not in body["error_message"]


def test_import_latest_non_interactive_json_uses_registered_pipeline(
    capsys, monkeypatch, tmp_path
) -> None:
    codex_home = tmp_path / "codex"
    artifact = codex_home / "sessions" / "2026" / "04" / "12" / "rollout-test.jsonl"
    artifact.parent.mkdir(parents=True)
    fixture = Path(__file__).parents[1] / "fixtures" / "importers" / "codex_rollout_anonymized.jsonl"
    shutil.copyfile(fixture, artifact)
    old_time = (datetime.now(timezone.utc) - timedelta(minutes=10)).timestamp()
    os.utime(artifact, (old_time, old_time))
    captured_payloads = []
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "ingest_messages",
        lambda payload: captured_payloads.append(payload)
        or {"status": "ok", "id": "memory-1", "chunks": 1},
    )

    exit_code = cli.main(["import", "latest", "codex", "--non-interactive", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["importer"] == "codex-rollout-jsonl"
    assert body["discovery"]["session_id"] == "0198f000-0000-7000-8000-000000000001"
    assert body["discovery"]["path"] == str(artifact.resolve())
    assert captured_payloads[0]["metadata"]["importer"] == "codex-rollout-jsonl"


def test_import_latest_json_requires_explicit_non_interactive_flag(capsys) -> None:
    exit_code = cli.main(["import", "latest", "codex", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert body["error_code"] == "validation_error"
    assert body["error_message"] == "--json requires --non-interactive for `aim import latest`"


def test_import_latest_interactive_previews_exact_artifact(
    capsys, monkeypatch, tmp_path
) -> None:
    pi_home = tmp_path / "pi-agent"
    artifact = pi_home / "sessions" / "project" / "session.jsonl"
    artifact.parent.mkdir(parents=True)
    fixture = Path(__file__).parents[1] / "fixtures" / "importers" / "pi_session_anonymized.jsonl"
    shutil.copyfile(fixture, artifact)
    old_time = (datetime.now(timezone.utc) - timedelta(minutes=10)).timestamp()
    os.utime(artifact, (old_time, old_time))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "ingest_messages",
        lambda payload: {"status": "ok", "id": "memory-1", "chunks": 1},
    )

    exit_code = cli.main(["import", "latest", "pi"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "session_id: pi-session-synthetic" in output
    assert f"path: {artifact.resolve()}" in output
    assert "processed=1 inserted=1" in output
    assert "importer=pi-session-jsonl" in output


def test_import_cli_reports_multi_session_outcomes(capsys, monkeypatch) -> None:
    fixture = Path(__file__).parents[1] / "fixtures" / "importers" / "hermes_sessions_anonymized.jsonl"
    outcomes = [
        {"status": "ok", "id": "memory-1", "deduplicated": True},
        {"status": "ok", "id": "memory-2", "appended_messages": 2},
    ]
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(cli.mvp_ingestion, "ingest_messages", lambda payload: outcomes.pop(0))

    exit_code = cli.main(["import", "hermes-session-jsonl", str(fixture), "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["processed"] == 2
    assert body["inserted"] == 0
    assert body["deduplicated"] == 1
    assert body["appended"] == 1
    assert [result["status"] for result in body["results"]] == [
        "deduplicated",
        "appended",
    ]


def test_import_cli_conflict_is_safe_and_returns_failure(capsys, monkeypatch) -> None:
    fixture = Path(__file__).parents[1] / "fixtures" / "importers" / "opencode_session_anonymized.json"
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)

    def conflict(payload):
        raise ValueError("duplicate_conflict: private edited message")

    monkeypatch.setattr(cli.mvp_ingestion, "ingest_messages", conflict)

    exit_code = cli.main(["import", "opencode-session-json", str(fixture), "--json"])

    output = capsys.readouterr().out
    body = json.loads(output)
    assert exit_code == 1
    assert body["status"] == "partial"
    assert body["processed"] == 1
    assert body["conflicted"] == 1
    assert body["results"] == [
        {
            "error_code": "duplicate_conflict",
            "index": 0,
            "retryable": False,
            "status": "conflict",
        }
    ]
    assert "private edited message" not in output


def test_import_cli_partial_failure_has_deterministic_counts(
    capsys, monkeypatch
) -> None:
    fixture = Path(__file__).parents[1] / "fixtures" / "importers" / "hermes_sessions_anonymized.jsonl"
    calls = 0
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)

    def ingest(payload):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("private provider failure")
        return {"status": "ok", "id": "memory-1"}

    monkeypatch.setattr(cli.mvp_ingestion, "ingest_messages", ingest)

    exit_code = cli.main(["import", "hermes-session-jsonl", str(fixture), "--json"])

    output = capsys.readouterr().out
    body = json.loads(output)
    assert exit_code == 1
    assert body["processed"] == 2
    assert body["inserted"] == 1
    assert body["failed"] == 1
    assert [result["index"] for result in body["results"]] == [0, 1]
    assert body["results"][1]["error_code"] == "insert_failed"
    assert "private provider failure" not in output


def test_hermes_cli_schema_override_matches_importer_contract(
    capsys, monkeypatch, tmp_path
) -> None:
    export_path = tmp_path / "custom-hermes.jsonl"
    export_path.write_text(
        json.dumps(
            {
                "session_key": "custom-session",
                "turns": [
                    {"speaker": "human", "body": "Remember the teal bridge."},
                    {"speaker": "ai", "body": "Remembered."},
                ],
            }
        ),
        encoding="utf-8",
    )
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(
        json.dumps(
            {
                "version": 1,
                "message_container": "turns",
                "session_id_field": "session_key",
                "role_field": "speaker",
                "content_field": "body",
                "role_map": {"human": "user", "ai": "assistant"},
            }
        ),
        encoding="utf-8",
    )
    captured_payloads = []
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "ingest_messages",
        lambda payload: captured_payloads.append(payload)
        or {"status": "ok", "id": "memory-1"},
    )

    exit_code = cli.main(
        [
            "import",
            "hermes-session-jsonl",
            str(export_path),
            "--schema",
            str(schema_path),
            "--json",
        ]
    )

    assert exit_code == 0, capsys.readouterr().out
    payload = captured_payloads[0]
    assert payload["messages"][0]["text"] == "Remember the teal bridge."
    assert payload["metadata"]["import_schema_applied"] is True
    assert payload["metadata"]["import_schema_version"] == 1
    assert payload["metadata"]["import_schema_fingerprint"].startswith("sha256:")


def test_manual_import_cli_stores_retrievable_conversation(capsys, tmp_path) -> None:
    data_dir = (tmp_path / "data").as_posix()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "\n".join(
            [
                "providers:",
                "  embeddings: local",
                "  embedding_dimension: 32",
                "  metadata_db: sqlite",
                "  vector_db: lancedb",
                "paths:",
                f"  data_dir: {data_dir}",
            ]
        ),
        encoding="utf-8",
    )
    transcript_path = tmp_path / "manual.txt"
    transcript_path.write_text(
        "Human: Remember the amber release switch.\nClaude: I will remember it.",
        encoding="utf-8",
    )

    import_code = cli.main(
        [
            "import",
            "manual",
            str(transcript_path),
            "--config",
            str(config_path),
            "--json",
        ]
    )
    imported = json.loads(capsys.readouterr().out)
    memory_id = imported["results"][0]["id"]
    retrieve_code = cli.main(
        ["retrieve", memory_id, "--config", str(config_path), "--json"]
    )
    retrieved = json.loads(capsys.readouterr().out)

    assert import_code == 0
    assert retrieve_code == 0
    assert retrieved["memory"]["metadata"]["importer"] == "manual"
    assert retrieved["memory"]["messages"][0]["text"] == "Remember the amber release switch."


def test_search_cli_validates_top_k(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)

    exit_code = cli.main(["search", "hello", "--top-k", "0", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert body["error_code"] == "validation_error"


def test_handoff_create_marks_conversation_and_uses_ingestion_path(
    capsys, monkeypatch, tmp_path
) -> None:
    payload_path = tmp_path / "handoff.json"
    payload_path.write_text(
        json.dumps(
            {
                "source": "codex",
                "timestamp": "2026-09-29T08:00:00Z",
                "messages": [{"role": "assistant", "text": "Next: run the release checks."}],
            }
        ),
        encoding="utf-8",
    )
    captured = {}
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)

    def fake_ingest(payload):
        captured.update(payload)
        return {"status": "ok", "id": "11111111-2222-4333-8444-555555555555"}

    monkeypatch.setattr(cli.mvp_ingestion, "ingest_messages", fake_ingest)

    exit_code = cli.main(
        [
            "handoff",
            "create",
            str(payload_path),
            "--handoff-at",
            "2026-09-29T09:00:00Z",
            "--json",
        ]
    )

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["id"] == "11111111-2222-4333-8444-555555555555"
    assert captured["metadata"]["handoff_at"] == "2026-09-29T09:00:00Z"
    assert captured["metadata"]["save_intent"] == "explicit_user_request"


def test_handoff_search_forces_handoff_mode_and_filter(capsys, monkeypatch) -> None:
    captured = {}
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)

    def fake_search(query, **kwargs):
        captured["query"] = query
        captured.update(kwargs)
        return {"status": "ok", "results": []}

    monkeypatch.setattr(cli.mvp_ingestion, "search", fake_search)

    exit_code = cli.main(
        [
            "handoff",
            "search",
            "release work",
            "--source-client",
            "codex-cli",
            "--source-session-id",
            "session-1",
            "--json",
        ]
    )

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert captured["query"] == "release work"
    assert captured["handoff_only"] is True
    assert captured["result_mode"] == "handoff"
    assert captured["source_client"] == "codex-cli"
    assert captured["source_session_id"] == "session-1"


def test_handoff_get_rejects_normal_memory(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "retrieve",
        lambda memory_id: {"id": memory_id, "metadata": {}, "messages": []},
    )

    exit_code = cli.main(["handoff", "get", "normal-memory", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert body["status"] == "not_found"
    assert body["error_message"] == "handoff not found"


def test_handoff_update_creates_immutable_linked_continuation(
    capsys, monkeypatch, tmp_path
) -> None:
    previous_id = "11111111-2222-4333-8444-555555555555"
    payload_path = tmp_path / "continuation.json"
    payload_path.write_text(
        json.dumps(
            {
                "source": "opencode",
                "timestamp": "2026-09-29T10:00:00Z",
                "messages": [{"role": "assistant", "text": "Release checks now pass."}],
            }
        ),
        encoding="utf-8",
    )
    captured = {}
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "retrieve",
        lambda memory_id: {"id": memory_id, "metadata": {"handoff_at": "2026-09-29T09:00:00Z"}},
    )

    def fake_ingest(payload):
        captured.update(payload)
        return {"status": "ok", "id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"}

    monkeypatch.setattr(cli.mvp_ingestion, "ingest_messages", fake_ingest)

    exit_code = cli.main(
        ["handoff", "update", previous_id, str(payload_path), "--json"]
    )

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["parent_memory_id"] == previous_id
    assert captured["metadata"]["parent_conversation_id"] == previous_id
    assert captured["metadata"]["handoff_at"]


def test_search_cli_applies_source_filter(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    captured = {}

    def fake_search(query, **kwargs):
        captured["query"] = query
        captured.update(kwargs)
        return {
            "status": "ok",
            "results": [
                {
                    "id": "memory-b",
                    "score": 0.2,
                    "chunk_index": 0,
                    "text": "hello",
                    "conversation": {"source": "opencode", "timestamp": "2026-01-01T00:00:00Z", "metadata": {}},
                },
            ],
        }

    monkeypatch.setattr(cli.mvp_ingestion, "search", fake_search)

    exit_code = cli.main(["search", "hello", "--source", "opencode", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert [row["id"] for row in body["results"]] == ["memory-b"]
    assert captured["query"] == "hello"
    assert captured["source"] == "opencode"


def test_search_text_output_includes_generated_summary(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "search",
        lambda query, **kwargs: {
            "status": "ok",
            "results": [
                {
                    "id": "memory-b",
                    "score": 0.2,
                    "chunk_index": 0,
                    "text": "hello",
                    "conversation": {
                        "source": "opencode",
                        "metadata": {
                            "auto_tags": ["source:opencode", "gpu"],
                            "generated_summary": {
                                "text": "opencode conversation: user asked about GPU setup."
                            }
                        },
                    },
                },
            ],
        },
    )

    exit_code = cli.main(["search", "hello"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "summary: opencode conversation: user asked about GPU setup." in output
    assert "auto_tags: source:opencode, gpu" in output


def test_retrieve_text_output_includes_generated_summary(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "retrieve",
        lambda memory_id: {
            "id": memory_id,
            "source": "codex",
            "messages": [{"role": "user", "text": "hello"}],
            "metadata": {
                "auto_tags": ["source:codex", "summaries"],
                "generated_summary": {
                    "text": "codex conversation: user asked about summaries."
                }
            },
        },
    )

    exit_code = cli.main(["retrieve", "memory-b"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "summary: codex conversation: user asked about summaries." in output
    assert "auto_tags: source:codex, summaries" in output


def test_retrieve_cli_not_found_json(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(cli.mvp_ingestion, "retrieve", lambda memory_id: None)

    exit_code = cli.main(["retrieve", "missing", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert body["status"] == "not_found"
    assert body["error_code"] == "not_found"


def test_ask_cli_prints_answer_and_citations(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "ask",
        lambda question, top_k, max_context_tokens, result_mode, **kwargs: {
            "status": "ok",
            "answer": "Based on stored memory.",
            "citations": [{"id": "memory-1", "chunk_index": 0}],
            "results": [],
        },
    )

    exit_code = cli.main(["ask", "what did I store?"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "Based on stored memory." in output
    assert "memory-1#0" in output


def test_config_show_redacts_secrets(capsys, tmp_path) -> None:
    config_path = tmp_path / "config.yaml"
    atlas_password = "fixture-atlas-password"
    mongodb_password = "fixture-mongodb-password"
    atlas_uri = "mongodb+srv://user:" + atlas_password + "@example.mongodb.net/app"
    mongodb_uri = "mongodb://user:" + mongodb_password + "@127.0.0.1:27017/app"
    config_path.write_text(
        "\n".join(
            [
                "embedding_endpoint:",
                "  api_key: secret",
                "storage:",
                "  vector_providers:",
                "    pgvector:",
                "      url: postgresql://vector:secret@localhost/db",
                "    qdrant:",
                "      api_key: qdrant-secret",
                "    milvus:",
                "      token: milvus-secret",
                "    weaviate:",
                "      api_key: weaviate-secret",
                "    mongodb_atlas:",
                f"      uri: {atlas_uri}",
                "    elasticsearch:",
                "      username: elastic-user",
                "      password: elastic-secret",
                "    opensearch:",
                "      username: opensearch-user",
                "      password: opensearch-secret",
                "    redis:",
                "      url: redis://:redis-secret@127.0.0.1:6379/0",
                "    pinecone:",
                "      api_key: pinecone-secret",
                "    turbopuffer:",
                "      api_key: turbopuffer-secret",
                "    vespa:",
                "      token: vespa-secret",
                "    typesense:",
                "      api_key: typesense-secret",
                "  metadata_providers:",
                "    postgres:",
                "      url: postgresql://metadata:secret@localhost/db",
                "    mongodb:",
                f"      uri: {mongodb_uri}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    exit_code = cli.main(["config-show", "--config", str(config_path), "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["config"]["embedding_endpoint"]["api_key"] == "***"
    vector_providers = body["config"]["storage"]["vector_providers"]
    assert vector_providers["pgvector"]["url"] == "***"
    assert vector_providers["qdrant"]["api_key"] == "***"
    assert vector_providers["milvus"]["token"] == "***"
    assert vector_providers["weaviate"]["api_key"] == "***"
    assert vector_providers["mongodb_atlas"]["uri"] == "***"
    assert vector_providers["elasticsearch"]["username"] == "***"
    assert vector_providers["elasticsearch"]["password"] == "***"
    assert vector_providers["opensearch"]["username"] == "***"
    assert vector_providers["opensearch"]["password"] == "***"
    assert vector_providers["redis"]["url"] == "***"
    assert vector_providers["pinecone"]["api_key"] == "***"
    assert vector_providers["turbopuffer"]["api_key"] == "***"
    assert vector_providers["vespa"]["token"] == "***"
    assert vector_providers["typesense"]["api_key"] == "***"
    assert body["config"]["storage"]["metadata_providers"]["postgres"]["url"] == "***"
    assert body["config"]["storage"]["metadata_providers"]["mongodb"]["uri"] == "***"


def test_health_cli_json(capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: None)
    monkeypatch.setattr(
        cli.mvp_ingestion,
        "runtime_health",
        lambda: {"mode": "ok", "metadata_health": {"provider": "sqlite"}},
    )

    exit_code = cli.main(["health", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["health"]["mode"] == "ok"


def test_storage_check_cli_json(capsys, monkeypatch) -> None:
    class Store:
        def health(self):
            return {"provider": "memory"}

        def capabilities(self):
            return type("Caps", (), {"supports_transactions": True})()

    runtime = type("Runtime", (), {"metadata_store": Store(), "vector_store": Store()})()
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: runtime)

    exit_code = cli.main(["storage-check", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["metadata"]["provider"] == "memory"


def test_admin_token_create_json_prints_raw_token_once(capsys, monkeypatch) -> None:
    class Store:
        def create_auth_token(self, **kwargs):
            assert kwargs["owner_id"] == "jane"
            assert kwargs["token"] == "amh_raw_once"
            assert kwargs["token_display_name"] == "laptop"
            return {
                "token_id": "tok_123",
                "owner_id": "jane",
                "display_name": "laptop",
                "token_prefix": "amh_raw_once",
                "created_at": "2026-06-17T00:00:00Z",
                "expires_at": None,
                "revoked_at": None,
            }

    runtime = type("Runtime", (), {"metadata_store": Store()})()
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: runtime)
    monkeypatch.setattr(cli, "_generate_bearer_token", lambda: "amh_raw_once")

    exit_code = cli.main(
        [
            "admin",
            "token",
            "create",
            "--user",
            "jane",
            "--display-name",
            "laptop",
            "--json",
        ]
    )

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["token"] == "amh_raw_once"
    assert body["token_record"]["token_id"] == "tok_123"
    assert "token_hash" not in json.dumps(body)


def test_admin_token_list_does_not_expose_raw_tokens(capsys, monkeypatch) -> None:
    class Store:
        def list_auth_tokens(self, *, owner_id):
            assert owner_id == "jane"
            return [
                {
                    "token_id": "tok_123",
                    "owner_id": "jane",
                    "display_name": "laptop",
                    "token_prefix": "amh_abcd1234",
                    "created_at": "2026-06-17T00:00:00Z",
                    "expires_at": None,
                    "revoked_at": None,
                }
            ]

    runtime = type("Runtime", (), {"metadata_store": Store()})()
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: runtime)

    exit_code = cli.main(["admin", "token", "list", "--user", "jane", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert body["results"][0]["token_id"] == "tok_123"
    assert "amh_raw_once" not in json.dumps(body)
    assert "token_hash" not in json.dumps(body)


def test_admin_user_project_and_member_cli_json(capsys, monkeypatch) -> None:
    class Store:
        def __init__(self):
            self.members = []

        def create_user(self, *, user_id, display_name):
            return {
                "id": user_id,
                "display_name": display_name,
                "created_at": "2026-06-17T00:00:00Z",
                "disabled_at": None,
            }

        def create_project(self, *, project_id, owner_id, name, description):
            return {
                "id": project_id,
                "owner_id": owner_id,
                "name": name,
                "description": description,
                "is_default": False,
                "created_at": "2026-06-17T00:00:00Z",
                "updated_at": "2026-06-17T00:00:00Z",
                "archived_at": None,
                "role": None,
            }

        def add_project_member(self, *, project_id, user_id, role):
            self.members.append({"project_id": project_id, "user_id": user_id, "role": role})

        def list_project_members(self, *, project_id):
            return [member for member in self.members if member["project_id"] == project_id]

    store = Store()
    runtime = type("Runtime", (), {"metadata_store": store})()
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: runtime)

    user_code = cli.main(
        ["admin", "user", "create", "jane", "--display-name", "Jane", "--json"]
    )
    user = json.loads(capsys.readouterr().out)
    project_code = cli.main(
        [
            "admin",
            "project",
            "create",
            "shared-321",
            "--owner",
            "jane",
            "--name",
            "Shared",
            "--json",
        ]
    )
    project = json.loads(capsys.readouterr().out)
    member_add_code = cli.main(
        [
            "admin",
            "project",
            "member",
            "add",
            "shared-321",
            "--user",
            "carl",
            "--role",
            "writer",
            "--json",
        ]
    )
    member_add = json.loads(capsys.readouterr().out)
    member_list_code = cli.main(
        ["admin", "project", "member", "list", "shared-321", "--json"]
    )
    member_list = json.loads(capsys.readouterr().out)

    assert user_code == 0
    assert project_code == 0
    assert member_add_code == 0
    assert member_list_code == 0
    assert user["user"]["id"] == "jane"
    assert project["project"]["id"] == "shared-321"
    assert member_add["member"]["role"] == "writer"
    assert member_list["results"] == [{"project_id": "shared-321", "user_id": "carl", "role": "writer"}]


def test_admin_token_revoke_not_found(capsys, monkeypatch) -> None:
    class Store:
        def revoke_auth_token(self, token_id):
            assert token_id == "tok_missing"
            return None

    runtime = type("Runtime", (), {"metadata_store": Store()})()
    monkeypatch.setattr(cli, "_configure_memory_runtime", lambda config_path: runtime)

    exit_code = cli.main(["admin", "token", "revoke", "tok_missing", "--json"])

    body = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert body["status"] == "not_found"


def test_serve_cli_uses_config_host_port(capsys, monkeypatch, tmp_path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "api:\n  host: 127.0.0.2\n  port: 9999\n"
        "observability:\n  logging:\n    access_logs: false\n",
        encoding="utf-8",
    )
    calls = {}
    monkeypatch.setattr(cli, "_create_cli_app", lambda config: "app")
    monkeypatch.setattr(
        cli,
        "_run_server",
        lambda app, host, port, access_log=True: calls.update(
            {"app": app, "host": host, "port": port, "access_log": access_log}
        ),
    )

    exit_code = cli.main(["serve", "--config", str(config_path)])

    assert exit_code == 0
    assert calls == {"app": "app", "host": "127.0.0.2", "port": 9999, "access_log": False}
    assert "serving ai-memory-hub" in capsys.readouterr().out


def test_cli_app_factory_prints_startup_banner_once(capsys, tmp_path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "\n".join(
            [
                "providers:",
                "  embeddings: local",
                "  embedding_dimension: 32",
                "  metadata_db: sqlite",
                "  vector_db: memory",
                "interfaces:",
                "  mcp: false",
                "  api: true",
                "paths:",
                f"  data_dir: {(tmp_path / 'data').as_posix()}",
            ]
        ),
        encoding="utf-8",
    )
    config = cli.load_config(str(config_path))

    app = cli._create_cli_app(config)

    assert app is not None
    assert capsys.readouterr().out.count("ai-memory-hub  |  RUNNING") == 1


def test_cli_ingest_search_retrieve_ask_with_temporary_storage(capsys, tmp_path) -> None:
    data_dir = (tmp_path / "data").as_posix()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "\n".join(
            [
                "providers:",
                "  embeddings: local",
                "  embedding_dimension: 32",
                "  metadata_db: sqlite",
                "  vector_db: lancedb",
                "paths:",
                f"  data_dir: {data_dir}",
            ]
        ),
        encoding="utf-8",
    )
    payload_path = tmp_path / "conversation.json"
    payload_path.write_text(
        json.dumps(
            {
                "source": "cli-test",
                "timestamp": "2026-01-01T00:00:00Z",
                "messages": [{"role": "user", "text": "remember the cli gpu plan"}],
            }
        ),
        encoding="utf-8",
    )

    ingest_code = cli.main(["ingest", str(payload_path), "--config", str(config_path), "--json"])
    ingest = json.loads(capsys.readouterr().out)
    search_code = cli.main(["search", "cli gpu plan", "--config", str(config_path), "--json"])
    search = json.loads(capsys.readouterr().out)
    retrieve_code = cli.main(["retrieve", ingest["id"], "--config", str(config_path), "--json"])
    retrieve = json.loads(capsys.readouterr().out)
    ask_code = cli.main(["ask", "cli gpu plan", "--config", str(config_path), "--json"])
    ask = json.loads(capsys.readouterr().out)

    assert ingest_code == 0
    assert search_code == 0
    assert retrieve_code == 0
    assert ask_code == 0
    assert ingest["status"] == "ok"
    assert search["results"]
    assert retrieve["memory"]["id"] == ingest["id"]
    assert ask["citations"]
