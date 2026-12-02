"""Durable, confirmation-gated AtoMx control plane. No password enters a task record."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from html import escape
from typing import TYPE_CHECKING, Any

from google.api_core.exceptions import AlreadyExists, NotFound
from google.cloud import batch_v1

from mica.tool_catalog import transfer_capability

from . import (
    approvals,
    atomx_connections,
    atomx_delivery,
    job_lifecycle,
    observability,
    project_memory,
    transfer_cards,
    transfer_destinations,
)
from .access import Grant
from .commands import spec
from .progress import check_in_due, elapsed_label
from .registry import Registry
from .storage import GCSStorage, Storage
from .transfer_config import TransferProject, TransferRequest, age
from .transfer_jobs import job_spec

if TYPE_CHECKING:
    from .batch import BatchBridge
    from .commands import Command

log = logging.getLogger(__name__)

TERMINAL = {"done", "failed", "cancelled", "expired"}
ACTIVE = {"inventory", "submitting", "running", "cancelling"}
LOCK_WAIT_SECONDS = 30


# Artifacts are not trusted message text. Keep these vocabularies in sync with the
# standalone transfer tool; the API does not depend on its network adapters.
FAILURE_STEPS = frozenset({
    "config", "bootstrap", "sftp_auth", "sftp_listing", "staging", "upload", "verify", "markers",
})
FAILURE_CLASSES = frozenset({
    "AuthenticationException", "SSHException", "GoogleAPICallError", "InterruptedError",
    "TimeoutError", "PermissionError", "FileNotFoundError", "OSError", "KeyError", "TypeError",
    "ValueError", "RuntimeError", "UnknownError",
})
BROWSE_GUIDE = (
    "When transfer_status and browse_atomx are offered, call them "
    "before proposing or explaining a transfer: transfer_status for existing requests, "
    "failures and approval deadlines, browse_atomx for what is on the server. The first "
    "result includes the transfer playbook. Pass "
    "propose_transfer the exact export folder and slide folder you saw, with as_sample for "
    "the bucket folder name, and run_folder only for a run other than the newest; infer "
    "destinations from project documents, earlier requests "
    "or list_folders. Answer questions about the server from browse_atomx without "
    "starting a transfer. Only the requester's Approve click on the card starts a copy."
)


def failure_notice(result: dict[str, Any]) -> str:
    step, error = result.get("step"), result.get("error_class")
    if isinstance(step, str) and step in FAILURE_STEPS:
        detail = f" ({error})" if isinstance(error, str) and error in FAILURE_CLASSES else ""
        return f"AtoMx job failed during {step}{detail}. Ask me to retry when you're ready."
    return "AtoMx job failed. Ask me to retry when you're ready."


PLAN_PROBLEMS = {
    "No decoded run folder found",
    "Run folder not found",
    "No flatFiles folder for this slide",
    "Empty export or destination name collision",
    "Invalid source file",
    "Source file collides with reserved done.txt marker",
    "Symlinks and special files are not supported",
    "Invalid remote entry",
    "Invalid remote folder name",
    "Invalid sample name",
    "Export files unreadable",
}


def clip(value: Any, limit: int = 120) -> str:
    return " ".join(str(value).split())[:limit]


def within(root: str, start: str) -> bool:
    return not start or root == start or root.startswith(start.rstrip("/") + "/")


def missing_sample(name: str, inventory: dict[str, Any], matched: list[dict[str, Any]]) -> str:
    """Name what the search saw. Artifact text is clipped here and escaped by the caller."""
    lines = [f"I could not find {name} in your AtoMx exports."]
    for x in matched[:5]:
        problem = x.get("problem") if x.get("problem") in PLAN_PROBLEMS else "not transferable"
        lines.append(f"• `{clip(x['export_root'])}` / `{clip(x['sample'])}` matched: {problem}.")
    searched = inventory.get("searched") or {}
    exports = searched.get("exports") or []
    if exports:
        lines.append("Export folders I can see, with their DecodedFiles slide folders:")
        for export in exports[:15]:
            slides = ", ".join(clip(s, 60) for s in export.get("samples", [])[:8])
            lines.append(f"• `{clip(export['export_root'])}`: {slides or 'none'}")
        if int(searched.get("export_count", 0)) > 15:
            lines.append("…and more.")
    elif searched:
        lines.append(
            "I found no export folders (folders containing DecodedFiles) under "
            f"`{clip(searched.get('start', '/'))}`."
        )
    if searched.get("truncated"):
        lines.append("The search stopped early. Name the export folder to search it directly.")
    lines.append("Tell me which export and slide folder to use.")
    return "\n".join(lines)


def candidate(entry: dict[str, Any]) -> dict[str, Any]:
    """Bounded inventory facts the model can choose from; names are untrusted data."""
    keys = ("export_root", "sample", "as_sample", "run_folder", "n_files", "total_bytes",
            "status", "problem")
    row = {k: clip(entry[k], 300) if isinstance(entry[k], str) else entry[k]
           for k in keys if k in entry}
    if isinstance(entry.get("runs"), list):
        row["runs"] = [clip(r, 120) for r in entry["runs"][:10]]
    return row


def matches(
    inventory: dict[str, Any], wanted: dict[str, Any], searched_for: str
) -> list[dict[str, Any]]:
    """Inventory entries for this request. A spelling-insensitive worker match counts only
    for the name that inventory searched for; a reused inventory needs the exact folder."""
    target = wanted["as_sample"] or wanted["sample"]
    run = wanted.get("run_folder") or ""
    return [
        x for x in inventory.get("samples", [])
        if (x.get("matched", x["sample"] == wanted["sample"]) if searched_for == wanted["sample"]
            else x.get("matched") is not False and x["sample"] == wanted["sample"])
        and x.get("as_sample", x["sample"]) == target
        and within(x.get("export_root", ""), wanted["export_root"])
        and (not run or x.get("run_folder") in {run, None})
    ]


def stamp() -> str:
    return datetime.now(UTC).isoformat()


def read(storage: Storage, key: str) -> dict[str, Any] | None:
    try:
        return dict(json.loads(storage.get(key)[0]))
    except FileNotFoundError:
        return None


def markers(
    storage: Storage, sample: str, *, raw_prefix: str = "raw_outputs/raw/",
    additional_prefix: str = "raw_outputs/additional_files/",
    status_prefix: str = "transfer_status/",
) -> dict[str, Any]:
    values = {
        state: value
        for state in ("in_progress", "done", "failed")
        if (value := read(storage, f"{status_prefix}{sample}.{state}.json"))
    }
    record = values.pop("done", None)
    scopes = []
    for scope, prefix in (("raw", raw_prefix), ("additional_files", additional_prefix)):
        try:
            storage.read_prefix(f"{prefix}{sample}/done.txt", 1)
        except FileNotFoundError:
            continue
        scopes.append(scope)
    if scopes:
        values["done"] = {"provenance": "bucket_marker", "scopes": scopes}
    if record is not None:
        values["completion_record"] = record
    return values


def marker_state(values: dict[str, Any]) -> str:
    if "in_progress" in values:
        return "stuck" if age(values["in_progress"].get("heartbeat")) > 3600 else "in_progress"
    if "done" in values:
        if values["done"].get("provenance") == "bucket_marker":
            return "done.txt present in destination (contents not verified here)"
        if values["done"].get("provenance") == "backfill":
            return "done (backfilled; listing-only, not verified)"
        return "done (marker; manifest not rechecked here)"
    if "failed" in values:
        return "failed"
    if "completion_record" in values:
        return "historical completion record only; destination needs verification"
    return "on_atomx_only"


class Transfers:
    def __init__(self, bridge: BatchBridge, storage: Storage) -> None:
        self.bridge, self.repo, self.store = bridge, bridge.repository, storage
        self.settings, self.app = bridge.settings, bridge.app
        self.connections = atomx_connections.Connections(self.app, self.settings, self.repo)

    def config(self, project: str) -> TransferProject:
        if not self.settings.transfers_enabled:
            raise ValueError("AtoMx transfers are not enabled yet.")
        self.connections.key("credentials")
        if not self.settings.transfer_host_key or "REPLACE" in self.settings.transfer_host_key:
            raise ValueError(
                "AtoMx server identity is not configured. Ask the operator to verify its host key."
            )
        job_spec(self.app, self.settings, "0" * 32, "inventory")
        doc = Registry(self.store).load()
        if project not in doc.projects:
            raise ValueError("Choose a project for this transfer.")
        from urllib.parse import urlsplit

        return TransferProject(bucket=urlsplit(doc.projects[project].data_uri).netloc)

    def authorize(self, project: str, email: str, pending: dict[str, Any] | None = None) -> None:
        from urllib.parse import urlsplit

        from .write_access import scope, validate_scope

        doc = Registry(self.store).load()
        if not doc.can_use(project, email):
            raise ValueError("Project membership is required.")
        self.config(project)
        if pending:
            config = TransferProject.model_validate(pending["config"])
            entry = doc.projects[project]
            if (
                pending.get("data_uri", entry.data_uri) != entry.data_uri
                or pending.get("access_revision", entry.access_revision) != entry.access_revision
            ):
                raise ValueError(
                    "Project access or storage changed; request a new transfer preview."
                )
            if config.bucket != urlsplit(entry.data_uri).netloc:
                raise ValueError("The import bucket no longer matches the project.")
            for prefix in (config.raw_prefix, config.additional_prefix, config.status_prefix):
                uri = f"gs://{config.bucket}/{prefix}"
                validate_scope(uri, self.settings)
                if not doc.owns(project, email) and not uri.startswith(scope(entry.data_uri)):
                    raise ValueError(
                        "An owner must approve imports outside this project's linked prefix."
                    )
            if (
                pending.get("surface") != "email"
                and not pending["channel"].startswith("D")
                and f"{pending['team']}:{pending['channel']}" not in entry.published_channels
            ):
                raise ValueError("This channel is no longer authorized for the project.")

    @asynccontextmanager
    async def locked(self, project: str) -> AsyncIterator[None]:
        # Queued transfers, ticks and clicks in one project serialize here. Contention is
        # transient: wait briefly, then raise Busy so routed requests retry instead of failing.
        async with approvals.lease(
            self.bridge, f"transfer-lock:{project}", seconds=240, wait=LOCK_WAIT_SECONDS,
            busy="Another transfer step in this project is finishing; retrying shortly.",
            busy_error=approvals.Busy,
        ):
            yield

    async def save(self, p: dict[str, Any]) -> None:
        await self.repo.set_connector_state(f"transfer-pending:{p['id']}", p)

    async def login(self, owner: str) -> dict[str, Any]:
        status = await self.connections.status(owner)
        if not status.get("revision"):
            return {}
        return {
            **status,
            "version": status["revision"],
            "status": "valid" if status.get("status") == "saved" else status.get("status"),
            "saved_by": owner,
            "saved_at": status.get("updated_at"),
            "username": "your personal account",
        }

    async def connection_link(
        self, owner: str, record: dict[str, Any], event_id: str, pending: str = ""
    ) -> str:
        if not self.settings.transfers_enabled:
            return "Secure AtoMx connections are not available in this release."
        url = await self.connections.issue(owner, "connection", event_id, pending)
        await atomx_delivery.deliver(
            self.bridge,
            owner,
            record,
            event_id,
            "Manage your private AtoMx connection (expires in 15 minutes): " + url,
            "connection:" + url.rsplit("#", 1)[-1].split(".")[0],
            private_link=True,
            item="AtoMx connection link",
        )
        record["reply_handoff"] = "transfer"
        return (
            "I sent a private link to manage your personal AtoMx connection. "
            "Please use that form; do not send credentials in chat or email."
        )

    async def pending(self, pid: str) -> dict[str, Any]:
        p = await self.repo.get_connector_state(f"transfer-pending:{pid}")
        if not p:
            raise ValueError("Unknown transfer request.")
        return p

    async def schedule(self, p: dict[str, Any], delay: int = 0) -> None:
        from . import approval_reminders

        if p.get("state") == "preview" and p.get("surface") != "email":
            await approval_reminders.schedule(self.bridge, "transfer", p["id"], p["expires"])
        # Each state change advances the tick; old scheduled deliveries become harmless.
        await job_lifecycle.enqueue(
            self.app,
            f"transfer-{p['id']}-{p['tick']}",
            f"/api/v1/internal/slack-analysis/transfers/{p['id']}/{p['tick']}",
            delay,
        )

    async def transition(self, p: dict[str, Any], state: str, *, delay: int = 0) -> None:
        p.update(state=state, tick=p.get("tick", -1) + 1)
        await self.save(p)
        if state not in TERMINAL:
            await self.schedule(p, delay)

    async def notify(
        self, p: dict[str, Any], text: str, buttons: tuple[str, ...] = (),
        *, progress: bool | None = None,
    ) -> None:
        from . import surface

        if p.get("undeliverable"):
            # Slack permanently refused the card; keep only the redacted notice.
            p["notice"] = [text, list(buttons)]
            await self.save(p)
            return
        if progress is None:
            progress = p["state"] not in TERMINAL and not {"login", "confirm"}.intersection(buttons)
        p["delivery"] = [text, list(buttons)]
        p["delivery_progress"] = progress
        await self.save(p)
        record = await self.repo.get_connector_state(f"claude-event:{p['id']}")
        if not record:
            raise ValueError("The requesting conversation is unavailable.")
        if not surface.is_email(record):
            # The card lives in the request's thread, so a project channel follows along.
            # Only the requester's clicks act on it (transfer_interactions).
            shared = surface.shared_slack(record)
            url = ""
            if "login" in buttons:
                url = await self.connections.issue(
                    p["requested_by"], "connection",
                    f"{p['id']}:{p['attempt']}:{p.get('login_version', '')}", p["id"],
                )
                if shared:
                    # A sign-in link is a bearer credential: only the requester's DM gets it.
                    await atomx_delivery.deliver(
                        self.bridge, p["requested_by"], record, p["id"],
                        "Connect your AtoMx account to continue your transfer "
                        "(expires in 15 minutes): " + url,
                        "connection:" + url.rsplit("#", 1)[-1].split(".")[0],
                        private_link=True, item="AtoMx sign-in link",
                    )
                    url = ""
            blocks = transfer_cards.blocks(
                p, text, buttons, login_url=url,
                requester=str(p.get("slack_user", "")) if shared else "",
            )
            content = hashlib.sha256(
                json.dumps([text, blocks], sort_keys=True).encode()
            ).hexdigest()
            await atomx_delivery.deliver(
                self.bridge, p["requested_by"], record, p["id"], text,
                "card:" + content, blocks=blocks, replace=True, in_conversation=True,
            )
        elif "login" in buttons or "confirm" in buttons:
            purpose = "connection" if "login" in buttons else "approval"
            url = await self.connections.issue(
                p["requested_by"],
                purpose,
                f"{p['id']}:{p['attempt']}:{p.get('login_version', '')}",
                p["id"],
            )
            await atomx_delivery.deliver(
                self.bridge,
                p["requested_by"],
                record,
                p["id"],
                text + "\n\nOpen your private form (expires in 15 minutes): " + url,
                purpose + ":" + url.rsplit("#", 1)[-1].split(".")[0],
                private_link=True,
                item="AtoMx sign-in link" if purpose == "connection" else "transfer approval link",
            )
        elif not (surface.is_email(record) and progress):
            await atomx_delivery.deliver(
                self.bridge,
                p["requested_by"],
                record,
                p["id"],
                text,
                f"status:{p['state']}:{hashlib.sha256(text.encode()).hexdigest()}",
            )
        # Store only redacted notice metadata; bearer links never enter pending/history records.
        p["notice"] = [text, list(buttons)]
        p.pop("delivery", None)
        p.pop("delivery_progress", None)
        await self.save(p)

    async def request(
        self,
        grant: Grant,
        record: dict[str, Any],
        event_id: str,
        request: TransferRequest | None,
    ) -> str:
        from . import surface

        if request is None:
            return await self.connection_link(grant.email, record, event_id)
        self.authorize(grant.project_id, grant.email)
        event = record["payload"]["event"]
        async with self.locked(grant.project_id):
            existing = await self.repo.get_connector_state(f"transfer-pending:{event_id}")
            if existing:
                if existing["state"] not in TERMINAL:
                    await self.schedule(existing)
                message = await self.repo.get_connector_state(atomx_delivery.message_key(event_id))
                if message and message.get("ts") == record.get("notice_ts"):
                    record["transfer_status_owned"] = True
                record["reply_handoff"] = "transfer"
                return "Your transfer request is recorded in this thread."
            login = await self.login(grant.email)
            config = await self.configuration(grant, record, request)
            p = {
                "id": event_id,
                "project": grant.project_id,
                "requested_by": grant.email,
                "slack_user": event["user"],
                "team": record["payload"]["team_id"],
                "channel": event["channel"],
                "thread": event.get("thread_ts") or event["ts"],
                "request": request.model_dump() if request else None,
                "created": time.time(),
                "attempt": 0,
                "expires": time.time() + 1800,
                "config": config.model_dump(),
                "surface": "email" if surface.is_email(record) else "slack",
                "data_uri": grant.project.data_uri,
                "access_revision": grant.project.access_revision,
            }
            self.authorize(grant.project_id, grant.email, p)
            index_key = "atomx-user-runs:" + atomx_connections.digest(grant.email)
            async with self.connections.locked(index_key):
                index = await self.repo.get_connector_state(index_key) or {"ids": []}
                index["ids"] = list(dict.fromkeys(index["ids"] + [event_id]))
                if len(index["ids"]) > 1000:
                    raise ValueError("Your transfer history needs operator maintenance.")
                await self.repo.set_connector_state(index_key, index)
            reused = request is not None and login.get("status") == "valid" and (
                await self.reuse_inventory(p, login)
            )
            if not reused:
                await self.transition(
                    p, "prepare" if request and login.get("status") == "valid" else "login"
                )
            if not surface.is_email(record):
                if not reused:
                    await self.notify(
                        p,
                        "Use the secure form to connect your personal AtoMx account."
                        if p["state"] == "login" else "Preparing your transfer details…",
                        ("login", "cancel") if p["state"] == "login" else ("cancel",),
                    )
                message = await self.repo.get_connector_state(atomx_delivery.message_key(event_id))
                if message and message.get("ts") == record.get("notice_ts"):
                    record["transfer_status_owned"] = True
        record["reply_handoff"] = "transfer"
        if reused:
            return "Your AtoMx transfer preview is ready to review."
        return (
            "Preparing your AtoMx transfer request."
            if request
            else "Opening the saved-login controls."
        )

    async def reuse_inventory(self, p: dict[str, Any], login: dict[str, Any]) -> bool:
        """Preview from this requester's recent inventory when it has exactly one match.

        Only selection is skipped: the card, confirmation, login version, destination
        markers and the pull's plan fingerprint all still apply, so stale data fails closed.
        """
        window = self.settings.transfer_inventory_reuse_seconds
        if window <= 0:
            return False
        index = await self.repo.get_connector_state(
            "atomx-user-runs:" + atomx_connections.digest(p["requested_by"])
        ) or {"ids": []}
        for pid in reversed(index["ids"][-20:]):
            old = await self.repo.get_connector_state(f"transfer-pending:{pid}")
            if (
                not old or pid == p["id"] or old.get("project") != p["project"]
                or old.get("requested_by") != p["requested_by"]
                or not old.get("inventory_run")
                or old.get("inventory_login_version") != login.get("version")
                or time.time() - float(old.get("inventory_at", 0)) > window
            ):
                continue
            result = await asyncio.to_thread(
                read, self.store, f"tasks/transfers/{old['inventory_run']}/inventory-result.json"
            )
            if not result or not isinstance(result.get("inventory"), dict):
                continue
            try:
                item = self.select(p, result["inventory"], str(old["request"]["sample"]))
            except ValueError:
                p.pop("candidates", None)
                p.pop("searched_exports", None)
                continue
            p.update({k: old[k] for k in (
                "inventory_run", "inventory_at", "inventory_login_version")})
            p["reused_inventory_from"] = pid
            await self.show(p, item)
            log.info("transfer_inventory_reused pending=%s from=%s", p["id"], pid)
            return True
        return False

    async def configuration(
        self, grant: Grant, record: dict[str, Any], request: TransferRequest,
        *, guide: str | None = None,
    ) -> TransferProject:
        """Read-only validation shared by proposal repair and actual dispatch."""
        if guide is None:
            snapshot = await project_memory.GitHubMemory(self.settings).read(grant.project_id)
            guide = (
                snapshot.files["PROJECT.md"].text
                if snapshot and "PROJECT.md" in snapshot.files
                else ""
            )
        return transfer_destinations.resolve(
            request, guide, str(record["payload"]["event"].get("text", "")),
            grant.doc, grant.project_id, grant.email,
        )

    async def confirm(self, pid: str, email: str, *, expected: str | None = None) -> None:
        p = await self.pending(pid)
        async with self.locked(p["project"]):
            p = await self.pending(pid)
            self.authorize(p["project"], email, p)
            if expected is not None and expected != transfer_cards.token(p):
                raise ValueError("The transfer details changed. Review the current approval card.")
            if p["requested_by"] != email or p["state"] != "preview":
                raise ValueError("Only the requester can confirm a pending preview, once.")
            if time.time() > p["expires"]:
                raise ValueError("This confirmation expired. Request a new preview.")
            login = await self.login(p["requested_by"])
            if login.get("status") != "valid" or login.get("version") != p["login_version"]:
                raise ValueError("The saved login changed. Request a new preview.")
            await self.available(p)
            p["confirmed_by"] = email
            await self.transition(p, "submitting")
            if expected is not None:
                await self.notify(p, "Transfer approved. Waiting for a worker.", ("cancel",))

    def destination_markers(self, p: dict[str, Any], sample: str) -> dict[str, Any]:
        store = GCSStorage(p["config"]["bucket"])
        return markers(
            store, sample, raw_prefix=p["config"]["raw_prefix"],
            additional_prefix=p["config"]["additional_prefix"],
            status_prefix=p["config"]["status_prefix"],
        )

    async def available(self, p: dict[str, Any]) -> dict[str, Any]:
        sample = p["request"]["as_sample"] or p["request"]["sample"]
        values = await asyncio.to_thread(self.destination_markers, p, sample)
        if "done" in values:
            raise ValueError(
                "This destination still has a done.txt marker in at least one sample folder. "
                "Verify it or move both completed sample folders before a new transfer."
            )
        if "in_progress" in values and age(values["in_progress"].get("heartbeat")) <= 3600:
            raise ValueError("This sample has a live transfer already.")
        return values

    async def reserve(self, p: dict[str, Any]) -> bool:
        key = f"transfer-slots:{p['project']}"
        slots = await self.repo.get_connector_state(key) or {"ids": []}
        if p["id"] in slots["ids"]:
            return True
        # Slots never expire on a timer: a live job cannot lose its slot to a second transfer.
        for other in slots["ids"]:
            pending = await self.pending(other)
            a = p["request"]["as_sample"] or p["request"]["sample"]
            b = pending["request"]["as_sample"] or pending["request"]["sample"]
            if a == b:
                raise ValueError("A transfer for this sample is already active.")
        if len(slots["ids"]) >= p["config"]["max_concurrent"]:
            return False
        slots["ids"].append(p["id"])
        await self.repo.set_connector_state(key, slots)
        return True

    async def release(self, p: dict[str, Any]) -> None:
        key = f"transfer-slots:{p['project']}"
        slots = await self.repo.get_connector_state(key) or {"ids": []}
        slots["ids"] = [i for i in slots["ids"] if i != p["id"]]
        await self.repo.set_connector_state(key, slots)

    def job_name(self, run_id: str) -> str:
        return (
            f"projects/{self.app.gcp_project}/locations/{self.app.gcp_region}/jobs/atomx-{run_id}"
        )

    async def submit(self, p: dict[str, Any], kind: str) -> None:
        if kind == "pull" and p.get("confirmed_by") != p["requested_by"]:
            raise ValueError("A transfer requires the requester's confirmation.")
        run = hashlib.sha256(f"{p['id']}:{p['attempt']}:{kind}".encode()).hexdigest()[:32]
        if p.get("job_run") == run:
            try:
                await asyncio.to_thread(
                    batch_v1.BatchServiceClient().get_job, name=self.job_name(run)
                )
            except NotFound:
                pass
            else:
                await self.transition(
                    p, "inventory" if kind == "inventory" else "running", delay=300
                )
                return
        if kind == "pull":
            await self.available(p)
        login = await self.login(p["requested_by"])
        if login.get("status") != "valid":
            await self.release(p)
            await self.transition(p, "login")
            return
        version = p.get("login_version") if kind == "pull" else login["version"]
        if version != login["version"]:
            raise ValueError("Saved login changed after confirmation; request a new preview.")
        request = {
            **p["request"],
            "run_id": run,
            "project": p["project"],
            "destinations": p["config"],
            "bucket": p["config"]["bucket"],
            "requested_by": p["requested_by"],
            "login_saved_by": login["saved_by"],
            "connection_revision": version,
            "control_url": self.app.control_plane_url,
        }
        if kind == "pull":
            # The previewed AtoMx folder may be spelled differently from the bucket name.
            request["sample"] = p["preview"]["sample"]
            request["as_sample"] = p["request"]["as_sample"] or p["request"]["sample"]
            request["export_root"] = p["preview"]["export_root"]
            request["run_folder"] = p["preview"].get("run_folder", "")
            request["plan_fingerprint"] = p["preview"]["plan_fingerprint"]
        if p.get("job_run") != run:
            p.update(
                job_started=time.time(),
                last_check_in=None,
                max_run_seconds=self.settings.max_run_seconds if kind == "pull" else 3600,
            )
        p.update(
            job_run=run,
            job_kind=kind,
            login_version=version,
            job_terminal=False,
            login_saved_by=login["saved_by"],
        )
        grant_token = self.connections.mac("worker-grant", f"{run}:{p['requested_by']}:{version}")
        await self.repo.set_connector_state(
            "atomx-run:" + run,
            {
                "pending": p["id"],
                "owner": p["requested_by"],
                "revision": version,
                "kind": kind,
                "token_hash": atomx_connections.digest(grant_token),
                "expires": p["job_started"] + p["max_run_seconds"] + 3600,
            },
        )
        await self.save(p)  # Same job name and immutable request survive uncertain submissions.
        key = f"tasks/transfers/{run}/{kind}-request.json"
        previous = await asyncio.to_thread(read, self.store, key)
        if previous is not None and previous != request:
            raise ValueError("Transfer request changed after submission.")
        if previous is None:
            await asyncio.to_thread(self.store.put_if, key, json.dumps(request).encode(), None)
        with suppress(AlreadyExists):
            await asyncio.to_thread(
                batch_v1.BatchServiceClient().create_job,
                parent=self.job_name(run).rsplit("/jobs/", 1)[0],
                job_id="atomx-" + run,
                job=job_spec(
                    self.app,
                    self.settings.model_copy(
                        update={
                            "max_run_seconds": p.get("max_run_seconds", 86400),
                        }
                    ),
                    run,
                    kind,
                    grant_token=grant_token,
                    source_bytes=int(p.get("preview", {}).get("total_bytes", 0)),
                ),
            )
        await self.transition(p, "inventory" if kind == "inventory" else "running", delay=300)
        await self.notify(
            p, "Checking AtoMx…" if kind == "inventory" else "AtoMx transfer started.", ("cancel",)
        )

    def select(
        self, p: dict[str, Any], inventory: dict[str, Any], searched_for: str
    ) -> dict[str, Any]:
        """Pick the one planned entry, or save the candidates for the model and explain."""
        wanted = p["request"]
        matched = matches(inventory, wanted, searched_for)
        entries = [x for x in matched if x.get("plan_fingerprint")]
        if len(entries) == 1:
            return entries[0]
        # transfer_status shows these, so the next reply can name an exact candidate.
        p["candidates"] = [candidate(x) for x in (entries or matched)[:10]]
        if not entries:
            searched = inventory.get("searched") or {}
            p["searched_exports"] = [
                {"export_root": clip(e.get("export_root", ""), 300),
                 "samples": [clip(x, 120) for x in e.get("samples", [])[:8]]}
                for e in (searched.get("exports") or [])[:15]
            ]
            raise ValueError(missing_sample(wanted["sample"], inventory, matched))
        options = "\n".join(
            f"• `{clip(x['export_root'])}` / `{clip(x['sample'])}` "
            f"(run `{clip(x.get('run_folder', ''))}`, {int(x.get('n_files', 0)):,} files)"
            for x in entries[:10]
        )
        raise ValueError(
            f"{wanted['sample']} matches several AtoMx folders:\n{options}\n"
            "Tell me which one to use."
        )

    async def preview(self, p: dict[str, Any], inventory: dict[str, Any]) -> None:
        # A later proposal from this requester can reuse this inventory instead of waiting
        # for another job; confirmation and the pull's plan fingerprint still apply.
        p.update(inventory_run=p.get("job_run"), inventory_at=time.time(),
                 inventory_login_version=p.get("login_version"))
        await self.show(p, self.select(p, inventory, p["request"]["sample"]))

    async def show(self, p: dict[str, Any], item: dict[str, Any]) -> None:
        target = p["request"]["as_sample"] or p["request"]["sample"]
        TransferRequest(
            sample=item["sample"], export_root=item["export_root"], as_sample=target,
            run_folder=item.get("run_folder", ""),
        )
        p.pop("candidates", None)
        p.pop("searched_exports", None)
        marker_values = await self.available(p)
        login = await self.login(p["requested_by"])
        p.update(
            preview=item, expires=time.time() + self.settings.transfer_preview_seconds,
            login_version=login["version"],
        )
        await self.transition(p, "preview", delay=300)
        others = len([r for r in item.get("runs", []) if r != item["run_folder"]])
        text = (
            f"Transfer AtoMx folder *{escape(item['sample'])}* as *{escape(target)}* from "
            f"`{escape(item['export_root'])}` / `{escape(item['run_folder'])}`?\n"
            + (f"This slide has {others} other run folder{'s' * (others != 1)}; "
               "ask me if you want a different run.\n" if others else "")
            + f"{int(item['n_files']):,} files · {int(item['total_bytes']):,} bytes\n"
            f"Raw: gs://{p['config']['bucket']}/{p['config']['raw_prefix']}{target}/\n"
            "Additional: "
            f"gs://{p['config']['bucket']}/{p['config']['additional_prefix']}{target}/\n"
            f"Existing marker status: {marker_state(marker_values)}.\n"
            f"Using `{escape(login['username'])}`, saved by {escape(login['saved_by'])} "
            f"on {escape(str(login['saved_at']))}. "
            "Review the details and approve the transfer before this preview expires."
        )
        p["preview_text"] = text
        await self.save(p)
        await self.notify(p, text, ("confirm", "cancel"))

    async def process(self, pid: str, tick: int) -> str:
        p = await self.pending(pid)
        async with self.locked(p["project"]):
            p = await self.pending(pid)
            if p.get("delivery"):
                try:
                    await self.notify(
                        p, p["delivery"][0], tuple(p["delivery"][1]),
                        progress=p.get("delivery_progress"),
                    )
                except ValueError:
                    # A permanent refusal never succeeds on retry, and nobody can approve,
                    # follow or cancel the transfer privately. Stop it instead of looping.
                    await self.undeliverable(p)
                    return str(p["state"])
            if p["state"] in TERMINAL:
                return str(p["state"])
            if tick != p["tick"]:
                await self.schedule(p, 300)
                return str(p["state"])
            try:
                await self.advance(p)
            except ValueError as exc:
                if p.get("job_run") and p["state"] in ACTIVE and not p.get("job_terminal"):
                    # Keep the slot until Batch confirms termination.
                    await self.cancel_locked(p)
                else:
                    await self.release(p)
                    await self.transition(p, "failed")
                await self.notify(p, escape(str(exc))[:2500], progress=False)
            except Exception:
                await self.report_failure(p, "atomx_control_failed", unit=str(tick))
                raise
            return str(p["state"])

    async def undeliverable(self, p: dict[str, Any]) -> None:
        p.pop("delivery", None)
        p.pop("delivery_progress", None)
        p["undeliverable"] = True
        if p["state"] in TERMINAL:
            await self.save(p)
        elif p.get("job_run") and p["state"] in ACTIVE and not p.get("job_terminal"):
            p["cancelled_by"] = "undeliverable transfer card"
            await self.cancel_locked(p)
        else:
            await self.release(p)
            await self.transition(p, "failed")

    async def advance(self, p: dict[str, Any]) -> None:
        if p["state"] in {"inventory", "running", "cancelling"}:
            await self.poll(p)
            return
        self.authorize(p["project"], p["requested_by"], p)
        current = await self.login(p["requested_by"])
        if p.get("login_version") and current.get("status") == "forgotten":
            await self.release(p)
            await self.transition(p, "cancelled")
            await self.notify(
                p, "Transfer cancelled because your personal connection was forgotten."
            )
            return
        # Waiting for capacity is not an unanswered approval. Preview/login expiry remains
        # enforced, and submit still checks access, the login version and destination markers.
        queued = p["state"] == "prepare" or (
            p["state"] == "submitting" and (
                p.get("confirmed_by") == p["requested_by"]
                or (p.get("job_run") and not p.get("job_terminal"))
            )
        )
        if time.time() > p["expires"] and not queued:
            await self.release(p)
            await self.transition(p, "expired")
            await self.notify(p, "Transfer request expired. No transfer was started.")
            return
        if p["state"] == "login":
            login = await self.login(p["requested_by"])
            if p["request"] and login.get("status") == "valid":
                await self.transition(p, "prepare")
                return
            if "login" not in p.get("notice", ["", []])[1]:
                await self.notify(
                    p,
                    "I need an AtoMx export login once. It's saved for future transfers. "
                    "Please use the private link; never paste a password in chat or email.",
                    ("login", "cancel"),
                )
            await self.transition(p, "login", delay=300)
        elif p["state"] == "prepare":
            if await self.reserve(p):
                await self.submit(p, "inventory")
            else:
                await self.notify(p, "Waiting for this project's active transfer job to finish.")
                await self.transition(p, "prepare", delay=300)
        elif p["state"] == "preview":
            current = await self.login(p["requested_by"])
            if current.get("version") != p["login_version"] or current.get("status") != "valid":
                p.update(attempt=p["attempt"] + 1, expires=time.time() + 1800)
                p.pop("job_run", None)
                p.pop("confirmed_by", None)
                await self.transition(p, "prepare" if current.get("status") == "valid" else "login")
            else:
                # Adopt pending previews from older releases on their ordinary poll.
                # Delivery deduplicates the unchanged card without posting again.
                await self.notify(
                    p,
                    str(p.get("preview_text") or "Review the transfer details before approving."),
                    ("confirm", "cancel"),
                )
                await self.transition(p, "preview", delay=300)
        elif p["state"] == "submitting":
            if await self.reserve(p):
                await self.submit(p, "pull")
            else:
                await self.notify(p, "Confirmed. Waiting for a transfer slot.")
                await self.transition(p, "submitting", delay=300)

    async def poll(self, p: dict[str, Any]) -> None:
        client = batch_v1.BatchServiceClient()
        try:
            job = await asyncio.to_thread(client.get_job, name=self.job_name(p["job_run"]))
            state = job.status.state.name
        except NotFound:
            state = "MISSING"
        if state not in {"SUCCEEDED", "FAILED", "MISSING"}:
            deadline = p.get("max_run_seconds", 86400 if p["job_kind"] == "pull" else 3600) + 3600
            if time.time() - p["job_started"] > deadline:
                p["cancelled_by"] = "runtime deadline"
                await self.cancel_locked(p)
                return
            try:
                self.authorize(p["project"], p["requested_by"], p)
                current_login = await self.login(p["requested_by"])
                if (
                    current_login.get("version") != p.get("login_version")
                    or current_login.get("status") != "valid"
                ):
                    raise ValueError("Personal connection changed")
            except ValueError:
                await self.cancel_locked(p)
                return
            if p["state"] == "cancelling":
                await self.cancel_locked(p)
                return
            now = time.time()
            elapsed = now - p["job_started"]
            due = check_in_due(
                p["job_started"],
                p.get("last_check_in"),
                now,
                self.settings.long_run_threshold_seconds,
                self.settings.long_run_update_seconds,
            )
            # Refresh the existing transfer card on every five-minute poll.
            # Analysis-worker check-in intervals can be hours and hide an entire copy leg.
            if p["job_kind"] == "pull" or elapsed < self.settings.long_run_threshold_seconds or due:
                progress = await asyncio.to_thread(
                    read,
                    self.store,
                    f"tasks/transfers/{p['job_run']}/{p['job_kind']}-progress.json",
                )
                text = f"AtoMx job: {state.lower()}."
                p.pop("transfer_phase", None)
                if progress and progress.get("run_id") == p["job_run"]:
                    phase = progress.get("phase")
                    if isinstance(phase, str) and phase in transfer_cards.PHASES:
                        p["transfer_phase"] = phase
                    text += " " + transfer_cards.progress_text(progress)
                    freshness = age(progress.get("heartbeat"))
                    if freshness != float("inf"):
                        text += f" Last transfer heartbeat {elapsed_label(freshness)} ago."
                    if freshness > 300:
                        text += " Progress telemetry is stale; forward progress is not confirmed."
                else:
                    text += " No transfer progress has been reported yet."
                if due:
                    text += f" Job elapsed: {elapsed_label(elapsed)}."
                await self.notify(p, text, ("cancel",))
                if due:
                    p["last_check_in"] = now
            await self.transition(p, p["state"], delay=300)
            return
        result = await asyncio.to_thread(
            read, self.store, f"tasks/transfers/{p['job_run']}/{p['job_kind']}-result.json"
        ) or {"status": "failed"}
        await self.release(p)
        p["job_terminal"] = True
        try:
            self.authorize(p["project"], p["requested_by"], p)
        except ValueError:
            await self.transition(p, "failed")
            await self.notify(
                p,
                "Project access or transfer configuration changed. "
                "Current project members can check the transfer markers.",
            )
            return
        login = await self.login(p["requested_by"])
        if login.get("version") == p.get("login_version"):
            await self.connections.result(p["requested_by"], p["login_version"], result["status"])
        completed_marker = result.get("marker", {})
        if (
            p["state"] == "cancelling"
            and result["status"] == "done"
            and p["job_kind"] == "pull"
            and completed_marker.get("run_id") == p["job_run"]
        ):
            await self.share_completion(p, completed_marker)
            await self.transition(p, "done")
            await self.notify(
                p, "The transfer finished and verified before cancellation took effect."
            )
        elif p["state"] == "cancelling":
            await self.write_failure(p, "cancelled by " + p.get("cancelled_by", p["requested_by"]))
            await self.transition(p, "cancelled")
            await self.notify(p, "Transfer cancelled. Existing objects were kept.")
        elif result["status"] == "auth_failed":
            await self.write_failure(p, "auth_failed")
            p.update(expires=time.time() + 1800, confirmed_by=None, attempt=p["attempt"] + 1)
            p.pop("job_run", None)
            await self.transition(p, "login")
            await self.notify(
                p,
                "The saved AtoMx login no longer works. Its owner can replace it using "
                "the private link. You'll review and confirm the transfer again.",
                ("login", "cancel"),
            )
        elif state == "SUCCEEDED" and result["status"] == "done":
            if p["job_kind"] == "inventory":
                await self.preview(p, result["inventory"])
            else:
                marker = result["marker"]
                if marker.get("run_id") != p["job_run"]:
                    raise ValueError("Transfer result does not match this job.")
                await self.share_completion(p, marker)
                await self.transition(p, "done")
                await self.notify(
                    p,
                    f"{escape(marker['sample'])} transfer verified: "
                    f"{int(marker['n_files']):,} files, {int(marker['total_bytes']):,} bytes.",
                )
        else:
            await self.write_failure(p, "job_failed")
            await self.transition(p, "failed")
            await self.notify(p, failure_notice(result))

    async def share_completion(self, p: dict[str, Any], marker: dict[str, Any]) -> None:
        from . import backchannel
        from .batch import digest

        if not self.bridge.settings.backchannel:
            return
        if not {"sample", "n_files", "total_bytes"} <= marker.keys():
            return  # Legacy receipts do not establish these details.
        try:
            call = backchannel.Call(
                action="publish", topic="sample-transfers",
                text=json.dumps({"sample": marker["sample"], "status": "transfer_verified",
                                 "files": int(marker["n_files"]),
                                 "bytes": int(marker["total_bytes"])}),
            )
        except ValueError:
            return  # Never share malformed or credential-like metadata.
        await asyncio.to_thread(
            backchannel.publish, self.store, p["project"],
            digest(f"{p['team']}:{p['channel']}:{p['thread']}"),
            p["id"], int(p.get("attempt", 0)), call, source="transfer",
        )

    async def report_failure(
        self, p: dict[str, Any], cause: observability.Cause, *, unit: str = ""
    ) -> None:
        # Only already-verified identity metadata enters the incident record.
        await observability.report(
            self.bridge,
            cause,
            p["id"],
            {
                "project_id": p["project"],
                "principal": p["requested_by"],
                "surface": p.get("surface", ""),
                "payload": {"event": {"channel": p.get("channel", ""), "ts": p.get("thread", "")}},
            },
            unit=unit or p.get("job_run", str(p.get("attempt", 0))),
        )

    async def write_failure(self, p: dict[str, Any], error: str) -> None:
        if error in {"auth_failed", "job_failed"}:
            await self.report_failure(
                p,
                "atomx_auth_failed"
                if error == "auth_failed"
                else (
                    "atomx_inventory_failed"
                    if p.get("job_kind") == "inventory"
                    else "atomx_pull_failed"
                ),
            )
        if p.get("job_kind") != "pull":
            return
        # Controller audit remains available even when revoked writer access prevents a
        # worker from updating destination markers. Never mint credentials after revocation.
        await self.repo.set_connector_state(
            f"atomx-failure:{p['job_run']}",
            {
                "run_id": p["job_run"],
                "owner": p["requested_by"],
                "error": error,
                "finished": stamp(),
                "destinations": p["config"],
            },
        )

    async def cancel_locked(self, p: dict[str, Any]) -> None:
        if p.get("job_run") and p["state"] in ACTIVE:
            with suppress(NotFound):
                await asyncio.to_thread(
                    batch_v1.BatchServiceClient().delete_job, name=self.job_name(p["job_run"])
                )
            await self.transition(p, "cancelling", delay=300)
        else:
            await self.release(p)
            await self.transition(p, "cancelled")
        await self.notify(
            p, "Cancellation requested." if p["state"] == "cancelling" else "Cancelled."
        )

    async def cancel(self, pid: str, email: str, *, expected: str | None = None) -> None:
        p = await self.pending(pid)
        async with self.locked(p["project"]):
            p = await self.pending(pid)
            self.authorize(p["project"], email, p)
            if expected is not None and expected != transfer_cards.token(p):
                raise ValueError("The transfer details changed. Use the current transfer message.")
            if email != p["requested_by"] and not Registry(self.store).load().owns(
                p["project"], email
            ):
                raise ValueError("Only the requester or project owner can cancel a transfer.")
            if p["state"] in TERMINAL:
                raise ValueError("This transfer request is already finished.")
            p["cancelled_by"] = email
            await self.cancel_locked(p)

    async def context(
        self, project: str, owner: str = "", *, include_requests: bool = False,
    ) -> dict[str, Any]:
        capability = transfer_capability()
        try:
            self.config(project)
        except ValueError as exc:
            return {**capability, "available": False, "reason": str(exc)}
        rows: list[dict[str, Any]] = []
        if owner:
            self.authorize(project, owner)
            index = await self.repo.get_connector_state(
                "atomx-user-runs:" + atomx_connections.digest(owner)
            ) or {"ids": []}
            for pid in reversed(index["ids"][-100:]):
                pending = await self.pending(pid)
                if pending["project"] == project and pending["requested_by"] == owner:
                    row: dict[str, Any] = {
                        "sample": pending["request"]["as_sample"]
                        or pending["request"]["sample"],
                        "status": pending["state"],
                        "status_basis": "request_history; not current destination contents",
                        "pending_id": pid,
                    }
                    # Private, requester/project-scoped context survives a new conversation.
                    # Only expose bounded request fields, never credentials or bearer links.
                    if include_requests and len(rows) < 5:
                        config = pending["config"]
                        row["request"] = TransferRequest.model_validate({
                            **pending["request"],
                            "destination": f"gs://{config['bucket']}/{config['raw_prefix']}",
                            "additional_destination": (
                                f"gs://{config['bucket']}/{config['additional_prefix']}"
                            ),
                        }).model_dump()
                    rows.append(row)
        return {
            **capability,
            **({"guide": BROWSE_GUIDE} if self.settings.transfer_browse else {}),
            "available": True,
            "reason": (
                "Uses your personal connection and destinations proposed from project context. "
                "The requester approves the source and destinations on the card before copying."
            ),
            "connection": await self.connections.status(owner) if owner else {},
            "samples": rows,
            "inventory": None,
        }

    async def command(
        self, cmd: Command, grant: Grant, record: dict[str, Any], event_id: str
    ) -> str:

        if spec(cmd.name).connection and cmd.name != "atomx login status":
            return await self.connection_link(grant.email, record, event_id)
        if cmd.name == "atomx login status":
            value = await self.connections.status(grant.email)
            state = value.get("status") or "not connected"
            return (
                f"Your personal AtoMx connection: {state}. Ask to connect, replace "
                f"or forget it using a private form."
            )
        self.authorize(grant.project_id, grant.email)
        if cmd.name == "transfer":
            return await self.request(
                grant,
                record,
                event_id,
                TransferRequest(
                    sample=cmd.args[0],
                    export_root=cmd.args[1],
                    as_sample=cmd.args[2],
                ),
            )
        if cmd.name == "cancel transfer":
            slots = await self.repo.get_connector_state(f"transfer-slots:{grant.project_id}") or {
                "ids": []
            }
            personal = await self.repo.get_connector_state(
                "atomx-user-runs:" + atomx_connections.digest(grant.email)
            ) or {"ids": []}
            for pid in reversed(list(dict.fromkeys(slots["ids"] + personal["ids"]))):
                p = await self.pending(pid)
                if (
                    p["project"] == grant.project_id
                    and p["state"] not in TERMINAL
                    and cmd.args[0] == (p["request"]["as_sample"] or p["request"]["sample"])
                ):
                    await self.cancel(pid, grant.email)
                    return "Transfer cancellation requested."
            return "No running transfer found. Use Cancel on the sample's preview if still pending."
        context = await self.context(grant.project_id, grant.email)
        if not context["available"]:
            return str(context["reason"])
        rows = [f"• {escape(r['sample'])}: {r['status']}" for r in context.get("samples", [])]
        inv = context.get("inventory")
        if inv:
            known = {r["sample"] for r in context.get("samples", [])}
            rows.extend(
                f"• {escape(r['sample'])}: in last AtoMx inventory"
                for r in inv["samples"]
                if r["sample"] not in known
            )
            rows.append(
                f"Inventory age: {int(inv['age_seconds']) // 60} min; at most 100 samples shown."
            )
        return "\n".join(rows)[:2900] or "No transfer markers or published AtoMx inventory yet."


def redact_passwords(text: str) -> tuple[str, bool]:
    """Remove each password assignment through the end of its line, retaining context."""
    pattern = re.compile(r"(?i)\b(password|passwd|pwd)[^\S\r\n]*[:=][^\r\n]*")
    redacted, count = pattern.subn(
        lambda match: f"{match[1].lower()}: [removed]",
        text,
    )
    return redacted, bool(count)


async def scrub_password_paste(bridge: BatchBridge, payload: dict[str, Any]) -> dict[str, Any]:
    """Scrub message copies before receipts, request files, or model context."""
    event = dict(payload["event"])
    event["text"], removed = redact_passwords(event.get("text", ""))
    email = dict(payload.get("_email", {}))
    for field in ("original_text", "trailing_text", "quoted_text"):
        if field in email:
            email[field], found = redact_passwords(email[field])
            removed |= found
    if not removed:
        return payload
    event["atomx_password_removed"] = True
    # Slack rich-text blocks can duplicate or split a password across text nodes.
    # All downstream message consumers use the scrubbed canonical text instead.
    event.pop("blocks", None)
    return {**payload, "event": event, **({"_email": email} if email else {})}
