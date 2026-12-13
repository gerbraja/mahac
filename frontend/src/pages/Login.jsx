import React, { useState, useEffect } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { api } from '../api/api';
import TeiLogo from '../components/TeiLogo';
import { syncSentryUserFromStorage } from '../utils/sentry';

const CompleteRegistration = React.lazy(() => import('./CompleteRegistration'));

export default function Login() {
    const navigate = useNavigate();
    const location = useLocation();
    const [view, setView] = useState(location.state?.view || 'login');
    const [formData, setFormData] = useState({ username: '', password: '' });
    const [forgotEmail, setForgotEmail] = useState('');
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState('');
    const [successMsg, setSuccessMsg] = useState('');

    useEffect(() => {
        const queryReturnTo = new URLSearchParams(location.search).get('returnTo');
        const target = location.state?.from || queryReturnTo;
        if (target && target.startsWith('/') && target !== '/login') {
            localStorage.setItem('returnTo', target);
        }
    }, [location.state, location.search]);

    const handleChange = (e) => {
        setFormData({ ...formData, [e.target.name]: e.target.value });
    };

    const handleSubmit = async (e) => {
        e.preventDefault();
        setLoading(true);
        setError('');

        try {
            const response = await api.post('/auth/login', {
                username: formData.username,
                password: formData.password
            });

            const newToken = response.data.access_token;
            localStorage.setItem('access_token', newToken);

            try {
                const userResponse = await api.get('/auth/me');
                localStorage.setItem('userId', userResponse.data.id);
            } catch (err) {
                console.warn("Could not fetch user info immediately, but proceeding.", err);
            }

            syncSentryUserFromStorage();

            const queryReturnTo = new URLSearchParams(location.search).get('returnTo');
            let returnTo = location.state?.from || queryReturnTo || localStorage.getItem('returnTo');
            if (returnTo && (!returnTo.startsWith('/') || returnTo.startsWith('//'))) {
                returnTo = null;
            }
            let userIsAdmin = false;
            
            try {
                const base64Url = response.data.access_token.split('.')[1];
                const base64 = base64Url.replace(/-/g, '+').replace(/_/g, '/');
                const tokenPayload = JSON.parse(atob(base64));
                userIsAdmin = !!tokenPayload.is_admin;
            } catch (e) {
                console.error("Error decoding token payload", e);
            }

            // Guard: If returnTo goes to admin path but user is not admin, discard it
            if (returnTo && returnTo.startsWith('/admin') && !userIsAdmin) {
                localStorage.removeItem('returnTo');
                returnTo = null;
            }

            if (returnTo) {
                localStorage.removeItem('returnTo');
                navigate(returnTo);
            } else {
                if (userIsAdmin) {
                    navigate('/admin');
                } else {
                    navigate('/dashboard');
                }
            }
        } catch (err) {
            console.error('Login error:', err);
            setError(err.response?.data?.detail || 'Error al iniciar sesión. Verifica tus credenciales.');
        } finally {
            setLoading(false);
        }
    };

    const handleForgotPassword = async (e) => {
        e.preventDefault();
        setLoading(true);
        setError('');
        setSuccessMsg('');

        try {
            await api.post('/auth/forgot-password', { email: forgotEmail });
            setSuccessMsg('Si el correo existe en nuestro sistema, recibirás un enlace en breve. Revisa también tu carpeta de spam.');
            setForgotEmail('');
        } catch (err) {
            setError('Ocurrió un error. Por favor intenta de nuevo.');
        } finally {
            setLoading(false);
        }
    };

    const inputStyle = {
        width: '100%',
        padding: '0.75rem',
        borderRadius: '0.5rem',
        border: '2px solid rgba(59, 130, 246, 0.3)',
        outline: 'none',
        fontSize: '1rem',
        boxSizing: 'border-box'
    };

    const pageStyle = {
        minHeight: '100vh',
        background: 'linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '2rem'
    };

    // ── Complete Registration View ─────────────────────────────────────────────
    if (view === 'complete-registration') {
        return (
            <div style={{ minHeight: '100vh', background: 'linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%)', padding: '2rem' }}>
                <div style={{ maxWidth: '800px', margin: '0 auto' }}>
                    <div style={{ textAlign: 'center', marginBottom: '1rem' }}>
                        <TeiLogo size="medium" showSubtitle={true} />
                    </div>
                    <React.Suspense fallback={<div style={{ color: 'white', textAlign: 'center' }}>Cargando formulario de registro...</div>}>
                        <CompleteRegistration />
                    </React.Suspense>
                    <div style={{ textAlign: 'center', marginTop: '1.5rem' }}>
                        <p style={{ color: 'white', marginBottom: '0.5rem' }}>¿Ya eres un afiliado activo?</p>
                        <button
                            onClick={() => setView('login')}
                            style={{
                                background: 'white', border: 'none', color: '#1e3a8a',
                                padding: '0.5rem 1rem', borderRadius: '0.5rem', fontWeight: 'bold',
                                cursor: 'pointer', fontSize: '1rem', boxShadow: '0 4px 6px rgba(0,0,0,0.1)'
                            }}
                        >
                            Iniciar Sesión Aquí
                        </button>
                    </div>
                </div>
            </div>
        );
    }

    // ── Forgot Password View ──────────────────────────────────────────────────
    if (view === 'forgot-password') {
        return (
            <div style={pageStyle}>
                <div style={{ maxWidth: '400px', width: '100%' }}>
                    <div style={{ textAlign: 'center', marginBottom: '2rem' }}>
                        <TeiLogo size="medium" showSubtitle={true} />
                    </div>

                    <div style={{ background: 'white', borderRadius: '1rem', padding: '2rem', boxShadow: '0 8px 32px rgba(0,0,0,0.1)' }}>
                        <div style={{ textAlign: 'center', marginBottom: '1.5rem' }}>
                            <div style={{ fontSize: '2.5rem', marginBottom: '0.5rem' }}>🔑</div>
                            <h2 style={{ color: '#1e3a8a', fontSize: '1.4rem', fontWeight: 'bold', margin: 0 }}>
                                ¿Olvidaste tu contraseña?
                            </h2>
                            <p style={{ color: '#6b7280', fontSize: '0.875rem', marginTop: '0.5rem' }}>
                                Ingresa tu correo y te enviaremos un enlace para restablecerla.
                            </p>
                        </div>

                        {successMsg ? (
                            <div style={{
                                padding: '1rem', borderRadius: '0.5rem',
                                background: 'rgba(34, 197, 94, 0.1)', border: '1px solid rgba(34, 197, 94, 0.3)',
                                color: '#15803d', fontSize: '0.875rem', textAlign: 'center'
                            }}>
                                ✅ {successMsg}
                            </div>
                        ) : (
                            <form onSubmit={handleForgotPassword} style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
                                <div>
                                    <label style={{ display: 'block', color: '#1e3a8a', fontSize: '0.875rem', fontWeight: '500', marginBottom: '0.5rem' }}>
                                        Correo electrónico
                                    </label>
                                    <input
                                        type="email"
                                        value={forgotEmail}
                                        onChange={(e) => setForgotEmail(e.target.value)}
                                        required
                                        style={inputStyle}
                                        placeholder="tu@correo.com"
                                    />
                                </div>

                                {error && (
                                    <div style={{
                                        padding: '0.75rem', borderRadius: '0.5rem',
                                        background: 'rgba(239, 68, 68, 0.1)', color: '#dc2626',
                                        fontSize: '0.875rem', border: '1px solid rgba(239, 68, 68, 0.3)'
                                    }}>
                                        {error}
                                    </div>
                                )}

                                <button
                                    type="submit"
                                    disabled={loading}
                                    style={{
                                        width: '100%', padding: '0.875rem', borderRadius: '0.5rem',
                                        background: loading ? '#9ca3af' : 'linear-gradient(to right, #3b82f6, #1e40af)',
                                        color: 'white', border: 'none', fontSize: '1rem',
                                        fontWeight: 'bold', cursor: loading ? 'not-allowed' : 'pointer',
                                        transition: 'all 0.3s'
                                    }}
                                >
                                    {loading ? 'Enviando...' : 'Enviar enlace de recuperación'}
                                </button>
                            </form>
                        )}

                        <div style={{ textAlign: 'center', marginTop: '1.5rem' }}>
                            <button
                                onClick={() => { setView('login'); setError(''); setSuccessMsg(''); }}
                                style={{
                                    background: 'transparent', border: 'none',
                                    color: '#3b82f6', cursor: 'pointer',
                                    textDecoration: 'underline', fontSize: '0.875rem'
                                }}
                            >
                                ← Volver al Login
                            </button>
                        </div>
                    </div>
                </div>
            </div>
        );
    }

    // ── Login View (default) ──────────────────────────────────────────────────
    return (
        <div style={pageStyle}>
            <div style={{ maxWidth: '400px', width: '100%' }}>
                <div style={{ textAlign: 'center', marginBottom: '2rem' }}>
                    <TeiLogo size="medium" showSubtitle={true} />
                </div>

                <div style={{ background: 'white', borderRadius: '1rem', padding: '2rem', boxShadow: '0 8px 32px rgba(0, 0, 0, 0.1)' }}>
                    <h2 style={{ color: '#1e3a8a', fontSize: '1.5rem', fontWeight: 'bold', marginBottom: '1.5rem', textAlign: 'center' }}>
                        Iniciar Sesión
                    </h2>

                    <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
                        <div>
                            <label style={{ display: 'block', color: '#1e3a8a', fontSize: '0.875rem', fontWeight: '500', marginBottom: '0.5rem' }}>
                                Usuario
                            </label>
                            <input
                                type="text"
                                name="username"
                                value={formData.username}
                                onChange={handleChange}
                                required
                                style={inputStyle}
                                placeholder="admin"
                            />
                        </div>

                        <div>
                            <label style={{ display: 'block', color: '#1e3a8a', fontSize: '0.875rem', fontWeight: '500', marginBottom: '0.5rem' }}>
                                Contraseña
                            </label>
                            <input
                                type="password"
                                name="password"
                                value={formData.password}
                                onChange={handleChange}
                                required
                                style={inputStyle}
                                placeholder="••••••••"
                            />
                        </div>

                        {error && (
                            <div style={{
                                padding: '0.75rem', borderRadius: '0.5rem',
                                background: 'rgba(239, 68, 68, 0.1)', color: '#dc2626',
                                fontSize: '0.875rem', border: '1px solid rgba(239, 68, 68, 0.3)'
                            }}>
                                {error}
                            </div>
                        )}

                        <button
                            type="submit"
                            disabled={loading}
                            style={{
                                width: '100%', padding: '0.875rem', borderRadius: '0.5rem',
                                background: loading ? '#9ca3af' : 'linear-gradient(to right, #3b82f6, #1e40af)',
                                color: 'white', border: 'none', fontSize: '1rem',
                                fontWeight: 'bold', cursor: loading ? 'not-allowed' : 'pointer',
                                transition: 'all 0.3s'
                            }}
                        >
                            {loading ? 'Iniciando sesión...' : 'Iniciar Sesión'}
                        </button>
                    </form>

                    <div style={{ marginTop: '1.5rem', textAlign: 'center', display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
                        <button
                            onClick={() => { setView('forgot-password'); setError(''); }}
                            style={{
                                background: 'transparent', border: 'none',
                                color: '#3b82f6', cursor: 'pointer',
                                textDecoration: 'underline', fontSize: '0.875rem'
                            }}
                        >
                            ¿Olvidaste tu contraseña?
                        </button>

                        <button
                            onClick={() => setView('complete-registration')}
                            style={{
                                background: 'transparent', border: 'none',
                                color: '#3b82f6', cursor: 'pointer',
                                textDecoration: 'underline', fontSize: '0.875rem'
                            }}
                        >
                            ¿Eres pre-afiliado? Completa tu registro aquí
                        </button>

                        <button
                            onClick={() => navigate('/')}
                            style={{
                                background: 'transparent', border: 'none',
                                color: '#6b7280', cursor: 'pointer', fontSize: '0.875rem'
                            }}
                        >
                            ← Volver al inicio
                        </button>
                    </div>
                </div>
            </div>
        </div>
    );
}
