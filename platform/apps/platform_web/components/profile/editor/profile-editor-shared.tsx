import { useState, type ReactNode } from "react";
import { Check, Pencil, Search, X } from "lucide-react";
import { useI18n } from "@/components/i18n-provider";
import { DeadlockHeroImage } from "@/components/media/deadlock-hero-image";
import { roleOptions } from "@/lib/deadlock";
import type { HeroOption } from "@/lib/types";

export function EditableField({ label, icon, value, onChange, limit, testId }: {
  label: string;
  icon: ReactNode;
  value: string;
  onChange: (value: string) => void;
  limit: number;
  testId: string;
}) {
  const { t } = useI18n();
  const [editing, setEditing] = useState(false);
  return (
    <div>
      <div className="creation-caption">{label}{editing && <small>{value.length}/{limit}</small>}</div>
      <div className="profile-value">
        {icon}
        {editing ? (
          <input autoFocus aria-label={label} data-testid={testId} value={value}
            maxLength={limit} onChange={(event) => onChange(event.target.value)}
            onBlur={() => setEditing(false)}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === "Escape") event.currentTarget.blur();
            }} />
        ) : <span>{value.trim() || t("profile.empty")}</span>}
        {!editing && (
          <button type="button" aria-label={t("profile.edit", { label })} onClick={() => setEditing(true)}>
            <Pencil size={17} aria-hidden="true" />
          </button>
        )}
      </div>
    </div>
  );
}

export function ChoiceGroup({ label, options, selected, onSelect, multi = false }: {
  label: string;
  options: readonly string[];
  selected: string[];
  onSelect: (value: string) => void;
  multi?: boolean;
}) {
  return (
    <div>
      <div className="creation-caption">{label}</div>
      <div className={multi ? "creation-options role-options" : "creation-options"} role="group" aria-label={label}>
        {options.map((option) => (
          <button key={option} type="button" aria-pressed={selected.includes(option)}
            className={selected.includes(option) ? "active" : undefined}
            data-testid={"profile-pill-" + option.toLowerCase()} onClick={() => onSelect(option)}>
            {option}
          </button>
        ))}
      </div>
    </div>
  );
}

export function Roles({ value, onChange }: { value: string[]; onChange: (roles: string[]) => void }) {
  const { t } = useI18n();
  return <ChoiceGroup label={t("profile.roles")} multi options={roleOptions} selected={value}
    onSelect={(role) => onChange(value.includes(role) ? value.filter((item) => item !== role) : [...value, role])} />;
}

export type Portrait = Pick<HeroOption, "name" | "imageUrl" | "imageCandidates">;

export function HeroImage({ name, options }: { name: string; options: Portrait[] }) {
  const option = options.find((hero) => hero.name === name);
  return <DeadlockHeroImage alt="" heroName={name} imageUrl={option?.imageUrl}
    imageCandidates={option?.imageCandidates} width={120} height={156} />;
}

export function HeroGrid({ options, selected, onSelect, limit, prefix }: {
  options: Portrait[];
  selected: string[];
  onSelect: (name: string) => void;
  limit?: number;
  prefix: string;
}) {
  const { t } = useI18n();
  const [query, setQuery] = useState("");
  const filtered = options.filter(({ name }) => name.toLowerCase().includes(query.trim().toLowerCase()));
  return (
    <div className="profile-picker">
      <div className="creation-inline">
        <Search size={17} aria-hidden="true" />
        <input type="search" value={query} aria-label={t("profile.search")}
          placeholder={t("profile.search")} onChange={(event) => setQuery(event.target.value)} />
      </div>
      <div className="profile-portraits">
        {filtered.map(({ name }) => (
          <button type="button" key={name} aria-label={name} aria-pressed={selected.includes(name)}
            className={selected.includes(name) ? "selected" : undefined}
            data-testid={prefix + "-hero-" + name.toLowerCase().replaceAll(" ", "-")}
            disabled={!!limit && selected.length >= limit && !selected.includes(name)}
            onClick={() => onSelect(name)}>
            <HeroImage name={name} options={options} />
            <span>{name}</span>
            {selected.includes(name) && <Check size={18} aria-hidden="true" />}
          </button>
        ))}
      </div>
      {!filtered.length && <small role="status">{t("profile.noHeroes")}</small>}
    </div>
  );
}

export function HeroSlots({ heroes, options, onChange }: {
  heroes: string[];
  options: Portrait[];
  onChange: (heroes: string[]) => void;
}) {
  const { t } = useI18n();
  const [replacement, setReplacement] = useState<number | null>(null);
  const primary = heroes.slice(0, 3);

  function choose(name: string) {
    const current = heroes.indexOf(name);
    const next = [...heroes];
    if (replacement !== null && replacement < heroes.length) {
      if (current >= 0) next[current] = heroes[replacement];
      next[replacement] = name;
    } else if (current >= 0) next.splice(current, 1);
    else if (heroes.length < 3) next.push(name);
    else return;
    setReplacement(null);
    onChange(next);
  }

  return (
    <div className="profile-heroes">
      <div className="creation-caption">{t("profile.chooseHeroes")}
        <small data-testid="profile-selected">{t("profile.selected", { count: primary.length })}</small>
      </div>
      <div className="profile-slots">
        {[0, 1, 2].map((index) => {
          const hero = primary[index];
          return (
            <div key={index}>
              <button type="button" aria-label={t("profile.slot", { number: index + 1 })}
                aria-pressed={(replacement ?? primary.length) === index}
                onClick={() => setReplacement(index === replacement ? null : index)}>
                {hero ? <><HeroImage name={hero} options={options} /><span>{hero}</span></> : index + 1}
              </button>
              {hero && <button type="button" aria-label={t("profile.removeHero", { hero })}
                onClick={() => { setReplacement(null); onChange(heroes.filter((item) => item !== hero)); }}>
                <X size={15} aria-hidden="true" />
              </button>}
            </div>
          );
        })}
      </div>
      {heroes.length > 3 && <small>{t("profile.legacyHeroes")} · {heroes.slice(3).join(", ")}</small>}
      {primary.length === 3 && <small>{t("profile.pickSlot")}</small>}
      <HeroGrid options={options} selected={heroes} onSelect={choose} prefix="profile"
        limit={replacement === null ? 3 : undefined} />
    </div>
  );
}
