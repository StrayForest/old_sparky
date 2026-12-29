"use client";

import { useEffect, useRef, useState } from "react";

type Countdown = (now: number) => boolean;

const watched = new Map<Element, Countdown>();
const nearby = new Set<Element>();
let observer: IntersectionObserver | undefined;
let interval: number | undefined;

function syncClock() {
  if (!document.hidden && nearby.size) {
    interval ??= window.setInterval(tick, 1000);
  } else if (interval !== undefined) {
    window.clearInterval(interval);
    interval = undefined;
  }
}

function tick() {
  if (!document.hidden) {
    const now = Date.now();
    for (const element of nearby) {
      if (!watched.get(element)?.(now)) {
        nearby.delete(element);
        observer?.unobserve(element);
      }
    }
  }
  syncClock();
}

function watchCountdown(element: Element, update: Countdown) {
  if (!update(Date.now())) return;
  if (!watched.size) {
    document.addEventListener("visibilitychange", tick);
    observer = new IntersectionObserver((entries) => {
      const now = Date.now();
      for (const entry of entries) {
        const refresh = watched.get(entry.target);
        if (!entry.isIntersecting || !refresh) {
          nearby.delete(entry.target);
        } else if (refresh(now)) {
          nearby.add(entry.target);
        }
      }
      syncClock();
    }, { rootMargin: "240px 0px" });
  }
  watched.set(element, update);
  observer?.observe(element);
  return () => {
    observer?.unobserve(element);
    nearby.delete(element);
    watched.delete(element);
    if (!watched.size) {
      observer?.disconnect();
      observer = undefined;
      document.removeEventListener("visibilitychange", tick);
    }
    syncClock();
  };
}

type TournamentCountdownLabelProps = {
  targetIso?: string | null;
  fallbackLabel: string;
  prefix: string;
  elapsedLabel: string;
};

export function TournamentCountdownLabel({
  targetIso,
  fallbackLabel,
  prefix,
  elapsedLabel
}: TournamentCountdownLabelProps) {
  const targetMs = parseTargetMs(targetIso);
  const label = useRef<HTMLSpanElement>(null);
  const [nowMs, setNowMs] = useState<number | null>(null);

  useEffect(() => {
    if (targetMs === null || !label.current) return;
    return watchCountdown(label.current, (now) => {
      setNowMs(now);
      return now < targetMs;
    });
  }, [targetMs]);

  if (targetMs === null) {
    return <span>{fallbackLabel}</span>;
  }

  return (
    <span ref={label} suppressHydrationWarning>
      {nowMs === null ? `${prefix} --:--:--` : formatCountdownLabel(targetMs, nowMs, prefix, elapsedLabel)}
    </span>
  );
}

function parseTargetMs(value: string | null | undefined): number | null {
  if (!value) {
    return null;
  }

  const timestamp = new Date(value).getTime();
  return Number.isFinite(timestamp) ? timestamp : null;
}

function formatCountdownLabel(targetMs: number, nowMs: number, prefix: string, elapsedLabel: string): string {
  const remainingSeconds = Math.floor((targetMs - nowMs) / 1000);
  if (remainingSeconds <= 0) {
    return elapsedLabel;
  }

  return `${prefix} ${formatDuration(remainingSeconds)}`;
}

function formatDuration(totalSeconds: number): string {
  const days = Math.floor(totalSeconds / 86_400);
  const hours = Math.floor((totalSeconds % 86_400) / 3_600);
  const minutes = Math.floor((totalSeconds % 3_600) / 60);
  const seconds = totalSeconds % 60;
  const time = `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`;

  return days > 0 ? `${days} д. ${time}` : time;
}

function pad(value: number): string {
  return String(value).padStart(2, "0");
}
