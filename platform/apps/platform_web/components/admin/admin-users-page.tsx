"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, ChevronLeft, ChevronRight, Search, Shield, Trash2, UserCog, UserRound } from "lucide-react";
import { useI18n } from "@/components/i18n-provider";
import { PlatformApiError, platformApiMessage, platformApiPageRequest, platformApiRequest } from "@/lib/platform-api";
import type { PlatformAdminTournamentBanReference as ParticipationReference, PlatformAdminTournamentBanState as TournamentBanState, PlatformUser } from "@/lib/platform-types";

const userPageSize = 25;
type UserFilters = { search: string; status: string; role: string; tournamentBanned: string };

export function AdminUsersPage({ currentUser, selectedUserId, formatDate, refreshKey, onSelect, onOpenParticipant, onAfterMutation }: {
  currentUser: PlatformUser;
  selectedUserId: string | null;
  formatDate: (value: string) => string;
  refreshKey: number;
  onSelect: (id: string | null) => void;
  onOpenParticipant: (slug: string, participantId: string) => void;
  onAfterMutation: () => void;
}) {
  const { enumLabel, t } = useI18n();
  const [users, setUsers] = useState<PlatformUser[]>([]);
  const [selectedDetail, setSelectedDetail] = useState<PlatformUser | null>(null);
  const [search, setSearch] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [stateFilter, setStateFilter] = useState("all");
  const [roleFilter, setRoleFilter] = useState("all");
  const [banFilter, setBanFilter] = useState("all");
  const [offset, setOffset] = useState(0);
  const [total, setTotal] = useState(0);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [isDetailLoading, setIsDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const requestGeneration = useRef(0);
  const requestController = useRef<AbortController | null>(null);
  const detailGeneration = useRef(0);
  const detailController = useRef<AbortController | null>(null);
  const selected = users.find((user) => user.id === selectedUserId) ?? (selectedDetail?.id === selectedUserId ? selectedDetail : null);

  const loadPage = useCallback(async (nextOffset = 0) => {
    const generation = ++requestGeneration.current;
    requestController.current?.abort();
    const controller = new AbortController();
    requestController.current = controller;
    setIsLoading(true);
    setLoadError("");
    try {
      const query = new URLSearchParams({ limit: String(userPageSize), offset: String(nextOffset) });
      if (debouncedSearch.trim()) query.set("search", debouncedSearch.trim());
      if (stateFilter !== "all") query.set("status", stateFilter);
      if (roleFilter !== "all") query.set("role", roleFilter);
      if (banFilter !== "all") query.set("tournament_banned", banFilter === "banned" ? "true" : "false");
      const page = await platformApiPageRequest<PlatformUser>(`/admin/users?${query.toString()}`, { signal: controller.signal });
      if (generation !== requestGeneration.current || controller.signal.aborted) return;
      setUsers(page.items);
      setTotal(page.total);
      setOffset(page.offset);
    } catch (error) {
      if (generation !== requestGeneration.current || controller.signal.aborted) return;
      setLoadError(platformApiMessage(error, t("admin.new.usersLoadFailed")));
    } finally {
      if (generation === requestGeneration.current) {
        setIsLoading(false);
        if (requestController.current === controller) requestController.current = null;
      }
    }
  }, [banFilter, debouncedSearch, roleFilter, stateFilter, t]);

  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedSearch(search), 280);
    return () => window.clearTimeout(timeout);
  }, [search]);

  useEffect(() => {
    setOffset(0);
    void loadPage(0);
  }, [banFilter, debouncedSearch, loadPage, refreshKey, roleFilter, stateFilter]);

  useEffect(() => {
    if (!selectedUserId || users.some((user) => user.id === selectedUserId)) {
      setSelectedDetail(null);
      setDetailError("");
      return;
    }
    const generation = ++detailGeneration.current;
    detailController.current?.abort();
    const controller = new AbortController();
    detailController.current = controller;
    setIsDetailLoading(true);
    setDetailError("");
    void platformApiRequest<PlatformUser>(`/admin/users/${encodeURIComponent(selectedUserId)}`, { signal: controller.signal }).then((user) => {
      if (generation === detailGeneration.current && !controller.signal.aborted && user.id === selectedUserId) setSelectedDetail(user);
    }).catch((error: unknown) => {
      if (generation === detailGeneration.current && !controller.signal.aborted) setDetailError(platformApiMessage(error, t("admin.new.userDetailLoadFailed")));
    }).finally(() => {
      if (generation === detailGeneration.current) {
        setIsDetailLoading(false);
        if (detailController.current === controller) detailController.current = null;
      }
    });
    return () => controller.abort();
  }, [selectedUserId, t, users]);

  const pages = Math.max(1, Math.ceil(total / userPageSize));
  const currentPage = Math.floor(offset / userPageSize) + 1;

  function updateUser(updated: PlatformUser) {
    setUsers((current) => current.map((user) => user.id === updated.id ? updated : user));
    setSelectedDetail(updated);
    onAfterMutation();
  }

  function deleteUserFromList(id: string) {
    setUsers((current) => current.filter((user) => user.id !== id));
    setTotal((value) => Math.max(0, value - 1));
    onSelect(null);
    setSelectedDetail(null);
    onAfterMutation();
    void loadPage(Math.max(0, offset - (users.length === 1 && offset > 0 ? userPageSize : 0)));
  }

  return <section className="ops-page" data-testid="admin-users-page">
    <div className="ops-page-title-row"><div><span className="ops-kicker">{t("admin.new.users")}</span><h1>{t("admin.new.usersTitle")}</h1><p>{t("admin.new.usersCopy")}</p></div><div className="ops-page-count"><strong>{total.toLocaleString("ru-RU")}</strong><span>{t("admin.new.usersCount")}</span></div></div>
    <div className="ops-toolbar ops-users-toolbar">
      <label className="ops-search"><Search size={17} /><input data-testid="admin-user-search" maxLength={120} value={search} placeholder={t("admin.new.userSearchPlaceholder")} onChange={(event) => setSearch(event.target.value)} /></label>
      <label className="ops-filter"><span>{t("admin.new.accountState")}</span><select data-testid="admin-user-status-filter" value={stateFilter} onChange={(event) => setStateFilter(event.target.value)}><option value="all">{t("admin.new.allStates")}</option><option value="active">{enumLabel("active")}</option><option value="disabled">{enumLabel("disabled")}</option></select></label>
      <label className="ops-filter"><span>{t("admin.new.accessRole")}</span><select data-testid="admin-user-role-filter" value={roleFilter} onChange={(event) => setRoleFilter(event.target.value)}><option value="all">{t("admin.new.allRoles")}</option><option value="admin">{t("common.admin")}</option><option value="superadmin">{t("common.superadmin")}</option></select></label>
      <label className="ops-filter"><span>{t("admin.new.tournamentParticipation")}</span><select data-testid="admin-user-ban-filter" value={banFilter} onChange={(event) => setBanFilter(event.target.value)}><option value="all">{t("admin.new.allParticipationStates")}</option><option value="banned">{t("admin.new.participationBanned")}</option><option value="allowed">{t("admin.new.participationAllowed")}</option></select></label>
      <span className="ops-toolbar-count">{isLoading ? t("common.loading") : t("admin.new.shownOf", { shown: users.length, total })}</span>
    </div>
    <div className="ops-list-detail">
      <section className="ops-panel ops-list-panel" aria-busy={isLoading}>
        <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>{t("admin.new.userColumn")}</th><th>{t("admin.new.readinessColumn")}</th><th>{t("admin.new.accessColumn")}</th><th>{t("admin.new.createdColumn")}</th><th><span className="sr-only">{t("common.view")}</span></th></tr></thead><tbody>
          {users.map((user) => <UserRow key={user.id} user={user} selected={user.id === selectedUserId} formatDate={formatDate} enumLabel={enumLabel} onSelect={onSelect} />)}
        </tbody></table></div>
        {loadError ? <div className="ops-feedback ops-feedback-error" data-testid="admin-users-page-error" role="alert"><span>{loadError}</span><button className="ops-button ops-button-secondary" type="button" onClick={() => void loadPage(offset)}>{t("common.retry")}</button></div> : null}
        {!isLoading && !loadError && users.length === 0 ? <div className="ops-empty-inline"><UserRound size={18} /><span>{t("admin.new.noUsers")}</span></div> : null}
        {total > userPageSize ? <div className="ops-pagination" aria-label={t("admin.new.pagination")}><button className="ops-button ops-button-secondary" type="button" disabled={isLoading || offset === 0} onClick={() => void loadPage(Math.max(0, offset - userPageSize))}><ChevronLeft size={15} />{t("common.previous")}</button><span>{t("admin.new.pageOf", { page: currentPage, pages })}</span><button className="ops-button ops-button-secondary" type="button" disabled={isLoading || offset + users.length >= total} onClick={() => void loadPage(offset + userPageSize)}>{t("common.next")}<ChevronRight size={15} /></button></div> : null}
      </section>
      <UserDetail user={selected} isLoading={isDetailLoading} loadError={detailError} currentUser={currentUser} formatDate={formatDate} onUpdate={updateUser} onDelete={deleteUserFromList} onOpenParticipant={onOpenParticipant} onBackToList={() => onSelect(null)} />
    </div>
  </section>;
}

function UserRow({ user, selected, formatDate, enumLabel, onSelect }: { user: PlatformUser; selected: boolean; formatDate: (value: string) => string; enumLabel: (value: string | null | undefined) => string; onSelect: (id: string) => void }) {
  const { t } = useI18n();
  const readiness = Boolean(user.steam_linked);
  return <tr className={selected ? "is-selected" : ""} data-testid={`admin-user-${user.id}`} aria-current={selected ? "true" : undefined}>
    <td><button className="ops-record" type="button" aria-label={t("admin.new.selectUserNamed", { name: user.display_name })} onClick={() => onSelect(user.id)}><span className="ops-avatar">{user.display_name.slice(0, 2).toUpperCase()}</span><span><strong>{user.display_name}</strong><small>{user.email ?? user.id}</small></span></button></td>
    <td><span className={readiness ? "ops-status ops-status-success" : "ops-status ops-status-muted"}>{readiness ? <CheckCircle2 size={13} /> : null}{readiness ? t("admin.new.identityLinked") : t("admin.new.identityMissing")}</span><small className="ops-table-subtext">{user.steam_linked ? t("admin.new.steamLinked") : t("admin.new.steamNotLinked")}</small></td>
    <td><div className="ops-chip-list">{user.roles.length ? user.roles.map((role) => <span className="ops-chip" key={role}>{enumLabel(role)}</span>) : <span className="ops-table-subtext">{t("admin.new.noRoles")}</span>}</div><small className="ops-table-subtext">{enumLabel(user.status)}</small><small className="ops-table-subtext">{user.tournament_banned ? t("admin.new.participationBanned") : t("admin.new.participationAllowed")}</small></td>
    <td><span className="ops-table-date">{formatDate(user.created_at)}</span></td>
    <td><button className="ops-row-open" type="button" aria-label={t("admin.new.openUserNamed", { name: user.display_name })} onClick={() => onSelect(user.id)}><ChevronRight size={16} /></button></td>
  </tr>;
}

function UserDetail({ user, isLoading, loadError, currentUser, formatDate, onUpdate, onDelete, onOpenParticipant, onBackToList }: { user: PlatformUser | null; isLoading: boolean; loadError: string; currentUser: PlatformUser; formatDate: (value: string) => string; onUpdate: (user: PlatformUser) => void; onDelete: (id: string) => void; onOpenParticipant: (slug: string, participantId: string) => void; onBackToList: () => void }) {
  const { enumLabel, t } = useI18n();
  const [publicCredits, setPublicCredits] = useState(0);
  const [privateCredits, setPrivateCredits] = useState(0);
  const [note, setNote] = useState("");
  const [roleIntent, setRoleIntent] = useState<"grant" | "revoke" | null>(null);
  const [roleNote, setRoleNote] = useState("");
  const [deleteConfirmation, setDeleteConfirmation] = useState("");
  const [deleteNote, setDeleteNote] = useState("");
  const [isSaving, setIsSaving] = useState(false);
  const [isDeleting, setIsDeleting] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [banState, setBanState] = useState<TournamentBanState | null>(null);
  const [banReason, setBanReason] = useState("");
  const [banConfirmed, setBanConfirmed] = useState(false);
  const [banLoading, setBanLoading] = useState(false);
  const [banBusy, setBanBusy] = useState(false);
  const [banError, setBanError] = useState("");
  const [banMessage, setBanMessage] = useState("");
  const [banRefreshKey, setBanRefreshKey] = useState(0);
  const banGeneration = useRef(0);
  const banController = useRef<AbortController | null>(null);

  useEffect(() => {
    setPublicCredits(user?.public_tournament_credits ?? 0);
    setPrivateCredits(user?.private_tournament_credits ?? 0);
    setNote(""); setRoleNote(""); setRoleIntent(null); setDeleteConfirmation(""); setDeleteNote(""); setMessage(""); setError("");
    setBanState(null); setBanReason(""); setBanConfirmed(false); setBanError(""); setBanMessage(""); setBanRefreshKey((value) => value + 1);
  }, [user?.id]);

  const loadBanState = useCallback(async () => {
    if (!user) return;
    const generation = ++banGeneration.current;
    banController.current?.abort();
    const controller = new AbortController();
    banController.current = controller;
    setBanLoading(true); setBanError(""); setBanConfirmed(false);
    try {
      const state = await platformApiRequest<TournamentBanState>(`/admin/users/${encodeURIComponent(user.id)}/tournament-ban`, { signal: controller.signal });
      if (generation === banGeneration.current && !controller.signal.aborted && state.user_id === user.id) setBanState(state);
    } catch (requestError) {
      if (generation === banGeneration.current && !controller.signal.aborted) setBanError(platformApiMessage(requestError, t("admin.new.banPreviewFailed")));
    } finally {
      if (generation === banGeneration.current) {
        setBanLoading(false);
        if (banController.current === controller) banController.current = null;
      }
    }
  }, [t, user]);

  useEffect(() => {
    if (user) void loadBanState();
    return () => banController.current?.abort();
  }, [loadBanState, user, banRefreshKey]);

  if (!user) return <aside className="ops-detail ops-detail-empty"><UserRound size={22} /><strong>{isLoading ? t("admin.new.loadingUser") : t("admin.new.selectUserTitle")}</strong><span>{loadError || t("admin.new.selectUserCopy")}</span></aside>;

  const inspectedUser = user;
  const isAdmin = inspectedUser.roles.includes("admin");
  const creditsChanged = publicCredits !== (inspectedUser.public_tournament_credits ?? 0) || privateCredits !== (inspectedUser.private_tournament_credits ?? 0);
  const canDelete = currentUser.roles.includes("superadmin") && inspectedUser.id !== currentUser.id && !inspectedUser.roles.includes("superadmin") && deleteConfirmation.trim() === (inspectedUser.email ?? inspectedUser.id) && deleteNote.trim().length >= 3 && !isDeleting;
  const canChangeAdminRole = inspectedUser.capabilities?.can_change_admin_role === true;

  async function saveCredits() {
    if (!creditsChanged || note.trim().length < 3 || isSaving) return;
    setIsSaving(true); setMessage(""); setError("");
    try {
      const updated = await platformApiRequest<PlatformUser>(`/admin/users/${encodeURIComponent(inspectedUser.id)}/tournament-credits`, { method: "PATCH", body: JSON.stringify({ public_tournament_credits: publicCredits, private_tournament_credits: privateCredits, note: note.trim() }) });
      onUpdate(updated); setNote(""); setMessage(t("admin.new.creditsSaved", { name: updated.display_name }));
    } catch (requestError) { setError(platformApiMessage(requestError, t("admin.new.creditsFailed"))); }
    finally { setIsSaving(false); }
  }

  async function changeRole() {
    if (!canChangeAdminRole || !roleIntent || roleNote.trim().length < 3 || isSaving) return;
    setIsSaving(true); setMessage(""); setError("");
    try {
      const updated = await platformApiRequest<PlatformUser>(`/admin/users/${encodeURIComponent(inspectedUser.id)}/admin-role`, { method: "PATCH", body: JSON.stringify({ is_admin: roleIntent === "grant", note: roleNote.trim() }) });
      onUpdate(updated); setRoleIntent(null); setRoleNote(""); setMessage(t("admin.new.roleSaved", { name: updated.display_name }));
    } catch (requestError) { setError(platformApiMessage(requestError, t("admin.new.roleFailed"))); }
    finally { setIsSaving(false); }
  }

  async function deleteUser() {
    if (!canDelete) return;
    setIsDeleting(true); setMessage(""); setError("");
    try {
      await platformApiRequest<void>(`/admin/users/${encodeURIComponent(inspectedUser.id)}`, { method: "DELETE", body: JSON.stringify({ confirmation: deleteConfirmation.trim(), note: deleteNote.trim() }) });
      onDelete(inspectedUser.id);
    } catch (requestError) { setError(platformApiMessage(requestError, t("admin.new.deleteUserFailed"))); setIsDeleting(false); }
  }

  async function changeTournamentBan() {
    if (!banState || !banConfirmed || banReason.trim().length < 3 || banBusy) return;
    setBanBusy(true); setBanError(""); setBanMessage("");
    const nextActive = !banState.active;
    try {
      const updated = await platformApiRequest<TournamentBanState>(`/admin/users/${encodeURIComponent(inspectedUser.id)}/tournament-ban`, {
        method: nextActive ? "POST" : "DELETE",
        body: JSON.stringify({ reason: banReason.trim(), confirmed: true, preview_token: banState.preview_token })
      });
      setBanState(updated); setBanReason(""); setBanConfirmed(false);
      onUpdate({ ...inspectedUser, tournament_banned: updated.active });
      setBanMessage(nextActive
        ? t("admin.new.participationBanSavedWithCounts", { changed: updated.changed_participations, remaining: updated.remaining_participations.length })
        : t("admin.new.participationUnbanSaved"));
    } catch (requestError) {
      if (requestError instanceof PlatformApiError && requestError.code === "tournament_ban_preview_stale") {
        setBanMessage(t("admin.new.banPreviewChanged"));
        setBanRefreshKey((value) => value + 1);
      } else if (requestError instanceof PlatformApiError && (requestError.code === "tournament_ban_already_active" || requestError.code === "tournament_ban_not_active")) {
        setBanError(requestError.code === "tournament_ban_already_active" ? t("admin.new.banAlreadyActive") : t("admin.new.banNotActive"));
        setBanRefreshKey((value) => value + 1);
      } else {
        setBanError(requestError instanceof PlatformApiError && requestError.code === "invalid_tournament_ban_reason"
          ? t("admin.new.reasonRequired")
          : platformApiMessage(requestError, t("admin.new.participationBanFailed")));
      }
    } finally { setBanBusy(false); }
  }

  return <aside className="ops-detail" data-testid="admin-user-inspector">
    <div className="ops-detail-header"><div><button className="ops-mobile-back" type="button" onClick={onBackToList}><ChevronLeft size={15} />{t("admin.new.backToList")}</button><span className="ops-kicker">{t("admin.new.userDetail")}</span><h2>{inspectedUser.display_name}</h2><p>{inspectedUser.email ?? inspectedUser.id}</p></div><span className="ops-avatar ops-avatar-large">{inspectedUser.display_name.slice(0, 2).toUpperCase()}</span></div>
    <div className="ops-detail-badges"><span className={inspectedUser.tournament_banned ? "ops-status ops-status-danger" : "ops-status ops-status-success"}>{inspectedUser.tournament_banned ? t("admin.new.participationBanned") : t("admin.new.participationAllowed")}</span><span className="ops-status ops-status-muted">{enumLabel(inspectedUser.status)}</span>{inspectedUser.roles.map((role) => <span className="ops-chip" key={role}>{role === "admin" ? t("common.admin") : role === "superadmin" ? t("common.superadmin") : role}</span>)}</div>
    <div className="ops-detail-facts"><Fact label={t("admin.new.userCreated")} value={formatDate(inspectedUser.created_at)} /><Fact label={t("admin.new.userSteam")} value={inspectedUser.steam_linked ? t("admin.new.connected") : t("admin.new.notConnected")} /><Fact label={t("admin.new.userPassword")} value={inspectedUser.has_password ? t("admin.new.passwordSet") : t("admin.new.passwordNotSet")} /></div>
    <div className="ops-detail-section"><SectionTitle title={t("admin.new.creditTitle")} copy={t("admin.new.creditCopy")} /><div className="ops-form-grid-two"><NumberField label={t("admin.new.publicCredits")} value={publicCredits} onChange={setPublicCredits} testId="admin-public-credits" /><NumberField label={t("admin.new.privateCredits")} value={privateCredits} onChange={setPrivateCredits} testId="admin-private-credits" /></div><ReasonField value={note} onChange={setNote} testId="admin-user-action-note" /><button className="ops-button ops-button-primary" data-testid="admin-save-credits" type="button" disabled={!creditsChanged || note.trim().length < 3 || isSaving} onClick={() => void saveCredits()}><Shield size={16} />{isSaving ? t("common.saving") : t("admin.new.saveCredits")}</button></div>
    <div className="ops-detail-section" data-testid="admin-tournament-ban">
      <SectionTitle title={t("admin.new.tournamentParticipation")} copy={t("admin.new.tournamentBanCopy")} />
      {banLoading ? <div className="ops-empty-inline" role="status" aria-busy="true">{t("common.loading")}</div> : null}
      {banState ? <>
        <div className="ops-ban-summary"><strong>{banState.active ? t("admin.new.participationBanned") : t("admin.new.participationAllowed")}</strong>{banState.active && banState.reason ? <p>{banState.reason}</p> : null}<span>{t("admin.new.participationCount", { value: banState.active_participation_count })}</span></div>
        {banState.planned_participations.length ? <ParticipationList title={t("admin.new.banWillAffect")} items={banState.planned_participations} onOpenParticipant={onOpenParticipant} /> : null}
        {banState.remaining_participations.length ? <ParticipationList title={t("admin.new.banWillRemain")} items={banState.remaining_participations} onOpenParticipant={onOpenParticipant} /> : null}
        <p className="ops-muted">{banState.active ? t("admin.new.unbanDoesNotRestore") : t("admin.new.banScopeAccountCopy")}</p>
        <ReasonField value={banReason} onChange={(value) => { setBanReason(value); setBanConfirmed(false); }} testId="admin-tournament-ban-reason" />
        <label className="ops-checkbox"><input data-testid="admin-tournament-ban-confirm" type="checkbox" checked={banConfirmed} disabled={!banState.capabilities[banState.active ? "can_unban" : "can_ban"] || !banState.requires_confirmation || banBusy || banLoading} onChange={(event) => setBanConfirmed(event.target.checked)} />{banState.active ? t("admin.new.confirmUnban", { name: inspectedUser.display_name }) : t("admin.new.confirmBan", { name: inspectedUser.display_name, count: banState.active_participation_count })}</label>
        <button className={banState.active ? "ops-button ops-button-secondary" : "ops-button ops-button-danger"} data-testid="admin-tournament-ban-submit" type="button" disabled={!banState.capabilities[banState.active ? "can_unban" : "can_ban"] || !banState.requires_confirmation || !banConfirmed || banReason.trim().length < 3 || banBusy || banLoading} onClick={() => void changeTournamentBan()}>{banBusy ? t("common.saving") : banState.active ? t("admin.new.removeParticipationBan") : t("admin.new.applyParticipationBan")}</button>
        {banState.capabilities.blocked_reason && !banState.active ? <div className="ops-feedback ops-feedback-error" role="status">{banBanReasonLabel(banState.capabilities.blocked_reason_code, t)}</div> : null}
      </> : null}
      {banError ? <div className="ops-feedback ops-feedback-error" role="alert">{banError}<button className="ops-text-button" type="button" disabled={banLoading} onClick={() => setBanRefreshKey((value) => value + 1)}>{t("common.retry")}</button></div> : null}
      {banMessage ? <div className="ops-feedback ops-feedback-success" aria-live="polite">{banMessage}</div> : null}
    </div>
    <div className="ops-detail-section"><SectionTitle title={t("admin.new.accessTitle")} copy={canChangeAdminRole ? t("admin.new.accessSuperadminCopy") : t("admin.new.accessReadonlyCopy")} /><button className={isAdmin ? "ops-button ops-button-danger" : "ops-button ops-button-secondary"} data-testid="admin-toggle-admin-role" type="button" disabled={!canChangeAdminRole || isSaving} onClick={() => { setRoleIntent(isAdmin ? "revoke" : "grant"); setRoleNote(""); }}><UserCog size={16} />{isAdmin ? t("admin.new.revokeAdmin") : t("admin.new.grantAdmin")}</button></div>
    {message ? <div className="ops-feedback ops-feedback-success" aria-live="polite">{message}</div> : null}{error ? <div className="ops-feedback ops-feedback-error" role="alert">{error}</div> : null}
    {roleIntent ? <AdminRoleConfirmation user={inspectedUser} intent={roleIntent} note={roleNote} busy={isSaving} onNote={setRoleNote} onCancel={() => setRoleIntent(null)} onConfirm={() => void changeRole()} /> : null}
    <details className="ops-danger-zone"><summary><Trash2 size={15} />{t("admin.new.deleteUserTitle")}</summary><div className="ops-danger-content"><div className="ops-warning"><AlertTriangle size={16} /><span>{t("admin.new.deleteUserCopy")}</span></div>{user.id === currentUser.id ? <div className="ops-feedback ops-feedback-error">{t("admin.new.deleteSelf")}</div> : null}{user.roles.includes("superadmin") ? <div className="ops-feedback ops-feedback-error">{t("admin.new.deleteSuperadmin")}</div> : null}<label className="ops-field"><span>{t("admin.new.confirmExact")}</span><input data-testid="admin-delete-user-confirmation" maxLength={320} value={deleteConfirmation} onChange={(event) => setDeleteConfirmation(event.target.value)} /><small>{user.email ?? user.id}</small></label><ReasonField value={deleteNote} onChange={setDeleteNote} testId="admin-delete-user-note" /><button className="ops-button ops-button-danger" data-testid="admin-delete-user" type="button" disabled={!canDelete} onClick={() => void deleteUser()}><Trash2 size={16} />{isDeleting ? t("admin.new.deleting") : t("admin.new.deleteUserButton")}</button></div></details>
  </aside>;
}

function AdminRoleConfirmation({ user, intent, note, busy, onNote, onCancel, onConfirm }: { user: PlatformUser; intent: "grant" | "revoke"; note: string; busy: boolean; onNote: (value: string) => void; onCancel: () => void; onConfirm: () => void }) {
  const { t } = useI18n();
  const dialogRef = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (!dialog.open) dialog.showModal();
    return () => { if (dialog.open) dialog.close(); };
  }, []);
  const identity = user.email ?? user.id;
  return <dialog className="ops-confirm-dialog" data-testid="admin-role-confirmation" ref={dialogRef} onCancel={(event) => { event.preventDefault(); onCancel(); }} onClose={onCancel}>
    <div className="ops-confirm-dialog-content"><span className="ops-kicker">{t("admin.new.accessTitle")}</span><h2>{intent === "grant" ? t("admin.new.confirmGrantAdminTitle") : t("admin.new.confirmRevokeAdminTitle")}</h2><p>{t("admin.new.confirmRoleTarget", { name: user.display_name, identity })}</p><label className="ops-field"><span>{t("admin.new.reason")}</span><textarea autoFocus maxLength={1000} value={note} onChange={(event) => onNote(event.target.value)} /></label><div className="ops-action-row"><button className="ops-button ops-button-secondary" type="button" disabled={busy} onClick={onCancel}>{t("common.cancel")}</button><button className="ops-button ops-button-danger" type="button" disabled={busy || note.trim().length < 3} onClick={onConfirm}>{busy ? t("common.saving") : intent === "grant" ? t("admin.new.confirmGrantAdmin") : t("admin.new.confirmRevokeAdmin")}</button></div></div>
  </dialog>;
}

function ParticipationList({ title, items, onOpenParticipant }: { title: string; items: ParticipationReference[]; onOpenParticipant: (slug: string, participantId: string) => void }) {
  const { t } = useI18n();
  return <div className="ops-ban-participations"><h4>{title} · {items.length.toLocaleString("ru-RU")}</h4><ul>{items.map((item) => <li key={`${item.tournament_id}:${item.participant_id}`}><button className="ops-text-button" type="button" onClick={() => onOpenParticipant(item.slug, item.participant_id)}>{item.name}<ChevronRight size={14} /></button><small>{t("admin.new.banParticipationState", { tournament: item.tournament_status, participant: item.participant_status })}</small><small>{banReferenceExplanation(item, t)}</small></li>)}</ul></div>;
}

function banReferenceExplanation(item: ParticipationReference, t: (key: string) => string): string {
  if (item.effect === "retain") {
    if (item.reason === "locked_roster_and_matches") return t("admin.new.banRetainedLockedAndMatches");
    if (item.reason === "locked_roster") return t("admin.new.banRetainedLocked");
    return t("admin.new.banRetainedMatches");
  }
  return t("admin.new.banDisqualified");
}

function banBanReasonLabel(code: string | null | undefined, t: (key: string) => string): string {
  if (code === "ban_already_active") return t("admin.new.blockParticipationBanActive");
  return t("admin.new.blockParticipationBanUnavailable");
}

function Fact({ label, value }: { label: string; value: string }) { return <div className="ops-fact"><span>{label}</span><strong>{value}</strong></div>; }
function SectionTitle({ title, copy }: { title: string; copy: string }) { return <div className="ops-section-title"><h3>{title}</h3><p>{copy}</p></div>; }
function ReasonField({ value, onChange, testId }: { value: string; onChange: (value: string) => void; testId?: string }) { const { t } = useI18n(); return <label className="ops-field"><span>{t("admin.new.reason")}</span><textarea data-testid={testId} maxLength={500} value={value} placeholder={t("admin.new.reasonPlaceholder")} onChange={(event) => onChange(event.target.value)} /></label>; }
function NumberField({ label, value, onChange, testId }: { label: string; value: number; onChange: (value: number) => void; testId: string }) { return <label className="ops-field"><span>{label}</span><input data-testid={testId} min={0} type="number" value={value} onChange={(event) => onChange(Math.max(0, Number(event.target.value) || 0))} /></label>; }
