"""Probe a station with the official OpenCode CLI instead of a replayed capture.

The synthetic probe replays the 2.4.1 desktop wire. The user's rule is that a
request which is not exactly the official client's can burn an egress IP for
24 h, so the only safe prober is the official client itself: its wire cannot
drift from upstream's expectations. This adapter runs
``_research/oc-1.19.3/bin/opencode.exe`` through the station's HTTP proxy and
maps the outcome to a :class:`ProbeResult`.

One CLI run = one request. No synthetic body is sent, ever.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from core.process import create_subprocess_hidden

from ..domain import ProbeResult

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def seconds_to_utc_midnight() -> float:
    """Daily free quota resets at 00:00 UTC; the CLI prints no Retry-After."""

    now = datetime.now(UTC)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60.0, (nxt - now).total_seconds())


def classify_cli_output_line(line: str) -> str:
    """``limit``, ``ok`` or empty, from one line of official CLI output."""

    clean = _ANSI.sub("", str(line or ""))
    low = clean.lower()
    if "free usage limit" in low or "usage limit reached" in low:
        return "limit"
    return "ok" if clean.strip() == "OK" else ""

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CLI = (
    ROOT
    / "_research"
    / "oc-1.19.3"
    / "bin"
    / "opencode.exe"  # platform-audit: allow binaire officiel du dépôt (adapter)
)
DEFAULT_HOME = ROOT / "logs" / "oc-cli-home"


class UnavailableProbe:
    """No probe at all: better no verdict than a synthetic request on a fresh IP."""

    fingerprint = "unavailable"

    async def probe(self, station: int, model: str) -> ProbeResult:
        return ProbeResult(
            status=0,
            tested_at=time.time(),
            error="probe-engine-unavailable",
        )


class CliStationProbe:
    """``probe(station, model)`` backed by the real official CLI."""

    fingerprint = "cli-1.19.3"

    def __init__(
        self,
        *,
        cli: str | Path | None = None,
        home: str | Path | None = None,
        timeout_s: float = 150.0,
        prompt: str = "Reply with exactly: OK",
    ) -> None:
        self._cli = Path(cli) if cli else DEFAULT_CLI
        self._home = Path(home) if home else DEFAULT_HOME
        self._timeout_s = max(20.0, float(timeout_s or 150.0))
        self._prompt = prompt

    @property
    def available(self) -> bool:
        return self._cli.is_file() and (self._home / ".local" / "share" / "opencode").is_dir()

    def _station_home(self, station: int) -> Path:
        """Home CLI isolé par station.

        [6/6] Les 4-6 chaînes tournent en parallèle sur UN home partagé :
        le verrou SQLite de ``opencode.db`` (WAL) ne supporte pas l'accès
        concurrent, chaque sonde mourait en ``unable to open database
        file`` → ``status=0`` → jamais de 200 → chaînes qui balayent le
        catalogue à vide. Chaque station prépare sa propre copie du home
        de référence (auth comprise), une fois, puis réutilise sa base.
        """
        station = int(station)
        target = self._home.parent / f"{self._home.name}-station{station}"
        marker = target / ".local" / "share" / "opencode"
        if marker.is_dir():
            return target
        try:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            # [6/6] Copie ciblée, PAS copytree du home entier : la base
            # partagée (opencode.db + WAL verrouillé) est précisément ce
            # qui tuait les sondes parallèles. On ne copie que ce qui
            # authentifie (auth.json) et configure (opencode.jsonc) ;
            # le CLI crée une base neuve et privée dans le home isolé.
            share_src = self._home / ".local" / "share" / "opencode"
            share_dst = target / ".local" / "share" / "opencode"
            share_dst.mkdir(parents=True, exist_ok=True)
            auth_src = share_src / "auth.json"
            if auth_src.is_file():
                shutil.copy2(auth_src, share_dst / "auth.json")
            cfg_src = self._home / ".config" / "opencode"
            if cfg_src.is_dir():
                cfg_dst = target / ".config" / "opencode"
                cfg_dst.mkdir(parents=True, exist_ok=True)
                for _name in ("opencode.jsonc", "opencode.json"):
                    _src = cfg_src / _name
                    if _src.is_file():
                        shutil.copy2(_src, cfg_dst / _name)
        except Exception:  # noqa: BLE001 - repli : home partagé historique
            return self._home
        return target

    def _env(self, station: int) -> dict[str, str]:
        env = dict(os.environ)
        _home = self._station_home(station)
        env["HOME"] = str(_home)
        env["USERPROFILE"] = str(_home)
        proxy = f"http://127.0.0.1:{8887 + int(station)}"
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy
        env.pop("NO_PROXY", None)
        env.pop("no_proxy", None)
        env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
        return env

    @staticmethod
    def _model_id(model: str) -> str:
        text = str(model or "").strip()
        if not text:
            return ""
        return text if "/" in text else f"opencode/{text}"

    async def probe(self, station: int, model: str) -> ProbeResult:
        tested_at = time.time()
        model_id = self._model_id(model)
        if not model_id:
            return ProbeResult(status=0, tested_at=tested_at, error="empty-model")
        if not self.available:
            return ProbeResult(status=0, tested_at=tested_at, error="cli-unavailable")
        started = time.monotonic()
        try:
            proc = await create_subprocess_hidden(
                str(self._cli),
                "run",
                "--model",
                model_id,
                self._prompt,
                "--print-logs",
                "--log-level",
                "ERROR",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self._env(station),
                cwd=str(self._station_home(station)),
            )
        except Exception as exc:  # noqa: BLE001 - the probe must not crash a chain
            return ProbeResult(
                status=0,
                tested_at=tested_at,
                latency_ms=(time.monotonic() - started) * 1000.0,
                error=f"{type(exc).__name__}: {exc}"[:200],
            )

        if proc.stdout is None:
            return ProbeResult(status=0, tested_at=tested_at, error="cli-no-stdout")

        # The CLI keeps the session open after a refusal, so read its output
        # as it comes: a limit is visible in ~2 s, a content answer in a few
        # seconds. Kill it as soon as the verdict is known.
        deadline = time.monotonic() + self._timeout_s
        chunks: list[str] = []
        verdict = ""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            except TimeoutError:
                break
            if not raw:
                break
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            chunks.append(line)
            verdict = classify_cli_output_line(line)
            if verdict:
                break
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        with contextlib.suppress(Exception):  # reap best effort
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        if not verdict and proc.returncode == 0 and chunks:
            # The client finished cleanly: the gate answered, even when the
            # model did not print exactly "OK" (punctuation, extra words).
            verdict = "ok"

        output = "".join(chunks)
        latency_ms = (time.monotonic() - started) * 1000.0
        if verdict == "limit":
            return ProbeResult(
                status=429,
                tested_at=tested_at,
                retry_after_s=seconds_to_utc_midnight(),
                latency_ms=latency_ms,
                valid=True,
                validation="cli-limit",
                request_fingerprint=self.fingerprint,
                quota_scope="daily",
            )
        if verdict == "ok":
            return ProbeResult(
                status=200,
                tested_at=tested_at,
                latency_ms=latency_ms,
                valid=True,
                validation="cli-content",
                request_fingerprint=self.fingerprint,
            )
        if not chunks:
            return ProbeResult(
                status=0,
                tested_at=tested_at,
                latency_ms=latency_ms,
                error="cli-timeout",
            )
        tail = " ".join(output.split())[-200:]
        return ProbeResult(
            status=0,
            tested_at=tested_at,
            latency_ms=latency_ms,
            error=f"cli-exit-{proc.returncode}: {tail}",
        )
