"""The one line installer, served by the gateway itself.

The script is a template with this gateway's URL baked in, so it is worth proving that it is
valid shell, that it points at us, and that it refuses a token the gateway rejected instead of
writing a broken Claude Code configuration.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest

INSTALL_URL = "/install.sh"

CURL_STUB = """#!/usr/bin/env bash
out=""
fmt=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -w) fmt="$2"; shift 2 ;;
    *) shift ;;
  esac
done
[ -n "$out" ] && printf '%s' '{"data":[{"id":"claude-opus-5-5","object":"model"},{"id":"claude-sonnet-5-5","object":"model"},{"id":"claude-haiku-4-5-20251001","object":"model"},{"id":"claude-fable-5-2","object":"model"}]}' > "$out"
[ "$fmt" = '%{http_code}' ] && printf '%s' "$GW_STATUS"
exit 0
"""


def stub_gateway(tmp_path, *, status: str = "200"):
    """A PATH that answers like a healthy gateway, plus a fake Claude Code binary."""
    home = tmp_path / "home"
    home.mkdir()
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    (binary_dir / "curl").write_text(CURL_STUB)
    (binary_dir / "claude").write_text("#!/usr/bin/env bash\necho \"claude $*\"\n")
    for name in ("curl", "claude"):
        (binary_dir / name).chmod(0o755)
    environment = {
        "HOME": str(home),
        "PATH": f"{binary_dir}:{os.environ['PATH']}",
        "SHELL": "/bin/bash",
        "GW_STATUS": status,
    }
    return home, environment


def run_installer(client, tmp_path, *args, status: str = "200"):
    home, environment = stub_gateway(tmp_path, status=status)
    script = tmp_path / "install.sh"
    script.write_bytes(client.get(INSTALL_URL).content)
    result = subprocess.run(
        ["bash", str(script), *args], capture_output=True, text=True, env=environment
    )
    return result, home, environment


def test_the_script_is_served_for_this_gateway(client):
    response = client.get(INSTALL_URL)

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/x-shellscript")
    # A cached installer would keep handing out a script that points at an old URL.
    assert response["Cache-Control"] == "no-store"
    body = response.content.decode()
    assert 'GATEWAY_URL="${OPEN_GATEWAY_URL:-http://testserver}"' in body
    assert "--token gw_" in body
    # Nothing secret is baked in: the key comes from the caller.
    assert "ANTHROPIC_AUTH_TOKEN=\"gw_" not in body


def test_the_public_url_setting_wins_over_the_request_host(client, settings):
    settings.GATEWAY_PUBLIC_URL = "https://gw.example.com"

    assert "GATEWAY_URL=\"${OPEN_GATEWAY_URL:-https://gw.example.com}\"" in client.get(
        INSTALL_URL
    ).content.decode()


def test_the_powershell_twin_is_served_too(client):
    response = client.get("/install.ps1")

    assert response.status_code == 200
    body = response.content.decode()
    # The Windows twin follows the same rule as bash: a profile the wrapper loads,
    # never a rewrite of the machine's own ~\.claude\settings.json.
    assert "claude --settings" in body
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" in body
    assert "'ANTHROPIC_AUTH_TOKEN',$" not in body
    assert "irm http://testserver/install.ps1" in body or "install.ps1" in body


def test_the_served_script_is_valid_bash(client, tmp_path):
    script = tmp_path / "install.sh"
    script.write_bytes(client.get(INSTALL_URL).content)

    result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


def test_the_installer_writes_a_wrapper_and_points_the_cli_at_us(client, tmp_path):
    result, home, environment = run_installer(
        client, tmp_path, "--token", "gw_test123", "--yes"
    )

    assert result.returncode == 0, result.stderr
    assert "token accepted" in result.stdout

    wrapper = home / ".local" / "bin" / "claude-gw"
    assert wrapper.exists()
    assert os.access(wrapper, os.X_OK)

    profile_path = home / ".config" / "open-gateway" / "claude-code.json"
    profile = json.loads(profile_path.read_text())
    assert profile["env"]["ANTHROPIC_BASE_URL"] == "http://testserver"
    assert profile["env"]["ANTHROPIC_AUTH_TOKEN"] == "gw_test123"
    # Model aliases come from the catalog the token check fetched, never from the machine.
    assert profile["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5-5"
    assert profile["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "claude-haiku-4-5-20251001"
    # The key is a secret: the file it lands in is not world readable.
    assert profile_path.stat().st_mode & 0o077 == 0
    # The wrapper is what applies it, because settings.json would otherwise win.
    assert "--settings" in wrapper.read_text()
    assert str(profile_path) in wrapper.read_text()
    # And the machine's own Claude Code config is left exactly as it was.
    assert not (home / ".claude").exists()

    status = subprocess.run(
        [str(wrapper), "status"], capture_output=True, text=True, env=environment
    )
    assert status.returncode == 0
    assert "http://testserver" in status.stdout
    assert "gw_test1" in status.stdout


def test_the_installer_leaves_the_cli_config_alone_when_the_key_is_rejected(client, tmp_path):
    result, home, _ = run_installer(
        client, tmp_path, "--token", "gw_wrong", "--yes", status="401"
    )

    assert result.returncode != 0
    assert "rejected this token" in result.stderr
    assert not (home / ".local").exists()
    assert not (home / ".claude").exists()


def test_the_installer_never_touches_anything_with_print(client, tmp_path):
    result, home, _ = run_installer(client, tmp_path, "--token", "gw_test123", "--print", "--yes")

    assert result.returncode == 0, result.stderr
    assert "nothing was written" in result.stdout
    assert not (home / ".local").exists()


@pytest.mark.parametrize("argument", ["--token", "--url"])
def test_a_flag_without_its_value_fails_loudly(client, tmp_path, argument):
    result, _, _ = run_installer(client, tmp_path, argument)

    assert result.returncode != 0
    assert "needs a value" in result.stderr
