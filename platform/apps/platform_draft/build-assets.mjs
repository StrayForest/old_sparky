import { copyFile, mkdir, readFile, rm, writeFile } from "node:fs/promises";

const sourceRoot = new URL("./public/", import.meta.url);
const distRoot = new URL("./dist/", import.meta.url);
const draftRoot = new URL("./dist/draft/", import.meta.url);
const files = [
  "index.html", "styles.css", "app.js", "draft-core.js", "heroes.js", "old-sparky.webp",
  "frost.webp", "frost-portrait.webp", "frost-square.webp", "frost-wide.webp",
  "rain.webp", "rain-portrait.webp", "rain-square.webp", "rain-wide.webp"
];
const heroAssetVersion = process.env.DRAFT_HERO_ASSET_VERSION || "v1";
const heroBase = "https://cdn.old-sparky.com/draft/heroes/v1";

if (heroAssetVersion !== "v1" && !/^[0-9a-f]{64}$/u.test(heroAssetVersion)) {
  throw new Error("Draft hero asset version must be v1 or the full generated asset-set SHA-256");
}

await rm(distRoot, { recursive: true, force: true });
await mkdir(draftRoot, { recursive: true });

for (const file of files) {
  if (file !== "heroes.js") {
    await copyFile(new URL(file, sourceRoot), new URL(file, draftRoot));
    continue;
  }

  const source = await readFile(new URL(file, sourceRoot), "utf8");
  if (source.split(heroBase).length !== 2) {
    throw new Error("Draft hero CDN base must appear exactly once in heroes.js");
  }
  await writeFile(
    new URL(file, draftRoot),
    source.replace(heroBase, heroBase.replace(/\/v1$/u, `/${heroAssetVersion}`)),
    "utf8"
  );
}

console.log(`Prepared ${files.length} Draft assets under dist/draft/`);
