"""Project channels see transfer work; only sign-in links go to the requester privately."""

# ruff: noqa: F811

from types import SimpleNamespace

import pytest
from analysis_helpers import save_command, seed_project
from test_analysis_batch import bridge, payload  # noqa: F401

from mica.agents.analysis import access
from mica.agents.analysis.command_intent import Proposal
from mica.agents.analysis.transfers import Transfers

A = "alice@example.com"


@pytest.fixture
def channel(bridge, monkeypatch):
    seed_project(bridge.store, name="shared", channel="C1", publish=True)
    bridge.test_slack.chat_postMessage.side_effect = lambda **kw: {
        "ts": "9.0", "channel": "D9" if kw["channel"] == "U1" else kw["channel"],
    }

    async def status(self, owner):
        return {"status": "valid", "revision": "r1"}

    monkeypatch.setattr(Transfers, "config", lambda self, project: SimpleNamespace())
    monkeypatch.setattr("mica.agents.analysis.atomx_connections.Connections.status", status)
    return payload(channel="C1", channel_type="channel", kind="app_mention", text="AtoMx?")


def posts(bridge, *, dm):
    return [
        c.kwargs for c in bridge.test_slack.chat_postMessage.call_args_list
        if (c.kwargs["channel"] == "U1") == dm
    ]


def thread_text(bridge):
    updates = [c.kwargs for c in bridge.test_slack.chat_update.call_args_list]
    return str(posts(bridge, dm=False)) + str(updates)


async def test_login_status_from_a_channel_answers_in_the_thread(bridge, channel):
    event_id = await bridge.accept(channel, principal=A)
    record = await save_command(bridge, event_id, Proposal(operation="atomx login status"))
    assert access.resolve(bridge.app, bridge.settings, bridge.store, record).allowed
    assert await bridge.process(event_id, 0) == "complete"
    assert not posts(bridge, dm=True)
    assert "Your personal AtoMx connection: valid" in thread_text(bridge)
    assert "private conversation" not in thread_text(bridge)


async def test_connect_from_a_channel_sends_the_link_privately(bridge, channel, monkeypatch):
    from mica.agents.analysis import atomx_delivery

    monkeypatch.setattr(atomx_delivery, "AsyncWebClient", lambda **kwargs: bridge.test_slack)
    bridge.app.signed_link_secret = "k" * 40 + "0123456789abcdef"
    bridge.settings.transfers_enabled = True
    event_id = await bridge.accept(channel, principal=A)
    await save_command(bridge, event_id, Proposal(operation="connect atomx"))
    assert await bridge.process(event_id, 0) == "complete"
    [link] = posts(bridge, dm=True)
    assert "/integrations/atomx#" in link["text"] and link["thread_ts"] is None
    assert "/integrations/atomx" not in thread_text(bridge)
    assert "private link" in thread_text(bridge)
