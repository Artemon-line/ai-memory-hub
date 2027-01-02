from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from memory.config import parse_config

PINNED_UV_IMAGE = (
    "FROM ghcr.io/astral-sh/uv:0.11.32-python3.14-trixie-slim"
    "@sha256:c2971e36c3f826c5d0c59f009ecc5c2c5e90fe2ad2087d258b711cb7a453697f"
)
PINNED_PGVECTOR_IMAGE = (
    "pgvector/pgvector:pg16"
    "@sha256:a36250871de0833b8757561c72f2477ef1ddd1101afa4e617fb552e0de514c6b"
)
MIRRORED_PGVECTOR_IMAGE = (
    "mirror.gcr.io/pgvector/pgvector"
    "@sha256:a36250871de0833b8757561c72f2477ef1ddd1101afa4e617fb552e0de514c6b"
)
LOCAL_STACK_PUBLIC_URL_PLACEHOLDER = "https://YOUR-CUSTOM-DOMAIN.app"
_COMMIT_SHA = re.compile(r"^[^/@\s]+/[^@\s]+@[0-9a-f]{40}$")
_CONTAINER_DIGEST = re.compile(r"^docker://[^@\s]+@sha256:[0-9a-f]{64}$")
_LOCAL_ACTION = re.compile(r"^\./[^@\s]+$")


def _uses_immutable_reference(reference: str) -> bool:
    if reference.startswith("./"):
        return _LOCAL_ACTION.fullmatch(reference) is not None
    if reference.startswith("docker://"):
        return _CONTAINER_DIGEST.fullmatch(reference) is not None
    return _COMMIT_SHA.fullmatch(reference) is not None


def _workflow_uses(value: object) -> list[object]:
    if isinstance(value, dict):
        references = [item for key, item in value.items() if key == "uses"]
        return references + [
            reference
            for item in value.values()
            for reference in _workflow_uses(item)
        ]
    if isinstance(value, list):
        return [reference for item in value for reference in _workflow_uses(item)]
    return []


def _container_definition_paths() -> list[Path]:
    tracked_files = subprocess.run(
        ["git", "ls-files"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    return [
        Path(path)
        for path in tracked_files
        if Path(path).name.startswith(("Containerfile", "Dockerfile"))
    ]


def _from_images(containerfile: Path) -> list[str]:
    images: list[str] = []
    for line in containerfile.read_text(encoding="utf-8").splitlines():
        tokens = line.strip().split()
        if not tokens or tokens[0].upper() != "FROM":
            continue
        image_tokens = [token for token in tokens[1:] if not token.startswith("--")]
        if image_tokens:
            images.append(image_tokens[0])
    return images


def test_all_uv_base_images_use_the_verified_digest() -> None:
    uv_images = [
        image
        for path in _container_definition_paths()
        for image in _from_images(path)
        if image.startswith("ghcr.io/astral-sh/uv:")
    ]

    assert uv_images
    assert set(uv_images) == {PINNED_UV_IMAGE.removeprefix("FROM ")}


def test_container_from_parser_handles_options_and_whitespace(tmp_path: Path) -> None:
    containerfile = tmp_path / "Containerfile"
    containerfile.write_text(
        "  FROM --platform=linux/amd64 ghcr.io/astral-sh/uv:mutable AS runtime\n",
        encoding="utf-8",
    )

    assert _from_images(containerfile) == ["ghcr.io/astral-sh/uv:mutable"]


def test_containerfile_installs_project_after_copying_package() -> None:
    containerfile = Path("Containerfile").read_text(encoding="utf-8")

    assert PINNED_UV_IMAGE in containerfile
    assert "python -m pip install --no-cache-dir uv" not in containerfile
    dependency_sync = containerfile.index("--no-install-project")
    package_copy = containerfile.index("COPY memory ./memory")
    project_sync = containerfile.index("uv sync --frozen --no-dev", package_copy)
    console_script_check = containerfile.index("test -x /app/.venv/bin/aim")

    assert dependency_sync < package_copy < project_sync < console_script_check
    for extra in (
        "chromadb",
        "elasticsearch",
        "milvus",
        "mongodb",
        "opensearch",
        "postgres",
        "pinecone",
        "qdrant",
        "redis",
        "tokenizer",
        "turbopuffer",
        "vespa",
        "typesense",
        "weaviate",
    ):
        assert f"--extra {extra}" not in containerfile
    assert "TIKTOKEN_CACHE_DIR" not in containerfile
    assert "tiktoken.get_encoding" not in containerfile
    assert "COPY examples/container/config.yaml /app/config.yaml" in containerfile
    assert "useradd --uid 1001 --gid 0" in containerfile
    assert 'CMD ["/app/.venv/bin/aim", "serve", "--host", "0.0.0.0", "--port", "8000"]' in containerfile
    assert 'CMD ["uv", "run", "aim"' not in containerfile
    for package_pin in (
        "libc-bin=2.41-12+deb13u6",
        "libc6=2.41-12+deb13u6",
        "libssl3t64=3.5.10-1~deb13u1",
        "login.defs=1:4.17.5-0+deb13u1",
        "openssl=3.5.10-1~deb13u1",
        "openssl-provider-legacy=3.5.10-1~deb13u1",
        "passwd=1:4.17.5-0+deb13u1",
    ):
        assert package_pin in containerfile

    config = Path("examples/container/config.yaml").read_text(encoding="utf-8")
    assert "metadata_db: sqlite" in config
    assert "vector_db: lancedb" in config


def test_local_stack_uses_oauth_containerfile() -> None:
    compose = Path("examples/local-stack/compose.yaml").read_text(encoding="utf-8")
    embeddings_compose = Path(
        "examples/local-stack/compose.embeddings.yaml"
    ).read_text(encoding="utf-8")
    containerfile = Path("examples/local-stack/Containerfile.oauth").read_text(encoding="utf-8")

    assert "dockerfile: examples/local-stack/Containerfile.oauth" in compose
    assert "GOOGLE_CLIENT_ID: ${GOOGLE_CLIENT_ID:-}" in compose
    assert "GOOGLE_CLIENT_SECRET: ${GOOGLE_CLIENT_SECRET:-}" in compose
    assert "AMH_OAUTH_JWT_SECRET: ${AMH_OAUTH_JWT_SECRET:-}" in compose
    assert "AMH_SESSION_SECRET: ${AMH_SESSION_SECRET:-}" in compose
    assert "./${AMH_CONFIG_FILE:-config.yaml}:/app/config.yaml:ro,Z" in compose
    assert f"image: {PINNED_PGVECTOR_IMAGE}" in compose
    assert "ollama/ollama:0.22.1@sha256:" in embeddings_compose
    assert "amh_ollama_data:/root/.ollama" in embeddings_compose
    assert "condition: service_healthy" in embeddings_compose
    assert "ollama pull nomic-embed-text" in embeddings_compose
    assert "host.docker.internal:host-gateway" not in compose
    assert "image: pgvector/pgvector:pg16\n" not in compose
    assert "127.0.0.1:5432:5432" not in compose
    assert "http://127.0.0.1:8000/ready" in compose
    assert PINNED_UV_IMAGE in containerfile
    assert "python -m pip install --no-cache-dir uv" not in containerfile
    assert "--extra postgres" in containerfile
    assert "--extra tokenizer" in containerfile
    assert "--extra oauth" in containerfile
    assert "--extra observability" in containerfile
    assert "uv pip install --python /app/.venv/bin/python --no-deps --reinstall ." in containerfile
    assert 'cd /tmp && /app/.venv/bin/python -c "import memory; import memory.cli"' in containerfile
    assert (
        'CMD ["/app/.venv/bin/aim", "serve", "--config", "/app/config.yaml", '
        '"--host", "0.0.0.0", "--port", "8000"]'
    ) in containerfile
    assert 'CMD ["uv", "run", "aim"' not in containerfile
    for extra in (
        "chromadb",
        "elasticsearch",
        "milvus",
        "mongodb",
        "opensearch",
        "pinecone",
        "qdrant",
        "redis",
        "turbopuffer",
        "vespa",
        "typesense",
        "weaviate",
    ):
        assert f"--extra {extra}" not in containerfile

    oauth_config = Path(
        "examples/local-stack/config.oauth-public.yaml"
    ).read_text(encoding="utf-8")
    assert "auth: oauth_resource_server" in oauth_config
    assert "embedding_model: nomic-embed-text" in oauth_config
    assert "base_url: http://ollama:11434/v1" in oauth_config


def test_local_stack_google_oauth_config_parses_after_public_url_substitution() -> None:
    public_base_url = "https://memory-dev.example.test"
    oauth_template = Path("examples/local-stack/config.oauth-public.yaml").read_text(
        encoding="utf-8"
    )
    oauth_config = yaml.safe_load(
        oauth_template.replace(LOCAL_STACK_PUBLIC_URL_PLACEHOLDER, public_base_url)
    )

    config = parse_config(oauth_config)

    assert config.api.auth == "oauth_resource_server"
    assert config.api.public_base_url == public_base_url
    assert config.api.oauth.authorization_servers == [public_base_url]
    assert config.api.oauth.resource == f"{public_base_url}/mcp"
    assert config.api.oauth.jwt_secret_env == "AMH_OAUTH_JWT_SECRET"
    assert config.api.connect.enabled is True
    assert config.api.connect.session_secret_env == "AMH_SESSION_SECRET"
    assert config.api.connect.passport.providers == ["google"]
    assert config.api.connect.passport.google.enabled is True
    assert config.api.connect.passport.google.callback_url == (
        f"{public_base_url}/auth/google/callback"
    )
    assert config.api.connect.passport.google.client_id_env == "GOOGLE_CLIENT_ID"
    assert (
        config.api.connect.passport.google.client_secret_env == "GOOGLE_CLIENT_SECRET"
    )
    assert config.providers.embeddings == "http"
    assert config.providers.metadata_db == "postgres"
    assert config.providers.vector_db == "pgvector"
    assert config.embedding_endpoint.base_url == "http://ollama:11434/v1"


def test_postgres_service_images_are_digest_pinned() -> None:
    for workflow_path in (
        Path(".github/workflows/pipeline.yml"),
        Path(".github/workflows/bruno-integration.yml"),
    ):
        workflow = workflow_path.read_text(encoding="utf-8")

        assert f"image: {MIRRORED_PGVECTOR_IMAGE}" in workflow
        assert "image: pgvector/pgvector:pg16\n" not in workflow


def test_google_oauth_example_uses_uv_base_image() -> None:
    containerfile = Path("examples/google-oauth-connect/Containerfile").read_text(
        encoding="utf-8"
    )

    assert PINNED_UV_IMAGE in containerfile
    assert "python -m pip install --no-cache-dir uv" not in containerfile
    assert "--extra oauth" in containerfile
    assert "--no-install-project" in containerfile
    assert "test -x /app/.venv/bin/aim" in containerfile
    assert (
        'CMD ["/app/.venv/bin/aim", "serve", "--config", "/app/config.yaml", '
        '"--host", "0.0.0.0", "--port", "8000"]'
    ) in containerfile
    assert 'CMD ["uv", "run", "aim"' not in containerfile


def test_free_provider_examples_use_provider_local_containerfiles() -> None:
    expected_extras = {
        "mongodb": {"mongodb"},
        "redis": {"redis"},
        "sqlite-lancedb": set(),
    }
    all_optional_extras = {
        "elasticsearch",
        "milvus",
        "mongodb",
        "opensearch",
        "pinecone",
        "postgres",
        "qdrant",
        "redis",
        "tokenizer",
        "turbopuffer",
        "vespa",
        "typesense",
        "weaviate",
    }

    for example, enabled_extras in expected_extras.items():
        example_dir = Path("examples/storage_providers") / example
        compose = (example_dir / "compose.yaml").read_text(encoding="utf-8")
        containerfile = (example_dir / "Containerfile").read_text(encoding="utf-8")

        assert f"dockerfile: examples/storage_providers/{example}/Containerfile" in compose
        assert PINNED_UV_IMAGE in containerfile
        assert "python -m pip install --no-cache-dir uv" not in containerfile
        assert 'CMD ["/app/.venv/bin/aim", "serve", "--host", "0.0.0.0", "--port", "8000"]' in containerfile
        assert 'CMD ["uv", "run", "aim"' not in containerfile
        for extra in enabled_extras:
            assert f"--extra {extra}" in containerfile
        for extra in all_optional_extras - enabled_extras:
            assert f"--extra {extra}" not in containerfile


def test_local_stack_observability_is_wired() -> None:
    compose = Path("examples/local-stack/compose.yaml").read_text(encoding="utf-8")
    config = Path("examples/local-stack/config.oauth-public.yaml").read_text(encoding="utf-8")
    collector = Path("examples/local-stack/otel-collector.yaml").read_text(encoding="utf-8")
    prometheus = Path("examples/local-stack/prometheus.yaml").read_text(encoding="utf-8")
    grafana_datasources = Path(
        "examples/local-stack/grafana/provisioning/datasources/datasources.yaml"
    ).read_text(encoding="utf-8")
    grafana_dashboard = json.loads(
        Path("examples/local-stack/grafana/dashboards/ai-memory-hub-overview.json").read_text(
            encoding="utf-8"
        )
    )

    assert "otel-collector" in compose
    assert "jaeger" in compose
    assert "prometheus" in compose
    assert "postgres-exporter" in compose
    assert "grafana" in compose
    assert "127.0.0.1:16686:16686" in compose
    assert "127.0.0.1:9090:9090" in compose
    assert "127.0.0.1:3000:3000" in compose
    assert "http://127.0.0.1:8000/ready" in compose
    assert "tracing:" in config
    assert "metrics:" in config
    assert "endpoint: http://otel-collector:4317" in config
    assert "otlp/jaeger" in collector
    assert "otel-collector:8889" in prometheus
    assert "postgres-exporter:9187" in prometheus
    assert "uid: prometheus" in grafana_datasources
    assert "uid: jaeger" in grafana_datasources
    assert grafana_dashboard["title"] == "ai-memory-hub Local Overview"
    assert "sum(rate(memory_api_requests_total[5m]))" in json.dumps(grafana_dashboard)
    assert "memory_mcp_tool_calls_total" in json.dumps(grafana_dashboard)
    assert "pg_stat_database_tup_inserted" in json.dumps(grafana_dashboard)


def test_project_declares_build_backend_for_console_script() -> None:
    with Path("pyproject.toml").open("rb") as pyproject_file:
        pyproject = tomllib.load(pyproject_file)

    assert pyproject["build-system"]["build-backend"] == "hatchling.build"
    assert pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "memory"
    ]


def test_container_smoke_retains_stopped_container_for_logs() -> None:
    workflow = Path(".github/workflows/pipeline.yml").read_text(encoding="utf-8")

    run_command = next(
        line for line in workflow.splitlines() if "ai-memory-hub-ci" in line and "docker run" in line
    )
    assert "--rm" not in run_command
    assert "127.0.0.1:8000:8000" in run_command
    assert ".State.ExitCode" in workflow
    assert "docker exec ai-memory-hub-ci" in workflow
    assert "docker run --rm --user 12345:0 --entrypoint sh" in workflow
    assert "test -w /app/.uv-cache" in workflow
    assert "TIKTOKEN_CACHE_DIR" not in workflow


def test_compose_example_smoke_exercises_default_and_oauth_configs() -> None:
    workflow = Path(".github/workflows/pipeline.yml").read_text(encoding="utf-8")
    ci_images = Path(".github/compose/ci-images.yml").read_text(encoding="utf-8")
    compose = Path("examples/local-stack/compose.embeddings.yaml").read_text(encoding="utf-8")

    assert "name: Compose Example Smoke" in workflow
    assert "docker compose pull --ignore-buildable" in workflow
    assert workflow.count("docker compose up -d --build --pull never") == 2
    assert "docker compose config" in workflow
    assert MIRRORED_PGVECTOR_IMAGE in ci_images
    assert "mirror.gcr.io/grafana/grafana-oss:12.4.3@sha256:" in ci_images
    assert "Smoke default local stack" in workflow
    assert "amber-vector" in workflow
    assert "Smoke OAuth/Ollama local stack" in workflow
    assert "config.oauth-ci.yaml" in workflow
    assert 'example_dir="$(dirname "$COMPOSE_BASE_FILE")"' in workflow
    assert "PUBLIC_BASE_URL:" in workflow
    assert '"iss": "https://ci-token-issuer.example.test"' in workflow
    assert "mirror.gcr.io/ollama/ollama:0.22.1@sha256:" in ci_images
    assert "ollama pull nomic-embed-text" in compose
    assert "host.docker.internal:11434" not in workflow
    assert "compose OAuth smoke phrase is blue-lantern" in workflow
    assert "Authorization: Bearer $CI_OAUTH_TOKEN" in workflow
    assert 'test "$unauth_status" = "401" -o "$unauth_status" = "403"' in workflow


def test_supply_chain_workflow_blocks_high_and_critical_vulnerabilities() -> None:
    workflow = Path(".github/workflows/supply-chain.yml").read_text(encoding="utf-8")

    assert "aquasecurity/trivy-action@ed142fd0673e97e23eac54620cfb913e5ce36c25 # v0.36.0" in workflow
    report_start = workflow.index("Write Trivy image scan report")
    sbom_start = workflow.index("Generate CycloneDX SBOM")
    upload_start = workflow.index("Upload supply-chain artifacts")
    scan_start = workflow.index("Run Trivy image scan")
    scan_block = workflow[scan_start:]
    assert report_start < sbom_start < upload_start < scan_start
    assert "severity: CRITICAL,HIGH" in scan_block
    assert "exit-code: \"1\"" in scan_block
    assert "exit-code: \"0\"" in workflow
    assert "format: cyclonedx" in workflow
    assert "ai-memory-hub.cdx.json" in workflow
    assert "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7" in workflow


def test_dependency_review_workflow_blocks_disallowed_dependency_changes() -> None:
    workflow_text = Path(".github/workflows/dependency-review.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    steps = workflow["jobs"]["dependency-review"]["steps"]
    review_step = next(
        step
        for step in steps
        if step.get("uses")
        == "actions/dependency-review-action@a1d282b36b6f3519aa1f3fc636f609c47dddb294"
    )
    review_config = review_step["with"]

    assert "actions/dependency-review-action@a1d282b36b6f3519aa1f3fc636f609c47dddb294 # v5.0.0" in workflow_text
    assert review_config["warn-only"] is False
    assert review_config["vulnerability-check"] is True
    assert review_config["license-check"] is True


def test_storage_provider_live_jobs_wait_for_services() -> None:
    workflow = Path(".github/workflows/storage-providers.yml").read_text(encoding="utf-8")
    milvus_compose = Path("examples/storage_providers/milvus/compose.yaml").read_text(
        encoding="utf-8"
    )

    mongodb_wait = workflow.index("Wait for MongoDB")
    mongodb_test = workflow.index("Run MongoDB live test")
    assert mongodb_wait < mongodb_test
    assert "MongoClient('mongodb://127.0.0.1:27017'" in workflow
    assert ".admin.command('ping')" in workflow
    assert "image: rustfs/rustfs:1.0.0" in milvus_compose
    assert "image: minio/minio:" not in milvus_compose
    assert "image: quay.io/minio/minio:" not in milvus_compose
    assert "RUSTFS_ACCESS_KEY: minioadmin" in milvus_compose
    assert "RUSTFS_SECRET_KEY: minioadmin" in milvus_compose


def test_bruno_oauth_discovery_check_fails_with_diagnostics() -> None:
    workflow = Path(".github/workflows/bruno-integration.yml").read_text(encoding="utf-8")

    oauth_start = workflow.index("Verify OAuth resource-server challenge")
    auth_start = workflow.index("Seed bearer auth users and shared project")
    oauth_block = workflow[oauth_start:auth_start]
    assert "ready=false" in oauth_block
    assert "ready=true" in oauth_block
    assert 'if [ "$ready" != "true" ]; then' in oauth_block
    assert "challenge_status" in oauth_block
    assert 'test "$challenge_status" = "401"' in oauth_block
    assert "resource_metadata=" in oauth_block
    assert "metadata_status" in oauth_block
    assert 'test "$metadata_status" = "200"' in oauth_block
    assert "cat bruno-oauth-server.log" in oauth_block
    assert "rm bruno-oauth-server.pid" in oauth_block


def test_docker_publish_attests_published_image() -> None:
    workflow = Path(".github/workflows/docker-publish.yml").read_text(encoding="utf-8")

    assert "attestations: write" in workflow
    assert "artifact-metadata: write" in workflow
    assert "contents: write" in workflow
    assert "actions/attest@f6bf1532d7d6793fce74eac584813a8eee607999 # v4" in workflow
    assert "push-to-registry: true" in workflow
    assert "Checkout requested release tag" in workflow
    assert 'git checkout --detach "refs/tags/${RELEASE_TAG}"' in workflow
    assert "Build local image for release scan" in workflow
    assert "Scan release image before push" in workflow
    assert (
        "ghcr.io/aquasecurity/trivy@"
        "sha256:be1190afcb28352bfddc4ddeb71470835d16462af68d310f9f4bca710961a41e"
        in workflow
    )
    assert "--severity CRITICAL,HIGH" in workflow
    assert "--ignore-unfixed" in workflow
    assert "--exit-code 1" in workflow
    assert "/var/run/docker.sock:/var/run/docker.sock" in workflow
    assert "Smoke published image" in workflow
    assert '"${IMAGE}@${DIGEST}"' in workflow
    assert "127.0.0.1:8000:8000" in workflow
    assert "curl -fsS http://127.0.0.1:8000/ready" in workflow
    assert "Update release notes with published image digest" in workflow
    assert "gh release edit \"$RELEASE_TAG\" --notes-file release-notes.md" in workflow
    assert "ai-memory-hub-docker-digest:start" in workflow


def test_release_readiness_and_codeql_workflows_exist() -> None:
    release_readiness = Path(".github/workflows/release-readiness.yml").read_text(
        encoding="utf-8"
    )
    codeql = Path(".github/workflows/codeql.yml").read_text(encoding="utf-8")

    assert "name: release-readiness" in release_readiness
    assert "uv run python -m ruff check memory tests tools" in release_readiness
    assert "uv run python -m pyright" in release_readiness
    assert "uv run python tests/bruno/validate_files.py" in release_readiness
    assert "python -m pip install -r docs/requirements.txt" in release_readiness
    assert "mkdocs build --strict" in release_readiness
    assert "tools/validate_release_version.py" in release_readiness
    assert "github/codeql-action/init@0911ee96d2d6c8def97122c36c5cadd93829a4b4 # v4" in codeql
    assert "security-events: write" in codeql


def test_workflows_pin_third_party_actions_to_shas() -> None:
    workflow_paths = [
        *Path(".github/workflows").glob("*.yml"),
        *Path(".github/workflows").glob("*.yaml"),
        *Path(".github/actions").glob("**/action.yml"),
        *Path(".github/actions").glob("**/action.yaml"),
    ]
    for workflow_path in workflow_paths:
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        for reference in _workflow_uses(workflow):
            assert isinstance(reference, str), f"{workflow_path}: non-string uses value"
            assert _uses_immutable_reference(reference), f"{workflow_path}: {reference}"


@pytest.mark.parametrize(
    "ref",
    [
        "owner/action@main",
        "owner/action@master",
        "owner/action@stable",
        "owner/action@vNext",
        "owner/action@v4",
        "owner/action@0123456",
        "owner/action@${{ github.ref }}",
    ],
)
def test_external_action_references_reject_mutable_refs(ref: str) -> None:
    assert not _uses_immutable_reference(ref)


def test_workflow_reference_rules_allow_immutable_and_local_actions() -> None:
    assert _uses_immutable_reference("owner/action@0123456789abcdef0123456789abcdef01234567")
    assert _uses_immutable_reference("./.github/actions/local-action")
    assert _uses_immutable_reference(f"docker://alpine@sha256:{'a' * 64}")
    assert not _uses_immutable_reference("./.github/actions/local-action@main")
    assert not _uses_immutable_reference("docker://alpine:latest")


def test_e2e_ollama_uses_pinned_container_instead_of_install_script() -> None:
    workflow = Path(".github/workflows/pipeline.yml").read_text(encoding="utf-8")

    assert "curl -fsSL https://ollama.com/install.sh" not in workflow
    assert "OLLAMA_IMAGE: >-" in workflow
    assert "ollama/ollama:0.40.26@sha256:" in workflow
    assert "668c3d617fb5909328accbb74eb435e2fde5573a6b8227636c6d90fa0abf52b5" in workflow
    assert "docker run -d" in workflow
    assert "docker exec ollama-ci ollama pull nomic-embed-text" in workflow
    assert "docker rm -f ollama-ci" in workflow


def test_real_client_smoke_runs_on_prs_and_pushes() -> None:
    workflow = Path(".github/workflows/real-client-mcp-smoke.yml").read_text(
        encoding="utf-8"
    )

    assert "pull_request:" in workflow
    assert "push:" in workflow
    assert "branches: [main]" in workflow
    assert "name: Real-Client MCP Smoke" in workflow
