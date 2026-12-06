import React, { useState, useEffect } from 'react';
import { api } from '../../../api/api';
import { useAdmin } from '../../../context/AdminContext';

export default function ExchangeRateConfigCard({ onUpdated }) {
    const { isSuperAdmin } = useAdmin();
    const [loading, setLoading] = useState(true);
    const [saving, setSaving] = useState(false);
    const [ratesData, setRatesData] = useState(null);
    const [internalRateInput, setInternalRateInput] = useState('');
    const [marketTrmInput, setMarketTrmInput] = useState('');
    const [feedback, setFeedback] = useState(null); // { type: 'success' | 'error', text: string }

    const loadRates = async () => {
        setLoading(true);
        try {
            const res = await api.get('/api/exchange-rates');
            const data = res.data || {};
            setRatesData(data);
            setInternalRateInput(String(data.internal_tei_cop ?? 4500));
            setMarketTrmInput(String(data.market_trm_cop ?? 4500));
        } catch (err) {
            console.error('Error loading exchange rates:', err);
            setFeedback({
                type: 'error',
                text: 'No se pudieron cargar las tasas de cambio configuradas.',
            });
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => {
        loadRates();
    }, []);

    const getDetailMeta = (key) => {
        const list = ratesData?.details || [];
        return list.find((item) => item.rate_key === key) || {};
    };

    const formatUpdatedAt = (iso) => {
        if (!iso) return 'Valor por defecto del sistema';
        try {
            return new Date(iso).toLocaleString('es-CO', {
                timeZone: 'America/Bogota',
                dateStyle: 'short',
                timeStyle: 'short',
            });
        } catch {
            return iso;
        }
    };

    const handleSave = async (e) => {
        e.preventDefault();
        setFeedback(null);

        const internalVal = Number(internalRateInput);
        const marketVal = Number(marketTrmInput);
        if (!Number.isFinite(internalVal) || internalVal <= 0 || !Number.isFinite(marketVal) || marketVal <= 0) {
            setFeedback({
                type: 'error',
                text: 'Ambas tasas deben ser valores numéricos mayores a 0.',
            });
            return;
        }

        setSaving(true);
        try {
            const res = await api.put('/api/exchange-rates', {
                internal_tei_cop: internalVal,
                market_trm_cop: marketVal,
            });
            const updated = res.data || {};
            setRatesData(updated);
            setInternalRateInput(String(updated.internal_tei_cop ?? internalVal));
            setMarketTrmInput(String(updated.market_trm_cop ?? marketVal));
            setFeedback({
                type: 'success',
                text: `Tasas actualizadas: TEI Interna $${Number(updated.internal_tei_cop).toLocaleString('es-CO')} COP · TRM Mercado $${Number(updated.market_trm_cop).toLocaleString('es-CO')} COP.`,
            });
            if (typeof onUpdated === 'function') {
                onUpdated(updated);
            }
        } catch (err) {
            setFeedback({
                type: 'error',
                text: err.response?.data?.detail || 'Error al guardar las tasas de cambio.',
            });
        } finally {
            setSaving(false);
        }
    };

    const internalMeta = getDetailMeta('internal_tei_cop');
    const marketMeta = getDetailMeta('market_trm_cop');

    return (
        <div className="bg-white p-5 rounded-lg shadow border border-gray-100 no-print">
            <div className="flex flex-wrap items-center justify-between gap-2 mb-4">
                <div>
                    <h2 className="text-base font-bold text-gray-800 flex items-center gap-2">
                        💱 Configuración Centralizada de Tasas (USD ↔ COP)
                    </h2>
                    <p className="text-xs text-gray-500">
                        Control único de la tasa interna TEI (wallet, comisiones, tienda, transporte) y TRM de mercado.
                    </p>
                </div>
                {!isSuperAdmin && (
                    <span className="text-xs font-semibold px-2.5 py-1 rounded-full bg-amber-50 text-amber-800 border border-amber-200">
                        Solo SuperAdmin puede modificar
                    </span>
                )}
            </div>

            {feedback && (
                <div
                    className={`mb-4 px-3 py-2 rounded text-xs font-medium border ${
                        feedback.type === 'success'
                            ? 'bg-emerald-50 text-emerald-800 border-emerald-200'
                            : 'bg-red-50 text-red-700 border-red-200'
                    }`}
                >
                    {feedback.text}
                </div>
            )}

            {loading ? (
                <div className="text-xs text-gray-500 py-3">Cargando tasas configuradas...</div>
            ) : (
                <form onSubmit={handleSave} className="grid grid-cols-1 md:grid-cols-3 gap-4 items-end">
                    <div className="bg-slate-50 p-3 rounded border border-slate-200">
                        <label className="block text-xs font-bold text-slate-700 mb-1">
                            Tasa Interna TEI (COP / 1 USD)
                        </label>
                        {isSuperAdmin ? (
                            <input
                                type="number"
                                step="0.01"
                                min="1"
                                value={internalRateInput}
                                onChange={(e) => setInternalRateInput(e.target.value)}
                                className="w-full px-3 py-2 border border-gray-300 rounded text-sm font-semibold text-gray-800 focus:outline-none focus:ring-2 focus:ring-indigo-500"
                                required
                            />
                        ) : (
                            <div className="text-lg font-extrabold text-indigo-700">
                                ${Number(ratesData?.internal_tei_cop ?? 4500).toLocaleString('es-CO')} COP
                            </div>
                        )}
                        <p className="text-[11px] text-slate-500 mt-1">
                            Fuente: <strong>{internalMeta.source || 'default'}</strong> · {formatUpdatedAt(internalMeta.updated_at)}
                        </p>
                    </div>

                    <div className="bg-slate-50 p-3 rounded border border-slate-200">
                        <label className="block text-xs font-bold text-slate-700 mb-1">
                            TRM de Mercado (COP / 1 USD)
                        </label>
                        {isSuperAdmin ? (
                            <input
                                type="number"
                                step="0.01"
                                min="1"
                                value={marketTrmInput}
                                onChange={(e) => setMarketTrmInput(e.target.value)}
                                className="w-full px-3 py-2 border border-gray-300 rounded text-sm font-semibold text-gray-800 focus:outline-none focus:ring-2 focus:ring-indigo-500"
                                required
                            />
                        ) : (
                            <div className="text-lg font-extrabold text-emerald-700">
                                ${Number(ratesData?.market_trm_cop ?? 4500).toLocaleString('es-CO')} COP
                            </div>
                        )}
                        <p className="text-[11px] text-slate-500 mt-1">
                            Fuente: <strong>{marketMeta.source || 'default'}</strong> · {formatUpdatedAt(marketMeta.updated_at)}
                        </p>
                    </div>

                    <div className="flex items-center gap-2 justify-end md:justify-start pb-1">
                        <button
                            type="button"
                            onClick={loadRates}
                            disabled={saving}
                            className="px-3 py-2 rounded border border-gray-300 bg-white text-gray-700 hover:bg-gray-50 text-xs font-semibold transition"
                        >
                            Recargar
                        </button>
                        {isSuperAdmin && (
                            <button
                                type="submit"
                                disabled={saving}
                                className="px-4 py-2 rounded bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-bold shadow-sm transition disabled:opacity-50"
                            >
                                {saving ? 'Guardando...' : 'Guardar Tasas'}
                            </button>
                        )}
                    </div>
                </form>
            )}
        </div>
    );
}
