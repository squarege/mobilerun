"""Real git, throwaway repos: what each machine keeps and what it gets."""

import os
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts/private_sync.sh"
OWN = ("config.yaml", "config/schedules.yaml", "config/credentials.yaml", "config/credentials.key")
LESSONS = "workflows/demo/recovery/lessons.jsonl"


class Machine:
    def __init__(self, root: Path, name: str):
        self.dir = root / name
        (self.dir / "scripts").mkdir(parents=True)
        shutil.copy(SCRIPT, self.dir / "scripts")
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        self.sync("init", str(root / "private.git"))

    def write(self, **files):
        for path, text in files.items():
            target = self.dir / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def read(self, path):
        target = self.dir / path
        return target.read_text() if target.exists() else None

    def own(self):
        return [self.read(path) for path in OWN]

    def git(self, *args):
        command = ["git", "--git-dir=.private.git", "--work-tree=.", "-c", "user.name=t", "-c", "user.email=t@t", *args]
        return subprocess.run(command, cwd=self.dir, env=self.env, check=True, capture_output=True, text=True).stdout

    def sync(self, *args, ok=True):
        done = subprocess.run(
            ["sh", "scripts/private_sync.sh", *args], cwd=self.dir, env=self.env, capture_output=True, text=True
        )
        assert (done.returncode == 0) is ok, done.stdout + done.stderr
        return done.stderr


def _settings(name):
    return {path: f"{name} {path}\n" for path in OWN}


def _server_with_settings_in_the_repo(root):
    """The state an earlier version of the script left behind: settings committed like any other file."""
    subprocess.run(["git", "init", "-q", "--bare", "-b", "mobilerun", str(root / "private.git")], check=True)
    server = Machine(root, "server")
    server.write(**_settings("server"), **{LESSONS: '{"n": 1}\n{"n": 2}\n', "workflows/demo/active.json": "2\n"})
    server.git("add", "-f", "config", "config.yaml", "workflows")
    server.git("commit", "-qm", "old")
    server.git("push", "-q", "origin", "HEAD:refs/heads/mobilerun")
    server.git("fetch", "-q", "origin")
    return server


def test_each_machine_keeps_its_settings_and_both_get_all_workflows_and_lessons(tmp_path):
    server = _server_with_settings_in_the_repo(tmp_path)
    laptop = Machine(tmp_path, "laptop")
    laptop.write(**_settings("laptop"), **{LESSONS: '{"n": 1}\n{"n": 3}\n', "workflows/demo/versions/0003/macro.json": "3\n"})
    # An earlier run committed the laptop's plain credentials and then stopped at a conflict.
    laptop.git("add", "-f", "config", "config.yaml")
    laptop.git("commit", "-qm", "never pushed")

    laptop.sync()
    server.write(**{"config.yaml": "server edited\n"})
    for machine in (server, laptop, server, laptop):
        machine.sync()

    assert laptop.own() == list(_settings("laptop").values())
    assert server.own() == ["server edited\n", *list(_settings("server").values())[1:]]
    for machine in (server, laptop):
        assert sorted(machine.read(LESSONS).split()) == sorted('{"n": 1} {"n": 2} {"n": 3}'.split())
        assert machine.read("workflows/demo/active.json") == "2\n"
        assert machine.read("workflows/demo/versions/0003/macro.json") == "3\n"
    assert "laptop" not in server.git("log", "-p", "origin/mobilerun", "--", *OWN)


def test_settings_pushed_by_a_machine_with_the_old_script_do_not_reach_the_others(tmp_path):
    server = _server_with_settings_in_the_repo(tmp_path)
    laptop = Machine(tmp_path, "laptop")
    laptop.write(**_settings("laptop"))
    laptop.sync()
    server.write(**{"config.yaml": "server v2\n", "workflows/demo/active.json": "4\n"})
    server.git("commit", "-qam", "old script")
    server.git("push", "-q", "origin", "HEAD:refs/heads/mobilerun")

    laptop.sync()

    assert laptop.own() == list(_settings("laptop").values())
    assert laptop.read("workflows/demo/active.json") == "4\n"


def test_a_new_machine_starts_from_the_settings_in_the_repo(tmp_path):
    server = _server_with_settings_in_the_repo(tmp_path)
    new = Machine(tmp_path, "new")
    new.sync("pull")
    assert new.own() == server.own()
    (new.dir / "config.yaml").unlink()
    new.sync("pull")
    assert new.read("config.yaml") is None


def test_the_same_version_made_on_both_machines_stops_the_sync_and_overwrites_nothing(tmp_path):
    server = _server_with_settings_in_the_repo(tmp_path)
    laptop = Machine(tmp_path, "laptop")
    clash = "workflows/demo/versions/0003/macro.json"
    server.write(**{clash: "server\n"})
    laptop.write(**{clash: "laptop\n"}, **_settings("laptop"))
    server.sync()

    assert clash in laptop.sync(ok=False)

    assert (server.read(clash), laptop.read(clash)) == ("server\n", "laptop\n")
    assert laptop.own() == list(_settings("laptop").values())
    assert server.git("show", f"origin/mobilerun:{clash}") == "server\n"
