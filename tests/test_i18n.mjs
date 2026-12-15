import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  SUPPORTED_LOCALES,
  TRANSLATIONS,
  detectInitialLocale,
  normalizeLocale,
  t,
} from "../static/js/i18n.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

const EXPECTED_LOCALES = ["en", "ja", "ko", "zh-CN", "zh-TW"];
assert.deepEqual(SUPPORTED_LOCALES, EXPECTED_LOCALES, "SUPPORTED_LOCALES must match 5 required locales");

function extractPlaceholders(str) {
  const matches = str.match(/\{([a-zA-Z0-9_]+)\}/g) || [];
  return [...new Set(matches)].sort();
}

const enDict = TRANSLATIONS.en;
assert.ok(enDict && typeof enDict === "object", "Missing en dictionary");
const enKeys = Object.keys(enDict).sort();
assert.ok(enKeys.length >= 100, `Expected rich i18n dictionary, got ${enKeys.length} keys`);

for (const loc of EXPECTED_LOCALES) {
  const dict = TRANSLATIONS[loc];
  assert.ok(dict && typeof dict === "object", `Missing dictionary for ${loc}`);
  const locKeys = Object.keys(dict).sort();

  const missing = enKeys.filter((k) => !(k in dict));
  const extra = locKeys.filter((k) => !(k in enDict));
  assert.deepEqual(missing, [], `Locale ${loc} missing keys: ${missing.join(", ")}`);
  assert.deepEqual(extra, [], `Locale ${loc} has extra keys not in en: ${extra.join(", ")}`);

  for (const key of enKeys) {
    const val = dict[key];
    assert.equal(typeof val, "string", `${loc}.${key} must be a string`);
    assert.ok(val.trim().length > 0, `${loc}.${key} must be non-empty`);

    const enVars = extractPlaceholders(enDict[key]);
    const locVars = extractPlaceholders(val);
    assert.deepEqual(
      locVars,
      enVars,
      `Placeholder mismatch for ${loc}.${key}: expected ${JSON.stringify(enVars)}, got ${JSON.stringify(locVars)}`
    );

    const sampleVars = Object.fromEntries(enVars.map((v) => [v.slice(1, -1), "TEST"]));
    const rendered = t(key, sampleVars, loc);
    assert.notEqual(rendered, key, `t() fell back to raw key for ${loc}.${key}`);
  }
}

// Verify HTML data-i18n* attributes and JS t("...") literals all resolve to valid keys
const indexHtml = fs.readFileSync(path.join(ROOT, "static/index.html"), "utf-8");
const attrRegex = /data-i18n(?:-[a-z]+)?="([^"]+)"/g;
for (const match of indexHtml.matchAll(attrRegex)) {
  const key = match[1];
  assert.ok(key in enDict, `static/index.html references missing i18n key: ${key}`);
}

for (const jsName of ["app.js", "auth-billing.js", "chain-viz.js"]) {
  const jsText = fs.readFileSync(path.join(ROOT, "static/js", jsName), "utf-8");
  const tCallRegex = /\bt\(\s*["']([a-zA-Z0-9_.]+)["']/g;
  for (const match of jsText.matchAll(tCallRegex)) {
    const key = match[1];
    assert.ok(key in enDict, `static/js/${jsName} references missing i18n key: ${key}`);
  }
}

// Verify detectInitialLocale() & normalizeLocale() mappings
assert.equal(normalizeLocale("en-US"), "en");
assert.equal(normalizeLocale("ja"), "ja");
assert.equal(normalizeLocale("ja-JP"), "ja");
assert.equal(normalizeLocale("ko"), "ko");
assert.equal(normalizeLocale("ko-KR"), "ko");
assert.equal(normalizeLocale("zh-CN"), "zh-CN");
assert.equal(normalizeLocale("zh-SG"), "zh-CN");
assert.equal(normalizeLocale("zh-Hans-CN"), "zh-CN");
assert.equal(normalizeLocale("zh-TW"), "zh-TW");
assert.equal(normalizeLocale("zh-HK"), "zh-TW");
assert.equal(normalizeLocale("zh-Hant"), "zh-TW");

assert.equal(detectInitialLocale({ search: "?lang=ja", storedLocale: "en", languages: ["ko-KR"] }), "ja");
assert.equal(detectInitialLocale({ search: "", storedLocale: "zh-TW", languages: ["en-US"] }), "zh-TW");
assert.equal(detectInitialLocale({ search: "", storedLocale: null, languages: ["ko-KR", "en-US"] }), "ko");
assert.equal(detectInitialLocale({ search: "", storedLocale: null, languages: ["zh-HK", "en"] }), "zh-TW");
assert.equal(detectInitialLocale({ search: "", storedLocale: null, languages: ["zh-CN"] }), "zh-CN");
assert.equal(detectInitialLocale({ search: "", storedLocale: null, languages: ["ja-JP"] }), "ja");
assert.equal(detectInitialLocale({ search: "", storedLocale: null, languages: ["fr-FR"], language: "fr-FR" }), "en");

console.log(`PASS test_i18n.mjs (${enKeys.length} keys x ${EXPECTED_LOCALES.length} locales verified)`);
