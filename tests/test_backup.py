"""Exercise the host backup script without real Docker, restic, or network calls."""

import os
from pathlib import Path
import subprocess

import pytest


@pytest.fixture
def backup(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    logs = tmp_path / "events"
    marker = "SECRET_MARKER"
    # Simulate successful tools unless the test asks for a specific failure.
    script = r"""#!/usr/bin/env bash
name=${0##*/}
echo "$name $*" >> "$EVENTS"
case $name in
  flock) [[ "$FAIL" != lock ]] ;;
  curl) sed -E 's|https://example.test/SECRET_MARKER|ping|g' >> "$EVENTS" ;;
  restic)
    echo "$RESTIC_REPOSITORY" >&2
    [[ "$FAIL" != upload ]] ;;
  docker)
    case "$*" in
      "ps "*)
        if [[ "$*" == *service=db* ]]; then
          echo abcdef123456
          if [[ "$FAIL" == duplicate ]]; then echo abcdef123457; fi
        else echo abcdef123458
        fi ;;
      "volume inspect "*)
        if [[ "$FAIL" == volume ]]; then echo other:ml_models; else echo audit:ml_models; fi ;;
      "inspect "*)
        if [[ "$FAIL" == mount ]]; then echo other_volume; else echo audit_ml_models; fi ;;
      *pg_dump*)
        if [[ "$FAIL" == dump ]]; then echo "SELECT SECRET_MARKER" >&2; exit 1; fi
        echo dump ;;
      *pg_restore*) [[ "$FAIL" != restore ]] ;;
      *"stat -c"*)
        if [[ "$FAIL" == changed && -e "$EVENTS.seen" ]]; then echo different; else echo original; fi
        touch "$EVENTS.seen" ;;
      *tar*) echo archive ;;
    esac ;;
esac
"""
    for command in ("docker", "curl", "restic", "flock"):
        path = tools / command
        path.write_text(script)
        path.chmod(0o700)

    def run(failure=""):
        env = dict(PATH=f"{tools}:{os.environ['PATH']}", COMPOSE_PROJECT="audit",
                   RESTIC_REPOSITORY=f"https://example.test/{marker}", RESTIC_PASSWORD=marker,
                   HEALTHCHECKS_URL=f"https://example.test/{marker}", EVENTS=str(logs),
                   BACKUP_TMP_DIR=str(tmp_path), FAIL=failure,
                   POSTGRES_ADMIN_USER="admin", POSTGRES_DATABASE="audit")
        if failure == "config":
            del env["RESTIC_PASSWORD"]
        if failure == "temp":
            env["BACKUP_TMP_DIR"] += "/missing"
        proc = subprocess.run(["bash", "scripts/backup.sh"], env=env, capture_output=True,
                              text=True, timeout=10)
        events = logs.read_text() if logs.exists() else ""
        assert marker not in events + proc.stderr + proc.stdout
        assert not list(tmp_path.glob("budget-backup.*"))
        return proc.returncode, events

    return run


@pytest.mark.parametrize("reason", ["config", "temp", "dump", "lock", "duplicate", "volume",
                                     "mount", "changed", "restore", "upload"])
def test_failure_cleans_up_and_pings_once(backup, reason):
    code, events = backup(reason)
    assert code != 0
    assert events.count("ping/fail") == 1
    if reason != "upload":
        assert "restic backup" not in events


def test_success_checks_dump_and_model_before_upload(backup):
    code, events = backup()
    assert code == 0
    assert "ping/start" in events and "ping/fail" not in events
    assert events.index("pg_dump") < events.index("pg_restore --list") < events.index("restic backup")
    assert "-Fc" in events and "ml_models.tar.gz" in events
    assert 'url = "ping"' in events
