"""Optional settings: absent, from the file, from the environment."""

import pytest

from footprint import config


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FOOTPRINT_HOME", str(tmp_path))
    for name in ("GITHUB_TOKEN", "FOOTPRINT_CONTACT", "FOOTPRINT_OLLAMA_URL", "FOOTPRINT_OLLAMA_MODEL"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_nothing_set_is_fine():
    assert "Authorization" not in config.github_headers()
    assert config.ollama_config() is None


def test_the_file_is_read(home):
    (home / ".env").write_text("# mine\nexport GITHUB_TOKEN='abc#1'  # free\n"
                               "FOOTPRINT_OLLAMA_URL=http://localhost:11434/ # local\n")
    assert config.github_headers()["Authorization"] == "Bearer abc#1"
    assert config.ollama_config() == ("http://localhost:11434", config.DEFAULT_MODEL)


def test_the_environment_wins(home, monkeypatch):
    (home / ".env").write_text("GITHUB_TOKEN=from-file\n")
    monkeypatch.setenv("GITHUB_TOKEN", "from-shell")
    assert config.github_headers()["Authorization"] == "Bearer from-shell"


@pytest.mark.parametrize("line", ["GITHUB_TOKEN=", "GITHUB_TOKEN= # todo", "GITHUB_TOKEN=''", "nonsense"])
def test_an_empty_setting_is_no_setting(home, line):
    (home / ".env").write_text(line + "\n")
    assert config.get("GITHUB_TOKEN") is None
