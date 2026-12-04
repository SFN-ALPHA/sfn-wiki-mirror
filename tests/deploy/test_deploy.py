"""Qualifies the shape of the mirror's deploy files, without a kernel, systemd or a box.

What these guard is the set of decisions a reviewer would otherwise have to re-read the files to
find again: the services run Python in isolated mode from a directory nobody can write; a build
that fails is retried a bounded number of times and then stops; the firewall refuses what it does
not admit instead of dropping it, admits apt's real user, gives the API user one embedding-server
host and port above the refusals that otherwise cover it and Qdrant (and Qdrant nothing), and
names only users the installer checks for; the dependencies are pinned, complete against
pyproject.toml, and installed from wheels; the nightly update timer is at 02:20 local time (no zone
is written, so the container's own decides) and the installer enables it only on request; the
FORMAT file `update.sh` compares across commits equals the line the code builds, so it can never
drift from the constants it names; the firewall file is a template whose only placeholders sit in
its `define` lines and match the keys of `site.env.example`, whose embedding-server lines are
bracketed by the markers the installer removes when a site has none, and which holds no literal
address of anyone's network. Whether nftables or systemd accepts the files is qualified on the
box, by the installer (`nft -c` before it applies, `systemctl daemon-reload`). What `update.sh`
does on each outcome is qualified by running it, in `test_update_script.py`; how the installer
reads and renders the site file is in `test_install_site.py`; how it fetches the repository and
whether it enables the update timer is in `test_install_repo_and_updates.py`.

See docs/DESIGN.md sections 6 and 12 and docs/OPERATIONS.md.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from wiki_mirror import index, store

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
UNITS = DEPLOY / "systemd"
EMBED_UNIT = "wiki-mirror-embed.service"
BUILD_UNIT = "wiki-mirror-build.service"
#: Every unit that runs the program (not Qdrant, not the updater).
BOTH_UNITS = ["wiki-mirror.service", "wiki-mirror-build.service", EMBED_UNIT]

pytestmark = pytest.mark.unit


def _unit(name: str) -> dict[str, dict[str, list[str]]]:
    """A unit file as {section: {key: [values]}} (systemd allows a key to repeat)."""
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] = {}
    for raw in (UNITS / name).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        key, _, value = line.partition("=")
        current.setdefault(key, []).append(value)
    return sections


def _uncommented(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


# -- the services run Python in isolated mode ------------------------------------------------


@pytest.mark.parametrize("name", BOTH_UNITS)
def test_every_exec_start_runs_the_venv_python_in_isolated_mode(name: str) -> None:
    (command,) = _unit(name)["Service"]["ExecStart"]
    interpreter, *arguments = command.split()
    assert interpreter == "/opt/wiki-mirror/.venv/bin/python"
    # `-I` (or at least `-P`) before `-m`: the working directory must not reach sys.path, and
    # the workers a build spawns inherit the flag (docs/OPERATIONS.md; build unit header).
    before_module = arguments[: arguments.index("-m")]
    assert "-I" in before_module or "-P" in before_module, command


def test_the_api_unit_works_from_a_directory_nobody_can_write() -> None:
    assert _unit("wiki-mirror.service")["Service"]["WorkingDirectory"] == ["/"]


@pytest.mark.parametrize("name", BOTH_UNITS)
def test_a_configuration_error_exit_is_never_restarted(name: str) -> None:
    # Exit 2 is the program saying its configuration is wrong; a restart cannot fix it.
    assert _unit(name)["Service"]["RestartPreventExitStatus"] == ["2"]


# -- a failed build is retried a bounded number of times -------------------------------------


def test_a_failed_build_is_retried_every_hour_for_a_bounded_number_of_starts() -> None:
    unit = _unit("wiki-mirror-build.service")
    assert unit["Service"]["Restart"] == ["on-failure"]
    assert unit["Service"]["RestartSec"] == ["1h"]
    # In [Unit], where current systemd reads them; a start limit that is not set retries for ever.
    assert unit["Unit"]["StartLimitIntervalSec"] == ["1d"]
    burst = int(unit["Unit"]["StartLimitBurst"][0])
    assert 2 <= burst <= 10, "a few retries, not none and not a loop"


def test_the_build_has_no_start_timeout_and_the_api_restarts_on_failure() -> None:
    assert _unit("wiki-mirror-build.service")["Service"]["TimeoutStartSec"] == ["infinity"]
    assert _unit("wiki-mirror.service")["Service"]["Restart"] == ["on-failure"]


@pytest.mark.parametrize("name", ["wiki-mirror-build.service", EMBED_UNIT])
def test_a_run_wants_qdrant_and_starts_after_it_but_is_never_stopped_with_it(name: str) -> None:
    # Requires= made every Qdrant restart stop this unit and start it again in the same second,
    # bypassing RestartSec: six Qdrant out-of-memory kills in nine minutes spent the start limit
    # on 2026-11-02 and the build was never retried. Wants= leaves a crash to the run's own
    # failure and the hour's (or the quarter hour's) wait.
    unit = _unit(name)["Unit"]
    assert "wiki-mirror-qdrant.service" in " ".join(unit["Wants"]).split()
    assert "wiki-mirror-qdrant.service" in " ".join(unit["After"]).split()
    for strong in ("Requires", "BindsTo", "PartOf", "Requisite"):
        assert strong not in unit


# -- the embedding run (W2) -------------------------------------------------------------------


def test_the_embed_unit_runs_the_embed_stage_as_the_sync_user() -> None:
    service = _unit(EMBED_UNIT)["Service"]
    # `$EMBED_ARGS` unquoted: systemd splits it into words, and an empty one is no argument.
    assert service["ExecStart"] == [
        "/opt/wiki-mirror/.venv/bin/python -I -m wiki_mirror embed $EMBED_ARGS"
    ]
    assert service["User"] == ["wikimirror-sync"]


def test_the_embed_unit_reads_its_one_optional_argument_from_the_file_embed_now_writes() -> None:
    service = _unit(EMBED_UNIT)["Service"]
    # The leading `-`: no file is the plain run. It is the path `wiki-mirror embed-now --full`
    # writes (tests/deploy/test_cli.py runs that), so the two may not drift apart.
    assert "-/run/wiki-mirror/embed.args" in service["EnvironmentFile"]
    wrapper = (DEPLOY / "wiki-mirror").read_text(encoding="utf-8")
    assert 'EMBED_ARGS_FILE="${EMBED_ARGS_FILE:-/run/wiki-mirror/embed.args}"' in wrapper
    # A dry run is a foreground command, never what the unit runs.
    assert "--dry-run" not in " ".join(service["ExecStart"])


def test_a_successful_embed_run_removes_the_full_flag_as_root_with_an_escaped_result() -> None:
    service = _unit(EMBED_UNIT)["Service"]
    # `+`: root, outside the sandbox. `$$` is systemd's escape for a literal `$`: with a single
    # `$` systemd would expand SERVICE_RESULT itself (empty: it is not in the unit's environment)
    # and the flag would never be removed. It is removed on success only, so a retry after a
    # failure keeps `--full`.
    remover = (
        "+/bin/sh -c 'if [ \"$$SERVICE_RESULT\" = success ]; then "
        "rm -f /run/wiki-mirror/embed.args; fi'"
    )
    assert remover in service["ExecStopPost"]
    # The file it removes is the one the wrapper writes and the unit reads.
    wrapper = (DEPLOY / "wiki-mirror").read_text(encoding="utf-8")
    default = re.search(r'EMBED_ARGS_FILE="\$\{EMBED_ARGS_FILE:-([^}]+)\}"', wrapper)
    assert default is not None
    assert f"rm -f {default.group(1)};" in remover
    assert f"-{default.group(1)}" in service["EnvironmentFile"]


# -- the automatic catch-up after a build -----------------------------------------------------


def _gigabytes(size: str) -> int:
    """A systemd size such as `24G` in whole gigabytes (the units name nothing else)."""
    assert size.endswith("G"), size
    return int(size[:-1])


def _environment(name: str) -> dict[str, str]:
    """The `Environment=` variables of a unit, name to value."""
    values = [word for line in _unit(name)["Service"]["Environment"] for word in line.split()]
    return dict(value.split("=", 1) for value in values)


def test_a_successful_build_starts_the_embed_unit_and_a_failed_one_does_not() -> None:
    # OnSuccess= fires only when the build ends with success; OnFailure= is deliberately absent.
    unit = _unit("wiki-mirror-build.service")["Unit"]
    assert unit["OnSuccess"] == [EMBED_UNIT]
    assert "OnFailure" not in unit


def test_the_embed_unit_defaults_to_a_catch_up_only_start_that_embed_nows_file_overrides() -> None:
    lines = (UNITS / EMBED_UNIT).read_text(encoding="utf-8").splitlines()
    default = lines.index("Environment=EMBED_ARGS=--catch-up-only")
    override = lines.index("EnvironmentFile=-/run/wiki-mirror/embed.args")
    # The default comes first, as the file that overrides it comes last (an EnvironmentFile wins
    # over Environment= in systemd regardless; the order keeps the unit reading as it behaves).
    assert default < override
    assert _environment(EMBED_UNIT)["EMBED_ARGS"] == "--catch-up-only"


def test_the_build_unit_lowers_qdrants_cap_for_its_run_and_restores_it_on_every_stop() -> None:
    service = _unit(BUILD_UNIT)["Service"]
    # `set-property --runtime`: lost at a reboot, never written to the unit; `+`: as root.
    prefix = "+/usr/bin/systemctl set-property --runtime wiki-mirror-qdrant.service "
    lower = prefix + "MemoryMax=${QDRANT_MEMORY_MAX_DURING_BUILD}"
    restore = prefix + "MemoryMax=${QDRANT_MEMORY_MAX}"
    assert lower in service["ExecStartPre"]
    # ExecStopPost runs on success, failure and refusal alike; the restore is the last one, so
    # a failing earlier command cannot skip it.
    assert service["ExecStopPost"] == [restore]
    # The start line that clears the embed unit's argument file stays as it was.
    assert "+/bin/rm -f /run/wiki-mirror/embed.args" in service["ExecStartPre"]


def test_the_build_units_restored_cap_equals_the_qdrant_units_own() -> None:
    restored = _environment(BUILD_UNIT)["QDRANT_MEMORY_MAX"]
    assert [restored] == _unit("wiki-mirror-qdrant.service")["Service"]["MemoryMax"]


def test_the_cap_the_build_unit_takes_from_qdrant_fits_in_the_build_units_own() -> None:
    # What a build lowers Qdrant's cap by is what its own cap reserves in the box's budget
    # (32 GB: Qdrant 24 + build 5 + API 1.5 + maintenance 0.25 + system about 1.25).
    environment = _environment(BUILD_UNIT)
    lowered = _gigabytes(environment["QDRANT_MEMORY_MAX"]) - _gigabytes(
        environment["QDRANT_MEMORY_MAX_DURING_BUILD"]
    )
    build_cap = _gigabytes(_unit(BUILD_UNIT)["Service"]["MemoryMax"][0])
    assert 0 < lowered <= build_cap


def test_the_embed_unit_leaves_qdrants_cap_alone() -> None:
    # D17 moved the borrow to the build: the embed run starts under Qdrant's own 28G and has no
    # cap command, no restore and none of the variables that fed them.
    service = _unit(EMBED_UNIT)["Service"]
    assert "ExecStartPre" not in service
    assert [line for line in service["ExecStopPost"] if "set-property" in line] == []
    assert "systemctl" not in " ".join(service["ExecStopPost"])
    assert [name for name in _environment(EMBED_UNIT) if name.startswith("QDRANT_")] == []
    assert "QDRANT_MEMORY" not in (UNITS / EMBED_UNIT).read_text(encoding="utf-8")


def test_a_build_start_clears_the_embed_argument_file_a_failed_manual_run_left() -> None:
    # Else a failed `embed-now --full` would hand `--full` to the automatic start after the build.
    service = _unit(BUILD_UNIT)["Service"]
    assert service["ExecStartPre"][0] == "+/bin/rm -f /run/wiki-mirror/embed.args"


def test_a_failed_embed_run_is_retried_every_15_minutes_a_bounded_number_of_starts() -> None:
    unit = _unit(EMBED_UNIT)
    assert unit["Service"]["Restart"] == ["on-failure"]
    assert unit["Service"]["RestartSec"] == ["15min"]
    assert unit["Unit"]["StartLimitIntervalSec"] == ["1d"]
    assert 2 <= int(unit["Unit"]["StartLimitBurst"][0]) <= 10
    assert unit["Service"]["TimeoutStartSec"] == ["infinity"]


def test_the_embed_unit_does_not_need_the_nas_and_writes_only_local_data() -> None:
    unit = _unit(EMBED_UNIT)
    assert "AssertPathIsMountPoint" not in unit["Unit"]
    assert unit["Service"]["ReadWritePaths"] == ["/var/lib/wiki-mirror"]


def test_the_embed_unit_loads_the_key_from_an_optional_file_and_never_names_it() -> None:
    service = _unit(EMBED_UNIT)["Service"]
    # The leading `-`: a server without authentication needs no file.
    assert service["EnvironmentFile"][0] == "-/etc/wiki-mirror/embedding.env"
    assert all(path.startswith("-") for path in service["EnvironmentFile"])
    assert "EMBEDDING_API_KEY=" not in (UNITS / EMBED_UNIT).read_text(encoding="utf-8")


def test_the_embed_unit_has_no_timer_and_the_installer_does_not_enable_it() -> None:
    assert not (UNITS / "wiki-mirror-embed.timer").exists()
    installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    enabled = re.search(r"local to_enable=\((.*?)\)", installer)
    assert enabled is not None
    assert EMBED_UNIT not in enabled.group(1)
    assert EMBED_UNIT in installer


MAINTAIN_UNIT = "wiki-mirror-maintain.service"
MAINTAIN_TIMER = "wiki-mirror-maintain.timer"


def test_the_maintain_unit_runs_the_job_as_the_build_user_with_group_readable_output() -> None:
    service = _unit(MAINTAIN_UNIT)["Service"]
    assert service["Type"] == ["oneshot"]
    assert service["User"] == ["wikimirror-sync"]
    assert service["Group"] == ["wikimirror"]
    assert service["ExecStart"] == ["/opt/wiki-mirror/.venv/bin/python -I -m wiki_mirror maintain"]
    # The API user, in group wikimirror, reads the record the job writes.
    assert service["UMask"] == ["0027"]


def test_the_maintain_unit_is_ordered_after_qdrant_but_does_not_require_it() -> None:
    unit = _unit(MAINTAIN_UNIT)
    assert unit["Unit"]["After"] == ["wiki-mirror-qdrant.service"]
    # With Qdrant down the job must still run and say so.
    assert "Requires" not in unit["Unit"]
    assert "BindsTo" not in unit["Unit"]


def test_the_maintain_unit_is_retried_by_its_timer_not_by_systemd() -> None:
    service = _unit(MAINTAIN_UNIT)["Service"]
    assert "Restart" not in service
    assert service["TimeoutStartSec"] == ["5min"]
    assert service["MemoryMax"] == ["256M"]
    assert service["Nice"] == ["10"]
    assert service["IOSchedulingClass"] == ["idle"]


def test_the_maintain_unit_writes_only_local_data_and_can_still_ask_systemd() -> None:
    service = _unit(MAINTAIN_UNIT)["Service"]
    assert service["ReadWritePaths"] == ["/var/lib/wiki-mirror"]
    assert service["ProtectSystem"] == ["strict"]
    # `systemctl show` talks to systemd over a Unix socket, and Qdrant is on loopback.
    families = service["RestrictAddressFamilies"][0].split()
    assert {"AF_UNIX", "AF_INET"} <= set(families)
    assert "EnvironmentFile" not in service  # it holds no credentials


def test_the_maintain_timer_fires_every_15_minutes_with_a_small_spread() -> None:
    timer = _unit(MAINTAIN_TIMER)["Timer"]
    assert timer["OnBootSec"] == ["5min"]
    assert timer["OnUnitActiveSec"] == ["15min"]
    assert timer["Unit"] == [MAINTAIN_UNIT]
    assert timer["RandomizedDelaySec"] == ["30s"]
    assert _unit(MAINTAIN_TIMER)["Install"]["WantedBy"] == ["timers.target"]


def test_the_maintain_unit_may_reach_qdrant_on_loopback_in_the_firewall() -> None:
    # Output on loopback is accepted before any per-user rule, so wikimirror-sync needs no rule of
    # its own to reach Qdrant (the embed unit relies on the same).
    assert 'oifname "lo" accept' in NFT


def test_qdrant_is_capped_at_28g_outside_a_build_for_the_semantic_index() -> None:
    # 28G is what Qdrant gets while no build runs (page cache for semantic search, and room for
    # the optimizer after a catch-up); the build unit lowers it to 24G for its own run.
    assert _unit("wiki-mirror-qdrant.service")["Service"]["MemoryMax"] == ["28G"]


# -- the firewall -----------------------------------------------------------------------------

NFT = (DEPLOY / "nftables" / "wiki-mirror.nft").read_text(encoding="utf-8")


def _chain(name: str) -> list[str]:
    """The uncommented lines of one chain of the ruleset."""
    body = re.search(rf"chain {name} \{{(.*?)\n    \}}", NFT, re.S)
    assert body is not None, name
    return _uncommented(body.group(1))


def test_the_output_chain_refuses_instead_of_dropping() -> None:
    output = _chain("output")
    verdicts = [line for line in output if re.search(r"\b(drop|reject)\b", line)]
    assert verdicts, "the output chain has no refusal at all"
    assert not [line for line in verdicts if line.endswith("drop")], verdicts
    assert any("reject with tcp reset" in line for line in verdicts)
    assert any("reject with icmpx type admin-prohibited" in line for line in verdicts)


def test_the_final_output_refusals_are_counted_and_the_log_comes_first() -> None:
    output = _chain("output")
    counted = [i for i, line in enumerate(output) if 'counter name "out_refused"' in line]
    logged = [i for i, line in enumerate(output) if line.startswith("limit rate") and "log" in line]
    assert counted
    assert logged
    assert max(logged) < min(counted), "log before the terminal refusals"
    assert output[-1].startswith('counter name "out_refused" reject'), "the catch-all is last"


def test_the_services_that_must_never_dial_out_are_counted_and_refused() -> None:
    lines = [line for line in _chain("output") if '"service_refused"' in line]
    assert len(lines) == 2
    assert all('"wikimirror", "qdrant"' in line and " reject " in f" {line} " for line in lines)
    assert not any(line.endswith("drop") for line in lines)


def test_the_services_refusals_are_logged_before_they_are_refused() -> None:
    output = _chain("output")
    counted = [i for i, line in enumerate(output) if 'counter name "service_refused"' in line]
    logged = [
        i
        for i, line in enumerate(output)
        if '"wikimirror", "qdrant"' in line and "log prefix" in line and "limit rate" in line
    ]
    assert len(logged) == 1
    assert logged[0] < min(counted)


def test_apt_is_admitted_as_its_own_user_on_80_and_443() -> None:
    rules = [line for line in _chain("output") if 'skuid "_apt"' in line]
    assert len(rules) == 1
    assert "tcp dport { 80, 443 } accept" in rules[0]
    assert "meta nfproto ipv4" in rules[0], "ipv4 only: this box has no routed ipv6"


def test_dhcp_renewal_is_admitted_for_root_to_the_lan_only() -> None:
    rules = [line for line in _chain("output") if "udp dport 67" in line]
    assert len(rules) == 1
    rule = rules[0]
    assert 'skuid "root"' in rule
    assert "udp sport 68" in rule
    assert rule.endswith("accept")
    assert "ip daddr { $LAN_V4, 255.255.255.255 }" in rule


#: A placeholder as the installer writes them: upper case between two @ signs. `@github_git` (an
#: nft set reference) is lower case with no closing @, so it is not one.
PLACEHOLDER = re.compile(r"@[A-Z][A-Z0-9_]*@")

#: Any address in a private range, which is where a site's own network lives.
PRIVATE_ADDRESS = re.compile(
    r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b"
)


#: The private and shared blocks as the network ranges they are: not anyone's network, and
#: exactly what the build user's tcp 443 rule excludes (below).
PRIVATE_BLOCKS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")


def test_the_firewall_template_holds_no_literal_lan_address() -> None:
    without_the_ranges = NFT
    for block in PRIVATE_BLOCKS:
        without_the_ranges = without_the_ranges.replace(block, "<range>")
    assert not PRIVATE_ADDRESS.findall(without_the_ranges)


def _build_user_443_rule() -> str:
    rules = [
        line
        for line in _chain("output")
        if 'skuid "wikimirror-sync"' in line and "tcp dport 443" in line
    ]
    assert len(rules) == 1, rules
    return rules[0]


def test_the_build_users_443_rule_excludes_every_private_and_shared_range() -> None:
    # The parse job handles attacker-editable HTML: it may reach public hosts on 443 (Enterprise,
    # S3) but not a host on the LAN or any other private network.
    rule = _build_user_443_rule()
    excluded = re.search(r"ip daddr != \{([^}]*)\}", rule)
    assert excluded is not None, rule
    assert set(re.findall(r"\d+\.\d+\.\d+\.\d+/\d+", excluded.group(1))) == set(PRIVATE_BLOCKS)
    assert rule.startswith("meta nfproto ipv4 ")
    assert rule.endswith("tcp dport 443 accept")


def test_the_private_ranges_the_443_rule_excludes_are_the_ones_a_lan_can_be_in() -> None:
    # LAN_V4 is not in the exclusion set because the installer only accepts a LAN inside these
    # blocks; if that list ever grew, the rule would silently let the parse job reach the new one.
    installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    declared = re.search(r"^PRIVATE_NETWORKS=\((.*?)\)", installer, re.M)
    assert declared is not None, "the installer's PRIVATE_NETWORKS moved"
    assert set(declared.group(1).split()) == set(PRIVATE_BLOCKS)


def test_the_embedding_accept_comes_before_the_build_users_443_rule() -> None:
    # The embedding server is on the LAN, which the 443 rule excludes, so it needs its own accept
    # first; if the order flipped, an embedding server on port 443 would be refused.
    output = _chain("output")
    embedding = [
        i for i, line in enumerate(output) if "$EMBEDDING_V4" in line and "wikimirror-sync" in line
    ]
    assert embedding == [output.index(_build_user_443_rule()) - 1]


def test_root_and_apt_keep_80_and_443_to_anywhere_so_a_lan_mirror_still_works() -> None:
    # Deliberate (see the template header): they parse nothing an attacker edits, and a site may
    # run an apt or PyPI mirror, or a proxy, on its own LAN.
    for user in ("root", "_apt"):
        (rule,) = [
            line for line in _chain("output") if f'skuid "{user}"' in line and "dport" in line
            and "@github_git" not in line and "udp" not in line
        ]
        assert "daddr" not in rule, rule


def test_the_firewall_template_substitutes_only_in_three_define_lines() -> None:
    lines = [line for line in NFT.splitlines() if PLACEHOLDER.search(line)]
    assert [line.split("=")[0].strip() for line in lines] == [
        "define LAN_V4",
        "define EMBEDDING_V4",
        "define EMBEDDING_PORT",
    ]
    assert not [line for line in lines if line.lstrip().startswith("#")], "a comment"
    # Each placeholder once: the rules refer to the defines, so the installer's work stays in
    # one place a reviewer can read.
    assert sorted(PLACEHOLDER.findall(NFT)) == [
        "@EMBEDDING_HOST@",
        "@EMBEDDING_PORT@",
        "@LAN_CIDR@",
    ]


def test_the_site_example_has_exactly_the_keys_the_template_substitutes() -> None:
    text = (DEPLOY / "site.env.example").read_text(encoding="utf-8")
    # Nothing is assumed about a site: every setting ships commented out, in the `# KEY=value`
    # shape an operator uncomments (a network that merely happens to equal the example's would
    # otherwise be unfixable: the installer refuses an unedited example). Each is still a key the
    # template knows.
    assert not _uncommented(text)
    shipped = set(re.findall(r"^# ([A-Z][A-Z_]*)=", text, re.M))
    assert shipped == {"LAN_CIDR", "EMBEDDING_HOST", "EMBEDDING_PORT"}
    assert shipped == {placeholder.strip("@") for placeholder in PLACEHOLDER.findall(NFT)}


EMBEDDING_BEGIN = "# >>> embedding-server"
EMBEDDING_END = "# <<< embedding-server"


def _outside_and_inside_the_embedding_markers() -> tuple[list[str], list[str]]:
    """The template's lines outside, and between, the markers the installer strips."""
    outside: list[str] = []
    inside: list[str] = []
    open_block = False
    for raw in NFT.splitlines():
        line = raw.strip()
        if line == EMBEDDING_BEGIN:
            assert not open_block, "markers nest"
            open_block = True
        elif line == EMBEDDING_END:
            assert open_block, "a closing marker with no opening one"
            open_block = False
        else:
            (inside if open_block else outside).append(line)
    assert not open_block, "an opening marker is never closed"
    return outside, inside


#: The API user's one permitted connection (D10): one host, one TCP port, nothing else.
API_EMBEDDING_RULE = (
    'meta skuid "wikimirror" ip daddr $EMBEDDING_V4 tcp dport $EMBEDDING_PORT accept'
)
#: The build user's, for the embedding run.
BUILD_EMBEDDING_RULE = (
    'meta skuid "wikimirror-sync" ip daddr $EMBEDDING_V4 tcp dport $EMBEDDING_PORT accept'
)


def test_the_embedding_defines_and_rules_are_the_only_lines_between_the_markers() -> None:
    _, inside = _outside_and_inside_the_embedding_markers()
    assert _uncommented("\n".join(inside)) == [
        "define EMBEDDING_V4 = @EMBEDDING_HOST@",
        "define EMBEDDING_PORT = @EMBEDDING_PORT@",
        API_EMBEDDING_RULE,
        BUILD_EMBEDDING_RULE,
    ]


def test_nothing_outside_the_embedding_markers_names_the_embedding_values() -> None:
    # nft rejects a rule that names an undefined variable; with no embedding server the installer
    # removes the bracketed lines, so anything else that named them would break the whole ruleset.
    outside, _ = _outside_and_inside_the_embedding_markers()
    assert not [line for line in outside if "EMBEDDING_" in line]


def test_the_embedding_server_rules_use_the_site_defines_for_address_and_port() -> None:
    rules = [line for line in _chain("output") if "$EMBEDDING_" in line]
    assert rules == [API_EMBEDDING_RULE, BUILD_EMBEDDING_RULE]


def _service_refusals(output: list[str]) -> list[int]:
    """Indexes of the three lines that refuse the API and Qdrant (the log, then two rejects)."""
    return [i for i, line in enumerate(output) if '"wikimirror", "qdrant"' in line]


def test_the_api_embedding_accept_comes_before_the_service_refusals() -> None:
    # The refusals match the whole user, so an accept below them would never be reached: the rule
    # only works above. And no accept may sit below them for the API to be widened by.
    output = _chain("output")
    assert len(_service_refusals(output)) == 3
    assert output.index(API_EMBEDDING_RULE) < min(_service_refusals(output))


def test_only_the_api_embedding_rule_is_admitted_above_the_service_refusals() -> None:
    # Before the refusals come only the replies to connections already open, loopback (Qdrant and
    # a local Ollama), and the API's one embedding rule. Every other accept, DNS included, comes
    # after them, so none can widen what the API or Qdrant may do.
    output = _chain("output")
    above = output[: min(_service_refusals(output))]
    assert [line for line in above if line.endswith("accept")] == [
        "ct state established,related accept",
        'oifname "lo" accept',
        API_EMBEDDING_RULE,
    ]


def test_the_api_embedding_rule_admits_one_host_and_one_tcp_port_and_nothing_wider() -> None:
    # A set, a negation, a range or a missing protocol would widen the one connection the API is
    # given; the rule is exactly the user, the defined host, the defined port and TCP.
    (rule,) = [line for line in _chain("output") if API_EMBEDDING_RULE in line]
    assert rule == API_EMBEDDING_RULE
    assert not any(token in rule for token in ("{", "!=", "-", "/", "udp", "icmp"))


def test_the_api_user_is_admitted_by_its_embedding_rule_alone_and_refused_otherwise() -> None:
    output = _chain("output")
    assert [line for line in output if 'skuid "wikimirror"' in line] == [API_EMBEDDING_RULE]
    refused = [line for line in output if '"wikimirror", "qdrant"' in line]
    assert len(refused) == 3
    assert all("accept" not in line for line in refused)


def test_qdrant_is_admitted_nowhere_in_the_ruleset() -> None:
    # No exception for Qdrant, ever: it is reached over loopback and dials nothing.
    rules = [line for line in _uncommented(NFT) if "skuid" in line and "qdrant" in line]
    assert len(rules) == 3, "the three refusals name it"
    assert all(line.startswith('meta skuid { "wikimirror", "qdrant" }') for line in rules)
    assert not [line for line in rules if "accept" in line]


def test_the_firewall_is_checked_as_a_whole_before_it_is_applied() -> None:
    installer = "\n".join(_uncommented((DEPLOY / "install.sh").read_text(encoding="utf-8")))
    stage = installer[installer.index("install_firewall() {") :]
    assert stage.index('nft -c -f "$conf"') < stage.index('nft -f "$conf"')
    # The rendering is what is installed, and a leftover placeholder stops it.
    assert 'render_firewall "$src" > "$rendered"' in stage
    assert "still holds the placeholder" in installer


def test_every_user_the_ruleset_names_is_one_the_installer_checks_for() -> None:
    named = set(re.findall(r'skuid (?:\{ )?((?:"[^"]+"(?:, )?)+)', "\n".join(_uncommented(NFT))))
    users = {user for group in named for user in re.findall(r'"([^"]+)"', group)}
    assert users == {"root", "_apt", "wikimirror", "wikimirror-sync", "qdrant"}
    installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    check = re.search(r"for user in (.*?); do\n\s+id ", installer)
    assert check is not None, "the installer's user-exists check moved"
    checked = set(check.group(1).replace('"$API_USER"', "wikimirror").replace(
        '"$SYNC_USER"', "wikimirror-sync").replace('"$QDRANT_USER"', "qdrant").split())
    assert users == checked, "an unknown name fails the whole ruleset load at boot"


# -- the dependencies are pinned, complete and installed from wheels --------------------------

CONSTRAINTS = DEPLOY / "constraints.txt"


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in _uncommented(CONSTRAINTS.read_text(encoding="utf-8")):
        name, equals, version = line.partition("==")
        assert equals, f"{line!r} is not an exact pin"
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name), line
        assert re.fullmatch(r"[0-9][A-Za-z0-9.!+_-]*", version), line
        assert name.lower() not in pins, f"{name} is pinned twice"
        pins[name.lower().replace("_", "-")] = version
    return pins


def test_every_constraint_is_an_exact_version() -> None:
    assert len(_pins()) > 30


def test_the_direct_dependencies_of_the_install_are_all_pinned() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    wanted = list(project["dependencies"])
    names = {
        re.split(r"[\[<>=!~ ;]", requirement, maxsplit=1)[0].lower().replace("_", "-")
        for requirement in wanted
    }
    assert names <= set(_pins()), sorted(names - set(_pins()))


def test_no_pin_is_left_for_a_package_this_project_does_not_use() -> None:
    # Pins that once belonged to a web-push dependency and a password hasher no longer in the
    # tree; a constraint on a package pip does not install is inert and only misleads.
    leftovers = {"pywebpush", "http-ece", "py-vapid", "argon2-cffi", "argon2-cffi-bindings"}
    assert not leftovers & set(_pins())


def test_each_pin_satisfies_the_floor_pyproject_declares() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    pins = _pins()
    for requirement in project["dependencies"]:
        match = re.match(r"([A-Za-z0-9._-]+)(?:\[[^\]]*\])?>=([0-9][^,; ]*)", requirement)
        if match is None:
            continue
        name, floor = match.group(1).lower().replace("_", "-"), match.group(2)
        pinned = tuple(int(part) for part in re.findall(r"\d+", pins[name])[:3])
        wanted = tuple(int(part) for part in re.findall(r"\d+", floor)[:3])
        assert pinned >= wanted, f"{name} is pinned at {pins[name]}, below the floor {floor}"


def test_the_qdrant_client_pin_is_the_servers_minor_version() -> None:
    # Qdrant supports a client at most one minor version from its server; a client at 1.19
    # against the 1.12.4 server warned on every connection and may send fields the server does
    # not know. A refresh of the pins takes the newest of everything, so this is what stops it.
    installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    server = re.search(r'^QDRANT_VERSION="(\d+)\.(\d+)\.\d+"$', installer, re.MULTILINE)
    assert server is not None, "QDRANT_VERSION in install.sh is no longer a plain x.y.z"
    client = re.match(r"(\d+)\.(\d+)", _pins()["qdrant-client"])
    assert client is not None, "the qdrant-client pin is not a version"
    assert client.groups() == server.groups(), (
        f"qdrant-client is pinned at {_pins()['qdrant-client']} but the server is "
        f"{'.'.join(server.groups())}.x (QDRANT_VERSION in deploy/install.sh): pin the newest "
        "client of the server's minor version in deploy/constraints.txt and pyproject.toml, or "
        "upgrade the server first"
    )


@pytest.mark.parametrize("script", ["install.sh", "update.sh"])
def test_the_scripts_install_dependencies_from_the_pins_and_from_wheels(script: str) -> None:
    text = (DEPLOY / script).read_text(encoding="utf-8")
    assert "constraints.txt" in text
    assert "--only-binary=:all:" in text
    # No exception: every pinned dependency has a wheel, so nothing is ever built on the box.
    assert "--no-binary" not in text
    pip_installs = [line for line in text.splitlines() if '/bin/pip" install' in line]
    # pip upgrades itself before the pins exist; every other install goes through the array.
    unpinned = [
        line
        for line in pip_installs
        if "PIP_PINNED" not in line
        and "--upgrade pip" not in line
        and not line.lstrip().startswith("#")
    ]
    assert not unpinned, unpinned


# -- the nightly update -----------------------------------------------------------------------

UPDATE_TIMER = "wiki-mirror-update.timer"
UPDATE_SERVICE = "wiki-mirror-update.service"


def test_update_timer_fires_at_0220_local_time_with_no_zone_written() -> None:
    timer = _unit(UPDATE_TIMER)["Timer"]
    # No zone on purpose: the container's own time zone decides when 02:20 is, so the file
    # carries nobody's location (docs/OPERATIONS.md, "Time zone"). 02:20 is a quiet hour.
    assert timer["OnCalendar"] == ["*-*-* 02:20:00"]
    assert timer["RandomizedDelaySec"] == ["300"]
    assert timer["Persistent"] == ["true"]
    assert timer["Unit"] == [UPDATE_SERVICE]
    assert _unit(UPDATE_TIMER)["Install"]["WantedBy"] == ["timers.target"]


def test_no_timer_or_script_names_a_regional_time_zone() -> None:
    # A region/city zone is a location. UTC is not (the build timer follows Wikimedia's own UTC
    # publishing schedule, which is why it is the one place a zone is written).
    region = re.compile(r"\b(?:America|Europe|Asia|Africa|Australia|Pacific|Atlantic)/[A-Z]\w+")
    shipped = [
        *UNITS.glob("*.timer"),
        *UNITS.glob("*.service"),
        *DEPLOY.glob("*.sh"),
        DEPLOY / "wiki-mirror",
    ]
    assert shipped
    assert not [path.name for path in shipped if region.search(path.read_text(encoding="utf-8"))]


def test_the_monthly_build_timer_stays_in_utc_with_the_snapshot_schedule() -> None:
    assert _unit("wiki-mirror-build.timer")["Timer"]["OnCalendar"] == ["*-*-02 05:00:00 UTC"]


def test_update_service_runs_the_unattended_updater_once_as_root_without_retry() -> None:
    service = _unit(UPDATE_SERVICE)["Service"]
    assert service["Type"] == ["oneshot"]
    update_sh = "/opt/wiki-mirror/deploy/update.sh"
    assert service["ExecStart"] == [f"{update_sh} --unattended"]
    # The checkout is root-owned on purpose, so root fetches it; and a failed update has already
    # rolled itself back, so a retry would only repeat the failure.
    assert service["User"] == ["root"]
    assert service["Restart"] == ["no"]


def test_update_service_can_write_everything_the_updater_writes() -> None:
    service = _unit(UPDATE_SERVICE)["Service"]
    assert service["ProtectSystem"] == ["strict"]
    writable = service["ReadWritePaths"][0].split()
    # checkout + venv, installed units, the wiki-mirror links (/usr/sbin is the second one), and
    # the build lock / update.json.
    assert writable == [
        "/opt/wiki-mirror",
        "/etc/systemd/system",
        "/usr/local/bin",
        "/usr/sbin",
        "/var/lib/wiki-mirror/state",
    ]
    # A checkout cloned over SSH (a private fork) keeps its deploy key in /root/.ssh: the fetch
    # must be able to read it.
    assert service["ProtectHome"] == ["read-only"]


def test_every_shipped_unit_is_installed_and_the_update_timer_is_opt_in() -> None:
    installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    declared = re.search(r"^UNITS=\((.*?)\)", installer, re.S | re.M)
    assert declared is not None, "the installer's UNITS array moved"
    installed = set(declared.group(1).split())
    assert installed == {unit.name for unit in UNITS.glob("wiki-mirror*")}
    # What is always enabled and started: the services and the monthly build and maintenance
    # timers, not the update timer, which is added only on --auto-update or when it is already
    # enabled (test_install_repo_and_updates.py runs both ways).
    always = re.search(r"local to_enable=\((.*?)\)", installer)
    assert always is not None, "the installer's enable list moved"
    assert set(always.group(1).split()) == {
        "wiki-mirror-qdrant.service",
        "wiki-mirror.service",
        "wiki-mirror-build.timer",
        "wiki-mirror-maintain.timer",
    }
    assert f"to_enable+=({UPDATE_TIMER})" in installer
    assert 'run systemctl enable "${to_enable[@]}"' in installer
    assert 'for unit in "${to_enable[@]}"; do' in installer


def test_the_installer_links_the_cli_at_both_paths() -> None:
    # `pct enter <ctid>` has no /usr/local/bin on its PATH, but has /usr/sbin.
    installer = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    body = installer.split("install_cli() {")[1].split("\n}\n")[0]
    assert "/usr/local/bin/wiki-mirror" in body
    assert "/usr/sbin/wiki-mirror" in body
    assert 'run ln -sfn "$target" "$link"' in body
    assert "/usr/sbin" in installer.split("${BOLD}Next:${RESET}")[1]


def test_no_shipped_text_tells_the_operator_to_run_exec_bash_login() -> None:
    offenders = [
        str(path.relative_to(ROOT))
        for folder in (DEPLOY, ROOT / "docs")
        for path in folder.rglob("*")
        if path.is_file() and "exec bash -l" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []


def test_cli_update_documents_and_passes_on_the_format_flag() -> None:
    text = (DEPLOY / "wiki-mirror").read_text(encoding="utf-8")
    assert "--accept-format-change" in text
    assert 'exec "$APP_DIR/deploy/update.sh" "$@"' in text


# -- the format guard -------------------------------------------------------------------------


def _format_line() -> str:
    """The FORMAT line the code builds: the schema, the chunker and the index format."""
    return (
        f"store={store._SCHEMA_VERSION} chunker={index.chunker_fingerprint()}"
        f" index={index.INDEX_FORMAT}"
    )


def test_the_format_file_equals_the_line_built_from_the_code() -> None:
    # update.sh holds an update back when this file changes between two commits. If the file could
    # drift from the constants, a commit that changed the stored data's format could slip through
    # unheld; this test fails that commit until the file says what the code does.
    assert (DEPLOY / "FORMAT").read_text(encoding="utf-8") == _format_line() + "\n"


def test_the_format_file_is_one_line() -> None:
    assert len((DEPLOY / "FORMAT").read_text(encoding="utf-8").splitlines()) == 1


def test_the_format_line_leaves_out_the_parser_version() -> None:
    # A parser change only affects the next build, not what is served: it must not hold an update.
    assert "parser" not in (DEPLOY / "FORMAT").read_text(encoding="utf-8")


def test_update_script_decides_the_format_before_it_merges() -> None:
    text = "\n".join(_uncommented((DEPLOY / "update.sh").read_text(encoding="utf-8")))
    assert text.index('format_of "$CURRENT"') < text.index("git merge --ff-only")
    assert text.index('format_of "$TARGET"') < text.index("git merge --ff-only")
    assert "deploy/FORMAT" in text


def test_update_script_takes_the_builds_own_lock_without_waiting() -> None:
    text = "\n".join(_uncommented((DEPLOY / "update.sh").read_text(encoding="utf-8")))
    assert '"$STATE_DIR/build.lock"' in text
    assert "flock -n" in text
    # The lock is taken before the merge, so a build cannot start in the middle of the swap.
    assert text.index("take_build_lock ||") < text.index("git merge --ff-only")


# -- the shell scripts parse ------------------------------------------------------------------


@pytest.mark.parametrize("script", ["install.sh", "update.sh", "wiki-mirror"])
def test_the_shell_scripts_are_valid_bash(script: str) -> None:
    bash = shutil.which("bash")
    assert bash is not None, "no bash on this machine"
    result = subprocess.run(  # noqa: S603 - fixed argv, a repo file
        [bash, "-n", str(DEPLOY / script)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
