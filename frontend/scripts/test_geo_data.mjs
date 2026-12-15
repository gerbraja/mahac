import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  Country,
  State,
  createCitiesOfStateLoader,
} from "../src/utils/geoCore.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const FRONTEND_DIR = path.resolve(__dirname, "..");
const CITIES_DIR = path.join(FRONTEND_DIR, "public", "geo", "cities");

// 1. Verify compact Country & State API compatibility
const countries = Country.getAllCountries();
assert.ok(countries.length >= 240, "Expected >= 240 countries");
const co = Country.getCountryByCode("CO");
assert.equal(co?.isoCode, "CO");
assert.equal(co?.name, "Colombia");
assert.equal(co?.phonecode, "57");

const ec = Country.getCountryByCode("EC");
assert.equal(ec?.isoCode, "EC");
assert.equal(ec?.name, "Ecuador");
assert.equal(Country.getCountryByCode("ZZZ"), undefined);

const coStates = State.getStatesOfCountry("CO");
assert.ok(coStates.length >= 30, "Expected >= 30 departments in CO");
const ant = State.getStateByCodeAndCountry("ANT", "CO");
assert.equal(ant?.isoCode, "ANT");
assert.equal(ant?.countryCode, "CO");
assert.ok(ant?.name.includes("Antioquia"));

const usStates = State.getStatesOfCountry("US");
assert.ok(usStates.length >= 50, "Expected >= 50 states/territories in US");

// 2. Verify generated per-country JSON files & size bounds
for (const cc of ["EC", "PA", "MX", "PE", "ES", "US"]) {
  const filePath = path.join(CITIES_DIR, `${cc}.json`);
  assert.ok(fs.existsSync(filePath), `Missing city asset ${cc}.json`);
}
assert.equal(
  fs.existsSync(path.join(CITIES_DIR, "CO.json")),
  false,
  "CO.json must not be generated because Colombia uses COLOMBIA_DIVIPOLA_COMPLETO"
);

const allCityFiles = fs.readdirSync(CITIES_DIR).filter((f) => f.endsWith(".json"));
assert.ok(allCityFiles.length >= 180, "Expected >= 180 per-country city JSONs");
for (const fname of allCityFiles) {
  const size = fs.statSync(path.join(CITIES_DIR, fname)).size;
  assert.ok(size > 2, `Empty geo JSON file: ${fname}`);
  assert.ok(
    size < 400 * 1024,
    `Country geo JSON exceeded 400 KB limit: ${fname} (${size} bytes)`
  );
}
assert.ok(
  fs.statSync(path.join(CITIES_DIR, "EC.json")).size < 25 * 1024,
  "EC.json must remain tiny (< 25 KB)"
);

// 3. Verify lazy loader, caching, path-traversal protection, and failure recovery
let fetchCount = 0;
let shouldFail = false;

const loader = createCitiesOfStateLoader({
  colombiaDivipolaMap: {
    ANT: {
      "Medellín": "05001",
      Abejorral: "05002",
    },
  },
  fetchCountryCities: async (cc) => {
    fetchCount += 1;
    if (shouldFail) {
      throw new Error("Simulated network error");
    }
    const raw = fs.readFileSync(path.join(CITIES_DIR, `${cc}.json`), "utf8");
    return JSON.parse(raw);
  },
});

const antCities = await loader("CO", "ANT");
assert.deepEqual(antCities, [{ name: "Abejorral" }, { name: "Medellín" }]);
assert.equal(fetchCount, 0, "Colombia lookups must never fetch remote JSON");

assert.deepEqual(await loader("../etc", "01"), []);
assert.deepEqual(await loader("INVALID", "01"), []);
assert.equal(fetchCount, 0, "Invalid country codes must not invoke fetch");

const caCities = await loader("US", "CA");
assert.ok(caCities.some((c) => c.name === "Los Angeles"));
assert.equal(fetchCount, 1);

const txCities = await loader("US", "TX");
assert.ok(txCities.some((c) => c.name === "Austin"));
assert.equal(fetchCount, 1, "Second state in cached country must reuse fetched JSON");

shouldFail = true;
const ecFailed = await loader("EC", "G");
assert.deepEqual(ecFailed, []);
assert.equal(fetchCount, 2);

shouldFail = false;
const ecRecovered = await loader("EC", "G");
assert.ok(ecRecovered.length > 0);
assert.equal(fetchCount, 3, "Failed fetch must clear cache entry for retry");

console.log("FRONTEND_GEO_SPLIT_OK");
