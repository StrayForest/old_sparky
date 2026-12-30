import { useEffect, useState } from "react";
import { profileMutationMessage } from "@/lib/platform-api";

type SaveState = {
  status: "idle" | "pending" | "saved" | "invalid" | "error";
  message?: string;
};

// One queue per replacement endpoint. A running PUT cannot safely be aborted:
// the server may already have committed it. Only the newest draft can follow it.
function createQueue<T>(
  initial: T,
  write: (snapshot: T) => Promise<unknown>,
  notify: (state: SaveState) => void,
) {
  let confirmed: string | null = JSON.stringify(initial);
  let latest = initial;
  let key = confirmed;
  let validation = "";
  let running: Promise<void> | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let mounted = false;
  let pending = false;

  function report(state: SaveState) {
    if (mounted) notify(state);
  }

  function flush() {
    clearTimeout(timer);
    timer = undefined;
    if (running || !pending || validation) return;
    if (key === confirmed) {
      pending = false;
      report({ status: "saved" });
      return;
    }
    running = send(key, latest).finally(() => {
      running = null;
      if (pending && timer === undefined) flush();
    });
  }

  async function send(sent: string, snapshot: T) {
    try {
      await write(snapshot);
      confirmed = sent;
    } catch (error) {
      // A transport failure leaves the server version unknown, even on undo.
      confirmed = null;
      if (sent === key && !validation) {
        clearTimeout(timer);
        timer = undefined;
        pending = false;
        report({ status: "error", message: profileMutationMessage(error, "profile.saveFailed") });
      }
    }
  }

  // Logout must wait for the in-flight PUT and any newer queued snapshot.
  // Failed snapshots remain paused for an explicit retry.
  async function settle() {
    while (pending || running) {
      flush();
      if (running) await running;
    }
    return !validation && key === confirmed;
  }

  function change(snapshot: T, error: string, immediate: boolean) {
    const next = JSON.stringify(snapshot);
    if (key === next && validation === error) return;
    latest = snapshot;
    validation = error;
    key = next;
    clearTimeout(timer);
    timer = undefined;
    pending = !error && (running !== null || key !== confirmed);
    if (error) report({ status: "invalid", message: error });
    else if (!pending) report({ status: "idle" });
    else {
      report({ status: "pending" });
      if (immediate) flush();
      else timer = setTimeout(flush, 750);
    }
  }

  function retry() {
    if (running || pending || validation) return;
    pending = true;
    report({ status: "pending" });
    flush();
  }

  function mount() {
    mounted = true;
    window.addEventListener("pagehide", flush);
    return () => {
      mounted = false;
      window.removeEventListener("pagehide", flush);
      flush();
    };
  }
  return { change, retry, mount, settle };
}

export function useProfileAutosave<T>(initial: T, write: (snapshot: T) => Promise<unknown>) {
  const [draft, setDraft] = useState(initial);
  const [state, setState] = useState<SaveState>({ status: "idle" });
  const [queue] = useState(() => createQueue(initial, write, setState));
  useEffect(queue.mount, [queue]);

  function update(next: T, validation = "", immediate = false) {
    setDraft(next);
    queue.change(next, validation, immediate);
  }
  return { draft, update, ...state, retry: queue.retry, settle: queue.settle };
}
