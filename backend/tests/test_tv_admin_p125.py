import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.25 piccole correzioni: superadmin gestisce le chiavi TV. Esegui: cd /app/backend && python tests/test_tv_admin_p125.py"""
import sys

sys.path.insert(0, f"{_ROOT}/backend")
from fastapi import HTTPException  # noqa: E402
from routes.tv_dashboard import _admin  # noqa: E402

ok = 0
for role in ("admin", "superadmin"):
    _admin({"role": role})
    ok += 1
    print(f"{ok}. {role}: accesso chiavi TV OK")
for role in ("operator", "client", None):
    try:
        _admin({"role": role})
        raise AssertionError(f"{role} non deve gestire le chiavi TV")
    except HTTPException as e:
        assert e.status_code == 403
        ok += 1
        print(f"{ok}. {role}: 403 OK")
print(f"PASS {ok}/5")
