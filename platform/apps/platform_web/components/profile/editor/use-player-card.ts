import { useEffect, useRef, useState } from "react";
import { getCurrentPlayerProfile, getTournamentPlayerProfile } from "@/lib/platform-api";
import type { PlayerProfile } from "@/lib/types";

type Request = {
  userId: string;
  controller: AbortController;
  started: number;
  result: Promise<PlayerProfile | null>;
};

// Only coalesce the current interaction. Reopening must recheck access and contact visibility.
export function usePlayerCard(actorUserId: string | null, slug?: string) {
  const request = useRef<Request | null>(null);
  const [selected, setSelected] = useState<{ userId: string; profile?: PlayerProfile | null }>();
  function close() {
    request.current?.controller.abort();
    request.current = null;
    setSelected(undefined);
  }
  useEffect(() => () => request.current?.controller.abort(), [actorUserId, slug]);

  function prepare(userId: string) {
    const current = request.current;
    if (current?.userId === userId && !current.controller.signal.aborted && performance.now() - current.started < 2000) {
      return current;
    }
    current?.controller.abort();
    const controller = new AbortController();
    // A stalled profile read must not leave the confirmation action disabled indefinitely.
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(5_000)]);
    // Tournament profiles are authorized separately. Never pass an invite or fall back to a public profile.
    const result = (slug
      ? getTournamentPlayerProfile(slug, userId, {}, signal)
      : getCurrentPlayerProfile({}, signal)
    ).catch(() => null);
    request.current = { userId, controller, result, started: performance.now() };
    return request.current;
  }

  function open(userId: string) {
    const pending = prepare(userId);
    setSelected({ userId });
    void pending.result.then((profile) => {
      if (request.current !== pending || pending.controller.signal.aborted) return;
      request.current = null;
      setSelected({ userId, profile: profile?.id === userId ? profile : null });
    });
  }

  return { selected, close, open, prepare };
}
