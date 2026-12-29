"use client";

import { useEffect, useState } from "react";
import type { LucideIcon } from "lucide-react";
import "./editor-workspace.css";

export function EditorTabs<T extends string>({ label, sections, section, setSection }: {
  label: string;
  sections: { id: T; Icon: LucideIcon; label: string; summary: string; invalid?: boolean }[];
  section: T;
  setSection: (id: T) => void;
}) {
  const [vertical, setVertical] = useState(true);
  useEffect(() => {
    const media = window.matchMedia("(min-width: 1080px)");
    const sync = () => setVertical(media.matches);
    sync();
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, []);

  return (
    <div className="creation-tabs" role="tablist" aria-label={label} aria-orientation={vertical ? "vertical" : "horizontal"}>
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
  );
}
