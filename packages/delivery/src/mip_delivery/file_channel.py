"""The MVP's one channel: a markdown file on the operator's own disk (MVP §2 / step 7).

What makes this more than a ``write_text`` call is the state machine. ``store`` refuses any
transition to ``delivered`` from anything but ``review_passed`` (Tech §6); this component
drives that transition and is therefore where "nothing surfaces without a passed review"
becomes true in practice rather than in principle. The file is written through a temporary
path and moved into place *after* the transition is accepted, so a rejected render can never
leave a dossier lying on disk.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Protocol

from mip_contracts.enums import RenderStatus
from mip_contracts.errors import (
    DeliveryFailed,
    IllegalRenderTransition,
    NotInMVP,
    RecipientNotAllowed,
)
from mip_contracts.ids import ChannelRef, HouseholdId, RenderId
from mip_contracts.render import (
    AlertPayload,
    DeliveryManifest,
    DeliveryManifestEntry,
    DeliveryReceipt,
)
from mip_contracts.render_review import ReviewDepth
from mip_contracts.store import RenderStore

#: The MVP's only channel. Not "the first channel" — the only one that exists in code.
FILE_CHANNEL = ChannelRef("file")

#: Where the md dossier lands (MVP step 7). Git-ignored: dossiers are runtime artefacts.
DEFAULT_OUTPUT_DIR = "./out"


def check_recipient(recipient: str, allowlist: tuple[str, ...]) -> None:
    """Hard-fail on any address not in config — the code-level enforcement of the single
    named recipient (Functional §1) and of never-contacts-anyone (F9.7).

    Nothing in the MVP calls this with a real address, because no transport exists. It ships
    now so that the rule is older than the first channel that could break it.
    """
    if recipient not in allowlist:
        raise RecipientNotAllowed(
            f"{recipient!r} is not on the recipient allowlist; there is no send path to a "
            "subject anywhere in this system"
        )


class AppearanceRecorder(Protocol):
    """The attribution half of ``OutcomeStore`` (FR5). Optional in MVP: ``outcomes`` is a
    stub, and a timestamp nobody reads yet is still a timestamp worth keeping."""

    def record_appearance(
        self, household: HouseholdId, render_id: RenderId, at: datetime
    ) -> None: ...


@dataclass(frozen=True)
class DossierBody:
    """A rendered dossier waiting for its render row to pass review."""

    household: HouseholdId
    markdown: str
    generated_on: date
    html: str | None = None
    pdf: bytes | None = None
    households: tuple[HouseholdId, ...] = ()
    projection_checksum: str | None = None

    def filename(self) -> str:
        if self.household == HouseholdId("digest") or str(self.household) == "digest":
            return f"digest-{self.generated_on.isoformat()}.md"
        return f"{self.household}-{self.generated_on.isoformat()}.md"

    def html_filename(self) -> str:
        return f"{self.household}-{self.generated_on.isoformat()}.html"

    def pdf_filename(self) -> str:
        return f"{self.household}-{self.generated_on.isoformat()}.pdf"


@dataclass(frozen=True)
class FileReconcileReport:
    """Operator-visible result of one file-claim recovery sweep."""

    finalized: tuple[str, ...] = ()
    unwound: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


class _DurableArtifactMap(Mapping[RenderId, object]):
    """Compatibility mapping whose values are read from durable receipts."""

    def __init__(self, store: object, channel: str, *, paths: bool) -> None:
        self._store = store
        self._channel = channel
        self._paths = paths

    def __getitem__(self, render_id: RenderId) -> object:
        values = self._store.delivery_artifacts(render_id, channel=self._channel)  # type: ignore[attr-defined]
        if not values:
            raise KeyError(render_id)
        return values if self._paths else values[0]

    def __iter__(self) -> Iterator[RenderId]:
        return iter(())

    def __len__(self) -> int:
        return 0

    def get(self, render_id: RenderId, default: object = None) -> object:
        try:
            return self[render_id]
        except KeyError:
            return default


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest_entries(manifest: DeliveryManifest) -> tuple[DeliveryManifestEntry, ...]:
    return manifest.entries


def _exact_manifest_paths(
    manifest: DeliveryManifest, *, output_dir: Path
) -> tuple[tuple[Path, DeliveryManifestEntry], ...]:
    root = output_dir.resolve()
    entries: list[tuple[Path, DeliveryManifestEntry]] = []
    for entry in _manifest_entries(manifest):
        path = Path(entry.path).expanduser().resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"manifest path escapes output directory: {entry.path}")
        entries.append((path, entry))
    return tuple(entries)


def _receipt_paths(manifest: DeliveryManifest) -> tuple[str, ...]:
    primary = [entry.path for entry in manifest.entries if entry.format == "markdown"]
    secondary = [entry.path for entry in manifest.entries if entry.format != "markdown"]
    return tuple(primary + secondary)


def _record_appearances(
    store: object, manifest: DeliveryManifest, render_id: RenderId, at: datetime
) -> None:
    recorder = getattr(store, "record_appearance", None)
    if not callable(recorder):
        return
    for household in manifest.households:
        try:
            recorder(household, render_id, at)
        except Exception as exc:
            # Append-only appearance is idempotent at the recovery boundary: an earlier
            # process may have committed it before losing its receipt.
            if exc.__class__.__name__ != "AppearanceImmutable":
                raise


def reconcile_file_delivery(
    store: object,
    *,
    output_dir: str | os.PathLike[str],
    dry_run: bool = True,
    now: datetime | None = None,
) -> FileReconcileReport:
    """Reconcile expired/accepted file claims without trusting process memory.

    A complete manifest is finalized.  An incomplete one removes only final paths whose
    bytes still match the manifest, then releases the claim.  Dry-run is the CLI default.
    """

    at = now or datetime.now(tz=UTC)
    root = Path(output_dir)
    finalized: list[str] = []
    unwound: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    claims = store.delivery_claims_for_recovery(channel=str(FILE_CHANNEL), now=at)  # type: ignore[attr-defined]
    for claim in claims:
        manifest = claim.manifest
        if manifest is None:
            skipped.append(f"{claim.delivery_key}: manifest missing")
            continue
        try:
            paths = _exact_manifest_paths(manifest, output_dir=root)
        except ValueError as exc:
            errors.append(f"{claim.delivery_key}: {exc}")
            continue
        complete = all(path.is_file() and _sha256(path) == entry.sha256 for path, entry in paths)
        if complete:
            if dry_run:
                finalized.append(claim.delivery_key)
                continue
            try:
                if store.render_status(claim.render_id) is not RenderStatus.delivered:  # type: ignore[attr-defined]
                    store.transition(claim.render_id, RenderStatus.delivered, by="delivery")  # type: ignore[attr-defined]
                receipt = store.delivery_receipt(claim.delivery_key)  # type: ignore[attr-defined]
                if receipt is None:
                    store.finish_delivery(  # type: ignore[attr-defined]
                        claim.delivery_key,
                        claim.claim_token or "",
                        delivered_at=at,
                        transport_message_id=None,
                        latency_seconds=None,
                        artifact_paths=_receipt_paths(manifest),
                    )
                _record_appearances(store, manifest, claim.render_id, at)
                finalized.append(claim.delivery_key)
            except Exception as exc:
                errors.append(f"{claim.delivery_key}: finalize failed: {exc}")
            continue

        exact_deleted: list[str] = []
        for path, entry in paths:
            if path.is_file() and _sha256(path) == entry.sha256:
                if not dry_run:
                    path.unlink()
                exact_deleted.append(str(path))
        if dry_run:
            unwound.append(claim.delivery_key)
            continue
        try:
            store.release_delivery(  # type: ignore[attr-defined]
                claim.delivery_key,
                claim.claim_token or "",
                reason="file manifest incomplete; exact published paths unwound",
                now=at,
            )
            unwound.append(claim.delivery_key)
        except Exception as exc:
            errors.append(f"{claim.delivery_key}: release failed: {exc}")
        if exact_deleted:
            skipped.append(f"{claim.delivery_key}: removed {len(exact_deleted)} exact artifact(s)")
    return FileReconcileReport(tuple(finalized), tuple(unwound), tuple(skipped), tuple(errors))


class FileDelivery:
    """A :class:`~mip_contracts.render.DeliveryService` whose transport is the filesystem.

    Note the shape of the interface: ``deliver`` takes a ``render_id`` and a channel, never a
    recipient. The body is staged by whoever rendered it (:meth:`stage`), so this component
    still owns no content — it transports, and in MVP transporting means writing a file.
    """

    def __init__(
        self,
        store: RenderStore,
        *,
        output_dir: str | os.PathLike[str] = DEFAULT_OUTPUT_DIR,
        recipient_allowlist: tuple[str, ...] = (),
        outcomes: AppearanceRecorder | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
    ) -> None:
        self.store = store
        self.output_dir = Path(output_dir)
        self.recipient_allowlist = recipient_allowlist
        self.outcomes = outcomes
        self._staged: dict[RenderId, DossierBody] = {}
        #: ``render.body_ref`` in the schema; the protocol has no setter, so it is recorded
        #: here and the store row gains it when ``store`` lands (MVP step 1).
        self.body_refs = _DurableArtifactMap(self.store, str(FILE_CHANNEL), paths=False)
        self.artifact_paths = _DurableArtifactMap(self.store, str(FILE_CHANNEL), paths=True)
        self.receipts: list[DeliveryReceipt] = []
        self.clock = clock
        self._reconcile()

    # -- staging ------------------------------------------------------------------------

    def stage(self, render_id: RenderId, body: DossierBody) -> None:
        self._staged[render_id] = body

    def staged(self, render_id: RenderId) -> DossierBody | None:
        return self._staged.get(render_id)

    # -- DeliveryService ----------------------------------------------------------------

    def deliver(self, render_id: RenderId, channel: ChannelRef = FILE_CHANNEL) -> DeliveryReceipt:
        """Claim, manifest, publish, verify, and only then mark the render delivered."""
        if channel != FILE_CHANNEL:
            raise DeliveryFailed(
                f"no transport exists for channel {channel!r}; the MVP delivers to a file and "
                "nowhere else (MVP §2)",
                retryable=False,
            )
        delivery_key = f"render:{render_id}:{FILE_CHANNEL}"
        body = self._staged.get(render_id)
        if body is None:
            raise DeliveryFailed(
                f"nothing staged for render {render_id!r}; delivery transports, it never "
                "composes content (Architecture B.14)",
                retryable=False,
            )

        self.output_dir.mkdir(parents=True, exist_ok=True)
        status = self.store.render_status(render_id)  # type: ignore[attr-defined]
        if status is RenderStatus.review_passed_fallback:
            record = self.store.review_verdict(render_id)  # type: ignore[attr-defined]
            if (
                record is None
                or record.depth is not ReviewDepth.factual_fallback
                or body.projection_checksum != record.projection_checksum
            ):
                raise IllegalRenderTransition(
                    "fallback file body must match its persisted factual projection"
                )
        elif status is not RenderStatus.review_passed:
            # Delegate the rail decision to the store before creating even a staged file.
            self.store.transition(render_id, RenderStatus.delivered, by="delivery")

        target = self.output_dir / body.filename()
        pending = target.with_suffix(".md.part")
        pending.write_text(body.markdown, encoding="utf-8")

        html_target: Path | None = None
        html_pending: Path | None = None
        if body.html is not None:
            html_target = self.output_dir / body.html_filename()
            html_pending = html_target.with_suffix(".html.part")
            html_pending.write_text(body.html, encoding="utf-8")

        pdf_target: Path | None = None
        pdf_pending: Path | None = None
        if body.pdf is not None:
            pdf_target = self.output_dir / body.pdf_filename()
            pdf_pending = pdf_target.with_suffix(".pdf.part")
            pdf_pending.write_bytes(body.pdf)

        claim = self.store.claim_delivery(  # type: ignore[attr-defined]
            delivery_key,
            render_id=render_id,
            channel=str(FILE_CHANNEL),
            event_id=None,
            now=self.clock(),
            lease_seconds=300,
        )
        if claim is None:
            for item in (pending, html_pending, pdf_pending):
                if item is not None:
                    item.unlink(missing_ok=True)
            raise DeliveryFailed(f"delivery {delivery_key!r} is actively claimed", retryable=True)
        if claim.receipt is not None:
            for item in (pending, html_pending, pdf_pending):
                if item is not None:
                    item.unlink(missing_ok=True)
            return claim.receipt

        entries: list[DeliveryManifestEntry] = []
        if html_target is not None and html_pending is not None:
            entries.append(
                DeliveryManifestEntry(
                    path=str(html_target), sha256=_sha256(html_pending), format="html"
                )
            )
        if pdf_target is not None and pdf_pending is not None:
            entries.append(
                DeliveryManifestEntry(
                    path=str(pdf_target), sha256=_sha256(pdf_pending), format="pdf"
                )
            )
        entries.append(
            DeliveryManifestEntry(path=str(target), sha256=_sha256(pending), format="markdown")
        )
        manifest = DeliveryManifest(
            delivery_key=delivery_key,
            render_id=render_id,
            entries=tuple(entries),
            households=tuple(dict.fromkeys(body.households or (body.household,))),
        )
        self.store.prepare_delivery(delivery_key, claim.claim_token or "", manifest)  # type: ignore[attr-defined]

        # Secondary formats publish first; Markdown is primary and publishes last.
        for entry in manifest.entries:
            source = {"html": html_pending, "pdf": pdf_pending, "markdown": pending}[entry.format]
            if source is not None:
                source.replace(Path(entry.path))
        for path, entry in _exact_manifest_paths(manifest, output_dir=self.output_dir):
            if _sha256(path) != entry.sha256:
                raise DeliveryFailed(f"checksum mismatch after publishing {path}", retryable=True)

        at = self.clock()
        self.store.transition(render_id, RenderStatus.delivered, by="delivery")  # type: ignore[attr-defined]
        receipt = self.store.finish_delivery(  # type: ignore[attr-defined]
            delivery_key,
            claim.claim_token or "",
            delivered_at=at,
            transport_message_id=None,
            latency_seconds=None,
            artifact_paths=_receipt_paths(manifest),
        )
        if self.outcomes is not None:
            _record_appearances(self.outcomes, manifest, render_id, at)
        self.receipts.append(receipt)
        return receipt

    def _reconcile(self) -> None:
        reconcile_file_delivery(
            self.store, output_dir=self.output_dir, dry_run=False, now=self.clock()
        )

    def push_alert(self, alert: AlertPayload) -> DeliveryReceipt:
        raise NotInMVP("delivery.push_alert", "post-MVP on-ramp #7 (fast lane)")


__all__ = [
    "DEFAULT_OUTPUT_DIR",
    "FILE_CHANNEL",
    "AppearanceRecorder",
    "DossierBody",
    "FileReconcileReport",
    "FileDelivery",
    "check_recipient",
    "reconcile_file_delivery",
]
