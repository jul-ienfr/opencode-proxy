/**
 * Jeton d'authentification du dashboard (`DASHBOARD_TOKEN`).
 *
 * Stocké dans `localStorage.dashboard_token` et envoyé dans l'en-tête
 * `X-Dashboard-Token` — jamais dans l'URL, où il finirait dans les journaux
 * et l'historique du navigateur.
 */

const TOKEN_KEY = 'dashboard_token';

/** Émis quand un jeton vient d'être saisi : le flux SSE peut se reconnecter. */
export const TOKEN_EVENT = 'dashboard-token-updated';

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string | null): void {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token.trim());
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    // stockage indisponible : on continue sans jeton
  }
  if (token && typeof window !== 'undefined') {
    window.dispatchEvent(new Event(TOKEN_EVENT));
  }
}
