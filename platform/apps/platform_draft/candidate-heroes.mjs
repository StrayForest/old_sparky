import { isDeepStrictEqual } from "node:util";

import { HERO_BY_ID, HERO_CDN_BASE, HEROES } from "./public/heroes.js";

export function requireCandidateHeroes(heroes, entries, expectedHeroBase) {
  const remaining = new Set(entries.map(({ name }) => name));
  if (HERO_BY_ID.size !== HEROES.length || entries.length !== HEROES.length || remaining.size !== entries.length) {
    throw new Error("Draft candidate hero manifest must contain one unique portrait per room ID");
  }

  // Preserve roster order because an expired turn selects the first unused hero.
  const expected = HEROES.map(({ id, name, image }) => {
    const filename = image.slice(HERO_CDN_BASE.length + 1);
    if (!image.startsWith(`${HERO_CDN_BASE}/`) || !remaining.delete(filename)) {
      throw new Error(`Draft candidate hero manifest lacks a unique portrait for ${id}`);
    }
    return { id, name, image: `${expectedHeroBase}/${filename}` };
  });
  if (!isDeepStrictEqual(heroes, expected)) {
    throw new Error("Draft candidate fallback roster differs from the verified hero IDs, names or portrait URLs");
  }
}
