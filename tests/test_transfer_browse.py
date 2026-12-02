"""Read-only transfer tools: the model sees the server and the request record, never a copy."""

# ruff: noqa: F811
import json
import stat
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import paramiko
import pytest
from test_analysis_batch import bridge, payload  # noqa: F401
from test_atomx_sftp_integration import server  # noqa: F401
from test_conversation_tools import Client, reply, run, tool, turn  # noqa: F401

from mica.agents.analysis import (
    access,
    atomx_connections,
    conversation,
    conversation_skills,
    surface,
    transfer_browse,
)
from mica.agents.analysis.transfers import BROWSE_GUIDE, Transfers

OWNER = "alice@example.com"
EXPORT = "/TMA38_424546_29_11_2026_16_40_50_889"


def entry(name, *, folder=True, size=0, modified=1796000000):
    return SimpleNamespace(
        filename=name, st_mode=(stat.S_IFDIR if folder else stat.S_IFREG) | 0o755,
        st_size=size, st_mtime=modified,
    )


class Server:
    """A fake SFTP tree: path -> entries. Records every listing it serves."""

    def __init__(self, tree):
        self.tree, self.listed, self.closed = tree, [], False

    def listdir_attr(self, path):
        self.listed.append(path)
        if path not in self.tree:
            raise FileNotFoundError(path)
        if isinstance(self.tree[path], Exception):
            raise self.tree[path]
        return list(self.tree[path])

    def close(self):
        self.closed = True


def real_export():
    # The folder names of the 2026-11-30 TMA38 request that the name matcher could not find.
    slides = ["CPS20260608_BCA_TMA_45", "Columbia_TMA_37_2", "Columbia_TMA_38_3", "TMA39"]
    return {
        "/": [entry(EXPORT.strip("/")), entry("readme.txt", folder=False, size=12)],
        EXPORT: [entry("DecodedFiles"), entry("flatFiles")],
        EXPORT + "/DecodedFiles": [entry(s) for s in slides],
        EXPORT + "/flatFiles": [entry(s) for s in slides],
    }


def test_tree_lists_each_level_before_descending_and_counts_files():
    server = Server(real_export())
    result = transfer_browse.list_tree(server, "/", 3)
    assert server.listed == ["/", EXPORT, EXPORT + "/DecodedFiles", EXPORT + "/flatFiles"]
    assert result["complete"] and result["listings"] == 4
    assert (result["files"], result["bytes"], result["file_names"]) == (1, 12, ["readme.txt"])
    export = result["folders"][0]
    assert export["name"] == EXPORT.strip("/") and export["modified"].startswith("2026-11-")
    decoded = export["folders"][0]
    assert [f["name"] for f in decoded["folders"]] == [
        "CPS20260608_BCA_TMA_45", "Columbia_TMA_37_2", "Columbia_TMA_38_3", "TMA39",
    ]
    assert "folders" not in decoded["folders"][0]  # Below the requested depth: names only.
    assert "untrusted" in result["note"]


def test_limits_mark_what_was_not_listed_instead_of_hiding_it(monkeypatch):
    tree = {"/": [entry(f"export{i:03d}") for i in range(5)]}
    tree.update({f"/export{i:03d}": [entry("DecodedFiles")] for i in range(5)})
    monkeypatch.setattr(transfer_browse, "LISTINGS", 3)
    result = transfer_browse.list_tree(Server(tree), "/", 2)
    assert not result["complete"] and result["listings"] == 3
    assert [f["name"] for f in result["folders"]] == [f"export{i:03d}" for i in range(5)]
    assert ["not_listed" in f for f in result["folders"]] == [False, False, True, True, True]
    monkeypatch.setattr(transfer_browse, "FOLDER_ROWS", 2)
    wide = transfer_browse.list_tree(Server(tree), "/", 1)
    assert len(wide["folders"]) == 2 and wide["more_folders"] == 3 and not wide["complete"]


def test_unreadable_child_is_reported_and_missing_root_is_an_error():
    tree = real_export()
    tree[EXPORT + "/flatFiles"] = PermissionError("denied")
    result = transfer_browse.list_tree(Server(tree), EXPORT, 2)
    assert result["folders"][1] == {
        "name": "flatFiles", "modified": result["folders"][1]["modified"],
        "not_listed": "not readable with this login",
    }
    with pytest.raises(FileNotFoundError):
        transfer_browse.list_tree(Server(tree), "/missing", 1)


@pytest.mark.parametrize("value,path", [
    ("", "/"), ("/", "/"), ("TMA38_export/", "/TMA38_export"), (" /a/b/ ", "/a/b"),
])
def test_paths_are_normalized_to_absolute_folders(value, path):
    assert transfer_browse.Browse(path=value).path == path


@pytest.mark.parametrize("value", ["/a/../b", "/a//b", "/a/./b", "/a\nb"])
def test_traversal_and_control_characters_are_refused(value):
    with pytest.raises(ValueError):
        transfer_browse.Browse(path=value)


@pytest.fixture
async def private(turn, monkeypatch):
    bridge, event_id, record, grant = turn
    bridge.settings.transfers_enabled = True
    assert grant.private
    server = Server(real_export())
    logins = []

    def client(settings, login):
        logins.append(login)
        assert login == {"username": "user", "password": "secret"}
        return server

    monkeypatch.setattr(transfer_browse, "Client", client)
    monkeypatch.setattr(Transfers, "authorize", Mock())
    monkeypatch.setattr(
        Transfers, "login", AsyncMock(return_value={"status": "valid", "version": "rev1"})
    )
    monkeypatch.setattr(
        atomx_connections.Connections, "decrypt",
        AsyncMock(side_effect=lambda *a: {"username": "user", "password": "secret"}),
    )
    record["conversation_steps"] = [{"tool": "browse_atomx", "status": "error"}]
    return bridge, record, grant, server, logins


async def test_browse_uses_the_saved_login_and_hands_over_the_playbook_once(private):
    bridge, record, grant, server, logins = private
    call = transfer_browse.Browse(path=EXPORT, depth=2)
    first = await transfer_browse.run(bridge, bridge.store, grant, record, call)
    slides = [f["name"] for f in first["folders"][0]["folders"]]
    assert "Columbia_TMA_38_3" in slides and server.closed
    assert logins == [{}]  # The decrypted login is cleared once the listing returns.
    assert first["playbook"] == conversation_skills.load("atomx-transfer")["body"]
    Transfers.authorize.assert_called_once_with(grant.project_id, OWNER)
    record["conversation_steps"] = [
        {"tool": "browse_atomx", "status": "ok"}, {"tool": "transfer_status", "status": "error"},
    ]
    second = await transfer_browse.run(bridge, bridge.store, grant, record, call)
    assert "playbook" not in second and second["folders"] == first["folders"]
    assert "secret" not in json.dumps([first, second])


async def test_rejected_login_marks_the_connection_and_never_leaks_server_text(
    private, monkeypatch
):
    bridge, record, grant, _server, _ = private
    monkeypatch.setattr(transfer_browse, "Client", Mock(
        side_effect=paramiko.AuthenticationException("server said: bad password secret")
    ))
    result = AsyncMock()
    monkeypatch.setattr(atomx_connections.Connections, "result", result)
    with pytest.raises(ValueError, match="rejected the saved login") as failure:
        await transfer_browse.run(
            bridge, bridge.store, grant, record, transfer_browse.Browse()
        )
    assert "secret" not in str(failure.value)
    result.assert_awaited_once_with(OWNER, "rev1", "auth_failed")


@pytest.mark.parametrize("error,message", [
    (paramiko.SSHException("reset"), "could not be reached"),
    (TimeoutError("slow"), "could not be reached"),
])
async def test_transient_server_errors_are_repairable_tool_errors(
    private, monkeypatch, error, message
):
    bridge, record, grant, _server, _ = private
    monkeypatch.setattr(transfer_browse, "Client", Mock(side_effect=error))
    with pytest.raises(ValueError, match=message):
        await transfer_browse.run(bridge, bridge.store, grant, record, transfer_browse.Browse())


async def test_missing_folder_names_the_path_and_no_login_opens_no_connection(
    private, monkeypatch
):
    bridge, record, grant, server, logins = private
    with pytest.raises(ValueError, match="No such AtoMx folder: /nope"):
        await transfer_browse.run(
            bridge, bridge.store, grant, record, transfer_browse.Browse(path="/nope")
        )
    monkeypatch.setattr(Transfers, "login", AsyncMock(return_value={}))
    with pytest.raises(ValueError, match="private connection form"):
        await transfer_browse.run(bridge, bridge.store, grant, record, transfer_browse.Browse())
    assert len(logins) == 1  # Only the first call reached the server.


async def test_shared_slack_reads_go_private_and_unattended_turns_get_nothing(private, bridge):
    bridge, record, grant, server, _ = private
    channel = {**record, "payload": payload(channel="C1", channel_type="channel")}
    shared = access.resolve(bridge.app, bridge.settings, bridge.store, channel)
    assert not transfer_browse.private_context(bridge, channel, shared)
    assert transfer_browse.offered(bridge, channel, shared)
    await transfer_browse.run(bridge, bridge.store, shared, channel, transfer_browse.Status())
    # The read happened in a shared thread, so this request's replies go to the requester.
    assert channel["personal_reply"] == OWNER and surface.personal(channel)
    assert not surface.personal(record)
    for unattended in ({"ambient": True}, {"private_contribution": True}):
        turn = {**channel, **unattended}
        turn.pop("personal_reply")
        assert not transfer_browse.offered(bridge, turn, shared)
        with pytest.raises(ValueError, match="only shown to the requester"):
            await transfer_browse.run(bridge, bridge.store, shared, turn, transfer_browse.Status())
        assert "personal_reply" not in turn
    bridge.settings.transfer_browse = False
    with pytest.raises(ValueError, match="not enabled"):
        await transfer_browse.run(bridge, bridge.store, grant, record, transfer_browse.Browse())
    assert server.listed == []


def pending(grant, number, **changes):
    row = {
        "id": f"{number:032x}", "project": grant.project_id, "requested_by": OWNER,
        "state": "failed", "created": 1796000000 + number, "attempt": 0, "tick": 2,
        "request": {"sample": "TMA38", "as_sample": "TMA38", "export_root": EXPORT},
        "config": {"bucket": "lab-data", "raw_prefix": "raw/", "additional_prefix": "extra/",
                   "status_prefix": "raw/.mica-transfers/"},
        "notice": ["I could not find TMA38 in your AtoMx exports.\n• `Columbia_TMA_38_3` "
                   "transfer &lt;slide folder&gt; from &lt;export folder&gt;", []],
    }
    row.update(changes)
    return row


async def test_status_reports_what_happened_for_the_requesters_own_requests(
    private, monkeypatch
):
    bridge, record, grant, _server, _ = private
    monkeypatch.setattr(
        Transfers, "destination_markers",
        Mock(return_value={"done": {"provenance": "bucket_marker", "scopes": ["raw"]}}),
    )
    monkeypatch.setattr(
        atomx_connections.Connections, "status", AsyncMock(return_value={"status": "saved"})
    )
    rows = [
        pending(grant, 1),
        pending(grant, 2, requested_by="someone-else@example.com"),
        pending(grant, 3, project="another-project"),
        pending(grant, 4, state="failed", job_run="a" * 32, job_kind="pull",
                request={"sample": "Slide 9", "as_sample": "TMA9", "export_root": ""}),
        pending(grant, 5, state="preview", expires=time.time() + 86400, job_kind="inventory",
                job_run="b" * 32,
                request={"sample": "Columbia_TMA_38_3", "as_sample": "TMA38",
                         "export_root": EXPORT},
                preview={"sample": "Columbia_TMA_38_3", "export_root": EXPORT,
                         "run_folder": "20261122_101010_S1", "n_files": 15520,
                         "total_bytes": 119523386492},
                notice=["Transfer AtoMx folder *Columbia_TMA_38_3* as *TMA38*?", ["confirm"]]),
    ]
    for row in rows:
        await bridge.repository.set_connector_state("transfer-pending:" + row["id"], row)
    await bridge.repository.set_connector_state(
        "atomx-user-runs:" + atomx_connections.digest(OWNER), {"ids": [r["id"] for r in rows]},
    )
    bridge.store.put(
        f"tasks/transfers/{'a' * 32}/pull-result.json",
        json.dumps({"status": "failed", "step": "staging", "error_class": "OSError",
                    "message": "raw server text"}).encode(),
    )
    result = await transfer_browse.run(
        bridge, bridge.store, grant, record, transfer_browse.Status()
    )
    assert result["connection"] == "saved" and "playbook" in result
    newest, copy_failure, first = result["requests"]  # Other users and projects are excluded.
    assert newest["state"] == "preview" and newest["approve_by"].endswith("UTC")
    assert newest["preview"] == {
        "export_root": EXPORT, "slide_folder": "Columbia_TMA_38_3",
        "run_folder": "20261122_101010_S1", "files": 15520, "bytes": 119523386492,
    }
    assert (newest["raw"], newest["additional"]) == (
        "gs://lab-data/raw/TMA38/", "gs://lab-data/extra/TMA38/",
    )
    assert copy_failure["job_result"] == {
        "status": "failed", "failed_step": "staging", "error_class": "OSError",
    }
    assert copy_failure["last_job"] == "copy"
    assert copy_failure["export_root"] == "(searched for by name)"
    assert "raw server text" not in json.dumps(result)
    assert first["last_message"].endswith("transfer <slide folder> from <export folder>")
    assert first["destination_now"].startswith("done.txt present")
    only = await transfer_browse.run(
        bridge, bridge.store, grant, record, transfer_browse.Status(sample="tma9")
    )
    assert [r["save_as"] for r in only["requests"]] == ["TMA9"]


async def test_status_is_bounded_and_reads_details_for_the_newest_only(private, monkeypatch):
    bridge, record, grant, _server, _ = private
    markers = Mock(return_value={})
    monkeypatch.setattr(Transfers, "destination_markers", markers)
    monkeypatch.setattr(
        atomx_connections.Connections, "status", AsyncMock(return_value={})
    )
    rows = [pending(grant, n) for n in range(1, 13)]
    for row in rows:
        await bridge.repository.set_connector_state("transfer-pending:" + row["id"], row)
    await bridge.repository.set_connector_state(
        "atomx-user-runs:" + atomx_connections.digest(OWNER), {"ids": [r["id"] for r in rows]},
    )
    result = await transfer_browse.run(
        bridge, bridge.store, grant, record, transfer_browse.Status()
    )
    assert len(result["requests"]) == transfer_browse.REQUESTS
    assert result["requests"][0]["pending_id"] == rows[-1]["id"]
    assert markers.call_count == transfer_browse.DETAILED
    assert result["connection"] == "not connected"


async def test_model_reads_status_then_answers_without_starting_a_transfer(private):
    bridge, record, grant, _server, _ = private
    record["conversation_steps"] = []
    client = Client(tool("transfer_status", sample=""), reply("No transfers yet."))
    decision = await run((bridge, record["event_id"], record, grant), client)
    assert decision.route == "reply" and decision.reply == "No transfers yet."
    assert [s["status"] for s in record["conversation_steps"]] == ["ok"]
    offered = [t["name"] for t in client.calls[0]["tools"]]
    assert {"browse_atomx", "transfer_status", "propose_transfer"} <= set(offered)
    returned = json.loads(client.calls[1]["messages"][-1]["content"][0]["content"][0]["text"])
    assert returned["requests"] == [] and "## Choosing the source" in returned["playbook"]


def channel_turn(bridge, record):
    from analysis_helpers import seed_project

    seed_project(bridge.store, name="shared", channel="C1", publish=True)
    record["payload"] = payload(channel="C1", channel_type="channel", kind="app_mention")
    record["conversation_steps"] = []
    grant = access.resolve(bridge.app, bridge.settings, bridge.store, record)
    assert grant.allowed and not grant.private
    return grant


async def test_channel_read_makes_the_reply_private_and_stops_narration(private, monkeypatch):
    from mica.agents.analysis import answer_stream

    bridge, record, _grant, _server, _ = private
    grant = channel_turn(bridge, record)
    notes = []

    async def notify(event_id, saved, phase, text, **kwargs):
        notes.append(text)

    monkeypatch.setattr(bridge, "notify", notify)

    def narrated(text):
        return "tool_use", [
            {"type": "text", "text": text},
            {"type": "tool_use", "id": "t1", "name": "transfer_status", "input": {}},
        ]

    client = Client(
        narrated("Checking your transfers."), narrated("TMA40 stopped in EXP_SECRET."),
        reply("EXP_SECRET details."),
    )
    decision = await run((bridge, record["event_id"], record, grant), client)
    assert decision.reply == "EXP_SECRET details." and surface.personal(record)
    assert {"browse_atomx", "transfer_status"} <= {t["name"] for t in client.calls[0]["tools"]}
    # Narration before the first private read is safe; nothing after it reaches the thread.
    assert "Checking your transfers." in notes
    assert not any("EXP_SECRET" in note for note in notes)
    assert not answer_stream.AnswerStream(bridge, record["event_id"], record, grant).enabled


@pytest.mark.parametrize("change", ["ambient", "private_contribution", "disabled"])
async def test_read_tools_are_withheld_from_unattended_turns_and_when_off(private, change):
    bridge, record, grant, _server, _ = private
    if change == "disabled":
        bridge.settings.transfer_browse = False
    else:
        record[change] = {"kind": "session_import"} if change == "ambient" else True
    client = Client(reply())
    await run((bridge, record["event_id"], record, grant), client)
    offered = {t["name"] for t in client.calls[0]["tools"]}
    assert not offered & set(transfer_browse.TOOLS)


def test_tool_specs_are_optional_and_outside_the_strict_grammar(bridge):
    assert not {t["name"] for t in conversation.tools_for(True)} & set(transfer_browse.TOOLS)
    bridge.settings.transfers_enabled = True
    specs = {t["name"]: t for t in conversation.tools_for(True, bridge.settings)}
    for name in transfer_browse.TOOLS:
        assert specs[name]["strict"] is False
        assert specs[name]["description"] == transfer_browse.DESCRIPTIONS[name]
        assert specs[name]["input_schema"]["additionalProperties"] is False
    assert not {
        t["name"] for t in conversation.tools_for(False, bridge.settings)
    } & set(transfer_browse.TOOLS)


async def test_context_guide_points_to_the_read_tools_when_enabled(private, monkeypatch):
    bridge, _record, grant, _server, _ = private
    monkeypatch.setattr(Transfers, "config", Mock())
    monkeypatch.setattr(
        atomx_connections.Connections, "status", AsyncMock(return_value={"status": "saved"})
    )
    service = Transfers(bridge, bridge.store)
    assert (await service.context(grant.project_id))["guide"] == BROWSE_GUIDE
    bridge.settings.transfer_browse = False
    assert "Omit export_root" in (await service.context(grant.project_id))["guide"]


def test_skill_loads_from_the_package_with_front_matter():
    skill = conversation_skills.load("atomx-transfer")
    assert skill["name"] == "atomx-transfer" and "AtoMx" in skill["description"]
    assert skill["body"].startswith("# AtoMx transfers") and "---" not in skill["body"][:5]
    for tool_name in ("transfer_status", "browse_atomx", "propose_transfer", "list_folders"):
        assert tool_name in skill["body"]
    with pytest.raises(ValueError):
        conversation_skills.load("../secrets")
    with pytest.raises(FileNotFoundError):
        conversation_skills.load("missing-skill")


def sftp_settings(server, **changes):
    values = {
        "transfer_host": server.config["host"], "transfer_port": server.config["port"],
        "transfer_host_key": server.config["host_key"],
    }
    return SimpleNamespace(**{**values, **changes})


def test_client_lists_a_real_sftp_server_with_the_pinned_host_key(server):
    client = transfer_browse.Client(sftp_settings(server), dict(server.login))
    try:
        result = transfer_browse.list_tree(client, "/", 3)
    finally:
        client.close()
    export = next(f for f in result["folders"] if f["name"] == "MyExport")
    assert {"DecodedFiles", "flatFiles"} <= {f["name"] for f in export["folders"]}
    decoded = next(f for f in export["folders"] if f["name"] == "DecodedFiles")
    assert decoded["folders"] and result["complete"]
    with pytest.raises(FileNotFoundError):
        client = transfer_browse.Client(sftp_settings(server), dict(server.login))
        try:
            transfer_browse.list_tree(client, "/missing", 1)
        finally:
            client.close()


def test_client_refuses_a_wrong_password_and_an_unpinned_host_key(server):
    with pytest.raises(paramiko.AuthenticationException):
        transfer_browse.Client(sftp_settings(server), {**server.login, "password": "wrong"})
    other = paramiko.RSAKey.generate(2048)
    changed = sftp_settings(server, transfer_host_key=f"ssh-rsa {other.get_base64()}")
    with pytest.raises(paramiko.SSHException):
        transfer_browse.Client(changed, dict(server.login))
