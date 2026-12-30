"use client";

import {
  Activity,
  CircleHelp,
  Clock3,
  Gauge,
  Hash,
  Heart,
  Landmark,
  Package,
  Percent,
  RotateCcw,
  Ruler,
  Target,
  TrendingUp,
  X,
} from "lucide-react";
import { Fragment, useEffect, useRef, useState } from "react";
import { useI18n } from "@/components/i18n-provider";
import { Hero } from "@/components/layout/hero";
import { CspImage } from "@/components/media/csp-image";
import { DeadlockHeroImage } from "@/components/media/deadlock-hero-image";
import { formatPatchDate, formatPatchTitle } from "@/lib/patch-format";
import { platformApiMessage, platformApiRequest } from "@/lib/platform-api";
import type {
  PlatformPatchAbility,
  PlatformPatchAbilityStat,
  PlatformPatchChangeReference,
  PlatformPatchDetail,
  PlatformPatchReferenceEntity,
} from "@/lib/platform-types";

const steamPatchImagePattern = /^https:\/\/clan\.fastly\.steamstatic\.com\/images\/\d+\/[a-f0-9]{32,64}\.(?:avif|gif|jpe?g|png|webp)$/i;

export function PatchDetailPage({ patchId }: { patchId: string }) {
  const { t } = useI18n();
  const [patch, setPatch] = useState<PlatformPatchDetail | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void platformApiRequest<PlatformPatchDetail>(`/content/patches/${patchId}`, {
      signal: controller.signal
    })
      .then(setPatch)
      .catch((requestError) => {
        if (!controller.signal.aborted) {
          setError(platformApiMessage(requestError, t("patch.loadFailed")));
        }
      });
    return () => controller.abort();
  }, [patchId, t]);

  return (
    <>
      <div className="page-noise" aria-hidden="true" />
      <Hero
        eyebrow={t("patch.eyebrow")}
        title={patch ? `${formatPatchTitle(patch.title)} - ${formatPatchDate(patch.published_at)}` : t("patch.title")}
        subtitle={patch ? undefined : t("patch.loading")}
      />
      <main className="main patch-page-main">
        {error ? <div className="home-content-error" role="alert">{error}</div> : null}
        {!patch && !error ? <PatchPageSkeleton /> : null}
        {patch ? (
          <article className="patch-article">
            <div className="patch-article-cover" aria-hidden="true" />
            <div className="patch-sections">
              {patch.sections.map((section, sectionIndex) => {
                const isNewHeroIntroduction = section.kind === "hero"
                  && section.hero_presentation_kind === "introduction";
                return (
                  <section
                    className={`patch-section ${section.kind}-patch-section`}
                    key={`${section.title}-${sectionIndex}`}
                  >
                  <header className="patch-section-header">
                    {section.hero_name ? (
                      <DeadlockHeroImage
                        alt=""
                        heroName={section.hero_name}
                        className="patch-hero-image"
                        height={88}
                        imageCandidates={section.hero_image_candidates}
                        imageUrl={section.hero_image_url}
                        width={88}
                      />
                    ) : section.item_icon_url ? (
                      <CspImage
                        alt=""
                        className="patch-item-image"
                        height={72}
                        src={section.item_icon_url}
                        width={72}
                      />
                    ) : section.kind === "objective" ? (
                      <ObjectiveIcon iconUrl={section.objective_icon_url ?? null} />
                    ) : (
                      <span className="patch-general-icon">
                        {section.kind === "item" ? <Package aria-hidden="true" size={28} /> : <Landmark aria-hidden="true" size={28} />}
                      </span>
                    )}
                    <div>
                      {section.kind === "general" ? <span>{t("patch.generalChanges")}</span> : null}
                      {section.kind === "hero" && section.mode_name ? (
                        <p className="patch-mode-context">{section.mode_name}</p>
                      ) : null}
                      <h2>{section.objective_key === "urn"
                        ? t("patch.objective.urn")
                        : section.objective_key === "unstable_rift"
                          ? t("patch.objective.unstableRift")
                          : section.objective_key === "mid_boss"
                            ? "Mid Boss"
                          : section.title}</h2>
                      {section.kind === "hero" && section.hero_presentation_kind === "introduction" && section.hero_description ? (
                        <p className="patch-hero-description">{section.hero_description}</p>
                      ) : null}
                      {section.kind === "hero" && section.hero_presentation_kind === "introduction" && section.hero_metadata_pending ? (
                        <p className="patch-hero-description">{t("patch.heroMetadataPending")}</p>
                      ) : null}
                    </div>
                  </header>
                  {section.changes.length ? <ChangeList
                    changes={section.changes}
                    groups={section.change_groups}
                    headings={section.change_headings}
                    lists={section.change_lists}
                    references={section.change_references}
                    hasFollowingAbilities={section.abilities.length > 0}
                    allowAbilityDescriptions={isNewHeroIntroduction}
                  /> : null}
                  {section.abilities.length ? (
                    <div className={`patch-abilities${hasAbilityDetails(section.abilities) ? " patch-abilities-detail" : ""}`}>
                      {section.abilities.map((ability) => (
                        <section className="patch-ability" key={ability.name}>
                          <header>
                            <PatchAbilityIcon iconUrl={ability.icon_url} />
                            <h3>{ability.display_name || ability.name}</h3>
                          </header>
                          {ability.presentation_kind === "introduction" || ability.presentation_kind === "replacement" ? (
                            <>
                              {isNewHeroIntroduction && ability.description ? (
                                <p className="patch-ability-description">{ability.description}</p>
                              ) : null}
                              <PatchAbilityStats ability={ability} />
                            </>
                          ) : null}
                          {ability.changes.length ? <ChangeList
                            changes={ability.changes}
                            groups={ability.change_groups}
                            headings={ability.change_headings}
                            lists={ability.change_lists}
                            allowAbilityDescriptions={isNewHeroIntroduction}
                            headingLevel={4}
                          /> : null}
                        </section>
                      ))}
                    </div>
                  ) : null}
                  </section>
                );
              })}
              {patch.sections.length === 0 ? <p className="patch-raw-content">{patch.content}</p> : null}
            </div>
          </article>
        ) : null}
      </main>
    </>
  );
}

function hasAbilityDetails(abilities: PlatformPatchAbility[]): boolean {
  return abilities.some((ability) => (
    ability.presentation_kind === "introduction" || ability.presentation_kind === "replacement"
  ));
}

function PatchAbilityStats({ ability }: { ability: PlatformPatchAbility }) {
  const { t } = useI18n();
  const stats = ability.stats ?? [];
  if (!stats.length && !ability.stats_pending) return null;

  const hasSemanticMetadata = stats.some((stat) => (
    stat.identity !== undefined
    || stat.type !== undefined
    || stat.unit !== undefined
    || stat.tier !== undefined
    || stat.upgrade_type !== undefined
  ));
  const baseStats = stats.filter((stat) => stat.tier == null);
  const tierGroups = new Map<number, PlatformPatchAbilityStat[]>();
  for (const stat of stats) {
    if (stat.tier == null) continue;
    const group = tierGroups.get(stat.tier) ?? [];
    group.push(stat);
    tierGroups.set(stat.tier, group);
  }

  return (
    <>
      {baseStats.length ? (
        <>
          <h4 className="patch-ability-stats-title">
            {t(hasSemanticMetadata ? "patch.abilityBaseStats" : "patch.abilityCurrentStats")}
          </h4>
          <dl className="patch-ability-stats" data-stat-layout="base">
            {baseStats.map((stat, statIndex) => (
              <PatchAbilityStatRow key={patchStatKey(stat, statIndex)} stat={stat} />
            ))}
          </dl>
        </>
      ) : null}
      {tierGroups.size ? (
        <section className="patch-ability-upgrades" aria-label={t("patch.abilityUpgrades")}>
          <h4 className="patch-ability-stats-title">{t("patch.abilityUpgrades")}</h4>
          <div className="patch-ability-tier-rail">
            {[...tierGroups.entries()].map(([tier, tierStats]) => (
              <section className="patch-ability-tier" data-tier={tier} key={tier}>
                <h5>{t("patch.abilityTier", { tier })}</h5>
                <dl className="patch-ability-stats" data-stat-layout="tier">
                  {tierStats.map((stat, statIndex) => (
                    <PatchAbilityStatRow key={patchStatKey(stat, statIndex)} stat={stat} />
                  ))}
                </dl>
              </section>
            ))}
          </div>
        </section>
      ) : null}
      {ability.stats_pending ? <p className="patch-ability-stats-pending">{t("patch.abilityStatsPending")}</p> : null}
    </>
  );
}

function PatchAbilityStatRow({ stat }: { stat: PlatformPatchAbilityStat }) {
  const StatIcon = stat.type ? patchStatIcons[stat.type] ?? CircleHelp : CircleHelp;
  return (
    <div
      className="patch-ability-stat"
      data-stat-type={stat.type ?? "unknown"}
      data-stat-unit={stat.unit ?? "unknown"}
      data-stat-tier={stat.tier ?? "base"}
      data-has-scaling={stat.scaling ? "true" : "false"}
      data-stat-identity={stat.identity ?? undefined}
    >
      <dt><StatIcon aria-hidden="true" size={16} /><span>{stat.label}</span></dt>
      <dd>{stat.value}</dd>
    </div>
  );
}

function patchStatKey(stat: PlatformPatchAbilityStat, index: number): string {
  return `${stat.identity ?? stat.label}:${stat.tier ?? "base"}:${index}`;
}

const patchStatIcons = {
  duration: Clock3,
  distance: Ruler,
  percent: Percent,
  rate: Activity,
  count: Hash,
  healing: Heart,
  restoration: RotateCcw,
  scalar: Gauge,
  scale: TrendingUp,
  scale_multiplier: X,
};

function PatchAbilityIcon({ iconUrl }: { iconUrl: string | null }) {
  const imageRef = useRef<HTMLImageElement>(null);
  const [failedSource, setFailedSource] = useState<string | null>(null);
  const failed = Boolean(iconUrl && failedSource === iconUrl);

  useEffect(() => {
    const image = imageRef.current;
    if (iconUrl && image?.complete && image.naturalWidth === 0 && image.currentSrc) {
      setFailedSource(iconUrl);
    }
  }, [iconUrl]);

  if (!iconUrl || failed) {
    return <span className="patch-ability-icon-fallback" aria-hidden="true"><CircleHelp size={20} /></span>;
  }
  return (
    <CspImage
      alt=""
      className="patch-ability-icon"
      height={48}
      onError={() => setFailedSource(iconUrl)}
      ref={imageRef}
      src={iconUrl}
      width={48}
    />
  );
}

function ObjectiveIcon({ iconUrl }: { iconUrl: string | null }) {
  const [failed, setFailed] = useState(false);
  if (!iconUrl || failed) {
    return (
      <span className="patch-objective-fallback" data-objective-icon="fallback">
        <Target aria-hidden="true" size={30} />
      </span>
    );
  }
  return (
    <CspImage
      alt=""
      className="patch-objective-image"
      data-objective-icon="source"
      height={72}
      onError={() => setFailed(true)}
      src={iconUrl}
      width={72}
    />
  );
}

function ChangeList({ changes, groups = [], headings = [], lists = [], references = [], hasFollowingAbilities = false, allowAbilityDescriptions = false, headingLevel = 3 }: { changes: string[]; groups?: Array<{
  heading_index: number;
  description_start: number;
  description_end: number;
}>; headings?: number[]; lists?: Array<{ start: number; end: number; ordered: boolean }>; references?: PlatformPatchChangeReference[]; hasFollowingAbilities?: boolean; allowAbilityDescriptions?: boolean; headingLevel?: 3 | 4 }) {
  const groupByHeading = new Map(groups.map((group) => [group.heading_index, group]));
  const headingIndexes = new Set(headings);
  const listByStart = new Map(lists.map((list) => [list.start, list]));
  const referencesByIndex = new Map(references.map((reference) => [reference.change_index, reference.entities]));
  const HeadingTag = headingLevel === 4 ? "h4" : "h3";
  const rendered: React.ReactNode[] = [];
  const referenceContent = (index: number) => (
    <PatchChangeReferences entities={referencesByIndex.get(index) ?? []} allowAbilityDescriptions={allowAbilityDescriptions} />
  );
  const standaloneText = (index: number) => {
    const text = changes[index];
    if (index < changes.length - 1 || hasFollowingAbilities || referencesByIndex.get(index)?.length) return text;
    if (/(?:^|\s)https?:\/\/\S+\s*$/iu.test(text)) return text;
    return text.replace(/([^:\s])\s*:\s*$/u, "$1");
  };
  for (let index = 0; index < changes.length;) {
    const group = groupByHeading.get(index);
    if (group && group.description_start > index && group.description_end <= changes.length) {
      rendered.push(
        <section className="patch-change-group" key={`group-${index}`}>
          <HeadingTag className="patch-change-heading">{changes[index]}</HeadingTag>
          {referenceContent(index)}
          <ul className="patch-change-list patch-change-group-list">
            {changes.slice(group.description_start, group.description_end).map((change, itemIndex) => (
              <li className={steamPatchImagePattern.test(change) ? "patch-inline-image" : undefined} key={`${index}-${itemIndex}`}>
                {renderPatchChange(change)}
                {referenceContent(group.description_start + itemIndex)}
              </li>
            ))}
          </ul>
        </section>
      );
      index = group.description_end;
    } else if (headingIndexes.has(index)) {
      rendered.push(<Fragment key={`heading-${index}`}>
        <HeadingTag className="patch-change-heading">{standaloneText(index)}</HeadingTag>
        {referenceContent(index)}
      </Fragment>);
      index += 1;
    } else if (listByStart.has(index)) {
      const list = listByStart.get(index)!;
      const ListTag = list.ordered ? "ol" : "ul";
      rendered.push(
        <ListTag className="patch-change-list patch-source-list" key={`list-${index}`}>
          {changes.slice(index, list.end).map((change, itemIndex) => (
            <li className={steamPatchImagePattern.test(change) ? "patch-inline-image" : undefined} key={`${index}-${itemIndex}`}>
              {renderPatchChange(change)}
              {referenceContent(index + itemIndex)}
            </li>
          ))}
        </ListTag>
      );
      index = list.end;
    } else {
      rendered.push(steamPatchImagePattern.test(changes[index])
        ? <Fragment key={`image-${index}`}>
          <div className="patch-inline-image">{renderPatchChange(changes[index])}</div>
          {referenceContent(index)}
        </Fragment>
        : <Fragment key={`paragraph-${index}`}>
          <p className="patch-change-paragraph">{standaloneText(index)}</p>
          {referenceContent(index)}
        </Fragment>);
      index += 1;
    }
  }
  return <div className="patch-change-content">{rendered}</div>;
}

function PatchChangeReferences({ entities, allowAbilityDescriptions }: { entities: PlatformPatchReferenceEntity[]; allowAbilityDescriptions: boolean }) {
  const uniqueEntities = entities.filter((entity, index) => entities.findIndex((candidate) => (
    candidate.kind === entity.kind && candidate.name === entity.name
  )) === index);
  if (!uniqueEntities.length) return null;
  return (
    <div className="patch-change-references">
      {uniqueEntities.map((entity) => (
        <div className="patch-change-reference" data-reference-kind={entity.kind} key={`${entity.kind}:${entity.name}`}>
          {entity.icon_url ? (
            <CspImage alt="" className="patch-change-reference-icon" height={28} src={entity.icon_url} width={28} />
          ) : null}
          <div>
            <span className="patch-change-reference-name">
              {entity.kind === "hero" ? entity.name : entity.display_name?.trim() || entity.name}
            </span>
            {(entity.kind !== "ability" || allowAbilityDescriptions) && entity.description?.trim() ? (
              <p className="patch-change-reference-description">{entity.description}</p>
            ) : null}
          </div>
        </div>
      ))}
    </div>
  );
}

function renderPatchChange(change: string) {
  return steamPatchImagePattern.test(change) ? (
    <CspImage
      alt=""
      height={825}
      sizes="(max-width: 820px) calc(100vw - 48px), 1000px"
      src={change}
      width={1000}
    />
  ) : change;
}

function PatchPageSkeleton() {
  return <div className="patch-page-skeleton" aria-label="Загрузка" role="status"><span /><span /><span /></div>;
}
