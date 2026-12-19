import './lib/app.css';
import { mount } from 'svelte';
import App from './App.svelte';
import { applyTheme, theme } from './lib/theme.svelte';
import { startRealtime } from './lib/realtime.svelte';

// Une reconstruction remplace les fichiers JS : un onglet resté ouvert sur
// l'ancienne version ne peut plus charger ses vues à la demande. On recharge
// une fois la page ; la garde de 10 s évite une boucle si un fichier manque
// réellement côté serveur.
const CHUNK_RELOAD_KEY = 'dashboard-chunk-reload';
let chunkReloaded = false;

window.addEventListener('vite:preloadError', (event) => {
  event.preventDefault();
  if (chunkReloaded) return;
  let last = 0;
  try {
    last = Number(sessionStorage.getItem(CHUNK_RELOAD_KEY) || 0);
  } catch {
    // stockage indisponible : la garde locale ci-dessous suffit
  }
  if (Date.now() - last < 10_000) return;
  chunkReloaded = true;
  try {
    sessionStorage.setItem(CHUNK_RELOAD_KEY, String(Date.now()));
  } catch {
    // stockage indisponible
  }
  window.location.reload();
});

// Appliqué AVANT le premier rendu : pas de flash de thème.
applyTheme(theme.current);

// Un seul coordinateur SSE pour tout le tableau de bord.
startRealtime();

const app = mount(App, {
  target: document.getElementById('app') as HTMLElement
});

export default app;
