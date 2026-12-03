import Country from 'country-state-city/lib/country';
import State from 'country-state-city/lib/state';
import { COLOMBIA_DIVIPOLA_COMPLETO } from '../data/colombiaDivipolaCompleto';

let cityModulePromise = null;

async function loadCityModule() {
    if (!cityModulePromise) {
        cityModulePromise = import('country-state-city/lib/city').then((mod) => mod.default || mod);
    }
    return cityModulePromise;
}

export async function getCitiesOfStateAsync(countryCode, stateCode) {
    if (!countryCode || !stateCode) return [];

    if (countryCode === 'CO') {
        const stateMap = COLOMBIA_DIVIPOLA_COMPLETO[stateCode] || {};
        return Object.keys(stateMap)
            .sort((a, b) => a.localeCompare(b, 'es'))
            .map((name) => ({ name }));
    }

    const City = await loadCityModule();
    return City.getCitiesOfState(countryCode, stateCode) || [];
}

export { Country, State };
