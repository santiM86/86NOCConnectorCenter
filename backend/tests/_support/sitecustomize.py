# Caricato da Python all'avvio quando i test girano come script (vedi conftest.ScriptItem):
# installa l'accesso con utenti di test + 2FA anche nei sottoprocessi.
try:
    import argus_test_auth

    argus_test_auth.install()
except Exception:  # noqa: BLE001
    pass
