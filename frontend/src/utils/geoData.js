import { COLOMBIA_DIVIPOLA_COMPLETO } from '../data/colombiaDivipolaCompleto';
import { Country, State, createCitiesOfStateLoader } from './geoCore.mjs';

const RAW_BASE_URL = (import.meta.env && import.meta.env.BASE_URL) || '/';
const BASE_URL = RAW_BASE_URL.endsWith('/') ? RAW_BASE_URL : `${RAW_BASE_URL}/`;

export const getCitiesOfStateAsync = createCitiesOfStateLoader({
    colombiaDivipolaMap: COLOMBIA_DIVIPOLA_COMPLETO,
    fetchCountryCities: async (countryCode) => {
        const res = await fetch(`${BASE_URL}geo/cities/${countryCode}.json`, {
            credentials: 'same-origin',
        });
        if (!res.ok) {
            throw new Error(`HTTP ${res.status}`);
        }
        return res.json();
    },
});

export { Country, State };
