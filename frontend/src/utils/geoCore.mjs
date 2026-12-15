import {
  COMPACT_COUNTRIES,
  COMPACT_STATES,
  COUNTRIES_WITH_CITIES,
} from "../data/compactCountriesStates.mjs";

const ALL_COUNTRIES = COMPACT_COUNTRIES.map(([isoCode, name, phonecode]) => ({
  isoCode,
  name,
  phonecode,
}));
const COUNTRIES_BY_CODE = new Map(ALL_COUNTRIES.map((c) => [c.isoCode, c]));
const STATES_CACHE = new Map();
const COUNTRIES_WITH_CITIES_SET = new Set(COUNTRIES_WITH_CITIES);

export const Country = {
  getAllCountries() {
    return ALL_COUNTRIES;
  },
  getCountryByCode(isoCode) {
    if (!isoCode) return undefined;
    return COUNTRIES_BY_CODE.get(String(isoCode));
  },
  sortByIsoCode(countries) {
    return [...countries].sort((a, b) => {
      if (a.isoCode < b.isoCode) return -1;
      if (a.isoCode > b.isoCode) return 1;
      return 0;
    });
  },
};

export const State = {
  getStatesOfCountry(countryCode = "") {
    if (!countryCode) return [];
    const cc = String(countryCode);
    if (STATES_CACHE.has(cc)) {
      return STATES_CACHE.get(cc);
    }
    const raw = COMPACT_STATES[cc] || [];
    const hydrated = raw.map(([isoCode, name]) => ({
      isoCode,
      name,
      countryCode: cc,
    }));
    STATES_CACHE.set(cc, hydrated);
    return hydrated;
  },
  getStateByCodeAndCountry(stateCode, countryCode) {
    if (!stateCode || !countryCode) return undefined;
    const states = this.getStatesOfCountry(countryCode);
    return states.find((st) => st.isoCode === stateCode);
  },
};

export function createCitiesOfStateLoader({
  colombiaDivipolaMap = {},
  fetchCountryCities,
}) {
  const countryCitiesPromiseCache = new Map();

  return async function getCitiesOfStateAsync(countryCode, stateCode) {
    if (!countryCode || !stateCode) return [];
    const cc = String(countryCode).trim().toUpperCase();
    const sc = String(stateCode).trim();
    if (!cc || !sc) return [];

    if (cc === "CO") {
      const stateMap = colombiaDivipolaMap[sc] || {};
      return Object.keys(stateMap)
        .sort((a, b) => a.localeCompare(b, "es"))
        .map((name) => ({ name }));
    }

    if (!/^[A-Z]{2}$/.test(cc) || !COUNTRIES_WITH_CITIES_SET.has(cc)) {
      return [];
    }

    let loadPromise = countryCitiesPromiseCache.get(cc);
    if (!loadPromise) {
      loadPromise = Promise.resolve()
        .then(() => fetchCountryCities(cc))
        .then((data) => (data && typeof data === "object" ? data : {}))
        .catch(() => {
          countryCitiesPromiseCache.delete(cc);
          return null;
        });
      countryCitiesPromiseCache.set(cc, loadPromise);
    }

    const countryMap = await loadPromise;
    if (!countryMap) return [];
    const list = Array.isArray(countryMap[sc]) ? countryMap[sc] : [];
    return list.map((name) => ({ name }));
  };
}
