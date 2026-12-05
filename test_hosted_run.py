"""Tests for shell wrappers (run.sh, hosted_run.sh) and local security checks (hosted_check.py).
Run: python3 test_hosted_run.py. Nothing here hits the network or pushes to GitHub."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import hosted_check

ROOT = Path(__file__).resolve().parent


def _run(cmd, cwd, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True)


def test_env_permissions_warns_when_group_or_world_readable():
    with tempfile.TemporaryDirectory() as tmp:
        env_file = Path(tmp) / ".env"
        assert "no local .env" in hosted_check.env_permissions(env_file)
        env_file.write_text("LEAGUE_ID=1\n")
        os.chmod(env_file, 0o644)
        try:
            hosted_check.env_permissions(env_file)
            raise AssertionError("expected mode 0644 to fail the check")
        except RuntimeError as err:
            assert "0644" in str(err) and "chmod 600" in str(err)
        os.chmod(env_file, 0o600)
        assert "0600" in hosted_check.env_permissions(env_file)


def test_run_sh_passes_script_name_safely_without_code_injection():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copy(ROOT / "run.sh", work / "run.sh")
        # Stub mailer that records its arguments; stub python avoids live DNS lookup in run.sh.
        (work / "mailer.py").write_text(
            "from pathlib import Path\n"
            "def send(subject, body):\n"
            "    Path('sent.txt').write_text(f'{subject}\\n---\\n{body}')\n"
            "    return True\n"
        )
        # Stub socket so run.sh's DNS readiness loop returns immediately offline.
        (work / "socket.py").write_text("def getaddrinfo(*a, **k): return []\n")
        injected = "evil'; Path('pwned').write_text('yes'); '"
        env = dict(os.environ, PYTHON=sys.executable, PYTHONPATH=str(work))
        result = _run(["bash", "run.sh", injected], cwd=work, env=env)
        assert result.returncode != 0
        assert not (work / "pwned").exists(), "argument must never execute as Python code"
        sent = (work / "sent.txt").read_text()
        assert sent.startswith(f"{injected} failed\n"), sent


def test_hosted_run_masks_derived_secrets_and_excludes_claim_probe_log():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        remote = tmp_path / "origin.git"
        work = tmp_path / "repo"
        runner_temp = tmp_path / "runner_temp"
        runner_temp.mkdir()

        # Local bare remote + clone containing hosted_run.sh, run.sh, and offline stubs.
        assert _run(["git", "init", "--bare", str(remote)], cwd=tmp_path).returncode == 0
        assert _run(["git", "clone", str(remote), str(work)], cwd=tmp_path).returncode == 0
        shutil.copy(ROOT / "hosted_run.sh", work / "hosted_run.sh")
        shutil.copy(ROOT / "run.sh", work / "run.sh")
        (work / "socket.py").write_text("def getaddrinfo(*a, **k): return []\n")
        (work / "season.py").write_text("import sys; sys.exit(0)\n")
        (work / "trades.py").write_text(
            "from pathlib import Path\n"
            "Path('logs').mkdir(exist_ok=True)\n"
            "Path('logs/claim_probe.log').write_text('memberId={SECRET}\\n')\n"
            "print('ok')\n"
        )
        _run(["git", "add", "-A"], cwd=work)
        _run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "init"], cwd=work)
        _run(["git", "push", "-u", "origin", "HEAD"], cwd=work)

        env = dict(
            os.environ,
            PYTHON=sys.executable,
            PYTHONPATH=str(work),
            RUNNER_TEMP=str(runner_temp),
            GITHUB_ACTIONS="true",
            GMAIL_APP_PASSWORD="abcd efgh ijkl mnop",
            SWID="{59224df3-3d81-436f-9fb4-ff816cb8c0bf}",
        )
        result = _run(["bash", "hosted_run.sh", "trades"], cwd=work, env=env)
        assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        assert "::add-mask::abcdefghijklmnop" in result.stdout
        assert "::add-mask::59224DF3-3D81-436F-9FB4-FF816CB8C0BF" in result.stdout
        assert "::add-mask::{59224DF3-3D81-436F-9FB4-FF816CB8C0BF}" in result.stdout
        assert "::add-mask::59224df3-3d81-436f-9fb4-ff816cb8c0bf" in result.stdout

        tree = _run(["git", "--git-dir", str(remote), "ls-tree", "-r", "--name-only", "bot-state"], cwd=tmp_path)
        assert tree.returncode == 0, tree.stderr
        files = tree.stdout.splitlines()
        assert "logs/claim_probe.log" not in files, f"claim_probe.log leaked to bot-state: {files}"
        assert any(f.startswith("logs/") and f.endswith(".log") for f in files), files


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(vars().items()) if name.startswith("test_")]
    failures = 0
    for name, fn in tests:
        try:
            fn()
            print(f"pass  {name}")
        except AssertionError as e:
            failures += 1
            print(f"FAIL  {name}: {e}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    sys.exit(1 if failures else 0)
