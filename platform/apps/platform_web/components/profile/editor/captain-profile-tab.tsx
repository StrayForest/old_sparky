import { useState } from "react";
import { ChevronDown, ChevronUp, Users } from "lucide-react";
import { useI18n } from "@/components/i18n-provider";
import { toggleHeroSelection } from "@/lib/deadlock";
import type { PlatformDeadlockDreamSlot } from "@/lib/platform-types";
import { EditableField, HeroGrid, HeroImage, Roles, type Portrait } from "./profile-editor-shared";

export type CaptainDraft = { teamName: string; slots: PlatformDeadlockDreamSlot[] };

export function validSlot(slot: PlatformDeadlockDreamSlot) {
  return slot.desired_heroes.length === 0 || (slot.allowed_roles.length > 0 && slot.desired_heroes.length <= 5);
}

export function CaptainProfileTab({ value, options, onChange, onPreview }: {
  value: CaptainDraft;
  onPreview: (value: string | null) => void;
  options: Portrait[];
  onChange: (next: CaptainDraft) => void;
}) {
  const { t } = useI18n();
  const [expanded, setExpanded] = useState<number | null>(null);

  function update(slot: PlatformDeadlockDreamSlot) {
    onChange({ ...value, slots: value.slots.map((item) => item.slot_number === slot.slot_number ? slot : item) });
  }

  return <>
    <EditableField label={t("profile.teamName")} icon={<Users size={18} />} value={value.teamName}
      testId="profile-captain-team-name" limit={15} onPreview={onPreview} onChange={(teamName) => onChange({ ...value, teamName })} />
    <div>
      {value.slots.map((slot) => {
        const number = slot.slot_number;
        const open = expanded === number;
        const Chevron = open ? ChevronUp : ChevronDown;
        const id = "profile-dream-slot-" + number;
        const name = number === 6 ? t("profile.reserve") : t("profile.teammate", { number });
        return (
          <div className="profile-teammate" key={number}>
            <button type="button" aria-expanded={open} aria-controls={id} data-testid={id + "-heroes-toggle"}
              onClick={() => setExpanded(open ? null : number)}>
              <span>
                <strong>{name}</strong>
                <small>{slot.allowed_roles.join(" · ") || t("profile.empty")}</small>
              </span>
              <span className="profile-thumbnails">
                {slot.desired_heroes.map((hero) => <span key={hero} title={hero} aria-label={hero}>
                  <HeroImage name={hero} options={options} />
                </span>)}
              </span>
              <Chevron size={19} aria-hidden="true" />
            </button>
            {!validSlot(slot) && <span role="alert">{t("profile.slotError")}</span>}
            <div id={id} hidden={!open}>
              {open && <>
                <Roles value={slot.allowed_roles} onChange={(roles) => update({ ...slot, allowed_roles: roles })} />
                <div className="creation-caption">{t("profile.optionalHeroes")}<small>{slot.desired_heroes.length}/5</small></div>
                <HeroGrid options={options} selected={slot.desired_heroes} prefix={id} limit={5}
                  onSelect={(hero) => update({ ...slot, desired_heroes: toggleHeroSelection(slot.desired_heroes, hero, 5) })} />
              </>}
            </div>
          </div>
        );
      })}
    </div>
  </>;
}
