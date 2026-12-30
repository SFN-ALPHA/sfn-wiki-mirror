"""Qualifies `deploy/wiki-mirror` the way the installer ships it: run through its symlink.

The installer links `/usr/local/bin/wiki-mirror` and `/usr/sbin/wiki-mirror` to
`<checkout>/deploy/wiki-mirror`, and the command finds the checkout, the virtualenv and
`update.sh` from where that link points. A
path computed with the wrong number of levels breaks `update`, `key`, `search` and `status` at
once and silently passes every test that only parses the file, which is how it happened after
the deploy files moved up a directory. So the file is copied into a fake checkout
(`app/deploy/wiki-mirror`, a stub `app/.venv/bin/python`, a stub `app/deploy/update.sh`), run
through a symlink in a separate `bin/`, and each verb is asked which stub it reached. `id` is
stubbed, since the command checks for root with `id -u`. `status` is run over stubbed `curl`
(the health reply), `systemctl` and `nft` (real `nft list counters` output from
`tests/fixtures/deploy/`), with the real interpreter standing in for the virtualenv's, and its
output is read: the semantic index, the maintenance record, the schedule and the firewall counters,
and the warning when the installed ruleset differs from the one the checkout renders (a stubbed
`install.sh --show-firewall`), and the build line, which reads the build state in the health reply
as well as systemd's Result (and systemd's alone when the API does not answer), and flags a state
left in progress with an idle unit and a free build lock (a real flock on a scratch lock file).
`search` is qualified over a recording `curl`: the mode, the limit, the `--` that ends the
options, and a service error's reason. `embed-now` is qualified over a recording `systemctl` and
`runuser`: the plain start, `--full` and `--repair` (each writes the one-line argument file the
unit reads, `EMBED_ARGS=`, `EMBED_ARGS=--full` or `EMBED_ARGS=--repair`, 0644 whatever the umask;
a plain start replaces either flag, and the unit's default without the file is `--catch-up-only`),
`--dry-run` and `--repair --dry-run` (the foreground plan or sweep as the sync user, the program's
exit code passed on, no key file read, nothing started), and the refusals: a run or a build
already going (a dry run refuses on any active state, a retry wait included), and an unknown or
conflicting argument. `pages-now` is qualified over the same recorder: the start, and the refusals
(the pages, build or embed unit active or waiting to retry, the build lock held); `embed-now` and
`build-now` refuse in turn while a pages pass is running. The reader's two lines in `status` are
qualified over a stub `systemctl` answering per unit and a real state file
read by the real interpreter. The only wall clock is the child process's own, in "minutes ago".

See deploy/README.md and docs/OPERATIONS.md ("The `wiki-mirror` commands").
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
CLI = DEPLOY / "wiki-mirror"
BASH = shutil.which("bash")

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(BASH is None, reason="wiki-mirror needs bash"),
]


@dataclass
class Installed:
    """A scratch box laid out as the installer lays it out."""

    root: Path

    @property
    def app(self) -> Path:
        """The checkout the command must find from its own location."""
        return self.root / "app"

    @property
    def link(self) -> Path:
        """The symlink standing in for /usr/local/bin/wiki-mirror."""
        return self.root / "bin" / "wiki-mirror"

    def run(
        self, *args: str, uid: str = "0", env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run the command through its symlink as user `uid` (what the stub `id -u` says).

        `env` adds environment variables, for example the installed firewall's path.
        """
        environment = {
            **os.environ,
            "PATH": f"{self.root / 'stubs'}:{os.environ['PATH']}",
            "CONF_DIR": str(self.root / "conf"),
            "STUB_UID": uid,
            **(env or {}),
        }
        environment.pop("APP_DIR", None)
        assert BASH is not None
        return subprocess.run(  # noqa: S603 - fixed argv, a repo script run through a symlink
            [str(self.link), *args],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


def _executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def installed(tmp_path: Path) -> Installed:
    """The command in a fake checkout, reachable only through a symlink in another directory."""
    box = Installed(tmp_path)
    (box.app / "deploy").mkdir(parents=True)
    shutil.copy(CLI, box.app / "deploy" / "wiki-mirror")
    (box.app / "deploy" / "wiki-mirror").chmod(0o755)
    _executable(box.app / "deploy" / "update.sh", '#!/bin/sh\necho "update-stub $0 $*"\n')
    _executable(box.app / ".venv" / "bin" / "python", '#!/bin/sh\necho "python-stub $0 $*"\n')
    _executable(tmp_path / "stubs" / "id", '#!/bin/sh\necho "${STUB_UID:-0}"\n')
    (tmp_path / "conf").mkdir()
    box.link.parent.mkdir()
    box.link.symlink_to("../app/deploy/wiki-mirror")
    return box


def test_cli_update_runs_the_update_script_of_the_checkout_it_is_linked_into(
    installed: Installed,
) -> None:
    result = installed.run("update", "--accept-format-change")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (
        f"update-stub {installed.app / 'deploy' / 'update.sh'} --accept-format-change"
    )


@pytest.mark.parametrize(
    "verb", [("key", "list"), ("key", "add", "agent"), ("key", "revoke", "agent")]
)
def test_cli_key_runs_the_virtualenv_python_of_the_checkout_it_is_linked_into(
    installed: Installed, verb: tuple[str, ...]
) -> None:
    result = installed.run(*verb)
    assert result.returncode == 0, result.stderr
    interpreter = installed.app / ".venv" / "bin" / "python"
    assert result.stdout.strip() == (
        f"python-stub {interpreter} -I -m wiki_mirror "
        f"--config {installed.root / 'conf' / 'mirror.yaml'} {' '.join(verb)}"
    )


def test_cli_without_root_refuses_the_verbs_that_need_it_and_runs_nothing(
    installed: Installed,
) -> None:
    for verb in (("update",), ("key", "list"), ("status",)):
        result = installed.run(*verb, uid="1000")
        assert result.returncode == 1
        assert "needs root" in result.stderr
        assert result.stdout == ""


def test_cli_help_needs_no_root_and_prints_the_usage_block(installed: Installed) -> None:
    result = installed.run("--help", uid="1000")
    assert result.returncode == 0, result.stderr
    assert "wiki-mirror update" in result.stdout
    assert "wiki-mirror key add <name>" in result.stdout


def _systemd_stubs(installed: Installed, *, active: str = "inactive") -> Path:
    """Stub `systemctl` (recording its calls) and `journalctl`; return the call log's path."""
    stubs = installed.root / "stubs"
    log = stubs / "calls.log"
    _executable(
        stubs / "systemctl",
        '#!/bin/sh\necho "systemctl $*" >> "$(dirname "$0")/calls.log"\n'
        f'case "$1" in is-active) echo {active} ;; show) echo ;; esac\n',
    )
    _executable(stubs / "journalctl", '#!/bin/sh\necho "journalctl $*"\n')
    return log


def _embed_env(installed: Installed) -> dict[str, str]:
    """The paths `embed-now` writes and runs in, moved into the scratch box (it is not root's)."""
    return {
        "EMBED_ARGS_FILE": str(installed.root / "run" / "wiki-mirror" / "embed.args"),
        "DATA_DIR": str(installed.root / "data"),
        "SYNC_USER": "sync-stub",
    }


def _by_unit_systemd_stubs(installed: Installed, *, active: dict[str, str]) -> Path:
    """Stub `systemctl` answering `is-active` per unit (default `inactive`); return the call log.

    `active` maps a unit name to what it answers, for example `{"wiki-mirror-build.service":
    "activating"}`. `show` answers nothing, so a unit that is active is never in `auto-restart`.
    """
    stubs = installed.root / "stubs"
    answers = "".join(f"{unit}) echo {state} ;; " for unit, state in active.items())
    _executable(
        stubs / "systemctl",
        '#!/bin/sh\necho "systemctl $*" >> "$(dirname "$0")/calls.log"\n'
        f'case "$1" in is-active) case "$2" in {answers}*) echo inactive ;; esac ;; '
        "show) echo ;; esac\n",
    )
    return stubs / "calls.log"


def _runuser_stub(installed: Installed) -> None:
    """Stub `runuser`: print what it was asked to run and where, and exit as STUB_RUNUSER_STATUS."""
    _executable(
        installed.root / "stubs" / "runuser",
        '#!/bin/sh\necho "runuser $*"\necho "cwd $(pwd)"\nexit "${STUB_RUNUSER_STATUS:-0}"\n',
    )


def test_cli_embed_now_resets_the_start_limit_and_starts_the_embed_unit(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed)
    result = installed.run("embed-now", env=_embed_env(installed))
    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert calls[-2:] == [
        "systemctl reset-failed wiki-mirror-embed.service",
        "systemctl start --no-block wiki-mirror-embed.service",
    ]
    assert "wiki-mirror logs embed" in result.stdout


def test_cli_embed_now_while_a_run_is_going_refuses_and_starts_nothing(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed, active="active")
    result = installed.run("embed-now", env=_embed_env(installed))
    assert result.returncode == 1
    assert "already going" in result.stderr
    assert "start" not in log.read_text(encoding="utf-8")


def test_cli_embed_now_needs_root(installed: Installed) -> None:
    result = installed.run("embed-now", uid="1000")
    assert result.returncode == 1
    assert "needs root" in result.stderr


def test_cli_embed_now_full_leaves_the_flag_for_the_unit_then_starts_it(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed)
    env = _embed_env(installed)
    args_file = Path(env["EMBED_ARGS_FILE"])
    result = installed.run("embed-now", "--full", env=env)
    assert result.returncode == 0, result.stderr
    # What the unit's `EnvironmentFile=-/run/wiki-mirror/embed.args` reads; the directory was made.
    assert args_file.read_text(encoding="utf-8") == "EMBED_ARGS=--full\n"
    assert args_file.stat().st_mode & 0o777 == 0o644
    assert log.read_text(encoding="utf-8").splitlines()[-1] == (
        "systemctl start --no-block wiki-mirror-embed.service"
    )
    assert "Full embedding run" in result.stdout
    assert "wiki-mirror logs embed" in result.stdout


def test_cli_embed_now_full_leaves_the_file_world_readable_whatever_the_umask(
    installed: Installed,
) -> None:
    _systemd_stubs(installed)
    env = _embed_env(installed)
    # The file is written as root, whose umask may be 077; the unit's manager reads it as root,
    # but the file is 0644 by decision (nothing in it is secret), not by the umask it was made in.
    script = f'umask 077; exec "{installed.link}" embed-now --full'
    environment = {
        **os.environ,
        "PATH": f"{installed.root / 'stubs'}:{os.environ['PATH']}",
        "CONF_DIR": str(installed.root / "conf"),
        "STUB_UID": "0",
        **env,
    }
    environment.pop("APP_DIR", None)
    result = subprocess.run(  # noqa: S603 - fixed argv, a repo script run through a symlink
        [str(BASH), "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert Path(env["EMBED_ARGS_FILE"]).stat().st_mode & 0o777 == 0o644


def test_cli_plain_embed_now_writes_an_empty_argument_that_overrides_the_units_default(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed)
    env = _embed_env(installed)
    args_file = Path(env["EMBED_ARGS_FILE"])
    result = installed.run("embed-now", env=env)
    assert result.returncode == 0, result.stderr
    # The unit's own default is `--catch-up-only`; an empty value from the file is the plain run
    # (a catch-up, a first full run, or the resume of an unfinished one).
    assert args_file.read_text(encoding="utf-8") == "EMBED_ARGS=\n"
    assert args_file.stat().st_mode & 0o777 == 0o644
    assert log.read_text(encoding="utf-8").splitlines()[-1] == (
        "systemctl start --no-block wiki-mirror-embed.service"
    )
    assert "Full embedding run" not in result.stdout


def test_cli_plain_embed_now_replaces_a_flag_left_by_an_earlier_full_run(
    installed: Installed,
) -> None:
    _systemd_stubs(installed)
    env = _embed_env(installed)
    args_file = Path(env["EMBED_ARGS_FILE"])
    assert installed.run("embed-now", "--full", env=env).returncode == 0
    assert args_file.read_text(encoding="utf-8") == "EMBED_ARGS=--full\n"
    result = installed.run("embed-now", env=env)
    assert result.returncode == 0, result.stderr
    assert args_file.read_text(encoding="utf-8") == "EMBED_ARGS=\n"
    assert "Full embedding run" not in result.stdout


def test_cli_embed_now_full_while_a_run_is_going_refuses_and_leaves_no_flag(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed, active="active")
    env = _embed_env(installed)
    result = installed.run("embed-now", "--full", env=env)
    assert result.returncode == 1
    assert "already going" in result.stderr
    assert not Path(env["EMBED_ARGS_FILE"]).exists()
    assert "start" not in log.read_text(encoding="utf-8")


def test_cli_embed_now_while_a_build_is_running_refuses_and_starts_nothing(
    installed: Installed,
) -> None:
    log = _by_unit_systemd_stubs(installed, active={"wiki-mirror-build.service": "activating"})
    env = _embed_env(installed)
    result = installed.run("embed-now", "--full", env=env)
    assert result.returncode == 1
    assert "a build is running" in result.stderr
    assert not Path(env["EMBED_ARGS_FILE"]).exists()
    assert "start" not in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "arguments",
    [
        ("--force",),
        ("--full", "--dry-run"),
        ("--dry-run", "x"),
        ("--repair", "--full"),
        ("--full", "--repair"),
        ("--repair", "x"),
        ("--repair", "--dry-run", "--full"),
    ],
)
def test_cli_embed_now_with_an_unknown_or_conflicting_argument_is_a_usage_error(
    installed: Installed, arguments: tuple[str, ...]
) -> None:
    log = _systemd_stubs(installed)
    result = installed.run("embed-now", *arguments, env=_embed_env(installed))
    assert result.returncode == 1
    assert "usage: wiki-mirror embed-now [--dry-run|--full|--repair [--dry-run]]" in result.stderr
    assert not log.exists(), "systemd was not asked anything"


def test_cli_embed_now_repair_leaves_the_flag_for_the_unit_then_starts_it(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed)
    env = _embed_env(installed)
    args_file = Path(env["EMBED_ARGS_FILE"])
    result = installed.run("embed-now", "--repair", env=env)
    assert result.returncode == 0, result.stderr
    assert args_file.read_text(encoding="utf-8") == "EMBED_ARGS=--repair\n"
    assert args_file.stat().st_mode & 0o777 == 0o644
    assert log.read_text(encoding="utf-8").splitlines()[-2:] == [
        "systemctl reset-failed wiki-mirror-embed.service",
        "systemctl start --no-block wiki-mirror-embed.service",
    ]
    assert "Repair run started" in result.stdout
    assert "Full embedding run" not in result.stdout
    assert "wiki-mirror logs embed" in result.stdout


def test_cli_plain_embed_now_replaces_a_flag_left_by_an_earlier_repair(
    installed: Installed,
) -> None:
    _systemd_stubs(installed)
    env = _embed_env(installed)
    args_file = Path(env["EMBED_ARGS_FILE"])
    assert installed.run("embed-now", "--repair", env=env).returncode == 0
    assert args_file.read_text(encoding="utf-8") == "EMBED_ARGS=--repair\n"
    result = installed.run("embed-now", env=env)
    assert result.returncode == 0, result.stderr
    assert args_file.read_text(encoding="utf-8") == "EMBED_ARGS=\n"
    assert "Repair run started" not in result.stdout


def test_cli_embed_now_repair_while_a_run_is_going_refuses_and_leaves_no_flag(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed, active="active")
    env = _embed_env(installed)
    result = installed.run("embed-now", "--repair", env=env)
    assert result.returncode == 1
    assert "already going" in result.stderr
    assert not Path(env["EMBED_ARGS_FILE"]).exists()
    assert "start" not in log.read_text(encoding="utf-8")


def test_cli_embed_now_repair_while_a_build_is_running_refuses_and_starts_nothing(
    installed: Installed,
) -> None:
    log = _by_unit_systemd_stubs(installed, active={"wiki-mirror-build.service": "activating"})
    env = _embed_env(installed)
    result = installed.run("embed-now", "--repair", env=env)
    assert result.returncode == 1
    assert "a build is running" in result.stderr
    assert not Path(env["EMBED_ARGS_FILE"]).exists()
    assert "start" not in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("arguments", [("--repair", "--dry-run"), ("--dry-run", "--repair")])
def test_cli_embed_now_repair_dry_run_runs_the_sweep_in_the_foreground_as_the_sync_user(
    installed: Installed, arguments: tuple[str, ...]
) -> None:
    log = _systemd_stubs(installed)
    _runuser_stub(installed)
    env = _embed_env(installed)
    Path(env["DATA_DIR"]).mkdir()
    result = installed.run("embed-now", *arguments, env=env)
    assert result.returncode == 0, result.stderr
    interpreter = installed.app / ".venv" / "bin" / "python"
    assert result.stdout.splitlines() == [
        f"runuser -u sync-stub -- env -i PATH=/usr/bin:/bin {interpreter} -I -m wiki_mirror "
        f"--config {installed.root / 'conf' / 'mirror.yaml'} embed --repair --dry-run",
        f"cwd {env['DATA_DIR']}",
    ]
    # Nothing was started and no flag was left: it is not a run of the unit.
    assert "start" not in log.read_text(encoding="utf-8")
    assert not Path(env["EMBED_ARGS_FILE"]).exists()


def test_cli_embed_now_repair_dry_run_passes_the_programs_exit_code_on(
    installed: Installed,
) -> None:
    _systemd_stubs(installed)
    _runuser_stub(installed)
    env = _embed_env(installed)
    Path(env["DATA_DIR"]).mkdir()
    # 2 is the program's refusal (a catch-up is pending, the store is the wrong size).
    result = installed.run(
        "embed-now", "--repair", "--dry-run", env={**env, "STUB_RUNUSER_STATUS": "2"}
    )
    assert result.returncode == 2


@pytest.mark.parametrize("busy", ["wiki-mirror-embed.service", "wiki-mirror-build.service"])
@pytest.mark.parametrize("state", ["active", "activating"])
def test_cli_embed_now_repair_dry_run_while_the_embed_or_build_unit_is_active_refuses(
    installed: Installed, busy: str, state: str
) -> None:
    _by_unit_systemd_stubs(installed, active={busy: state})
    _runuser_stub(installed)
    env = _embed_env(installed)
    Path(env["DATA_DIR"]).mkdir()
    result = installed.run("embed-now", "--repair", "--dry-run", env=env)
    assert result.returncode == 1
    assert "runuser" not in result.stdout
    assert "follow it with: wiki-mirror logs" in result.stderr


def test_cli_embed_now_dry_run_runs_the_plan_in_the_foreground_as_the_sync_user(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed)
    _runuser_stub(installed)
    env = _embed_env(installed)
    Path(env["DATA_DIR"]).mkdir()
    result = installed.run("embed-now", "--dry-run", env=env)
    assert result.returncode == 0, result.stderr
    interpreter = installed.app / ".venv" / "bin" / "python"
    assert result.stdout.splitlines() == [
        f"runuser -u sync-stub -- env -i PATH=/usr/bin:/bin {interpreter} -I -m wiki_mirror "
        f"--config {installed.root / 'conf' / 'mirror.yaml'} embed --dry-run",
        f"cwd {env['DATA_DIR']}",
    ]
    # Nothing was started and no flag was left: it is not a run of the unit.
    assert "start" not in log.read_text(encoding="utf-8")
    assert not Path(env["EMBED_ARGS_FILE"]).exists()


def test_cli_embed_now_dry_run_passes_the_programs_exit_code_on(installed: Installed) -> None:
    _systemd_stubs(installed)
    _runuser_stub(installed)
    env = _embed_env(installed)
    Path(env["DATA_DIR"]).mkdir()
    # 2 is a refusal of the program (the safety valve, a store gone): the operator's script sees it.
    result = installed.run("embed-now", "--dry-run", env={**env, "STUB_RUNUSER_STATUS": "2"})
    assert result.returncode == 2


def test_cli_embed_now_dry_run_never_reads_the_embedding_key_file(installed: Installed) -> None:
    _systemd_stubs(installed)
    _runuser_stub(installed)
    env = _embed_env(installed)
    Path(env["DATA_DIR"]).mkdir()
    (installed.root / "conf" / "embedding.env").write_text(
        "EMBEDDING_API_KEY=sentinel-key\n", encoding="utf-8"
    )
    result = installed.run("embed-now", "--dry-run", env=env)
    assert result.returncode == 0, result.stderr
    assert "sentinel-key" not in result.stdout + result.stderr


@pytest.mark.parametrize("busy", ["wiki-mirror-embed.service", "wiki-mirror-build.service"])
@pytest.mark.parametrize("state", ["active", "activating"])
def test_cli_embed_now_dry_run_while_the_embed_or_build_unit_is_active_refuses_and_runs_nothing(
    installed: Installed, busy: str, state: str
) -> None:
    # `activating` is a oneshot running its process, and also the wait between retries
    # (auto-restart): a dry run must not start in either, or the unit would meet its lock.
    _by_unit_systemd_stubs(installed, active={busy: state})
    _runuser_stub(installed)
    env = _embed_env(installed)
    Path(env["DATA_DIR"]).mkdir()
    result = installed.run("embed-now", "--dry-run", env=env)
    assert result.returncode == 1
    assert "runuser" not in result.stdout
    assert "follow it with: wiki-mirror logs" in result.stderr


def test_cli_logs_embed_shows_the_embed_units_journal(installed: Installed) -> None:
    _systemd_stubs(installed)
    result = installed.run("logs", "embed")
    assert result.returncode == 0, result.stderr
    # An idle oneshot has nothing to follow: its recent history, like the build unit's.
    assert result.stdout.strip() == "journalctl -u wiki-mirror-embed.service -n 100 --no-pager"


def test_cli_an_unknown_command_names_embed_now_among_the_commands(installed: Installed) -> None:
    result = installed.run("frobnicate")
    assert result.returncode == 1
    assert "embed-now" in result.stderr


def test_cli_help_lists_embed_now(installed: Installed) -> None:
    result = installed.run("--help", uid="1000")
    assert "wiki-mirror embed-now" in result.stdout
    assert "embed" in result.stdout


def test_cli_app_dir_override_still_wins_over_the_location_it_was_found_at(
    installed: Installed, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    _executable(other / "deploy" / "update.sh", '#!/bin/sh\necho "other-stub"\n')
    environment = {
        **os.environ,
        "PATH": f"{tmp_path / 'stubs'}:{os.environ['PATH']}",
        "APP_DIR": str(other),
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, a repo script run through a symlink
        [str(installed.link), "update"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.stdout.strip() == "other-stub"


def test_cli_logs_maintain_shows_the_maintain_units_journal(installed: Installed) -> None:
    _systemd_stubs(installed)
    result = installed.run("logs", "maintain")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "journalctl -u wiki-mirror-maintain.service -n 100 --no-pager"


def test_cli_logs_names_maintain_among_the_logs_it_knows(installed: Installed) -> None:
    result = installed.run("logs", "frobnicate")
    assert result.returncode == 1
    assert "maintain" in result.stderr


def test_cli_help_lists_the_maintain_log(installed: Installed) -> None:
    result = installed.run("--help", uid="1000")
    assert "maintain" in result.stdout


# -- `wiki-mirror status` ----------------------------------------------------------------------

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_API_KEY = "k" * 40


def _health_body(**overrides: object) -> dict[str, object]:
    """A health reply in the shape the API returns, healthy, with no semantic index."""
    body: dict[str, object] = {
        "status": "ok",
        "reasons": [],
        "snapshot": "2026-10-01",
        "applied_snapshot": "20261001",
        "articles": 7000000,
        "passages": 41590915,
        "collection": "wikipedia_lexical_20261001",
        "build": {"phase": "serving"},
        "update": None,
        "semantic": None,
        "maintenance": None,
        "search_modes": ["lexical"],
    }
    return {**body, **overrides}


def _fresh_record(**unit: object) -> dict[str, object]:
    """The fixture maintenance record, run just now (the CLI measures its age on the real clock)."""
    record = json.loads(
        (_FIXTURES / "maintenance" / "maintenance_after_crash.json").read_text(encoding="utf-8")
    )
    record["ran_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    record["qdrant"].update(unit)
    assert isinstance(record, dict)
    return record


def _semantic(**fields: object) -> dict[str, object]:
    """A `semantic` block as the API returns it for the recorded yellow collection."""
    block: dict[str, object] = {
        "collection": "wikipedia_semantic_20261001",
        "status": "yellow",
        "optimizer_status": "ok",
        "points": 41590915,
        "indexed_vectors": 25855559,
        "segments": 85,
        "complete": True,
        "searchable_reason": None,
    }
    return {**block, **fields}


def _status_box(
    installed: Installed,
    health: dict[str, object],
    *,
    enabled: str = "",
    timers: str | None = None,
    build_result: str = "",
    build_active: str = "inactive",
) -> None:
    """Stub everything `status` reaches: a real Python, the key file, curl, systemctl, nft.

    Args:
        installed: The scratch box.
        health: What the API's health route answers.
        enabled: Space-separated unit names `systemctl is-enabled` reports enabled.
        timers: What `systemctl list-timers` knows, one line per timer, in its own format
            (default: the recorded output for the three timers). The stub prints the line
            of the unit it is asked about, and nothing for a unit with no line.
        build_result: What `systemctl show <unit> -p Result --value` prints (a real unit's
            Result is `success` or a failure word such as `exit-code`); empty prints a blank
            line, as the stub always did. Any other property prints a blank line.
        build_active: What `systemctl is-active` says of the build unit ("inactive" between
            runs of a oneshot, "activating" or "active" while one runs); every other unit is
            active.
    """
    stubs = installed.root / "stubs"
    # `status` parses the health JSON with the venv's Python; the default stub only echoes.
    _executable(
        installed.app / ".venv" / "bin" / "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'
    )
    (installed.root / "conf" / "mirror.env").write_text(
        f"WIKI_MIRROR_API_KEY={_API_KEY}\n", encoding="utf-8"
    )
    body = stubs / "health.json"
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text(json.dumps(health), encoding="utf-8")
    _executable(
        stubs / "curl",
        f'#!/bin/sh\necho "$*" >> "$(dirname "$0")/curl.args"\ncat "{body}"\n',
    )
    timer_lines = stubs / "list_timers.txt"
    timer_lines.write_text(
        timers
        if timers is not None
        else (_FIXTURES / "systemd" / "list_timers.txt").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _executable(
        stubs / "systemctl",
        "#!/bin/sh\n"
        'case "$1" in\n'
        f'  is-active) if [ "$2" = wiki-mirror-build.service ]; then echo {build_active};'
        " else echo active; fi ;;\n"
        f'  is-enabled) case " {enabled} " in *" $2 "*) echo enabled ;;'
        " *) echo disabled ;; esac ;;\n"
        f'  show) if [ "$4" = Result ]; then echo "{build_result}"; else echo; fi ;;\n'
        # The unit is asked about by name ($2); the real command prints one line per timer.
        f'  list-timers) grep -F " $2 " "{timer_lines}" || true ;;\n'
        "esac\n",
    )
    _executable(
        stubs / "nft",
        f'#!/bin/sh\ncat "{_FIXTURES / "deploy" / "nft_list_counters.txt"}"\n',
    )


def _status(installed: Installed, health: dict[str, object], **kwargs: str) -> str:
    """Run `status` over a box whose API answers `health`; return stdout."""
    _status_box(installed, health, **kwargs)
    result = installed.run("status")
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_cli_status_semantic_green_is_ready_with_its_passage_count(installed: Installed) -> None:
    out = _status(installed, _health_body(semantic=_semantic(status="green")))
    assert "ready (41,590,915 passages)" in out


def test_cli_status_semantic_yellow_shows_how_far_the_graph_is(installed: Installed) -> None:
    out = _status(installed, _health_body(semantic=_semantic()))
    assert "building its search graph (25,855,559 of 41,590,915 indexed)" in out
    assert "embedding run complete" in out


def test_cli_status_semantic_grey_says_the_maintenance_job_resumes_it(installed: Installed) -> None:
    out = _status(installed, _health_body(semantic=_semantic(status="grey")))
    assert "paused - the maintenance job resumes it within 15 minutes" in out


def test_cli_status_semantic_optimizer_error_shows_qdrants_text(installed: Installed) -> None:
    out = _status(
        installed,
        _health_body(
            semantic=_semantic(status="red", optimizer_status="error: no space left on device")
        ),
    )
    assert "optimizer failed: no space left on device" in out


def test_cli_status_semantic_incomplete_run_is_said(installed: Installed) -> None:
    out = _status(installed, _health_body(semantic=_semantic(complete=False)))
    assert "embedding run not complete" in out


# The reason health gives for a semantic index it cannot search (serving._semantic_for), verbatim.
_CATCH_UP_REASON = (
    "the semantic index is of snapshot 20261001, the articles served are of 20261101; "
    "the semantic catch-up brings it up to date (docs/ROADMAP.md)"
)


def test_cli_status_shows_the_search_modes_a_search_can_use_now(installed: Installed) -> None:
    modes = ["lexical", "semantic", "hybrid"]
    out = _status(installed, _health_body(semantic=_semantic(), search_modes=modes))
    assert "search modes: lexical, semantic, hybrid" in out
    assert "search are off" not in out


def test_cli_status_semantic_off_shows_the_modes_left_and_the_reason(installed: Installed) -> None:
    health = _health_body(
        semantic=_semantic(searchable_reason=_CATCH_UP_REASON), search_modes=["lexical"]
    )
    out = _status(installed, health)
    assert "search modes: lexical" in out
    assert f"semantic and hybrid search are off: {_CATCH_UP_REASON}" in out


def test_cli_status_semantic_off_during_a_catch_up_shows_its_target_in_the_reason(
    installed: Installed,
) -> None:
    # The reason serving gives while `catchup_target` is set (serving._semantic_for): the
    # health reply carries it unchanged, and `status` is where the operator reads it.
    reason = (
        "the semantic catch-up to snapshot 20261201 is in progress; "
        "semantic and hybrid search come back when it finishes"
    )
    health = _health_body(semantic=_semantic(searchable_reason=reason), search_modes=["lexical"])
    out = _status(installed, health)
    assert f"semantic and hybrid search are off: {reason}" in out


def test_cli_status_with_no_semantic_index_still_shows_the_search_modes(
    installed: Installed,
) -> None:
    out = _status(installed, _health_body(semantic=None, search_modes=["lexical"]))
    assert "no semantic index yet" in out
    assert "search modes: lexical" in out


def test_cli_status_while_nothing_is_served_says_no_search_modes(installed: Installed) -> None:
    out = _status(installed, _health_body(status="empty", search_modes=[]))
    assert "search modes: none" in out


def test_cli_status_from_an_api_that_predates_search_modes_says_nothing_of_them(
    installed: Installed,
) -> None:
    health = _health_body()
    del health["search_modes"]
    out = _status(installed, health)
    assert "search modes" not in out
    assert "no semantic index yet" in out


def test_cli_status_when_the_api_answers_an_error_does_not_take_it_for_a_health_report(
    installed: Installed,
) -> None:
    # The API call keeps an error reply's body (so search can show the reason); status must still
    # say the API did not answer, and exit 1 as before, rather than print the error as health.
    _status_box(installed, {"error": "unauthorized", "detail": "bad key"})
    _executable(
        installed.root / "stubs" / "curl",
        '#!/bin/sh\ncat "$(dirname "$0")/health.json"\n'
        'echo "curl: (22) The requested URL returned error: 401" >&2\nexit 22\n',
    )
    result = installed.run("status")
    assert result.returncode == 1
    assert "the API did not answer" in result.stdout
    assert "unauthorized" not in result.stdout


def test_cli_status_without_a_semantic_index_says_so(installed: Installed) -> None:
    out = _status(installed, _health_body())
    assert "no semantic index yet" in out


def test_cli_status_without_a_maintenance_record_says_how_to_enable_the_timer(
    installed: Installed,
) -> None:
    out = _status(installed, _health_body())
    assert "no maintenance record - enable the timer once: " in out
    assert "systemctl enable --now wiki-mirror-maintain.timer" in out


def test_cli_status_maintenance_shows_run_restarts_memory_and_last_action(
    installed: Installed,
) -> None:
    out = _status(installed, _health_body(maintenance=_fresh_record()))
    assert "last run " in out
    assert " minutes ago)" in out
    assert "Qdrant restarts after a failure: 1, last at 2026-10-23T07:12:23Z" in out
    assert "Qdrant memory 16.9 GB of 27.9 GB (61%)" in out
    assert "last action 2026-10-23T12:30:04Z on wikipedia_semantic_20261001: status was grey" in out


def test_cli_status_maintenance_without_a_memory_cap_says_no_cap(installed: Installed) -> None:
    out = _status(installed, _health_body(maintenance=_fresh_record(memory_max_bytes=None)))
    assert "Qdrant memory 16.9 GB (no cap)" in out


def test_cli_status_maintenance_record_from_long_ago_says_the_job_has_stopped(
    installed: Installed,
) -> None:
    # The fixture's own run time is 2026-10-23: long past by the time the CLI reads the real clock.
    record = json.loads(
        (_FIXTURES / "maintenance" / "maintenance_after_crash.json").read_text(encoding="utf-8")
    )
    record["ran_at"] = "2026-01-01T00:00:00Z"
    out = _status(installed, _health_body(maintenance=record))
    assert "the timer or the job has stopped: wiki-mirror logs maintain" in out


def test_cli_status_maintenance_problems_are_listed(installed: Installed) -> None:
    record = _fresh_record()
    record["problems"] = ["wikipedia_semantic_20261001 stayed grey after a resume"]
    out = _status(installed, _health_body(maintenance=record))
    assert "wikipedia_semantic_20261001 stayed grey after a resume" in out


def test_cli_status_unreadable_unit_is_not_called_not_installed(installed: Installed) -> None:
    out = _status(installed, _health_body(maintenance=_fresh_record(found=None)))
    assert "the Qdrant unit could not be read" in out
    assert "not installed" not in out


def test_cli_status_unit_systemd_says_is_missing_is_called_not_installed(
    installed: Installed,
) -> None:
    out = _status(installed, _health_body(maintenance=_fresh_record(found=False)))
    assert "the Qdrant unit is not installed" in out


def test_cli_status_a_held_collection_shows_its_reason(installed: Installed) -> None:
    record = _fresh_record()
    record["collections"][1]["held"] = "Qdrant holds 95% of its memory cap"  # type: ignore[index]
    out = _status(installed, _health_body(maintenance=record))
    assert "wikipedia_semantic_20261001 is held: Qdrant holds 95% of its memory cap" in out


def test_cli_status_no_longer_prints_a_healing_since_line(installed: Installed) -> None:
    out = _status(installed, _health_body(maintenance=_fresh_record()))
    assert "healing since" not in out


def test_cli_status_prints_every_reason_degraded_gives(installed: Installed) -> None:
    out = _status(
        installed,
        _health_body(
            status="degraded",
            reasons=[
                "Qdrant was restarted after a failure at 2026-10-23T07:12:23Z",
                "the last build failed",
            ],
        ),
    )
    assert "Qdrant was restarted after a failure at 2026-10-23T07:12:23Z" in out
    assert "the last build failed" in out


#: What the maintenance job writes into a build killed by a signal (`maintain._Job`).
_INTERRUPTED = (
    "the build was interrupted during downloading (killed or crashed); the next run resumes it"
)


def test_cli_status_build_state_failed_with_a_successful_unit_is_a_failed_run(
    installed: Installed,
) -> None:
    # The 2026-11-02 shape: systemd's Result reset to success after a reboot, the state says why.
    health = _health_body(build={"phase": "failed", "error": _INTERRUPTED})
    out = _status(installed, health, build_result="success")
    assert "last run FAILED (build state: " + _INTERRUPTED + ")" in out
    assert "idle, last run ok" not in out


def test_cli_status_build_state_failed_and_a_failed_unit_shows_both_reasons(
    installed: Installed,
) -> None:
    health = _health_body(build={"phase": "failed", "error": "index: OSError"})
    out = _status(installed, health, build_result="exit-code")
    assert "last run FAILED (exit-code; build state: index: OSError)" in out


def test_cli_status_build_state_failed_without_an_error_text_still_says_failed(
    installed: Installed,
) -> None:
    out = _status(installed, _health_body(build={"phase": "failed", "error": ""}))
    assert "last run FAILED (build state: no reason recorded)" in out


def test_cli_status_a_running_build_is_running_even_while_the_state_still_says_failed(
    installed: Installed,
) -> None:
    # A resumed build rewrites the state within moments; the line must not call it failed.
    health = _health_body(build={"phase": "failed", "error": _INTERRUPTED})
    out = _status(installed, health, build_result="success", build_active="activating")
    assert "RUNNING (wiki-mirror logs build)" in out
    assert "FAILED" not in out


_NEEDS_FLOCK = pytest.mark.skipif(shutil.which("flock") is None, reason="status needs flock")


def _status_with_lock(
    installed: Installed, health: dict[str, object], *, lock: str, **kwargs: str
) -> str:
    """Run `status` over a data directory whose build lock is `free`, `held` or `missing`.

    `held` takes the real flock on the lock file from this process for the length of the run,
    which is what `build_lock` does in a running build.
    """
    _status_box(installed, health, **kwargs)
    data_dir = installed.root / "data"
    lock_file = data_dir / "state" / "build.lock"
    lock_file.parent.mkdir(parents=True)
    if lock != "missing":
        lock_file.write_text("", encoding="utf-8")
    descriptor = os.open(lock_file, os.O_RDWR) if lock == "held" else None
    try:
        if descriptor is not None:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = installed.run("status", env={"DATA_DIR": str(data_dir)})
    finally:
        if descriptor is not None:
            os.close(descriptor)
    assert result.returncode == 0, result.stderr
    return result.stdout


@_NEEDS_FLOCK
@pytest.mark.parametrize("phase", ["downloading", "parsing", "indexing"])
def test_cli_status_an_in_progress_state_with_an_idle_unit_and_a_free_lock_is_flagged(
    installed: Installed, phase: str
) -> None:
    out = _status_with_lock(installed, _health_body(build={"phase": phase}), lock="free")
    assert f"build state says {phase} but nothing holds the build lock (killed?)" in out
    assert "wiki-mirror logs build" in out
    assert "idle, last run ok" not in out


@_NEEDS_FLOCK
def test_cli_status_an_in_progress_state_while_the_lock_is_held_says_nothing_extra(
    installed: Installed,
) -> None:
    out = _status_with_lock(installed, _health_body(build={"phase": "parsing"}), lock="held")
    assert "nothing holds the build lock" not in out


@_NEEDS_FLOCK
def test_cli_status_an_in_progress_state_with_no_lock_file_says_nothing_extra(
    installed: Installed,
) -> None:
    # Testing a lock that does not exist would create it, owned by root, which the build user
    # could not open.
    out = _status_with_lock(installed, _health_body(build={"phase": "parsing"}), lock="missing")
    assert "nothing holds the build lock" not in out
    assert not (installed.root / "data" / "state" / "build.lock").exists()


@_NEEDS_FLOCK
def test_cli_status_an_in_progress_state_with_an_active_unit_is_running_as_before(
    installed: Installed,
) -> None:
    out = _status_with_lock(
        installed, _health_body(build={"phase": "parsing"}), lock="free", build_active="active"
    )
    assert "RUNNING (wiki-mirror logs build)" in out
    assert "nothing holds the build lock" not in out


def test_cli_status_build_state_idle_and_a_successful_unit_is_ok(installed: Installed) -> None:
    out = _status(installed, _health_body(build={"phase": "idle"}), build_result="success")
    assert "idle, last run ok" in out
    assert "FAILED" not in out


def test_cli_status_a_failed_unit_with_an_idle_build_state_is_still_failed(
    installed: Installed,
) -> None:
    out = _status(installed, _health_body(build={"phase": "idle"}), build_result="exit-code")
    assert "last run FAILED (exit-code)" in out
    assert "build state" not in out


def test_cli_status_with_no_api_answer_the_build_line_is_systemds_alone(
    installed: Installed,
) -> None:
    _status_box(installed, {}, build_result="exit-code")
    _executable(installed.root / "stubs" / "curl", "#!/bin/sh\nexit 7\n")
    result = installed.run("status")
    assert "last run FAILED (exit-code) - wiki-mirror logs build" in result.stdout
    assert "build state" not in result.stdout
    assert "the API did not answer" in result.stdout


def test_cli_status_with_no_api_answer_and_a_successful_unit_the_build_line_is_ok(
    installed: Installed,
) -> None:
    _status_box(installed, {}, build_result="success")
    _executable(installed.root / "stubs" / "curl", "#!/bin/sh\nexit 7\n")
    result = installed.run("status")
    assert "idle, last run ok" in result.stdout


def test_cli_status_warns_when_the_maintain_timer_is_not_enabled(installed: Installed) -> None:
    out = _status(installed, _health_body())
    assert "wiki-mirror-maintain.timer is not enabled" in out
    assert "systemctl enable --now wiki-mirror-maintain.timer" in out


def test_cli_status_shows_the_maintain_timer_when_it_is_enabled(installed: Installed) -> None:
    out = _status(installed, _health_body(), enabled="wiki-mirror-maintain.timer")
    assert "wiki-mirror-maintain.timer is not enabled" not in out
    assert "wiki-mirror-maintain.timer     " in out


_ALL_TIMERS = "wiki-mirror-maintain.timer wiki-mirror-update.timer wiki-mirror-build.timer"


def _timer_line(out: str, unit: str) -> str:
    """The Schedule line `status` printed for `unit`."""
    # Other sections name the maintenance timer too; only the Schedule line carries "next".
    (line,) = [line for line in out.splitlines() if unit in line and " next " in line]
    return line.strip()


def test_cli_status_a_monotonic_timer_shows_its_next_run(installed: Installed) -> None:
    # The maintenance timer runs on OnBootSec/OnUnitActiveSec: its realtime property is empty,
    # which is how its line once read "next " and nothing else.
    out = _status(installed, _health_body(), enabled=_ALL_TIMERS)
    line = _timer_line(out, "wiki-mirror-maintain.timer")
    assert line.endswith("next Fri 2026-10-23 15:05:49 CDT")


def test_cli_status_a_timer_whose_left_column_spans_words_shows_only_its_next_run(
    installed: Installed,
) -> None:
    # "1 week 2 days left" is four words, and the build timer's LAST column is "-".
    out = _status(installed, _health_body(), enabled=_ALL_TIMERS)
    assert _timer_line(out, "wiki-mirror-build.timer").endswith("next Sun 2026-11-01 23:49:45 CST")


def test_cli_status_a_timer_list_timers_does_not_know_shows_next_unknown(
    installed: Installed,
) -> None:
    only_maintain = (_FIXTURES / "systemd" / "list_timers.txt").read_text(encoding="utf-8")
    only_maintain = only_maintain.splitlines(keepends=True)[0]
    out = _status(installed, _health_body(), enabled=_ALL_TIMERS, timers=only_maintain)
    assert _timer_line(out, "wiki-mirror-update.timer").endswith("next unknown")


def test_cli_status_a_timer_with_no_next_run_shows_next_unknown(installed: Installed) -> None:
    # The real line with its NEXT column replaced by the "-" systemd prints for an unset one.
    real = (_FIXTURES / "systemd" / "list_timers.txt").read_text(encoding="utf-8")
    after_next = real.splitlines()[0].split(maxsplit=4)[4]
    out = _status(installed, _health_body(), enabled=_ALL_TIMERS, timers=f"- {after_next}\n")
    assert _timer_line(out, "wiki-mirror-maintain.timer").endswith("next unknown")


def test_cli_status_firewall_shows_exactly_the_four_counters_with_their_packets(
    installed: Installed,
) -> None:
    out = _status(installed, _health_body())
    counters = out.split("Firewall", 1)[1].splitlines()[1:]
    shown = [line.split() for line in counters if line.strip()]
    assert shown == [
        ["in_refused", "165446", "packets"],
        ["in_invalid", "923", "packets"],
        ["out_refused", "1", "packets"],
        ["service_refused", "4", "packets"],
    ]


_DRIFT_WARNING = "the installed firewall differs from this checkout's - run `"


def _firewall_box(
    installed: Installed, *, rendered: str | None, on_disk: str | None
) -> dict[str, str]:
    """Stub the installer's `--show-firewall` and the installed ruleset; return the env to use.

    Args:
        installed: The scratch box (already given its status stubs).
        rendered: What `install.sh --show-firewall` prints for the checkout; None makes it fail
            as it does when the site file is missing or invalid.
        on_disk: The installed ruleset's content; None leaves no such file.
    """
    script = (
        '#!/bin/sh\necho "no site file" >&2\nexit 1\n'
        if rendered is None
        else f'#!/bin/sh\ntest "$1" = --show-firewall || exit 2\nprintf %s "{rendered}"\n'
    )
    _executable(installed.app / "deploy" / "install.sh", script)
    nft_file = installed.root / "installed.nft"
    if on_disk is not None:
        nft_file.write_text(on_disk, encoding="utf-8")
    return {"NFT_INSTALLED": str(nft_file)}


def _status_with_firewall(
    installed: Installed, *, rendered: str | None, on_disk: str | None
) -> subprocess.CompletedProcess[str]:
    """Run `status` over a box whose checkout renders `rendered` and has `on_disk` installed."""
    _status_box(installed, _health_body())
    env = _firewall_box(installed, rendered=rendered, on_disk=on_disk)
    return installed.run("status", env=env)


def test_cli_status_warns_when_the_installed_firewall_differs_from_the_checkouts(
    installed: Installed,
) -> None:
    result = _status_with_firewall(installed, rendered="new rules", on_disk="old rules")
    assert result.returncode == 0, result.stderr
    install_sh = installed.app / "deploy" / "install.sh"
    assert f"{_DRIFT_WARNING}{install_sh}` to apply it" in result.stdout


def test_cli_status_warns_when_no_firewall_is_installed_at_all(installed: Installed) -> None:
    result = _status_with_firewall(installed, rendered="new rules", on_disk=None)
    assert _DRIFT_WARNING in result.stdout


def test_cli_status_is_quiet_when_the_installed_firewall_is_the_checkouts(
    installed: Installed,
) -> None:
    result = _status_with_firewall(installed, rendered="same rules", on_disk="same rules")
    assert result.returncode == 0, result.stderr
    assert "differs" not in result.stdout


def test_cli_status_says_nothing_of_the_firewall_when_it_cannot_be_rendered(
    installed: Installed,
) -> None:
    # update.sh and the installer already report an unrenderable site file; status must not fail
    # or add a line to the counters because of it.
    result = _status_with_firewall(installed, rendered=None, on_disk="old rules")
    assert result.returncode == 0, result.stderr
    assert "differs" not in result.stdout
    assert "no site file" not in result.stdout + result.stderr
    assert "service_refused" in result.stdout


def test_cli_status_keeps_the_key_out_of_the_curl_arguments(installed: Installed) -> None:
    _status(installed, _health_body())
    arguments = (installed.root / "stubs" / "curl.args").read_text(encoding="utf-8")
    assert _API_KEY not in arguments


# -- `wiki-mirror pages-now`, and the logs of the reader's units --------------------------------


def test_cli_pages_now_resets_a_failed_run_and_starts_the_pages_unit(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed)
    # No lock file yet: nothing has ever run here, and the pass itself says what is missing.
    result = installed.run("pages-now", env=_embed_env(installed))
    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines()[-2:] == [
        "systemctl reset-failed wiki-mirror-pages.service",
        "systemctl start --no-block wiki-mirror-pages.service",
    ]
    assert "wiki-mirror logs pages" in result.stdout
    assert not (installed.root / "data" / "state" / "build.lock").exists()


@pytest.mark.parametrize(
    "busy", ["wiki-mirror-build.service", "wiki-mirror-embed.service", "wiki-mirror-pages.service"]
)
@pytest.mark.parametrize("state", ["active", "activating"])
def test_cli_pages_now_while_a_unit_that_needs_the_lock_is_active_refuses_and_starts_nothing(
    installed: Installed, busy: str, state: str
) -> None:
    # `activating` is a oneshot running its process, and also the wait between retries
    # (auto-restart), during which a pass would take the lock the retry needs.
    log = _by_unit_systemd_stubs(installed, active={busy: state})
    result = installed.run("pages-now", env=_embed_env(installed))
    assert result.returncode == 1
    assert f"wiki-mirror logs {busy.removeprefix('wiki-mirror-').removesuffix('.service')}" in (
        result.stderr
    )
    assert "start" not in log.read_text(encoding="utf-8")


@_NEEDS_FLOCK
@pytest.mark.parametrize("held", [True, False])
def test_cli_pages_now_refuses_only_while_the_build_lock_is_held(
    installed: Installed, held: bool
) -> None:
    log = _systemd_stubs(installed)
    env = _embed_env(installed)
    lock_file = Path(env["DATA_DIR"]) / "state" / "build.lock"
    lock_file.parent.mkdir(parents=True)
    lock_file.write_text("", encoding="utf-8")
    descriptor = os.open(lock_file, os.O_RDWR)
    try:
        if held:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = installed.run("pages-now", env=env)
    finally:
        os.close(descriptor)
    assert result.returncode == (1 if held else 0), result.stderr
    assert ("the build lock is held" in result.stderr) is held
    assert ("start" not in log.read_text(encoding="utf-8")) is held


@pytest.mark.parametrize(
    "arguments",
    [
        ("embed-now",),
        ("embed-now", "--full"),
        ("embed-now", "--repair"),
        ("embed-now", "--dry-run"),
        ("embed-now", "--repair", "--dry-run"),
        ("build-now",),
    ],
)
@pytest.mark.parametrize("state", ["active", "activating"])
def test_cli_a_run_that_needs_the_lock_is_refused_while_a_pages_pass_is_running(
    installed: Installed, arguments: tuple[str, ...], state: str
) -> None:
    # The pass holds the build lock for hours: an embed run would spend its six starts on it.
    log = _by_unit_systemd_stubs(installed, active={"wiki-mirror-pages.service": state})
    _runuser_stub(installed)
    env = _embed_env(installed)
    Path(env["DATA_DIR"]).mkdir()
    result = installed.run(*arguments, env=env)
    assert result.returncode == 1
    assert "a pages pass is running - follow it with: wiki-mirror logs pages" in result.stderr
    assert "runuser" not in result.stdout
    assert "start" not in log.read_text(encoding="utf-8")
    assert not Path(env["EMBED_ARGS_FILE"]).exists()


def test_cli_build_now_with_no_pages_pass_running_starts_the_build_unit(
    installed: Installed,
) -> None:
    log = _systemd_stubs(installed)
    result = installed.run("build-now")
    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines()[-1] == (
        "systemctl start --no-block wiki-mirror-build.service"
    )


@pytest.mark.parametrize(
    ("arguments", "uid", "message"),
    [((), "1000", "needs root"), (("--full",), "0", "usage: wiki-mirror pages-now")],
)
def test_cli_pages_now_without_root_or_with_an_argument_starts_nothing(
    installed: Installed, arguments: tuple[str, ...], uid: str, message: str
) -> None:
    log = _systemd_stubs(installed)
    result = installed.run("pages-now", *arguments, uid=uid, env=_embed_env(installed))
    assert result.returncode == 1
    assert message in result.stderr
    assert not log.exists(), "systemd was not asked anything"


@pytest.mark.parametrize("name", ["pages", "media"])
def test_cli_logs_of_an_idle_reader_unit_shows_its_recent_history(
    installed: Installed, name: str
) -> None:
    _systemd_stubs(installed)
    result = installed.run("logs", name)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"journalctl -u wiki-mirror-{name}.service -n 100 --no-pager"


@pytest.mark.parametrize("name", ["pages", "media"])
def test_cli_logs_of_a_running_reader_unit_follows_it(installed: Installed, name: str) -> None:
    _systemd_stubs(installed, active="active")
    result = installed.run("logs", name)
    assert result.stdout.strip() == f"journalctl -u wiki-mirror-{name}.service -f -n 60"


def test_cli_names_the_new_commands_and_logs_in_its_help_and_errors(installed: Installed) -> None:
    usage = installed.run("--help", uid="1000").stdout
    assert "wiki-mirror pages-now" in usage
    assert "wiki-mirror logs [api|build|embed|pages|media|maintain|qdrant]" in usage
    assert "pages-now" in installed.run("frobnicate").stderr
    assert "api|build|embed|pages|media|maintain|qdrant" in installed.run("logs", "x").stderr


# -- `wiki-mirror status`: the reader's pages pass and image fetcher ----------------------------


def _pages_state(phase: str, **fields: object) -> dict[str, object]:
    """A `state/pages.json` as `pagebuild` writes it."""
    state: dict[str, object] = {
        "snapshot_date": "2026-10-01",
        "phase": phase,
        "chunks_total": 435,
        "chunks_done": 120,
        "pages": 2000000,
        "cleaner_version": 1,
        "error": "",
        "updated_at": "2026-10-03T01:00:00Z",
    }
    return {**state, **fields}


def _reader_status(
    installed: Installed,
    *,
    state: dict[str, object] | str | None = None,
    held: bool = False,
    pages_active: str = "inactive",
    pages_result: str = "success",
    pages_load: str = "loaded",
    media_active: str = "inactive",
    media_load: str = "loaded",
) -> str:
    """Run `status` with the reader's units answering as given; return stdout.

    Args:
        installed: The scratch box.
        state: The pages state file (a string is written as it is); None leaves no file.
        held: Hold the build lock from this process for the length of the run.
        pages_active: `systemctl is-active` of the pages unit.
        pages_result: Its `Result`.
        pages_load: Its `LoadState`.
        media_active: `systemctl is-active` of the image fetcher's unit.
        media_load: Its `LoadState`.
    """
    _status_box(installed, _health_body())
    _executable(
        installed.root / "stubs" / "systemctl",
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  is-active) case "$2" in\n'
        f"    wiki-mirror-pages.service) echo {pages_active} ;;\n"
        f"    wiki-mirror-media.service) echo {media_active} ;;\n"
        "    wiki-mirror-build.service) echo inactive ;;\n"
        "    *) echo active ;; esac ;;\n"
        '  show) case "$2:$4" in\n'
        f"    wiki-mirror-pages.service:LoadState) echo {pages_load} ;;\n"
        f"    wiki-mirror-pages.service:Result) echo {pages_result} ;;\n"
        f"    wiki-mirror-media.service:LoadState) echo {media_load} ;;\n"
        "    *) echo ;; esac ;;\n"
        "  is-enabled) echo disabled ;;\n"
        "esac\n",
    )
    directory = installed.root / "data" / "state"
    directory.mkdir(parents=True)
    if state is not None:
        text = state if isinstance(state, str) else json.dumps(state)
        (directory / "pages.json").write_text(text, encoding="utf-8")
    lock_file = directory / "build.lock"
    lock_file.write_text("", encoding="utf-8")
    descriptor = os.open(lock_file, os.O_RDWR)
    try:
        if held:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = installed.run("status", env={"DATA_DIR": str(installed.root / "data")})
    finally:
        os.close(descriptor)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _unit_line(out: str, unit: str) -> str:
    """The one line of `status` that names `unit`, without its indent."""
    (line,) = [line for line in out.splitlines() if f"wiki-mirror-{unit}.service" in line]
    return " ".join(line.split())


def test_cli_status_a_complete_pages_pass_shows_its_snapshot_and_counts(
    installed: Installed,
) -> None:
    out = _reader_status(installed, state=_pages_state("complete", chunks_done=435))
    assert _unit_line(out, "pages") == (
        "+ wiki-mirror-pages.service complete: snapshot 2026-10-01, 435 of 435 chunks, "
        "2000000 pages"
    )


def test_cli_status_a_running_pages_pass_shows_how_far_it_is(installed: Installed) -> None:
    out = _reader_status(installed, state=_pages_state("running"), pages_active="activating")
    assert _unit_line(out, "pages") == (
        "! wiki-mirror-pages.service RUNNING: snapshot 2026-10-01, 120 of 435 chunks, "
        "2000000 pages (wiki-mirror logs pages)"
    )


def test_cli_status_a_pages_pass_that_has_written_no_state_yet_is_running(
    installed: Installed,
) -> None:
    out = _reader_status(installed, pages_active="activating")
    assert _unit_line(out, "pages") == (
        "! wiki-mirror-pages.service RUNNING (wiki-mirror logs pages)"
    )


def test_cli_status_a_failed_pages_pass_shows_both_reasons(installed: Installed) -> None:
    state = _pages_state("failed", error="BuildError: 1 of 315 chunks failed")
    out = _reader_status(installed, state=state, pages_result="exit-code")
    assert _unit_line(out, "pages") == (
        "! wiki-mirror-pages.service last run FAILED (exit-code; BuildError: 1 of 315 chunks "
        "failed) - wiki-mirror logs pages"
    )


def test_cli_status_a_pages_unit_that_failed_before_writing_any_state_is_failed(
    installed: Installed,
) -> None:
    # The NAS not mounted, or the kernel killed it: systemd knows, the state file does not.
    out = _reader_status(installed, pages_result="oom-kill")
    assert "last run FAILED (oom-kill)" in _unit_line(out, "pages")


@_NEEDS_FLOCK
@pytest.mark.parametrize(
    ("held", "expected"),
    [
        (False, "stopped part way (snapshot 2026-10-01, 120 of 435 chunks, 2000000 pages)"),
        (True, "state says running (snapshot 2026-10-01, 120 of 435 chunks, 2000000 pages)"),
    ],
)
def test_cli_status_a_state_left_running_by_an_idle_unit_is_judged_by_the_build_lock(
    installed: Installed, held: bool, expected: str
) -> None:
    out = _reader_status(installed, state=_pages_state("running"), held=held)
    assert expected in _unit_line(out, "pages")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (None, "no pages pass yet - wiki-mirror pages-now"),
        ("{not json", "the pages state file is unreadable"),
    ],
)
def test_cli_status_without_a_readable_pages_state_says_so(
    installed: Installed, state: str | None, expected: str
) -> None:
    assert expected in _unit_line(_reader_status(installed, state=state), "pages")


def test_cli_status_when_the_state_cannot_be_read_at_all_claims_nothing(
    installed: Installed,
) -> None:
    # A package older than the script (a rolled-back update) has no `pagebuild` to import.
    _status_box(installed, _health_body())
    _executable(
        installed.app / ".venv" / "bin" / "python",
        '#!/bin/sh\ncase "$*" in *pagebuild*) exit 1 ;; esac\n'
        f'exec "{sys.executable}" "$@"\n',
    )
    result = installed.run("status", env={"DATA_DIR": str(installed.root / "data")})
    assert result.returncode == 0, result.stderr
    assert "wiki-mirror-pages.service" in result.stdout
    assert "no pages pass yet" not in result.stdout
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("active", "load", "expected"),
    [
        ("active", "loaded", "+ wiki-mirror-media.service active"),
        ("inactive", "loaded", "wiki-mirror-media.service inactive"),
        ("inactive", "not-found", "wiki-mirror-media.service not installed"),
        ("failed", "loaded", "! wiki-mirror-media.service failed - wiki-mirror logs media"),
    ],
)
def test_cli_status_shows_the_image_fetchers_unit(
    installed: Installed, active: str, load: str, expected: str
) -> None:
    out = _reader_status(installed, media_active=active, media_load=load)
    assert _unit_line(out, "media") == expected


def test_cli_status_a_pages_unit_that_is_not_installed_says_so(installed: Installed) -> None:
    out = _reader_status(installed, pages_load="not-found")
    assert _unit_line(out, "pages") == "wiki-mirror-pages.service not installed"


# -- `wiki-mirror search` ----------------------------------------------------------------------


def _hit(score: float, title: str = "Albert Einstein") -> dict[str, object]:
    """One result in the shape the API returns."""
    return {
        "page_id": 736,
        "revision_id": 1,
        "title": title,
        "section": "Early life",
        "snippet": "Einstein was born in Ulm.",
        "score": score,
        "url": "https://en.wikipedia.org/w/index.php?oldid=1",
        "disambiguation": False,
    }


def _search_box(
    installed: Installed, reply: dict[str, object], *, exit_code: int = 0, stderr: str = ""
) -> None:
    """Stub everything `search` reaches: a real Python, the key file and a recording curl.

    The curl stub logs its arguments and the request body it is piped, prints `reply`, writes
    `stderr` and exits `exit_code`: 22 with the service's error body is what curl
    `--fail-with-body` does on a 503 (checked against curl 8.23 on a local server).
    """
    stubs = installed.root / "stubs"
    _executable(
        installed.app / ".venv" / "bin" / "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'
    )
    (installed.root / "conf" / "mirror.env").write_text(
        f"WIKI_MIRROR_API_KEY={_API_KEY}\n", encoding="utf-8"
    )
    body = stubs / "reply.json"
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text(json.dumps(reply), encoding="utf-8")
    _executable(
        stubs / "curl",
        '#!/bin/sh\necho "$*" >> "$(dirname "$0")/curl.args"\ncat > "$(dirname "$0")/curl.body"\n'
        f'cat "{body}"\n'
        + (f'echo "{stderr}" >&2\n' if stderr else "")
        + f"exit {exit_code}\n",
    )


def _sent(installed: Installed) -> dict[str, object]:
    """The JSON body the curl stub was piped."""
    sent = json.loads((installed.root / "stubs" / "curl.body").read_text(encoding="utf-8"))
    assert isinstance(sent, dict)
    return sent


def _search_reply(mode: str, *hits: dict[str, object]) -> dict[str, object]:
    return {"snapshot": "2026-10-01", "mode": mode, "results": list(hits)}


def test_cli_search_mode_semantic_sends_the_mode_in_the_request_body(installed: Installed) -> None:
    _search_box(installed, _search_reply("semantic", _hit(0.8234)))
    result = installed.run("search", "who was einstein", "--mode", "semantic")
    assert result.returncode == 0, result.stderr
    assert _sent(installed) == {"query": "who was einstein", "limit": 5, "mode": "semantic"}
    assert "mode semantic, 1 result(s)" in result.stdout


def test_cli_search_without_a_mode_sends_none_so_the_services_default_applies(
    installed: Installed,
) -> None:
    _search_box(installed, _search_reply("lexical", _hit(12.3456)))
    result = installed.run("search", "einstein")
    assert result.returncode == 0, result.stderr
    assert _sent(installed) == {"query": "einstein", "limit": 5}


@pytest.mark.parametrize(
    ("args", "limit", "mode"),
    [
        (("einstein", "--mode=hybrid"), 5, "hybrid"),
        (("einstein", "3", "--mode", "hybrid"), 3, "hybrid"),
        (("--mode", "lexical", "einstein", "7"), 7, "lexical"),
    ],
    ids=["equals-form", "after-the-limit", "before-the-query"],
)
def test_cli_search_mode_is_accepted_wherever_it_stands(
    installed: Installed, args: tuple[str, ...], limit: int, mode: str
) -> None:
    _search_box(installed, _search_reply(mode, _hit(0.0328)))
    result = installed.run("search", *args)
    assert result.returncode == 0, result.stderr
    assert _sent(installed) == {"query": "einstein", "limit": limit, "mode": mode}


@pytest.mark.parametrize("mode", ["fuzzy", "SEMANTIC", "", "semantic,hybrid"])
def test_cli_search_an_unknown_mode_is_a_usage_error_and_sends_nothing(
    installed: Installed, mode: str
) -> None:
    _search_box(installed, _search_reply("lexical"))
    result = installed.run("search", "einstein", "--mode", mode)
    assert result.returncode == 1
    assert "unknown mode" in result.stderr
    assert "lexical|semantic|hybrid" in result.stderr
    assert result.stdout == ""
    assert not (installed.root / "stubs" / "curl.args").exists(), "no request was made"


def test_cli_search_mode_without_a_value_is_a_usage_error(installed: Installed) -> None:
    _search_box(installed, _search_reply("lexical"))
    result = installed.run("search", "einstein", "--mode")
    assert result.returncode == 1
    assert "--mode needs a value" in result.stderr
    assert not (installed.root / "stubs" / "curl.args").exists()


def test_cli_search_an_unknown_option_is_a_usage_error(installed: Installed) -> None:
    _search_box(installed, _search_reply("lexical"))
    result = installed.run("search", "einstein", "--semantic")
    assert result.returncode == 1
    assert "unknown option '--semantic'" in result.stderr
    assert "put it after a lone --" in result.stderr
    assert "usage: wiki-mirror search" in result.stderr


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("--", "--weird query"), {"query": "--weird query", "limit": 5}),
        (("--", "--weird query", "3"), {"query": "--weird query", "limit": 3}),
        (("--mode", "hybrid", "--", "--mode"), {"query": "--mode", "limit": 5, "mode": "hybrid"}),
    ],
    ids=["query", "query-and-limit", "mode-before-the-terminator"],
)
def test_cli_search_double_dash_ends_the_options_so_a_query_may_start_with_dashes(
    installed: Installed, args: tuple[str, ...], expected: dict[str, object]
) -> None:
    _search_box(installed, _search_reply("lexical", _hit(1.0)))
    result = installed.run("search", *args)
    assert result.returncode == 0, result.stderr
    assert _sent(installed) == expected


def test_cli_search_double_dash_with_nothing_after_it_is_a_usage_error(
    installed: Installed,
) -> None:
    _search_box(installed, _search_reply("lexical"))
    result = installed.run("search", "--")
    assert result.returncode == 1
    assert "usage: wiki-mirror search" in result.stderr
    assert not (installed.root / "stubs" / "curl.args").exists()


@pytest.mark.parametrize("args", [(), ("",), ("a", "5", "extra"), ("a", "many")])
def test_cli_search_without_a_query_or_with_a_bad_limit_is_a_usage_error(
    installed: Installed, args: tuple[str, ...]
) -> None:
    _search_box(installed, _search_reply("lexical"))
    result = installed.run("search", *args)
    assert result.returncode == 1
    assert "usage: wiki-mirror search" in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_search_semantic_unavailable_reply_prints_its_reason_and_fails(
    installed: Installed,
) -> None:
    error = {"error": "semantic_unavailable", "detail": _CATCH_UP_REASON}
    _search_box(
        installed,
        error,
        exit_code=22,
        stderr="curl: (22) The requested URL returned error: 503",
    )
    result = installed.run("search", "einstein", "--mode", "semantic")
    assert result.returncode == 1
    assert f"error: semantic_unavailable: {_CATCH_UP_REASON}" in result.stderr
    assert "lexical search still works" in result.stderr
    assert result.stdout == ""
    assert "Traceback" not in result.stderr


def test_cli_search_another_error_reply_prints_its_code_and_detail(installed: Installed) -> None:
    _search_box(
        installed,
        {"error": "unauthorized", "detail": "missing or invalid key"},
        exit_code=22,
        stderr="curl: (22) The requested URL returned error: 401",
    )
    result = installed.run("search", "einstein")
    assert result.returncode == 1
    assert "error: unauthorized: missing or invalid key" in result.stderr
    assert "lexical search still works" not in result.stderr


def test_cli_search_when_the_api_cannot_be_reached_fails_without_a_traceback(
    installed: Installed,
) -> None:
    _search_box(installed, {}, exit_code=7, stderr="curl: (7) Failed to connect to 127.0.0.1")
    (installed.root / "stubs" / "reply.json").write_text("", encoding="utf-8")
    result = installed.run("search", "einstein")
    assert result.returncode == 1
    assert "Failed to connect" in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""


def test_cli_search_keeps_a_hybrid_score_readable_where_two_decimals_would_not(
    installed: Installed,
) -> None:
    # A reciprocal-rank-fusion sum is about 0.03; "%.2f" printed it as 0.03 for every hit.
    hits = [_hit(0.03278688524590164), _hit(0.03226406298), _hit(12.3456), _hit(0.8234)]
    _search_box(installed, _search_reply("hybrid", *hits))
    out = installed.run("search", "einstein", "--mode", "hybrid").stdout
    assert [line.rsplit("score ", 1)[1] for line in out.splitlines() if " score " in line] == [
        "0.03279",
        "0.03226",
        "12.35",
        "0.8234",
    ]


def test_cli_search_keeps_the_key_out_of_the_curl_arguments_and_fails_on_http_errors(
    installed: Installed,
) -> None:
    _search_box(installed, _search_reply("lexical", _hit(1.0)))
    installed.run("search", "einstein")
    arguments = (installed.root / "stubs" / "curl.args").read_text(encoding="utf-8")
    assert _API_KEY not in arguments
    # --fail-with-body: an error status fails the call but keeps the reply's body to show.
    assert "--fail-with-body" in arguments


def test_cli_help_lists_the_search_mode_flag(installed: Installed) -> None:
    result = installed.run("--help", uid="1000")
    assert "--mode lexical|semantic|hybrid" in result.stdout
