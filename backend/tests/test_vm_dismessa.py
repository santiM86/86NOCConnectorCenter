"""VM dismesse: niente alert backup (es. Galvan, 'Decommissioned 211025 - ServerGa')."""
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:1")
os.environ.setdefault("DB_NAME", "test")

from routes.hornetsecurity_vmbackup import _is_vm_dismessa  # noqa: E402


def test_nomi_dismessi_riconosciuti():
    assert _is_vm_dismessa("Decommissioned 211025 - ServerGa")
    assert _is_vm_dismessa("Partial Decommissioned 211025 - non riaccendere - Server2008")
    assert _is_vm_dismessa("SRV-OLD (dismessa)")
    assert _is_vm_dismessa("vecchio server NON RIACCENDERE")


def test_vm_normali_non_toccate():
    assert not _is_vm_dismessa("SRVDCGAL")
    assert not _is_vm_dismessa("SRVDC-Clone-2023-07-23 20-00")
    assert not _is_vm_dismessa("")
    assert not _is_vm_dismessa(None)
