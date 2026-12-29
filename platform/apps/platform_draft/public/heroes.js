export const HERO_CDN_BASE = "https://cdn.old-sparky.com/draft/heroes/v1";

// The optional third field is the PNG-derived WebP slug when it differs from the room ID.
const entries = [
  ["abrams", "Abrams"],
  ["apollo", "Apollo"],
  ["baba", "Baba"],
  ["bebop", "Bebop"],
  ["billy", "Billy"],
  ["calico", "Calico"],
  ["celeste", "Celeste"],
  ["deadpack", "Deadman Danny", "deadman-danny"],
  ["drifter", "Drifter"],
  ["dynamo", "Dynamo"],
  ["graves", "Graves"],
  ["grey-talon", "Grey Talon"],
  ["haze", "Haze"],
  ["holliday", "Holliday"],
  ["infernus", "Infernus"],
  ["ivy", "Ivy"],
  ["kelvin", "Kelvin"],
  ["lady-geist", "Lady Geist"],
  ["lash", "Lash"],
  ["mcginnis", "McGinnis"],
  ["mina", "Mina"],
  ["mirage", "Mirage"],
  ["mo-and-krill", "Mo & Krill"],
  ["nurse", "Nurse Harrow", "nurse-harrow"],
  ["paige", "Paige"],
  ["paradox", "Paradox"],
  ["pocket", "Pocket"],
  ["ratking", "Rat King", "rat-king"],
  ["rem", "Rem"],
  ["seven", "Seven"],
  ["shiv", "Shiv"],
  ["silver", "Silver"],
  ["sinclair", "Sinclair"],
  ["chessmaster", "Solomon", "solomon"],
  ["the-doorman", "The Doorman"],
  ["venator", "Venator"],
  ["victor", "Victor"],
  ["vindicta", "Vindicta"],
  ["artist", "Violet", "violet"],
  ["viscous", "Viscous"],
  ["vyper", "Vyper"],
  ["warden", "Warden"],
  ["wraith", "Wraith"],
  ["yamato", "Yamato"]
];

export const HEROES = entries.map(([id, name, asset = id]) => ({
  id,
  name,
  image: `${HERO_CDN_BASE}/${asset}.webp`
}));

export const HERO_BY_ID = new Map(HEROES.map((hero) => [hero.id, hero]));
