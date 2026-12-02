"""Personal replies from shared Slack conversations go to the requester's DM."""

# ruff: noqa: F811

from types import SimpleNamespace

import pytest
from analysis_helpers import seed_project
from test_analysis_batch import bridge, payload  # noqa: F401
from test_atomx_delivery import refusal

from mica.agents.analysis import access, connections, conversation, surface

SECRET = "Export EXP_29_11 holds TMA40 and TMA39."
A = "alice@example.com"


@pytest.fixture
def channel(bridge):
    seed_project(bridge.store, name="shared", channel="C1", publish=True)
    bridge.test_slack.chat_postMessage.side_effect = lambda **kw: {
        "ts": "9.0", "channel": "D9" if kw["channel"] == "U1" else kw["channel"],
    }
    return payload(channel="C1", channel_type="channel", kind="app_mention", text="AtoMx?")


def personal_turn(bridge, reply=SECRET):
    async def respond(_bridge, _event, record, _storage, grant, *args, **kwargs):
        surface.mark_personal(record, grant.email)  # What a private read does.
        return conversation.Decision(route="reply", reply=reply)

    bridge.decision.side_effect = respond


def posts(bridge, *, private):
    return [
        c.kwargs for c in bridge.test_slack.chat_postMessage.call_args_list
        if (c.kwargs["channel"] == "U1") == private
    ]


def shared_text(bridge):
    updates = [c.kwargs for c in bridge.test_slack.chat_update.call_args_list]
    return str(posts(bridge, private=False)) + str(updates)


async def test_personal_reply_goes_to_dm_and_thread_keeps_only_pointer(bridge, channel):
    personal_turn(bridge)
    event_id = await bridge.accept(channel, principal=A)
    assert await bridge.process(event_id, 0) == "complete"
    [private] = posts(bridge, private=True)
    assert SECRET in private["text"] and "<#C1>" in private["text"]
    assert private["thread_ts"] is None
    assert SECRET not in shared_text(bridge) and connections.POINTER in shared_text(bridge)
    record = await bridge.repository.get_connector_state("claude-event:" + event_id)
    # Thread history and project memory read terminal_reply: they keep only the pointer.
    assert record["terminal_reply"] == record["notice_text"] == connections.POINTER
    await bridge.notify(event_id, record, "complete", SECRET)  # A retried delivery.
    assert len(posts(bridge, private=True)) == 1
    assert SECRET not in shared_text(bridge)


async def test_refused_dm_tells_the_thread_why_without_the_reply(bridge, channel):
    personal_turn(bridge)
    bridge.test_slack.chat_postMessage.side_effect = lambda **kw: (
        (_ for _ in ()).throw(refusal("cannot_dm_bot")) if kw["channel"] == "U1"
        else {"ts": "9.0", "channel": kw["channel"]}
    )
    event_id = await bridge.accept(channel, principal=A)
    await bridge.process(event_id, 0)
    record = await bridge.repository.get_connector_state("claude-event:" + event_id)
    assert "this reply by direct message" in record["terminal_reply"]
    assert SECRET not in shared_text(bridge) and SECRET not in record["terminal_reply"]


async def test_ordinary_channel_and_dm_replies_are_unchanged(bridge, channel):
    bridge.decision.return_value = conversation.Decision(route="reply", reply="Public answer.")
    event_id = await bridge.accept(channel, principal=A)
    await bridge.process(event_id, 0)
    assert not posts(bridge, private=True) and "Public answer." in shared_text(bridge)
    personal_turn(bridge)
    event_id = await bridge.accept(payload(ts="2.0", text="AtoMx?"), principal=A)
    await bridge.process(event_id, 0)
    assert not posts(bridge, private=True) and SECRET in shared_text(bridge)


async def test_atomx_login_status_from_a_channel_answers_by_dm(bridge, channel, monkeypatch):
    from analysis_helpers import save_command

    from mica.agents.analysis.command_intent import Proposal
    from mica.agents.analysis.transfers import Transfers

    async def status(self, owner):
        return {"status": "valid", "revision": "r1"}

    monkeypatch.setattr(Transfers, "config", lambda self, project: SimpleNamespace())
    monkeypatch.setattr(
        "mica.agents.analysis.atomx_connections.Connections.status", status
    )
    event_id = await bridge.accept(channel, principal=A)
    record = await save_command(bridge, event_id, Proposal(operation="atomx login status"))
    assert access.resolve(bridge.app, bridge.settings, bridge.store, record).allowed
    assert await bridge.process(event_id, 0) == "complete"
    [private] = posts(bridge, private=True)
    assert "Your personal AtoMx connection: valid" in private["text"]
    assert "AtoMx connection: valid" not in shared_text(bridge)
    assert "private conversation" not in shared_text(bridge)
