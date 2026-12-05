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
        # Stub mailer that records its arguments; stub socket avoids live DNS lookup in run.sh.
        (work / "mailer.py").write_text(
            "from pathlib import Path\n"
            "def send(subject, body):\n"
            "    Path('sent.txt').write_text(f'{subject}\\n---\\n{body}')\n"
            "    return True\n"
        )
        (work / "socket.py").write_text("def getaddrinfo(*a, **k): return []\n")
        injected = "evil'; Path('pwned').write_text('yes'); '.py"
        (work / injected).write_text("import sys; print('boom'); sys.exit(1)\n")
        env = dict(os.environ, PYTHON=sys.executable, PYTHONPATH=str(work))
        result = _run(["bash", "run.sh", injected], cwd=work, env=env)
        assert result.returncode == 1
        assert not (work / "pwned").exists(), "argument must never execute as Python code"
        sent = (work / "sent.txt").read_text()
        assert sent.startswith(f"{injected} failed\n"), sent


def test_run_sh_skips_fallback_alert_on_exit_code_2_but_exits_nonzero():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copy(ROOT / "run.sh", work / "run.sh")
        (work / "mailer.py").write_text(
            "from pathlib import Path\n"
            "def send(subject, body):\n"
            "    Path('sent.txt').write_text(subject)\n"
            "    return True\n"
        )
        (work / "socket.py").write_text("def getaddrinfo(*a, **k): return []\n")
        (work / "already_alerted.py").write_text("import sys; print('Error: 401'); sys.exit(2)\n")
        env = dict(os.environ, PYTHON=sys.executable, PYTHONPATH=str(work))
        result = _run(["bash", "run.sh", "already_alerted.py"], cwd=work, env=env)
        assert result.returncode == 2, "must still exit non-zero so GitHub Actions marks the run failed"
        assert not (work / "sent.txt").exists(), "exit 2 means the script already alerted"


def test_hosted_run_aborts_on_unreachable_remote_instead_of_creating_orphan_state():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        work = tmp_path / "repo"
        runner_temp = tmp_path / "runner_temp"
        runner_temp.mkdir()
        work.mkdir()
        assert _run(["git", "init", str(work)], cwd=tmp_path).returncode == 0
        assert _run(["git", "remote", "add", "origin", str(tmp_path / "does-not-exist.git")], cwd=work).returncode == 0
        shutil.copy(ROOT / "hosted_run.sh", work / "hosted_run.sh")
        shutil.copy(ROOT / "run.sh", work / "run.sh")
        (work / "socket.py").write_text("def getaddrinfo(*a, **k): return []\n")
        (work / "season.py").write_text("import sys; sys.exit(0)\n")
        (work / "trades.py").write_text("from pathlib import Path; Path('ran').write_text('1')\n")

        # Shorten sleep via PATH shim so the retry test runs instantaneously.
        shim = tmp_path / "bin"
        shim.mkdir()
        (shim / "sleep").write_text("#!/bin/sh\nexit 0\n")
        os.chmod(shim / "sleep", 0o755)
        env = dict(os.environ, PYTHON=sys.executable, PYTHONPATH=str(work), RUNNER_TEMP=str(runner_temp),
                   PATH=f"{shim}:{os.environ.get('PATH', '')}")
        result = _run(["bash", "hosted_run.sh", "trades"], cwd=work, env=env)
        assert result.returncode != 0
        assert "aborting rather than starting with empty state" in result.stderr
        assert not (work / "ran").exists(), "job must not run with empty orphan state on transient remote error"


def test_hosted_run_rebases_and_preserves_logs_on_concurrent_bot_state_push():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        remote = tmp_path / "origin.git"
        work = tmp_path / "repo"
        other = tmp_path / "other"
        runner_temp = tmp_path / "runner_temp"
        runner_temp.mkdir()

        assert _run(["git", "init", "--bare", str(remote)], cwd=tmp_path).returncode == 0
        assert _run(["git", "clone", str(remote), str(work)], cwd=tmp_path).returncode == 0
        shutil.copy(ROOT / "hosted_run.sh", work / "hosted_run.sh")
        shutil.copy(ROOT / "run.sh", work / "run.sh")
        (work / "socket.py").write_text("def getaddrinfo(*a, **k): return []\n")
        (work / "season.py").write_text("import sys; sys.exit(0)\n")
        # First run seeds bot-state.
        (work / "trades.py").write_text("print('seed run')\n")
        _run(["git", "add", "-A"], cwd=work)
        _run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "init"], cwd=work)
        _run(["git", "push", "-u", "origin", "HEAD"], cwd=work)

        shim = tmp_path / "bin"
        shim.mkdir()
        (shim / "sleep").write_text("#!/bin/sh\nexit 0\n")
        os.chmod(shim / "sleep", 0o755)
        env = dict(os.environ, PYTHON=sys.executable, PYTHONPATH=str(work), RUNNER_TEMP=str(runner_temp),
                   PATH=f"{shim}:{os.environ.get('PATH', '')}")
        assert _run(["bash", "hosted_run.sh", "trades"], cwd=work, env=env).returncode == 0

        # Second run: while trades.py executes, another writer pushes a conflicting monthly log append to bot-state!
        (work / "trades.py").write_text(
            "import subprocess\n"
            "from datetime import datetime\n"
            "from pathlib import Path\n"
            f"other = Path({str(other)!r})\n"
            f"subprocess.check_call(['git', 'clone', '-b', 'bot-state', {str(remote)!r}, str(other)])\n"
            "log = other / 'logs' / f\"{datetime.now():%Y-%m}.log\"\n"
            "with open(log, 'a') as f:\n"
            "    f.write('--- concurrent writer ---\\nfrom other job\\n\\n')\n"
            "subprocess.check_call(['git', '-C', str(other), 'add', '-A'])\n"
            "subprocess.check_call(['git', '-C', str(other), '-c', 'user.name=other', '-c', 'user.email=o@e', 'commit', '-m', 'other'])\n"
            "subprocess.check_call(['git', '-C', str(other), 'push', '-q', 'origin', 'bot-state'])\n"
            "print('second run output')\n"
        )
        result = _run(["bash", "hosted_run.sh", "trades"], cwd=work, env=env)
        assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        # Verify BOTH the concurrent writer's log lines AND second run's output exist on origin/bot-state!
        from datetime import datetime
        log_name = f"logs/{datetime.now():%Y-%m}.log"
        final_log = _run(["git", "--git-dir", str(remote), "show", f"bot-state:{log_name}"], cwd=tmp_path).stdout
        assert "from other job" in final_log and "second run output" in final_log, final_log
        assert not (runner_temp / "bot-state").exists(), "EXIT trap must clean up temporary worktree"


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


def test_hosted_run_gameday_precheck_skips_only_when_kickoffs_fresh_and_no_game_soon():
    import json
    import time
    from datetime import datetime, timedelta, timezone

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        remote = tmp_path / "origin.git"
        work = tmp_path / "repo"
        state_seed = tmp_path / "seed"
        runner_temp = tmp_path / "runner_temp"
        runner_temp.mkdir()

        assert _run(["git", "init", "--bare", str(remote)], cwd=tmp_path).returncode == 0
        assert _run(["git", "clone", str(remote), str(work)], cwd=tmp_path).returncode == 0
        shutil.copy(ROOT / "hosted_run.sh", work / "hosted_run.sh")
        shutil.copy(ROOT / "run.sh", work / "run.sh")
        (work / "socket.py").write_text("def getaddrinfo(*a, **k): return []\n")
        (work / "season.py").write_text("raise AssertionError('season.py should not run on no-op gameday')\n")
        (work / "lineup.py").write_text("raise AssertionError('lineup.py should not run on no-op gameday')\n")
        _run(["git", "add", "-A"], cwd=work)
        _run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "init"], cwd=work)
        _run(["git", "push", "-u", "origin", "HEAD"], cwd=work)

        def write_bot_state(payload):
            if state_seed.exists():
                shutil.rmtree(state_seed)
            state_seed.mkdir()
            (state_seed / "cache").mkdir()
            (state_seed / "cache" / "kickoffs.json").write_text(json.dumps(payload))
            _run(["git", "init"], cwd=state_seed)
            _run(["git", "checkout", "-b", "bot-state"], cwd=state_seed)
            _run(["git", "add", "-A"], cwd=state_seed)
            _run(["git", "-c", "user.name=test", "-c", "user.email=t@e", "commit", "-m", "state"], cwd=state_seed)
            _run(["git", "push", "-f", str(remote), "bot-state"], cwd=state_seed)

        now = datetime.now(timezone.utc)
        gh_out = tmp_path / "github_output.txt"
        env = dict(os.environ, PYTHON=sys.executable, PYTHONPATH=str(work), RUNNER_TEMP=str(runner_temp),
                   GITHUB_OUTPUT=str(gh_out))

        # 1. Fresh kickoffs.json, next game is 5 hours away -> precheck skips AND standalone gameday skips season.py!
        write_bot_state({"fetched_at": time.time(), "kickoffs": [(now + timedelta(hours=5)).isoformat()]})
        gh_out.write_text("")
        res = _run(["bash", "hosted_run.sh", "--precheck", "gameday"], cwd=work, env=env)
        assert res.returncode == 0 and "skip=true" in gh_out.read_text(), gh_out.read_text()
        res_full = _run(["bash", "hosted_run.sh", "gameday"], cwd=work, env=env)
        assert res_full.returncode == 0 and "skipping season.py" in res_full.stdout, res_full.stdout + res_full.stderr

        # 2. Fresh kickoffs.json, game kicks off in 45 minutes -> precheck does NOT skip.
        write_bot_state({"fetched_at": time.time(), "kickoffs": [(now + timedelta(minutes=45)).isoformat()]})
        gh_out.write_text("")
        res = _run(["bash", "hosted_run.sh", "--precheck", "gameday"], cwd=work, env=env)
        assert res.returncode == 0 and "skip=false" in gh_out.read_text(), gh_out.read_text()

        # 3. Stale kickoffs.json (> 24h) with no game soon -> precheck does NOT skip so lineup.py refreshes it.
        write_bot_state({"fetched_at": time.time() - 2 * 86400, "kickoffs": [(now + timedelta(hours=5)).isoformat()]})
        gh_out.write_text("")
        res = _run(["bash", "hosted_run.sh", "--precheck", "gameday"], cwd=work, env=env)
        assert res.returncode == 0 and "skip=false" in gh_out.read_text(), gh_out.read_text()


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
