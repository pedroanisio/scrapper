from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_compose_uses_environment_secrets_and_readiness_checks() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()

    assert "aYCbTjrq9SvcLy" not in compose
    assert "version:" not in compose
    assert "${POSTGRES_PASSWORD" in compose
    assert "healthcheck:" in compose
    assert "condition: service_healthy" in compose


def test_container_installs_release_package_as_non_root() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()

    assert "pip install --no-cache-dir ." in dockerfile
    assert "pip install --no-cache-dir -r requirements.txt" not in dockerfile
    assert "COPY --chown=app:app src ./src" in dockerfile
    assert "USER app" in dockerfile


def test_admin_templates_are_included_in_built_package() -> None:
    project = (ROOT / "pyproject.toml").read_text()

    assert "[tool.setuptools.package-data]" in project
    assert '"src.admin" = ["templates/*.html"]' in project


def test_readme_has_required_disclaimer_metadata() -> None:
    readme = (ROOT / "README.md").read_text()

    assert readme.startswith("---\ndisclaimer:")
    assert "generated_by:" in readme
    assert "[DISCLAIMER.md](./DISCLAIMER.md)" in readme
