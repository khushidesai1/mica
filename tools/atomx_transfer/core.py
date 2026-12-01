"""Verified, create-only streaming transfers with a generation-checked marker lease."""

from __future__ import annotations

import base64
import hashlib
import json
import posixpath
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, BinaryIO, Protocol

import google_crc32c

from .errors import TransferFailure, reason

MARKER = "done.txt"
SCOPES = ("raw", "additional_files")
# AtoMx appends the export time to the export name: TMA37_05_11_2026_22_59_07_541.
EXPORT_STAMP = re.compile(r"_\d{1,2}_\d{1,2}_\d{4}_\d{1,2}_\d{1,2}_\d{1,2}(?:_\d{1,3})?$")
RUN_FOLDER = re.compile(r"\d{8}_\d{6}_S\d+")
SEARCH_DEPTH = 3  # Folder levels below the search start that may hold an export.
SEARCH_LISTINGS = 400  # SFTP directory listings one inventory may spend searching.
SHOWN_EXPORTS, SHOWN_SAMPLES = 30, 20


def now() -> str:
    return datetime.now(UTC).isoformat()


def age(stamp: str) -> float:
    return time.time() - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def sample_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("Invalid sample name")
    return value


def remote_name(value: str) -> str:
    """AtoMx slide folders are typed by people: allow any single path segment."""
    if (
        not value
        or len(value) > 255
        or value in {".", ".."}
        or "/" in value
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ValueError("Invalid remote folder name")
    return value


def sample_key(value: str) -> str:
    """Spelling-insensitive identity: case, separators and leading zeros are ignored."""
    key = re.sub(r"[^a-z0-9]", "", value.lower())
    return re.sub(r"\d+", lambda m: str(int(m[0])), key)


def same_sample(remote: str, wanted: str) -> bool:
    a, b = sample_key(remote), sample_key(wanted)
    if not a or not b:
        return False
    # A bare number on either side ("21") also names the lettered sample ("TMA21").
    return (
        a == b
        or (a.isdigit() and re.sub(r"^[a-z]+", "", b) == a)
        or (b.isdigit() and re.sub(r"^[a-z]+", "", a) == b)
    )


def export_label(root: str) -> str:
    return EXPORT_STAMP.sub("", PurePosixPath(root).name)


def export_path(value: str) -> str:
    if not value.startswith("/") or any(p in {".", "..", ""} for p in value[1:].split("/")):
        raise ValueError("Use an absolute export folder without traversal or trailing slash")
    if any(ord(c) < 32 for c in value):
        raise ValueError("Invalid export folder")
    return value


@dataclass(frozen=True)
class Object:
    name: str
    size: int
    crc32c: str


@dataclass(frozen=True)
class File:
    source: str
    name: str
    size: int


class Remote(Protocol):
    def dirs(self, path: str) -> list[str]: ...
    def files(self, path: str) -> Iterator[tuple[str, int]]: ...
    def size(self, path: str) -> int: ...
    def open(self, path: str) -> BinaryIO: ...


class Bucket(Protocol):
    def read(self, name: str) -> tuple[dict[str, Any], str] | None: ...
    def write(self, name: str, body: dict[str, Any], generation: str | None) -> str: ...
    def delete(self, name: str, generation: str) -> None: ...
    def stat(self, name: str) -> Object | None: ...
    def list(self, prefix: str) -> list[Object]: ...
    def folders(self, prefix: str) -> list[str]: ...
    def copy(self, name: str, chunks: Iterator[bytes]) -> None: ...


class Busy(ValueError):
    pass


def marker_path(sample: str, scope: str) -> str:
    sample_name(sample)
    if scope not in SCOPES:
        raise ValueError("Invalid marker scope")
    return f"raw_outputs/{scope}/{sample}/{MARKER}"


def completion_scopes(bucket: Bucket, sample: str) -> list[str]:
    """Destination markers determine completion; JSON records retain transfer history."""
    return [scope for scope in SCOPES if bucket.stat(marker_path(sample, scope)) is not None]


def destination_objects(bucket: Bucket, sample: str) -> list[Object]:
    return [
        obj
        for scope in SCOPES
        for obj in bucket.list(f"raw_outputs/{scope}/{sample_name(sample)}/")
        if PurePosixPath(obj.name).name != MARKER
    ]


def scope_counts(objects: list[Object], sample: str, scopes: list[str]) -> dict[str, Any]:
    counts = {}
    for scope in scopes:
        files = [obj for obj in objects if obj.name.startswith(f"raw_outputs/{scope}/{sample}/")]
        counts[scope] = {"n_files": len(files), "total_bytes": sum(obj.size for obj in files)}
    return counts


def recorded_counts(body: dict[str, Any]) -> dict[str, Any]:
    if body.get("provenance") == "backfill":
        return dict(body["scope_counts"])
    if body.get("provenance", "transfer") != "transfer":
        raise ValueError("Unknown marker provenance")
    return scope_counts([Object(**obj) for obj in body["manifest"]], body["sample"], list(SCOPES))


def record_matches(bucket: Bucket, body: dict[str, Any]) -> bool:
    objects = destination_objects(bucket, body["sample"])
    if body.get("provenance") == "backfill":
        # A listing-only record can establish counts, never source checksums.
        counts = recorded_counts(body)
        return scope_counts(objects, body["sample"], list(SCOPES)) == {
            scope: counts.get(scope, {"n_files": 0, "total_bytes": 0}) for scope in SCOPES
        }
    return sorted(objects, key=lambda obj: obj.name) == sorted(
        [Object(**obj) for obj in body["manifest"]], key=lambda obj: obj.name
    )


def render_marker(body: dict[str, Any], scope: str, counts: dict[str, Any]) -> str:
    backfilled = body.get("provenance") == "backfill"
    fields = {
        "sample": body["sample"],
        "remote_sample": body["remote_sample"],
        "scope": scope,
        "status": "done",
        "verified": "listing-only (backfilled)" if backfilled else "crc32c",
        "export_root": body["export_root"],
        "run_folder": body["run_folder"],
        "scope_files": counts[scope]["n_files"],
        "scope_bytes": counts[scope]["total_bytes"],
        "sample_files": body["n_files"],
        "sample_bytes": body["total_bytes"],
        "finished": body["finished"],
        "tool_version": body["tool_version"],
        "run_id": body["run_id"],
        "requested_by": body["requested_by"],
        "record": f"transfer_status/{body['sample']}.done.json",
    }
    destinations = body.get("destinations")
    if destinations:
        fields["record"] = (
            f"gs://{destinations['bucket']}/{destinations['status_prefix']}{body['sample']}.done.json"
        )
    prose = "Both sample scopes were compared with the source by size and crc32c at completion."
    if backfilled:
        fields.update(source_checked="no", backfilled_at=body["backfilled_at"])
        fields.update({scope: "absent" for scope in SCOPES if scope not in counts})
        prose = (
            "Contents were never compared against the AtoMx source. Counts come from the "
            "bucket listing at backfill time; this record is not a source verification."
        )
    # Keep metadata on one line even when supplied through an admin configuration.
    lines = [
        f"{key}: {str(value).replace(chr(10), ' ').replace(chr(13), ' ')}"
        for key, value in fields.items()
    ]
    return "# AtoMx transfer marker v1\n" + "\n".join(lines) + "\n\n" + prose + "\n"


def write_markers(bucket: Bucket, body: dict[str, Any], counts: dict[str, Any]) -> None:
    for scope in counts:
        path = marker_path(body["sample"], scope)
        data = render_marker(body, scope, counts).encode()
        existing = bucket.stat(path)
        if existing is None:
            bucket.copy(path, iter([data]))
        elif existing != Object(
            path, len(data), base64.b64encode(google_crc32c.Checksum(data).digest()).decode()
        ):
            raise Busy("Destination done.txt differs from completion record")


def backfill(bucket: Bucket, request: dict[str, Any]) -> dict[str, Any]:
    """Snapshot legacy destinations or repair text from an immutable completion record."""
    dry_run = request.get("dry_run", True)
    discovered: dict[str, list[str]] = {}
    for scope in SCOPES:
        prefix = f"raw_outputs/{scope}/"
        for folder in bucket.folders(prefix):
            sample = sample_name(folder.removeprefix(prefix).removesuffix("/"))
            discovered.setdefault(sample, []).append(scope)
    selected = sample_name(request["sample"]) if request.get("sample") else None
    summary: dict[str, Any] = {"dry_run": dry_run, "marked": [], "repaired": [], "skipped": []}
    if selected and selected not in discovered:
        raise ValueError("Sample has no destination folders")
    for sample, scopes in sorted(discovered.items()):
        if selected and sample != selected:
            continue
        prefix = f"transfer_status/{sample}"
        done = bucket.read(prefix + ".done.json")
        prior = bucket.read(prefix + ".in_progress.json")
        failed = bucket.read(prefix + ".failed.json")
        if (prior and (not done or age(prior[0]["heartbeat"]) <= 3600)) or (failed and not done):
            summary["skipped"].append({"sample": sample, "reason": "unfinished_transfer"})
            continue
        if done:
            counts = recorded_counts(done[0])
            if all(bucket.stat(marker_path(sample, scope)) for scope in counts):
                summary["skipped"].append({"sample": sample, "reason": "complete"})
                continue
            if not record_matches(bucket, done[0]):
                summary["skipped"].append({"sample": sample, "reason": "destination_changed"})
                continue
        elif any(bucket.stat(marker_path(sample, scope)) for scope in scopes):
            summary["skipped"].append({"sample": sample, "reason": "text_without_record"})
            continue
        if dry_run:
            summary["repaired" if done else "marked"].append(sample)
            continue
        stamp = now()
        lease = {
            "version": 1,
            "destinations": request.get("destinations", {}),
            "sample": sample,
            "remote_sample": "unknown",
            "export_root": "unknown",
            "run_folder": "unknown",
            "started": stamp,
            "heartbeat": stamp,
            "finished": None,
            "tool_version": request["tool_version"],
            "requested_by": request["requested_by"],
            "login_saved_by": "none",
            "run_id": request["run_id"],
        }
        try:
            generation = bucket.write(
                prefix + ".in_progress.json", lease, prior[1] if prior else None
            )
        except Busy:
            summary["skipped"].append({"sample": sample, "reason": "concurrent_update"})
            continue
        try:
            # A preceding transfer/backfill may have completed after our first read.
            done = bucket.read(prefix + ".done.json")
            if not done and bucket.read(prefix + ".failed.json"):
                summary["skipped"].append({"sample": sample, "reason": "unfinished_transfer"})
                continue
            if done:
                if not record_matches(bucket, done[0]):
                    summary["skipped"].append({"sample": sample, "reason": "destination_changed"})
                    continue
                # Older immutable records may predate resolved destinations. Only the repaired
                # text uses this operator-supplied layout; the JSON record stays untouched.
                body = dict(done[0])
                if not body.get("destinations"):
                    body["destinations"] = request.get("destinations", {})
                counts = recorded_counts(body)
            else:
                counts = scope_counts(destination_objects(bucket, sample), sample, scopes)
                body = {
                    **lease,
                    "provenance": "backfill",
                    "source_checked": False,
                    "finished": now(),
                    "backfilled_at": now(),
                    "scope_counts": counts,
                    "n_files": sum(c["n_files"] for c in counts.values()),
                    "total_bytes": sum(c["total_bytes"] for c in counts.values()),
                }
            lease["heartbeat"] = now()
            generation = bucket.write(prefix + ".in_progress.json", lease, generation)
            if not done:
                bucket.write(prefix + ".done.json", body, None)
            write_markers(bucket, body, counts)
            summary["repaired" if done else "marked"].append(sample)
        finally:
            bucket.delete(prefix + ".in_progress.json", generation)
    return summary


def plan(
    remote: Remote,
    root: str,
    sample: str,
    target: str,
    heartbeat: Callable[[], None] = lambda: None,
    run: str = "",
) -> tuple[str, list[File]]:
    """Plan one slide's copy. An explicit run must be one this listing discovers."""
    export_path(root)
    remote_name(sample)
    sample_name(target)
    base = f"{root}/DecodedFiles/{sample}"
    runs = run_folders(remote, base)
    if run and run not in runs:
        raise ValueError("Run folder not found")
    latest = run or runs[0]
    run = f"{base}/{latest}"
    files = []
    for rel, size in remote.files(run):
        heartbeat()
        if rel.startswith("CellStatsDir/Morphology2D/"):
            destination = f"raw_outputs/raw/{target}/" + rel.removeprefix("CellStatsDir/")
        elif rel == "RunSummary/Morphology_ChannelID_Dictionary.txt":
            destination = f"raw_outputs/raw/{target}/Morphology_ChannelID_Dictionary.txt"
        else:
            destination = f"raw_outputs/additional_files/{target}/{rel}"
        files.append(File(f"{run}/{rel}", destination, size))
    try:
        flat = list(remote.files(f"{root}/flatFiles/{sample}"))
    except FileNotFoundError:
        raise ValueError("No flatFiles folder for this slide") from None
    for rel, size in flat:
        heartbeat()
        files.append(
            File(f"{root}/flatFiles/{sample}/{rel}", f"raw_outputs/raw/{target}/{rel}", size)
        )
    if not files or len({f.name for f in files}) != len(files):
        raise ValueError("Empty export or destination name collision")
    for file in files:
        if file.size < 0 or ".." in PurePosixPath(file.name).parts:
            raise ValueError("Invalid source file")
        if PurePosixPath(file.name).name == MARKER:
            raise ValueError("Source file collides with reserved done.txt marker")
    return latest, sorted(files, key=lambda f: f.name)


def run_folders(remote: Remote, base: str) -> list[str]:
    """Timestamped runs, newest first, directly under the slide folder or one level down."""
    runs = [x for x in remote.dirs(base) if RUN_FOLDER.fullmatch(x)]
    if not runs:
        for child in sorted(remote.dirs(base)):
            runs += [
                f"{child}/{x}" for x in remote.dirs(f"{base}/{child}") if RUN_FOLDER.fullmatch(x)
            ]
    if not runs:
        raise ValueError("No decoded run folder found")
    # Timestamp prefixes sort chronologically, as in the original scripts.
    return sorted(runs, key=lambda r: (PurePosixPath(r).name, r), reverse=True)


def fingerprint(run: str, files: list[File]) -> str:
    return hashlib.sha256(
        json.dumps([run, [asdict(f) for f in files]], sort_keys=True).encode()
    ).hexdigest()


class Transfer:
    def __init__(
        self,
        remote: Remote,
        bucket: Bucket,
        request: dict[str, Any],
        progress: Callable[[dict[str, Any]], None] = lambda _: None,
    ) -> None:
        self.remote, self.bucket, self.request, self.progress = remote, bucket, request, progress
        self.sample = sample_name(request.get("as_sample") or request["sample"])
        self.prefix = "transfer_status/" + self.sample
        self.generation = ""
        self.last_beat = 0.0
        self.marker: dict[str, Any] = {
            "version": 1,
            "destinations": request.get("destinations", {}),
            "sample": self.sample,
            "remote_sample": request["sample"],
            "export_root": request["export_root"],
            "run_folder": "",
            "started": now(),
            "heartbeat": now(),
            "finished": None,
            "tool_version": request["tool_version"],
            "requested_by": request["requested_by"],
            "login_saved_by": request["login_saved_by"],
            "run_id": request["run_id"],
            "files_done": 0,
            "bytes_done": 0,
            "phase": "listing",
            "download_files": 0,
            "download_bytes": 0,
            "upload_bytes": 0,
            "plan_fingerprint": request.get("plan_fingerprint"),
        }

    def beat(self, *, force: bool = False) -> None:
        if force or time.monotonic() - self.last_beat >= 60:
            self.marker["heartbeat"] = now()
            self.generation = self.bucket.write(
                self.prefix + ".in_progress.json", self.marker, self.generation
            )
            self.last_beat = time.monotonic()
            self.progress({"event": "progress", **self.marker})

    def download_progress(self, phase: str, files: int, size: int) -> None:
        changed = self.marker["phase"] != phase
        self.marker.update(phase=phase, download_files=files, download_bytes=size)
        self.beat(force=changed)

    def phase(self, phase: str) -> None:
        self.marker["phase"] = phase
        self.beat(force=True)

    def run(self) -> dict[str, Any]:
        if completion_scopes(self.bucket, self.sample):
            raise Busy("Sample already has a done marker; verify it instead")
        prior = self.bucket.read(self.prefix + ".in_progress.json")
        if prior and age(prior[0]["heartbeat"]) <= 3600:
            raise Busy("Sample has an active transfer")
        self.generation = self.bucket.write(
            self.prefix + ".in_progress.json", self.marker, prior[1] if prior else None
        )
        # Recheck after claiming to close the race with a preceding transfer's completion.
        if completion_scopes(self.bucket, self.sample):
            self.bucket.delete(self.prefix + ".in_progress.json", self.generation)
            raise Busy("Sample already has a done marker; verify it instead")
        step = "sftp_listing"
        try:
            previous = self.bucket.read(self.prefix + ".done.json")
            run, files = plan(
                self.remote,
                self.request["export_root"],
                self.request["sample"],
                self.sample,
                self.beat,
                self.request.get("run_folder", ""),
            )
            self.marker.update(
                run_folder=run, n_files=len(files), total_bytes=sum(f.size for f in files)
            )
            if self.request.get("plan_fingerprint") != fingerprint(run, files):
                raise ValueError("Source changed since confirmation; request a new preview")
            self.beat(force=True)
            stage = getattr(self.remote, "stage", None)
            if stage is not None:
                step = "staging"
                self.phase("downloading")
                stage(files, self.beat, self.download_progress)
            step = "upload"
            self.phase("uploading")
            manifest = []
            for file in files:
                self.beat()
                checksum = google_crc32c.Checksum()
                read = 0

                def chunks(file: File = file, checksum: Any = checksum) -> Iterator[bytes]:
                    nonlocal read
                    with self.remote.open(file.source) as stream:
                        while block := stream.read(8 * 1024 * 1024):
                            read += len(block)
                            checksum.update(block)
                            yield block
                            # The destination consumed this block. Completion counters only
                            # advance after object size and checksum verification below.
                            self.marker["upload_bytes"] = self.marker["bytes_done"] + read
                            self.beat()
                    if read != file.size or self.remote.size(file.source) != file.size:
                        raise ValueError("Source file changed during transfer")

                existing = self.bucket.stat(file.name)
                if existing is None:
                    self.bucket.copy(file.name, chunks())
                else:
                    for _ in chunks():
                        pass
                expected = Object(file.name, read, base64.b64encode(checksum.digest()).decode())
                if self.bucket.stat(file.name) != expected:
                    raise ValueError("Existing or uploaded object differs from source")
                manifest.append(expected)
                self.marker["files_done"] += 1
                self.marker["bytes_done"] += read
            step = "verify"
            self.phase("verifying")
            if plan(
                self.remote,
                self.request["export_root"],
                self.request["sample"],
                self.sample,
                self.beat,
                self.request.get("run_folder", ""),
            ) != (run, files):
                raise ValueError("Source listing changed during transfer")
            actual = destination_objects(self.bucket, self.sample)
            if sorted(actual, key=lambda f: f.name) != manifest:
                raise ValueError(
                    "Destination manifest mismatch (missing, changed, or extra objects)"
                )
            self.beat(force=True)
            done = {
                **self.marker,
                "phase": "complete",
                "provenance": "transfer",
                "finished": now(),
                "manifest": [asdict(f) for f in manifest],
                "source": {"n_files": len(files), "total_bytes": sum(f.size for f in files)},
            }
            step = "markers"
            if completion_scopes(self.bucket, self.sample):
                raise Busy("Destination done.txt appeared during transfer")
            if previous:
                done["previous_completion"] = {"generation": previous[1], "record": previous[0]}
            self.bucket.write(self.prefix + ".done.json", done, previous[1] if previous else None)
            write_markers(self.bucket, done, recorded_counts(done))
            self.bucket.delete(self.prefix + ".in_progress.json", self.generation)
            failed = self.bucket.read(self.prefix + ".failed.json")
            if failed:
                self.bucket.delete(self.prefix + ".failed.json", failed[1])
            self.progress({"event": "done", **done})
            return done
        except Exception as exc:
            # Never serialize a library exception: it may contain credentials or server text.
            body = {
                **self.marker,
                "finished": now(),
                "error": "transfer_failed",
                **reason(step, exc),
            }
            try:
                failed = self.bucket.read(self.prefix + ".failed.json")
                # Confirm ownership before publishing failure or removing the lease.
                self.beat(force=True)
                self.bucket.write(self.prefix + ".failed.json", body, failed[1] if failed else None)
                self.bucket.delete(self.prefix + ".in_progress.json", self.generation)
            except Exception:
                # The job artifact/log still carries the original bounded reason if markers fail.
                pass
            raise TransferFailure(step, exc) from None


def export_roots(remote: Remote, start: str) -> tuple[list[str], int, bool]:
    """Folders holding DecodedFiles, searched breadth-first and bounded below ``start``."""
    roots: list[str] = []
    frontier = [(start, 0)]
    listings = 0
    truncated = False
    while frontier:
        if listings >= SEARCH_LISTINGS:
            return roots, listings, True
        path, depth = frontier.pop(0)
        listings += 1
        try:
            children = remote.dirs(path)
        except (FileNotFoundError, PermissionError):
            continue
        if "DecodedFiles" in children and path != "/":
            roots.append(path)  # An export's own subfolders are never searched as exports.
        elif depth < SEARCH_DEPTH:
            frontier += [(posixpath.join(path, child), depth + 1) for child in sorted(children)]
        elif children:
            truncated = True
    return roots, listings, truncated


def matching_slides(root: str, slides: list[str], wanted: str) -> list[str]:
    if not wanted:
        return slides
    if wanted in slides:
        return [wanted]  # An exact folder name always wins over spelling-insensitive matches.
    named = [
        slide
        for slide in slides
        if same_sample(slide, wanted) or same_sample(EXPORT_STAMP.sub("", slide), wanted)
    ]
    if not named and len(slides) == 1 and same_sample(export_label(root), wanted):
        return slides  # An export named for the sample that holds a single slide folder.
    return named


def inventory(remote: Remote, bucket: Bucket, request: dict[str, Any]) -> dict[str, Any]:
    wanted = request.get("sample") or ""
    start = request.get("export_root") or "/"
    roots, listings, truncated = export_roots(remote, start)
    entries: list[dict[str, Any]] = []
    searched = []
    for root in roots:
        try:
            slides = sorted(remote.dirs(root + "/DecodedFiles"))
        except (FileNotFoundError, PermissionError):
            continue
        searched.append({"export_root": root, "samples": slides[:SHOWN_SAMPLES]})
        for sample in matching_slides(root, slides, wanted):
            target = (request.get("as_sample") or wanted) if wanted else sample
            entry: dict[str, Any] = {
                "sample": sample,
                "as_sample": target,
                "export_root": root,
                "matched": bool(wanted),
            }
            try:
                runs = run_folders(remote, f"{root}/DecodedFiles/{sample}")[:10]
                run, files = plan(
                    remote, root, sample, target, run=request.get("run_folder") or ""
                )
            except (ValueError, OSError) as exc:
                # A matching folder that cannot be planned is reported instead of hidden.
                problem = str(exc) if isinstance(exc, ValueError) else "Export files unreadable"
                entries.append({**entry, "status": "incomplete", "problem": problem[:200]})
                continue
            status = "on_atomx_only"
            for suffix in ("failed", "done", "in_progress"):
                marker = bucket.read(f"transfer_status/{target}.{suffix}.json")
                if marker:
                    status = suffix
                    if suffix == "done":
                        if not completion_scopes(bucket, target):
                            status = "completion_record_only"
                        elif marker[0].get("provenance") == "backfill":
                            status = "done_backfilled"
                        elif marker[0].get("plan_fingerprint") != fingerprint(run, files):
                            status = "changed_since_done"
            if status in {"on_atomx_only", "failed"} and completion_scopes(bucket, target):
                status = "done_text_only"
            entries.append(
                {
                    **entry,
                    "run_folder": run,
                    "runs": runs,
                    "n_files": len(files),
                    "total_bytes": sum(f.size for f in files),
                    "status": status,
                    "plan_fingerprint": fingerprint(run, files),
                }
            )
    targets = {e["as_sample"] for e in entries}
    bucket_samples = {
        folder.removeprefix(f"raw_outputs/{scope}/").removesuffix("/")
        for scope in SCOPES for folder in bucket.folders(f"raw_outputs/{scope}/")
    }
    for sample in sorted(bucket_samples - targets):
        try:
            sample_name(sample)
        except ValueError:
            continue  # Unrelated folders need not follow the transfer sample naming rules.
        if not completion_scopes(bucket, sample):
            continue
        marker = bucket.read(f"transfer_status/{sample}.done.json")
        if marker:
            body = marker[0]
            entries.append(
                {
                    "sample": body["remote_sample"],
                    "as_sample": body["sample"],
                    "export_root": body["export_root"],
                    "run_folder": body["run_folder"],
                    "n_files": body["n_files"],
                    "total_bytes": body["total_bytes"],
                    "status": (
                        "done_backfilled" if body.get("provenance") == "backfill" else "bucket_only"
                    ),
                    "matched": False,
                }
            )
        else:
            entries.append({
                "sample": sample, "as_sample": sample, "status": "done_text_only", "matched": False,
            })
    return {
        "version": 1,
        "generated_at": now(),
        "requested_by": request["requested_by"],
        "login_saved_by": request["login_saved_by"],
        "samples": entries,
        # What the search saw, so a miss can name the folders that do exist.
        "searched": {
            "start": start,
            "exports": searched[:SHOWN_EXPORTS],
            "export_count": len(searched),
            "listings": listings,
            "truncated": truncated,
        },
    }
