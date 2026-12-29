"""The guard that keeps private data out of this public repo, run by git itself."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FAKE = "A1b2C3d4" * 6  # secrets are put together here, so this file holds none


@pytest.fixture
def repo(tmp_path):
    """A new repo with the real hook, and a home folder with something private in it."""
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".footprint").mkdir(parents=True)
    (home / ".footprint" / "real.json").write_text('{"organisations": ["collected"]}')
    (work / "scripts").mkdir(parents=True)
    (work / ".githooks").mkdir()
    for name in ("scripts/private_data_guard.py", ".githooks/pre-commit"):
        (work / name).write_bytes((ROOT / name).read_bytes())
        (work / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.com")

    def git(*args):
        return subprocess.run(("git",) + args, cwd=work, env=env, capture_output=True, text=True)
    git("init", "-q")
    git("config", "core.hooksPath", ".githooks")
    git("add", "-A")
    assert git("commit", "-qm", "start").returncode == 0

    def commit(name, data):
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        git("add", "-f", "--", name)
        return git("commit", "-qm", "try")
    commit.git, commit.home, commit.work = git, home, work
    return commit


@pytest.mark.parametrize("name", ["favorites/favorites.db", "old.db-wal", ".env", ".env.local", "user_data_tiktok.json",
                                  "a b/ünï.sqlite3"])
def test_private_names_are_stopped(repo, name):
    r = repo(name, "x")
    assert r.returncode != 0 and "Commit stopped" in r.stderr and name in r.stderr


def test_a_renamed_database(repo, tmp_path):
    db = sqlite3.connect(tmp_path / "x")
    db.execute("create table saves (url)")
    db.close()
    assert "it is a database" in repo("notes.txt", (tmp_path / "x").read_bytes()).stderr


@pytest.mark.parametrize("secret", ["sk-ant-" + FAKE, "AIza" + FAKE[:35], "ghp_" + FAKE[:36], "ya29." + FAKE,
                                    "postgresql://postgres.abc:" + FAKE[:16] + "@db.abc.supabase.co:5432/postgres"])
def test_secrets_are_stopped_and_not_repeated(repo, secret):
    r = repo("config.py", f'KEY = "{secret}"')
    assert r.returncode != 0 and "looks like" in r.stderr and secret not in r.stderr


def test_a_real_secret_beside_an_invented_one(repo):
    address = "postgresql://postgres.abc:{}@db.abc.supabase.co:5432/postgres"
    assert repo("a.md", address.format("[YOUR-PASSWORD]")).returncode == 0
    assert repo("b.md", address.format("[YOUR-PASSWORD]") + "\n" + address.format(FAKE[:16])).returncode != 0


def test_a_copy_from_a_private_folder(repo):
    private = (repo.home / ".footprint" / "real.json").read_bytes()
    assert "private folder" in repo("tests/fixtures/orgs.json", private).stderr


def test_a_private_folder_of_your_own(repo):
    (repo.home / "Mine").mkdir()
    (repo.home / "Mine" / "labels.csv").write_text("save,topic\n1,Food")
    repo.git("config", "--add", "guard.privateFolder", str(repo.home / "Mine"))
    assert repo("labels.csv", "save,topic\n1,Food").returncode != 0


def test_what_is_staged_counts_not_what_is_on_disk(repo):
    (repo.work / "key.py").write_text("sk-ant-" + FAKE)
    repo.git("add", "key.py")
    (repo.work / "key.py").write_text("cleaned up")
    assert repo.git("commit", "-qm", "try").returncode != 0


def test_ordinary_work_goes_through(repo):
    assert repo("app.py", "print('hello')").returncode == 0
    assert repo(".env.example", "API_KEY=").returncode == 0
    repo.git("rm", "-q", "app.py")
    assert repo.git("commit", "-qm", "remove").returncode == 0


def test_nothing_in_this_repo_trips_it():
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    r = subprocess.run([sys.executable, "scripts/private_data_guard.py", "--all"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
