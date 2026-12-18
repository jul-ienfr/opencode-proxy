"""test_free_multi_attempt.py — [plan 19/08 §1/§2] multi-station free retry.

Verifies the two GUI-configurable free-recovery options:

  max_free_attempts        (1-3, default 2)  — free strikes per request,
                              each on a DIFFERENT station/IP (fresh bucket)
  free_exception_fallback  (station-first/direct, default station-first)
                              — dead tunnel → retry another station BEFORE
                              the residential-IP direct fallback

Coverage by plan verification item:

  (a) non-stream 429 sur A → retry B → OK            test_non_stream_429_retries_fresh_station
      + never re-strikes A, rotation only for A, on_request counted once
  (a') non-stream budget épuisé (429 A, 429 B) → None (payant), pas de
      direct fallback sur 429 final                   test_non_stream_budget_exhausted_returns_none
  (c) non-stream: exception tunnel sur A, station-first → retry B → OK
                                                      test_non_stream_tunnel_failure_retries_station
  (d) non-stream: exception tunnel sur A, direct mode → direct fallback
      immédiat (legacy), jamais B                     test_non_stream_direct_mode_legacy_fallback
  (b) stream 429: cooldown (model, IP) + rotation + refuse flag, strict_free
      variant; la boucle stream elle-même (closure du handler) n'est pas
      invocable hors handler — sa décision « continue sans réverter
      _using_free » est couverte par _on_free_429_stream + _free_max_attempts
      + la revue du code                         test_stream_429_cooldown_rotation_refuse
  (c'/d') stream CM: direct_fallback=False → _FreeTunnelFailure re-raisé
      (la boucle caller retente une station fraîche) ; direct_fallback=True
      → fallback httpx direct legacy, station préservée dans le ContextVar
                                                      test_stream_tunnel_failure_raises_free_tunnel_failure
                                                      test_stream_direct_mode_legacy_direct_fallback
  (e) exclusion cumulée (real FreeIPPool._best_station_excluding_many):
      jamais re-striker une IP déjà tentée            test_excluding_many_never_restrikes
  (f) hot-reload: mutation EN PLACE d'IP_ROTATION (ce que fait
      POST /api/vpn-config → _persist_vpn_config) change la stratégie sans
      restart — clamps, enum, valeurs dégradées       test_hot_reload_in_place_mutation

Invariant A.0 (jamais d'artefact payant sur API_BASE_FREE) est vérifié sur
CHAQUE essai free des tests non-stream (headers + body capturés par le
fake curl).

Never touches the live system: no real curl/httpx (both faked), no VPN,
no DB write (free-usage logging no-op'd).
"""

import asyncio
import contextlib
import json

import pytest

import opencode as oc
from free_ip_pool import FreeIPPool

PAID_KEY_MARKER = "sk-ant-test-paid-key-1234567890"
PAID_HEADERS = {
    "Authorization": f"Bearer {PAID_KEY_MARKER}",
    "x-api-key": PAID_KEY_MARKER,
    "User-Agent": "claude-cli/1.0.3 (Claude Code) custom-agent/0.1",
    "Cookie": "session=abc123; ubid=xyz",
    "x-request-id": "req_test_123",
    "x-stainless-arch": "x64",
    "x-stainless-lang": "python",
    "anthropic-version": "2023-06-01",
    "Content-Type": "application/json",
}
FREE_MODEL = "paid-test-model-free"
PAID_MODEL = "paid-test-model"


def assert_no_paid_artifacts(label, headers, body=""):
    """Invariant A.0 (voir test_invariant_a0.py) — aucun artefact payant.

    [gate 2026-09-17] ``authorization`` doit valoir EXACTEMENT
    ``Bearer public`` (identité officielle exigée par l'amont).
    """
    import re

    # Les fakes capturent les headers tels que construits (casse mixte) :
    # normaliser avant d'assertir.
    headers = {k.lower(): v for k, v in headers.items()}
    for name in ("x-api-key", "cookie", "x-request-id"):
        assert name not in headers, f"{label}: forbidden header {name!r} reached API_BASE_FREE"
    assert headers.get("authorization") == "Bearer public", (
        f"{label}: Authorization must be exactly 'Bearer public', got {headers.get('authorization')!r}"
    )
    for name, value in headers.items():
        assert not name.startswith("x-stainless-"), f"{label}: SDK identifier {name!r} reached API_BASE_FREE"
        assert PAID_KEY_MARKER not in value, f"{label}: paid key leaked in header {name!r} (value={value!r})"
    ua = headers.get("user-agent", "")
    assert "claude-cli" not in ua and "python-httpx" not in ua, (
        f"{label}: client UA leaked to the free endpoint: {ua!r}"
    )
    # [per-IP vault] L'UA est versionnée par IP (pool mesuré 1.18.31/1.19.3,
    # cf. free.identities) — accepter toute UA officielle du pool, pas le
    # seul singleton global (les fakes utilisent des IPs/Hash qui tombent
    # sur l'autre version).
    try:
        from free.identities import VERSION_SPECS as _VS

        _ok_uas = {
            f"opencode/{_v} ai-sdk/provider-utils/{_ai} {_spec['bun']}"
            for _v, _spec in _VS.items()
            for _ai in ("4.0.23", "4.0.40")
        }
    except Exception:
        _ok_uas = set()
    _ok_uas.add(oc._OPENCODE_OFFICIAL_UA)
    _ok_uas.add("opencode/latest/2.4.1/cli")
    with contextlib.suppress(Exception):
        _ok_uas.add(oc._OPENCODE_OFFICIAL_UA_RESPONSES)
    assert ua in _ok_uas, f"{label}: official per-IP UA expected (one of {sorted(_ok_uas)}), got {ua!r}"
    # [ALIGNEMENT 2026-10-20] Wire officiel 1.19.3 — identité de session portée
    # par x-opencode-session-id / x-session-affinity / x-session-id, quartet
    # 1.18.x abandonné (mesuré non requis par la porte).
    from config import free_gate

    assert free_gate.identity_ok(headers), (
        f"{label}: aucun en-tête d'identité de session free (attendu l'un de {free_gate.SESSION_IDENTITY_HEADERS})"
    )
    _sid = (
        headers.get("x-opencode-session-id")
        or headers.get("x-session-affinity")
        or headers.get("x-session-id")
        or headers.get("x-opencode-session")
    )
    assert re.fullmatch(r"ses_[0-9a-f]{12}[0-9A-Za-z]{14}", _sid or ""), f"{label}: bad free session ID: {_sid!r}"
    if body:
        assert PAID_KEY_MARKER not in body, f"{label}: paid key leaked in request body"


class _Station:
    """Duck-typed VPNManager: exactly the attributes the free path reads."""

    def __init__(self, n, ip, socks5_url):
        self._station = n
        self.status = "connected"
        self.current_ip = ip
        self.socks5_url = socks5_url
        self._quota_per_ip = 15
        self.current_identity = {
            "impersonate": "chrome131",
            "user_agent": None,
            "extra_headers": {},
        }


class _StubVpn:
    """_vpn_manager double: proxy_mode=vpn forces the VPN branch."""

    proxy_mode = "vpn"
    current_ip = "10.0.0.1"


class _FakeResp:
    """Minimal response double for the non-stream path: status + headers
    (lowercased, like httpx) + json()/text."""

    def __init__(self, status_code, headers=None, usage=None, text=""):
        self.status_code = status_code
        self.headers = headers or {}
        self._usage = usage or {}
        self.text = text

    def json(self):
        return {
            "usage": self._usage,
            "choices": [{"message": {"role": "assistant", "content": "echo"}}],
        }


class _FakeFreeCurl:
    """_do_free_request_curl_cffi double: scripted per-call responses,
    records (proxy_url, station) per attempt."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []  # [(proxy_url, station), ...]
        self.bodies = []  # body per attempt (model swap check)
        self.headers = []  # headers per attempt (invariant A.0)

    async def __call__(self, body, headers, proxy_url=None, station=None, endpoint=None, **kwargs):
        self.calls.append((proxy_url, station))
        self.bodies.append(body)
        self.headers.append(headers)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _PoolMulti:
    """FreeIPPool double for the non-stream loop: real exclusion logic via
    _best_station_excluding_many, records rotation + on_request calls."""

    enabled = True
    active_station = None

    def __init__(self, stations):
        self._stations = stations
        self.rotated = []  # on_quota_exhausted(station) calls
        self.requests = 0  # on_request() calls (quota counter)
        self.hedge_winners = []  # note_hedge_winner(winner) calls (winner-only compta)

    async def on_request(self):
        self.requests += 1
        best = self._best_station()
        return best.socks5_url if best else None, best

    def _best_station(self):
        for st in self._stations:
            if self._station_usable(st, exclude_approaching=False):
                return st
        return None

    def _best_station_excluding_many(self, excluded, forced_pool=None):
        for exclude_approaching in (True, False):
            for st in self._stations:
                if st in excluded:
                    continue
                if self._station_usable(st, exclude_approaching=exclude_approaching):
                    return st
        return None

    def _station_usable(self, st, *, exclude_approaching=False):
        return st.status == "connected"

    def pick_candidates(self, forced_pool=None):
        """[Lot G] hedge wiring calls pick_candidates — mirror the real
        pool: all usable stations, routing preference = list order."""
        return [st for st in self._stations if self._station_usable(st, exclude_approaching=False)]

    def _socks5_next(self, excluded=None, model=None, forced_pool=None):
        # [P0/025 T003] Repli cross-provider du monolithe
        # (opencode.py:17465) : prochaine station connectée hors exclusion.
        excluded = excluded or set()
        for st in self._stations:
            if st not in excluded and self._station_usable(st, exclude_approaching=False):
                return st
        return None

    def on_quota_exhausted(self, station):
        self.rotated.append(station)

    def note_hedge_winner(self, winner, primary=None):
        self.hedge_winners.append(winner)


@pytest.fixture
def free_vpn_env(monkeypatch, tmp_path):
    """Point the free machinery at the fakes; neutralise live side effects."""
    monkeypatch.setattr(oc, "_vpn_manager", _StubVpn())
    monkeypatch.setattr(oc, "_get_cached_public_ip", lambda: "127.0.0.1")
    monkeypatch.setattr(oc, "_log_free_model_usage", lambda *a, **k: None)
    monkeypatch.setattr(oc, "_debug", lambda *a, **k: None)
    monkeypatch.setattr(oc, "_log", lambda *a, **k: None)
    monkeypatch.setattr(oc, "FREE_MODEL_MAP", {PAID_MODEL: FREE_MODEL})
    # [gate 2026-09-17] la session free ne doit jamais toucher logs/ en test
    monkeypatch.setattr(oc, "_FREE_SESSION_FILE", str(tmp_path / "_free_session_id"))
    oc._FREE_SESSION_CACHE = None
    oc._FREE_SESSION_TS = 0.0
    # [copie exacte 2026-09-18] msg_ par tâche : reset entre tests
    oc._free_msg_id.set(None)
    oc._free_model_cooldowns.clear()
    return oc


@pytest.fixture
def free_cfg(monkeypatch):
    """Save/restore the hot-reload keys on the LIVE IP_ROTATION dict
    (the same dict POST /api/vpn-config mutates in place).

    [FIX instabilité 2026-10-20] Ce fixture croyait qu'écrire
    ``IP_ROTATION["on_429_action"]`` suffisait. Le lecteur réel
    (``config.settings.get_429_action``) interroge ``yaml_get("ip_rotation", …)``
    — le YAML **live**. Tant que le dict `IP_ROTATION` et la section YAML ne
    font qu'un, la mutation passe ; mais dès qu'un rechargement YAML remplace la
    section (ce qui arrive en suite complète), la mutation est perdue, l'action
    retombe sur `config.yaml` (`both`) et les deux tests A4 échouent — chacun
    voyant *aussi* se produire l'action de l'autre mode. D'où l'intermittence :
    2 échecs sur un run, 0 sur le suivant, mêmes tests.

    On patche donc le LECTEUR pour qu'il lise l'état que le test pilote. La
    production n'est pas touchée : c'est le contrat du test qui devient explicite
    au lieu de dépendre d'un aliasing d'objet.
    """
    import config.settings as _st

    monkeypatch.setattr(
        _st,
        "get_429_action",
        lambda default="both": _st.normalize_429_action(oc.IP_ROTATION.get("on_429_action") or default, default),
    )
    saved = {
        k: oc.IP_ROTATION.get(k)
        for k in (
            "max_free_attempts",
            "free_exception_fallback",
            "strict_free",
            "auto_max_free_attempts",
            "station_count",
            "free_parallel",
            "on_429_action",
        )
    }
    # deep copy for dict values
    if isinstance(saved.get("free_parallel"), dict):
        saved["free_parallel"] = dict(saved["free_parallel"])
    # ensure known clean state for this test (station_count 2, free_parallel OFF)
    # otherwise a previous test file that changed station_count to 5 would leak
    oc.IP_ROTATION["station_count"] = 2
    # [v10 §15.1.3 hermeticity] force strict_free OFF: the live IP_ROTATION dict
    # is seeded from the machine's config.yaml (strict_free: true) and leaked
    # into the "budget exhausted → paid fallback" tests. Tests wanting strict
    # mode set it explicitly.
    oc.IP_ROTATION["strict_free"] = False
    # [PLAN-corrections-429 A4] neutraliser on_429_action (live config = "both"
    # d'après le plan ; les tests A4 le règlent explicitement par valeur).
    oc.IP_ROTATION["on_429_action"] = "both"
    oc.IP_ROTATION["free_parallel"] = {
        "enabled": False,
        "routing": "round-robin",
        "mode": "load-balance",
        "hedge_delay_ms": 300,
        "hedge_max_attempts": 1,
    }
    with contextlib.suppress(Exception):
        import config.settings as _st

        _st.FREE_PARALLEL.clear()
        _st.FREE_PARALLEL.update(_st._normalize_free_parallel(oc.IP_ROTATION["free_parallel"]))
        if hasattr(oc, "_free_ip_pool") and oc._free_ip_pool and hasattr(oc._free_ip_pool, "update_config"):
            oc._free_ip_pool.update_config(oc.IP_ROTATION)
    yield
    for k, v in saved.items():
        if v is None:
            oc.IP_ROTATION.pop(k, None)
        else:
            # restore dict copy to avoid aliasing
            oc.IP_ROTATION[k] = dict(v) if isinstance(v, dict) else v
    # also sync settings mirror and pool if free_parallel changed
    with contextlib.suppress(Exception):
        import config.settings as _st

        _st.FREE_PARALLEL.clear()
        _st.FREE_PARALLEL.update(_st._normalize_free_parallel(oc.IP_ROTATION.get("free_parallel", {})))
    with contextlib.suppress(Exception):
        if oc._free_ip_pool and hasattr(oc._free_ip_pool, "update_config"):
            oc._free_ip_pool.update_config(oc.IP_ROTATION)


def _free_body():
    return {"model": PAID_MODEL, "messages": [{"role": "user", "content": "hello"}]}


@pytest.mark.asyncio
async def test_dispatch_skips_ip_with_exhausted_ledger(free_vpn_env, free_cfg, monkeypatch):
    """[P0 2026-11-10] Une IP au bucket épuisé ne reçoit AUCUNE tentative.

    La sélection peut courir (rotation concurrente) entre le choix et le POST :
    le garde ledger au dispatch doit sauter la station, pas la re-striker.
    """
    a = _Station(1, "9.9.9.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "9.9.9.2", "socks5://127.0.0.1:1081")
    pool = _PoolMulti([a, b])
    pool.model_bucket_usable = lambda model, station: station is not a
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl(
        [_FakeResp(200, {"content-type": "application/json"}, usage={"prompt_tokens": 1, "completion_tokens": 1})]
    )
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)

    result = await oc._try_free_model_first(
        _free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL
    )
    assert result is not None
    # Station A (pré-sélectionnée par on_request) n'a jamais été frappée.
    assert [s for _p, s in fake.calls] == [b]


@pytest.mark.asyncio
async def test_admission_timeout_returns_503_without_dispatch(
    free_vpn_env, free_cfg, monkeypatch
):
    """[P0 2026-11-10] Slot saturé → 503 + Retry-After, aucune requête amont."""
    from contextlib import asynccontextmanager

    import free.pool as fp

    a = _Station(1, "9.9.9.3", "socks5://127.0.0.1:1080")
    pool = _PoolMulti([a])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl([])
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)

    @asynccontextmanager
    async def _busy_slot(model, station):
        raise fp.ModelSlotTimeout(model, station, 12.0, 2.0)
        yield  # pragma: no cover

    monkeypatch.setattr(oc, "_free_model_slot", _busy_slot)

    with pytest.raises(oc.FreeRefusal) as excinfo:
        await oc._try_free_model_first(
            _free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL
        )
    assert excinfo.value.status == 503
    assert excinfo.value.retry_after == "2"
    assert fake.calls == []


# ── (a) non-stream 429 sur A → retry B → OK ────────────────────────────────
@pytest.mark.asyncio
async def test_non_stream_429_retries_fresh_station(free_vpn_env, free_cfg, monkeypatch):
    """429 on station A consumes one attempt; the loop retries station B
    (fresh IP = fresh quota) and succeeds. A is never re-struck, the
    rotation fires ONLY for the 429'd station, and on_request() (the quota
    counter) runs exactly once for the whole request."""
    oc.IP_ROTATION["max_free_attempts"] = 2
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolMulti([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl(
        [
            _FakeResp(
                429,
                {"retry-after": "30", "content-type": "application/json"},
                text='{"error": "rate limited"}',
            ),
            _FakeResp(
                200,
                {"content-type": "application/json"},
                usage={"prompt_tokens": 3, "completion_tokens": 5},
            ),
        ]
    )
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)

    result = await oc._try_free_model_first(_free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL)
    assert result is not None, "free attempt 2 must succeed on station B"
    resp, _resp_headers, free_model, free_ip = result
    assert resp.status_code == 200
    assert free_model == FREE_MODEL
    assert free_ip == "2.2.2.2", "logged IP must be the SUCCESSFUL station's IP"

    # Two strikes, exactly one per station, A then B — never re-struck
    assert [p for p, _s in fake.calls] == [a.socks5_url, b.socks5_url]
    assert [s for _p, s in fake.calls] == [a, b]
    # Rotation only for the exhausted station A
    assert pool.rotated == [a]
    # Quota counter advances exactly once for the whole request
    assert pool.requests == 1
    # Invariant A.0 on EVERY free attempt (each station sees clean headers)
    for i, (headers, body) in enumerate(zip(fake.headers, fake.bodies, strict=False)):
        assert_no_paid_artifacts(f"non-stream attempt {i + 1}", headers, json.dumps(body))
        assert json.loads(json.dumps(body))["model"] == FREE_MODEL


# ── (a'') socks5 mode: round-robin `_socks5_next`, jamais la même proxy ────
class _Socks5Ep:
    """Minimal Socks5Endpoint double: negative _station, host:port pid."""

    def __init__(self, idx, *, enabled=True, usable=True):
        self._station = -idx
        self.enabled = enabled
        self._usable = usable
        self.current_ip = None  # socks5 has no docker IP
        self.pid = f"1.2.3.4:10{idx}80"
        self.socks5_url = f"socks5://1.2.3.4:10{idx}80"
        self._quota_per_ip = 15

    def __eq__(self, other):
        return isinstance(other, _Socks5Ep) and other._station == self._station

    def __hash__(self):
        return hash(self._station)

    def __repr__(self):
        return f"<Socks5Ep {self.pid}>"


class _Socks5PoolMulti:
    """FreeIPPool double in socks5 mode: round-robin ``_socks5_next`` with
    exclusion (docker stations inert — ``_stations`` stays empty)."""

    enabled = True
    socks5_mode = True
    active_station = None

    def __init__(self, eps):
        self._eps = eps
        self._rr = -1
        self.rotated = []  # on_quota_exhausted(ep) calls
        self.requests = 0  # on_request() calls (quota counter)

    async def on_request(self):
        self.requests += 1
        ep = self._socks5_next()
        self.active_station = ep
        return ep.socks5_url if ep else None, ep

    def _best_station(self):
        return None  # no docker stations in socks5 mode

    def _socks5_enabled_eps(self):
        return [ep for ep in self._eps if ep.enabled]

    def _socks5_usable(self, ep, *, exclude_approaching=False):
        """Same surface the pre-flight gate (_free_stations_exhausted) reads."""
        return ep.enabled and ep._usable

    def _socks5_next(self, excluded=None):
        eps = self._socks5_enabled_eps()
        excluded = excluded or set()
        start = (self._rr + 1) % len(eps)
        for i in range(len(eps)):
            ep = eps[(start + i) % len(eps)]
            if ep in excluded:
                continue
            if ep._usable:
                self._rr = (start + i) % len(eps)
                return ep
        return None

    def on_quota_exhausted(self, station):
        self.rotated.append(station)


@pytest.mark.asyncio
async def test_socks5_mode_429_retries_next_proxy(free_vpn_env, free_cfg, monkeypatch):
    """[Axe 3.1] socks5 attempt loop: 429 on proxy A → the NEXT round-robin
    proxy (exclusion never re-strikes A), usage logged with the proxy's
    host:port, the per-proxy pid cooldown set for A only, and the docker
    rotation machinery is NOT invoked (on_quota_exhausted records the ep)."""
    oc.IP_ROTATION["max_free_attempts"] = 2
    a = _Socks5Ep(1)
    b = _Socks5Ep(2)
    pool = _Socks5PoolMulti([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl(
        [
            _FakeResp(429, {"retry-after": "30"}, text='{"error": {"message": "Rate limit exceeded for free tier"}}'),
            _FakeResp(
                200,
                {"content-type": "application/json"},
                usage={"prompt_tokens": 3, "completion_tokens": 5},
            ),
        ]
    )
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)

    result = await oc._try_free_model_first(_free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL)
    assert result is not None and result[0].status_code == 200
    resp, _resp_headers, free_model, free_ip = result
    assert free_model == FREE_MODEL
    assert free_ip == b.pid, "usage row carries the SUCCESSFUL proxy's host:port"
    assert [s for _p, s in fake.calls] == [a, b], "proxy A then proxy B — never A again"
    assert pool.rotated == [a], "the 429'd proxy quota-exhausted exactly once"
    assert oc._free_cooldown_active(FREE_MODEL, a), "proxy A's pid cooldown set"
    assert not oc._free_cooldown_active(FREE_MODEL, b), "proxy B keeps a FRESH key"
    assert pool.requests == 1, "quota counter advances once for the whole request"


@pytest.mark.asyncio
async def test_socks5_mode_single_proxy_429_budget_exhausted(free_vpn_env, free_cfg, monkeypatch):
    """[Axe 3.1] ONE static proxy, 429 with max_free_attempts=2: the second
    pass of _socks5_next admits NO other proxy (exclusion never re-strikes
    the cooldowned one) → the loop breaks. [proxy_mode] socks5 (like vpn)
    NEVER falls back to the residential-IP direct path: the caller pays
    (None) directly. No infinite loop."""
    oc.IP_ROTATION["auto_max_free_attempts"] = False
    oc.IP_ROTATION["max_free_attempts"] = 2
    a = _Socks5Ep(1)
    pool = _Socks5PoolMulti([a])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl([_FakeResp(429, {"retry-after": "30"}, text="{}")])
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)
    direct_calls = []

    async def _fake_direct(url, body, headers):
        direct_calls.append(url)
        return _FakeResp(429, {"retry-after": "90"}, text="{}"), {}

    monkeypatch.setattr(oc, "_do_free_direct_request", _fake_direct)

    result = await oc._try_free_model_first(_free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL)
    assert result is None, "no second proxy → paid fallback (None)"
    assert [s for _p, s in fake.calls] == [a], "the sole proxy struck exactly once"
    assert direct_calls == [], "proxy_mode=socks5 → NO residential fallback (tunnels/paid only)"


# ── (a') non-stream budget épuisé → None (payant), pas de direct 429 ───────
@pytest.mark.asyncio
async def test_non_stream_budget_exhausted_returns_none(free_vpn_env, free_cfg, monkeypatch):
    """429 on A then 429 on B with max_free_attempts=2 → the final 429 is
    returned as-is (no direct residential fallback on a quota answer) and
    the caller falls back to paid (None)."""
    oc.IP_ROTATION["max_free_attempts"] = 2
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolMulti([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl(
        [
            _FakeResp(429, {"retry-after": "30"}, text='{"error": {"message": "Rate limit exceeded for free tier"}}'),
            _FakeResp(429, {"retry-after": "60"}, text='{"error": {"message": "Rate limit exceeded for free tier"}}'),
        ]
    )
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)
    direct_calls = []

    async def _fake_direct(url, body, headers):
        direct_calls.append(url)
        return _FakeResp(429, {"retry-after": "90"}, text="{}"), {}

    monkeypatch.setattr(oc, "_do_free_direct_request", _fake_direct)

    result = await oc._try_free_model_first(_free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL)
    assert result is None, "budget exhausted → paid fallback (None)"
    assert [s for _p, s in fake.calls] == [a, b], "both stations struck once"
    assert pool.rotated == [a, b], "both exhausted stations rotated"
    assert direct_calls == [], "no direct fallback on a final 429 (quota answer)"


# ── (c) non-stream: exception tunnel, station-first → retry B ──────────────
@pytest.mark.asyncio
async def test_non_stream_tunnel_failure_retries_station(free_vpn_env, free_cfg, monkeypatch):
    """Dead tunnel on A (exception) in station-first mode → retry station B
    BEFORE the direct residential fallback; B succeeds."""
    oc.IP_ROTATION["max_free_attempts"] = 2
    oc.IP_ROTATION["free_exception_fallback"] = "station-first"
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolMulti([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl(
        [
            RuntimeError("SOCKS5 tunnel dead"),
            _FakeResp(
                200,
                {"content-type": "application/json"},
                usage={"prompt_tokens": 3, "completion_tokens": 5},
            ),
        ]
    )
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)
    direct_calls = []

    async def _fake_direct(url, body, headers):
        direct_calls.append(url)
        return _FakeResp(200, {"content-type": "application/json"}), {}

    monkeypatch.setattr(oc, "_do_free_direct_request", _fake_direct)

    result = await oc._try_free_model_first(_free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL)
    assert result is not None
    assert result[0].status_code == 200
    assert [s for _p, s in fake.calls] == [a, b], "station-first: dead tunnel on A must retry B, not go direct"
    assert direct_calls == [], "direct residential fallback never reached"


# ── (d) exception fallback scoped on proxy_mode==direct ────────────────────
class _StubVpnDirect:
    """_vpn_manager double: proxy_mode=direct forces the direct branch."""

    proxy_mode = "direct"
    current_ip = "10.0.0.1"


@pytest.mark.asyncio
async def test_non_stream_exception_fallback_ignored_in_vpn_mode(free_vpn_env, free_cfg, monkeypatch):
    """[proxy_mode] vpn + free_exception_fallback=direct: the knob is
    IGNORED in vpn mode — a dead tunnel retries fresh stations while the
    budget lasts, then returns None (paid); the residential-IP direct
    fallback is NEVER attempted."""
    oc.IP_ROTATION["max_free_attempts"] = 2
    oc.IP_ROTATION["free_exception_fallback"] = "direct"
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolMulti([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl([RuntimeError("SOCKS5 tunnel dead"), RuntimeError("SOCKS5 tunnel dead 2")])
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)
    direct_calls = []

    async def _fake_direct(url, body, headers):
        direct_calls.append(url)
        return _FakeResp(200, {"content-type": "application/json"}), {}

    monkeypatch.setattr(oc, "_do_free_direct_request", _fake_direct)

    result = await oc._try_free_model_first(_free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL)
    assert result is None, "budget exhausted → paid fallback (None), never direct"
    assert [s for _p, s in fake.calls] == [a, b], "both stations struck before giving up (knob ignored in vpn mode)"
    assert direct_calls == [], "proxy_mode=vpn → NO residential direct fallback"


@pytest.mark.asyncio
async def test_free_direct_mode_uses_direct(free_vpn_env, free_cfg, monkeypatch):
    """[proxy_mode] direct: free traffic goes straight to the residential
    direct path (else branch) — curl_cffi / station picks never happen,
    the free_exception_fallback knob is irrelevant."""
    monkeypatch.setattr(oc, "_vpn_manager", _StubVpnDirect())
    oc.IP_ROTATION["max_free_attempts"] = 2
    oc.IP_ROTATION["free_exception_fallback"] = "direct"
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolMulti([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    fake = _FakeFreeCurl([RuntimeError("must never be called")])
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", fake)
    direct_calls = []

    async def _fake_direct(url, body, headers):
        direct_calls.append(url)
        return _FakeResp(200, {"content-type": "application/json"}), {}

    monkeypatch.setattr(oc, "_do_free_direct_request", _fake_direct)

    result = await oc._try_free_model_first(_free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL)
    assert result is not None and result[0].status_code == 200
    assert fake.calls == [], "proxy_mode=direct → the VPN/curl path is never entered"
    assert direct_calls == [oc.API_BASE_FREE], "free served via the residential direct branch"


# ── (b) stream 429: cooldown (model, IP) + rotation + refuse flag ─────────
class _PoolStream429(_PoolMulti):
    """Adds the stream-side protocol: notify_connection_failure (recorded)."""

    def notify_connection_failure(self, station):
        self.rotated.append(("signal", station))


@pytest.mark.asyncio
async def test_stream_429_cooldown_rotation_refuse(free_vpn_env, free_cfg, monkeypatch):
    """_on_free_429_stream (the stream-loop 429 handler): cooldowns the
    (model, IP) key of the ATTEMPTED station only — a different station
    keeps a FRESH key — rotates that station in the background, and
    returns the strict_free refuse flag (False here, True when every
    station is exhausted under strict_free)."""
    oc.IP_ROTATION["strict_free"] = False
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    refuse = oc._on_free_429_stream(FREE_MODEL, "30")
    assert refuse is False, "strict_free off → paid fallback (False)"
    # (model, IP) cooldown on the attempted station's IP…
    assert oc._free_cooldown_active(FREE_MODEL, a), "cooldown key must be set for the 429'd station"
    # …but station B carries a different IP → its key stays FRESH
    assert not oc._free_cooldown_active(FREE_MODEL, b), (
        "fresh station must NOT inherit the exhausted station's cooldown"
    )
    assert pool.rotated == [a], "background rotation fired for the 429'd station"

    # strict_free: every station exhausted → refuse instead of paying
    # [PLAN-corrections-429 A2] refuse UNIQUEMENT si toutes les stations
    # sont réellement épuisées — un seul 429 ne refuse plus tout.
    oc.IP_ROTATION["strict_free"] = True
    oc._set_free_cooldown(FREE_MODEL, 9999, a)
    oc._set_free_cooldown(FREE_MODEL, 9999, b)
    refuse = oc._on_free_429_stream(FREE_MODEL, "60")
    assert refuse is True, "strict_free + all stations exhausted → refuse"

    # strict_free A2 : stations NON épuisées → pas de refus (paid fallback)
    oc._free_model_cooldowns.clear()
    refuse = oc._on_free_429_stream(FREE_MODEL, "60")
    assert refuse is False, "strict_free + stations utilisables → False (retry/fallback)"


# ── [fix quota-vs-breaker] 429 quota : retry marqué, refus strict ─────────
class _FakeStream429Resp:
    """Minimal response double for _free_429_stream_decision: 429 + body."""

    status_code = 429
    headers = {"retry-after": "30"}

    async def aread(self):
        return b'{"error": {"message": "Free usage limit exceeded"}}'


@pytest.mark.asyncio
async def test_stream_429_retry_marks_rate_limited_for_pool(free_vpn_env, free_cfg, monkeypatch):
    """[fix quota-vs-breaker] Un 429 quota qui repart sur une station fraîche
    marque la tentative ``rate_limited`` : _open_free_stream transmettra ce
    drapeau au pool pour ne PAS alimenter le breaker timeout corrélé."""
    oc.IP_ROTATION["strict_free"] = False
    oc.IP_ROTATION["auto_max_free_attempts"] = False
    oc.IP_ROTATION["max_free_attempts"] = 2
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    decision, refuse = await oc._free_429_stream_decision(FREE_MODEL, _FakeStream429Resp(), 0, None, PAID_MODEL)
    assert decision == "retry_free", "budget restant → station fraîche"
    assert refuse is False
    attempt = oc._current_free_attempt.get() or {}
    assert attempt.get("rate_limited") is True, (
        "le prochain on_disconnect_retry doit savoir que la cause est un quota 429"
    )
    assert attempt.get("station") is a, "la station échouée reste exclue du retry"


@pytest.mark.asyncio
async def test_stream_429_budget_exhausted_strict_refuses_not_paid(free_vpn_env, free_cfg, monkeypatch):
    """[fix strict_free 429] Budget free épuisé en mode tunnel + strict_free :
    refus, même si une rotation est en vol (l'ancien gate
    ``_free_stations_exhausted`` renvoyait False et lançait une jambe payante
    avec une clé expirée)."""
    oc.IP_ROTATION["strict_free"] = True
    oc.IP_ROTATION["auto_max_free_attempts"] = False
    oc.IP_ROTATION["max_free_attempts"] = 2
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    # Simule la rotation en vol : _free_stations_exhausted() → False.
    pool.any_rotation_in_flight = lambda: True
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._set_free_cooldown(FREE_MODEL, 9999, a)
    oc._set_free_cooldown(FREE_MODEL, 9999, b)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    decision, refuse = await oc._free_429_stream_decision(FREE_MODEL, _FakeStream429Resp(), 1, None, PAID_MODEL)
    assert decision == "fallback_paid"
    assert refuse is True, "strict_free + tunnel → aucune jambe payante"


@pytest.mark.asyncio
async def test_stream_429_budget_exhausted_not_strict_falls_back_paid(free_vpn_env, free_cfg, monkeypatch):
    """Symétrique : strict_free OFF → comportement historique (paid)."""
    oc.IP_ROTATION["strict_free"] = False
    oc.IP_ROTATION["auto_max_free_attempts"] = False
    oc.IP_ROTATION["max_free_attempts"] = 2
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    decision, refuse = await oc._free_429_stream_decision(FREE_MODEL, _FakeStream429Resp(), 1, None, PAID_MODEL)
    assert decision == "fallback_paid"
    assert refuse is False


# ── [PLAN-corrections-429 §5 Lot A] on_429_action / strict_free / retry_after ──
@pytest.mark.asyncio
async def test_free_429_cooldown_only(free_vpn_env, free_cfg, monkeypatch):
    """A4 : on_429_action=cooldown → cooldown posé, PAS de rotation."""
    oc.IP_ROTATION["on_429_action"] = "cooldown"
    oc.IP_ROTATION["strict_free"] = False
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    refuse = oc._on_free_429_stream(FREE_MODEL, "30")
    assert refuse is False
    assert oc._free_cooldown_active(FREE_MODEL, a), "cooldown doit être posé"
    assert pool.rotated == [], "aucune rotation en mode cooldown seul"


@pytest.mark.asyncio
async def test_free_429_rotate_only(free_vpn_env, free_cfg, monkeypatch):
    """A4 : on_429_action=rotate → rotation, PAS de cooldown."""
    oc.IP_ROTATION["on_429_action"] = "rotate"
    oc.IP_ROTATION["strict_free"] = False
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    refuse = oc._on_free_429_stream(FREE_MODEL, "30")
    assert refuse is False
    assert not oc._free_cooldown_active(FREE_MODEL, a), "aucun cooldown en mode rotate seul"
    assert pool.rotated == [a], "rotation déclenchée pour la station 429"


@pytest.mark.asyncio
async def test_free_429_both(free_vpn_env, free_cfg, monkeypatch):
    """A4 : on_429_action=both → cooldown + rotation (comportement historique)."""
    oc.IP_ROTATION["on_429_action"] = "both"
    oc.IP_ROTATION["strict_free"] = False
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    refuse = oc._on_free_429_stream(FREE_MODEL, "30")
    assert refuse is False
    assert oc._free_cooldown_active(FREE_MODEL, a), "cooldown posé"
    assert pool.rotated == [a], "rotation déclenchée"


@pytest.mark.asyncio
async def test_strict_free_station_first(free_vpn_env, free_cfg, monkeypatch):
    """A3 : strict_free + station-first → stations fraîches d'abord, refus
    seulement quand TOUTES épuisées."""
    oc.IP_ROTATION["strict_free"] = True
    oc.IP_ROTATION["free_exception_fallback"] = "station-first"
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    # une seule station cooldownée → l'autre sert encore → pas de refus
    oc._set_free_cooldown(FREE_MODEL, 9999, a)
    assert oc._on_free_429_stream(FREE_MODEL, "60") is False
    # toutes épuisées → refus
    oc._set_free_cooldown(FREE_MODEL, 9999, b)
    assert oc._on_free_429_stream(FREE_MODEL, "60") is True


@pytest.mark.asyncio
async def test_strict_free_direct(free_vpn_env, free_cfg, monkeypatch):
    """A3 : strict_free + direct → jamais de refus ici (le caller tente la
    jambe résidentielle directe, jamais de jambe paid)."""
    oc.IP_ROTATION["strict_free"] = True
    oc.IP_ROTATION["free_exception_fallback"] = "direct"
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    oc._set_free_cooldown(FREE_MODEL, 9999, a)
    oc._set_free_cooldown(FREE_MODEL, 9999, b)
    assert oc._on_free_429_stream(FREE_MODEL, "60") is False, (
        "mode direct → False même stations épuisées (jambe directe en aval)"
    )


@pytest.mark.asyncio
async def test_strict_free_refuse_all_exhausted(free_vpn_env, free_cfg, monkeypatch):
    """A2 : refus seulement si TOUTES les stations sont réellement épuisées."""
    oc.IP_ROTATION["strict_free"] = True
    oc.IP_ROTATION["free_exception_fallback"] = "station-first"
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    oc._current_free_attempt.set({"station": a, "proxy_url": a.socks5_url})

    assert oc._on_free_429_stream(FREE_MODEL, "60") is False, "stations fraîches → pas de refus"
    oc._set_free_cooldown(FREE_MODEL, 9999, a)
    oc._set_free_cooldown(FREE_MODEL, 9999, b)
    assert oc._on_free_429_stream(FREE_MODEL, "60") is True, "tout épuisé → refus"


def test_free_quota_exhausted_retry_after_type():
    """A1 : FreeQuotaExhausted.retry_after est une string entière, jamais un float."""
    exc = oc.FreeQuotaExhausted(str(int(oc._free_429_cooldown_seconds(""))))
    assert isinstance(exc.retry_after, str), "retry_after doit être une str"
    assert exc.retry_after == "120", "défaut 120s en string entière"
    assert "." not in exc.retry_after, "pas de représentation float"


# ── (c') stream CM: direct_fallback=False → _FreeTunnelFailure re-raisé ────
class _FakeCurlSessionRaise:
    """curl_cffi AsyncSession double whose post() raises (dead tunnel)."""

    created: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        type(self).created.append(kwargs)

    async def post(self, *args, **kwargs):
        raise RuntimeError("SOCKS5 tunnel dead")

    async def close(self):
        pass


class _FakeStreamResp:
    status_code = 200
    headers: dict = {}

    async def aclose(self):
        pass


@pytest.mark.asyncio
async def test_stream_tunnel_failure_raises_free_tunnel_failure(free_vpn_env, free_cfg, monkeypatch):
    """station-first stream: a tunnel exception with direct_fallback=False
    RE-RAISES _FreeTunnelFailure (carrying the dead station) instead of
    falling through to the direct httpx path — the caller's loop then
    retries a FRESH station. The ContextVar still holds the dead station
    so the next attempt excludes it. A non-connect exception must NOT
    signal the pool (the signal gate is connect-error-only)."""
    pytest.importorskip("curl_cffi")
    _FakeCurlSessionRaise.created.clear()
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    pool = _PoolStream429([a])
    pool.active_station = a
    pool.proxy_url = a.socks5_url
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    monkeypatch.setattr("curl_cffi.requests.AsyncSession", _FakeCurlSessionRaise)

    body = {"model": FREE_MODEL, "messages": [{"role": "user", "content": "hello"}]}
    with pytest.raises(oc._FreeTunnelFailure) as excinfo:
        async with oc._open_free_stream(
            oc.API_BASE_FREE, body, dict(PAID_HEADERS), use_free=True, direct_fallback=False
        ):
            raise AssertionError("the CM must not yield on a dead tunnel in station-first mode")
    assert excinfo.value.station is a, "the re-raised failure must carry the DEAD station (next attempt excludes it)"
    assert "tunnel dead" in str(excinfo.value.cause)
    # Tunnel branch really ran with the station's tunnel
    assert len(_FakeCurlSessionRaise.created) == 1
    assert _FakeCurlSessionRaise.created[0]["proxy"] == "socks5h://127.0.0.1:1080"
    # No direct httpx fallback, no pool signal for a non-connect error
    assert pool.rotated == [], "RuntimeError is not a connect error → no signal"
    # The dead station is preserved for the next attempt's exclusion
    attempt = oc._current_free_attempt.get() or {}
    assert attempt.get("station") is a


# ── (d') stream CM: direct_fallback=True → direct curl_cffi fallback ───────
@pytest.mark.asyncio
async def test_stream_direct_mode_legacy_direct_fallback(free_vpn_env, free_cfg, monkeypatch):
    """direct mode (legacy stream): a tunnel exception falls through to the
    direct curl_cffi fallback — NO _FreeTunnelFailure. Invariant A.0 holds on
    the direct request, and the failed station is preserved in the
    ContextVar (a later disconnect retry can still switch away from it)."""
    monkeypatch.setitem(oc.IP_ROTATION, "enforce_vpn_only", False)
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    pool = _PoolStream429([a])
    pool.active_station = a
    pool.proxy_url = a.socks5_url
    monkeypatch.setattr(oc, "_free_ip_pool", pool)

    class _RaisingSess:
        async def post(self, *args, **kwargs):
            raise RuntimeError("SOCKS5 tunnel dead")

    class _OkSess:
        def __init__(self):
            self.calls = []

        async def post(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return _FakeStreamResp()

    class _FakePool:
        async def checkin(self, slot):
            pass

    class _Slot:
        def __init__(self, sess):
            self.sess = sess

    ok_sess = _OkSess()

    async def _fake_get(proxy_url=None, *args, **kwargs):
        return _FakePool(), _Slot(_RaisingSess() if proxy_url else ok_sess)

    monkeypatch.setattr(oc, "_get_pooled_curl_session", _fake_get)
    async def _fake_ip():
        return "1.2.3.4"

    monkeypatch.setattr(oc, "_free_direct_egress_ip", _fake_ip)

    body = {"model": FREE_MODEL, "messages": [{"role": "user", "content": "hello"}]}
    async with oc._open_free_stream(
        oc.API_BASE_FREE, body, dict(PAID_HEADERS), use_free=True, direct_fallback=True
    ) as resp:
        assert resp.status_code == 200

    assert len(ok_sess.calls) == 1, "legacy direct curl_cffi fallback ran"
    _args, kwargs = ok_sess.calls[0]
    assert_no_paid_artifacts("stream direct fallback", kwargs["headers"])
    attempt = oc._current_free_attempt.get() or {}
    assert attempt.get("station") is a, "failed station preserved for exclusion"


# ── (e) exclusion cumulée (real FreeIPPool._best_station_excluding_many) ──
def _pool_with(stations):
    pool = FreeIPPool.__new__(FreeIPPool)  # skip __init__ (docker-coupled)
    pool._stations = stations
    pool._per = {}
    pool._rotation_stagger = 10
    pool._active_station = None
    pool._worker_tasks = []  # [Lot G] _launch_rotation → _ensure_workers (hermetic)
    pool._pending = set()
    pool._rotation_tasks = {}
    return pool


def test_excluding_many_never_restrikes():
    """Cumulative exclusion: each retry lands on a station NOT yet tried;
    never re-strikes the same IP (the same bucket)."""
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    c = _Station(3, "3.3.3.3", "socks5://127.0.0.1:1082")
    pool = _pool_with([a, b, c])

    assert pool._best_station_excluding_many(set()) == a
    assert pool._best_station_excluding_many({a}) == b
    assert pool._best_station_excluding_many({a, b}) == c
    assert pool._best_station_excluding_many({a, b, c}) is None


def test_excluding_many_skips_bad_station_even_when_excluded_empty():
    """The excluded set is cumulative, but _station_usable still applies:
    a station marked bad / tunnel down is never picked."""
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    b.status = "disconnected"  # tunnel down
    pool = _pool_with([a, b])
    assert pool._best_station_excluding_many(set()) is a
    assert pool._best_station_excluding_many({a}) is None, "no usable station left → None (caller goes direct/paid)"


# ── [PLAN-corrections-429 §5 Lot G] hedge / strict / failover-cascade ─────
# G5 : 429 sur une seule station → cette station traitée immédiatement,
# les autres continuent de servir (cooldown + rotation périmétrés).
@pytest.mark.asyncio
async def test_independent_station_rotation(free_vpn_env, free_cfg, monkeypatch):
    """G5 : 429 sur la station B (attempt ContextVar = B) → cooldown posé
    sur la clé (modèle, IP_B) UNIQUEMENT, rotation déclenchée pour B
    UNIQUEMENT ; la station A garde une clé FRAÎCHE et n'est pas rotatée."""
    oc.IP_ROTATION["on_429_action"] = "both"
    oc.IP_ROTATION["strict_free"] = False
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    c = _Station(3, "3.3.3.3", "socks5://127.0.0.1:1082")
    pool = _PoolStream429([a, b, c])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    # la tentative courante a servi via B (comme après _hedged_fetch qui a
    # positionné le ContextVar sur la station 429, gagnante exclue)
    oc._current_free_attempt.set({"station": b, "proxy_url": b.socks5_url})

    refuse = oc._on_free_429_stream(FREE_MODEL, "30")
    assert refuse is False
    assert oc._free_cooldown_active(FREE_MODEL, b), "station 429 → cooldown"
    assert not oc._free_cooldown_active(FREE_MODEL, a), "station 1 continue de servir"
    assert not oc._free_cooldown_active(FREE_MODEL, c), "station 3 continue de servir"
    assert pool.rotated == [b], "rotation périmétrée à la station 429"


@pytest.mark.asyncio
async def test_hedge_loser_429_badmarked(free_vpn_env, free_cfg, monkeypatch):
    """G5 losing-429 : hedge 2 stations, la perdante complète avec un 429
    avant que la gagnante ne réponde 200 → la perdante est bad-markée
    (cooldown + rotation) alors que la gagnante continue de servir."""
    oc.IP_ROTATION["on_429_action"] = "both"
    oc.IP_ROTATION["strict_free"] = False
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    # hedge_max=1 → primaire + 1 hedge ; stagger 0 → les deux partent
    pool._free_parallel_enabled = True
    pool._free_parallel_mode = "hedge"
    pool._free_parallel_hedge_max = 1
    pool._free_parallel_hedge_delay_ms = 0

    # ["slow200", "fast429"] : le _one(primaire=a) lit slow200 en premier.
    # Stagger=0 → le hedge (b) part aussitôt ; la 429 perdante COMPLÈTE
    # pendant que la gagnante attend encore son sleep 50 ms → le §14.1.5
    # la retient en filet pendant que la course continue vers le 200 (G5).
    order = iter(["slow200", "fast429"])

    async def _fake_curl(body, headers, proxy_url=None, station=None, endpoint=None, **kwargs):
        if next(order) == "fast429":
            # la perdante répond 429 AVANT la gagnante (pas de sleep) —
            # le filet §14.1.5 la retient sans clore la course
            return _FakeResp(
                429, {"retry-after": "30"}, text='{"error": {"message": "Rate limit exceeded for free tier"}}'
            )
        await asyncio.sleep(0.05)  # la gagnante répond APRES la 429 perdante
        return _FakeResp(
            200,
            {"content-type": "application/json"},
            usage={"prompt_tokens": 1, "completion_tokens": 1},
        )

    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", _fake_curl)

    resp, winner = await oc._hedged_fetch(
        [a, b],
        # production swaps paid→free model BEFORE the hedge (free_body) —
        # _hedged_fetch derives the 429-cooldown model key from body["model"]
        {**_free_body(), "model": FREE_MODEL},
        dict(PAID_HEADERS),
        "openai",
    )
    assert resp.status_code == 200
    loser = b if winner is a else a
    assert oc._free_cooldown_active(FREE_MODEL, loser), "perdante 429 → cooldown (clé périmétrée)"
    assert not oc._free_cooldown_active(FREE_MODEL, winner), "gagnante 200 → pas de cooldown"
    assert pool.rotated == [loser], "rotation périmétrée à la perdante 429"
    assert pool.hedge_winners == [winner], "compta winner-only préservée"


@pytest.mark.asyncio
async def test_hedge_all_429_marks_all_stations(free_vpn_env, free_cfg, monkeypatch):
    """G1 : hedge N stations, TOUTES répondent 429 → le filet §14.1.5
    retient la première 429, et le site de câblage bad-marke les N
    stations (cooldown + rotation chacune)."""
    oc.IP_ROTATION["on_429_action"] = "both"
    oc.IP_ROTATION["strict_free"] = False
    oc.IP_ROTATION["max_free_attempts"] = 2
    a = _Station(1, "1.1.1.1", "socks5://127.0.0.1:1080")
    b = _Station(2, "2.2.2.2", "socks5://127.0.0.1:1081")
    pool = _PoolStream429([a, b])
    monkeypatch.setattr(oc, "_free_ip_pool", pool)

    cands = [a, b]

    async def _fake_hedge(cands_arg, body, headers, endpoint, forced_pool=None):
        assert cands_arg == cands
        return _FakeResp(
            429, {"retry-after": "45"}, text='{"error": {"message": "Rate limit exceeded for free tier"}}'
        ), a

    monkeypatch.setattr(oc, "_hedged_fetch", _fake_hedge)
    monkeypatch.setattr(oc, "_free_parallel_should_hedge", lambda *a_, **k: True)
    monkeypatch.setattr(oc, "_do_request_with_retry", None)  # garde : jamais de jambe directe ici

    result = await oc._try_free_model_first(_free_body(), dict(PAID_HEADERS), "openai", PAID_MODEL)
    assert result is None, "filet 429 → pas de succès → repli paid (None)"
    assert oc._free_cooldown_active(FREE_MODEL, a), "station A bad-markée"
    assert oc._free_cooldown_active(FREE_MODEL, b), "station B bad-markée"
    assert sorted(pool.rotated, key=lambda s: s._station) == [a, b], (
        "les N stations hedged sont rotatées, pas seulement la gagnante-filet"
    )


@pytest.mark.asyncio
async def test_paid_hedge_blocked_in_strict_free(free_cfg):
    """G2 : strict_free + paid_hedge_after_ms>0 → on_request refuse la jambe
    paid early (None, None) au lieu d'attendre la rotation."""
    real_pool = FreeIPPool.__new__(FreeIPPool)
    real_pool._connect_retry_interval = 300.0
    real_pool._bad_ttl = 60.0
    real_pool.update_config({"strict_free": True, "paid_hedge_after_ms": 500})

    class _Mgr:
        enabled = True
        proxy_mode = "vpn"

    real_pool._vpn = _Mgr()
    assert real_pool._strict_free is True
    assert real_pool._paid_hedge_after_ms == 500.0

    # on_request est async et docker-couplé : on n'appelle QUE le garde G2
    # via une station au seuil sans alternative — ici on vérifie le miroir
    # config + le court-circuit statique (lignes 965-966 : strict → None, None
    # avant le wait paid_hedge_after_ms).
    import inspect

    src = inspect.getsource(FreeIPPool.on_request)
    assert 'getattr(self, "_strict_free", False)' in src
    assert "return None, None" in src


def test_failover_cascade_detection(free_cfg):
    """G4 : routing=failover, ≥3 429 consécutifs de la sticky station sur
    des IPs DIFFÉRENTES → callback épuisement-compte → cooldown sentinelle
    couvrant TOUTES les stations ; même IP répétée n'incrémente pas."""
    real_pool = FreeIPPool.__new__(FreeIPPool)
    real_pool._connect_retry_interval = 300.0
    real_pool._bad_ttl = 60.0
    real_pool._free_parallel_enabled = True
    real_pool._free_parallel_routing = "failover"  # non-RR → bras G4
    real_pool._free_parallel_mode = "load-balance"
    real_pool._on_429_action = "both"
    real_pool._vpn = type("V", (), {"enabled": True, "proxy_mode": "vpn"})()
    fired = []
    real_pool._failover_exhausted_cb = lambda station: fired.append(station)
    real_pool._station_ids = {1}
    real_pool._pending = set()
    real_pool._rotation_tasks = {}
    real_pool._worker_tasks = []  # [Lot G] _launch_rotation → _ensure_workers (hermetic)
    real_pool._rotation_queue = asyncio.Queue()
    # [Lot G] la rotation docker est hors sujet ici (compteur cascade) :
    # stub pour rester hermétique (pas de loop/workers dans ce test sync)
    real_pool._launch_rotation = lambda *a_, **k: None
    real_pool._per = {}

    class _FailoverStation:
        _station = 1
        status = "connected"
        current_ip = "9.9.9.9"
        socks5_url = "socks5://127.0.0.1:1080"
        _quota_per_ip = 100
        current_identity = {"impersonate": "chrome131", "user_agent": None, "extra_headers": {}}

        def note_free_request(self):
            pass

    st = _FailoverStation()
    real_pool._stations = [st]

    real_pool.on_quota_exhausted(st)  # IP #1 → consec=1
    real_pool.on_quota_exhausted(st)  # même IP → inchangé
    assert fired == []
    per = real_pool._per_station(st)
    assert per["consec_429"] == 1, "même IP répétée = même bucket, pas d'incrément"
    st.current_ip = "8.8.8.8"
    real_pool.on_quota_exhausted(st)  # IP #2 → consec=2
    assert fired == []
    st.current_ip = "7.7.7.7"
    real_pool.on_quota_exhausted(st)  # IP #3 distincte → cascade
    assert fired == [st], "3 429 sur IPs distinctes → épuisement compte"
    assert real_pool._per_station(st)["consec_429"] == 0, "compteur reset après cascade"


# ── (f) hot-reload: mutation EN PLACE d'IP_ROTATION = POST /api/vpn-config ─
def test_hot_reload_in_place_mutation(free_cfg):
    """The GUI POST mutates IP_ROTATION in place (dashboard/api.py
    _persist_vpn_config) — the next request reads the NEW strategy with no
    restart. Clamps, enum validation, degraded values all covered."""
    oc.IP_ROTATION["auto_max_free_attempts"] = False
    # 1 → legacy: no extra free strikes, active() False in direct mode
    oc.IP_ROTATION["max_free_attempts"] = 1
    oc.IP_ROTATION["free_exception_fallback"] = "direct"
    assert oc._free_max_attempts() == 1
    assert oc._free_exception_fallback_mode() == "direct"
    assert oc._free_attempts_active() is False
    assert max(0, oc._free_max_attempts() - 1) == 0, "bound unchanged (legacy)"

    # 3 + station-first → full budget
    oc.IP_ROTATION["max_free_attempts"] = 3
    oc.IP_ROTATION["free_exception_fallback"] = "station-first"
    assert oc._free_max_attempts() == 3
    assert oc._free_attempts_active() is True
    assert max(0, oc._free_max_attempts() - 1) == 2, "2 extra free strikes"

    # Clamps: GUI validates, but the code must never trust the mirror (P1 melodic-pearl 5)
    oc.IP_ROTATION["max_free_attempts"] = 99
    assert oc._free_max_attempts() == 5
    oc.IP_ROTATION["max_free_attempts"] = 0
    assert oc._free_max_attempts() == 2, "0 is treated as unset → default 2"
    oc.IP_ROTATION["max_free_attempts"] = "abc"
    assert oc._free_max_attempts() == 2, "degraded value → default 2"

    # Enum validation
    oc.IP_ROTATION["free_exception_fallback"] = "banana"
    assert oc._free_exception_fallback_mode() == "station-first"
    oc.IP_ROTATION["free_exception_fallback"] = None
    assert oc._free_exception_fallback_mode() == "station-first"

    # Keys missing → defaults (fresh install / removed from config)
    oc.IP_ROTATION.pop("max_free_attempts", None)
    oc.IP_ROTATION.pop("free_exception_fallback", None)
    assert oc._free_max_attempts() == 2
    assert oc._free_exception_fallback_mode() == "station-first"
