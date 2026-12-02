"""Bounded maintenance never loses originals or repeats invalid model spending."""

# ruff: noqa: F811
import asyncio
import json
from contextlib import suppress
from unittest.mock import AsyncMock

import pytest
from test_analysis_batch import bridge  # noqa: F401
from test_analysis_direct import chat  # noqa: F401

from mica.agents.analysis import job_lifecycle, memory_archive, project_memory
from mica.agents.analysis import memory_compaction as compact
from mica.agents.analysis.config import CHECKPOINT_PREFIX

NOTE = "type: fact\nsource: Alice, 2026-10-10\nstatus: current\n\nUse viridis.\n"


async def seed(chat):
    chat.settings.memory_auto_edit = True
    chat.github.seed(
        {
            f"projects/{chat.pid}/PROJECT.md": "x" * 85000,
            f"projects/{chat.pid}/data/fact.md": NOTE,
            f"projects/{chat.pid}/_unmerged/abc/data/fact.md": NOTE + "A different fact.\n",
        }
    )
    return await chat.memory_backend.read(chat.pid)


def edits():
    return {"data/fact.md": NOTE + "A different fact.\n", "_unmerged/abc/data/fact.md": None}


async def test_coalesced_task_merges_one_set_and_preserves_originals(chat, monkeypatch):
    base = await seed(chat)
    dispatch = AsyncMock()
    monkeypatch.setattr(job_lifecycle, "enqueue", dispatch)
    await compact.enqueue(chat, chat.pid, project_memory.Saved())
    await compact.enqueue(chat, chat.pid, project_memory.Saved())
    dispatch.assert_awaited_once()
    model = AsyncMock(return_value=edits())
    monkeypatch.setattr(compact, "compact", model)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    model.assert_awaited_once()
    latest = await chat.memory_backend.read(chat.pid)
    assert latest.files["PROJECT.md"].text == base.files["PROJECT.md"].text
    assert latest.files["data/fact.md"].text == edits()["data/fact.md"]
    for path in ("data/fact.md", "_unmerged/abc/data/fact.md"):
        archived = memory_archive.archive_path(path, base.files[path].text)
        assert latest.files[archived].text == base.files[path].text
    assert "_unmerged/abc/data/fact.md" not in latest.files
    assert "PROJECT.md" not in model.call_args.args[2]["files"]  # Oversized group not truncated.
    chat.test_slack.chat_postMessage.assert_not_awaited()
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["last_success_at"] > 0 and state["last_success_head"] == base.head_oid


@pytest.mark.parametrize(
    "invalid",
    [
        {"data/fact.md": "invalid\x00binary"},
        {"INDEX.md": "invented index"},
        {"PROJECT.md": "overwrite outside selected set"},
        {"recipes/unseen.py": "destroy"},
    ],
)
async def test_invalid_output_cached_and_terminal_without_partial_commit(
    chat, monkeypatch, invalid
):
    base = await seed(chat)
    model = AsyncMock(return_value=invalid)
    monkeypatch.setattr(compact, "compact", model)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    model.assert_awaited_once()
    assert chat.github.head == base.head_oid
    key = f"{CHECKPOINT_PREFIX}/memory-compaction-v2/{chat.pid}/{compact.fingerprint(base)}.json"
    cache = json.loads(chat.store.get(key)[0])
    assert cache["done"] and cache["changes"] == invalid
    assert cache["outcome"].startswith("exhausted:")


@pytest.mark.parametrize("failure", [ValueError("incomplete_model_output"), TimeoutError()])
async def test_model_parse_and_transport_failures_are_bounded(chat, monkeypatch, failure):
    base = await seed(chat)
    model = AsyncMock(side_effect=failure)
    monkeypatch.setattr(compact, "compact", model)
    for _ in range(4):
        with suppress(TimeoutError):
            await compact.process(chat, chat.pid, base.head_oid, chat.store)
    assert model.await_count == (1 if isinstance(failure, ValueError) else 2)
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["outcome"] == "already_complete"
    assert "last_success_at" not in state  # Exhausted cached proposals are not recovery.
    assert chat.github.head == base.head_oid


async def test_stale_head_is_checked_before_model_and_newer_turn_survives(chat, monkeypatch):
    base = await seed(chat)
    chat.github.seed({f"projects/{chat.pid}/PROJECT.md": "New fact"})
    model = AsyncMock(return_value=edits())
    monkeypatch.setattr(compact, "compact", model)
    monkeypatch.setattr(job_lifecycle, "enqueue", AsyncMock())
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    model.assert_not_awaited()
    assert (await chat.memory_backend.read(chat.pid)).files["PROJECT.md"].text == "New fact"


async def test_other_project_commit_does_not_repeat_cached_model(chat, monkeypatch):
    base = await seed(chat)
    model = AsyncMock(side_effect=[TimeoutError(), edits()])
    monkeypatch.setattr(compact, "compact", model)
    monkeypatch.setattr(job_lifecycle, "enqueue", AsyncMock())
    with pytest.raises(TimeoutError):
        await compact.process(chat, chat.pid, base.head_oid, chat.store)
    chat.github.seed({"projects/another/PROJECT.md": "Unrelated change"})
    latest = await chat.memory_backend.read(chat.pid)
    await compact.process(chat, chat.pid, latest.head_oid, chat.store)
    assert model.call_args_list[0] == model.call_args_list[1]
    assert (await chat.memory_backend.read(chat.pid)).files["data/fact.md"].text == edits()[
        "data/fact.md"
    ]


async def test_parallel_heads_share_project_lease(chat, monkeypatch):
    base = await seed(chat)
    started, release = asyncio.Event(), asyncio.Event()

    async def model(*args, **kwargs):
        started.set()
        await release.wait()
        return edits()

    mocked = AsyncMock(side_effect=model)
    monkeypatch.setattr(compact, "compact", mocked)
    monkeypatch.setattr(job_lifecycle, "enqueue", AsyncMock())
    task = asyncio.create_task(compact.process(chat, chat.pid, base.head_oid, chat.store))
    await started.wait()
    await compact.process(chat, chat.pid, "b" * 40, chat.store)
    assert mocked.await_count == 1
    release.set()
    await task


async def test_different_heads_cannot_reset_project_call_budget(chat, monkeypatch):
    await seed(chat)
    now = [10000.0]
    monkeypatch.setattr(compact.time, "time", lambda: now[0])
    dispatch = AsyncMock()
    monkeypatch.setattr(job_lifecycle, "enqueue", dispatch)
    model = AsyncMock(return_value={"unseen.md": "invalid"})
    monkeypatch.setattr(compact, "compact", model)
    for n in range(8):
        chat.github.seed({f"projects/{chat.pid}/data/fact.md": NOTE + str(n)})
        latest = await chat.memory_backend.read(chat.pid)
        await compact.enqueue(chat, chat.pid, project_memory.Saved())
        # Calls arrive at/after the coalesced cooldown, still in the same hourly window.
        now[0] += 61
        await compact.process(chat, chat.pid, latest.head_oid, chat.store)
    assert model.await_count <= chat.settings.memory_compaction_calls_per_hour
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["calls"] <= chat.settings.memory_compaction_calls_per_hour
    assert dispatch.await_count <= 4


def test_working_set_pages_conflicts_and_budgets_serialized_unicode():
    from mica.agents.analysis.config import Settings

    settings = Settings(_env_file=None, memory_compaction_chars=2500)
    base = project_memory.Snapshot(
        head_oid="a" * 40,
        files={
            f"_unmerged/e{i}/data/fact.md": project_memory.File(text=NOTE + "λ" * 150, oid=str(i))
            for i in range(40)
        },
    )
    first, cursor = compact.working_set(base, settings)
    second, _ = compact.working_set(base, settings, cursor)
    assert first["files"] and second["files"] and first != second
    assert len(json.dumps(first, ensure_ascii=True)) <= settings.memory_compaction_chars
    assert len(json.dumps(second, ensure_ascii=True)) <= settings.memory_compaction_chars


async def test_three_call_hourly_budget_survives_new_fingerprints(chat, monkeypatch):
    await seed(chat)
    now = [10000.0]
    monkeypatch.setattr(compact.time, "time", lambda: now[0])
    dispatch = AsyncMock()
    monkeypatch.setattr(job_lifecycle, "enqueue", dispatch)
    model = AsyncMock(return_value={"unseen.md": "invalid"})
    monkeypatch.setattr(compact, "compact", model)
    for n in range(4):
        chat.github.seed({f"projects/{chat.pid}/data/fact.md": NOTE + str(n)})
        latest = await chat.memory_backend.read(chat.pid)
        await compact.process(chat, chat.pid, latest.head_oid, chat.store)
        now[0] += 601
    assert model.await_count == 3
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["outcome"] == "deferred:project_call_budget"
    assert state["pending"]["delay"] == 1797
    now[0] = 13601.0
    await compact.process(chat, chat.pid, latest.head_oid, chat.store)
    assert model.await_count == 4
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["calls"] == 1


async def test_crashed_model_attempts_do_not_restart_spending(chat, monkeypatch):
    base = await seed(chat)
    context, _ = compact.working_set(base, chat.settings)
    key = f"{CHECKPOINT_PREFIX}/memory-compaction-v2/{chat.pid}/{compact.fingerprint(base)}.json"
    chat.store.put(
        key, json.dumps({"base": base.model_dump(), "context": context, "attempts": 2}).encode()
    )
    model = AsyncMock()
    monkeypatch.setattr(compact, "compact", model)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    model.assert_not_awaited()
    assert json.loads(chat.store.get(key)[0])["done"]


async def test_invalid_repository_entry_is_quarantined_without_model_call(chat, monkeypatch):
    chat.settings.memory_auto_edit = True
    chat.github.seed({f"projects/{chat.pid}/data/invalid.md": "missing headers"})
    base = await chat.memory_backend.read(chat.pid)
    model = AsyncMock()
    monkeypatch.setattr(compact, "compact", model)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    model.assert_not_awaited()
    assert (await chat.memory_backend.read(chat.pid)).invalid == base.invalid


async def test_unavailable_repository_input_stops_after_two_attempts(chat, monkeypatch):
    chat.settings.memory_auto_edit = True
    monkeypatch.setattr(chat.memory_backend, "read", AsyncMock(return_value=None))
    with pytest.raises(RuntimeError, match="Memory input unavailable"):
        await compact.process(chat, chat.pid, "a" * 40, chat.store)
    await compact.process(chat, chat.pid, "a" * 40, chat.store)
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["outcome"] == "exhausted:unavailable_input"


def index_snapshot(settings, count=30):
    from test_memory_editor import snapshot

    files = {f"results/old-{i:02d}.md": NOTE + f"# Old narrow note {i}\nBODY NOT PRELOADED"
             for i in range(count)}
    layout = memory_archive.prepare({}, files, settings)
    return snapshot({p: t for p, t in layout.items() if t is not None})


def test_index_pressure_working_set_has_titles_headers_sizes_and_no_bodies():
    from mica.agents.analysis.config import Settings

    settings = Settings(_env_file=None, memory_index_target_chars=500)
    base = index_snapshot(settings)
    context, _ = compact.working_set(base, settings)
    assert compact.pressure(base, settings)
    assert context["files"] == {}
    assert context["index_chars"] == len(base.files["INDEX.md"].text)
    assert context["index_target_chars"] == 500
    assert "BODY NOT PRELOADED" not in json.dumps(context)
    assert len(context["index_entries"]) == 30
    row = context["index_entries"]["results/old-00.md"]
    assert ": Old narrow note 0\n" in context["index"]
    assert row["headers"] == NOTE.partition("\n\n")[0]
    assert row["bytes"] == len(base.files["results/old-00.md"].text.encode())
    assert len(json.dumps(context)) <= settings.memory_compaction_chars - 4000


async def test_full_entry_is_not_deferred_by_index_pressure_and_fits_in_one_call(monkeypatch):
    from test_memory_editor import mock_model, snapshot

    from mica.agents.analysis.config import Settings

    def reply(text, n):
        return {"content": [{"type": "tool_use", "id": f"t{n}", "name": "compact",
                             "input": {"changes": {"open.md": text}}}]}

    settings, requests = Settings(_env_file=None, memory_index_target_chars=500), []
    files = {p: f.text for p, f in index_snapshot(settings).files.items()}
    base = snapshot(files | {"open.md": "o" * 14500})
    context, _ = compact.working_set(base, settings)
    assert list(context["files"]) == ["open.md"]
    assert context["headroom"] == {"open.md": {"bytes": 14500, "target_bytes": 13926}}
    replies = [reply("o" * 17000, 1), reply("o" * 14000, 2), reply("Pending work.\n", 3)]
    mock_model(monkeypatch, replies, requests)
    changes = await compact.compact("k", "m", context, snapshot=base, settings=settings)
    feedback = [json.loads(r["messages"][-1]["content"][0]["content"]) for r in requests[1:]]
    assert [f["error"] for f in feedback] == ["file_limit", "headroom_needed"]
    assert changes == {"open.md": "Pending work.\n"}


def test_index_metadata_pages_within_context_and_conflicts_take_priority():
    from mica.agents.analysis.config import Settings

    settings = Settings(_env_file=None, memory_index_target_chars=500, memory_compaction_chars=2000)
    base = index_snapshot(settings)
    first, cursor = compact.working_set(base, settings)
    second, _ = compact.working_set(base, settings, cursor)
    assert first["index"] and second["index"] and first["index"] != second["index"]
    assert len(json.dumps(first)) <= 1000
    base.files["_unmerged/event/results/old-00.md"] = project_memory.File(text=NOTE, oid="")
    context, _ = compact.working_set(base, settings)
    assert "index_entries" not in context
    assert set(context["files"]) == {"results/old-00.md", "_unmerged/event/results/old-00.md"}


def test_metadata_paging_keeps_all_titled_choices_visible():
    from test_memory_editor import snapshot

    from mica.agents.analysis.config import Settings

    settings = Settings(_env_file=None)
    files = {f"results/retired-exploratory-threshold-trial-{i:02d}.md": (
        "type: result\nsource: " + "synthetic provenance " * 15
        + "\nstatus: superseded by results/current.md\n\n# Retired exploratory threshold trial "
        + str(i) + "; superseded narrow experiment\nPrivate body"
    ) for i in range(60)}
    layout = memory_archive.prepare({}, files, settings)
    base = snapshot({p: t for p, t in layout.items() if t is not None})
    context, _ = compact.working_set(base, settings)
    assert context["index"] == base.files["INDEX.md"].text
    assert 0 < len(context["index_entries"]) < 60
    assert all(path in context["index"] for path in files)
    assert "Private body" not in json.dumps(context)
    assert len(json.dumps(context)) <= settings.memory_compaction_chars - 4000


async def test_compaction_reads_candidates_and_persists_read_authorization(monkeypatch):
    from test_memory_editor import mock_model
    from test_memory_reads import read_response

    from mica.agents.analysis.config import Settings

    settings = Settings(_env_file=None, memory_index_target_chars=260)
    base = index_snapshot(settings, count=5)
    context, _ = compact.working_set(base, settings)
    requests = []
    changes = {"results/old-00.md": NOTE + "Merged",
               "results/old-01.md": None, "results/old-03.md": None}
    mock_model(monkeypatch, [read_response(["results/old-00.md", "results/old-01.md"]),
                            {"content": [{"type": "tool_use", "name": "compact",
                                          "input": {"changes": changes}}]}], requests)
    result = await compact.compact("test", "test", context, snapshot=base)
    assert result == changes
    assert context["read_paths"] == ["results/old-00.md", "results/old-01.md"]
    compact.validate(base, result, settings, set(context["read_paths"]))
    with pytest.raises(ValueError, match="outside_working_set"):
        compact.validate(base, {"results/old-02.md": NOTE}, settings, set(context["read_paths"]))


async def test_index_demotion_archives_original_and_reaches_target(chat, monkeypatch):
    chat.settings.memory_auto_edit = True
    chat.settings.memory_index_target_chars = 500
    base = index_snapshot(chat.settings, count=10)
    chat.github.seed({f"projects/{chat.pid}/" + p: f.text for p, f in base.files.items()})
    base = await chat.memory_backend.read(chat.pid)
    removals = {p: None for p in base.files if p.startswith("results/")}
    model = AsyncMock(return_value=removals)
    monkeypatch.setattr(compact, "compact", model)
    monkeypatch.setattr(job_lifecycle, "enqueue", AsyncMock())
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    latest = await chat.memory_backend.read(chat.pid)
    model.assert_awaited_once()
    assert len(latest.files["INDEX.md"].text) <= 500
    for path in removals:
        text = base.files[path].text
        assert latest.files[memory_archive.archive_path(path, text)].text == text


async def test_partial_index_proposal_is_rejected_before_any_commit(chat, monkeypatch):
    chat.settings.memory_auto_edit = True
    chat.settings.memory_index_target_chars = 300
    base = index_snapshot(chat.settings, count=10)
    chat.github.seed({f"projects/{chat.pid}/" + p: f.text for p, f in base.files.items()})
    base = await chat.memory_backend.read(chat.pid)
    monkeypatch.setattr(compact, "compact", AsyncMock(return_value={"results/old-00.md": None}))
    monkeypatch.setattr(job_lifecycle, "enqueue", AsyncMock())
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    latest = await chat.memory_backend.read(chat.pid)
    assert latest.head_oid == base.head_oid
    assert latest.files == base.files
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["outcome"] == "exhausted:index_target_not_reached"


async def test_regenerated_titled_index_still_schedules_new_pressure(chat, monkeypatch):
    chat.settings.memory_auto_edit = True
    chat.settings.memory_index_target_chars = 500
    base = index_snapshot(chat.settings, count=10)
    base.files["INDEX.md"].text = "".join(
        f"- [{p}]({p})\n" for p in base.files if p.startswith("results/")
    )
    assert len(base.files["INDEX.md"].text) < 500
    chat.github.seed({f"projects/{chat.pid}/" + p: f.text for p, f in base.files.items()})
    base = await chat.memory_backend.read(chat.pid)
    model = AsyncMock()
    monkeypatch.setattr(compact, "compact", model)
    dispatch = AsyncMock()
    monkeypatch.setattr(job_lifecycle, "enqueue", dispatch)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    model.assert_not_awaited()
    latest = await chat.memory_backend.read(chat.pid)
    assert compact.index_pressure(latest, chat.settings)
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state.get("settled") != compact.fingerprint(latest)
    assert state["pending"]["head"] == latest.head_oid
    dispatch.assert_awaited_once()


def test_demotion_rejects_core_required_archived_and_missing_entries():
    from test_memory_editor import snapshot

    from mica.agents.analysis.config import Settings

    settings = Settings(_env_file=None)
    base = snapshot({"PROJECT.md": "guide", "recipes/active.md": NOTE, "data/fact.md": NOTE})
    for path, reason in [("PROJECT.md", "core_deletion"),
                         ("recipes/active.md", "required_deletion"),
                         ("data/missing.md", "outside_working_set"),
                         ("archive/INDEX.md", "outside_working_set")]:
        with pytest.raises(ValueError, match=reason):
            compact.validate(base, {path: None}, settings, set(),
                             required_paths=frozenset({"recipes/active.md"}))
    compact.validate(base, {"data/fact.md": None}, settings, set())
    compact.validate(base, {"results/split-out.md": NOTE}, settings, set())
    for path in ("data/fact.md", "notes.md", "recipes/new.md"):
        with pytest.raises(ValueError, match="outside_working_set"):
            compact.validate(base, {path: NOTE}, settings, set())


async def test_repeated_index_pressure_obeys_cooldown_and_hourly_budget(chat, monkeypatch):
    chat.settings.memory_auto_edit = True
    chat.settings.memory_index_target_chars = 500
    now = [10000.0]
    monkeypatch.setattr(compact.time, "time", lambda: now[0])
    monkeypatch.setattr(job_lifecycle, "enqueue", AsyncMock())
    model = AsyncMock(return_value={})
    monkeypatch.setattr(compact, "compact", model)
    for i in range(4):
        base = index_snapshot(chat.settings, count=10 + i)
        chat.github.seed({f"projects/{chat.pid}/" + p: f.text for p, f in base.files.items()})
        base = await chat.memory_backend.read(chat.pid)
        await compact.process(chat, chat.pid, base.head_oid, chat.store)
        now[0] += 601
    assert model.await_count == 3
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["outcome"] == "deferred:project_call_budget"


async def test_index_shortfall_repairs_in_same_attempt_and_one_commit(chat, monkeypatch):
    from test_memory_editor import mock_model
    from test_memory_reads import read_response

    chat.settings.memory_auto_edit = True
    chat.settings.memory_index_target_chars = 300
    base = index_snapshot(chat.settings, count=10)
    chat.github.seed({f"projects/{chat.pid}/" + p: f.text for p, f in base.files.items()})
    base = await chat.memory_backend.read(chat.pid)
    partial = {"results/old-00.md": None}
    complete = {p: None for p in base.files if p.startswith("results/")}
    requests = []
    mock_model(monkeypatch, [
        read_response(["results/old-00.md"]),
        {"content": [{"type": "tool_use", "id": "proposal-1", "name": "compact",
                      "input": {"changes": partial}}]},
        {"content": [{"type": "tool_use", "id": "proposal-2", "name": "compact",
                      "input": {"changes": complete}}]},
    ], requests)
    monkeypatch.setattr(job_lifecycle, "enqueue", AsyncMock())
    commit = AsyncMock(wraps=chat.memory_backend.commit)
    monkeypatch.setattr(chat.memory_backend, "commit", commit)
    await compact.process(chat, chat.pid, base.head_oid, chat.store)
    commit.assert_awaited_once()
    assert len(requests) == 3 and requests[2]["tool_choice"]["type"] == "tool"
    feedback = json.loads(requests[2]["messages"][-1]["content"][0]["content"])
    assert feedback["error"] == "index_target_not_reached"
    assert feedback["proposed_index_chars"] > feedback["target_chars"] == 300
    latest = await chat.memory_backend.read(chat.pid)
    assert len(latest.files["INDEX.md"].text) <= 300
    state = await chat.repository.get_connector_state(compact.state_key(chat.pid))
    assert state["calls"] == 1
    key = f"{CHECKPOINT_PREFIX}/memory-compaction-v2/{chat.pid}/{compact.fingerprint(base)}.json"
    assert json.loads(chat.store.get(key)[0])["attempts"] == 1


async def test_shortfall_exhausts_existing_loop_without_partial_commit(monkeypatch):
    from test_memory_editor import mock_model

    from mica.agents.analysis.config import Settings

    settings = Settings(_env_file=None, memory_index_target_chars=300)
    base = index_snapshot(settings, count=10)
    context, _ = compact.working_set(base, settings)
    requests = []
    mock_model(monkeypatch, [
        {"content": [{"type": "tool_use", "id": f"proposal-{i}", "name": "compact",
                      "input": {"changes": {"results/old-00.md": None}}}]}
        for i in range(3)
    ], requests)
    with pytest.raises(ValueError, match="index_target_not_reached"):
        await compact.compact("test", "test", context, snapshot=base, settings=settings)
    assert len(requests) == 3
    assert [r["tool_choice"]["type"] for r in requests] == ["any", "tool", "tool"]
    assert "read_paths" not in context
