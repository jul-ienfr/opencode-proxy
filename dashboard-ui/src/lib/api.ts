/**
 * Couche HTTP du dashboard.
 *
 * Contrat :
 *  - jeton stocké dans `localStorage.dashboard_token`, envoyé en
 *    `X-Dashboard-Token` (jamais dans l'URL) ;
 *  - sur 401 on demande le jeton puis on rejoue UNE fois la requête ;
 *    une requête parallèle qui voit le jeton changer rejoue sans redemander ;
 *  - une saisie annulée ou vide n'est pas redemandée à chaque polling : il
 *    faut recharger la page pour resaisir le jeton ;
 *  - toute réponse non-2xx lève `ApiError` portant le statut + le corps
 *    (tronqué) pour que chaque vue puisse afficher un message exploitable.
 *
 * Ajouts qualité : timeout par tentative, `AbortSignal` (annulation des
 * requêtes obsolètes), et construction de query-string centralisée.
 */

import { t } from './i18n.svelte';
import { getToken, setToken } from './token';

/** Délai au-delà duquel une requête est considérée comme perdue (ms). */
const DEFAULT_TIMEOUT_MS = 20_000;

export class ApiError extends Error {
  readonly status: number;
  readonly body: string;

  constructor(status: number, body: string) {
    super(`HTTP ${status}: ${body.slice(0, 200)}`);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
  }

  /** Message court et lisible pour l'affichage utilisateur. */
  get short(): string {
    return this.body ? `HTTP ${this.status}` : `HTTP ${this.status}`;
  }
}

/** Construit `?a=1&b=2` en ignorant les valeurs `undefined`/`null`/vide. */
export function qs(params: Record<string, string | number | null | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue;
    search.set(key, String(value));
  }
  const str = search.toString();
  return str ? `?${str}` : '';
}

/** Fetch avec en-tête d'authentification, sans interprétation du corps. */
async function fetchWithToken(url: string, options: RequestInit = {}): Promise<Response> {
  const headers = new Headers(options.headers || {});
  const token = getToken();
  if (token) headers.set('X-Dashboard-Token', token);
  return fetch(url, { ...options, headers });
}

/**
 * Round d'authentification : incrémenté quand l'opérateur saisit un jeton.
 * Les requêtes parallèles d'une même vue (stats + série temporelle) capturent
 * ce numéro avant l'envoi ; la première qui reçoit 401 ouvre la saisie, les
 * suivantes voient le numéro changé et rejouent sans seconde fenêtre.
 */
let tokenRound = 0;
let promptDismissed = false;

function ensureToken(sentRound: number): string | null {
  // Un autre appel a déjà fourni un jeton pendant que cette requête volait.
  if (tokenRound !== sentRound) return getToken();
  // Saisie déjà refusée : ne pas harceler l'opérateur à chaque polling.
  if (promptDismissed) return null;
  if (typeof window === 'undefined' || typeof window.prompt !== 'function') {
    promptDismissed = true;
    return null;
  }
  try {
    const entered = window.prompt(t('dashboard_token_prompt'), getToken() ?? '');
    if (entered === null || !entered.trim()) {
      promptDismissed = true;
      return null;
    }
    setToken(entered.trim());
    tokenRound += 1;
    return getToken();
  } catch {
    promptDismissed = true;
    return null;
  }
}

/**
 * Exécute une requête et renvoie le corps JSON décodé.
 * `signal` permet d'annuler (composant démonté, réponse obsolète).
 */
export async function request<T>(url: string, options: RequestInit = {}): Promise<T> {
  const callerSignal = options.signal as AbortSignal | undefined;

  async function attempt(): Promise<{ resp: Response; clear: () => void }> {
    const timeoutCtrl = new AbortController();
    const timer = setTimeout(() => timeoutCtrl.abort(), DEFAULT_TIMEOUT_MS);

    // L'annulation appelant et le timeout interne fusionnent en un seul signal.
    const signal = callerSignal
      ? anySignal([callerSignal, timeoutCtrl.signal])
      : timeoutCtrl.signal;

    try {
      const resp = await fetchWithToken(url, { ...options, signal });
      return { resp, clear: () => clearTimeout(timer) };
    } catch (err) {
      clearTimeout(timer);
      throw err;
    }
  }

  const sentRound = tokenRound;
  let { resp, clear } = await attempt();

  if (resp.status === 401) {
    // Le temps passé dans le prompt ne doit pas consommer le timeout du retry.
    clear();
    const token = ensureToken(sentRound);
    if (token) ({ resp, clear } = await attempt());
  }

  try {
    if (!resp.ok) {
      const text = await resp.text().catch(() => '');
      throw new ApiError(resp.status, text);
    }

    // 204 / corps vide : on renvoie `undefined` typé.
    const contentType = resp.headers.get('content-type') || '';
    if (!contentType.includes('application/json')) {
      const text = await resp.text();
      return (text ? JSON.parse(text) : undefined) as T;
    }
    return (await resp.json()) as T;
  } finally {
    clear();
  }
}

/** Fusion de deux `AbortSignal` (passage par un contrôleur en `once`). */
function anySignal(signals: AbortSignal[]): AbortSignal {
  const ctrl = new AbortController();
  const onAbort = () => ctrl.abort();
  for (const s of signals) {
    if (s.aborted) {
      ctrl.abort();
      break;
    }
    s.addEventListener('abort', onAbort, { once: true });
  }
  return ctrl.signal;
}

export function apiGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { signal });
}

export function apiPost<T>(
  path: string,
  body?: unknown,
  signal?: AbortSignal
): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal
  });
}

export function apiPut<T>(
  path: string,
  body?: unknown,
  signal?: AbortSignal
): Promise<T> {
  return request<T>(path, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal
  });
}

export function apiDelete<T>(path: string, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: 'DELETE', signal });
}
