"""The sync engine: list, download, render the path, write artifacts.

Each run lists every message in the window and downloads the ones the state
file has not seen. Downloads are GETs, so transient network failures and rate
limits are retried with backoff; a message that still fails is reported and
retried naturally on the next scheduled run.
"""

from __future__ import annotations

import datetime as dt
import json
import zipfile
from pathlib import Path

import structlog
from anafpy.auth import TokenProvider
from anafpy.efactura import (
    DownloadedMessage,
    EFacturaClient,
    Filter,
    MessageListItem,
)
from anafpy.efactura.authoring import DocumentKind, InvoiceDocument
from anafpy.exceptions import (
    AnafDownloadExpiredError,
    AnafError,
    AnafRateLimitError,
    AnafTransportError,
)
from anafpy.public import PublicClient, TransformStandard
from pydantic import BaseModel, Field
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from .config import Artifact, Direction, SyncConfig
from .context import direction_of, project_message, read_view
from .state import Archive, CatalogEntry
from .template import PathTemplate, artifact_path

__all__ = ["RepairReport", "SyncReport", "run_repair", "run_sync"]

logger = structlog.get_logger(__name__)

_FILTERS: dict[Direction, Filter | None] = {
    Direction.RECEIVED: Filter.RECEIVED,
    Direction.SENT: Filter.SENT,
    Direction.BOTH: None,
}


class RepairReport(BaseModel):
    """Outcome of one PDF repair pass (see :func:`repair_pdfs`)."""

    candidates: int = 0
    rendered: int = 0
    would_render: int = 0  # dry-run only
    #: ANAF answered without a PDF (its WAF rejecting the XML, say). Retried on
    #: every later pass — no deadline applies, the ZIP is already on disk.
    refused: int = 0
    #: Nothing to render from: the ZIP is gone, corrupt, or holds no invoice.
    skipped: int = 0
    failures: list[tuple[str, str]] = Field(default_factory=list)  # (id, error)

    @property
    def ok(self) -> bool:
        return not self.failures


class SyncReport(BaseModel):
    """Outcome of one sync run, for the CLI summary and the exit code."""

    listed: int = 0
    already_archived: int = 0
    skipped_non_invoice: int = 0
    missing_id: int = 0  # listed without an id — nothing actionable, not a failure
    downloaded: int = 0
    would_download: int = 0  # dry-run only
    #: ANAF listed the message but its 60-day download window had already shut.
    #: Terminal and nobody's fault — deliberately outside :attr:`ok`, and never
    #: written to the archive; see :func:`_sync_cif`.
    expired: int = 0
    failures: list[tuple[str, str]] = Field(default_factory=list)  # (id, error)
    #: The end-of-run PDF repair pass; ``None`` when it did not run (dry run,
    #: or ``pdf`` not among the configured artifacts). Deliberately outside
    #: :attr:`ok` — see :func:`repair_pdfs`.
    repair: RepairReport | None = None

    @property
    def ok(self) -> bool:
        return not self.failures


async def run_sync(
    config: SyncConfig,
    provider: TokenProvider,
    state: Archive,
    *,
    days: int | None = None,
    dry_run: bool = False,
    redownload: bool = False,
) -> SyncReport:
    """Run one full sync pass over every configured CIF."""
    report = SyncReport()
    template = PathTemplate(config.output.template)
    # Always production: TEST's inbox only ever holds self-uploaded fixtures,
    # and every operation here is a read — --dry-run is the safety valve.
    async with EFacturaClient(provider) as client:
        public = PublicClient() if Artifact.PDF in config.output.artifacts else None
        try:
            for cif in config.cifs:
                await _sync_cif(
                    client,
                    public,
                    config,
                    state,
                    template,
                    report,
                    cif=cif,
                    days=days or config.lookback_days,
                    dry_run=dry_run,
                    redownload=redownload,
                )
            if public is not None and not dry_run:
                report.repair = await repair_pdfs(state, public)
        finally:
            if public is not None:
                await public.aclose()
    return report


async def _sync_cif(
    client: EFacturaClient,
    public: PublicClient | None,
    config: SyncConfig,
    state: Archive,
    template: PathTemplate,
    report: SyncReport,
    *,
    cif: str,
    days: int,
    dry_run: bool,
    redownload: bool,
) -> None:
    log = logger.bind(cif=cif)
    log.info("listing_messages", days=days, direction=config.direction.value)

    # Materialise the listing first so a paging error surfaces before any
    # downloads, and the count is known up front.
    items = [
        item
        async for item in client.list_messages(
            cif=cif, days=days, filter=_FILTERS[config.direction]
        )
    ]
    report.listed += len(items)
    log.info("listing_done", messages=len(items))

    for item in items:
        message_id = item.id
        if message_id is None:
            # Nothing to download and nothing the user can do about it.
            log.warning("message_without_id", type=item.message_type)
            report.missing_id += 1
            continue
        if direction_of(item) is None:
            # Error notices and buyer messages carry no invoice to archive.
            report.skipped_non_invoice += 1
            continue
        if state.is_archived(message_id) and not redownload:
            report.already_archived += 1
            continue
        if dry_run:
            report.would_download += 1
            log.info(
                "would_download",
                message_id=message_id,
                type=item.message_type,
                details=item.details,
            )
            continue
        try:
            entry = await _archive_message(
                client, public, config, state, template, item, cif=cif
            )
        except AnafDownloadExpiredError as exc:
            # ANAF listed a message it will never hand over: `listaMesaje` and
            # `descarcare` anchor their 60 days differently, so any lookback
            # reaching back that far meets the boundary band. Expected on a
            # first sync (or one catching up after a gap), and nothing an
            # operator can act on — so it is not a failure and earns no trace.
            # A `failures` row would be a standing amber over something no
            # retry can fix, and it would age out of the listing on its own
            # within days regardless. Logged, counted, and let go.
            log.warning("download_expired", message_id=message_id, error=str(exc))
            report.expired += 1
            continue
        except AnafError as exc:
            log.error("download_failed", message_id=message_id, error=str(exc))
            report.failures.append((message_id, str(exc)))
            state.record_failure(message_id, str(exc))  # visibility only, no gate
            continue
        if not entry.artifacts:
            # Nothing reached the disk — every configured artifact declined this
            # message (a pdf-only archive whose render ANAF refused, say).
            # Recording it would mark the message archived *forever*: the dedupe
            # gate never forgets, and past ANAF's 60-day window the message can
            # never be listed again, so the invoice would be lost with an `ok`
            # exit code. Report it instead, and let the next run retry while the
            # window is still open.
            configured = ", ".join(a.value for a in config.output.artifacts)
            reason = f"no artifact could be written (configured: {configured})"
            log.error("nothing_written", message_id=message_id, error=reason)
            report.failures.append((message_id, reason))
            state.record_failure(message_id, reason)
            continue
        # record() commits one transaction: a crash never redoes or loses work.
        state.record(entry)
        report.downloaded += 1
        log.info(
            "archived",
            message_id=message_id,
            path=entry.base_path,
            artifacts=entry.artifacts,
        )


async def run_repair(
    config: SyncConfig, state: Archive, *, dry_run: bool = False
) -> RepairReport:
    """One standalone repair pass, for ``anaf-sync render``.

    Raises:
        ValueError: the config does not ask for PDFs at all.
    """
    if Artifact.PDF not in config.output.artifacts:
        raise ValueError(
            "'pdf' is not in output.artifacts — nothing to render; "
            "add it to the config first"
        )
    public = PublicClient()
    try:
        return await repair_pdfs(state, public, dry_run=dry_run)
    finally:
        await public.aclose()


async def repair_pdfs(
    state: Archive, public: PublicClient, *, dry_run: bool = False
) -> RepairReport:
    """Render the PDFs missing from already-archived messages.

    A render can fail long after its download succeeded — ANAF's WAF rejecting
    the invoice XML, a network blip — and the dedupe gate deliberately never
    revisits an archived message. This pass is the way back: the XML is already
    on disk inside the archived ZIP, and ``transformare`` is public, so a
    missing PDF can be re-rendered forever, unconstrained by ANAF's 60-day
    window. Runs at the end of every sync pass and behind ``anaf-sync render``.

    Repair outcomes never fail a run (only :attr:`RepairReport.failures`
    surfaces in the ``render`` exit code): nothing here is deadline-bound, and
    the next pass retries whatever is still missing.
    """
    report = RepairReport()
    for entry in state.missing_pdf():
        report.candidates += 1
        log = logger.bind(message_id=entry.message_id)
        base = Path(entry.base_path)
        zip_path = artifact_path(base, ".zip")
        try:
            message = DownloadedMessage.from_zip(zip_path.read_bytes())
        except (OSError, zipfile.BadZipFile) as exc:
            # Reported, never fatal: one lost or corrupt ZIP must not abandon
            # the rest of the worklist — nor fail the run, since the row only
            # records what an operator already did to their own files.
            log.warning("repair_unreadable", path=str(zip_path), error=str(exc))
            report.skipped += 1
            continue
        if message.content_xml is None:
            # An archived errors file or buyer message: permanent and routine,
            # scanned again next pass at the cost of one local read.
            report.skipped += 1
            continue
        if dry_run:
            report.would_render += 1
            log.info("would_render", path=str(base))
            continue
        try:
            path = await _write_pdf(base, message, entry.message_id, public)
        except AnafError as exc:
            log.warning("repair_failed", error=str(exc))
            report.failures.append((entry.message_id, str(exc)))
            continue
        if path is None:
            report.refused += 1  # _write_pdf logged the body it got instead
            continue
        state.add_artifact(entry.message_id, Artifact.PDF.value)
        report.rendered += 1
        log.info("pdf_repaired", path=str(path))
    return report


async def _download_with_retry(
    client: EFacturaClient, message_id: str
) -> DownloadedMessage:
    # descarcare is an idempotent GET: retrying is safe. Rate limits get the
    # same treatment with the backoff growing into tens of seconds.
    async for attempt in AsyncRetrying(
        retry=retry_if_exception_type((AnafTransportError, AnafRateLimitError)),
        wait=wait_exponential_jitter(multiplier=2.0, max=60.0),
        stop=stop_after_attempt(4),
        reraise=True,
    ):
        with attempt:
            return await client.download(message_id)
    raise AssertionError("unreachable")  # pragma: no cover


async def _archive_message(
    client: EFacturaClient,
    public: PublicClient | None,
    config: SyncConfig,
    state: Archive,
    template: PathTemplate,
    item: MessageListItem,
    *,
    cif: str,
) -> CatalogEntry:
    """Download one message, write its artifacts, and build its catalog entry.

    The entry describes what is on disk (the base path, the artifact values
    actually written), not what was configured, plus the best-effort catalog
    fields projected from the message and its view.

    ``entry.artifacts`` can come back empty — every configured artifact is
    allowed to decline a message. That is not an archived message, and the
    caller must not record it; see :func:`_sync_cif`.
    """
    assert item.id is not None
    direction = direction_of(item)
    assert direction is not None  # non-invoice messages are filtered upstream
    message = await _download_with_retry(client, item.id)
    projection = project_message(item, _read_view(message, item.id), cif=cif)
    base = state.claim_base(
        config.output.resolved_directory / Path(template.render(projection.context)),
        item.id,
    )
    base.parent.mkdir(parents=True, exist_ok=True)

    written = []
    for artifact in config.output.artifacts:
        path = await _write_artifact(
            artifact, base, message, item, projection.context, public
        )
        if path is not None:
            written.append(artifact.value)
    return CatalogEntry(
        message_id=item.id,
        cif=cif,
        direction=direction,
        base_path=base.as_posix(),
        artifacts=written,
        **projection.catalog,
    )


def _read_view(message: DownloadedMessage, message_id: str) -> InvoiceDocument | None:
    """The flat invoice view, reporting rule drift through our own log sink.

    A ``None`` view is routine for content that is not a UBL invoice at all
    (``nok`` error files, buyer messages); the template renders those fields as
    ``unknown`` by design. On *parseable* UBL it is not routine, and it is
    invisible from the archive's side: the document still lands, just with every
    XML-derived path variable collapsed to ``unknown``. Say so.
    """
    view = read_view(message)
    if view is None and (error := message.view_error) is not None:
        logger.warning("view_unreadable", message_id=message_id, error=str(error))
    return view


async def _write_artifact(
    artifact: Artifact,
    base: Path,
    message: DownloadedMessage,
    item: MessageListItem,
    context: dict[str, object],
    public: PublicClient | None,
) -> Path | None:
    """Write one artifact next to ``base``; returns its path, or ``None`` when
    the message has nothing to satisfy it (e.g. no signature member)."""
    if artifact is Artifact.ZIP:
        path = artifact_path(base, ".zip")
        path.write_bytes(message.raw_zip)
        return path
    if artifact is Artifact.XML:
        if message.content_xml is None:
            logger.warning("no_content_xml", message_id=item.id)
            return None
        path = artifact_path(base, ".xml")
        path.write_bytes(message.content_xml)
        return path
    if artifact is Artifact.SIGNATURE:
        if message.signature_xml is None:
            logger.warning("no_signature_xml", message_id=item.id)
            return None
        path = artifact_path(base, "_semnatura.xml")
        path.write_bytes(message.signature_xml)
        return path
    if artifact is Artifact.METADATA:
        path = artifact_path(base, ".json")
        payload = {
            "message": item.model_dump(),
            "context": context,
            "archived_at": dt.datetime.now(dt.UTC).isoformat(),
        }
        path.write_text(
            json.dumps(payload, default=str, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path
    if artifact is Artifact.PDF:
        return await _write_pdf(base, message, item.id, public)
    raise AssertionError(f"unhandled artifact {artifact}")  # pragma: no cover


def _transform_standard(view: InvoiceDocument | None) -> TransformStandard:
    """Transformare rejects a credit note posted under the invoice standard."""
    if view is not None and view.kind is DocumentKind.CREDIT_NOTE:
        return TransformStandard.CREDIT_NOTE
    return TransformStandard.INVOICE


async def _write_pdf(
    base: Path,
    message: DownloadedMessage,
    message_id: str | None,
    public: PublicClient | None,
) -> Path | None:
    """Render the invoice to PDF via ANAF's public transformare service."""
    if public is None or message.content_xml is None:
        return None
    # The document already passed validation at filing; skip re-validation.
    body = await public.render_invoice_pdf(
        message.content_xml,
        # `read_view`, not `.view`: the cached value either way, since
        # `_archive_message` read it first — but not depending on that ordering
        # to keep anafpy's warning off stderr.
        standard=_transform_standard(read_view(message)),
        validate=False,
    )
    if not body.startswith(b"%PDF"):
        logger.warning("pdf_render_failed", message_id=message_id, body=body[:120])
        return None
    path = artifact_path(base, ".pdf")
    path.write_bytes(body)
    return path
