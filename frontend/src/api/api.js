import axios from "axios";
import { captureApiError, clearSentryUser } from "../utils/sentry";

// Support both NEXT_PUBLIC_API_BASE (Next.js) and REACT_APP_API_BASE (CRA/Vite)
const BASE = import.meta.env.VITE_API_BASE || "https://api.tuempresainternacional.com";

export const api = axios.create({
  baseURL: BASE,
  withCredentials: true,
});

export const clearLocalSession = () => {
  localStorage.removeItem('access_token');
  localStorage.removeItem('token');
  localStorage.removeItem('userId');
  localStorage.removeItem('admin_token');
  clearSentryUser();
};

export const logoutSession = async (allDevices = false) => {
  try {
    await api.post('/auth/logout', { all_devices: Boolean(allDevices) });
  } catch (err) {
    // Always clear client session state even if backend session already expired
  } finally {
    clearLocalSession();
  }
};

// Add request interceptor to include access token
api.interceptors.request.use((config) => {
  const token = localStorage.getItem('access_token');
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

const AUTH_SKIP_REFRESH_PATHS = [
  '/auth/login',
  '/auth/refresh',
  '/auth/logout',
  '/auth/register',
  '/auth/change-password',
  '/auth/set-transaction-pin',
  '/auth/forgot-password',
  '/auth/reset-password',
  '/auth/magic-merchant',
];

const PROTECTED_ROUTE_PREFIXES = ['/dashboard', '/admin', '/transport', '/merchant'];

const shouldSkipRefresh = (url) =>
  AUTH_SKIP_REFRESH_PATHS.some((path) => (url || '').includes(path));

let refreshPromise = null;

const requestRefreshToken = () => {
  if (!refreshPromise) {
    refreshPromise = axios
      .post(`${BASE}/auth/refresh`, {}, { withCredentials: true })
      .then((res) => {
        const newToken = res?.data?.access_token;
        if (!newToken) {
          throw new Error('Refresh response missing access_token');
        }
        localStorage.setItem('access_token', newToken);
        return newToken;
      })
      .finally(() => {
        refreshPromise = null;
      });
  }
  return refreshPromise;
};

api.interceptors.response.use(
  (response) => response,
  async (error) => {
    const originalRequest = error?.config;
    const status = error?.response?.status;

    if (!status || status >= 500) {
      captureApiError(error);
    }

    if (
      status !== 401 ||
      !originalRequest ||
      originalRequest._retry ||
      shouldSkipRefresh(originalRequest.url) ||
      localStorage.getItem('admin_token')
    ) {
      return Promise.reject(error);
    }

    originalRequest._retry = true;

    try {
      const newToken = await requestRefreshToken();
      originalRequest.headers = originalRequest.headers || {};
      originalRequest.headers.Authorization = `Bearer ${newToken}`;
      return api(originalRequest);
    } catch (refreshError) {
      clearLocalSession();
      if (typeof window !== 'undefined') {
        const currentPath = window.location.pathname || '';
        const isProtected = PROTECTED_ROUTE_PREFIXES.some((prefix) =>
          currentPath.startsWith(prefix)
        );
        if (isProtected && currentPath !== '/login') {
          window.location.href = '/login';
        }
      }
      return Promise.reject(refreshError);
    }
  }
);

export const calculateBinary = async (payload) => {
  const res = await api.post('/api/binary/calculate', payload);
  return res.data;
};

export const calculateUnilevel = async (payload) => {
  const res = await api.post('/api/unilevel/calculate', payload);
  return res.data;
};
