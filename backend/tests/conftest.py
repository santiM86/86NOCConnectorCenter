"""Conftest condiviso dai test del backend (BLOCCO 3).

1. Nessun percorso /app: la radice del repo è ricavata da questo file; i .env locali sono letti se esistono
   (in CI le variabili arrivano dal workflow).
2. Accesso HTTP con utenti di test + 2FA TOTP (tests/_support/argus_test_auth.py).
3. I test scritti come script (senza funzioni test_*) diventano un test pytest: girano in un sottoprocesso
   e passano se l'uscita è 0.
4. Marker espliciti con motivo (MARKS). In CI (ARGUS_CI=1) i marker in CI_SKIP vengono saltati mostrando il motivo.
"""
import os
import pathlib
import re
import subprocess
import sys

import pytest

TESTS = pathlib.Path(__file__).resolve().parent
BACKEND = TESTS.parent
ROOT = BACKEND.parent
SUPPORT = TESTS / "_support"
CI = os.environ.get("ARGUS_CI") == "1"
RUN_EXTERNAL = os.environ.get("ARGUS_RUN_EXTERNAL") == "1"  # esegue anche i test "external" (servizi/binari reali)


def _load_env_file(path: pathlib.Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file(BACKEND / ".env")
_load_env_file(ROOT / "frontend" / ".env")
os.environ.setdefault("REACT_APP_BACKEND_URL", "http://127.0.0.1:8001")
sys.path.insert(0, str(SUPPORT))
sys.path.insert(0, str(BACKEND))

import argus_test_auth  # noqa: E402

argus_test_auth.seed_users()
argus_test_auth.install()

# ---------------------------------------------------------------- marker con motivo
MARKERS = {
    "preview_data": "usa dati presenti solo nel database del preview (clienti, dispositivi, alert reali)",
    "external": "chiama servizi esterni reali (AI, Zyxel, binari agent, pacchetti) - saltato ovunque, eseguilo con ARGUS_RUN_EXTERNAL=1",
    "slow": "misura prestazioni o attende minuti: si lancia a mano",
    "legacy": "test vecchio non più allineato al comportamento attuale: saltato ovunque finché non viene riscritto",
}
CI_SKIP = {"preview_data", "external", "slow"}
MARKS: dict = {}  # "nome_file.py": ("marker", "motivo preciso") — popolato in ci_marks.py
try:
    from ci_marks import MARKS  # noqa: F811,E402
except ImportError:
    pass


# Test che verificano proprio il login con 2FA: credenziali di prova ma flusso 2FA vero (niente completamento automatico)
REAL_2FA_FILES = {"test_auth_2fa_startup_iter126.py", "test_auth_jwt_persistent_iter121.py",
                  "test_auth_playbook_iter126.py", "test_tv_auth_p05.py"}


@pytest.fixture(autouse=True, scope="module")
def _fresh_test_users(request):
    argus_test_auth.seed_users()
    argus_test_auth.REAL_2FA = pathlib.Path(str(request.fspath)).name in REAL_2FA_FILES
    argus_test_auth.CLIENT_IP = argus_test_auth.ip_for(pathlib.Path(str(request.fspath)).name)
    yield
    argus_test_auth.REAL_2FA = False


@pytest.fixture(autouse=True)
def _event_loop_for_sync_tests():
    """I vecchi test sincroni usano asyncio.get_event_loop(): garantisce che ne esista uno aperto."""
    import asyncio
    try:
        loop = asyncio.get_event_loop_policy().get_event_loop()
        if loop.is_closed():
            raise RuntimeError
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    yield


def pytest_configure(config):
    for name, desc in MARKERS.items():
        config.addinivalue_line("markers", f"{name}: {desc}")


def _is_script(path: pathlib.Path) -> bool:
    if not path.name.startswith("test_"):
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    return not re.search(r"^\s*(async\s+)?def test_", text, re.M)


class ScriptFailure(Exception):
    pass


class ScriptItem(pytest.Item):
    def runtest(self):
        argus_test_auth.seed_users()  # un test precedente può aver cambiato l'utente di prova
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(SUPPORT), str(BACKEND), env.get("PYTHONPATH", "")])
        env["ARGUS_TEST_REAL_2FA"] = "1" if self.path.name in REAL_2FA_FILES else "0"
        env["ARGUS_TEST_CLIENT_IP"] = argus_test_auth.ip_for(self.path.name)
        try:
            p = subprocess.run([sys.executable, str(self.path)], cwd=str(BACKEND), env=env,
                               capture_output=True, text=True, timeout=int(os.environ.get("ARGUS_SCRIPT_TIMEOUT", "600")))
        except subprocess.TimeoutExpired as e:
            raise ScriptFailure(f"timeout dopo {e.timeout}s") from e
        if p.returncode != 0:
            tail = (p.stdout[-3000:] + "\n--- stderr ---\n" + p.stderr[-3000:]).strip()
            raise ScriptFailure(f"uscita {p.returncode}\n{tail}")

    def repr_failure(self, excinfo):
        if isinstance(excinfo.value, ScriptFailure):
            return str(excinfo.value)
        return super().repr_failure(excinfo)

    def reportinfo(self):
        return self.path, 0, f"script: {self.path.name}"


class ScriptFile(pytest.File):
    def collect(self):
        yield ScriptItem.from_parent(self, name=self.path.stem)


def pytest_pycollect_makemodule(module_path, parent):
    if _is_script(pathlib.Path(module_path)):
        return ScriptFile.from_parent(parent, path=pathlib.Path(module_path))
    return None


def pytest_collection_modifyitems(config, items):
    for item in items:
        fname = pathlib.Path(str(item.fspath)).name
        mark = MARKS.get(fname + "::" + item.nodeid.split("::", 1)[-1].split("[")[0]) if "::" in item.nodeid else None
        mark = mark or MARKS.get(fname)
        if not mark:
            continue
        name, reason = mark
        item.add_marker(getattr(pytest.mark, name)(reason=reason))
        if name == "legacy" or (CI and name in CI_SKIP) or (name == "external" and not RUN_EXTERNAL):
            item.add_marker(pytest.mark.skip(reason=f"[{name}] {reason}"))
