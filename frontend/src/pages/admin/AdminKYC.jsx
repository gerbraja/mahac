import React, { useState, useEffect, useRef } from 'react';
import { api } from '../../api/api';
import { useAdmin } from '../../context/AdminContext';
import PaginationBar from '../../components/common/PaginationBar';
import { State } from '../../utils/geoData';
import { COLOMBIA_DIVIPOLA_COMPLETO } from '../../data/colombiaDivipolaCompleto';
import { COLOMBIA_RETEICA_TARIFAS, getReteicaForCity } from '../../data/colombiaReteicaTarifas';

const COLOMBIA_BANKS = [
    { code: "1001", name: "Banco de Bogotá" },
    { code: "1002", name: "Banco Popular" },
    { code: "1006", name: "Banco Itaú" },
    { code: "1007", name: "Bancolombia" },
    { code: "1009", name: "Citibank" },
    { code: "1012", name: "Banco GNB Sudameris" },
    { code: "1013", name: "BBVA Colombia" },
    { code: "1019", name: "Scotiabank Colpatria" },
    { code: "1023", name: "Banco de Occidente" },
    { code: "1032", name: "Banco Caja Social" },
    { code: "1040", name: "Banco Agrario" },
    { code: "1047", name: "Banco Mundo Mujer" },
    { code: "1051", name: "Banco Davivienda" },
    { code: "1052", name: "Banco AV Villas" },
    { code: "1059", name: "Bancamía" },
    { code: "1060", name: "Banco Pichincha" },
    { code: "1061", name: "Bancoomeva" },
    { code: "1062", name: "Banco Falabella" },
    { code: "1063", name: "Banco Finandina" },
    { code: "1066", name: "Banco Coopcentral" },
    { code: "1070", name: "Lulo Bank" },
    { code: "1507", name: "Nequi" },
    { code: "1551", name: "DaviPlata" },
    { code: "1809", name: "Nu Colombia" },
    { code: "1811", name: "RappiPay" }
];

const AdminKYC = () => {
    const { globalCountry } = useAdmin();
    const [records, setRecords] = useState([]);
    const [loading, setLoading] = useState(true);
    const [selectedRecord, setSelectedRecord] = useState(null);
    const [statusFilter, setStatusFilter] = useState('all');
    const [searchInput, setSearchInput] = useState('');
    const [appliedSearch, setAppliedSearch] = useState('');
    const [offset, setOffset] = useState(0);
    const [pageSize, setPageSize] = useState(25);
    const [total, setTotal] = useState(0);
    const [statusCounts, setStatusCounts] = useState({ all: 0, pending: 0, approved: 0, rejected: 0 });
    const prevCountryRef = useRef(globalCountry);
    
    // Rejection state
    const [rejecting, setRejecting] = useState(false);
    const [rejectionReason, setRejectionReason] = useState('');
    const [submitting, setSubmitting] = useState(false);

    // Form for manual edits & tax setup
    const [editForm, setEditForm] = useState({
        full_name_cedula: '',
        document_id_rut: '',
        address: '',
        department: '',
        city: '',
        bank_name: '',
        bank_ach_code: '',
        bank_account_type: '',
        bank_account_number: '',
        apply_retefuente: true,
        retefuente_rate: 6.0,
        apply_reteica: true,
        reteica_rate: 0.0,
        tax_regime: '',
        municipio_id: ''
    });

    useEffect(() => {
        if (prevCountryRef.current !== globalCountry) {
            prevCountryRef.current = globalCountry;
            if (offset !== 0) {
                setOffset(0);
                return;
            }
        }
        fetchRecords(offset, statusFilter, appliedSearch, pageSize);
    }, [globalCountry, statusFilter, appliedSearch, offset, pageSize]);

    // Populate form and calculate defaults when selecting a record
    useEffect(() => {
        if (selectedRecord) {
            const regimeText = (selectedRecord.tax_regime || '').toLowerCase();
            const isRst = regimeText.includes('simple') || regimeText.includes('rst') || regimeText.includes('47') ||
                          (selectedRecord.extracted_metadata && selectedRecord.extracted_metadata.includes('47'));
            const isDeclarante = selectedRecord.details?.is_declarante || false;

            // Lookup official municipal ReteICA rate from standard table
            const resolvedCity = selectedRecord.rut_city || selectedRecord.input_city || '';
            const icaData = getReteicaForCity(resolvedCity);

            let defaultIca = 0.0;
            if (isRst) {
                defaultIca = 0.0; // Régimen Simple (RST) está totalmente exento de Retención en la fuente y ReteICA
            } else {
                defaultIca = icaData.rate;
            }
            
            let defaultRete = 6.0;
            let applyRete = true;
            if (isRst) {
                defaultRete = 0.0;
                applyRete = false;
            } else if (!isDeclarante) {
                defaultRete = 6.0;
                applyRete = true;
            } else {
                defaultRete = 6.0;
                applyRete = true;
            }

            // Auto-detect DIVIPOLA code based on user's inputted/RUT department and city
            const deptName = selectedRecord.input_department || '';
            const cityName = selectedRecord.rut_city || selectedRecord.input_city || '';
            let resolvedDivipola = '';
            
            if (deptName && cityName) {
                const normalizeStr = s => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim();
                const cleanDept = normalizeStr(deptName);
                const cleanCity = normalizeStr(cityName);
                
                const stateObj = State.getStatesOfCountry("CO").find(s => 
                    normalizeStr(s.name) === cleanDept
                );
                
                if (stateObj) {
                    const citiesMap = COLOMBIA_DIVIPOLA_COMPLETO[stateObj.isoCode] || {};
                    const matchedCityKey = Object.keys(citiesMap).find(k => 
                        normalizeStr(k) === cleanCity
                    );
                    if (matchedCityKey) {
                        resolvedDivipola = citiesMap[matchedCityKey];
                    }
                }
            }

            if (!resolvedDivipola && icaData.divipola) {
                resolvedDivipola = icaData.divipola;
            }

            // Robust resolution of bank name and ACH code
            const rawBankName = selectedRecord.input_bank_name || selectedRecord.bank_name || '';
            let resolvedBankAchCode = selectedRecord.input_bank_ach_code || selectedRecord.bank_ach_code || '';
            let resolvedBankName = rawBankName;

            if (!resolvedBankAchCode && rawBankName) {
                const normBank = s => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]/g, "");
                const cleanInputBank = normBank(rawBankName);
                const matchedBank = COLOMBIA_BANKS.find(b => {
                    const cleanB = normBank(b.name);
                    return cleanInputBank.includes(cleanB) || cleanB.includes(cleanInputBank);
                });
                if (matchedBank) {
                    resolvedBankAchCode = matchedBank.code;
                    resolvedBankName = matchedBank.name;
                }
            }

            const isPending = selectedRecord.status === 'pending';

            setEditForm({
                full_name_cedula: selectedRecord.input_full_name_cedula || selectedRecord.user_name || '',
                document_id_rut: selectedRecord.input_document_id_rut || selectedRecord.user_document || '',
                address: selectedRecord.input_address || '',
                department: selectedRecord.input_department || '',
                city: selectedRecord.rut_city || selectedRecord.input_city || '',
                bank_name: resolvedBankName,
                bank_ach_code: resolvedBankAchCode,
                bank_account_type: selectedRecord.input_bank_account_type || selectedRecord.bank_account_type || 'Ahorros',
                bank_account_number: selectedRecord.input_bank_account_number || selectedRecord.bank_account_number || '',
                apply_retefuente: isPending ? applyRete : (selectedRecord.apply_retefuente ?? applyRete),
                retefuente_rate: isPending ? defaultRete : (selectedRecord.retefuente_rate ?? defaultRete),
                apply_reteica: isPending ? (defaultIca > 0 && !isRst) : (selectedRecord.apply_reteica ?? (defaultIca > 0 && !isRst)),
                reteica_rate: isPending ? defaultIca : (selectedRecord.reteica_rate ?? defaultIca),
                tax_regime: selectedRecord.tax_regime || (isRst ? 'Régimen Simple (RST)' : 'Régimen Ordinario'),
                municipio_id: selectedRecord.municipio_id || resolvedDivipola || ''
            });
            setRejecting(false);
            setRejectionReason('');
        }
    }, [selectedRecord]);

    const fetchRecords = async (
        targetOffset = offset,
        targetStatus = statusFilter,
        targetSearch = appliedSearch,
        targetLimit = pageSize
    ) => {
        setLoading(true);
        try {
            const queryParams = new URLSearchParams();
            queryParams.append('paginated', 'true');
            queryParams.append('limit', String(targetLimit));
            queryParams.append('offset', String(targetOffset));
            if (globalCountry && globalCountry !== 'Todos') queryParams.append('country', globalCountry);
            if (targetStatus && targetStatus !== 'all') queryParams.append('status', targetStatus);
            if (targetSearch && targetSearch.trim()) queryParams.append('search', targetSearch.trim());

            const res = await api.get(`/api/kyc/admin/records?${queryParams.toString()}`);
            const data = res.data;
            if (Array.isArray(data)) {
                setRecords(data);
                setTotal(data.length);
            } else {
                setRecords(data.items || []);
                setTotal(Number(data.total || 0));
                if (data.status_counts) {
                    setStatusCounts(data.status_counts);
                }
            }
        } catch (error) {
            console.error("Error fetching KYC records", error);
        } finally {
            setLoading(false);
        }
    };

    const handleSearchSubmit = (e) => {
        e.preventDefault();
        if (offset !== 0) setOffset(0);
        if (appliedSearch !== searchInput) {
            setAppliedSearch(searchInput);
        } else if (offset === 0) {
            fetchRecords(0, statusFilter, searchInput, pageSize);
        }
    };

    // Helper to check for discrepancies (strips accents and symbols)
    const checkMismatch = (field, userInput, aiOutput) => {
        if (!userInput || !aiOutput) return false;
        
        let u = String(userInput).toLowerCase().trim();
        let a = String(aiOutput).toLowerCase().trim();
        
        if (field === 'document' || field === 'account') {
            u = u.replace(/\D/g, '');
            a = a.replace(/\D/g, '');
            if (u.length === a.length + 1 && u.startsWith(a)) return false;
            if (a.length === u.length + 1 && a.startsWith(u)) return false;
        }

        if (field === 'city') {
            const stripAccents = s => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "");
            u = stripAccents(u);
            a = stripAccents(a);
            if (u.includes(a) || a.includes(u)) return false;
        }

        if (field === 'name') {
            const wordsU = u.split(/\s+/);
            const wordsA = a.split(/\s+/);
            // If they share at least 2 words (e.g. first name and first last name), count as match
            let common = 0;
            wordsU.forEach(w => {
                if (w.length > 2 && wordsA.includes(w)) common++;
            });
            if (common >= 2) return false;
        }
        
        return u !== a;
    };

    const handleFormChange = (e) => {
        const { name, value, type, checked } = e.target;
        setEditForm(prev => ({
            ...prev,
            [name]: type === 'checkbox' ? checked : value
        }));
    };

    const handleApprove = async () => {
        setSubmitting(true);
        try {
            await api.post(`/api/kyc/admin/approve/${selectedRecord.id}`, {
                full_name_cedula: editForm.full_name_cedula,
                document_id_rut: editForm.document_id_rut,
                address: editForm.address,
                department: editForm.department,
                city: editForm.city,
                bank_name: editForm.bank_name,
                bank_ach_code: editForm.bank_ach_code,
                bank_account_type: editForm.bank_account_type,
                bank_account_number: editForm.bank_account_number,
                apply_retefuente: editForm.apply_retefuente,
                retefuente_rate: Number(editForm.retefuente_rate),
                apply_reteica: editForm.apply_reteica,
                reteica_rate: Number(editForm.reteica_rate),
                tax_regime: editForm.tax_regime,
                municipio_id: editForm.municipio_id || null
            });
            alert("KYC Aprobado con éxito y perfil tributario configurado.");
            setSelectedRecord(null);
            fetchRecords();
        } catch (error) {
            console.error("Error approving KYC", error);
            alert(error.response?.data?.detail || "Error al aprobar KYC.");
        } finally {
            setSubmitting(false);
        }
    };

    const handleReject = async () => {
        if (!rejectionReason.trim()) {
            alert("Debes escribir un motivo de rechazo.");
            return;
        }
        setSubmitting(true);
        try {
            await api.post(`/api/kyc/admin/reject/${selectedRecord.id}`, {
                reason: rejectionReason
            });
            alert("KYC Rechazado con éxito.");
            setSelectedRecord(null);
            fetchRecords();
        } catch (error) {
            console.error("Error rejecting KYC", error);
            alert("Error al rechazar KYC.");
        } finally {
            setSubmitting(false);
        }
    };

    return (
        <div className="p-6 bg-slate-50 min-h-screen text-slate-700">
            <div className="flex justify-between items-center mb-4">
                <h1 className="text-2xl font-bold text-slate-800">Validaciones KYC & Cumplimiento</h1>
                <button
                    onClick={() => fetchRecords(offset, statusFilter, appliedSearch, pageSize)}
                    className="px-4 py-2 bg-slate-200 hover:bg-slate-300 text-slate-800 text-sm font-semibold rounded-lg transition"
                >
                    🔄 Recargar Tabla
                </button>
            </div>

            <div className="flex flex-col md:flex-row md:items-center justify-between gap-3 mb-4">
                <div className="flex flex-wrap gap-2">
                    {[
                        { key: 'all', label: 'Todos', count: statusCounts.all ?? total },
                        { key: 'pending', label: 'Pendientes', count: statusCounts.pending ?? 0 },
                        { key: 'approved', label: 'Aprobados', count: statusCounts.approved ?? 0 },
                        { key: 'rejected', label: 'Rechazados', count: statusCounts.rejected ?? 0 },
                    ].map((tab) => (
                        <button
                            key={tab.key}
                            type="button"
                            onClick={() => {
                                setOffset(0);
                                setStatusFilter(tab.key);
                            }}
                            className={`px-3.5 py-1.5 rounded-lg text-xs font-semibold transition ${
                                statusFilter === tab.key
                                    ? 'bg-blue-600 text-white shadow-sm'
                                    : 'bg-white text-slate-700 border border-slate-200 hover:bg-slate-100'
                            }`}
                        >
                            {tab.label} ({tab.count})
                        </button>
                    ))}
                </div>

                <form onSubmit={handleSearchSubmit} className="flex items-center gap-2">
                    <input
                        type="text"
                        value={searchInput}
                        onChange={(e) => setSearchInput(e.target.value)}
                        placeholder="Nombre, email, cédula o NIT..."
                        className="px-3 py-1.5 border border-slate-300 rounded-lg text-sm bg-white w-64 focus:outline-none focus:ring-2 focus:ring-blue-500"
                    />
                    <button
                        type="submit"
                        className="px-3.5 py-1.5 bg-blue-600 hover:bg-blue-700 text-white text-xs font-semibold rounded-lg transition"
                    >
                        🔍 Buscar
                    </button>
                    {(searchInput || appliedSearch) && (
                        <button
                            type="button"
                            onClick={() => {
                                setSearchInput('');
                                setAppliedSearch('');
                                setOffset(0);
                            }}
                            className="px-3 py-1.5 bg-slate-200 hover:bg-slate-300 text-slate-700 text-xs font-semibold rounded-lg transition"
                        >
                            Limpiar
                        </button>
                    )}
                </form>
            </div>

            <div className="bg-white rounded-xl shadow-md overflow-hidden border border-slate-100">
                <div className="overflow-x-auto">
                    <table className="w-full text-left text-sm text-slate-600">
                        <thead className="bg-slate-100 text-slate-700 font-semibold uppercase text-xs">
                            <tr>
                                <th className="p-4">Usuario</th>
                                <th className="p-4">País</th>
                                <th className="p-4">Documento</th>
                                <th className="p-4">Validación IA</th>
                                <th className="p-4">Estado Admin</th>
                                <th className="p-4 text-center">Acciones</th>
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {loading ? (
                                <tr><td colSpan="6" className="p-6 text-center text-slate-400">Cargando registros de cumplimiento...</td></tr>
                            ) : records.length === 0 ? (
                                <tr><td colSpan="6" className="p-6 text-center text-slate-400">No hay registros de KYC para verificar aún.</td></tr>
                            ) : (
                                records.map((record) => {
                                    const hasMismatch = record.ai_validation_status === 'mismatched';
                                    return (
                                        <tr key={record.id} className="hover:bg-slate-50/50 transition-colors">
                                            <td className="p-4 font-medium text-slate-950">
                                                {record.user_name}
                                                <div className="text-xs text-slate-400 font-normal">{record.user_email}</div>
                                            </td>
                                            <td className="p-4">
                                                <span className="flex items-center gap-1.5">
                                                    {record.country === 'Colombia' ? '🇨🇴' :
                                                     record.country === 'Panama' ? '🇵🇦' : '🇩🇴'}
                                                    {record.country}
                                                </span>
                                            </td>
                                            <td className="p-4 font-mono text-xs">{record.user_document || 'No registrado'}</td>
                                            <td className="p-4">
                                                {hasMismatch ? (
                                                    <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-semibold bg-red-50 text-red-600 border border-red-100">
                                                        ⚠️ Discrepancia
                                                    </span>
                                                ) : (
                                                    <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-semibold bg-green-50 text-green-600 border border-green-100">
                                                        ✅ Exitoso
                                                    </span>
                                                )}
                                            </td>
                                            <td className="p-4">
                                                {record.status === 'approved' ? (
                                                    <span className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold bg-green-100 text-green-800">
                                                        Aprobado
                                                    </span>
                                                ) : record.status === 'rejected' ? (
                                                    <span className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold bg-red-100 text-red-800">
                                                        Rechazado
                                                    </span>
                                                ) : (
                                                    <span className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-800">
                                                        Pendiente
                                                    </span>
                                                )}
                                            </td>
                                            <td className="p-4 text-center">
                                                <button
                                                    onClick={() => setSelectedRecord(record)}
                                                    className="bg-blue-600 text-white px-4 py-1.5 rounded-lg text-xs font-semibold hover:bg-blue-700 shadow-sm transition"
                                                >
                                                    Revisar / Editar
                                                </button>
                                            </td>
                                        </tr>
                                    );
                                })
                            )}
                        </tbody>
                    </table>
                </div>
                <PaginationBar
                    total={total}
                    limit={pageSize}
                    offset={offset}
                    loading={loading}
                    itemLabel="registros KYC"
                    onPageChange={(nextOffset) => setOffset(nextOffset)}
                    onLimitChange={(nextLimit) => {
                        setPageSize(nextLimit);
                        setOffset(0);
                    }}
                />
            </div>

            {/* Verification Detail Modal */}
            {selectedRecord && (
                <div className="fixed inset-0 bg-slate-900/60 z-50 flex items-center justify-center p-4 backdrop-blur-sm">
                    <div className="bg-white rounded-2xl w-full max-w-4xl max-h-[92vh] overflow-y-auto shadow-2xl flex flex-col border border-slate-100 animate-in fade-in zoom-in-95 duration-200">
                        
                        {/* Header */}
                        <div className="flex justify-between items-center p-6 border-b border-slate-100 bg-slate-50/50 sticky top-0 backdrop-blur-md">
                            <div>
                                <h2 className="text-lg font-bold text-slate-900">Revisión de Cumplimiento KYC</h2>
                                <p className="text-xs text-slate-500">Compara los datos ingresados por el usuario, corrígelos si hay errores tipográficos y aprueba el perfil fiscal.</p>
                            </div>
                            <button onClick={() => setSelectedRecord(null)} className="text-slate-400 hover:text-slate-600 text-2xl transition">×</button>
                        </div>

                        {/* Body */}
                        <div className="p-6 space-y-6 flex-1">
                            
                            {/* User details summary */}
                            <div className="grid grid-cols-4 gap-4 bg-slate-50 p-4 rounded-xl border border-slate-100 text-xs">
                                <div><span className="font-bold text-slate-400 uppercase tracking-wider block">Usuario</span><span className="font-medium text-slate-900">{selectedRecord.user_name}</span></div>
                                <div><span className="font-bold text-slate-400 uppercase tracking-wider block">Email</span><span className="font-medium text-slate-900">{selectedRecord.user_email}</span></div>
                                <div><span className="font-bold text-slate-400 uppercase tracking-wider block">País</span><span className="font-medium text-slate-900">{selectedRecord.country}</span></div>
                                <div><span className="font-bold text-slate-400 uppercase tracking-wider block">PEP Declarado</span>
                                    {selectedRecord.is_pep ? (
                                        <span className="text-red-600 font-bold">⚠️ SÍ - PEP ({selectedRecord.details.pep_details})</span>
                                    ) : (
                                        <span className="text-green-600">NO</span>
                                    )}
                                </div>
                            </div>

                            {/* Section: Discrepancy check & manual correction */}
                            <div>
                                <h3 className="font-bold text-slate-800 mb-3 border-l-4 border-blue-500 pl-2">Datos Declarados e Información Extraída por la IA</h3>
                                
                                <div className="space-y-4">
                                    {/* Document Mismatches */}
                                    <div className="grid grid-cols-3 gap-4 items-center border-b border-slate-50 pb-3">
                                        <div>
                                            <label className="text-xs font-bold text-slate-500 uppercase tracking-wider">Nombre en la Cédula</label>
                                            <input
                                                type="text"
                                                name="full_name_cedula"
                                                value={editForm.full_name_cedula}
                                                onChange={handleFormChange}
                                                className="w-full mt-1 px-3 py-2 border rounded-lg text-sm bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500"
                                            />
                                        </div>
                                        <div className="text-xs">
                                            <span className="text-slate-400 block font-semibold">Leído del Documento por IA:</span>
                                            <span className="font-medium text-slate-800 italic">"{selectedRecord.input_full_name_cedula || 'No disponible'}"</span>
                                        </div>
                                        <div>
                                            {checkMismatch('name', editForm.full_name_cedula, selectedRecord.user_name) && (
                                                <span className="inline-block px-2.5 py-1 rounded-lg text-xs font-bold bg-amber-50 text-amber-700 border border-amber-200">
                                                    ⚠️ Discrepa del perfil ({selectedRecord.user_name})
                                                </span>
                                            )}
                                        </div>
                                    </div>

                                    {/* NIT / Document */}
                                    <div className="grid grid-cols-3 gap-4 items-center border-b border-slate-50 pb-3">
                                        <div>
                                            <label className="text-xs font-bold text-slate-500 uppercase tracking-wider">NIT / Documento (RUT)</label>
                                            <input
                                                type="text"
                                                name="document_id_rut"
                                                value={editForm.document_id_rut}
                                                onChange={handleFormChange}
                                                className={`w-full mt-1 px-3 py-2 border rounded-lg text-sm bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500 ${
                                                    checkMismatch('document', editForm.document_id_rut, selectedRecord.rut_nit) ? 'border-red-300 bg-red-50/20' : ''
                                                }`}
                                            />
                                        </div>
                                        <div className="text-xs">
                                            <span className="text-slate-400 block font-semibold">NIT Leído en el RUT por IA:</span>
                                            <span className="font-mono font-medium text-slate-800 italic">"{selectedRecord.rut_nit || 'No extraído'}"</span>
                                        </div>
                                        <div>
                                            {checkMismatch('document', editForm.document_id_rut, selectedRecord.rut_nit) && (
                                                <span className="inline-block px-2.5 py-1 rounded-lg text-xs font-bold bg-red-50 text-red-600 border border-red-200">
                                                    ❌ Mismatch: Verifica el PDF del RUT
                                                </span>
                                            )}
                                        </div>
                                    </div>

                                    {/* Dirección */}
                                    <div className="grid grid-cols-3 gap-4 items-center border-b border-slate-50 pb-3">
                                        <div>
                                            <label className="text-xs font-bold text-slate-500 uppercase tracking-wider">Dirección Física</label>
                                            <input
                                                type="text"
                                                name="address"
                                                value={editForm.address}
                                                onChange={handleFormChange}
                                                className="w-full mt-1 px-3 py-2 border rounded-lg text-sm bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500"
                                            />
                                        </div>
                                        <div className="text-xs">
                                            <span className="text-slate-400 block font-semibold">Dirección registrada:</span>
                                            <span className="font-medium text-slate-800 italic">"{selectedRecord.input_address || 'No declarada'}"</span>
                                        </div>
                                        <div></div>
                                    </div>

                                    {/* Departamento y Ciudad */}
                                    <div className="grid grid-cols-3 gap-4 items-center border-b border-slate-50 pb-3">
                                        <div className="grid grid-cols-2 gap-2">
                                            <div>
                                                <label className="text-[10px] font-bold text-slate-500 uppercase tracking-wider">Depto</label>
                                                <input
                                                    type="text"
                                                    name="department"
                                                    value={editForm.department}
                                                    onChange={handleFormChange}
                                                    className="w-full mt-1 px-2.5 py-1.5 border rounded-lg text-xs bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500"
                                                />
                                            </div>
                                            <div>
                                                <label className="text-[10px] font-bold text-slate-500 uppercase tracking-wider">Ciudad</label>
                                                <input
                                                    type="text"
                                                    name="city"
                                                    value={editForm.city}
                                                    onChange={handleFormChange}
                                                    className={`w-full mt-1 px-2.5 py-1.5 border rounded-lg text-xs bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500 ${
                                                        checkMismatch('city', editForm.city, selectedRecord.rut_city) ? 'border-red-300 bg-red-50/20' : ''
                                                    }`}
                                                />
                                            </div>
                                        </div>
                                        <div className="text-xs">
                                            <span className="text-slate-400 block font-semibold">Ciudad Leída en RUT por IA:</span>
                                            <span className="font-medium text-slate-800 italic">"{selectedRecord.rut_city || 'No extraída'}"</span>
                                        </div>
                                        <div>
                                            {checkMismatch('city', editForm.city, selectedRecord.rut_city) && (
                                                <span className="inline-block px-2.5 py-1 rounded-lg text-xs font-bold bg-red-50 text-red-600 border border-red-200">
                                                    ❌ Mismatch en Ciudad
                                                </span>
                                            )}
                                        </div>
                                    </div>

                                    {/* Bank and account type */}
                                    <div className="grid grid-cols-3 gap-4 items-center border-b border-slate-50 pb-3">
                                        <div className="grid grid-cols-2 gap-2">
                                            <div>
                                                <label className="text-[10px] font-bold text-slate-500 uppercase tracking-wider">Banco</label>
                                                <select
                                                    name="bank_ach_code"
                                                    value={editForm.bank_ach_code}
                                                    onChange={(e) => {
                                                        const selectedCode = e.target.value;
                                                        const selectedBank = COLOMBIA_BANKS.find(b => b.code === selectedCode);
                                                        setEditForm(prev => ({
                                                            ...prev,
                                                            bank_ach_code: selectedCode,
                                                            bank_name: selectedBank ? selectedBank.name : ''
                                                        }));
                                                    }}
                                                    className="w-full mt-1 px-2.5 py-1.5 border rounded-lg text-xs bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500"
                                                >
                                                    <option value="">Seleccione un Banco</option>
                                                    {COLOMBIA_BANKS.map((b) => (
                                                        <option key={b.code} value={b.code}>
                                                            {b.name} ({b.code})
                                                        </option>
                                                    ))}
                                                </select>
                                            </div>
                                            <div>
                                                <label className="text-[10px] font-bold text-slate-500 uppercase tracking-wider">Tipo Cuenta</label>
                                                <select
                                                    name="bank_account_type"
                                                    value={editForm.bank_account_type}
                                                    onChange={handleFormChange}
                                                    className="w-full mt-1 px-2 py-1.5 border rounded-lg text-xs bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500"
                                                >
                                                    <option value="Ahorros">Ahorros</option>
                                                    <option value="Corriente">Corriente</option>
                                                    <option value="Digital">Digital / Depósito</option>
                                                </select>
                                            </div>
                                        </div>
                                        <div className="text-xs">
                                            <span className="text-slate-400 block font-semibold">Banco Registrado por Usuario:</span>
                                            <span className="font-semibold text-blue-700 block mb-1">"{selectedRecord.input_bank_name || editForm.bank_name || 'No declarado'}"</span>
                                            <span className="text-slate-400 block font-semibold">Banco Leído por IA:</span>
                                            <span className="font-medium text-slate-800 italic">"{selectedRecord.bank_name || 'No extraído'}"</span>
                                        </div>
                                        <div></div>
                                    </div>

                                    {/* Account Number */}
                                    <div className="grid grid-cols-3 gap-4 items-center border-b border-slate-50 pb-3">
                                        <div>
                                            <label className="text-xs font-bold text-slate-500 uppercase tracking-wider">Número de Cuenta Bancaria</label>
                                            <input
                                                type="text"
                                                name="bank_account_number"
                                                value={editForm.bank_account_number}
                                                onChange={handleFormChange}
                                                className={`w-full mt-1 px-3 py-2 border rounded-lg text-sm bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500 ${
                                                    checkMismatch('account', editForm.bank_account_number, selectedRecord.bank_account_number) ? 'border-red-300 bg-red-50/20' : ''
                                                }`}
                                            />
                                        </div>
                                        <div className="text-xs">
                                            <span className="text-slate-400 block font-semibold">Cuenta Leída por IA:</span>
                                            <span className="font-mono font-medium text-slate-800 italic">"{selectedRecord.bank_account_number || 'No extraída'}"</span>
                                        </div>
                                        <div>
                                            {checkMismatch('account', editForm.bank_account_number, selectedRecord.bank_account_number) && (
                                                <span className="inline-block px-2.5 py-1 rounded-lg text-xs font-bold bg-red-50 text-red-600 border border-red-200">
                                                    ❌ Mismatch: Verifica el Certificado Bancario
                                                </span>
                                            )}
                                        </div>
                                    </div>

                                </div>
                            </div>

                            {/* Section: RUT Tax configuration profile */}
                            <div className="bg-slate-50 p-5 rounded-xl border border-slate-200">
                                <h3 className="font-bold text-slate-800 mb-3 flex items-center gap-1.5">
                                    💼 Perfil Tributario de Retenciones (Colombia)
                                </h3>

                                <div className="grid grid-cols-3 gap-6">
                                    {/* Regime display & update */}
                                    <div>
                                        <label className="text-xs font-bold text-slate-500 uppercase block mb-1">Régimen Fiscal (RUT)</label>
                                        <input
                                            type="text"
                                            name="tax_regime"
                                            value={editForm.tax_regime}
                                            onChange={handleFormChange}
                                            placeholder="Ej: Régimen Simple (RST)"
                                            className="w-full px-3 py-2 border rounded-lg text-sm bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500"
                                        />
                                        <span className="text-[10px] text-slate-400 mt-1 block">Leído por IA: "{selectedRecord.tax_regime || 'No detectado'}"</span>
                                    </div>

                                    {/* Retefuente config */}
                                    <div>
                                        <label className="text-xs font-bold text-slate-500 uppercase flex items-center gap-1 mb-2">
                                            <input
                                                type="checkbox"
                                                name="apply_retefuente"
                                                checked={editForm.apply_retefuente}
                                                onChange={handleFormChange}
                                                className="rounded text-blue-600"
                                            />
                                            Aplica Retefuente
                                        </label>
                                        <div className="flex items-center gap-2">
                                            <input
                                                type="number"
                                                step="0.1"
                                                name="retefuente_rate"
                                                disabled={!editForm.apply_retefuente}
                                                value={editForm.retefuente_rate}
                                                onChange={handleFormChange}
                                                className="w-24 px-3 py-1.5 border rounded-lg text-sm bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500 disabled:bg-slate-100 disabled:text-slate-400"
                                            />
                                            <span className="text-sm font-semibold text-slate-500">%</span>
                                        </div>
                                        <span className="text-[10px] text-slate-400 mt-1 block">Simple/RST = 0%. No Declarante = 6%. Declarante = 6%.</span>
                                    </div>

                                    {/* ReteICA config */}
                                    <div>
                                        <label className="text-xs font-bold text-slate-500 uppercase flex items-center gap-1 mb-2">
                                            <input
                                                type="checkbox"
                                                name="apply_reteica"
                                                checked={editForm.apply_reteica}
                                                onChange={handleFormChange}
                                                className="rounded text-blue-600"
                                            />
                                            Aplica ReteICA
                                        </label>
                                        <div className="flex items-center gap-2">
                                            <input
                                                type="number"
                                                step="0.001"
                                                name="reteica_rate"
                                                disabled={!editForm.apply_reteica}
                                                value={editForm.reteica_rate}
                                                onChange={handleFormChange}
                                                className="w-24 px-3 py-1.5 border rounded-lg text-sm bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500 disabled:bg-slate-100 disabled:text-slate-400"
                                            />
                                            <span className="text-sm font-semibold text-slate-500">%</span>
                                        </div>
                                        <span className="text-[10px] text-slate-400 mt-1 block">
                                            {editForm.tax_regime?.includes('Simple') || editForm.tax_regime?.includes('RST')
                                                ? 'Régimen Simple (RST): 0% Exento por Ley'
                                                : `${getReteicaForCity(editForm.city).label} (${editForm.city || 'Municipio'})`}
                                        </span>
                                    </div>
                                </div>

                                <div className="mt-4 grid grid-cols-2 gap-4 border-t border-slate-200 pt-3">
                                    <div>
                                        <label className="text-xs font-bold text-slate-500 block mb-1">Código DIVIPOLA Municipio (Opcional - DIAN)</label>
                                        <input
                                            type="text"
                                            name="municipio_id"
                                            value={editForm.municipio_id}
                                            onChange={handleFormChange}
                                            placeholder="Ej: 11001"
                                            className="w-32 px-3 py-1.5 border rounded-lg text-xs bg-white"
                                        />
                                    </div>
                                </div>
                            </div>

                            {/* Section: Documents links */}
                            <div>
                                <h3 className="font-bold text-slate-800 mb-3 border-l-4 border-green-500 pl-2">Documentos Adjuntos</h3>
                                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-sm">
                                    <a
                                        href={selectedRecord.profile_photo_url}
                                        target="_blank"
                                        rel="noopener noreferrer"
                                        className="flex items-center justify-center gap-2 p-3 border rounded-xl hover:bg-slate-50 text-blue-600 border-slate-200 bg-white font-semibold transition text-center"
                                    >
                                        📸 Foto del Usuario
                                    </a>
                                    <a
                                        href={selectedRecord.rut_url}
                                        target="_blank"
                                        rel="noopener noreferrer"
                                        className="flex items-center justify-center gap-2 p-3 border rounded-xl hover:bg-slate-50 text-blue-600 border-slate-200 bg-white font-semibold transition text-center"
                                    >
                                        📄 RUT
                                    </a>
                                    <a
                                        href={selectedRecord.cedula_url}
                                        target="_blank"
                                        rel="noopener noreferrer"
                                        className="flex items-center justify-center gap-2 p-3 border rounded-xl hover:bg-slate-50 text-blue-600 border-slate-200 bg-white font-semibold transition text-center"
                                    >
                                        📄 Cédula
                                    </a>
                                    <a
                                        href={selectedRecord.bank_certificate_url}
                                        target="_blank"
                                        rel="noopener noreferrer"
                                        className="flex items-center justify-center gap-2 p-3 border rounded-xl hover:bg-slate-50 text-blue-600 border-slate-200 bg-white font-semibold transition text-center"
                                    >
                                        📄 Cert. Bancario
                                    </a>
                                </div>
                            </div>

                        </div>

                        {/* Footer / Actions */}
                        <div className="p-6 border-t bg-slate-50 flex justify-between items-center">
                            <div>
                                {rejecting ? (
                                    <div className="flex gap-2 items-center">
                                        <input
                                            type="text"
                                            placeholder="Escribe el motivo del rechazo..."
                                            value={rejectionReason}
                                            onChange={(e) => setRejectionReason(e.target.value)}
                                            className="px-3 py-2 border rounded-lg text-sm bg-white w-80"
                                        />
                                        <button
                                            onClick={handleReject}
                                            disabled={submitting}
                                            className="px-4 py-2 bg-red-600 hover:bg-red-700 text-white font-bold rounded-lg text-sm transition"
                                        >
                                            Confirmar Rechazo
                                        </button>
                                        <button
                                            onClick={() => setRejecting(false)}
                                            className="px-3 py-2 bg-slate-200 text-slate-700 font-semibold rounded-lg text-sm hover:bg-slate-300"
                                        >
                                            Cancelar
                                        </button>
                                    </div>
                                ) : (
                                    <button
                                        onClick={() => setRejecting(true)}
                                        className="px-5 py-2.5 bg-red-50 text-red-600 hover:bg-red-100 font-bold rounded-lg text-sm border border-red-200 transition"
                                    >
                                        ❌ Rechazar Solicitud
                                    </button>
                                )}
                            </div>

                            <div className="flex gap-3">
                                <button
                                    onClick={() => setSelectedRecord(null)}
                                    className="px-5 py-2.5 bg-slate-200 hover:bg-slate-300 text-slate-700 font-bold rounded-lg text-sm transition"
                                >
                                    Cerrar
                                </button>
                                {!rejecting && (
                                    <button
                                        onClick={handleApprove}
                                        disabled={submitting}
                                        className="px-6 py-2.5 bg-green-600 hover:bg-green-700 text-white font-bold rounded-lg text-sm shadow-sm transition"
                                    >
                                        {submitting ? "Procesando..." : "✅ Aprobar KYC y Guardar Tasas"}
                                    </button>
                                )}
                            </div>
                        </div>

                    </div>
                </div>
            )}
        </div>
    );
};

export default AdminKYC;





