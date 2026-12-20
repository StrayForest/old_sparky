"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronLeft, ChevronRight, ClipboardList, Download, Search, ShieldCheck } from "lucide-react";
import { useI18n } from "@/components/i18n-provider";
import { PlatformApiError, platformApiDownload, platformApiMessage, platformApiPageRequest, platformApiRequest } from "@/lib/platform-api";
import type { PlatformAuditLog } from "@/lib/platform-types";

const auditPageSize = 25;

export function AdminAuditPage({ selectedAuditId, formatDate, refreshKey, onSelect, onNavigate }: {
  selectedAuditId: number | null;
  formatDate: (value: string) => string;
  refreshKey: number;
  onSelect: (id: number | null) => void;
  onNavigate: (view: "users" | "tournaments", context?: string) => void;
}) {
  const { t } = useI18n();
  const [search, setSearch] = useState("");
  const [actorId, setActorId] = useState("");
  const [actorKind, setActorKind] = useState("all");
  const [fromDate, setFromDate] = useState("");
  const [toDate, setToDate] = useState("");
  const [action, setAction] = useState("");
  const [subjectType, setSubjectType] = useState("");
  const [subjectId, setSubjectId] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [logs, setLogs] = useState<PlatformAuditLog[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [selectedDetail, setSelectedDetail] = useState<PlatformAuditLog | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [exporting, setExporting] = useState<"csv" | "json" | null>(null);
  const [exportError, setExportError] = useState("");
  const pageGeneration = useRef(0);
  const pageController = useRef<AbortController | null>(null);
  const detailGeneration = useRef(0);
  const detailController = useRef<AbortController | null>(null);
  const selected = logs.find((log) => log.id === selectedAuditId) ?? (selectedDetail?.id === selectedAuditId ? selectedDetail : null);

  const filterPath = useMemo(() => {
    const query = new URLSearchParams();
    if (debouncedSearch.trim()) query.set("search", debouncedSearch.trim());
    if (actorId.trim()) query.set("actor_id", actorId.trim());
    if (actorKind !== "all") query.set("actor_kind", actorKind);
    if (fromDate) query.set("created_from", `${fromDate}T00:00:00.000Z`);
    if (toDate) query.set("created_to", `${toDate}T23:59:59.999Z`);
    if (action.trim()) query.set("action", action.trim());
    if (subjectType.trim()) query.set("subject_type", subjectType.trim());
    if (subjectId.trim()) query.set("subject_id", subjectId.trim());
    return query;
  }, [action, actorId, actorKind, debouncedSearch, fromDate, subjectId, subjectType, toDate]);

  const loadPage = useCallback(async (nextOffset = 0) => {
    const generation = ++pageGeneration.current;
    pageController.current?.abort();
    const controller = new AbortController();
    pageController.current = controller;
    setIsLoading(true); setLoadError("");
    const query = new URLSearchParams(filterPath);
    query.set("limit", String(auditPageSize));
    query.set("offset", String(nextOffset));
    try {
      const page = await platformApiPageRequest<PlatformAuditLog>(`/admin/audit-logs?${query.toString()}`, { signal: controller.signal });
      if (generation !== pageGeneration.current || controller.signal.aborted) return;
      setLogs(page.items); setTotal(page.total); setOffset(page.offset);
    } catch (error) {
      if (generation !== pageGeneration.current || controller.signal.aborted) return;
      setLoadError(platformApiMessage(error, t("admin.new.auditLoadFailed")));
    } finally {
      if (generation === pageGeneration.current) {
        setIsLoading(false);
        if (pageController.current === controller) pageController.current = null;
      }
    }
  }, [filterPath, t]);

  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedSearch(search), 280);
    return () => window.clearTimeout(timeout);
  }, [search]);

  useEffect(() => { setOffset(0); void loadPage(0); }, [actorId, actorKind, debouncedSearch, fromDate, loadPage, refreshKey, action, subjectId, subjectType, toDate]);

  useEffect(() => {
    if (!selectedAuditId || logs.some((log) => log.id === selectedAuditId)) {
      setSelectedDetail(null); setDetailError("");
      return;
    }
    const generation = ++detailGeneration.current;
    detailController.current?.abort();
    const controller = new AbortController();
    detailController.current = controller;
    setDetailLoading(true); setDetailError("");
    void platformApiRequest<PlatformAuditLog>(`/admin/audit-logs/${selectedAuditId}`, { signal: controller.signal }).then((log) => {
      if (generation === detailGeneration.current && !controller.signal.aborted && log.id === selectedAuditId) setSelectedDetail(log);
    }).catch((error: unknown) => {
      if (generation === detailGeneration.current && !controller.signal.aborted) setDetailError(platformApiMessage(error, t("admin.new.auditDetailLoadFailed")));
    }).finally(() => {
      if (generation === detailGeneration.current) {
        setDetailLoading(false);
        if (detailController.current === controller) detailController.current = null;
      }
    });
    return () => controller.abort();
  }, [logs, selectedAuditId, t]);

  async function exportResults(format: "csv" | "json") {
    setExporting(format); setExportError("");
    const query = new URLSearchParams(filterPath);
    query.set("format", format);
    try {
      const download = await platformApiDownload(`/admin/audit-logs/export?${query.toString()}`, `audit-${new Date().toISOString().slice(0, 10)}.${format}`);
      const objectUrl = URL.createObjectURL(download.blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl; anchor.download = download.filename; anchor.rel = "noopener"; anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
    } catch (error) {
      setExportError(error instanceof PlatformApiError && error.status === 413 ? t("admin.new.auditExportTooLarge") : platformApiMessage(error, t("admin.new.auditExportFailed")));
    } finally { setExporting(null); }
  }

  const pages = Math.max(1, Math.ceil(total / auditPageSize));
  const currentPage = Math.floor(offset / auditPageSize) + 1;

  return <section className="ops-page" data-testid="admin-audit-page">
    <div className="ops-page-title-row"><div><span className="ops-kicker">{t("admin.new.audit")}</span><h1>{t("admin.new.auditTitle")}</h1><p>{t("admin.new.auditCopy")}</p></div><div className="ops-page-count"><strong>{total.toLocaleString("ru-RU")}</strong><span>{t("admin.new.auditCount")}</span></div></div>
    <div className="ops-toolbar ops-audit-toolbar">
      <label className="ops-search"><Search size={17} /><input data-testid="admin-audit-search" maxLength={120} value={search} placeholder={t("admin.new.auditSearchPlaceholder")} onChange={(event) => setSearch(event.target.value)} /></label>
      <label className="ops-filter"><span>{t("admin.new.actorIdFilter")}</span><input data-testid="admin-audit-actor-filter" value={actorId} maxLength={128} onChange={(event) => setActorId(event.target.value)} /></label>
      <label className="ops-filter"><span>{t("admin.new.actorTypeFilter")}</span><select data-testid="admin-audit-actor-kind-filter" value={actorKind} onChange={(event) => setActorKind(event.target.value)}><option value="all">{t("admin.new.allActorTypes")}</option><option value="user">{t("admin.new.userActor")}</option><option value="deleted_user">{t("admin.new.deletedActor")}</option><option value="system">{t("admin.new.systemActor")}</option><option value="unknown">{t("admin.new.unknownActor")}</option></select></label>
      <label className="ops-filter"><span>{t("admin.new.fromDate")}</span><input data-testid="admin-audit-from" type="date" value={fromDate} onChange={(event) => setFromDate(event.target.value)} /></label>
      <label className="ops-filter"><span>{t("admin.new.toDate")}</span><input data-testid="admin-audit-to" type="date" value={toDate} onChange={(event) => setToDate(event.target.value)} /></label>
      <label className="ops-filter"><span>{t("admin.new.action")}</span><input data-testid="admin-audit-action-filter" maxLength={120} value={action} onChange={(event) => setAction(event.target.value)} /></label>
      <label className="ops-filter"><span>{t("admin.new.resourceType")}</span><input data-testid="admin-audit-resource-type-filter" maxLength={64} value={subjectType} onChange={(event) => setSubjectType(event.target.value)} /></label>
      <label className="ops-filter"><span>{t("admin.new.resourceId")}</span><input data-testid="admin-audit-resource-id-filter" maxLength={128} value={subjectId} onChange={(event) => setSubjectId(event.target.value)} /></label>
      <span className="ops-toolbar-count">{isLoading ? t("common.loading") : t("admin.new.shownOf", { shown: logs.length, total })}</span>
    </div>
    <div className="ops-audit-export"><span>{t("admin.new.auditExportScope")}</span><div><button className="ops-button ops-button-secondary" type="button" disabled={Boolean(exporting)} onClick={() => void exportResults("csv")}><Download size={15} />{exporting === "csv" ? t("common.loading") : t("admin.new.exportAuditCsv")}</button><button className="ops-button ops-button-secondary" type="button" disabled={Boolean(exporting)} onClick={() => void exportResults("json")}><Download size={15} />{exporting === "json" ? t("common.loading") : t("admin.new.exportAuditJson")}</button></div>{exportError ? <span className="ops-feedback ops-feedback-error" role="alert">{exportError}</span> : null}</div>
    <div className="ops-list-detail">
      <section className="ops-panel ops-list-panel" aria-busy={isLoading}>
        <div className="ops-table-wrap"><table className="ops-table ops-audit-table"><thead><tr><th>{t("admin.new.time")}</th><th>{t("admin.new.actor")}</th><th>{t("admin.new.action")}</th><th>{t("admin.new.resource")}</th><th>{t("admin.new.reason")}</th></tr></thead><tbody>
          {logs.map((log) => <AuditRow key={log.id} audit={log} selected={selectedAuditId === log.id} formatDate={formatDate} onSelect={onSelect} />)}
        </tbody></table></div>
        {loadError ? <div className="ops-feedback ops-feedback-error" data-testid="admin-audit-page-error" role="alert"><span>{loadError}</span><button className="ops-button ops-button-secondary" type="button" onClick={() => void loadPage(offset)}>{t("common.retry")}</button></div> : null}
        {!isLoading && !loadError && logs.length === 0 ? <div className="ops-empty-inline"><ClipboardList size={18} /><span>{t("admin.new.noAudit")}</span></div> : null}
        {total > auditPageSize ? <div className="ops-pagination" aria-label={t("admin.new.pagination")}><button className="ops-button ops-button-secondary" type="button" disabled={isLoading || offset === 0} onClick={() => void loadPage(Math.max(0, offset - auditPageSize))}><ChevronLeft size={15} />{t("common.previous")}</button><span>{t("admin.new.pageOf", { page: currentPage, pages })}</span><button className="ops-button ops-button-secondary" type="button" disabled={isLoading || offset + logs.length >= total} onClick={() => void loadPage(offset + auditPageSize)}>{t("common.next")}<ChevronRight size={15} /></button></div> : null}
      </section>
      {detailError && !selected ? <aside className="ops-detail ops-detail-empty" role="alert"><ClipboardList size={22} /><strong>{t("admin.new.selectAuditTitle")}</strong><span>{detailError}</span></aside> : <AuditDetail audit={selected} loading={detailLoading} formatDate={formatDate} onNavigate={onNavigate} onBackToList={() => onSelect(null)} />}
    </div>
  </section>;
}

function AuditRow({ audit, selected, formatDate, onSelect }: { audit: PlatformAuditLog; selected: boolean; formatDate: (value: string) => string; onSelect: (id: number) => void }) {
  const { t } = useI18n();
  return <tr className={selected ? "is-selected" : ""} data-testid={`admin-audit-${audit.id}`} aria-current={selected ? "true" : undefined}>
    <td><button className="ops-record ops-audit-record" type="button" onClick={() => onSelect(audit.id)}><strong>{formatDate(audit.created_at)}</strong><small>{t("admin.new.openAuditEvent", { id: audit.id })}</small></button></td>
    <td><strong>{actorLabel(audit, t)}</strong>{audit.actor_kind === "user" && audit.actor_email ? <small className="ops-table-subtext">{audit.actor_email}</small> : null}</td>
    <td><code className="ops-code">{audit.action}</code></td>
    <td><strong>{resourceLabel(audit.subject_type, t)}</strong><small className="ops-table-subtext">{audit.subject_id ?? "—"}</small></td>
    <td className="ops-truncate-cell">{String(audit.payload.note ?? "—")}</td>
  </tr>;
}

function AuditDetail({ audit, loading, formatDate, onNavigate, onBackToList }: { audit: PlatformAuditLog | null; loading: boolean; formatDate: (value: string) => string; onNavigate: (view: "users" | "tournaments", context?: string) => void; onBackToList: () => void }) {
  const { t } = useI18n();
  if (!audit) return <aside className="ops-detail ops-detail-empty" role={loading ? "status" : undefined} aria-busy={loading}><ClipboardList size={22} /><strong>{loading ? t("common.loading") : t("admin.new.selectAuditTitle")}</strong><span>{t("admin.new.selectAuditCopy")}</span></aside>;
  const resourceLink = audit.subject_slug ? { view: "tournaments" as const, id: audit.subject_slug } : audit.subject_type === "user" && audit.subject_id ? { view: "users" as const, id: audit.subject_id } : null;
  return <aside className="ops-detail" data-testid="admin-audit-inspector"><div className="ops-detail-header"><div><button className="ops-mobile-back" type="button" onClick={onBackToList}><ChevronLeft size={15} />{t("admin.new.backToList")}</button><span className="ops-kicker">{t("admin.new.auditEvent")}</span><h2>{resourceLabel(audit.subject_type, t)}</h2><p>{formatDate(audit.created_at)} · {audit.action}</p></div><span className="ops-detail-mark"><ShieldCheck size={18} /></span></div><div className="ops-detail-facts"><Fact label={t("admin.new.actor")} value={actorLabel(audit, t)} /><Fact label={t("admin.new.action")} value={audit.action} /><Fact label={t("admin.new.resourceId")} value={audit.subject_id ?? "—"} /></div>{resourceLink ? <button className="ops-button ops-button-secondary" type="button" onClick={() => onNavigate(resourceLink.view, resourceLink.id)}>{t("admin.new.openAuditResource")}<ChevronRight size={15} /></button> : null}<div className="ops-detail-section"><div className="ops-section-title"><h3>{t("admin.new.reason")}</h3><p>{String(audit.payload.note ?? t("admin.new.noReason"))}</p></div></div><AuditDiff title={t("admin.new.auditBefore")} values={audit.before} /><AuditDiff title={t("admin.new.auditAfter")} values={audit.after} /></aside>;
}

function AuditDiff({ title, values }: { title: string; values: Record<string, unknown> | null | undefined }) {
  const { t } = useI18n();
  const entries = Object.entries(values ?? {});
  return <div className="ops-detail-section"><div className="ops-section-title"><h3>{title}</h3></div>{entries.length ? <dl className="ops-audit-diff">{entries.map(([key, value]) => <div key={key}><dt>{auditFieldLabel(key, t)}</dt><dd>{formatAuditValue(value)}</dd></div>)}</dl> : <p className="ops-muted">{t("admin.new.noAuditChangeValues")}</p>}</div>;
}

function actorLabel(audit: PlatformAuditLog, t: (key: string) => string): string {
  switch (audit.actor_kind ?? "unknown") {
    case "user": return audit.actor_display_name ?? t("admin.new.unknownActor");
    case "deleted_user": return t("admin.new.deletedActor");
    case "system": return t("admin.new.systemActor");
    case "unknown": return t("admin.new.unknownActor");
  }
}

function resourceLabel(subjectType: string, t: (key: string) => string): string {
  const labels: Record<string, string> = { user: t("admin.new.users"), tournament: t("admin.new.tournaments"), tournament_participant: t("admin.new.participants"), tournament_roster: t("admin.new.rosterTitle"), preprod_test_runs: t("admin.new.preprod") };
  return labels[subjectType] ?? subjectType;
}

function auditFieldLabel(key: string, t: (key: string) => string): string {
  const labels: Record<string, string> = { status: t("admin.new.state"), role: t("admin.new.accessRole"), visibility: t("admin.new.visibility"), moderation_note: t("admin.new.reason"), note: t("admin.new.reason"), tournament_banned: t("admin.new.tournamentParticipation"), public_tournament_credits: t("admin.new.publicCredits"), private_tournament_credits: t("admin.new.privateCredits") };
  return labels[key] ?? key.replaceAll("_", " ");
}

function formatAuditValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value);
}

function Fact({ label, value }: { label: string; value: string }) { return <div className="ops-fact"><span>{label}</span><strong>{value}</strong></div>; }
