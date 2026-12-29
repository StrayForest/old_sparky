"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import {
  Calendar, Check, Clock, Copy, Eye, Gamepad2, Globe, Infinity as InfinityIcon,
  Layers, Lock, Minus, Plus, RefreshCcw, SlidersHorizontal, Upload, Users
} from "lucide-react";
import type { FormEvent } from "react";
import { useI18n } from "@/components/i18n-provider";
import { CspImage } from "@/components/media/csp-image";
import { CreateTournamentTicket } from "./create-tournament-ticket";
import "./create-tournament-form.css";
import { copyTextToClipboard } from "@/lib/clipboard";
import { deadlockRankIconPath, deadlockRankPlaceholderPath } from "@/lib/deadlock";
import {
  checkTournamentInviteCode,
  createTournament,
  PlatformApiError,
  platformApiMessage,
  platformApiRequest,
  suggestTournamentInviteCode,
  uploadTournamentBanner,
  waitForOwnedMedia
} from "@/lib/platform-api";
import { ranks, sortRanksByStrengthDesc } from "@/lib/tournament-model";
import { formatDisplayDate } from "@/lib/tournament-dates";
import {
  DEFAULT_TOURNAMENT_COVER_URL,
  TOURNAMENT_COVER_TEMPLATES,
  tournamentCoverAssetUrl,
  TOURNAMENT_COVER_UPLOAD_HINT,
  TOURNAMENT_COVER_UPLOAD_MAX_BYTES,
  TOURNAMENT_COVER_UPLOAD_TYPES
} from "@/lib/tournament-covers";
import type { TournamentCreatePayload } from "@/lib/platform-api";
import type { PlatformMediaDescriptor, PlatformProfile, PlatformUser } from "@/lib/platform-types";
import { z } from "@/lib/zod";

type CreateFormValues = {
  title: string;
  organizerName: string;
  description: string;
  visibility: "public" | "private";
  inviteCode: string;
  registrationClosesDate: string;
  registrationClosesAt: string;
  checkInStartsDate: string;
  checkInStartsAt: string;
  teamsFormDate: string;
  teamsFormAt: string;
  startsDate: string;
  startsAt: string;
  endsOn: string;
  maxParticipants: string;
  maxTeams: string;
  allowedRankCodes: string[];
  matchFormat: "bo1" | "bo3" | "bo5";
  finalFormat: "bo1" | "bo3" | "bo5";
};

const MAX_TITLE_LENGTH = 25;
const MAX_DESCRIPTION_LENGTH = 200;
const MAX_DESCRIPTION_LINES = 10;
const MAX_DESCRIPTION_LINE_LENGTH = 70;
const COPY_CONFIRMATION_MS = 3000;
const MAX_MANUAL_PARTICIPANTS = 99_999;
const UNLIMITED_PARTICIPANTS = 999_999_999;
const TEAM_COUNT_CHOICES = [2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 8192] as const;
const INVALID_TITLE_CHARACTERS = /[^A-Za-z0-9 .,'!?&#():+\-_/]/g;
const titleSchema = z.string().trim().min(3).max(MAX_TITLE_LENGTH).regex(/^[A-Za-z0-9][A-Za-z0-9 .,'!?&#():+\-_/]*$/);
const createSchema = z.object({
  title: titleSchema,
  description: z.string().trim().max(MAX_DESCRIPTION_LENGTH).refine(
    (value) => countDescriptionLines(value) <= MAX_DESCRIPTION_LINES
  ),
  visibility: z.enum(["public", "private"]),
  inviteCode: z.string().trim().min(10).max(24),
  maxParticipants: z.coerce.number().int().min(1).max(UNLIMITED_PARTICIPANTS),
  maxTeams: z.coerce.number().int().min(2).max(8192),
  allowedRankCodes: z.array(z.string()).min(1)
});

export function CreateTournamentForm({
  currentUser,
  serverNowIso
}: {
  currentUser: PlatformUser;
  serverNowIso: string;
}) {
  const { t } = useI18n();
  const router = useRouter();
  const parsedServerNowMs = Date.parse(serverNowIso);
  const serverNowMs = Number.isFinite(parsedServerNowMs) ? parsedServerNowMs : Date.now();
  const inviteCodeTouchedRef = useRef(false);
  const inviteCopyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const inviteRequestGenerationRef = useRef(0);
  const checkingInviteRef = useRef<{ code: string; generation: number; request: Promise<boolean> } | null>(null);
  const submitInFlightRef = useRef(false);
  const [values, setValues] = useState<CreateFormValues>(() => ({
    ...buildDefaultValues(serverNowMs),
    organizerName: currentUser.display_name,
    inviteCode: fallbackInviteCode()
  }));
  const [section, setSection] = useState("main");
  const [vertical, setVertical] = useState(true);
  useEffect(() => {
    const media = window.matchMedia("(min-width: 1080px)");
    const sync = () => setVertical(media.matches);
    sync();
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, []);
  const [titleTouched, setTitleTouched] = useState(false);
  const [organizerAvatarUrl, setOrganizerAvatarUrl] = useState<string | null>(null);
  const [organizerAvatarMedia, setOrganizerAvatarMedia] = useState<PlatformMediaDescriptor | null>(null);
  const [coverFile, setCoverFile] = useState<File | null>(null);
  const [coverPreviewUrl, setCoverPreviewUrl] = useState<string>(DEFAULT_TOURNAMENT_COVER_URL);
  const [selectedCoverTemplateUrl, setSelectedCoverTemplateUrl] = useState<string>(DEFAULT_TOURNAMENT_COVER_URL);
  const [status, setStatus] = useState<"idle" | "saving" | "error" | "invalid">("idle");
  const [formMessage, setFormMessage] = useState<string | null>(null);
  const [createdTournamentSlug, setCreatedTournamentSlug] = useState<string | null>(null);
  const [inviteCodeStatus, setInviteCodeStatus] = useState<"idle" | "checking" | "available" | "taken" | "unknown">("idle");
  const [inviteCopied, setInviteCopied] = useState(false);
  useEffect(() => () => {
    if (coverPreviewUrl.startsWith("blob:")) URL.revokeObjectURL(coverPreviewUrl);
  }, [coverPreviewUrl]);

  const canCreatePublic = canUserCreatePublic(currentUser);
  const privateMonthlyLimit = currentUser.private_tournament_monthly_limit ?? 1;
  const privateMonthlyRemaining = currentUser.private_tournament_monthly_remaining ?? privateMonthlyLimit;
  const privateTournamentCredits = currentUser.private_tournament_credits ?? 0;
  const canCreatePrivate = privateMonthlyRemaining > 0 || privateTournamentCredits > 0;

  useEffect(() => {
    let cancelled = false;
    void platformApiRequest<PlatformProfile>("/profiles/me")
      .then((profile) => {
        if (!cancelled) {
          setOrganizerAvatarUrl(profile.avatar_url ?? null);
          setOrganizerAvatarMedia(profile.avatar_media ?? null);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => () => {
    inviteRequestGenerationRef.current += 1;
    if (inviteCopyTimerRef.current) {
      clearTimeout(inviteCopyTimerRef.current);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    const requestGeneration = ++inviteRequestGenerationRef.current;

    void generateInviteCode().then((suggestion) => {
      if (cancelled || requestGeneration !== inviteRequestGenerationRef.current || inviteCodeTouchedRef.current) {
        return;
      }
      setValues((current) => ({ ...current, inviteCode: suggestion.code }));
      setInviteCodeStatus(suggestion.verified ? "available" : "unknown");
    });

    return () => {
      cancelled = true;
    };
  }, []);

  function showInvalidSection(id: string) {
    setSection(id);
    document.getElementById(`tab-${id}`)?.focus();
  }

  async function handleCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitInFlightRef.current || createdTournamentSlug) {
      return;
    }
    submitInFlightRef.current = true;
    setStatus("saving");
    setFormMessage(null);

    try {
      const normalizedValues = {
        ...values,
        inviteCode: normalizeInviteCode(values.inviteCode)
      };
      if (normalizedValues.inviteCode !== values.inviteCode) {
        setValues(normalizedValues);
      }
      const parsed = createSchema.safeParse(normalizedValues);
      if (!parsed.success) {
        setTitleTouched(true);
        showInvalidSection(!titleSchema.safeParse(values.title).success ? "main" : !values.allowedRankCodes.length ? "ranks" : "access");
        setStatus("invalid");
        setFormMessage(t("create.invalid"));
        if (!normalizedValues.inviteCode || normalizedValues.inviteCode.length < 10) {
          setInviteCodeStatus("taken");
          setFormMessage(t("organizer.inviteCodeMinimum"));
        }
        return;
      }
      const canCreateSelectedTournament = normalizedValues.visibility === "public"
        ? canCreatePublic
        : canCreatePrivate;
      if (!canCreateSelectedTournament) {
        showInvalidSection("access");
        setStatus("invalid");
        setFormMessage(normalizedValues.visibility === "public"
          ? t("organizer.publicCreationContact")
          : t("organizer.privateAllowanceExhausted"));
        return;
      }
      const scheduleIssue = scheduleError(normalizedValues);
      if (scheduleIssue) {
        showInvalidSection("schedule");
        setStatus("invalid");
        setFormMessage(t(scheduleIssue));
        return;
      }
      if (!isScheduleInFuture(normalizedValues, serverNowMs)) {
        showInvalidSection("schedule");
        setStatus("invalid");
        setFormMessage(t("organizer.scheduleMustBeFuture"));
        return;
      }

      const inviteAvailable = await verifyInviteCode(normalizedValues.inviteCode);
      if (!inviteAvailable) {
        showInvalidSection("access");
        setStatus("invalid");
        return;
      }

      const payload = buildPayload(normalizedValues, selectedCoverTemplateUrl);
      const result = await createTournament(
        process.env.NEXT_PUBLIC_PLATFORM_ACTOR_USER_ID ?? "u_lisalexy",
        payload
      );

      if (!result) {
        setStatus("error");
        setFormMessage(t("create.failed"));
        return;
      }

      setCreatedTournamentSlug(result.slug);
      if (coverFile && !await uploadCreatedTournamentBanner(result.slug, coverFile)) {
        return;
      }

      router.push(`/tournaments/${result.slug}`);
    } catch (error) {
      if (error instanceof PlatformApiError && error.status === 403
        && error.message === "This account has no public tournament credits.") {
        showInvalidSection("access");
        setStatus("invalid");
        setFormMessage(t("create.publicCredits"));
        return;
      }
      if (error instanceof PlatformApiError && error.status === 409) {
        setStatus("invalid");
        if (error.message === t("create.duplicateTitle")) {
          showInvalidSection("main");
          setFormMessage(t("create.duplicateTitle"));
        } else if (error.message.toLowerCase().includes("private tournament")) {
          showInvalidSection("access");
          setFormMessage(t("organizer.privateAllowanceExhausted"));
        } else if (error.message === "Invite code is already taken.") {
          showInvalidSection("access");
          setInviteCodeStatus("taken");
          setFormMessage(t("create.taken"));
        } else {
          setFormMessage(t("create.failed"));
        }
        return;
      }
      if (error instanceof PlatformApiError && error.status === 422) {
        showInvalidSection("schedule");
        setStatus("invalid");
        setFormMessage(t("organizer.scheduleMustBeFuture"));
        return;
      }
      setStatus("error");
      setFormMessage(t("create.failed"));
    } finally {
      submitInFlightRef.current = false;
    }
  }

  async function uploadCreatedTournamentBanner(slug: string, file: File): Promise<boolean> {
    setStatus("saving");
    setFormMessage(t("organizer.bannerAccepted"));
    try {
      const accepted = await uploadTournamentBanner(slug, file);
      const descriptor = await waitForOwnedMedia(accepted.asset_id, {
        onStatus: (current) => {
          setFormMessage(current.status === "processing"
            ? t("organizer.bannerProcessing")
            : current.status === "pending"
              ? t("organizer.bannerQueued")
              : current.status === "ready"
                ? t("organizer.bannerReady")
                : t("organizer.bannerFailed"));
        }
      });
      if (descriptor.status === "failed") {
        setStatus("error");
        setFormMessage(t("organizer.bannerFailedRetry"));
        return false;
      }
      return true;
    } catch (error) {
      setStatus("error");
      setFormMessage(platformApiMessage(error, t("organizer.bannerFailedRetry")));
      return false;
    }
  }

  function update(next: Partial<CreateFormValues>) {
    if (submitInFlightRef.current || createdTournamentSlug) {
      return;
    }
    setValues((current) => ({ ...current, ...next }));
    setStatus("idle");
    setFormMessage(null);
  }

  function updateInviteCode(value: string) {
    if (submitInFlightRef.current || createdTournamentSlug) {
      return;
    }
    inviteCodeTouchedRef.current = true;
    inviteRequestGenerationRef.current += 1;
    resetInviteCopyState();
    update({ inviteCode: normalizeInviteCode(value) });
    setInviteCodeStatus("idle");
  }

  function updateSchedule(next: Partial<CreateFormValues>) {
    if (submitInFlightRef.current || createdTournamentSlug) {
      return;
    }
    setValues((current) => normalizeSchedule({ ...current, ...next }, serverNowMs));
    setStatus("idle");
    setFormMessage(null);
  }

  function toggleRank(rankCode: string) {
    if (submitInFlightRef.current || createdTournamentSlug) {
      return;
    }
    setValues((current) => {
      const exists = current.allowedRankCodes.includes(rankCode);
      const allowedRankCodes = exists
        ? current.allowedRankCodes.filter((code) => code !== rankCode)
        : sortRanksByStrengthDesc([...current.allowedRankCodes, rankCode]);
      return { ...current, allowedRankCodes };
    });
    setStatus("idle");
    setFormMessage(null);
  }

  function updateCover(file: File) {
    if (submitInFlightRef.current || createdTournamentSlug) {
      return;
    }
    if (file.size > TOURNAMENT_COVER_UPLOAD_MAX_BYTES) {
      setStatus("invalid");
      setFormMessage(t("organizer.bannerTooLarge"));
      return;
    }
    if (!TOURNAMENT_COVER_UPLOAD_TYPES.includes(file.type as typeof TOURNAMENT_COVER_UPLOAD_TYPES[number])) {
      setStatus("invalid");
      setFormMessage(t("create.fileType"));
      return;
    }
    setCoverFile(file);
    setSelectedCoverTemplateUrl("");
    setCoverPreviewUrl(URL.createObjectURL(file));
    setStatus("idle");
    setFormMessage(null);
  }

  function selectCoverTemplate(url: string) {
    if (submitInFlightRef.current || createdTournamentSlug) {
      return;
    }
    setCoverFile(null);
    setSelectedCoverTemplateUrl(url);
    setCoverPreviewUrl(url);
    setStatus("idle");
    setFormMessage(null);
  }

  function stepMaxParticipants(delta: number) {
    const currentValue = values.maxParticipants === String(UNLIMITED_PARTICIPANTS)
      ? 0
      : Number(values.maxParticipants || 0);
    update({ maxParticipants: String(Math.min(MAX_MANUAL_PARTICIPANTS, Math.max(1, currentValue + delta))) });
  }

  function updateMaxParticipants(value: string) {
    const parsedValue = Number(value);
    update({
      maxParticipants: value && Number.isFinite(parsedValue)
        ? String(Math.min(MAX_MANUAL_PARTICIPANTS, Math.max(1, Math.trunc(parsedValue))))
        : String(UNLIMITED_PARTICIPANTS)
    });
  }

  function updateMaxTeams(value: string) {
    const digits = value.replace(/\D/g, "").slice(0, 4);
    update({ maxTeams: digits ? String(Math.min(8192, Number(digits))) : "" });
  }

  function normalizeMaxTeams() {
    update({ maxTeams: String(roundTeamCountUp(Number(values.maxTeams || 2))) });
  }

  function stepMaxTeams(direction: -1 | 1) {
    if (!values.maxTeams || values.maxTeams === "8192") {
      update({ maxTeams: String(TEAM_COUNT_CHOICES[0]) });
      return;
    }
    const normalized = roundTeamCountUp(Number(values.maxTeams || 2));
    const index = TEAM_COUNT_CHOICES.indexOf(normalized as typeof TEAM_COUNT_CHOICES[number]);
    const nextIndex = Math.min(TEAM_COUNT_CHOICES.length - 1, Math.max(0, index + direction));
    update({ maxTeams: String(TEAM_COUNT_CHOICES[nextIndex]) });
  }

  async function refreshInviteCode() {
    if (submitInFlightRef.current || createdTournamentSlug) {
      return;
    }
    inviteCodeTouchedRef.current = true;
    resetInviteCopyState();
    const requestGeneration = ++inviteRequestGenerationRef.current;
    setInviteCodeStatus("checking");
    const suggestion = await generateInviteCode();
    if (requestGeneration !== inviteRequestGenerationRef.current || submitInFlightRef.current) {
      return;
    }
    setValues((current) => ({ ...current, inviteCode: suggestion.code }));
    setInviteCodeStatus(suggestion.verified ? "available" : "unknown");
  }

  async function copyInviteCode() {
    if (inviteCopied || !values.inviteCode) {
      return;
    }
    if (!await copyTextToClipboard(values.inviteCode)) {
      return;
    }
    if (inviteCopyTimerRef.current) {
      clearTimeout(inviteCopyTimerRef.current);
    }
    setInviteCopied(true);
    inviteCopyTimerRef.current = setTimeout(() => {
      setInviteCopied(false);
      inviteCopyTimerRef.current = null;
    }, COPY_CONFIRMATION_MS);
  }

  function resetInviteCopyState() {
    if (inviteCopyTimerRef.current) {
      clearTimeout(inviteCopyTimerRef.current);
      inviteCopyTimerRef.current = null;
    }
    setInviteCopied(false);
  }

  function verifyInviteCode(code: string): Promise<boolean> {
    const normalizedCode = normalizeInviteCode(code);
    const pending = checkingInviteRef.current;
    if (pending?.code === normalizedCode && pending.generation === inviteRequestGenerationRef.current) {
      return pending.request;
    }
    const generation = ++inviteRequestGenerationRef.current;
    const request = checkInvite(normalizedCode, generation).finally(() => {
      if (checkingInviteRef.current?.generation === generation) checkingInviteRef.current = null;
    });
    checkingInviteRef.current = { code: normalizedCode, generation, request };
    return request;
  }

  async function checkInvite(normalizedCode: string, requestGeneration: number): Promise<boolean> {
    if (normalizedCode.length < 10) {
      if (requestGeneration === inviteRequestGenerationRef.current) {
        setInviteCodeStatus("taken");
        setFormMessage(t("organizer.inviteCodeMinimum"));
      }
      return false;
    }
    setInviteCodeStatus("checking");
    try {
      const result = await checkTournamentInviteCode(normalizedCode);
      if (requestGeneration !== inviteRequestGenerationRef.current) {
        return false;
      }
      setValues((current) => ({ ...current, inviteCode: result.code || normalizedCode }));
      if (!result.available) {
        setInviteCodeStatus("taken");
        setFormMessage(t("create.taken"));
        return false;
      }
      setInviteCodeStatus("available");
      return true;
    } catch {
      if (requestGeneration !== inviteRequestGenerationRef.current) return false;
      setInviteCodeStatus("unknown");
      return true;
    }
  }

  const unlimitedParticipants = values.maxParticipants === String(UNLIMITED_PARTICIPANTS);
  const teams = roundTeamCountUp(Number(values.maxTeams));
  const scheduleIssue = scheduleError(values);
  const scheduleMinimums = getScheduleMinimums(values, serverNowMs);
  const titleInvalid = titleTouched && !titleSchema.safeParse(values.title).success;
  const codeValid = values.inviteCode.length >= 10;
  const accessInvalid = !codeValid || inviteCodeStatus === "taken"
    || !(values.visibility === "public" ? canCreatePublic : canCreatePrivate);
  const rankCount = values.allowedRankCodes.length;
  const teamLabel = teams === 8192 ? t("create.noLimit")
    : t([2, 3, 4].includes(teams % 10) && Math.floor(teams / 10) % 10 !== 1 ? "create.fewTeams" : "create.teamCount", { count: teams });
  const sections = [
    { id: "main", Icon: SlidersHorizontal, label: t("create.main"), invalid: titleInvalid,
      summary: titleInvalid ? t("create.checkTitle") : values.title.trim() || t("create.mainHint") },
    { id: "access", Icon: Users, label: t("create.access"), invalid: accessInvalid,
      summary: accessInvalid ? t("create.checkAccess") : `${t(values.visibility === "public" ? "common.public" : "create.private")} · ${teamLabel}` },
    { id: "schedule", Icon: Calendar, label: t("create.schedule"), invalid: !!scheduleIssue,
      summary: scheduleIssue ? t("create.checkDates") : `${formatDisplayDate(values.startsDate)}, ${values.startsAt}` },
    { id: "ranks", Icon: Layers, label: t("organizer.allowedRanks"), invalid: !rankCount,
      summary: !rankCount ? t("create.pickRanks") : rankCount === ranks.length ? t("organizer.allRanks")
        : t("create.rankCount", { count: rankCount, total: ranks.length }) },
    { id: "format", Icon: Gamepad2, label: t("create.format"),
      summary: t("create.summary", { match: values.matchFormat.toUpperCase(), final: values.finalFormat.toUpperCase() }) }
  ];

  return (
    <div className="create-workspace" data-server-now={serverNowIso}>
      <form id="create-tournament-form" aria-label={t("create.form")} aria-busy={status === "saving"} onSubmit={handleCreate}>
        <div className="creation-tabs" role="tablist" aria-label={t("create.sections")} aria-orientation={vertical ? "vertical" : "horizontal"}>
          {sections.map(({ id, Icon, label, summary, invalid }, index) => (
            <button type="button" role="tab" key={id} id={`tab-${id}`} aria-controls={`panel-${id}`}
              aria-selected={section === id} tabIndex={section === id ? 0 : -1}
              aria-labelledby={`label-${id}`} aria-describedby={`summary-${id}`}
              className={invalid ? "has-issue" : undefined} onClick={() => setSection(id)}
              onKeyDown={(event) => {
                const target = { ArrowRight: index + 1, ArrowDown: index + 1, ArrowLeft: index - 1,
                  ArrowUp: index - 1, Home: 0, End: sections.length - 1 }[event.key];
                if (target === undefined) return;
                event.preventDefault();
                const next = sections[(target + sections.length) % sections.length].id;
                setSection(next);
                document.getElementById(`tab-${next}`)?.focus();
              }}>
              <Icon size={21} aria-hidden="true" />
              <span><span id={`label-${id}`}>{label}</span><small id={`summary-${id}`}>{summary}</small></span>
            </button>
          ))}
        </div>
        <fieldset className="creation-stage" disabled={!!createdTournamentSlug || status === "saving"}>
          {sections.map(({ id, Icon, label }) => (
            <section key={id} id={`panel-${id}`} role="tabpanel" aria-labelledby={`tab-${id}`} hidden={section !== id}>
              {section === id && <>
                <h2><Icon aria-hidden="true" />{label}</h2>
                {section === "main" && <>
                  <div className="creation-pair">
                    <label>
                      <span>{t("create.title")} <small>{values.title.length}/{MAX_TITLE_LENGTH}</small></span>
                      <TitleInput value={values.title} invalid={titleInvalid} onChange={(title) => update({ title })} onBlur={() => setTitleTouched(true)} />
                    </label>
                    <label>
                      <span>{t("common.organizer")}</span>
                      <span className="creation-inline"><input value={values.organizerName} readOnly /><Lock size={18} aria-hidden="true" /></span>
                    </label>
                  </div>
                  <label>
                    <span>{t("create.description")} <small>{values.description.length}/{MAX_DESCRIPTION_LENGTH} · {countDescriptionLines(values.description)}/{MAX_DESCRIPTION_LINES}</small></span>
                    <textarea maxLength={MAX_DESCRIPTION_LENGTH} placeholder={t("create.descriptionPlaceholder")}
                      value={values.description} onChange={(event) => update({ description: normalizeTournamentDescription(event.target.value) })} />
                  </label>
                  <div>
                    <div className="creation-caption">{t("create.cover")} <small title={TOURNAMENT_COVER_UPLOAD_HINT}>{t("create.coverHint")}</small></div>
                    <div className="creation-thumbs">
                      {TOURNAMENT_COVER_TEMPLATES.map((template) => (
                        <button type="button" key={template.url} aria-label={template.label} title={template.label}
                          aria-pressed={selectedCoverTemplateUrl === template.url} onClick={() => selectCoverTemplate(template.url)}>
                          <CspImage alt="" fill src={tournamentCoverAssetUrl(template.url)} />
                          {selectedCoverTemplateUrl === template.url && <Check size={22} aria-hidden="true" />}
                        </button>
                      ))}
                      <label className="creation-upload" title={TOURNAMENT_COVER_UPLOAD_HINT}
                        onDragOver={(event) => event.preventDefault()} onDrop={(event) => {
                          event.preventDefault();
                          if (event.dataTransfer.files[0]) updateCover(event.dataTransfer.files[0]);
                        }}>
                        {coverFile && <CspImage alt="" fill src={coverPreviewUrl} />}
                        <Upload size={20} aria-hidden="true" />{t(coverFile ? "create.replace" : "create.upload")}
                        <input type="file" accept={TOURNAMENT_COVER_UPLOAD_TYPES.join(",")} aria-label={t("create.file")}
                          onChange={(event) => {
                            const file = event.currentTarget.files?.[0];
                            if (file) updateCover(file);
                            event.currentTarget.value = "";
                          }} />
                      </label>
                    </div>
                  </div>
                </>}
                {section === "access" && <>
                  <div>
                    <div className="creation-caption">
                      {t("create.visibility")}
                      <span className="visibility-info-wrap">
                        <button className="visibility-info-button" type="button" aria-label={t("create.info")}>i</button>
                        <span className="visibility-tooltip" role="tooltip">
                          <span>{t("organizer.privateMonthlyAllowance", { remaining: privateMonthlyRemaining, limit: privateMonthlyLimit })}</span>
                          {privateTournamentCredits > 0 && <span>{t("organizer.additionalPrivateCredits", { count: privateTournamentCredits })}</span>}
                          <span>{t(canCreatePublic ? "organizer.publicCreationAllowed" : "organizer.publicCreationContact")}</span>
                        </span>
                      </span>
                    </div>
                    <div className="creation-options" role="group" aria-label={t("create.visibility")}>
                      <button aria-pressed={values.visibility === "private"} disabled={!canCreatePrivate}
                        aria-label={t(canCreatePrivate ? "create.private" : "create.privateLocked")}
                        type="button" onClick={() => update({ visibility: "private" })}>
                        <Lock size={18} aria-hidden="true" />{t("create.private")}
                      </button>
                      <button aria-pressed={values.visibility === "public"} disabled={!canCreatePublic}
                        aria-label={t(canCreatePublic ? "create.public" : "create.publicLocked")}
                        type="button" onClick={() => update({ visibility: "public" })}>
                        <Globe size={18} aria-hidden="true" />{t("common.public")}
                      </button>
                    </div>
                  </div>
                  <div>
                    <label className="creation-caption" htmlFor="create-code">{t("create.code")} <small>{t("create.codeHint")}</small></label>
                    <div className="creation-inline">
                      <input id="create-code" maxLength={24} value={values.inviteCode} aria-invalid={inviteCodeStatus === "taken"}
                        onChange={(event) => updateInviteCode(event.target.value)} onBlur={() => void verifyInviteCode(values.inviteCode)} />
                      <button aria-label={t("create.generate")} type="button" onClick={() => void refreshInviteCode()}><RefreshCcw size={18} /></button>
                      <button aria-label={t(inviteCopied ? "create.copied" : "create.copy")} disabled={inviteCopied || !values.inviteCode}
                        type="button" onClick={() => void copyInviteCode()}>
                        {inviteCopied ? <Check aria-hidden="true" size={17} /> : <Copy aria-hidden="true" size={17} />}
                      </button>
                    </div>
                  </div>
                  <div className="creation-pair">
                    <LimitInput teams value={values.maxTeams} max={8192} onChange={updateMaxTeams} onBlur={normalizeMaxTeams}
                      onStep={stepMaxTeams} onReset={() => update({ maxTeams: "8192" })} />
                    <LimitInput value={unlimitedParticipants ? "" : values.maxParticipants} max={MAX_MANUAL_PARTICIPANTS}
                      onChange={updateMaxParticipants} onStep={stepMaxParticipants}
                      onReset={() => update({ maxParticipants: String(UNLIMITED_PARTICIPANTS) })} />
                  </div>
                </>}
                {section === "schedule" && <div className="creation-schedule">
                  <span>{t("create.moscow")}</span>
                    <ScheduleField label={t("create.close")} dateValue={values.registrationClosesDate} timeValue={values.registrationClosesAt} minDate={scheduleMinimums.registration.date} minTime={scheduleMinimums.registration.time} onDateChange={(registrationClosesDate) => updateSchedule({ registrationClosesDate })} onTimeChange={(registrationClosesAt) => updateSchedule({ registrationClosesAt })} />
                    <ScheduleField label={t("create.ready")} dateValue={values.checkInStartsDate} timeValue={values.checkInStartsAt} minDate={scheduleMinimums.checkIn.date} minTime={scheduleMinimums.checkIn.time} onDateChange={(checkInStartsDate) => updateSchedule({ checkInStartsDate })} onTimeChange={(checkInStartsAt) => updateSchedule({ checkInStartsAt })} />
                    <ScheduleField label={t("create.formation")} dateValue={values.teamsFormDate} timeValue={values.teamsFormAt} minDate={scheduleMinimums.teams.date} minTime={scheduleMinimums.teams.time} onDateChange={(teamsFormDate) => updateSchedule({ teamsFormDate })} onTimeChange={(teamsFormAt) => updateSchedule({ teamsFormAt })} />
                    <ScheduleField label={t("create.start")} dateValue={values.startsDate} timeValue={values.startsAt} minDate={scheduleMinimums.start.date} minTime={scheduleMinimums.start.time} onDateChange={(startsDate) => updateSchedule({ startsDate })} onTimeChange={(startsAt) => updateSchedule({ startsAt })} />
                    <div role="group" aria-label={t("organizer.tournamentEnd")} className="schedule-field schedule-end">
                      <span className="schedule-label">{t("organizer.tournamentEnd")}</span>
                      <div className="date-time-row">
                        <SchedulePicker
                          label={t("organizer.endDate")}
                          min={values.startsDate}
                          type="date"
                          value={values.endsOn}
                          onChange={(endsOn) => updateSchedule({ endsOn })}
                        />
                      </div>
                    </div>
                  {scheduleIssue ? <p className="schedule-error" role="alert">{t(scheduleIssue)}</p> : null}
                </div>}
                {section === "ranks" && <>
                  <div className="creation-caption">
                    {t("create.selected", { count: rankCount, total: ranks.length })}
                    <div className="creation-actions">
                      <button type="button" onClick={() => update({ allowedRankCodes: ranks.map((rank) => rank.code) })}>{t("create.all")}</button>
                      <button type="button" onClick={() => update({ allowedRankCodes: [] })}>{t("create.none")}</button>
                    </div>
                  </div>
                  <div className="creation-ranks">
                    {ranks.map((rank) => (
                      <button key={rank.code} type="button" aria-pressed={values.allowedRankCodes.includes(rank.code)} onClick={() => toggleRank(rank.code)}>
                        <CspImage alt="" width={56} height={56} src={deadlockRankIconPath(rank.code)} onError={(event) => {
                          if (event.currentTarget.getAttribute("src") !== deadlockRankPlaceholderPath) {
                            event.currentTarget.src = deadlockRankPlaceholderPath;
                          }
                        }} />
                        {rank.label}
                      </button>
                    ))}
                  </div>
                  {!rankCount && <span role="alert">{t("create.pickRanks")}</span>}
                </>}
                {section === "format" && (["matchFormat", "finalFormat"] as const).map((field) => {
                  const label = t(field === "matchFormat" ? "create.match" : "organizer.finalFormat");
                  return (
                    <div key={field}>
                      <div className="creation-caption">{label}<small>{t(`create.${values[field]}`)}</small></div>
                      <div className="creation-options" role="group" aria-label={label}>
                        {(["bo1", "bo3", "bo5"] as const).map((format) => (
                          <button key={format} type="button" aria-pressed={values[field] === format} onClick={() => update({ [field]: format })}>
                            {format.toUpperCase()}
                          </button>
                        ))}
                      </div>
                    </div>
                  );
                })}
              </>}
            </section>
          ))}
        </fieldset>
      </form>
      <aside aria-label={t("create.preview")}>
        <div>
          <h2><Eye aria-hidden="true" />{t("organizer.previewCard")}</h2>
          <CreateTournamentTicket title={values.title.trim()} owner={values.organizerName}
            avatarUrl={organizerAvatarUrl} avatarMedia={organizerAvatarMedia} coverUrl={coverPreviewUrl}
            serverNowMs={serverNowMs} startsAt={toMoscowIso(values.startsDate, values.startsAt)}
            endsOn={values.endsOn} registrationEnds={toMoscowIso(values.registrationClosesDate, values.registrationClosesAt)}
            teams={teams} participants={unlimitedParticipants ? null : Number(values.maxParticipants)} rankCodes={values.allowedRankCodes} />
        </div>
        {formMessage && <div role={status === "saving" ? "status" : "alert"}>{formMessage}</div>}
        <button
          className="primary-button"
          disabled={status === "saving" || (values.visibility === "public" ? !canCreatePublic : !canCreatePrivate)}
          form="create-tournament-form"
          type={createdTournamentSlug ? "button" : "submit"}
          onClick={createdTournamentSlug && coverFile ? () => {
            void uploadCreatedTournamentBanner(createdTournamentSlug, coverFile).then((uploaded) => {
              if (uploaded) {
                router.push(`/tournaments/${createdTournamentSlug}`);
              }
            });
          } : undefined}
        >
          {status === "saving"
            ? t("organizer.bannerWorking")
            : createdTournamentSlug ? t("organizer.bannerRetry") : t("organizer.createTournamentButton")}
        </button>
        {createdTournamentSlug && status === "error" && (
          <Link className="secondary-button" href={`/tournaments/${createdTournamentSlug}`} prefetch={false}>
            {t("organizer.viewDetail")}
          </Link>
        )}
      </aside>
    </div>
  );
}

function TitleInput({ value, invalid, onChange, onBlur }: {
  value: string;
  invalid: boolean;
  onChange: (value: string) => void;
  onBlur: () => void;
}) {
  const { t } = useI18n();
  const composing = useRef(false);
  const titleRef = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const input = titleRef.current;
    function protectSelection(event: InputEvent) {
      if (event.inputType === "insertText" && !event.isComposing && !composing.current
        && event.data && !event.data.replace(INVALID_TITLE_CHARACTERS, "")) {
        event.preventDefault();
      }
    }
    input?.addEventListener("beforeinput", protectSelection);
    return () => input?.removeEventListener("beforeinput", protectSelection);
  }, []);
  const [draft, setDraft] = useState<string | null>(null);

  function commit(input: HTMLInputElement) {
    const next = normalizeTournamentTitle(input.value);
    if (input.value !== next) {
      const cursor = normalizeTournamentTitle(input.value.slice(0, input.selectionStart ?? input.value.length)).length;
      input.value = next;
      input.setSelectionRange(cursor, cursor);
    }
    onChange(next);
  }

  return (
    <input ref={titleRef} value={draft ?? value} maxLength={MAX_TITLE_LENGTH} placeholder={t("create.titlePlaceholder")}
      aria-invalid={invalid} spellCheck={false} onBlur={onBlur}
      onCompositionStart={() => { composing.current = true; }}
      onCompositionEnd={(event) => {
        composing.current = false;
        setDraft(null);
        commit(event.currentTarget);
      }}
      onChange={(event) => {
        if (composing.current) setDraft(event.currentTarget.value);
        else commit(event.currentTarget);
      }}
      onPaste={(event) => {
        if (composing.current) return;
        event.preventDefault();
        const input = event.currentTarget;
        const start = input.selectionStart ?? value.length;
        const end = input.selectionEnd ?? start;
        const available = MAX_TITLE_LENGTH - value.length + end - start;
        const text = event.clipboardData.getData("text/plain").replace(INVALID_TITLE_CHARACTERS, "");
        const inserted = (start ? text : text.trimStart()).slice(0, available);
        if (!inserted) return;
        input.setRangeText(inserted, start, end, "end");
        commit(input);
      }} />
  );
}

function LimitInput({ teams = false, value, max, onChange, onBlur, onStep, onReset }: {
  teams?: boolean;
  value: string;
  max: number;
  onChange: (value: string) => void;
  onBlur?: () => void;
  onStep: (direction: -1 | 1) => void;
  onReset: () => void;
}) {
  const { t } = useI18n();
  const unlimited = teams ? value === String(max) : !value;
  const id = teams ? "create-teams" : "create-registrations";
  return (
    <div>
      <label className="creation-caption" htmlFor={id}>{t(teams ? "create.teams" : "create.registrations")}</label>
      <div className="creation-limit">
        <div className="creation-inline">
          <button type="button" onClick={() => onStep(-1)} aria-label={t(teams ? "create.decreaseTeams" : "create.decrease")}><Minus size={17} /></button>
          <input id={id} type="number" inputMode="numeric" min={teams ? 2 : 1} max={max}
            aria-label={teams ? t("tournament.teamLimit") : undefined}
            placeholder={t("create.noLimit")} value={unlimited ? "" : value}
            onChange={(event) => onChange(event.target.value)} onBlur={onBlur} />
          <button type="button" onClick={() => onStep(1)} aria-label={t(teams ? "create.increaseTeams" : "create.increase")}><Plus size={17} /></button>
        </div>
        <button type="button" aria-label={t(teams ? "create.teams" : "create.unlimited")} aria-pressed={unlimited} onClick={onReset}>
          <InfinityIcon aria-hidden="true" size={23} />
        </button>
      </div>
    </div>
  );
}

function ScheduleField({
  label,
  dateValue,
  timeValue,
  minDate,
  minTime,
  onDateChange,
  onTimeChange
}: {
  label: string;
  dateValue: string;
  timeValue: string;
  minDate?: string;
  minTime?: string;
  onDateChange: (value: string) => void;
  onTimeChange: (value: string) => void;
}) {
  const { t } = useI18n();

  return (
    <div role="group" aria-label={label} className="schedule-field">
      <span className="schedule-label">{label}</span>
      <div className="date-time-row">
        <SchedulePicker
          label={t("organizer.scheduleDate")}
          min={minDate}
          type="date"
          value={dateValue}
          onChange={onDateChange}
        />
        <SchedulePicker
          label={t("organizer.scheduleTime")}
          labelSuffix={t("organizer.scheduleTimeZone")}
          min={dateValue === minDate ? minTime : undefined}
          type="time"
          value={timeValue}
          onChange={onTimeChange}
        />
      </div>
    </div>
  );
}

function SchedulePicker({
  label,
  labelSuffix,
  min,
  type,
  value,
  onChange
}: {
  label: string;
  labelSuffix?: string;
  min?: string;
  type: "date" | "time";
  value: string;
  onChange: (value: string) => void;
}) {
  const pickerRef = useRef<HTMLDivElement | null>(null);
  const selectedTimeRef = useRef<HTMLButtonElement | null>(null);
  const [open, setOpen] = useState(false);
  const [visibleMonth, setVisibleMonth] = useState(() => (
    monthStart(value || min || dateStringFromUtc(new Date()))
  ));

  useEffect(() => {
    if (type === "date" && value) {
      setVisibleMonth(monthStart(value));
    }
  }, [type, value]);

  useEffect(() => {
    if (!open) {
      return;
    }
    function closeFromOutside(event: PointerEvent) {
      if (!pickerRef.current?.contains(event.target as Node)) {
        setOpen(false);
      }
    }
    function closeFromKeyboard(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setOpen(false);
      }
    }
    document.addEventListener("pointerdown", closeFromOutside);
    document.addEventListener("keydown", closeFromKeyboard);
    return () => {
      document.removeEventListener("pointerdown", closeFromOutside);
      document.removeEventListener("keydown", closeFromKeyboard);
    };
  }, [open]);

  useEffect(() => {
    if (open && type === "time") {
      selectedTimeRef.current?.scrollIntoView({ block: "nearest" });
    }
  }, [open, type]);

  const { t } = useI18n();
  const PickerIcon = type === "date" ? Calendar : Clock;
  const displayValue = value ? (type === "date" ? formatDisplayDate(value) : value) : t("create.select");
  const timeOptions = open && type === "time" ? buildTimeOptions(min) : [];
  const previousMonthDisabled = Boolean(min && monthStart(visibleMonth) <= monthStart(min));

  return (
    <div className="schedule-input" ref={pickerRef}>
      <span>{label}{labelSuffix ? <> <span className="create-label-suffix">{labelSuffix}</span></> : null}</span>
      <button
        aria-expanded={open}
        aria-haspopup={type === "date" ? "dialog" : "listbox"}
        aria-label={labelSuffix ? `${label} ${labelSuffix}` : label}
        className={open ? "schedule-picker active" : "schedule-picker"}
        data-picker-min={min ?? ""}
        data-picker-type={type}
        data-picker-value={value}
        type="button"
        onClick={() => setOpen((current) => !current)}
      >
        <span className="schedule-display">{displayValue}</span>
        <PickerIcon aria-hidden="true" size={17} />
      </button>
      {open && type === "date" ? (
        <div aria-label={t("create.pickDate")} className="schedule-popover schedule-calendar" role="dialog">
          <div className="schedule-calendar-head">
            <button
              aria-label={t("create.previousMonth")}
              disabled={previousMonthDisabled}
              type="button"
              onClick={() => setVisibleMonth(shiftMonth(visibleMonth, -1))}
            >
              ‹
            </button>
            <strong>{formatMonthLabel(visibleMonth)}</strong>
            <button
              aria-label={t("create.nextMonth")}
              type="button"
              onClick={() => setVisibleMonth(shiftMonth(visibleMonth, 1))}
            >
              ›
            </button>
          </div>
          <div className="schedule-calendar-grid schedule-calendar-weekdays" aria-hidden="true">
            {t("create.week").split(" ").map((weekday) => <span key={weekday}>{weekday}</span>)}
          </div>
          <div className="schedule-calendar-grid">
            {buildCalendarCells(visibleMonth).map((dateValue, index) => dateValue ? (
              <button
                aria-label={formatDisplayDate(dateValue)}
                className={dateValue === value ? "selected" : ""}
                disabled={Boolean(min && dateValue < min)}
                key={dateValue}
                type="button"
                onClick={() => {
                  onChange(dateValue);
                  setOpen(false);
                }}
              >
                {Number(dateValue.slice(-2))}
              </button>
            ) : <span aria-hidden="true" key={`empty-${index}`} />)}
          </div>
        </div>
      ) : null}
      {open && type === "time" ? (
        <div aria-label={t("create.pickTime")} className="schedule-popover schedule-time-options" role="listbox">
          {timeOptions.map((timeValue) => (
            <button
              aria-selected={timeValue === value}
              className={timeValue === value ? "selected" : ""}
              key={timeValue}
              ref={timeValue === value ? selectedTimeRef : undefined}
              role="option"
              type="button"
              onClick={() => {
                onChange(timeValue);
                setOpen(false);
              }}
            >
              {timeValue}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function buildTimeOptions(minTime?: string): string[] {
  const minimumMinutes = minTime ? roundTimeUpToTen(timeToMinutes(minTime)) : 0;
  const options: string[] = [];
  for (let minutes = minimumMinutes; minutes < 24 * 60; minutes += 10) {
    options.push(`${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`);
  }
  return options;
}

function timeToMinutes(value: string): number {
  const [hours = "0", minutes = "0"] = value.split(":");
  return Math.min(24 * 60 - 1, Math.max(0, Number(hours) * 60 + Number(minutes)));
}

function roundTimeUpToTen(minutes: number): number {
  return Math.ceil(minutes / 10) * 10;
}

function buildCalendarCells(monthValue: string): Array<string | null> {
  const [year, month] = monthValue.split("-").map(Number);
  const firstDay = new Date(Date.UTC(year, month - 1, 1));
  const leadingEmptyCells = (firstDay.getUTCDay() + 6) % 7;
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  return [
    ...Array.from({ length: leadingEmptyCells }, () => null),
    ...Array.from({ length: daysInMonth }, (_, index) => (
      dateStringFromUtc(new Date(Date.UTC(year, month - 1, index + 1)))
    )),
  ];
}

function monthStart(dateValue: string): string {
  return `${dateValue.slice(0, 7)}-01`;
}

function shiftMonth(monthValue: string, delta: number): string {
  const [year, month] = monthValue.split("-").map(Number);
  return dateStringFromUtc(new Date(Date.UTC(year, month - 1 + delta, 1)));
}

function dateStringFromUtc(date: Date): string {
  return date.toISOString().slice(0, 10);
}

function formatMonthLabel(monthValue: string): string {
  const [year, month] = monthValue.split("-").map(Number);
  return new Intl.DateTimeFormat("ru-RU", {
    month: "long",
    timeZone: "UTC",
    year: "numeric",
  }).format(new Date(Date.UTC(year, month - 1, 1)));
}

function buildPayload(values: CreateFormValues, coverUrl: string | null): TournamentCreatePayload {
  const startsAt = toMoscowIso(values.startsDate, values.startsAt);

  return {
    title: values.title.trim(),
    description: values.description.trim(),
    cover_url: coverUrl,
    visibility: values.visibility,
    invite_code: normalizeInviteCode(values.inviteCode) || null,
    status: "registration_open",
    bracket_type: "single_elimination",
    match_format: values.matchFormat,
    final_format: values.finalFormat,
    participant_mode: "solo",
    allowed_rank_codes: values.allowedRankCodes,
    starts_at: startsAt,
    ends_on: values.endsOn,
    max_participants: values.maxParticipants ? Number(values.maxParticipants) : null,
    teams_count: roundTeamCountUp(Number(values.maxTeams || 2)),
    schedule: {
      registration_starts_at: null,
      registration_closes_at: toMoscowIso(values.registrationClosesDate, values.registrationClosesAt),
      check_in_starts_at: toMoscowIso(values.checkInStartsDate, values.checkInStartsAt),
      teams_form_at: toMoscowIso(values.teamsFormDate, values.teamsFormAt),
      starts_at: startsAt,
      timezone: "Europe/Moscow"
    }
  };
}

function buildDefaultValues(serverNowMs: number): CreateFormValues {
  const defaultDate = moscowPartsFromMs(serverNowMs + 24 * 60 * 60 * 1000).date;
  return {
    title: "",
    organizerName: "",
    description: "",
    visibility: "private",
    inviteCode: "",
    registrationClosesDate: defaultDate,
    registrationClosesAt: "18:00",
    checkInStartsDate: defaultDate,
    checkInStartsAt: "18:30",
    teamsFormDate: defaultDate,
    teamsFormAt: "19:00",
    startsDate: defaultDate,
    startsAt: "20:30",
    endsOn: defaultDate,
    maxParticipants: String(UNLIMITED_PARTICIPANTS),
    maxTeams: "8192",
    allowedRankCodes: ranks.map((rank) => rank.code),
    matchFormat: "bo1",
    finalFormat: "bo3"
  };
}

function roundTeamCountUp(value: number): typeof TEAM_COUNT_CHOICES[number] {
  const normalized = Number.isFinite(value) ? Math.max(2, Math.min(8192, Math.ceil(value))) : 2;
  return TEAM_COUNT_CHOICES.find((count) => count >= normalized) ?? TEAM_COUNT_CHOICES.at(-1)!;
}

function canUserCreatePublic(user: PlatformUser): boolean {
  return Boolean(
    user.can_create_public_tournaments
    || (user.public_tournament_credits ?? 0) > 0
    || user.roles.includes("admin")
    || user.roles.includes("superadmin")
  );
}

async function generateInviteCode(): Promise<{ code: string; verified: boolean }> {
  try {
    const result = await suggestTournamentInviteCode();
    return { code: result.code || fallbackInviteCode(), verified: Boolean(result.available) };
  } catch {
    return { code: fallbackInviteCode(), verified: false };
  }
}

function fallbackInviteCode(): string {
  const alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  const bytes = new Uint32Array(10);
  if (typeof crypto !== "undefined" && crypto.getRandomValues) {
    crypto.getRandomValues(bytes);
  } else {
    for (let index = 0; index < bytes.length; index += 1) {
      bytes[index] = Math.floor(Math.random() * alphabet.length);
    }
  }
  return Array.from(bytes, (value) => alphabet[value % alphabet.length]).join("");
}

function normalizeInviteCode(value: string): string {
  return value.toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 24);
}

function normalizeTournamentTitle(value: string): string {
  return value.replace(INVALID_TITLE_CHARACTERS, "").replace(/^\s+/, "").slice(0, MAX_TITLE_LENGTH);
}

function normalizeTournamentDescription(value: string): string {
  const normalized = value.replace(/\r\n?/g, "\n").slice(0, MAX_DESCRIPTION_LENGTH);
  const lines = normalized
    .split("\n")
    .flatMap((line) => line.length > 0 ? chunkLine(line, MAX_DESCRIPTION_LINE_LENGTH) : [""])
    .slice(0, MAX_DESCRIPTION_LINES);
  return lines.join("\n").slice(0, MAX_DESCRIPTION_LENGTH);
}

function countDescriptionLines(value: string): number {
  return value.length === 0 ? 0 : value.split("\n").length;
}

function chunkLine(value: string, maxLength: number): string[] {
  const chunks: string[] = [];
  for (let index = 0; index < value.length; index += maxLength) {
    chunks.push(value.slice(index, index + maxLength));
  }
  return chunks;
}

function scheduleError(values: CreateFormValues): string | null {
  const registrationClose = parseMoscowMs(values.registrationClosesDate, values.registrationClosesAt);
  const checkInStart = parseMoscowMs(values.checkInStartsDate, values.checkInStartsAt);
  const teamsForm = parseMoscowMs(values.teamsFormDate, values.teamsFormAt);
  const startsAt = parseMoscowMs(values.startsDate, values.startsAt);
  if (registrationClose === null || checkInStart === null || teamsForm === null || startsAt === null
    || checkInStart < registrationClose || teamsForm > startsAt) return "organizer.scheduleOrder";
  if (teamsForm - checkInStart < 10 * 60 * 1000) return "organizer.readyDurationMinimum";
  if (teamsForm - checkInStart > 24 * 60 * 60 * 1000) return "organizer.readyDurationMaximum";
  if (values.endsOn < values.startsDate) return "organizer.endBeforeStart";
  return null;
}

function isScheduleInFuture(values: CreateFormValues, serverNowMs: number): boolean {
  return [
    parseMoscowMs(values.registrationClosesDate, values.registrationClosesAt),
    parseMoscowMs(values.checkInStartsDate, values.checkInStartsAt),
    parseMoscowMs(values.teamsFormDate, values.teamsFormAt),
    parseMoscowMs(values.startsDate, values.startsAt)
  ].every((value) => value !== null && value > serverNowMs);
}

function normalizeSchedule(values: CreateFormValues, serverNowMs: number): CreateFormValues {
  const next = { ...values };
  let registrationClose = parseMoscowMs(next.registrationClosesDate, next.registrationClosesAt);
  if (registrationClose === null || registrationClose <= serverNowMs) {
    const parts = moscowPartsFromMs(nextTenMinuteBoundary(serverNowMs));
    next.registrationClosesDate = parts.date;
    next.registrationClosesAt = parts.time;
    registrationClose = parseMoscowMs(next.registrationClosesDate, next.registrationClosesAt);
  }
  const checkInStart = parseMoscowMs(next.checkInStartsDate, next.checkInStartsAt);
  if (registrationClose !== null && (checkInStart === null || checkInStart < registrationClose)) {
    const parts = moscowPartsFromMs(registrationClose);
    next.checkInStartsDate = parts.date;
    next.checkInStartsAt = parts.time;
  }

  const normalizedCheckInStart = parseMoscowMs(next.checkInStartsDate, next.checkInStartsAt);
  const teamsForm = parseMoscowMs(next.teamsFormDate, next.teamsFormAt);
  if (normalizedCheckInStart !== null) {
    const minTeamsForm = normalizedCheckInStart + 10 * 60 * 1000;
    if (teamsForm === null || teamsForm < minTeamsForm) {
      const parts = moscowPartsFromMs(minTeamsForm);
      next.teamsFormDate = parts.date;
      next.teamsFormAt = parts.time;
    }
  }

  const normalizedTeamsForm = parseMoscowMs(next.teamsFormDate, next.teamsFormAt);
  const startsAt = parseMoscowMs(next.startsDate, next.startsAt);
  if (normalizedTeamsForm !== null && (startsAt === null || startsAt < normalizedTeamsForm)) {
    const parts = moscowPartsFromMs(normalizedTeamsForm);
    next.startsDate = parts.date;
    next.startsAt = parts.time;
  }
  if (next.endsOn < next.startsDate) {
    next.endsOn = next.startsDate;
  }

  return next;
}

function getScheduleMinimums(values: CreateFormValues, serverNowMs: number): {
  registration: { date?: string; time?: string };
  checkIn: { date?: string; time?: string };
  teams: { date?: string; time?: string };
  start: { date?: string; time?: string };
} {
  const registrationClose = parseMoscowMs(values.registrationClosesDate, values.registrationClosesAt);
  const checkInStart = parseMoscowMs(values.checkInStartsDate, values.checkInStartsAt);
  const teamsForm = parseMoscowMs(values.teamsFormDate, values.teamsFormAt);

  return {
    registration: moscowPartsFromMs(nextTenMinuteBoundary(serverNowMs)),
    checkIn: registrationClose === null ? {} : moscowPartsFromMs(registrationClose),
    teams: checkInStart === null ? {} : moscowPartsFromMs(checkInStart + 10 * 60 * 1000),
    start: teamsForm === null ? {} : moscowPartsFromMs(teamsForm)
  };
}

function nextTenMinuteBoundary(timestampMs: number): number {
  const intervalMs = 10 * 60 * 1000;
  return Math.floor(timestampMs / intervalMs) * intervalMs + intervalMs;
}

function moscowPartsFromMs(timestampMs: number): { date: string; time: string } {
  const localIso = new Date(timestampMs + 3 * 60 * 60 * 1000).toISOString();
  return {
    date: localIso.slice(0, 10),
    time: localIso.slice(11, 16)
  };
}

function parseMoscowMs(dateValue: string, timeValue: string): number | null {
  if (!dateValue || !timeValue) {
    return null;
  }
  const timestamp = new Date(toMoscowIso(dateValue, timeValue)).getTime();
  return Number.isFinite(timestamp) ? timestamp : null;
}

function toMoscowIso(dateValue: string, timeValue: string): string {
  const [year = "2026", month = "06", day = "07"] = dateValue.split("-");
  const [hours = "00", minutes = "00"] = timeValue.split(":");
  return `${year.padStart(4, "20")}-${month.padStart(2, "0")}-${day.padStart(2, "0")}T${hours.padStart(2, "0")}:${minutes.padStart(2, "0")}:00+03:00`;
}
