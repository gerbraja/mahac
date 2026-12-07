import React from 'react';

export default function PaginationBar({
    total = 0,
    limit = 25,
    offset = 0,
    onPageChange,
    onLimitChange,
    pageSizeOptions = [10, 25, 50, 100],
    loading = false,
    itemLabel = 'registros',
}) {
    const safeLimit = Math.max(1, Number(limit) || 25);
    const safeTotal = Math.max(0, Number(total) || 0);
    const safeOffset = Math.max(0, Number(offset) || 0);

    const totalPages = Math.max(1, Math.ceil(safeTotal / safeLimit));
    const currentPage = Math.min(totalPages, Math.floor(safeOffset / safeLimit) + 1);
    const start = safeTotal === 0 ? 0 : safeOffset + 1;
    const end = Math.min(safeTotal, safeOffset + safeLimit);

    const isFirst = currentPage <= 1;
    const isLast = safeTotal === 0 || currentPage >= totalPages;

    const goToOffset = (nextOffset) => {
        if (loading || !onPageChange) return;
        const clamped = Math.max(0, Math.min(nextOffset, Math.max(0, (totalPages - 1) * safeLimit)));
        onPageChange(clamped);
    };

    const btnBase =
        'px-3 py-1.5 rounded-lg text-xs font-semibold border transition select-none';
    const btnActive =
        'bg-white text-slate-700 border-slate-300 hover:bg-slate-100 cursor-pointer';
    const btnDisabled =
        'bg-slate-100 text-slate-400 border-slate-200 cursor-not-allowed';

    return (
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 px-4 py-3 bg-slate-50 border-t border-slate-200 rounded-b-xl">
            <div className="flex flex-wrap items-center gap-3 text-xs sm:text-sm text-slate-600">
                <span>
                    {safeTotal === 0 ? (
                        <>Sin {itemLabel}</>
                    ) : (
                        <>
                            Mostrando <strong className="text-slate-900">{start}–{end}</strong> de{' '}
                            <strong className="text-slate-900">{safeTotal.toLocaleString('es-CO')}</strong> {itemLabel}
                        </>
                    )}
                </span>

                {onLimitChange && (
                    <label className="inline-flex items-center gap-1.5 text-xs text-slate-600">
                        <span>Mostrar:</span>
                        <select
                            value={safeLimit}
                            disabled={loading}
                            onChange={(e) => onLimitChange(Number(e.target.value))}
                            className="border border-slate-300 rounded-md px-2 py-1 text-xs bg-white text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-500"
                        >
                            {pageSizeOptions.map((opt) => (
                                <option key={opt} value={opt}>
                                    {opt}
                                </option>
                            ))}
                        </select>
                    </label>
                )}
            </div>

            <div className="flex items-center flex-wrap gap-1.5">
                <button
                    type="button"
                    onClick={() => goToOffset(0)}
                    disabled={loading || isFirst}
                    className={`${btnBase} ${loading || isFirst ? btnDisabled : btnActive}`}
                    aria-label="Primera página"
                >
                    « Primera
                </button>
                <button
                    type="button"
                    onClick={() => goToOffset(safeOffset - safeLimit)}
                    disabled={loading || isFirst}
                    className={`${btnBase} ${loading || isFirst ? btnDisabled : btnActive}`}
                    aria-label="Página anterior"
                >
                    ‹ Anterior
                </button>

                <span className="px-3 py-1.5 text-xs font-semibold text-slate-700 bg-white border border-slate-200 rounded-lg">
                    Página {currentPage} de {totalPages}
                </span>

                <button
                    type="button"
                    onClick={() => goToOffset(safeOffset + safeLimit)}
                    disabled={loading || isLast}
                    className={`${btnBase} ${loading || isLast ? btnDisabled : btnActive}`}
                    aria-label="Página siguiente"
                >
                    Siguiente ›
                </button>
                <button
                    type="button"
                    onClick={() => goToOffset((totalPages - 1) * safeLimit)}
                    disabled={loading || isLast}
                    className={`${btnBase} ${loading || isLast ? btnDisabled : btnActive}`}
                    aria-label="Última página"
                >
                    Última »
                </button>
            </div>
        </div>
    );
}
