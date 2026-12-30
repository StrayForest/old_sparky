import { useId, useRef, useState } from "react";
import { ArrowDown, ArrowUp, Check, ChevronDown, Minus } from "lucide-react";
import { useI18n } from "@/components/i18n-provider";
import { CspImage } from "@/components/media/csp-image";
import { playtimeOptions, rankOptions, deadlockRankIconPath, deadlockRankPlaceholderPath } from "@/lib/deadlock";
import type { TournamentProfileUpdate } from "@/lib/profile-api";
import type { CaptainPreference } from "@/lib/profile-model";
import { ChoiceGroup, Roles } from "./profile-editor-shared";

export const subranks = ["I", "II", "III", "IV", "V", "VI"];
const priorities: CaptainPreference[] = ["Повысить", "Нейтрально", "Понизить"];

export function RankImage({ rank }: { rank: string }) {
  return <CspImage alt="" src={deadlockRankIconPath(rank)} width={64} height={64}
    onError={(event) => {
      if (event.currentTarget.getAttribute("src") !== deadlockRankPlaceholderPath) {
        event.currentTarget.src = deadlockRankPlaceholderPath;
      }
    }} />;
}

export function TournamentProfileTab({ value, onChange }: {
  value: TournamentProfileUpdate;
  onChange: (next: TournamentProfileUpdate) => void;
}) {
  const { t } = useI18n();
  return <>
    <div>
      <div className="creation-caption">{t("profile.rank")}<small className="profile-rank-name">{value.rank}</small></div>
      <div className="creation-options profile-league" role="group" aria-label={t("profile.rank")}>
        {rankOptions.map((rank) => (
          <button key={rank} type="button" aria-label={rank} title={rank} aria-pressed={value.rank === rank}
            data-testid={"profile-pill-" + rank.toLowerCase()} onClick={() => onChange({ ...value, rank })}>
            <RankImage rank={rank} />
          </button>
        ))}
      </div>
    </div>
    <div className="profile-experience">
      <ChoiceGroup label={t("profile.subrank")} options={subranks} selected={[value.subrank]}
        onSelect={(subrank) => onChange({ ...value, subrank })} />
      <HoursPicker value={value.hoursRange} onSelect={(hoursRange) => onChange({ ...value, hoursRange })} />
    </div>
    <Roles value={value.roles} onChange={(roles) => onChange({ ...value, roles })} />
    <ChoiceGroup label={t("profile.priority")} options={priorities} selected={[value.captainPreference]}
      icon={(choice) => {
        const Icon = choice === "Повысить" ? ArrowUp : choice === "Понизить" ? ArrowDown : Minus;
        return <Icon size={18} aria-hidden="true" />;
      }}
      onSelect={(choice) => onChange({ ...value, captainPreference: choice as CaptainPreference })} />
  </>;
}

function HoursPicker({ value, onSelect }: { value: string; onSelect: (next: string) => void }) {
  const { t } = useI18n();
  const listId = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const [active, setActive] = useState<number | null>(null);
  const selected = Math.max(0, playtimeOptions.findIndex((option) => option === value));
  function choose(index: number) {
    onSelect(playtimeOptions[index]);
    setActive(null);
    trigger.current?.focus();
  }
  return (
    <div className="profile-hours" onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) setActive(null);
    }}>
      <div className="creation-caption">{t("profile.hours")}</div>
      <button ref={trigger} className="creation-inline" type="button" role="combobox"
        data-testid="profile-hours" aria-expanded={active !== null} aria-label={t("profile.hours")}
        aria-controls={listId} aria-activedescendant={active === null ? undefined : listId + active}
        onClick={() => setActive(active === null ? selected : null)}
        onKeyDown={(event) => {
          if (event.key === "Escape") setActive(null);
          else if (event.key === "Enter" && active !== null) {
            event.preventDefault();
            choose(active);
          } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            const count = playtimeOptions.length;
            setActive(active === null ? selected : (active + count + (event.key === "ArrowUp" ? -1 : 1)) % count);
          }
        }}>
        {value || t("profile.empty")}<ChevronDown size={17} aria-hidden="true" />
      </button>
      {active !== null && <div role="listbox" id={listId} aria-label={t("profile.hours")}>
        {playtimeOptions.map((option, index) => (
          <button key={option} type="button" tabIndex={-1} role="option" aria-selected={value === option}
            data-testid={"profile-pill-" + option} id={listId + index} className={active === index ? "active" : ""}
            onMouseDown={(event) => event.preventDefault()} onClick={() => choose(index)}>
            {option}{value === option && <Check size={17} aria-hidden="true" />}
          </button>
        ))}
      </div>}
    </div>
  );
}
