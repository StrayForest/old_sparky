"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Activity, CheckCircle2, ChevronLeft, ChevronRight, ClipboardList, Eye, Trash2 } from "lucide-react";
import { useI18n } from "@/components/i18n-provider";
import { PlatformApiError, platformApiMessage, platformApiPageRequest, platformApiRequest } from "@/lib/platform-api";
import type { PlatformAdminPreprodCleanupPreview, PlatformAdminPreprodCleanupResult, PlatformAdminPreprodTestRun, PlatformUser } from "@/lib/platform-types";

const preprodPageSize = 20;

type CleanupScope = { scope: "all" } | { scope: "marker"; marker: string };

export function AdminPreprodPage({ currentUser, formatDate, selectedMarker, refreshKey, onSelect }: {
  currentUser: PlatformUser;
  formatDate: (value: string) => string;
  selectedMarker: string | null;
  refreshKey: number;
  onSelect: (marker: string | null) => void;
}) {
  const { t } = useI18n();
  const [runs, setRuns] = useState<PlatformAdminPreprodTestRun[]>([]);
  const [statusFilter, setStatusFilter] = useState("all");
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [selectedDetail, setSelectedDetail] = useState<PlatformAdminPreprodTestRun | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [previewScope, setPreviewScope] = useState<CleanupScope | null>(null);
  const [preview, setPreview] = useState<PlatformAdminPreprodCleanupPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [note, setNote] = useState("");
  const [cleanupBusy, setCleanupBusy] = useState(false);
  const [cleanupMessage, setCleanupMessage] = useState("");
  const [cleanupError, setCleanupError] = useState("");
  const pageGeneration = useRef(0);
  const pageController = useRef<AbortController | null>(null);
  const detailGeneration = useRef(0);
  const detailController = useRef<AbortController | null>(null);
  const selected = runs.find((run) => run.marker === selectedMarker) ?? (selectedDetail?.marker === selectedMarker ? selectedDetail : null);
  const isSuperadmin = currentUser.roles.includes("superadmin");

  const loadPage = useCallback(async (nextOffset = 0) => {
    const generation = ++pageGeneration.current;
    pageController.current?.abort();
    const controller = new AbortController();
    pageController.current = controller;
    setLoading(true);
    setLoadError("");
    try {
      const query = new URLSearchParams({ limit: String(preprodPageSize), offset: String(nextOffset) });
      if (statusFilter !== "all") query.set("status", statusFilter);
      const page = await platformApiPageRequest<PlatformAdminPreprodTestRun>(`/admin/preprod-test-runs?${query.toString()}`, { signal: controller.signal });
      if (generation !== pageGeneration.current || controller.signal.aborted) return;
      setRuns(page.items);
      setTotal(page.total);
      setOffset(page.offset);
      setHasMore(page.hasMore);
    } catch (error) {
      if (generation !== pageGeneration.current || controller.signal.aborted) return;
      setLoadError(platformApiMessage(error, t("admin.new.preprodLoadFailed")));
    } finally {
      if (generation === pageGeneration.current) {
        setLoading(false);
        if (pageController.current === controller) pageController.current = null;
      }
    }
  }, [statusFilter, t]);

  useEffect(() => {
    void loadPage(0);
    return () => pageController.current?.abort();
  }, [loadPage, refreshKey]);

  useEffect(() => {
    if (!selectedMarker || runs.some((run) => run.marker === selectedMarker)) {
      setSelectedDetail(null);
      setDetailError("");
      setDetailLoading(false);
      return;
    }
    const generation = ++detailGeneration.current;
    detailController.current?.abort();
    const controller = new AbortController();
    detailController.current = controller;
    setDetailLoading(true);
    setDetailError("");
    void platformApiRequest<PlatformAdminPreprodTestRun>(`/admin/preprod-test-runs/${encodeURIComponent(selectedMarker)}`, { signal: controller.signal }).then((run) => {
      if (generation === detailGeneration.current && !controller.signal.aborted && run.marker === selectedMarker) setSelectedDetail(run);
    }).catch((error: unknown) => {
      if (generation === detailGeneration.current && !controller.signal.aborted) setDetailError(platformApiMessage(error, t("admin.new.preprodDetailLoadFailed")));
    }).finally(() => {
      if (generation === detailGeneration.current) {
        setDetailLoading(false);
        if (detailController.current === controller) detailController.current = null;
      }
    });
    return () => controller.abort();
  }, [runs, selectedMarker, t]);

  const requestPreview = useCallback(async (scope: CleanupScope) => {
    setPreviewScope(scope);
    setPreview(null);
    setPreviewError("");
    setConfirmation("");
    setNote("");
    setCleanupError("");
    setCleanupMessage("");
    setPreviewLoading(true);
    try {
      const result = await platformApiRequest<PlatformAdminPreprodCleanupPreview>("/admin/preprod-test-runs/cleanup/preview", {
        method: "POST",
        body: JSON.stringify(scope)
      });
      if (result.scope !== scope.scope || (scope.scope === "marker" && result.marker !== scope.marker)) throw new Error(t("admin.new.preprodPreviewMismatch"));
      setPreview(result);
    } catch (error) {
      const code = error instanceof PlatformApiError ? error.code : null;
      setPreviewError(preprodCleanupError(code, error, t));
    } finally {
      setPreviewLoading(false);
    }
  }, [t]);

  async function cleanup() {
    if (!preview || !previewScope || !preview.capabilities.can_cleanup || !isSuperadmin || confirmation !== cleanupConfirmWord(previewScope) || note.trim().length < 3 || note.trim().length > 500 || cleanupBusy) return;
    setCleanupBusy(true);
    setCleanupError("");
    setCleanupMessage("");
    const path = previewScope.scope === "all" ? "/admin/preprod-test-runs/cleanup" : `/admin/preprod-test-runs/${encodeURIComponent(previewScope.marker)}/cleanup`;
    try {
      const result = await platformApiRequest<PlatformAdminPreprodCleanupResult>(path, {
        method: "POST",
        body: JSON.stringify({
          confirm: cleanupConfirmWord(previewScope),
          note: note.trim(),
          scope_fingerprint: preview.scope_fingerprint
        })
      });
      setCleanupMessage(t("admin.new.preprodCleanupDone", { users: result.users_deleted, tournaments: result.tournaments_deleted }));
      setPreview(null);
      setPreviewScope(null);
      setConfirmation("");
      setNote("");
      await loadPage(0);
    } catch (error) {
      const code = error instanceof PlatformApiError ? error.code : null;
      setCleanupError(preprodCleanupError(code, error, t));
      if (error instanceof PlatformApiError && error.status === 409) {
        setPreview(null);
        setConfirmation("");
      }
    } finally {
      setCleanupBusy(false);
    }
  }

  const pageNumber = Math.floor(offset / preprodPageSize) + 1;
  const pageCount = Math.max(1, Math.ceil(total / preprodPageSize));
  return <section className="ops-page" data-testid="admin-preprod-page">
    <div className="ops-page-title-row"><div><span className="ops-kicker">{t("admin.new.preprod")}</span><h1>{t("admin.new.preprodTitle")}</h1><p>{t("admin.new.preprodCopy")}</p></div><div className="ops-page-count"><strong>{total.toLocaleString("ru-RU")}</strong><span>{t("admin.new.preprodCount")}</span></div></div>
    <div className="ops-info ops-info-wide"><Activity size={17} /><span>{t("admin.new.preprodNotice")}</span></div>
    <div className="ops-toolbar ops-preprod-toolbar"><label className="ops-filter"><span>{t("admin.new.state")}</span><select data-testid="admin-preprod-status-filter" value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}><option value="all">{t("admin.new.allStatuses")}</option>{["running", "passed", "failed", "cleaned"].map((status) => <option key={status} value={status}>{preprodLabel(status, t)}</option>)}</select></label><span className="ops-toolbar-count">{loading ? t("common.loading") : t("admin.new.shownOf", { shown: runs.length, total })}</span></div>
    <div className="ops-list-detail">
      <section className="ops-panel ops-list-panel" aria-busy={loading}>
        <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>{t("admin.new.marker")}</th><th>{t("admin.new.state")}</th><th>{t("admin.new.generatedUsers")}</th><th>{t("admin.new.generatedTournaments")}</th><th>{t("admin.new.matches")}</th><th>{t("admin.new.time")}</th><th><span className="sr-only">{t("common.view")}</span></th></tr></thead><tbody>
          {runs.map((run) => <tr key={run.marker} className={selectedMarker === run.marker ? "is-selected" : ""} data-testid={`admin-preprod-run-${run.marker}`}><td><button className="ops-record" type="button" onClick={() => onSelect(run.marker)}><span className="ops-record-icon"><ClipboardList size={15} /></span><span><strong>{run.marker}</strong><small>{run.origin ?? t("admin.new.unknownOrigin")}</small></span></button></td><td><span className={`ops-status ops-status-${preprodTone(run.status)}`}>{preprodLabel(run.status, t)}</span></td><td>{run.created_users}/{run.requested_users}</td><td>{run.tournaments_created}</td><td>{run.matches_count}</td><td className="ops-table-date">{formatDate(run.started_at ?? run.created_at)}</td><td><Eye size={15} /></td></tr>)}
        </tbody></table></div>
        {loading ? <div className="ops-loading-line">{t("common.loading")}</div> : null}
        {!loading && !loadError && total === 0 ? <div className="ops-empty-inline"><Activity size={18} /><span>{t("admin.new.preprodEmpty")}</span></div> : null}
        {loadError ? <div className="ops-feedback ops-feedback-error" role="alert">{loadError}<button className="ops-button ops-button-secondary" type="button" onClick={() => void loadPage(offset)}>{t("common.retry")}</button></div> : null}
        {total > preprodPageSize ? <div className="ops-pagination" aria-label={t("admin.new.pagination")}><button className="ops-button ops-button-secondary" type="button" disabled={loading || offset === 0} onClick={() => void loadPage(Math.max(0, offset - preprodPageSize))}><ChevronLeft size={15} />{t("common.previous")}</button><span>{t("admin.new.pageOf", { page: pageNumber, pages: pageCount })}</span><button className="ops-button ops-button-secondary" type="button" disabled={loading || !hasMore} onClick={() => void loadPage(offset + preprodPageSize)}>{t("common.next")}<ChevronRight size={15} /></button></div> : null}
      </section>
      <aside className="ops-detail" data-testid="admin-preprod-inspector" aria-busy={detailLoading}>
        {selected ? <><div className="ops-detail-header"><div><button className="ops-mobile-back" type="button" onClick={() => onSelect(null)}><ChevronLeft size={15} />{t("admin.new.backToList")}</button><span className="ops-kicker">{t("admin.new.preprodRun")}</span><h2>{selected.marker}</h2><p>{selected.finished_at ? t("admin.new.finishedAt", { value: formatDate(selected.finished_at) }) : t("admin.new.running")}</p></div><span className={`ops-status ops-status-${preprodTone(selected.status)}`}>{preprodLabel(selected.status, t)}</span></div><div className="ops-fact-grid"><Fact label={t("admin.new.generatedUsers")} value={`${selected.created_users}/${selected.requested_users}`} /><Fact label={t("admin.new.activeParticipants")} value={String(selected.active_participants)} /><Fact label={t("admin.new.teams")} value={String(selected.teams_count)} /><Fact label={t("admin.new.matches")} value={String(selected.matches_count)} /></div>{selected.cleanup_state?.ok ? <div className="ops-info"><CheckCircle2 size={15} /><span>{t("admin.new.alreadyCleaned")}</span></div> : null}</> : <div className="ops-detail-empty"><Activity size={22} /><strong>{detailError || t("admin.new.selectPreprodTitle")}</strong><span>{selectedMarker ? t("admin.new.preprodDirectLookupCopy") : t("admin.new.selectPreprodCopy")}</span>{detailError ? <button className="ops-button ops-button-secondary" type="button" onClick={() => { if (selectedMarker) void platformApiRequest<PlatformAdminPreprodTestRun>(`/admin/preprod-test-runs/${encodeURIComponent(selectedMarker)}`).then(setSelectedDetail).catch((error: unknown) => setDetailError(platformApiMessage(error, t("admin.new.preprodDetailLoadFailed")))); }}>{t("common.retry")}</button> : null}</div>}
        <div className="ops-preprod-cleanup-actions"><button className="ops-button ops-button-danger" data-testid="admin-preprod-preview-selected" type="button" disabled={!selected || !isSuperadmin || previewLoading} onClick={() => selected && void requestPreview({ scope: "marker", marker: selected.marker })}><Trash2 size={15} />{previewLoading && previewScope?.scope === "marker" ? t("common.loading") : t("admin.new.previewSelectedCleanup")}</button><button className="ops-button ops-button-danger" data-testid="admin-preprod-preview-all" type="button" disabled={!total || !isSuperadmin || previewLoading} onClick={() => void requestPreview({ scope: "all" })}><Trash2 size={15} />{previewLoading && previewScope?.scope === "all" ? t("common.loading") : t("admin.new.previewAllCleanup")}</button></div>
        {previewError ? <div className="ops-feedback ops-feedback-error" role="alert">{previewError}</div> : null}{cleanupMessage ? <div className="ops-feedback ops-feedback-success" aria-live="polite">{cleanupMessage}</div> : null}{cleanupError ? <div className="ops-feedback ops-feedback-error" role="alert">{cleanupError}</div> : null}
      </aside>
    </div>
    {preview && previewScope ? <PreprodCleanupDialog preview={preview} scope={previewScope} isSuperadmin={isSuperadmin} confirmation={confirmation} note={note} busy={cleanupBusy} error={cleanupError} onConfirmation={setConfirmation} onNote={setNote} onCancel={() => { setPreview(null); setPreviewScope(null); }} onConfirm={() => void cleanup()} /> : null}
  </section>;
}

function PreprodCleanupDialog({ preview, scope, isSuperadmin, confirmation, note, busy, error, onConfirmation, onNote, onCancel, onConfirm }: {
  preview: PlatformAdminPreprodCleanupPreview; scope: CleanupScope; isSuperadmin: boolean; confirmation: string; note: string; busy: boolean; error: string; onConfirmation: (value: string) => void; onNote: (value: string) => void; onCancel: () => void; onConfirm: () => void;
}) {
  const { t } = useI18n();
  const dialogRef = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) dialog.showModal();
    return () => { if (dialog?.open) dialog.close(); };
  }, []);
  const expected = cleanupConfirmWord(scope);
  const ready = preview.capabilities.can_cleanup && isSuperadmin && confirmation === expected && note.trim().length >= 3 && note.trim().length <= 500 && !busy;
  return <dialog className="ops-confirm-dialog" data-testid="admin-preprod-cleanup-preview" ref={dialogRef} onCancel={(event) => { event.preventDefault(); if (!busy) onCancel(); }} onClose={onCancel}>
    <div className="ops-confirm-dialog-content"><span className="ops-kicker">{t("admin.new.preprodCleanupTitle")}</span><h2>{scope.scope === "all" ? t("admin.new.previewAllTitle") : t("admin.new.previewSelectedTitle", { marker: scope.marker })}</h2><p>{t("admin.new.preprodCleanupPreviewWarning")}</p>
      <div className="ops-cleanup-preview-counts">{previewCountRows(preview, t).map(([label, count]) => <Fact key={label} label={label} value={count.toLocaleString("ru-RU")} />)}</div>
      <section className="ops-detail-section"><strong>{t("admin.new.affectedRuns")}</strong><ul className="ops-cleanup-markers">{(preview.markers?.length ? preview.markers : scope.scope === "marker" ? [scope.marker] : []).map((marker) => <li key={marker}><code>{marker}</code></li>)}</ul>{scope.scope === "all" && !preview.markers?.length ? <p>{t("admin.new.affectedMarkersUnavailable")}</p> : null}</section>
      {!preview.capabilities.can_cleanup ? <div className="ops-feedback ops-feedback-error" role="status">{t("admin.new.preprodCleanupBlocked")}</div> : null}
      <label className="ops-field"><span>{t("admin.new.preprodConfirmExact", { value: expected })}</span><input data-testid="admin-preprod-cleanup-confirm" autoComplete="off" disabled={!preview.capabilities.can_cleanup || !isSuperadmin || busy} value={confirmation} onChange={(event) => onConfirmation(event.target.value)} /></label>
      <label className="ops-field"><span>{t("admin.new.reason")}</span><textarea data-testid="admin-preprod-cleanup-note" maxLength={500} disabled={busy} value={note} onChange={(event) => onNote(event.target.value)} /></label>
      {error ? <div className="ops-feedback ops-feedback-error" role="alert">{error}</div> : null}
      <div className="ops-action-row"><button className="ops-button ops-button-secondary" type="button" disabled={busy} onClick={onCancel}>{t("common.cancel")}</button><button className="ops-button ops-button-danger" data-testid="admin-preprod-cleanup-confirm-button" type="button" disabled={!ready} onClick={onConfirm}><Trash2 size={15} />{busy ? t("common.saving") : t("admin.new.confirmPreprodCleanup")}</button></div>
    </div>
  </dialog>;
}

function Fact({ label, value }: { label: string; value: string }) { return <div className="ops-fact"><span>{label}</span><strong>{value}</strong></div>; }
function previewCountRows(preview: PlatformAdminPreprodCleanupPreview, t: (key: string) => string): [string, number][] { return [
  [t("admin.new.preprodRuns"), preview.runs_count], [t("admin.new.generatedUsers"), preview.users_count], [t("admin.new.generatedTournaments"), preview.tournaments_count], [t("admin.new.participants"), preview.participants_count], [t("admin.new.activeParticipants"), preview.active_participants_count], [t("admin.new.teams"), preview.teams_count], [t("admin.new.teamMembers"), preview.team_members_count], [t("admin.new.matches"), preview.matches_count], [t("admin.new.audit"), preview.audit_logs_count]
]; }
function cleanupConfirmWord(scope: CleanupScope): string { return scope.scope === "all" ? "DELETE_ALL_PREPROD_TEST_DATA" : "DELETE_TEST_DATA"; }
function preprodTone(status: string): string { return status === "passed" || status === "cleaned" ? "success" : status === "failed" ? "danger" : "info"; }
function preprodLabel(status: string, t: (key: string) => string): string { return ({ running: t("admin.new.preprodRunning"), passed: t("admin.new.preprodPassed"), failed: t("admin.new.preprodFailed"), cleaned: t("admin.new.preprodCleaned") } as Record<string, string>)[status] ?? status; }
function preprodCleanupError(code: string | null, error: unknown, t: (key: string, params?: Record<string, string | number | null | undefined>) => string): string {
  if (code === "manual_test_fixture_requires_fixture_cleanup") return t("admin.new.preprodFixtureBlocked");
  if (code === "preprod_run_active") return t("admin.new.preprodRunActive");
  if (code === "preprod_run_already_cleaned") return t("admin.new.preprodAlreadyCleaned");
  if (code === "preprod_cleanup_scope_changed") return t("admin.new.preprodScopeChanged");
  if (code === "preprod_inventory_incomplete") return t("admin.new.preprodInventoryIncomplete");
  if (code === "preprod_user_memberships_outside_scope") return t("admin.new.preprodMembershipOutsideScope");
  if (code === "media_cleanup_required") return t("admin.new.preprodMediaPending");
  return platformApiMessage(error, t("admin.new.preprodCleanupFailed"));
}
