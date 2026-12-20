"use client";

import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Activity, BarChart3, ClipboardList, ExternalLink, FlaskConical, LayoutDashboard, RefreshCcw, ShieldCheck, Trophy, UsersRound } from "lucide-react";
import { useAuth } from "@/components/auth/auth-provider";
import { useI18n } from "@/components/i18n-provider";
import { AdminAnalytics, AdminOverview, type AdminView } from "@/components/admin/admin-insights";
import { AdminAuditPage } from "@/components/admin/admin-audit-page";
import { AdminPreprodPage } from "@/components/admin/admin-preprod-page";
import { AdminManualTestingPage } from "@/components/admin/admin-manual-testing-page";
import { AdminTournamentsPage } from "@/components/admin/admin-tournaments-page";
import { AdminUsersPage } from "@/components/admin/admin-users-page";
import { PlatformApiError, platformApiMessage, platformApiPageRequest, platformApiRequest } from "@/lib/platform-api";
import type { PlatformAdminOverview, PlatformAdminTournament } from "@/lib/platform-types";

type AccessState = "loading" | "ready" | "unauthenticated" | "forbidden";
type AdminTournamentFilters = { search: string; status: string; visibility: string; attentionOnly: boolean };
const adminTournamentPageSize = 25;
const defaultTournamentFilters: AdminTournamentFilters = { search: "", status: "all", visibility: "all", attentionOnly: false };

export function AdminConsole() {
  const { user: currentUser } = useAuth();
  const { enumLabel, formatDate, t } = useI18n();
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const activeView = parseView(searchParams.get("view"));
  const selectedUserId = safeIdentifier(searchParams.get("user"));
  const selectedTournamentSlug = safeSlug(searchParams.get("tournament"));
  const selectedParticipantId = safeIdentifier(searchParams.get("participant"));
  const selectedAuditId = safePositiveInteger(searchParams.get("audit"));
  const selectedPreprodMarker = safePreprodMarker(searchParams.get("preprod"));
  const [accessState, setAccessState] = useState<AccessState>("loading");
  const [overview, setOverview] = useState<PlatformAdminOverview | null>(null);
  const [overviewError, setOverviewError] = useState("");
  const [isLoadingOverview, setIsLoadingOverview] = useState(true);
  const [attentionTournaments, setAttentionTournaments] = useState<PlatformAdminTournament[]>([]);
  const [attentionTotal, setAttentionTotal] = useState(0);
  const [attentionError, setAttentionError] = useState("");
  const [isLoadingAttention, setIsLoadingAttention] = useState(true);
  const [tournaments, setTournaments] = useState<PlatformAdminTournament[]>([]);
  const [selectedTournamentDetail, setSelectedTournamentDetail] = useState<PlatformAdminTournament | null>(null);
  const [selectedTournamentError, setSelectedTournamentError] = useState("");
  const [tournamentFilters, setTournamentFilters] = useState<AdminTournamentFilters>(() => ({
    ...defaultTournamentFilters,
    attentionOnly: searchParams.get("attention") === "true",
    status: searchParams.get("status") ?? "all",
    visibility: searchParams.get("visibility") ?? "all"
  }));
  const [debouncedTournamentSearch, setDebouncedTournamentSearch] = useState("");
  const [tournamentTotal, setTournamentTotal] = useState(0);
  const [nextTournamentOffset, setNextTournamentOffset] = useState(0);
  const [hasMoreTournaments, setHasMoreTournaments] = useState(false);
  const [isFilteringTournaments, setIsFilteringTournaments] = useState(false);
  const [isLoadingMoreTournaments, setIsLoadingMoreTournaments] = useState(false);
  const [tournamentPageError, setTournamentPageError] = useState("");
  const [failedTournamentOffset, setFailedTournamentOffset] = useState<number | null>(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const overviewGeneration = useRef(0);
  const attentionGeneration = useRef(0);
  const tournamentGeneration = useRef(0);
  const tournamentDetailGeneration = useRef(0);
  const overviewController = useRef<AbortController | null>(null);
  const attentionController = useRef<AbortController | null>(null);
  const tournamentController = useRef<AbortController | null>(null);
  const tournamentDetailController = useRef<AbortController | null>(null);
  const loadMoreInFlight = useRef(false);
  const requestedTournamentFilters = useMemo(() => ({ ...tournamentFilters, search: debouncedTournamentSearch }), [debouncedTournamentSearch, tournamentFilters]);
  const requestedTournamentQueryKey = tournamentQueryKey(requestedTournamentFilters);
  const [resolvedTournamentQueryKey, setResolvedTournamentQueryKey] = useState("");

  const loadOverview = useCallback(async () => {
    const generation = ++overviewGeneration.current;
    overviewController.current?.abort();
    const controller = new AbortController();
    overviewController.current = controller;
    setIsLoadingOverview(true);
    setOverviewError("");
    try {
      const next = await platformApiRequest<PlatformAdminOverview>("/admin/overview", { signal: controller.signal });
      if (generation !== overviewGeneration.current || controller.signal.aborted) return;
      setOverview(next);
    } catch (error) {
      if (generation !== overviewGeneration.current || controller.signal.aborted) return;
      handleAccessError(error, setAccessState);
      setOverviewError(platformApiMessage(error, t("admin.new.loadFailed")));
    } finally {
      if (generation === overviewGeneration.current) {
        setIsLoadingOverview(false);
        if (overviewController.current === controller) overviewController.current = null;
      }
    }
  }, [t]);

  const loadAttention = useCallback(async () => {
    const generation = ++attentionGeneration.current;
    attentionController.current?.abort();
    const controller = new AbortController();
    attentionController.current = controller;
    setIsLoadingAttention(true);
    setAttentionError("");
    try {
      const page = await platformApiPageRequest<PlatformAdminTournament>("/admin/tournaments?attention=true&limit=5&offset=0", { signal: controller.signal });
      if (generation !== attentionGeneration.current || controller.signal.aborted) return;
      setAttentionTournaments(page.items);
      setAttentionTotal(page.total);
    } catch (error) {
      if (generation !== attentionGeneration.current || controller.signal.aborted) return;
      handleAccessError(error, setAccessState);
      setAttentionError(platformApiMessage(error, t("admin.new.loadFailed")));
    } finally {
      if (generation === attentionGeneration.current) {
        setIsLoadingAttention(false);
        if (attentionController.current === controller) attentionController.current = null;
      }
    }
  }, [t]);

  const loadTournamentPage = useCallback(async (filters: AdminTournamentFilters, offset: number, append = false) => {
    const generation = ++tournamentGeneration.current;
    tournamentController.current?.abort();
    const controller = new AbortController();
    tournamentController.current = controller;
    if (append) setIsLoadingMoreTournaments(true); else setIsFilteringTournaments(true);
    setTournamentPageError("");
    try {
      const page = await platformApiPageRequest<PlatformAdminTournament>(tournamentListPath(filters, offset), { signal: controller.signal });
      if (generation !== tournamentGeneration.current || controller.signal.aborted) return;
      setTournaments((current) => append ? appendUnique(current, page.items) : page.items);
      setTournamentTotal(page.total);
      setHasMoreTournaments(page.hasMore);
      setNextTournamentOffset(page.offset + page.limit);
      setResolvedTournamentQueryKey(tournamentQueryKey(filters));
      setFailedTournamentOffset(null);
    } catch (error) {
      if (generation !== tournamentGeneration.current || controller.signal.aborted) return;
      handleAccessError(error, setAccessState);
      setTournamentPageError(platformApiMessage(error, t("admin.new.loadFailed")));
      setFailedTournamentOffset(offset);
      if (!append) {
        setTournaments([]);
        setTournamentTotal(0);
        setHasMoreTournaments(false);
      }
    } finally {
      if (generation === tournamentGeneration.current) {
        setIsFilteringTournaments(false);
        setIsLoadingMoreTournaments(false);
        if (tournamentController.current === controller) tournamentController.current = null;
      }
    }
  }, [t]);

  const loadSelectedTournament = useCallback(async (slug: string) => {
    const generation = ++tournamentDetailGeneration.current;
    tournamentDetailController.current?.abort();
    const controller = new AbortController();
    tournamentDetailController.current = controller;
    setSelectedTournamentDetail(null);
    setSelectedTournamentError("");
    try {
      const detail = await platformApiRequest<PlatformAdminTournament>(`/admin/tournaments/${encodeURIComponent(slug)}`, { signal: controller.signal });
      if (generation !== tournamentDetailGeneration.current || controller.signal.aborted) return;
      if (detail.slug !== slug) throw new Error("Selected tournament response did not match the requested ID.");
      setSelectedTournamentDetail(detail);
    } catch (error) {
      if (generation !== tournamentDetailGeneration.current || controller.signal.aborted) return;
      handleAccessError(error, setAccessState);
      setSelectedTournamentError(platformApiMessage(error, t("admin.new.tournamentDetailLoadFailed")));
      setSelectedTournamentDetail(null);
    } finally {
      if (generation === tournamentDetailGeneration.current && tournamentDetailController.current === controller) tournamentDetailController.current = null;
    }
  }, [t]);

  useEffect(() => {
    if (!currentUser) {
      setAccessState("unauthenticated");
      return;
    }
    if (!currentUser.roles.some((role) => role === "admin" || role === "superadmin")) {
      setAccessState("forbidden");
      return;
    }
    setAccessState("ready");
    void loadOverview();
    void loadAttention();
    return () => {
      overviewController.current?.abort();
      attentionController.current?.abort();
    };
  }, [currentUser, loadAttention, loadOverview]);

  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedTournamentSearch(tournamentFilters.search), 280);
    return () => window.clearTimeout(timeout);
  }, [tournamentFilters.search]);

  useEffect(() => {
    setTournamentFilters((current) => {
      const attentionOnly = searchParams.get("attention") === "true";
      const status = searchParams.get("status") ?? current.status;
      const visibility = searchParams.get("visibility") ?? current.visibility;
      if (
        current.attentionOnly === attentionOnly
        && current.status === status
        && current.visibility === visibility
      ) return current;
      return { ...current, attentionOnly, status, visibility };
    });
  }, [searchParams]);

  useEffect(() => {
    if (activeView === "tournaments" && requestedTournamentQueryKey !== resolvedTournamentQueryKey) {
      void loadTournamentPage(requestedTournamentFilters, 0);
    }
  }, [activeView, loadTournamentPage, requestedTournamentFilters, requestedTournamentQueryKey, resolvedTournamentQueryKey]);

  useEffect(() => {
    if (activeView === "tournaments" && selectedTournamentSlug) {
      const listed = tournaments.find((item) => item.slug === selectedTournamentSlug);
      if (listed) setSelectedTournamentDetail(listed);
      else void loadSelectedTournament(selectedTournamentSlug);
    } else {
      tournamentDetailController.current?.abort();
      setSelectedTournamentDetail(null);
      setSelectedTournamentError("");
    }
    return () => tournamentDetailController.current?.abort();
  }, [activeView, loadSelectedTournament, selectedTournamentSlug, tournaments]);

  function pushContext(view: AdminView, context?: string, replace = false) {
    const params = new URLSearchParams(searchParams.toString());
    params.set("view", view);
    params.delete("user");
    params.delete("tournament");
    params.delete("audit");
    params.delete("preprod");
    params.delete("participant");
    if (view !== "tournaments") {
      params.delete("attention");
      params.delete("status");
      params.delete("visibility");
    }
    if (view === "tournaments" && context === "attention") {
      params.set("attention", "true");
      params.delete("status");
      params.delete("visibility");
      setTournamentFilters({ ...defaultTournamentFilters, attentionOnly: true });
    } else if (view === "tournaments" && context) {
      params.set("tournament", context);
    } else if (view === "users" && context) {
      params.set("user", context);
    } else if (view === "audit" && context) {
      params.set("audit", context);
    } else if (view === "preprod" && context) {
      params.set("preprod", context);
    }
    const next = `${pathname}${params.size ? `?${params.toString()}` : ""}`;
    if (replace) router.replace(next, { scroll: false }); else router.push(next, { scroll: false });
  }

  function updateTournamentFilters(next: AdminTournamentFilters) {
    setTournamentFilters(next);
    const params = new URLSearchParams(searchParams.toString());
    if (next.attentionOnly) params.set("attention", "true"); else params.delete("attention");
    if (next.status === "all") params.delete("status"); else params.set("status", next.status);
    if (next.visibility === "all") params.delete("visibility"); else params.set("visibility", next.visibility);
    params.delete("tournament");
    params.delete("participant");
    router.replace(`${pathname}?${params.toString()}`, { scroll: false });
  }

  function selectParticipant(id: string | null) {
    if (!selectedTournamentSlug) return;
    selectTournamentParticipant(selectedTournamentSlug, id);
  }

  function selectTournamentParticipant(slug: string, id: string | null) {
    const params = new URLSearchParams(searchParams.toString());
    params.set("view", "tournaments");
    params.delete("user");
    params.delete("audit");
    params.delete("preprod");
    params.set("tournament", slug);
    if (id) params.set("participant", id); else params.delete("participant");
    router.push(`${pathname}?${params.toString()}`, { scroll: false });
  }

  function refreshActiveSection() {
    setIsRefreshing(true);
    if (activeView === "overview" || activeView === "analytics") {
      void Promise.all([loadOverview(), loadAttention()]).finally(() => setIsRefreshing(false));
    } else if (activeView === "tournaments") {
      void loadTournamentPage(requestedTournamentFilters, 0).finally(() => setIsRefreshing(false));
    } else {
      setRefreshKey((value) => value + 1);
      window.setTimeout(() => setIsRefreshing(false), 350);
    }
  }

  if (accessState === "loading") return <AdminState title={t("admin.new.loading")} copy={t("admin.new.loadingCopy")} />;
  if (accessState === "unauthenticated") return <AdminState title={t("admin.new.signInTitle")} copy={t("admin.new.signInCopy")} action={<Link className="ops-button ops-button-primary" href="/auth/login" prefetch={false}>{t("auth.signIn")}</Link>} />;
  if (accessState === "forbidden") return <AdminState title={t("admin.new.forbiddenTitle")} copy={t("admin.new.forbiddenCopy", { name: currentUser?.display_name ?? t("common.unknown") })} />;
  if (!currentUser) return null;

  return <section className="ops-shell" data-testid="admin-console">
    <aside className="ops-sidebar">
      <div className="ops-brand"><span className="ops-brand-mark"><ShieldCheck size={18} /></span><span><strong>OLD SPARKY</strong><small>{t("admin.new.consoleSubtitle")}</small></span></div>
      <div className="ops-scope"><span>{t("admin.new.workspaceLabel")}</span><strong>{t("admin.new.workspaceName")}</strong></div>
      <nav className="ops-nav" aria-label={t("admin.new.navigation")}>
        <NavItem active={activeView === "overview"} icon={<LayoutDashboard size={17} />} label={t("admin.new.overview")} onClick={() => pushContext("overview")} />
        <div className="ops-nav-group">{t("admin.new.manageGroup")}</div>
        <NavItem active={activeView === "users"} icon={<UsersRound size={17} />} label={t("admin.new.users")} count={overview?.analytics?.users_total ?? overview?.users_total} onClick={() => pushContext("users")} />
        <NavItem active={activeView === "tournaments"} icon={<Trophy size={17} />} label={t("admin.new.tournaments")} count={overview?.analytics?.tournaments_total ?? overview?.tournaments_total} onClick={() => pushContext("tournaments")} />
        <NavItem active={activeView === "manual-testing"} icon={<FlaskConical size={17} />} label={t("admin.test.nav")} onClick={() => pushContext("manual-testing")} />
        <div className="ops-nav-group">{t("admin.new.observeGroup")}</div>
        <NavItem active={activeView === "analytics"} icon={<BarChart3 size={17} />} label={t("admin.new.analytics")} onClick={() => pushContext("analytics")} />
        <NavItem active={activeView === "audit"} icon={<ClipboardList size={17} />} label={t("admin.new.audit")} count={overview?.analytics?.audit_events_total ?? overview?.audit_events_total} onClick={() => pushContext("audit")} />
        <div className="ops-nav-group">{t("admin.new.environmentGroup")}</div>
        <NavItem active={activeView === "preprod"} icon={<Activity size={17} />} label={t("admin.new.preprod")} onClick={() => pushContext("preprod")} />
      </nav>
      <div className="ops-sidebar-bottom"><span className="ops-protected"><span className="ops-live-dot" />{t("admin.new.protectedContour")}</span><span className="ops-operator">{currentUser.display_name}<small>{currentUser.roles.join(" · ")}</small></span><Link href="/" className="ops-site-link"><ExternalLink size={14} />{t("admin.new.openSite")}</Link></div>
    </aside>
    <div className="ops-main">
      <header className="ops-topbar"><div><span className="ops-topbar-kicker">{t("admin.new.consoleName")}</span><strong>{viewLabel(activeView, t)}</strong></div><div className="ops-topbar-actions"><span className="ops-snapshot"><span className="ops-live-dot" />{t("admin.new.liveData")}</span><button className="ops-button ops-button-secondary" data-testid="admin-refresh" type="button" disabled={isRefreshing} onClick={refreshActiveSection}><RefreshCcw className={isRefreshing ? "ops-spin" : ""} size={15} />{isRefreshing ? t("common.loading") : t("admin.new.refresh")}</button></div></header>
      <main className="ops-content">
        {activeView === "overview" ? overviewError ? <SectionError copy={overviewError} onRetry={() => void loadOverview()} /> : overview ? <AdminOverview overview={overview} attentionTournaments={attentionTournaments} attentionTotal={attentionTotal} attentionCriticalTotal={overview.analytics?.tournaments_critical_attention_total ?? 0} attentionLoading={isLoadingAttention} attentionError={attentionError} onRetryAttention={() => void loadAttention()} formatDate={formatDate} enumLabel={enumLabel} onNavigate={pushContext} /> : <SectionLoading copy={t("admin.new.loadingCopy")} /> : null}
        {activeView === "analytics" ? overviewError ? <SectionError copy={overviewError} onRetry={() => void loadOverview()} /> : overview?.analytics ? <AdminAnalytics analytics={overview.analytics} formatDate={formatDate} enumLabel={enumLabel} /> : isLoadingOverview ? <SectionLoading copy={t("admin.new.loadingCopy")} /> : <AdminState title={t("admin.new.analyticsUnavailableTitle")} copy={t("admin.new.analyticsUnavailableCopy")} action={<button className="ops-button ops-button-primary" type="button" onClick={() => void loadOverview()}><RefreshCcw size={15} />{t("common.retry")}</button>} /> : null}
        {activeView === "users" ? <AdminUsersPage currentUser={currentUser} selectedUserId={selectedUserId} formatDate={formatDate} refreshKey={refreshKey} onSelect={(id) => id ? pushContext("users", id) : pushContext("users")} onOpenParticipant={selectTournamentParticipant} onAfterMutation={() => void loadOverview()} /> : null}
        {activeView === "tournaments" ? <AdminTournamentsPage tournaments={tournaments} filteredTotal={tournamentTotal} selectedSlug={selectedTournamentSlug} selectedTournament={selectedTournamentDetail} selectedTournamentError={selectedTournamentError} selectedParticipantId={selectedParticipantId} refreshKey={refreshKey} filters={tournamentFilters} hasMore={hasMoreTournaments} isFiltering={isFilteringTournaments} isLoadingMore={isLoadingMoreTournaments} isReloading={isRefreshing} pageError={tournamentPageError} enumLabel={enumLabel} formatDate={formatDate} onFiltersChange={updateTournamentFilters} onSelect={(slug) => pushContext("tournaments", slug)} onSelectParticipant={selectParticipant} onOpenUser={(id) => pushContext("users", id)} onRetrySelected={() => selectedTournamentSlug && void loadSelectedTournament(selectedTournamentSlug)} onLoadMore={() => { if (!loadMoreInFlight.current && hasMoreTournaments) { loadMoreInFlight.current = true; void loadTournamentPage(requestedTournamentFilters, nextTournamentOffset, true).finally(() => { loadMoreInFlight.current = false; }); } }} onRetry={() => void loadTournamentPage(requestedTournamentFilters, failedTournamentOffset ?? 0, (failedTournamentOffset ?? 0) > 0)} onUpdate={(updated) => { setTournaments((current) => current.map((item) => item.id === updated.id ? updated : item)); if (selectedTournamentSlug === updated.slug) setSelectedTournamentDetail(updated); }} onDelete={(slug) => { setTournaments((current) => current.filter((item) => item.slug !== slug)); setTournamentTotal((current) => Math.max(0, current - 1)); pushContext("tournaments"); void loadOverview(); void loadAttention(); }} /> : null}
        {activeView === "manual-testing" ? <AdminManualTestingPage /> : null}
        {activeView === "audit" ? <AdminAuditPage selectedAuditId={selectedAuditId} formatDate={formatDate} refreshKey={refreshKey} onSelect={(id) => id ? pushContext("audit", String(id)) : pushContext("audit")} onNavigate={pushContext} /> : null}
        {activeView === "preprod" ? <AdminPreprodPage currentUser={currentUser} formatDate={formatDate} selectedMarker={selectedPreprodMarker} refreshKey={refreshKey} onSelect={(marker) => marker ? pushContext("preprod", marker) : pushContext("preprod")} /> : null}
      </main>
    </div>
  </section>;
}

function NavItem({ active, icon, label, count, onClick }: { active: boolean; icon: ReactNode; label: string; count?: number | null; onClick: () => void }) { return <button className={active ? "ops-nav-item is-active" : "ops-nav-item"} type="button" aria-label={label} title={label} aria-current={active ? "page" : undefined} onClick={onClick}>{icon}<span>{label}</span>{count !== undefined && count !== null ? <small>{count.toLocaleString("ru-RU")}</small> : null}</button>; }
function AdminState({ title, copy, action }: { title: string; copy: string; action?: ReactNode }) { return <section className="ops-state-page"><div className="ops-state-mark"><ShieldCheck size={22} /></div><h1>{title}</h1><p>{copy}</p>{action ? <div className="ops-state-action">{action}</div> : null}</section>; }
function SectionError({ copy, onRetry }: { copy: string; onRetry: () => void }) { const { t } = useI18n(); return <section className="ops-page" role="alert"><div className="ops-feedback ops-feedback-error">{copy}</div><button className="ops-button ops-button-primary" type="button" onClick={onRetry}><RefreshCcw size={15} />{t("common.retry")}</button></section>; }
function SectionLoading({ copy }: { copy: string }) { return <section className="ops-page" role="status" aria-busy="true"><div className="ops-empty-inline"><RefreshCcw className="ops-spin" size={16} />{copy}</div></section>; }
function viewLabel(view: AdminView, t: (key: string) => string): string { return ({ overview: t("admin.new.overview"), users: t("admin.new.users"), tournaments: t("admin.new.tournaments"), "manual-testing": t("admin.test.nav"), analytics: t("admin.new.analytics"), audit: t("admin.new.audit"), preprod: t("admin.new.preprod") })[view]; }
function parseView(value: string | null): AdminView { return value === "users" || value === "tournaments" || value === "manual-testing" || value === "analytics" || value === "audit" || value === "preprod" ? value : "overview"; }
function safeIdentifier(value: string | null): string | null { return value && /^[A-Za-z0-9_-]{1,128}$/.test(value) ? value : null; }
function safeSlug(value: string | null): string | null { return value && /^[a-z0-9][a-z0-9-]{0,119}$/.test(value) ? value : null; }
function safePositiveInteger(value: string | null): number | null { if (!value || !/^\d+$/.test(value)) return null; const parsed = Number(value); return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null; }
function safePreprodMarker(value: string | null): string | null { return value && /^[A-Za-z0-9._-]{1,128}$/.test(value) ? value : null; }
function handleAccessError(error: unknown, update: (state: AccessState) => void): void { if (error instanceof PlatformApiError && error.status === 401) update("unauthenticated"); else if (error instanceof PlatformApiError && error.status === 403) update("forbidden"); }
function tournamentListPath(filters: AdminTournamentFilters, offset: number): string { const query = new URLSearchParams({ limit: String(adminTournamentPageSize), offset: String(offset) }); if (filters.search.trim()) query.set("search", filters.search.trim()); if (filters.status !== "all") query.set("status", filters.status); if (filters.visibility !== "all") query.set("visibility", filters.visibility); if (filters.attentionOnly) query.set("attention", "true"); return `/admin/tournaments?${query.toString()}`; }
function tournamentQueryKey(filters: AdminTournamentFilters): string { return JSON.stringify({ search: filters.search.trim(), status: filters.status, visibility: filters.visibility, attentionOnly: filters.attentionOnly }); }
function appendUnique(current: PlatformAdminTournament[], incoming: PlatformAdminTournament[]): PlatformAdminTournament[] { const ids = new Set(current.map((item) => item.id)); return [...current, ...incoming.filter((item) => { if (ids.has(item.id)) return false; ids.add(item.id); return true; })]; }
