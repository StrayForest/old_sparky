import { createServer } from "node:http";

const host = process.env.MOCK_PLATFORM_API_HOST ?? "127.0.0.1";
const port = Number(process.env.MOCK_PLATFORM_API_PORT ?? 3199);
const now = "2026-06-07T12:00:00Z";
const defaultReadyCheckServerTime = "2026-06-07T15:35:00Z";
const mockCsrfToken = `mock.${"c".repeat(64)}`;
let mockMediaSequence = 0;
const mockMediaAssets = new Map();
const deadlockHeroNames = [
  "Abrams", "Apollo", "Bebop", "Billy", "Calico", "Celeste", "The Doorman", "Drifter",
  "Dynamo", "Graves", "Grey Talon", "Haze", "Holliday", "Infernus", "Ivy", "Kelvin",
  "Lady Geist", "Lash", "McGinnis", "Mina", "Mirage", "Mo & Krill", "Paradox", "Paige",
  "Pocket", "Rem", "Seven", "Shiv", "Silver", "Sinclair", "Venator", "Victor", "Vindicta",
  "Viscous", "Vyper", "Warden", "Wraith", "Yamato", "Source New Hero"
];
const deadlockRankNames = [
  "Eternus", "Ascendant", "Phantom", "Oracle", "Emissary", "Ritualist", "Mystic",
  "Sentinel", "Acolyte", "Seeker", "Initiate"
];
const mockGameAssetsEtag = '"mock-game-assets-v1"';

const tournaments = [
  {
    id: "t_night_veil_5",
    slug: "night-veil-open-5",
    name: "Night Veil Open #5",
    description: "Night Veil Open #5 - турнир Deadlock для игроков платформы.\nРегистрируйтесь, подтверждайте участие и следите за сеткой.",
    cover_url: null,
    visibility: "public",
    status: "registration_open",
    format_slug: "solo",
    organizer_user_id: "u_night_veil",
    organizer_display_name: "Night Veil Esports",
    participant_count: 32,
    allowed_ranks: ["Initiate", "Seeker", "Acolyte", "Sentinel", "Mystic", "Ritualist", "Emissary", "Oracle", "Phantom", "Ascendant"],
    max_participants: 64,
    teams_count: 8,
    current_user_participant_status: null,
    registration_starts_at: "2026-06-01T15:00:00Z",
    registration_closes_at: "2026-06-07T15:30:00Z",
    ready_check_starts_at: "2026-06-07T15:30:00Z",
    ready_check_ends_at: "2026-06-07T16:00:00Z",
    captain_selection_starts_at: "2026-06-07T16:00:00Z",
    starts_at: "2026-06-07T17:30:00Z",
    ends_on: "2026-06-09",
    match_format: "bo3",
    final_format: "bo3",
    created_at: now,
    available_next_statuses: ["registration_closed", "cancelled"]
  },
  {
    id: "t_citadel",
    slug: "citadel-clash-3",
    name: "Citadel Clash #3",
    description: "Citadel Clash #3 - турнир Deadlock для игроков платформы.",
    cover_url: null,
    visibility: "public",
    status: "registration_closed",
    format_slug: "solo",
    organizer_user_id: "u_citadel",
    organizer_display_name: "Citadel Esports",
    participant_count: 128,
    allowed_ranks: ["Initiate", "Seeker", "Acolyte", "Sentinel", "Mystic", "Ritualist", "Emissary", "Oracle", "Ascendant"],
    max_participants: 128,
    teams_count: 16,
    current_user_participant_status: null,
    registration_starts_at: "2026-05-10T14:00:00Z",
    registration_closes_at: "2026-05-20T12:00:00Z",
    ready_check_starts_at: "2026-05-20T12:00:00Z",
    ready_check_ends_at: "2026-05-20T12:30:00Z",
    captain_selection_starts_at: "2026-05-20T12:30:00Z",
    starts_at: "2026-05-20T14:00:00Z",
    match_format: "bo3",
    final_format: "bo3",
    created_at: now,
    available_next_statuses: ["registration_open", "in_progress", "cancelled"]
  }
];

const bracketManagerTournament = {
  ...tournaments[0],
  id: "t_bracket_manager_smoke",
  slug: "bracket-manager-smoke",
  name: "Bracket Manager Smoke",
  status: "in_progress"
};

const largeTournament = {
  ...tournaments[0],
  id: "t_large_board",
  slug: "large-board-smoke",
  name: "Large Board",
  status: "in_progress",
  teams_count: 64,
  participant_count: 448,
  max_participants: 448
};

function largeBracket(view, count = largeTournament.teams_count, summary = false) {
  const detail = view === "detail";
  const teams = Array.from({ length: count }, (_, index) => {
    const seed = index + 1;
    return {
      id: `board-team-${seed}`,
      name: `Команда ${seed}`,
      seed,
      starter_strength: 7200 - seed,
      starter_average_strength: (7200 - seed) / 6,
      captain_id: `player-${seed}-0`,
      color: null,
      emblem: null,
      members: detail && !summary ? Array.from({ length: 7 }, (_, slot) => ({
        user_id: `player-${seed}-${slot}`,
        handle: `player-${seed}-${slot}`,
        is_captain: slot === 0,
        is_substitute: slot === 6,
        rank: "Phantom",
        subrank: 4,
        avatar_url: null
      })) : []
    };
  });
  const matches = [];
  // Each earlier home team advanced. The final is still playable.
  for (let round = 1, step = 1; !detail && step < teams.length; round++, step *= 2) {
    const final = step * 2 === teams.length;
    for (let i = 0; i < teams.length; i += step * 2) {
      const order = i / (step * 2) + 1;
      const home = teams[i];
      const away = teams[i + step];
      matches.push({
        id: `match-${round}-${order}`,
        round_number: round,
        match_order: order,
        sequence_number: matches.length + 1,
        team_a_id: home.id,
        team_b_id: away.id,
        home_label: home.name,
        away_label: away.name,
        home_source_match_id: round === 1 ? null : `match-${round - 1}-${2 * order - 1}`,
        away_source_match_id: round === 1 ? null : `match-${round - 1}-${2 * order}`,
        score_a: final ? null : 2,
        score_b: final ? null : 1,
        home_score: final ? null : 2,
        away_score: final ? null : 1,
        winner_team_id: final ? null : home.id,
        winner_side: final ? null : "home",
        status: final ? "scheduled" : "completed",
        match_format: "bo3",
        ready: final,
        scheduled_at: null
      });
    }
  }
  return {
    tournament_id: largeTournament.id,
    tournament_status: largeTournament.status,
    revision: 63,
    status: "ready",
    can_manage: false,
    capabilities: { can_manage: false, can_schedule_matches: false, can_report_matches: false },
    teams,
    matches
  };
}

function additionalStarters(prefix, count) {
  return Array.from({ length: count }, (_, index) => ({
    user_id: `u_${prefix}_${index}`, handle: `${prefix}Player${index + 1}`, avatar_url: null,
    rank: "Phantom", subrank: index + 1, role: "Support", is_captain: false, is_substitute: false
  }));
}

const teams = [
  {
    id: "1",
    name: "Aqua Wardens",
    seed: 1,
    starter_strength: 6827.0,
    starter_average_strength: 6827.0,
    captain_id: "u_lisalexy",
    color: null,
    emblem: null,
    members: [
      { user_id: "u_lisalexy", handle: "lisalexy", avatar_url: "/assets/heroes/Abrams.png", rank: "Phantom", subrank: 6, role: "Carry", is_captain: true, is_substitute: false },
      { user_id: "u_mid", handle: "Midnight", avatar_url: "/assets/heroes/Haze.png", rank: "Phantom", subrank: 4, role: "Semi-Carry", is_captain: false, is_substitute: false },
      ...additionalStarters("Aqua", 4),
      { user_id: "u_void", handle: "VoidRider", avatar_url: "/assets/heroes/Seven.png", rank: "Oracle", subrank: 2, role: "Support", is_captain: false, is_substitute: true }
    ]
  },
  {
    id: "2",
    name: "Neon Revenants",
    seed: 2,
    starter_strength: 6316.0,
    starter_average_strength: 6316.0,
    captain_id: "u_shadow",
    color: null,
    emblem: null,
    members: [
      { user_id: "u_shadow", handle: "ShadowHawk", avatar_url: "/assets/heroes/Kelvin.png", rank: "Oracle", subrank: 5, role: "Carry", is_captain: true, is_substitute: false },
      { user_id: "u_echo", handle: "EchoBlade", avatar_url: null, rank: "Emissary", subrank: 3, role: "Semi-Support", is_captain: false, is_substitute: false },
      ...additionalStarters("Neon", 4),
      { user_id: "u_comet", handle: "Comet", avatar_url: null, rank: "Oracle", subrank: 4, role: "Support", is_captain: false, is_substitute: true }
    ]
  }
];

const profile = {
  user_id: "u_lisalexy",
  display_name: "lisalexy",
  handle: "lisalexy",
  avatar_url: null,
  banner_url: null,
  avatar_media: null,
  banner_media: null,
  bio: null,
  contact_email: "player@example.com",
  region: "Finland, Kannus",
  steam_id: "76561198000000000",
  discord_account: "lisalexy#4821",
  captain_team_name: "OldTeam",
  deadlock_profile: {
    user_id: "u_lisalexy",
    rank: "Eternus",
    subrank: 6,
    playtime: "3000+",
    roles: ["Carry", "Semi-Carry", "Support"],
    pool: ["Abrams", "Apollo", "Bebop"],
    captain_priority: "neutral",
    updated_at: now
  }
};

function json(response, status, payload, headers = {}) {
  response.writeHead(status, {
    "content-type": "application/json",
    ...headers
  });
  response.end(JSON.stringify(payload));
}

function authenticated(request) {
  return (request.headers.cookie ?? "").includes("deadlock_platform_session=");
}

function headerAvatarUrl(request) {
  return (request.headers.cookie ?? "").includes("header-avatar-smoke=1")
    ? "/assets/heroes/Abrams.png"
    : null;
}

function actorForRequest(request) {
  const cookie = request.headers.cookie ?? "";
  if (cookie.includes("non-admin-principal-smoke=1")) {
    return {
      id: "u_non_admin",
      email: "player-only@example.test",
      display_name: "Player Only",
      roles: ["authenticated_user", "player"]
    };
  }
  if (cookie.includes("steam-only-smoke=1")) {
    return {
      id: "u_steam_only",
      email: null,
      display_name: "SteamPlayer",
      roles: ["authenticated_user", "player"],
      steam_id: "76561198999999999",
      has_password: false
    };
  }
  if (cookie.includes("password-only-smoke=1")) {
    return {
      id: "u_password_only",
      email: "password@example.test",
      display_name: "PasswordPlayer",
      roles: ["authenticated_user", "player"],
      has_password: true
    };
  }
  if (cookie.includes("limited-creator-smoke=1")) {
    return {
      id: "u_limited_creator",
      email: "limited@example.test",
      display_name: "LimitedCreator",
      roles: ["authenticated_user", "player"]
    };
  }
  if (cookie.includes("team-unassigned-smoke=1")) {
    return {
      id: "u_unassigned",
      email: "bench@example.test",
      display_name: "BenchPlayer",
      roles: ["authenticated_user", "player"]
    };
  }
  if (cookie.includes("commitment-blocked-smoke=1")) {
    return {
      id: "u_commitment_blocked",
      email: "committed@example.test",
      display_name: "CommittedPlayer",
      roles: ["authenticated_user", "player"]
    };
  }
  if (authenticated(request)) {
    if (cookie.includes("bracket-membership=reserve")) {
      return {
        id: "u_void",
        email: "reserve@example.test",
        display_name: "VoidRider",
        roles: ["authenticated_user", "player"]
      };
    }
    return {
      id: "u_lisalexy",
      email: "player@example.com",
      display_name: "lisalexy",
      roles: ["authenticated_user", "player", "admin", "superadmin"]
    };
  }
  return null;
}

function participantStatusForRequest(request) {
  const cookie = request.headers.cookie ?? "";
  if (cookie.includes("registration-smoke=1")) {
    return null;
  }
  return actorForRequest(request) ? "registered" : null;
}

function tournamentPage(url) {
  const status = url.searchParams.get("status");
  const search = (url.searchParams.get("search") ?? "").trim().toLowerCase();
  const ranks = url.searchParams.getAll("rank");
  const dateSort = url.searchParams.get("date_sort");
  const limit = Math.max(1, Number(url.searchParams.get("limit") ?? 9));
  const cursor = url.searchParams.get("cursor");
  const start = cursor ? Math.max(0, Number(cursor)) : 0;
  let items = tournaments.filter((tournament) => (
    (!status || tournament.status === status)
    && (!search || `${tournament.name} ${tournament.organizer_display_name}`.toLowerCase().includes(search))
    && (!ranks.length || ranks.some((rank) => tournament.allowed_ranks.includes(rank)))
  ));
  if (dateSort === "nearest" || dateSort === "farthest") {
    items = [...items].sort((left, right) => {
      const order = Date.parse(left.starts_at) - Date.parse(right.starts_at);
      return dateSort === "nearest" ? order : -order;
    });
  }
  const pageItems = items.slice(start, start + limit);
  const nextCursor = start + pageItems.length < items.length
    ? String(start + pageItems.length)
    : null;
  return { items: pageItems, limit, hasMore: nextCursor !== null, nextCursor };
}

function canManageBracket(request, slug) {
  const role = (request.headers.cookie ?? "").match(/bracket-viewer=(admin|owner|organizer|player|guest)\b/)?.[1];
  if (role) return role === "admin" || role === "owner";
  return slug === bracketManagerTournament.slug || (request.headers.cookie ?? "").includes("bracket-manager-smoke=1");
}

const managerTeams = [...teams, ...["Night Owls", "Solaris"].map((name, index) => {
  const members = additionalStarters(name.replace(" ", ""), 7);
  members[0].is_captain = true;
  members[6].is_substitute = true;
  return { ...teams[index], id: String(index + 3), seed: index + 3, name, captain_id: members[0].user_id, members };
})];

function bracketPayload(slug, canManage = false, includeTeams = true, summary = false, eliminated = false) {
  const assigned = slug === bracketManagerTournament.slug ? managerTeams : teams;
  const tournamentStatus = tournaments.find((item) => item.slug === slug)?.status
    ?? bracketManagerTournament.status;
  const terminal = tournamentStatus === "completed" || tournamentStatus === "cancelled";
  const matches = ["night-veil-open-5", bracketManagerTournament.slug].includes(slug) ? [{
    id: "m_night_final",
    round_number: 1,
    match_order: 1,
    sequence_number: 1,
    team_a_id: "1",
    team_b_id: "2",
    home_label: "Aqua Wardens",
    away_label: "Neon Revenants",
    score_a: 0,
    score_b: 1,
    home_score: 0,
    away_score: 1,
    winner_team_id: null,
    winner_side: null,
    home_source_match_id: null,
    away_source_match_id: null,
    status: "live",
    match_format: "bo3",
    ready: true,
    scheduled_at: null
  }] : [];
  if (slug === bracketManagerTournament.slug) {
    matches.push(
      {
        ...matches[0],
        id: "m_night_second",
        team_a_id: "3",
        team_b_id: "4",
        home_label: assigned[2].name,
        away_label: assigned[3].name,
        status: "scheduled",
        score_a: null, score_b: null, home_score: null, away_score: null,
        match_order: 2,
        sequence_number: 2
      },
      {
        ...matches[0],
        id: "m_night_grand_final",
        status: "scheduled",
        score_a: null, score_b: null, home_score: null, away_score: null,
        round_number: 2,
        match_order: 1,
        sequence_number: 3,
        team_a_id: null,
        team_b_id: null,
        home_label: "Победитель четвертьфинала 1",
        away_label: "Победитель четвертьфинала 2",
        home_source_match_id: "m_night_final",
        away_source_match_id: "m_night_second",
        ready: false
      }
    );
    if (eliminated) {
      Object.assign(matches[0], {
        status: "completed", ready: false, score_b: 2, away_score: 2, winner_team_id: "2", winner_side: "away"
      });
      matches[2].team_a_id = "2";
    }
  }
  return {
    tournament_id: slug === bracketManagerTournament.slug
      ? bracketManagerTournament.id
      : tournaments.find((item) => item.slug === slug)?.id ?? "",
    tournament_status: tournamentStatus,
    status: ["night-veil-open-5", bracketManagerTournament.slug].includes(slug) ? "ready" : "pending",
    revision: 0,
    can_manage: canManage,
    capabilities: {
      can_manage: canManage && !terminal,
      can_schedule_matches: canManage && !terminal,
      can_report_matches: canManage && !terminal
        && (tournamentStatus === "registration_closed" || tournamentStatus === "in_progress")
    },
    teams: !includeTeams ? [] : summary ? assigned.map((team) => ({ ...team, members: [] })) : assigned,
    matches
  };
}

function readyPayload(tournament) {
  return {
    active_round: tournament?.status === "registration_open" ? {
      id: 1,
      tournament_id: tournament.id,
      status: "active",
      eligible_participant_count: tournament.participant_count,
      ready_count: 0,
      declined_count: 0,
      initiated_by_user_id: null,
      created_at: now,
      closed_at: null,
      current_user_choice: null
    } : null,
    latest_round: null
  };
}

function serverTimeForRequest(request) {
  const cookie = request.headers.cookie ?? "";
  if (cookie.includes("ready-check-timer-distant-smoke=1")) {
    return "2026-05-07T15:30:00Z";
  }
  if (cookie.includes("registration-deadline-session")) {
    return "2026-06-07T15:59:50Z";
  }
  if (cookie.includes("ready-check-timer-before-smoke=1")) {
    return "2026-06-07T15:29:00Z";
  }
  if (cookie.includes("ready-check-timer-at-smoke=1")) {
    return "2026-06-07T15:29:00Z";
  }
  if (cookie.includes("ready-check-timer-after-smoke=1")) {
    return "2026-06-07T15:30:20Z";
  }
  if (cookie.includes("ready-check-timer-expired-smoke=1")) {
    return "2026-06-07T16:00:00Z";
  }
  if (cookie.includes("ready-check-timer-end-boundary-smoke=1")) {
    return "2026-06-07T15:59:00Z";
  }
  return defaultReadyCheckServerTime;
}

const server = createServer((request, response) => {
  const url = new URL(request.url ?? "/", `http://${host}:${port}`);
  const path = url.pathname.replace(/\/$/, "") || "/";

  if (path === "/api/v1/health/live" || path === "/api/v1/health/ready") {
    json(response, 200, { status: "ok", service: "platform-api-mock" });
    return;
  }
  if (path === "/api/v1/auth/security-config") {
    json(response, 200, {
      public_registration_enabled: true,
      email_verification_required: true,
      turnstile_mode: "off",
      turnstile_site_key: null,
      steam_login_enabled: true,
      google_login_enabled: false
    }, { "cache-control": "no-store" });
    return;
  }
  if (path === "/api/v1/auth/csrf") {
    json(
      response,
      authenticated(request) ? 200 : 401,
      authenticated(request) ? { csrf_token: mockCsrfToken } : { detail: "Not authenticated." },
      { "cache-control": "no-store" }
    );
    return;
  }
  if (path === "/api/v1/auth/password-reset/request" && request.method === "POST") {
    json(response, 202, { accepted: true }, { "cache-control": "no-store" });
    return;
  }
  if (path === "/api/v1/auth/password-reset/confirm" && request.method === "POST") {
    json(response, 200, { accepted: true }, { "cache-control": "no-store" });
    return;
  }
  if (path === "/api/v1/auth/email-verification/resend" && request.method === "POST") {
    json(response, 202, { accepted: true }, { "cache-control": "no-store" });
    return;
  }
  if (path === "/api/v1/auth/email-verification/confirm" && request.method === "POST") {
    json(response, 200, {
      user: {
        id: "u_lisalexy",
        email: "player@example.com",
        display_name: "lisalexy",
        status: "active",
        created_at: now,
        roles: ["authenticated_user", "player"],
        can_create_public_tournaments: false
      },
      expires_at: "2026-06-08T12:00:00Z"
    }, { "cache-control": "no-store" });
    return;
  }
  if (
    (path === "/api/v1/auth/email-link/request" || path === "/api/v1/auth/email-link/resend")
    && request.method === "POST"
  ) {
    json(response, 202, { accepted: true, retry_after_seconds: 60 }, { "cache-control": "no-store" });
    return;
  }
  if (path === "/api/v1/auth/email-link/confirm" && request.method === "POST") {
    json(response, 200, {
      id: "u_steam_only",
      email: "linked@example.test",
      display_name: "SteamPlayer",
      status: "active",
      created_at: now,
      roles: ["authenticated_user", "player"],
      can_create_public_tournaments: false,
      steam_id: "76561198999999999",
      steam_linked: true,
      has_password: false
    }, { "cache-control": "no-store" });
    return;
  }
  if (path === "/api/v1/content/game-assets") {
    if ((request.headers["if-none-match"] ?? "")
      .split(",")
      .map((value) => value.trim().replace(/^W\//, ""))
      .includes(mockGameAssetsEtag)) {
      response.writeHead(304, {
        etag: mockGameAssetsEtag,
        "cache-control": "public, max-age=900, stale-while-revalidate=86400",
        vary: "Accept-Encoding",
      });
      response.end();
      return;
    }
    json(response, 200, {
      heroes: deadlockHeroNames.map((name) => ({
        name,
        image_url: name === "Abrams"
          ? "/assets/heroes/missing-source-for-fallback-test.png"
          : name === "Source New Hero"
            ? "/assets/heroes/Abrams.png"
          : `/api/v1/content/game-assets/heroes/${encodeURIComponent(name)}.png`,
        source_available: true
      })),
      ranks: deadlockRankNames.map((name) => ({
        name,
        image_url: `/api/v1/content/game-assets/ranks/${encodeURIComponent(name)}.webp`,
        source_available: true
      }))
    }, {
      etag: mockGameAssetsEtag,
      "cache-control": "public, max-age=900, stale-while-revalidate=86400",
      vary: "Accept-Encoding",
    });
    return;
  }
  const heroImageMatch = path.match(/^\/api\/v1\/content\/game-assets\/heroes\/(.+)\.png$/);
  if (heroImageMatch) {
    const heroName = decodeURIComponent(heroImageMatch[1]);
    const localName = heroName === "Source New Hero"
      ? "placeholder.svg"
      : `${heroName.replaceAll(" ", "_")}.png`;
    response.writeHead(307, { location: `/assets/heroes/${encodeURIComponent(localName)}` });
    response.end();
    return;
  }
  const rankImageMatch = path.match(/^\/api\/v1\/content\/game-assets\/ranks\/(.+)\.webp$/);
  if (rankImageMatch) {
    const rankName = decodeURIComponent(rankImageMatch[1]);
    const localName = deadlockRankNames.includes(rankName) ? rankName : "Initiate";
    response.writeHead(307, { location: `/assets/ranks/${localName}.webp` });
    response.end();
    return;
  }
  if (path === "/api/v1/content/home") {
    json(response, 200, {
      patches: Array.from({ length: 4 }, (_, index) => ({
        id: index === 0 ? "1836506165584438" : `183650616558443${index}`,
        title: `Minor Update - 07-${String(9 - index).padStart(2, "0")}-2026`,
        excerpt: "Обновлены игровые системы и баланс героев.",
        published_at: `2026-07-${String(9 - index).padStart(2, "0")}T12:00:00Z`,
        url: `https://store.steampowered.com/news/app/1422450/view/183650616558443${index}`
      })),
      videos: Array.from({ length: 4 }, (_, index) => ({
        id: `video00000${index}`,
        title: `Old Sparky Deadlock #${index + 1}`,
        published_at: `2026-07-${String(20 - index).padStart(2, "0")}T12:00:00Z`,
        url: `https://www.youtube.com/watch?v=video00000${index}`,
        thumbnail_url: `https://i${2 + (index % 2)}.ytimg.com/vi/video00000${index}/hqdefault.jpg`
      })),
      generated_at: now,
      patches_available: true,
      videos_available: true
    });
    return;
  }
  if (path === "/api/v1/content/patch-index") {
    json(response, 200, {
      patches: Array.from({ length: 4 }, (_, index) => ({
        id: index === 0 ? "1836506165584438" : `183650616558443${index}`,
        published_at: `2026-07-${String(9 - index).padStart(2, "0")}T12:00:00Z`
      }))
    }, { "cache-control": "public, max-age=60, stale-while-revalidate=300" });
    return;
  }
  if (path === "/api/v1/content/patches/1836506165584438") {
    json(response, 200, {
      id: "1836506165584438",
      title: "Minor Update - 07-09-2026",
      published_at: "2026-07-09T12:00:00Z",
      url: "https://store.steampowered.com/news/app/1422450/view/1836506165584438",
      content: "Urn speed reduced",
      sections: [{
        kind: "general",
        title: "Общие изменения",
        hero_name: null,
        changes: [
          "Movement smoothing improved",
          "https://clan.fastly.steamstatic.com/images/45164767/f6a6d5724077ee5ea7b3b3701f4af907c9517df4.png",
          "Таблицы лидеров рейтингового режима:",
          "Мы переработали серверную часть таблиц лидеров, чтобы исправить многочисленные ошибки.",
          "Теперь у каждого рейтингового сезона будет своя таблица лидеров.",
          "Чтобы попасть в таблицу лидеров, необходимо сыграть в этом сезоне не менее 50 матчей рейтингового режима за последние 30 дней.",
          "Чтобы попасть в таблицу лидеров конкретного героя, необходимо сыграть за этого героя не менее 15 матчей рейтингового режима за последние 30 дней.",
          "Бета сезона 2 начинается сегодня — увидимся там!",
          "Проверка наград:",
          "Награды доступны после входа в игру."
        ],
        change_groups: [
          { heading_index: 2, description_start: 3, description_end: 7 },
          { heading_index: 8, description_start: 9, description_end: 10 }
        ],
        abilities: []
      }, {
        kind: "objective",
        title: "Urn",
        hero_name: null,
        objective_key: "urn",
        objective_icon_url: "https://assets-bucket.deadlock-api.com/assets-api-res/icons/minimap/soul_jar_marker_psd.png",
        changes: ["Speed reduced"],
        abilities: []
      }, {
        kind: "objective",
        title: "Unstable Rift",
        hero_name: null,
        objective_key: "unstable_rift",
        objective_icon_url: null,
        changes: ["Rift Troopers health increased"],
        abilities: []
      }, {
        kind: "objective",
        title: "Mid Boss",
        hero_name: null,
        objective_key: "mid_boss",
        objective_icon_url: "https://assets-bucket.deadlock-api.com/assets-api-res/icons/minimap/mid_boss.png",
        changes: ["Mid Boss health increased"],
        abilities: []
      }, {
        kind: "item",
        title: "Crushing Fists",
        hero_name: null,
        item_name: "Crushing Fists",
        item_category: "weapon",
        item_icon_url: "https://deadlock.io/assets/game/panorama/images/items/weapon/crushing_fists_psd.png",
        changes: ["Stun duration increased"],
        abilities: []
      }, {
        kind: "hero",
        title: "The Doorman",
        hero_name: "The Doorman",
        hero_display_name: "Привратник",
        hero_presentation_kind: "introduction",
        hero_image_url: "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/doorman.png",
        hero_description: "Хозяин дверей и скрытых проходов.",
        hero_metadata_pending: true,
        changes: ["Doorway duration reduced"],
        abilities: [{
          name: "Doorway",
          presentation_kind: "balance",
          display_name: "Проход",
          description: "Создаёт дверь между двумя точками.",
          stats: [{ label: "Перезарядка", value: "30 с" }],
          icon_url: "https://assets-bucket.deadlock-api.com/assets-api-res/images/abilities/doorman_doorway.png",
          changes: ["Cooldown increased"]
        }]
      }]
    });
    return;
  }
  if ((path === "/api/v1/tournaments" || path === "/api/v1/tournaments/mine") && request.method === "GET") {
    const page = tournamentPage(url);
    json(response, 200, page.items, {
      "x-limit": String(page.limit),
      "x-has-more": String(page.hasMore),
      ...(page.nextCursor ? { "x-next-cursor": page.nextCursor } : {})
    });
    return;
  }
  if (path === "/api/v1/tournaments/invites/suggest-code") {
    json(response, 200, { code: "SMOKE2026X", available: true });
    return;
  }
  if (path === "/api/v1/tournaments/invites/code-status") {
    json(response, 200, { code: url.searchParams.get("code") ?? "", available: true });
    return;
  }
  const workspaceMatch = path.match(/^\/api\/v1\/tournaments\/([^/]+)\/workspace$/);
  if (workspaceMatch && request.method === "GET") {
    const tournament = [...tournaments, bracketManagerTournament, largeTournament]
      .find((item) => item.slug === workspaceMatch[1]);
    const workspaceView = url.searchParams.get("workspace_view");
    const largeBoard = tournament === largeTournament && workspaceView === "bracket_board";
    if (tournament === largeTournament && workspaceView !== "detail" &&
        (!largeBoard || url.searchParams.get("participants_limit") !== "0"
          || url.searchParams.get("include_current_user") !== "false")) {
      json(response, 400, { detail: "Expected compact bracket workspace." });
      return;
    }
    if (
      !tournament
      && (request.headers.cookie ?? "").includes("delayed-unknown-tournament-smoke=1")
    ) {
      setTimeout(() => {
        json(response, 404, { detail: "Tournament not found." });
      }, 250);
      return;
    }
    const actor = actorForRequest(request);
    const membership = actor && tournament === bracketManagerTournament
      ? request.headers.cookie?.match(/bracket-membership=(disqualified|withdrawn|eliminated|reserve)\b/)?.[1] : undefined;
    const inactive = membership === "disqualified" || membership === "withdrawn";
    const empty = request.headers.cookie?.includes("empty-registrations-smoke=1");
    const previewOwner = actor && !inactive && participantStatusForRequest(request) ? actor.id : null;
    json(
      response,
      tournament ? 200 : 404,
      tournament ? {
        tournament: {
          ...tournament,
          ...(empty ? { participant_count: 0 } : {}),
          ...(tournament === bracketManagerTournament && url.searchParams.get("invite_code") === "BRACKET2026"
            ? { visibility: "invite_only", invite_code: "BRACKET2026" } : {}),
          ...((request.headers.cookie ?? "").includes("registered-closed-smoke=1") ? { status: "registration_closed" } : {}),
          current_user_participant_status: inactive ? membership : participantStatusForRequest(request),
          ...(membership ? {
            current_user_team_id: inactive ? null : "1",
            current_user_is_substitute: membership === "reserve"
          } : {})
        },
        current_user: actor ? {
          id: actor.id,
          email: actor.email,
          display_name: actor.display_name,
          status: "active",
          created_at: now,
          roles: actor.roles,
          can_create_public_tournaments: actor.roles.includes("admin") || actor.roles.includes("superadmin"),
          public_tournament_credits: 2,
          private_tournament_credits: 4
        } : null,
        current_user_active_commitment: (request.headers.cookie ?? "").includes("commitment-blocked-smoke=1")
          ? {
              id: "commitment_active",
              tournament_id: (request.headers.cookie ?? "").includes("same-tournament-smoke=1") ? tournament.id : "t_active_cup",
              tournament_slug: "active-cup",
              tournament_name: "Active Cup",
              assignment_run_id: "assignment_active",
              team_id: "7",
              team_name: "Синие",
              activated_at: now
            }
          : null,
        participants: [],
        participants_total: 0,
        participants_limit: Number(url.searchParams.get("participants_limit") ?? 25),
        participants_offset: Number(url.searchParams.get("participants_offset") ?? 0),
        participants_has_more: false,
        participants_available: true,
        registration_preview: empty ? [] : ["Abrams", "Kelvin", "Ivy", "Haze", "Seven", "Warden"].slice(0, previewOwner ? 6 : 5).map((hero, index) => ({
          user_id: index === 0 && previewOwner ? previewOwner : `registrant-${index}`,
          avatar_url: `/assets/heroes/${hero}.png`
        })),
        server_time: serverTimeForRequest(request),
        bracket: tournament === largeTournament ? largeBracket(workspaceView,
          (request.headers.cookie ?? "").includes("full-size-bracket=1") ? 8192 : 64,
          url.searchParams.get("teams_view") === "summary") : bracketPayload(
          tournament.slug,
          canManageBracket(request, tournament.slug),
          !(request.headers.cookie ?? "").includes("teams-pending-smoke=1"),
          workspaceView === "bracket_board",
          membership === "eliminated"
        ),
        ready_check: largeBoard || (request.headers.cookie ?? "").includes("ready-check-timer-missing-state-smoke=1")
          ? null
          : readyPayload(tournament),
        auto_assignment: largeBoard ? null : { latest_run: null, published_run: null }
      } : { detail: "Tournament not found." }
    );
    return;
  }
  const participantMatch = path.match(/^\/api\/v1\/tournaments\/([^/]+)\/participants$/);
  if (participantMatch && request.method === "GET") {
    json(response, 200, [], {
      "x-total-count": "0",
      "x-limit": url.searchParams.get("limit") ?? "25",
      "x-offset": url.searchParams.get("offset") ?? "0",
      "x-has-more": "false"
    });
    return;
  }
  const bracketMatch = path.match(/^\/api\/v1\/tournaments\/([^/]+)\/bracket$/);
  if (bracketMatch && request.method === "GET") {
    const slug = bracketMatch[1];
    const etag = '"mock-bracket-revision-0"';
    const requestEtag = request.headers["if-none-match"] ?? "";
    if (requestEtag === etag || requestEtag === `W/${etag}`) {
      response.writeHead(304, {
        etag,
        "cache-control": "private, no-cache",
        vary: "Cookie, Accept-Encoding"
      });
      response.end();
      return;
    }
    const teamId = url.searchParams.get("team_id");
    const payload = slug === largeTournament.slug
      ? largeBracket("detail", (request.headers.cookie ?? "").includes("full-size-bracket=1") ? 8192 : 64)
      : bracketPayload(slug, canManageBracket(request, slug));
    json(
      response,
      200,
      teamId && url.searchParams.get("teams_view") === "full"
        ? { ...payload, matches: [], teams: payload.teams.filter((team) => team.id === teamId) }
        : payload,
      {
        etag,
        "cache-control": "private, no-cache",
        vary: "Cookie, Accept-Encoding"
      }
    );
    return;
  }
  const readyMatch = path.match(/^\/api\/v1\/tournaments\/([^/]+)\/deadlock\/ready-check$/);
  if (readyMatch) {
    const tournament = tournaments.find((item) => item.slug === readyMatch[1]);
    json(response, 200, readyPayload(tournament));
    return;
  }
  if (/^\/api\/v1\/tournaments\/[^/]+\/deadlock\/auto-assignment$/.test(path)) {
    json(response, 200, { latest_run: null, published_run: null, locked_run: null });
    return;
  }
  const tournamentMatch = path.match(/^\/api\/v1\/tournaments\/([^/]+)$/);
  if (tournamentMatch && request.method === "GET") {
    const tournament = tournaments.find((item) => item.slug === tournamentMatch[1]);
    json(
      response,
      tournament ? 200 : 404,
      tournament ? {
        ...tournament,
        current_user_participant_status: participantStatusForRequest(request)
      } : { detail: "Tournament not found." }
    );
    return;
  }
  if (path === "/api/v1/auth/bootstrap") {
    if ((request.headers.cookie ?? "").includes("users-me-malformed-smoke=1")) {
      json(response, 200, { id: "u_malformed", display_name: "Malformed User" });
      return;
    }
    if ((request.headers.cookie ?? "").includes("users-me-unavailable-smoke=1")) {
      json(response, 503, { detail: "Current-user service unavailable." });
      return;
    }
    const actor = actorForRequest(request);
    json(response, actor ? 200 : 401, actor ? {
      id: actor.id,
      email: actor.email,
      display_name: actor.display_name,
      status: "active",
      created_at: now,
      roles: actor.roles,
      can_create_public_tournaments: actor.roles.includes("admin")
        || actor.roles.includes("superadmin"),
      public_tournament_credits: actor.id === "u_limited_creator" ? 0 : 2,
      private_tournament_credits: 4,
      avatar_url: headerAvatarUrl(request),
      avatar_media: null
    } : { detail: "Not authenticated." });
    return;
  }
  if (path === "/api/v1/users/me") {
    if ((request.headers.cookie ?? "").includes("users-me-malformed-smoke=1")) {
      json(response, 200, {
        id: "u_malformed",
        email: null,
        display_name: "Malformed User",
        status: "active",
        created_at: now,
        roles: ["player"],
        can_create_public_tournaments: "yes",
        steam_id: 76561198000000000,
        steam_linked: "true",
        has_password: "false"
      });
      return;
    }
    if ((request.headers.cookie ?? "").includes("users-me-unavailable-smoke=1")) {
      json(response, 503, { detail: "Current-user service unavailable." });
      return;
    }
    const actor = actorForRequest(request);
    json(response, actor ? 200 : 401, actor ? {
      id: actor.id,
      email: actor.email,
      display_name: actor.display_name,
      status: "active",
      created_at: now,
      roles: actor.roles,
      can_create_public_tournaments: actor.roles.includes("admin") || actor.roles.includes("superadmin"),
      public_tournament_credits: actor.id === "u_limited_creator" ? 0 : 2,
      private_tournament_credits: (request.headers.cookie ?? "").includes("private-allowance-exhausted-smoke=1") ? 0 : 4,
      private_tournament_monthly_remaining: (request.headers.cookie ?? "").includes("private-monthly-used-smoke=1")
        || (request.headers.cookie ?? "").includes("private-allowance-exhausted-smoke=1") ? 0 : 1,
      private_tournament_monthly_limit: 1,
      steam_id: actor.steam_id ?? (actor.id === "u_lisalexy" ? "76561198000000000" : null),
      steam_linked: Boolean(actor.steam_id || actor.id === "u_lisalexy"),
      has_password: actor.has_password ?? true,
      avatar_url: headerAvatarUrl(request),
      avatar_media: null,
      can_unlink_steam: Boolean(actor.email && (actor.has_password ?? true))
    } : { detail: "Not authenticated." });
    return;
  }
  const profileMediaMatch = path.match(/^\/api\/v1\/profiles\/me\/(avatar|team-avatar|banner)$/u);
  const tournamentMediaMatch = path.match(/^\/api\/v1\/tournaments\/([^/]+)\/banner$/u);
  if ((profileMediaMatch || tournamentMediaMatch) && request.method === "POST") {
    request.resume();
    mockMediaSequence += 1;
    const purpose = profileMediaMatch
      ? `profile_${profileMediaMatch[1].replace("-", "_")}`
      : "tournament_banner";
    const assetId = `00000000-0000-4000-8000-${String(mockMediaSequence).padStart(12, "0")}`;
    mockMediaAssets.set(assetId, purpose);
    json(response, 202, {
      asset_id: assetId,
      status: "pending",
      status_url: `/api/v1/media/${assetId}/status`
    });
    return;
  }
  if ((profileMediaMatch || tournamentMediaMatch) && request.method === "DELETE") {
    json(response, 202, { asset_id: null, status: "deleted" });
    return;
  }
  const mediaStatusMatch = path.match(/^\/api\/v1\/media\/([^/]+)\/status$/u);
  if (mediaStatusMatch) {
    const purpose = mockMediaAssets.get(mediaStatusMatch[1]);
    const variants = purpose === "profile_avatar" || purpose === "profile_team_avatar"
      ? [128, 256, 512].map((width) => ({
          name: `avatar-${width}`,
          width,
          height: width,
          byte_size: 1024,
          url: `/assets/heroes/Abrams.png?prepared=${width}`
        }))
      : purpose === "profile_banner"
        ? [960, 1920].map((width) => ({
            name: `banner-${width}`,
            width,
            height: width / 4,
            byte_size: 2048,
            url: `/assets/tournament-covers/tournament-cover-template-2-v1.webp?prepared=${width}`
          }))
        : [560, 1120].map((width) => ({
            name: `banner-${width}`,
            width,
            height: width / 4,
            byte_size: 2048,
            url: `/assets/tournament-covers/tournament-cover-template-3-v1.webp?prepared=${width}`
          }));
    json(response, purpose ? 200 : 404, purpose ? {
      asset_id: mediaStatusMatch[1],
      purpose,
      status: "ready",
      error_code: null,
      variants
    } : { detail: "Media asset not found." });
    return;
  }
  if (path === "/api/v1/profiles/me") {
    if ((request.headers.cookie ?? "").includes("profile-unavailable-smoke=1")) {
      json(response, 503, { detail: "Profile service unavailable." });
      return;
    }
    const actor = actorForRequest(request);
    json(response, authenticated(request) ? 200 : 401, authenticated(request) ? {
      ...profile,
      id: actor?.id ?? profile.user_id,
      user_id: actor?.id ?? profile.user_id,
      account_email: actor?.email ?? null,
      display_name: actor?.display_name ?? "lisalexy",
      avatar_url: null,
      banner_url: null,
      avatar_media: null,
      banner_media: null,
      contact_email: actor?.email ?? null,
      region: "Finland, Kannus",
      steam_id: actor?.steam_id ?? (actor?.id === "u_lisalexy" ? "76561198000000000" : null),
      steam_linked: Boolean(actor?.steam_id || actor?.id === "u_lisalexy"),
      discord_account: "lisalexy#4821",
      captain_team_name: "OldTeam"
    } : { detail: "Not authenticated." });
    return;
  }
  if (path === "/api/v1/profiles/me/deadlock") {
    json(response, authenticated(request) ? 200 : 401, authenticated(request) ? profile.deadlock_profile : { detail: "Not authenticated." });
    return;
  }
  if (path === "/api/v1/profiles/public/lisalexy") {
    json(response, 200, profile);
    return;
  }
  const tournamentProfileMatch = path.match(/^\/api\/v1\/tournaments\/night-veil-open-5\/profiles\/(u_shadow|u_echo|u_lisalexy)$/);
  if (tournamentProfileMatch) {
    if (!authenticated(request) || (request.headers.cookie ?? "").includes("private-profile-missing-smoke=1")) {
      json(response, 404, { detail: "Tournament participant profile not found." });
      return;
    }
    const userId = tournamentProfileMatch[1];
    const isShadow = userId === "u_shadow";
    if (userId === profile.user_id) {
      json(response, 200, {
        profile: { ...profile, contact_email: undefined, deadlock_profile: undefined },
        gameplay_frozen: true,
        deadlock_profile: { ...profile.deadlock_profile, rank: "Phantom", pool: ["Ivy", "Kelvin", "Warden"] }
      });
      return;
    }
    json(response, 200, {
      gameplay_frozen: isShadow,
      profile: {
        user_id: userId,
        display_name: isShadow ? "ShadowHawk" : "EchoBlade",
        handle: isShadow ? "shadowhawk" : "echoblade",
        avatar_url: isShadow ? "/assets/heroes/Kelvin.png" : "/assets/heroes/Ivy.png",
        banner_url: null,
        bio: "Участник Night Veil Open #5.",
        // A stale payload with extra private fields must not expose them in the page.
        contact_email: "hidden-contact@example.test",
        account_email: "hidden-account@example.test",
        region: "Europe",
        steam_id: isShadow ? "76561198000000001" : "76561198000000002",
        discord_account: isShadow ? "shadowhawk" : "echoblade",
        captain_team_name: isShadow ? "Neon Revenants" : null,
        updated_at: now
      },
      deadlock_profile: {
        user_id: userId,
        rank: isShadow ? "Oracle" : "Emissary",
        subrank: isShadow ? 5 : 3,
        playtime: "1501-2000",
        roles: isShadow ? ["Carry", "Semi-Carry"] : ["Support", "Semi-Support"],
        pool: isShadow ? ["Kelvin", "Haze", "Warden"] : ["Ivy", "Dynamo", "Viscous"],
        captain_priority: isShadow ? "yes" : "neutral",
        updated_at: now
      },
    });
    return;
  }
  if (path === "/api/v1/stats/overview") {
    json(response, 200, {
      total_tournaments: 2,
      completed_tournaments: 0,
      active_upcoming_tournaments: 2,
      registered_participants: 160,
      completed_matches: 0,
      deadlock_profiles_total: 1,
      registered_participants_with_deadlock_profile: 1,
      deadlock_profile_coverage_percent: 100,
      deadlock_rank_distribution: [{ rank: "Eternus", count: 1 }]
    });
    return;
  }

  json(response, 404, { detail: "Mock endpoint not found." });
});

server.listen(port, host, () => {
  process.stdout.write(`Mock platform API listening on http://${host}:${port}\n`);
});

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => server.close(() => process.exit(0)));
}
