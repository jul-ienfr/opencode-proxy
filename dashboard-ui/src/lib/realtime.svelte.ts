/**
 * Coordinateur temps réel — un SEUL flux SSE, un SEUL coordonnateur.
 *
 * Le flux est lu avec `fetch` + `ReadableStream` (et non `EventSource`) pour
 * pouvoir envoyer l'en-tête `X-Dashboard-Token` : quand `dashboard_trust.require_token`
 * est actif, `/api/events` est en 401 hors loopback sans ce jeton.
 *
 * Comportements :
 *  - `connected` ouvre, `ping` prouve la vitalité (le serveur envoie un
 *    `ping` toutes les 30 s d'inactivité) ;
 *  - un watchdog déclare le flux mort après 45 s de silence (un socket figé
 *    ne déclenche jamais d'erreur de lecture) ;
 *  - reconnexion en back-off exponentiel 1 s → 30 s ;
 *  - le polling de secours (5 s) ne tourne QUE quand le SSE est absent ;
 *  - jeton saisi → reconnexion immédiate avec le nouvel en-tête ;
 *  - onglet masqué → fermeture ; onglet de retour → invalidation complète ;
 *  - chaque événement invalide par TAG. Les `Query` n'existent que pendant le
 *    montage d'une page : invalider « history » ne recharge donc que si la
 *    page Requêtes est réellement à l'écran. C'est ça, « ne recharger que
 *    l'utile ».
 */

import { invalidateAll, invalidateTag } from './query.svelte';
import { showToast } from './toast.svelte';
import { getToken, TOKEN_EVENT } from './token';

export type RealtimeStatus = 'connecting' | 'open' | 'closed';

/** Délai au-delà duquel on considère le flux mort (le serveur ping à 30 s). */
const SILENCE_MS = 45_000;
/** Fréquence du contrôle de silence. */
const WATCHDOG_MS = 15_000;
const MIN_RETRY_MS = 1_000;
const MAX_RETRY_MS = 30_000;
const FALLBACK_POLL_MS = 5_000;

/** Délais de debounce observés côté client historiquement. */
const DEBOUNCE_STATS_MS = 200;
const DEBOUNCE_CONFIG_MS = 300;
const DEBOUNCE_VPN_MS = 50;

type EventName =
  | 'ping'
  | 'connected'
  | 'stats_updated'
  | 'quotas_updated'
  | 'models_updated'
  | 'free_models_updated'
  | 'vpn_event'
  | 'geo_warning';

type Listener = (payload: unknown) => void;

export const realtime = $state<{
  status: RealtimeStatus;
  lastEventAt: number;
  reconnects: number;
}>({
  status: 'closed',
  lastEventAt: 0,
  reconnects: 0
});

const listeners = new Map<EventName, Set<Listener>>();
const debounceTimers = new Map<string, ReturnType<typeof setTimeout>>();

let source: AbortController | null = null;
let retryTimer: ReturnType<typeof setTimeout> | null = null;
let fallbackTimer: ReturnType<typeof setInterval> | null = null;
let watchdogTimer: ReturnType<typeof setInterval> | null = null;
let retryDelayMs = MIN_RETRY_MS;
let started = false;

/**
 * Abonne un composant à un événement SSE brut.
 * Retourne la fonction de désabonnement (à utiliser dans `$effect`).
 */
export function onEvent(name: EventName, listener: Listener): () => void {
  let set = listeners.get(name);
  if (!set) {
    set = new Set();
    listeners.set(name, set);
  }
  set.add(listener);
  return () => {
    set.delete(listener);
  };
}

/** Debounce nommé : les rafales (kill/restart de station) ne coûtent qu'un refresh. */
function debounce(key: string, ms: number, fn: () => void): void {
  const existing = debounceTimers.get(key);
  if (existing) clearTimeout(existing);
  debounceTimers.set(
    key,
    setTimeout(() => {
      debounceTimers.delete(key);
      fn();
    }, ms)
  );
}

function emit(name: EventName, payload: unknown): void {
  const set = listeners.get(name);
  if (set) for (const fn of set) fn(payload);
}

function parse(data: string): unknown {
  if (!data) return null;
  try {
    return JSON.parse(data);
  } catch {
    return data;
  }
}

function markAlive(): void {
  realtime.lastEventAt = Date.now();
}

function stopFallback(): void {
  if (fallbackTimer) {
    clearInterval(fallbackTimer);
    fallbackTimer = null;
  }
}

function startFallback(): void {
  if (fallbackTimer) return;
  // Polling de secours : uniquement quand le flux temps réel est absent.
  fallbackTimer = setInterval(() => invalidateAll(), FALLBACK_POLL_MS);
}

function scheduleReconnect(): void {
  if (retryTimer) return;
  realtime.reconnects += 1;
  retryTimer = setTimeout(() => {
    retryTimer = null;
    void connect();
  }, retryDelayMs);
  retryDelayMs = Math.min(retryDelayMs * 2, MAX_RETRY_MS);
}

function closeSource(): void {
  if (source) {
    source.abort();
    source = null;
  }
}

/** Traite un événement SSE déjà décodé (nom + data concaténée). */
function handleEvent(name: string, data: string): void {
  switch (name) {
    case 'ping':
      markAlive();
      break;

    case 'connected':
      markAlive();
      realtime.status = 'open';
      retryDelayMs = MIN_RETRY_MS;
      stopFallback();
      emit('connected', null);
      // On repart d'une base fraîche à la (re)connexion.
      invalidateAll();
      break;

    case 'stats_updated':
      markAlive();
      // Rafales d'événements : un seul couple de refresh pour tout le lot.
      debounce('stats', DEBOUNCE_STATS_MS, () => {
        invalidateTag('stats');
        invalidateTag('history');
      });
      emit('stats_updated', null);
      break;

    case 'quotas_updated':
      markAlive();
      invalidateTag('quotas');
      emit('quotas_updated', null);
      break;

    case 'models_updated': {
      markAlive();
      const payload = parse(data);
      // Les polls quota publient `{count}` : pas de notification pour ça.
      if (payload && typeof payload === 'object') emit('models_updated', payload);
      invalidateTag('config');
      debounce('config', DEBOUNCE_CONFIG_MS, () => {
        invalidateTag('stats');
        invalidateTag('history');
      });
      break;
    }

    case 'free_models_updated': {
      markAlive();
      const payload = parse(data);
      if (payload && typeof payload === 'object') emit('free_models_updated', payload);
      invalidateTag('config');
      invalidateTag('free_models');
      break;
    }

    case 'vpn_event':
      markAlive();
      emit('vpn_event', parse(data));
      // Rafales de kill/restart : un seul refresh pour toute la rafale.
      debounce('vpn', DEBOUNCE_VPN_MS, () => invalidateTag('vpn'));
      break;

    case 'geo_warning': {
      markAlive();
      const payload = parse(data);
      if (payload && typeof payload === 'object' && 'message' in payload) {
        const message = (payload as { message: unknown }).message;
        if (typeof message === 'string' && message) showToast(message, 'warning');
      }
      invalidateTag('geo');
      emit('geo_warning', payload);
      break;
    }

    case 'stats_refresh':
      markAlive();
      invalidateTag('stats');
      invalidateTag('history');
      break;
  }
}

/** Décode un bloc SSE (`event:`, `data:`…) et le distribue. */
function dispatchBlock(block: string): void {
  let eventName = 'message';
  const dataLines: string[] = [];
  for (const line of block.split(/\r?\n/)) {
    if (!line || line.startsWith(':')) continue;
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    const value = colon === -1 ? '' : line.slice(colon + 1).replace(/^ /, '');
    if (field === 'event') eventName = value;
    else if (field === 'data') dataLines.push(value);
  }
  if (eventName !== 'message') handleEvent(eventName, dataLines.join('\n'));
}

/** Consomme tous les blocs complets du tampon, renvoie le reliquat. */
function drain(buffer: string): string {
  for (;;) {
    const sep = buffer.match(/\r?\n\r?\n/);
    if (!sep || sep.index === undefined) return buffer;
    dispatchBlock(buffer.slice(0, sep.index));
    buffer = buffer.slice(sep.index + sep[0].length);
  }
}

/** Le flux s'est arrêté sans fermeture volontaire : polling + reconnexion. */
function streamFailed(ctrl: AbortController): void {
  if (source !== ctrl) return; // flux obsolète
  source = null;
  realtime.status = 'closed';
  startFallback();
  scheduleReconnect();
}

async function connect(): Promise<void> {
  if (typeof fetch === 'undefined') return;
  if (retryTimer) {
    clearTimeout(retryTimer);
    retryTimer = null;
  }
  closeSource();

  const ctrl = new AbortController();
  source = ctrl;
  realtime.status = 'connecting';
  markAlive();

  try {
    const token = getToken();
    const headers: Record<string, string> = { Accept: 'text/event-stream' };
    if (token) headers['X-Dashboard-Token'] = token;

    const resp = await fetch('/api/events', {
      headers,
      signal: ctrl.signal,
      cache: 'no-store'
    });
    if (!resp.ok || !resp.body) throw new Error(`SSE HTTP ${resp.status}`);

    realtime.status = 'open';
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      buffer = drain(buffer);
    }
    if (!ctrl.signal.aborted) streamFailed(ctrl);
  } catch {
    if (ctrl.signal.aborted) return;
    streamFailed(ctrl);
  }
}

/** Démarre le coordinateur (appelé une fois par `main.ts`). */
export function startRealtime(): void {
  if (started) return;
  started = true;

  void connect();

  if (!source) startFallback();

  // Watchdog : un flux ouvert mais figé ne produit jamais d'erreur de lecture.
  watchdogTimer = setInterval(() => {
    if (!source) return;
    if (Date.now() - realtime.lastEventAt > SILENCE_MS) {
      realtime.status = 'closed';
      closeSource();
      startFallback();
      scheduleReconnect();
    }
  }, WATCHDOG_MS);

  // Onglet masqué : on ne paie rien. Onglet revenu : tout est potentiellement
  // périmé, on invalide et on rouvre le flux si besoin.
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      closeSource();
      stopFallback();
    } else {
      invalidateAll();
      if (!source) void connect();
      if (!source && !fallbackTimer) startFallback();
    }
  });

  // Jeton saisi : le flux précédent a échoué en 401, on retente aussitôt.
  window.addEventListener(TOKEN_EVENT, () => {
    if (!source) void connect();
  });
}
