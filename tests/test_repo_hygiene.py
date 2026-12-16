"""test_repo_hygiene.py — CI 与 Compose 的构建/交付基础约束。"""

from pathlib import Path

from mcttk.core.utils import PROJECT_ROOT


class TestCiInstall:
    def test_only_active_workflows_remain(self):
        workflows = Path(PROJECT_ROOT) / ".github" / "workflows"
        assert sorted(path.name for path in workflows.iterdir()) == ["ci.yml", "release.yml"]

    def test_ci_uses_locked_all_extras_install(self):
        text = (Path(PROJECT_ROOT) / ".github" / "workflows" / "ci.yml").read_text(
            encoding="utf-8"
        )

        assert "uv sync --locked --all-extras" in text

    def test_compose_passes_documented_log_switches(self):
        text = (Path(PROJECT_ROOT) / "docker-compose.yml").read_text(encoding="utf-8")

        assert "MCTTK_LOG_CONSOLE=" in text
        assert "MCTTK_LOG_CAPTURE=" in text

    def test_container_runs_non_root_and_base_image_is_pinned(self):
        dockerfile = (Path(PROJECT_ROOT) / "Dockerfile").read_text(encoding="utf-8")
        compose = (Path(PROJECT_ROOT) / "docker-compose.yml").read_text(encoding="utf-8")

        assert "@sha256:" in dockerfile
        assert "USER mcttk" in dockerfile
        assert 'user: "${MCTTK_UID:-1000}:${MCTTK_GID:-1000}"' in compose

    def test_git_dockerfile_accepts_pinned_ref(self):
        text = (Path(PROJECT_ROOT) / "Dockerfile.git").read_text(encoding="utf-8")

        assert "ARG MCTTK_REF" in text
        assert '@sha256:' in text
