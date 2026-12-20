"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronLeft, ChevronRight, Search, Shield, UserPlus, UserRound, X } from "lucide-react";
import { useI18n } from "@/components/i18n-provider";
import { PlatformApiError, platformApiMessage, platformApiPageRequest, platformApiRequest } from "@/lib/platform-api";
import type { PlatformAdminTournamentParticipant, PlatformAdminTournamentParticipantsPage, PlatformUser } from "@/lib/platform-types";

const participantPageSize = 25;
const userCandidatePageSize = 10;

export function AdminTournamentParticipants({ slug, selectedParticipantId, formatDate, enumLabel, refreshKey, onSelectParticipant, onOpenUser }: {
  slug: string;
  selectedParticipantId: string | null;
  formatDate: (value: string) => string;
  enumLabel: (value: string | null | undefined) => string;
  refreshKey: number;
  onSelectParticipant: (id: string | null) => void;
  onOpenUser: (id: string) => void;
}) {
  const { t } = useI18n();
  const [page, setPage] = useState<PlatformAdminTournamentParticipantsPage | null>(null);
  const [selectedDetail, setSelectedDetail] = useState<PlatformAdminTournamentParticipant | null>(null);
  const [search, setSearch] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [selectedStatus, setSelectedStatus] = useState("");
  const [reason, setReason] = useState("");
  const [mutationBusy, setMutationBusy] = useState(false);
  const [mutationError, setMutationError] = useState("");
  const [mutationMessage, setMutationMessage] = useState("");
  const [removeTarget, setRemoveTarget] = useState<PlatformAdminTournamentParticipant | null>(null);
  const [userSearch, setUserSearch] = useState("");
  const [debouncedUserSearch, setDebouncedUserSearch] = useState("");
  const [userCandidates, setUserCandidates] = useState<PlatformUser[]>([]);
  const [userCandidatesTotal, setUserCandidatesTotal] = useState(0);
  const [userCandidatesHasMore, setUserCandidatesHasMore] = useState(false);
  const [loadingMoreUsers, setLoadingMoreUsers] = useState(false);
  const [selectedUserId, setSelectedUserId] = useState("");
  const [addNote, setAddNote] = useState("");
  const [adding, setAdding] = useState(false);
  const [addError, setAddError] = useState("");
  const [addMessage, setAddMessage] = useState("");
  const requestGeneration = useRef(0);
  const requestController = useRef<AbortController | null>(null);
  const detailGeneration = useRef(0);
  const detailController = useRef<AbortController | null>(null);
  const userGeneration = useRef(0);
  const userController = useRef<AbortController | null>(null);
  const selected = page?.items.find((item) => item.id === selectedParticipantId) ?? (selectedDetail?.id === selectedParticipantId ? selectedDetail : null);

  const loadPage = useCallback(async (nextOffset = 0) => {
    const generation = ++requestGeneration.current;
    requestController.current?.abort();
    const controller = new AbortController();
    requestController.current = controller;
    setLoading(true); setError("");
    const query = new URLSearchParams({ limit: String(participantPageSize), offset: String(nextOffset) });
    if (debouncedSearch.trim()) query.set("search", debouncedSearch.trim());
    if (statusFilter !== "all") query.set("status", statusFilter);
    try {
      const next = await platformApiRequest<PlatformAdminTournamentParticipantsPage>(`/admin/tournaments/${encodeURIComponent(slug)}/participants?${query.toString()}`, { signal: controller.signal });
      if (generation !== requestGeneration.current || controller.signal.aborted) return;
      setPage(next); setOffset(next.offset);
    } catch (requestError) {
      if (generation !== requestGeneration.current || controller.signal.aborted) return;
      setError(platformApiMessage(requestError, t("admin.new.participantsLoadFailed")));
    } finally {
      if (generation === requestGeneration.current) {
        setLoading(false);
        if (requestController.current === controller) requestController.current = null;
      }
    }
  }, [debouncedSearch, slug, statusFilter, t]);

  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedSearch(search), 280);
    return () => window.clearTimeout(timeout);
  }, [search]);
  useEffect(() => { setOffset(0); void loadPage(0); }, [debouncedSearch, loadPage, refreshKey, statusFilter]);

  useEffect(() => {
    if (!selectedParticipantId || page?.items.some((item) => item.id === selectedParticipantId)) {
      setSelectedDetail(null); setMutationError("");
      return;
    }
    const generation = ++detailGeneration.current;
    detailController.current?.abort();
    const controller = new AbortController();
    detailController.current = controller;
    const query = new URLSearchParams({ participant_id: selectedParticipantId, limit: "1", offset: "0" });
    void platformApiRequest<PlatformAdminTournamentParticipantsPage>(`/admin/tournaments/${encodeURIComponent(slug)}/participants?${query.toString()}`, { signal: controller.signal }).then((result) => {
      const item = result.items[0];
      if (generation === detailGeneration.current && !controller.signal.aborted && item?.id === selectedParticipantId) setSelectedDetail(item);
      else if (generation === detailGeneration.current && !controller.signal.aborted) setMutationError(t("admin.new.participantNotFound"));
    }).catch((requestError: unknown) => {
      if (generation === detailGeneration.current && !controller.signal.aborted) setMutationError(platformApiMessage(requestError, t("admin.new.participantDetailLoadFailed")));
    }).finally(() => {
      if (generation === detailGeneration.current && detailController.current === controller) detailController.current = null;
    });
    return () => controller.abort();
  }, [page, selectedParticipantId, slug, t]);

  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedUserSearch(userSearch), 280);
    return () => window.clearTimeout(timeout);
  }, [userSearch]);

  useEffect(() => {
    const generation = ++userGeneration.current;
    userController.current?.abort();
    userController.current = null;
    setUserCandidates([]); setUserCandidatesTotal(0); setUserCandidatesHasMore(false); setSelectedUserId(""); setLoadingMoreUsers(false);
    if (!debouncedUserSearch.trim()) return;
    const controller = new AbortController();
    userController.current = controller;
    const query = new URLSearchParams({ search: debouncedUserSearch.trim(), limit: String(userCandidatePageSize), offset: "0" });
    void platformApiPageRequest<PlatformUser>(`/admin/users?${query.toString()}`, { signal: controller.signal }).then((result) => {
      if (generation !== userGeneration.current || controller.signal.aborted) return;
      setUserCandidates(result.items); setUserCandidatesTotal(result.total); setUserCandidatesHasMore(result.hasMore);
    }).catch((requestError: unknown) => {
      if (generation === userGeneration.current && !controller.signal.aborted) setAddError(platformApiMessage(requestError, t("admin.new.userSearchFailed")));
    }).finally(() => {
      if (generation === userGeneration.current && userController.current === controller) userController.current = null;
    });
    return () => controller.abort();
  }, [debouncedUserSearch, t]);

  async function loadMoreUsers() {
    if (!debouncedUserSearch.trim() || userSearch.trim() !== debouncedUserSearch.trim() || !userCandidatesHasMore || loadingMoreUsers) return;
    const generation = ++userGeneration.current;
    userController.current?.abort();
    const controller = new AbortController();
    userController.current = controller;
    const query = new URLSearchParams({ search: debouncedUserSearch.trim(), limit: String(userCandidatePageSize), offset: String(userCandidates.length) });
    setLoadingMoreUsers(true); setAddError("");
    try {
      const result = await platformApiPageRequest<PlatformUser>(`/admin/users?${query.toString()}`, { signal: controller.signal });
      if (generation !== userGeneration.current || controller.signal.aborted) return;
      setUserCandidates((current) => [...current, ...result.items.filter((item) => !current.some((existing) => existing.id === item.id))]);
      setUserCandidatesTotal(result.total); setUserCandidatesHasMore(result.hasMore);
    } catch (requestError) {
      if (generation === userGeneration.current && !controller.signal.aborted) setAddError(platformApiMessage(requestError, t("admin.new.userSearchFailed")));
    } finally {
      if (generation === userGeneration.current) {
        setLoadingMoreUsers(false);
        if (userController.current === controller) userController.current = null;
      }
    }
  }

  useEffect(() => {
    setPage(null); setSelectedDetail(null); setSelectedStatus(""); setReason(""); setMutationError(""); setMutationMessage("");
    setUserSearch(""); setUserCandidates([]); setSelectedUserId(""); setAddNote(""); setAddError(""); setAddMessage(""); setRemoveTarget(null);
  }, [slug]);

  useEffect(() => {
    setSelectedStatus(selected?.status ?? ""); setReason(selected?.moderation_note ?? "");
  }, [selected?.id]);

  async function addParticipant() {
    if (!page?.capabilities.can_add || !selectedUserId || addNote.trim().length < 3 || adding) return;
    const user = userCandidates.find((candidate) => candidate.id === selectedUserId);
    if (user?.tournament_banned) return;
    setAdding(true); setAddError(""); setAddMessage("");
    try {
      const created = await platformApiRequest<PlatformAdminTournamentParticipant>(`/admin/tournaments/${encodeURIComponent(slug)}/participants`, {
        method: "POST",
        body: JSON.stringify({ user_id: selectedUserId, entry_type: "solo", team_name: null, note: addNote.trim() })
      });
      setAddMessage(t("admin.new.participantAdded", { name: created.display_name }));
      setAddNote(""); setSelectedUserId(""); setUserSearch(""); setUserCandidates([]); setUserCandidatesTotal(0); setUserCandidatesHasMore(false);
      await loadPage(0);
      onSelectParticipant(created.id);
    } catch (requestError) {
      setAddError(platformApiMessage(requestError, t("admin.new.participantAddFailed")));
    } finally { setAdding(false); }
  }

  async function saveStatus() {
    if (!selected || !selected.capabilities.can_change_status || !selectedStatus || selectedStatus === selected.status || reason.trim().length < 3 || mutationBusy) return;
    setMutationBusy(true); setMutationError(""); setMutationMessage("");
    try {
      const updated = await platformApiRequest<PlatformAdminTournamentParticipant>(`/admin/tournaments/${encodeURIComponent(slug)}/participants/${encodeURIComponent(selected.id)}`, {
        method: "PATCH",
        body: JSON.stringify({ status: selectedStatus, moderation_note: reason.trim() })
      });
      setSelectedDetail(updated); setMutationMessage(t("admin.new.participantStatusSaved", { name: updated.display_name }));
      await loadPage(offset);
    } catch (requestError) {
      setMutationError(platformApiMessage(requestError, t("admin.new.participantStatusFailed")));
      if (requestError instanceof PlatformApiError && requestError.status === 409) void loadPage(offset);
    } finally { setMutationBusy(false); }
  }

  async function removeParticipant() {
    if (!removeTarget || !removeTarget.capabilities.can_remove || reason.trim().length < 3 || mutationBusy) return;
    setMutationBusy(true); setMutationError(""); setMutationMessage("");
    try {
      const updated = await platformApiRequest<PlatformAdminTournamentParticipant>(`/admin/tournaments/${encodeURIComponent(slug)}/participants/${encodeURIComponent(removeTarget.id)}`, {
        method: "DELETE",
        body: JSON.stringify({ note: reason.trim() })
      });
      setRemoveTarget(null); setSelectedDetail(updated); setSelectedStatus(updated.status); setReason(updated.moderation_note ?? ""); setMutationMessage(t("admin.new.participantRemoved", { name: updated.display_name }));
      await loadPage(offset);
    } catch (requestError) {
      setMutationError(platformApiMessage(requestError, t("admin.new.participantRemoveFailed")));
      if (requestError instanceof PlatformApiError && requestError.status === 409) void loadPage(offset);
    } finally { setMutationBusy(false); }
  }

  const currentPage = Math.floor(offset / participantPageSize) + 1;
  const pageCount = Math.max(1, Math.ceil((page?.total ?? 0) / participantPageSize));
  return <div className="ops-detail-content ops-participant-admin" data-testid="admin-participants-panel" aria-busy={loading || mutationBusy}>
    <div className="ops-section-heading"><div><span className="ops-kicker">{t("admin.new.participants")}</span><h3>{t("admin.new.participantsTitle")}</h3></div><strong>{(page?.total ?? 0).toLocaleString("ru-RU")}</strong></div>
    <div className="ops-toolbar ops-participants-toolbar"><label className="ops-search"><Search size={16} /><input data-testid="admin-participant-search" maxLength={120} value={search} placeholder={t("admin.new.participantSearchPlaceholder")} onChange={(event) => setSearch(event.target.value)} /></label><label className="ops-filter"><span>{t("admin.new.participantStatus")}</span><select data-testid="admin-participant-status-filter" value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}><option value="all">{t("admin.new.allStatuses")}</option>{["registered", "confirmed", "checked_in", "withdrawn", "disqualified"].map((value) => <option key={value} value={value}>{enumLabel(value)}</option>)}</select></label><span className="ops-toolbar-count">{loading ? t("common.loading") : t("admin.new.shownOf", { shown: page?.items.length ?? 0, total: page?.total ?? 0 })}</span></div>
    {error ? <div className="ops-feedback ops-feedback-error" role="alert">{error}<button className="ops-text-button" type="button" onClick={() => void loadPage(offset)}>{t("common.retry")}</button></div> : null}
    <div className="ops-table-wrap"><table className="ops-table ops-participant-table"><thead><tr><th>{t("admin.new.userColumn")}</th><th>{t("admin.new.participantStatus")}</th><th>{t("admin.new.tournamentParticipation")}</th><th>{t("admin.new.createdColumn")}</th></tr></thead><tbody>
      {page?.items.map((participant) => <tr key={participant.id} data-testid={`admin-participant-${participant.id}`} className={selectedParticipantId === participant.id ? "is-selected" : ""} aria-current={selectedParticipantId === participant.id ? "true" : undefined}><td><button className="ops-record" type="button" onClick={() => onSelectParticipant(participant.id)}><span className="ops-avatar">{participant.display_name.slice(0, 2).toUpperCase()}</span><span><strong>{participant.display_name}</strong><small>{participant.user_id}</small></span></button></td><td><span className="ops-status ops-status-info">{enumLabel(participant.status)}</span></td><td><span className={participant.tournament_participation_ban?.active ? "ops-status ops-status-danger" : "ops-status ops-status-success"}>{participant.tournament_participation_ban?.active ? t("admin.new.participationBanned") : t("admin.new.participationAllowed")}</span></td><td className="ops-table-date">{formatDate(participant.created_at)}</td></tr>)}
    </tbody></table></div>
    {!loading && page?.items.length === 0 ? <div className="ops-empty-inline"><UserRound size={17} />{t("admin.new.noParticipants")}</div> : null}
    {page && page.total > participantPageSize ? <div className="ops-pagination" aria-label={t("admin.new.pagination")}><button className="ops-button ops-button-secondary" type="button" disabled={loading || offset === 0} onClick={() => void loadPage(Math.max(0, offset - participantPageSize))}><ChevronLeft size={15} />{t("common.previous")}</button><span>{t("admin.new.pageOf", { page: currentPage, pages: pageCount })}</span><button className="ops-button ops-button-secondary" type="button" disabled={loading || !page.has_more} onClick={() => void loadPage(offset + participantPageSize)}>{t("common.next")}<ChevronRight size={15} /></button></div> : null}
    {page?.capabilities.can_add ? <section className="ops-participant-add"><h4>{t("admin.new.addParticipant")}</h4><label className="ops-field"><span>{t("admin.new.searchExistingUser")}</span><input data-testid="admin-participant-user-search" value={userSearch} maxLength={120} onChange={(event) => { setUserSearch(event.target.value); setAddError(""); }} /></label>{userCandidatesTotal > 0 ? <small aria-live="polite">{t("admin.new.userPickerResults", { count: userCandidatesTotal, shown: userCandidates.length })}</small> : null}{userCandidates.length ? <label className="ops-field"><span>{t("admin.new.selectUser")}</span><select data-testid="admin-participant-user-select" value={selectedUserId} onChange={(event) => setSelectedUserId(event.target.value)}><option value="">{t("admin.new.selectUser")}</option>{userCandidates.map((candidate) => <option key={candidate.id} value={candidate.id}>{candidate.display_name} · {candidate.id}{candidate.tournament_banned ? ` · ${t("admin.new.participationBanned")}` : ""}</option>)}</select></label> : null}{userCandidatesHasMore ? <button className="ops-button ops-button-secondary" data-testid="admin-participant-user-more" type="button" disabled={loadingMoreUsers || userSearch.trim() !== debouncedUserSearch.trim()} onClick={() => void loadMoreUsers()}>{loadingMoreUsers ? t("common.loading") : t("admin.new.userPickerLoadMore")}</button> : null}{selectedUserId && userCandidates.find((candidate) => candidate.id === selectedUserId)?.tournament_banned ? <div className="ops-feedback ops-feedback-error" role="status">{t("admin.new.cannotAddBannedUser")}</div> : null}<label className="ops-field"><span>{t("admin.new.reason")}</span><textarea data-testid="admin-participant-add-note" maxLength={1000} value={addNote} onChange={(event) => setAddNote(event.target.value)} /></label>{addError ? <div className="ops-feedback ops-feedback-error" role="alert">{addError}</div> : null}{addMessage ? <div className="ops-feedback ops-feedback-success" aria-live="polite">{addMessage}</div> : null}<button className="ops-button ops-button-primary" data-testid="admin-participant-add" type="button" disabled={!selectedUserId || userCandidates.find((candidate) => candidate.id === selectedUserId)?.tournament_banned || addNote.trim().length < 3 || adding} onClick={() => void addParticipant()}><UserPlus size={15} />{adding ? t("common.saving") : t("admin.new.addParticipant")}</button></section> : page?.capabilities.blocked_reason ? <div className="ops-info"><Shield size={15} />{participantBlockedReason(page.capabilities.blocked_reason_code, t)}</div> : null}
    <section className="ops-participant-detail" data-testid="admin-participant-inspector">{selected ? <><div className="ops-detail-header"><div><button className="ops-mobile-back" type="button" onClick={() => onSelectParticipant(null)}><ChevronLeft size={15} />{t("admin.new.backToList")}</button><span className="ops-kicker">{t("admin.new.participantDetail")}</span><h3>{selected.display_name}</h3><p>{selected.user_id}</p></div><button className="ops-text-button" type="button" onClick={() => onOpenUser(selected.user_id)}>{t("admin.new.openUserNamed", { name: selected.display_name })}<ChevronRight size={14} /></button></div><div className="ops-detail-badges"><span className="ops-status ops-status-info">{enumLabel(selected.status)}</span>{selected.tournament_participation_ban?.active ? <span className="ops-status ops-status-danger">{t("admin.new.participationBanned")}</span> : null}</div>{selected.tournament_participation_ban?.active ? <div className="ops-warning">{t("admin.new.participantBannedWarning")}</div> : null}<label className="ops-field"><span>{t("admin.new.participantStatus")}</span><select data-testid="admin-participant-status-value" value={selectedStatus} disabled={!selected.capabilities.can_change_status || mutationBusy} onChange={(event) => setSelectedStatus(event.target.value)}>{!selected.available_statuses.includes(selected.status) ? <option value={selected.status}>{enumLabel(selected.status)}</option> : null}{selected.available_statuses.map((value) => <option key={value} value={value}>{enumLabel(value)}</option>)}</select></label><ReasonField value={reason} onChange={setReason} testId="admin-participant-status-note" /><div className="ops-action-row"><button className="ops-button ops-button-primary" data-testid="admin-participant-save-status" type="button" disabled={!selected.capabilities.can_change_status || selectedStatus === selected.status || reason.trim().length < 3 || mutationBusy} onClick={() => void saveStatus()}>{mutationBusy ? t("common.saving") : t("admin.new.saveParticipantStatus")}</button><button className="ops-button ops-button-danger" data-testid="admin-participant-remove" type="button" disabled={!selected.capabilities.can_remove || mutationBusy} onClick={() => setRemoveTarget(selected)}>{t("admin.new.removeParticipant")}</button></div>{selected.capabilities.blocked_reason ? <div className="ops-info">{participantBlockedReason(selected.capabilities.blocked_reason_code, t)}</div> : null}</> : <div className="ops-detail-empty"><UserRound size={20} /><strong>{selectedParticipantId && mutationError ? mutationError : t("admin.new.selectParticipantTitle")}</strong><span>{t("admin.new.selectParticipantCopy")}</span></div>}{mutationError ? <div className="ops-feedback ops-feedback-error" role="alert">{mutationError}</div> : null}{mutationMessage ? <div className="ops-feedback ops-feedback-success" aria-live="polite">{mutationMessage}</div> : null}</section>
    {removeTarget ? <RemoveParticipantDialog participant={removeTarget} reason={reason} busy={mutationBusy} onReason={setReason} onCancel={() => setRemoveTarget(null)} onConfirm={() => void removeParticipant()} /> : null}
  </div>;
}

function RemoveParticipantDialog({ participant, reason, busy, onReason, onCancel, onConfirm }: { participant: PlatformAdminTournamentParticipant; reason: string; busy: boolean; onReason: (value: string) => void; onCancel: () => void; onConfirm: () => void }) {
  const { t } = useI18n();
  const dialogRef = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) dialog.showModal();
    return () => { if (dialog?.open) dialog.close(); };
  }, []);
  return <dialog className="ops-confirm-dialog" data-testid="admin-participant-remove-confirmation" ref={dialogRef} onCancel={(event) => { event.preventDefault(); onCancel(); }} onClose={onCancel}><div className="ops-confirm-dialog-content"><span className="ops-kicker">{t("admin.new.participants")}</span><h3>{t("admin.new.removeParticipantConfirmTitle")}</h3><p>{t("admin.new.removeParticipantConfirmCopy", { name: participant.display_name })}</p><label className="ops-field"><span>{t("admin.new.reason")}</span><textarea autoFocus maxLength={1000} value={reason} onChange={(event) => onReason(event.target.value)} /></label><div className="ops-action-row"><button className="ops-button ops-button-secondary" type="button" disabled={busy} onClick={onCancel}>{t("common.cancel")}</button><button className="ops-button ops-button-danger" type="button" disabled={busy || reason.trim().length < 3} onClick={onConfirm}>{busy ? t("common.saving") : t("admin.new.removeParticipant")}</button></div></div></dialog>;
}

function ReasonField({ value, onChange, testId }: { value: string; onChange: (value: string) => void; testId: string }) { const { t } = useI18n(); return <label className="ops-field"><span>{t("admin.new.reason")}</span><textarea data-testid={testId} maxLength={1000} value={value} onChange={(event) => onChange(event.target.value)} /></label>; }

function participantBlockedReason(code: string | null | undefined, t: (key: string) => string): string {
  if (code === "tournament_terminal") return t("admin.new.blockParticipantTerminal");
  if (code === "global_tournament_ban") return t("admin.new.blockParticipantBanned");
  if (code === "no_available_status") return t("admin.new.blockParticipantUnavailable");
  if (code === "locked_roster") return t("admin.new.blockParticipantLockedRoster");
  if (code === "matches_exist") return t("admin.new.blockParticipantMatches");
  if (code === "registration_closed") return t("admin.new.blockParticipantRegistrationClosed");
  return t("admin.new.blockParticipantUnavailable");
}
