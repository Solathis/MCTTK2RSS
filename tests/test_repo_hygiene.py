"""test_repo_hygiene.py — CI 与 Compose 的构建/交付基础约束。"""

from pathlib import Path

from mcttk.core.utils import PROJECT_ROOT


class TestCiInstall:
    def test_ci_uses_locked_all_extras_install(self):
        text = (Path(PROJECT_ROOT) / ".github" / "workflows" / "ci.yml").read_text(
            encoding="utf-8"
        )

        assert "uv sync --locked --all-extras" in text

    def test_compose_passes_documented_log_switches(self):
        text = (Path(PROJECT_ROOT) / "docker-compose.yml").read_text(encoding="utf-8")

        assert "MCTTK_LOG_CONSOLE=" in text
        assert "MCTTK_LOG_CAPTURE=" in text
