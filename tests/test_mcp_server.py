"""The MCP server that makes this pipeline drivable from any agent harness."""

import importlib.util
import io
import json
from pathlib import Path

import pytest

SERVER_PATH = Path(__file__).resolve().parents[1] / "plugin" / "mcp" / "server.py"


@pytest.fixture(scope="module")
def server():
    spec = importlib.util.spec_from_file_location("vros_mcp_server", SERVER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(server, name, arguments=None):
    return server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
    )


def payload(response):
    return json.loads(response["result"]["content"][0]["text"])


# --- protocol -------------------------------------------------------------------------


def test_initialize_advertises_tools(server):
    response = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    result = response["result"]
    assert result["serverInfo"]["name"] == "video-review-os"
    assert "tools" in result["capabilities"]
    assert result["protocolVersion"]


def test_initialized_notification_gets_no_response(server):
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_unknown_notification_is_ignored(server):
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/whatever"}) is None


def test_unknown_method_is_an_error(server):
    response = server.handle_message({"jsonrpc": "2.0", "id": 7, "method": "does/not/exist"})
    assert response["error"]["code"] == -32601


def test_ping(server):
    assert server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"})["result"] == {}


# --- tools ----------------------------------------------------------------------------


def test_tools_list_is_well_formed(server):
    tools = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    assert tools
    for tool in tools:
        assert tool["name"].startswith("vros_")
        assert tool["description"].strip()
        assert tool["inputSchema"]["type"] == "object"
        # Handlers are internal plumbing and must not leak into the wire format.
        assert "handler" not in tool


def test_no_tool_can_publish(server):
    """Invariant #10: the pipeline ends at local renders. No upload surface, ever."""
    tools = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    # Names, not descriptions — a description saying "nothing is published" is the point.
    forbidden = ("publish", "upload", "post_to", "tiktok", "instagram", "youtube")
    for tool in tools:
        assert not any(word in tool["name"].lower() for word in forbidden), tool["name"]


def test_calling_an_unknown_tool_is_an_error(server):
    assert call(server, "vros_nope")["error"]["code"] == -32602


def test_a_failing_tool_returns_is_error_not_a_crash(server):
    response = call(server, "vros_perceive", {"project": "no-such-project"})
    assert response["result"]["isError"] is True
    assert "FileNotFoundError" in response["result"]["content"][0]["text"]


def test_providers_tool_reports_the_catalogue(server):
    result = payload(call(server, "vros_providers"))
    assert "perception" in result["kinds"]
    assert result["selected"]["perception"]


def test_read_artifact_rejects_a_path_traversal(server, tmp_path, monkeypatch):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    (tmp_path / "secret.json").write_text('{"secret": true}', encoding="utf-8")
    monkeypatch.setenv(server.WORKSPACE_ENV, str(tmp_path))
    response = call(server, "vros_read_artifact", {"project": str(project), "artifact": "../secret"})
    assert response["result"]["isError"] is True


def test_read_artifact_returns_a_project_artifact(server, tmp_path, monkeypatch):
    project = tmp_path / "clip-aaaaaaaaaaaa"
    project.mkdir()
    (project / "tags.json").write_text('{"schema_version": "video_review_os.tags.v2"}', encoding="utf-8")
    monkeypatch.setenv(server.WORKSPACE_ENV, str(tmp_path))
    result = payload(call(server, "vros_read_artifact", {"project": str(project), "artifact": "tags"}))
    assert result["schema_version"] == "video_review_os.tags.v2"


def test_scan_reports_an_empty_watch_folder(server, tmp_path, monkeypatch):
    monkeypatch.setenv(server.WORKSPACE_ENV, str(tmp_path))
    assert payload(call(server, "vros_scan"))["videos"] == []


# --- transport ------------------------------------------------------------------------


def test_serve_handles_a_line_delimited_session(server):
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
        '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        "\n"
        '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n'
    )
    stdout = io.StringIO()
    assert server.serve(stdin, stdout) == 0
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    # The notification and the blank line produce nothing; two requests produce two replies.
    assert [response["id"] for response in responses] == [1, 2]


def test_serve_reports_a_parse_error_and_continues(server):
    stdin = io.StringIO('not json\n{"jsonrpc":"2.0","id":9,"method":"ping"}\n')
    stdout = io.StringIO()
    server.serve(stdin, stdout)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["id"] == 9
