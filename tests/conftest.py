import os
import tempfile

import pytest

pytest_plugins = ["pytest_asyncio"]

# Tests must never publish repair requests into the live registry: the
# supervisor reads that table and would rebind a production station for a
# duck-typed test double.  RepairQueue reads this override at construction.
_REPAIR_TEST_DB = os.path.join(
    tempfile.gettempdir(), f"opencode-repair-queue-{os.getpid()}.db"
)
if not os.environ.get("OPENCODE_REPAIR_QUEUE_DB"):
    try:
        os.unlink(_REPAIR_TEST_DB)
    except OSError:
        pass
    os.environ["OPENCODE_REPAIR_QUEUE_DB"] = _REPAIR_TEST_DB

_MKDIR_0700_BROKEN = None  # cache de sonde (None = pas encore sondé)


def _fix_mkdir_0700_enumeration() -> bool:
    """[FIX env] ``os.mkdir(path, mode=0o700)`` → dossier NON énumérable.

    ``_pytest/tmpdir.py`` crée ses dossiers via ``mkdir(mode=0o700)`` (lignes
    133/152/162/166) puis ``cleanup_dead_symlinks()`` fait ``root.iterdir()``.
    Sur certaines couches de fichiers (bac à sable Windows), le mode 0o700 est
    traduit en refus d'accès : le dossier existe, ``st_mode`` vaut bien 0o40777
    et ses attributs Windows sont identiques à ceux d'un ``mkdir(p)`` normal,
    mais toute énumération lève ``PermissionError`` — et ``chmod`` échoue aussi.

    Résultat : 13 ``ERROR at setup`` sur le premier test réclamant ``tmp_path``
    (``tests/test_official_client_parity.py``), sans rapport avec le code testé.

    Correctif : neutraliser le mode sur les SEULS appels ``os.mkdir`` dont le
    mode vaut exactement 0o700, et uniquement si la sonde prouve que
    l'environnement est touché. Read-only ailleurs, no-op sur une machine saine.

    Sonde unique (résultat mis en cache module-level). Elle crée un dossier
    0o700 puis tente de l'énumérer. Si le bug est présent, ce dossier est
    indestructible (``rmdir``/``chmod`` refusés) : il reste alors un dossier vide
    dans le temp du bac à sable. C'est le prix de la détection — préférable à un
    patch inconditionnel qui modifierait le comportement d'une machine saine.
    """
    global _MKDIR_0700_BROKEN
    if _MKDIR_0700_BROKEN is not None:
        return _MKDIR_0700_BROKEN
    try:
        _probe = os.path.join(tempfile.gettempdir(), f"_p_{os.getpid()}")
        os.mkdir(_probe, 0o700)
    except OSError:
        _MKDIR_0700_BROKEN = False
        return False
    try:
        os.listdir(_probe)
        _MKDIR_0700_BROKEN = False  # environnement sain : ne rien patcher
    except PermissionError:
        _MKDIR_0700_BROKEN = True  # confirmé : le mode 0o700 casse l'énumération
    except OSError:
        _MKDIR_0700_BROKEN = False
    finally:
        try:
            os.rmdir(_probe)
        except OSError:
            pass
    return _MKDIR_0700_BROKEN


if _fix_mkdir_0700_enumeration():
    _real_mkdir = os.mkdir

    def _mkdir_enum_safe(path, mode=0o777, *args, **kwargs):
        """``os.mkdir`` sans le mode 0o700 (cf. ``_fix_mkdir_0700_enumeration``)."""
        if mode == 0o700:
            mode = 0o777
        return _real_mkdir(path, mode, *args, **kwargs)

    os.mkdir = _mkdir_enum_safe

    # Un dossier ``pytest-of-<user>`` empoisonné par un run PRÉCÉDENT (créé en
    # 0o700 avant ce correctif) reste indestructible : ``rmdir`` et ``chmod`` y
    # sont refusés. Il faut donc aussi changer de racine, sinon pytest échoue
    # toujours sur son `iterdir()`. Surchargeable via PYTEST_DEBUG_TEMPROOT.
    if not os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        try:
            _user = __import__("getpass").getuser()
        except Exception:
            _user = ""
        _stale = os.path.join(tempfile.gettempdir(), f"pytest-of-{_user or 'unknown'}")
        if os.path.isdir(_stale):
            try:
                os.listdir(_stale)  # accessible : rien à faire
            except OSError:
                _fresh = os.path.join(tempfile.gettempdir(), "pytest-dshroot")
                try:
                    os.makedirs(_fresh, exist_ok=True)
                    os.environ["PYTEST_DEBUG_TEMPROOT"] = _fresh
                except OSError:
                    pass


@pytest.fixture(autouse=True)
def _cap_retry_wait(monkeypatch):
    """Borne la fenêtre de retry à 0,5 s pendant les tests.

    `retry_until_success.max_wait_s: 180` est une valeur de production : un
    test d'intégration qui traverse l'app réelle attendrait 3 minutes par
    requête. Le middleware garde son comportement (retries, statut final
    honnête) ; seule l'attente est raccourcie.
    """
    try:
        from streaming.retry_until_success import RetryPolicy, RetryUntilSuccessMiddleware
    except Exception:
        return

    original = RetryUntilSuccessMiddleware._policy

    def _capped(self):
        policy = original(self)
        if isinstance(policy, RetryPolicy) and policy.max_wait_s > 0.5:
            policy.max_wait_s = 0.5
        return policy

    monkeypatch.setattr(RetryUntilSuccessMiddleware, "_policy", _capped)


@pytest.fixture(autouse=True)
def _reset_free_runtime_globals():
    """[P0.6] Aucun état free ne fuit d'un test à l'autre.

    Les globals ``_vpn_manager``, ``_free_ip_pool`` et le ContextVar
    ``_current_free_attempt`` sont modifiés par de nombreux tests ; sans reset,
    le résultat dépend de l'ordre (incidents UA vaultée / préflight direct).
    On ne touche qu'aux modules déjà importés : les tests de lazy import
    restent valides.
    """

    import sys

    module = sys.modules.get("opencode")

    def _reset() -> None:
        if module is None:
            return
        for name, value in (
            ("_vpn_manager", None),
            ("_free_ip_pool", None),
        ):
            try:
                setattr(module, name, value)
            except Exception:
                pass
        try:
            module._current_free_attempt.set({})
        except Exception:
            pass

    _reset()
    yield
    _reset()
    try:
        import free.identities as _identities

        _identities._VAULT = None
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_module_logger_propagation():
    """[P0 2026-11-10] ``attach_panel_logger`` met ``propagate=False``.

    ``caplog`` capture via le logger root : sans reset, un test qui a démarré
    l'app (ou attaché le panneau) coupe les logs ``vpn_manager`` pour tous les
    tests caplog suivants (« failed to save state », « warm-up », etc.).
    """
    import logging

    names = ("vpn_manager", "free_ip_pool", "vpn")
    before = {name: logging.getLogger(name).propagate for name in names}
    yield
    for name, value in before.items():
        logging.getLogger(name).propagate = value


@pytest.fixture(autouse=True)
def _reset_disable_mapping():
    """Ensure DISABLE_MAPPING is False during tests unless explicitly set."""
    os.environ.pop("DISABLE_MAPPING", None)
    import config.settings as s

    s.DISABLE_MAPPING = False
    yield


@pytest.fixture(autouse=True)
def _reset_curl_pool():
    """[A1] Hermetic curl session pool between tests.

    Le pool de sessions curl_cffi est un état module-level persistant :
    sans reset, une session factice (mock) posée par un test fuite dans le
    test suivant (ex. _FakeSession 429 de test_pool_connection_failure
    resservie par test_invariant_a0 Path C). L'ancien schéma 1-session avait
    la même failence latente ; on la ferme hermétiquement ici.
    """
    yield
    try:
        pool = getattr(__import__("opencode"), "_curl_pool", None)
        if pool:
            # Les sessions réelles ne doivent PAS être fermées ici si elles
            # partagent le loop du proxy ; en tests chaque loop meurt avec le
            # test — on vide seulement le registre (les fakes n'ont pas de
            # socket ; les vraies sont GC-ées).
            pool.clear()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_key_pauser_file(tmp_path, monkeypatch):
    """Le fichier de pauses des clés appartient au proxy **live**.

    Sans isolation, un test qui pause une clé écrit dans
    ``logs/paused_keys.yaml`` : le prochain démarrage du proxy recharge une
    pause de test (incident mesuré le 2026-10-29 : `/health` affichait
    ``key paused: … (test)`` et les vraies pauses 401 avaient disparu).
    On ne patche que si ``opencode`` est déjà importé, pour ne pas casser les
    tests qui vérifient justement la paresse de l'import.
    """
    import sys

    module = sys.modules.get("opencode")
    if module is not None:
        try:
            monkeypatch.setattr(
                module._KeyPauser,
                "_PAUSED_FILE",
                str(tmp_path / "paused_keys.yaml"),
            )
        except Exception:
            pass
    yield


@pytest.fixture(autouse=True)
def _freeze_config_hot_reload():
    """[audit 2026-10-30] A leftover config.yaml mtime made a later test
    trigger maybe_reload_custom_routes() mid-test; the reload replaced
    IP_ROTATION and reset strict_free=True, causing order-dependent
    failures (test_hedge_all_429_marks_all_stations). Pin the mtimes at
    setup; hot-reload tests explicitly re-arm them.
    """
    try:
        import time as _time

        import config.settings as _cs

        _cs._config_yaml_mtime = _cs._get_mtime(_cs.CONFIG_PATH)
        _cs._custom_routes_mtime = _cs._get_mtime(_cs.CUSTOM_ROUTES_PATH)
        _cs._custom_routes_last_check = _time.time()
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _isolate_pool_state_file(tmp_path, monkeypatch):
    """[audit 2026-10-30] ``logs/free_pool.json`` appartient au proxy live.

    Les tests qui appellent ``save_pool_state()`` (bad-mark, quota, rotation)
    ?crivaient des sids/IP de test dans l'?tat du pool r?el. On redirige le
    chemin vers tmp_path pour toute la dur?e de la suite.
    """
    try:
        import free.pool as _fp

        monkeypatch.setattr(
            _fp.FreeIPPool,
            "_pool_state_file",
            lambda self: str(tmp_path / "free_pool.json"),
        )
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _reset_global_429():
    """[FIX EOF nu] Coupe-circuit 429 global remis à neuf entre tests.

    ``_g429`` est un état module-level persistant (seuil 10 / fenêtre 30 s /
    backoff 15 s). ``test_free_multi_attempt.py`` appelle ``_on_free_429_stream``
    plus de dix fois directement : le coupe-circuit s'OUVRE alors pour 15 s et
    ``Global429BackoffMiddleware`` répond 503 à TOUTES les requêtes des tests
    suivants — d'où 30 échecs ``assert 503 == 200`` dans la suite complète.

    Preuve de l'ordre d'exécution :

    * ``pytest tests/test_free_multi_attempt.py tests/test_responses_stream_e2e.py``
      → échecs dans ``test_responses_stream_e2e`` ;
    * ordre inverse → 35/35 verts.

    Sans ce reset, le résultat de la suite dépend de l'ordre des fichiers.
    """
    import opencode as oc

    def _neuf() -> None:
        try:
            oc._g429._hits.clear()
            oc._g429._open_until = 0.0
        except Exception:
            pass

    _neuf()
    yield
    _neuf()


@pytest.fixture(autouse=True)
def _reset_web_caches():
    """[P2-12] Caches web hermétiques entre tests.

    ``_FETCH_CACHE`` (singleflight fetch) et ``_DDG_CACHE`` sont des états
    module-level persistants : sans reset, un succès caché par un test
    masque le comportement du test suivant sur la même URL (ex. succès
    text/html en cache → ``test_fetch_rejected_content_type`` ne voit plus
    son octet-stream). Même pattern que ``_reset_curl_pool``.
    """
    import opencode as oc

    def _neuf() -> None:
        for name in ("_FETCH_CACHE", "_FETCH_LOCKS", "_DDG_CACHE", "_DDG_LOCKS"):
            try:
                getattr(oc, name, {}).clear()
            except Exception:
                pass

    _neuf()
    yield
    _neuf()


@pytest.fixture(autouse=True)
def _isolate_ip_identity_vault(tmp_path, monkeypatch):
    """Vault d'identites par IP hermetique entre tests.

    Sans ca, les tests qui exercent la jambe free avec de fausses IPs
    ecriraient dans le vrai `logs/identities/` (etat runtime persistant).
    """
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(tmp_path / "identities"))
    import free.identities as _fi

    _fi._VAULT = None
    yield
    _fi._VAULT = None


@pytest.fixture(autouse=True)
def _reset_free_model_rr():
    """[FIX ordre 2026-10-25] Round-robin des modèles free remis à zéro.

    ``_free_model_rr`` est un compteur module-level : sans reset, le modèle
    choisi par ``_resolve_free_model`` dépend du nombre de tests exécutés
    avant. Les tests e2e qui assertent « la requête part sur tel modèle free »
    échouaient donc selon l'ordre des fichiers — constaté en ajoutant
    ``tests/test_free_official_payload.py`` (même famille de failence que
    ``_reset_global_429`` ci-dessus).
    """
    import opencode as oc

    def _neuf() -> None:
        try:
            oc._free_model_rr.clear()
        except Exception:
            pass

    # Le spread est un état de config global : en test, il rend le modèle
    # choisi dépendant du nombre d'appels précédents. On le désactive par
    # défaut ; les tests qui l'exercent le réactivent explicitement
    # (test_audit_routabilite_pc le fait via monkeypatch).
    _avant = oc.IP_ROTATION.get("free_model_spread")
    try:
        oc.IP_ROTATION["free_model_spread"] = False
    except Exception:
        pass

    _neuf()
    yield
    try:
        if _avant is None:
            oc.IP_ROTATION.pop("free_model_spread", None)
        else:
            oc.IP_ROTATION["free_model_spread"] = _avant
    except Exception:
        pass
    _neuf()


@pytest.fixture(autouse=True)
def _reset_station_quality_registry():
    """[roadmap] Registre qualité = singleton : isolation entre tests."""
    try:
        from free.quality import reset_quality_registry

        reset_quality_registry()
    except Exception:
        pass
    yield
    try:
        from free.quality import reset_quality_registry

        reset_quality_registry()
    except Exception:
        pass


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "client_reserve: test qui exerce la réserve client "
        "(opt-out de l'isolation `_reserve_allows`)",
    )


@pytest.fixture(autouse=True)
def _isolate_ip_state_store(tmp_path, monkeypatch):
    """[P0/025] Le registre d'états IP (``logs/registry.db``) est celui du
    proxy LIVE : sans isolation, ``_free_gate_probe_allowed`` lit l'état réel
    de l'IP factice du test (ex. ``1.2.3.4`` déjà ``spent`` en prod locale) et
    le résultat dépend de la machine. On pointe le singleton ``ip_state``
    vers un registre temporaire vide pour toute la durée du test, puis on
    remet le singleton à zéro (le prochain accès rechargera le vrai chemin).
    """
    try:
        import free.ip_state as _ip_state

        # Fichier HORS tmp_path du test : plusieurs tests assertent
        # `not list(tmp_path.iterdir())` ; un registry.db créé ici ferait
        # échouer ces assertions « le job n'a rien écrit ».
        _iso_dir = tmp_path.parent / (tmp_path.name + "-ipstate")
        _iso_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(
            _ip_state,
            "_STORE",
            _ip_state.IPStateStore(_iso_dir / "registry.db"),
        )
    except Exception:
        pass
    yield
    try:
        import free.ip_state as _ip_state

        _ip_state.reset_store_for_tests()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _hermetic_client_reserve(monkeypatch, request):
    """[2026-11-17 / 024 T318] Les tests unitaires ne doivent pas dépendre de la
    réserve client RÉELLE de la machine (``registry.db``).

    Une réserve non vide filtre toutes les IP factices : ``_station_usable``
    renvoie ``False`` pour elles et les tests de sélection/rotation échouent
    (~50 constatés). Les tests qui exercent réellement la réserve portent le
    marqueur ``client_reserve`` et ne sont pas neutralisés.
    """
    if request.node.get_closest_marker("client_reserve"):
        return
    import free.pool as _pool

    monkeypatch.setattr(_pool, "_reserve_allows", lambda ip: True)
