"""
llm_client.py — Client LLM unico per le funzioni AI di ARGUS
=============================================================

Sostituisce `emergentintegrations` (pacchetto privato di Emergent, non presente
su PyPI: bloccava `pip install` nel deploy di produzione).

Provider scelto in base alle variabili d'ambiente (backend/.env):

  LLM_PROVIDER       "anthropic" | "openai" | "emergent"  (facoltativa: se manca
                     viene dedotta dalla chiave presente, in quest'ordine)
  ANTHROPIC_API_KEY  chiave Anthropic (Claude)
  OPENAI_API_KEY     chiave OpenAI
  LLM_MODEL          modello da usare (facoltativa, default per provider)
  EMERGENT_LLM_KEY   compatibilità: usata solo se `emergentintegrations` è
                     installato (ambiente Emergent). In produzione non serve.

Uso:
    from llm_client import llm_configured, llm_complete, llm_model_label
    if llm_configured():
        text = await llm_complete(system_prompt, user_text, session_id="...")
"""
from __future__ import annotations

import os
from typing import Optional

DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-5-5",
    "openai": "gpt-5.4",
    "emergent": "gpt-5.4",
}
MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "4096"))
TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "120"))


class LLMNotConfigured(RuntimeError):
    """Nessuna chiave LLM configurata nel .env."""


def _emergent_available() -> bool:
    if not os.environ.get("EMERGENT_LLM_KEY"):
        return False
    try:
        import emergentintegrations  # noqa: F401
        return True
    except ImportError:
        return False


def llm_provider() -> Optional[str]:
    """Provider attivo, oppure None se nessuna chiave è configurata."""
    forced = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    if forced == "anthropic" and os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if forced == "openai" and os.environ.get("OPENAI_API_KEY"):
        return "openai"
    if forced == "emergent" and _emergent_available():
        return "emergent"
    if forced:
        return None
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    if _emergent_available():
        return "emergent"
    return None


def llm_configured() -> bool:
    return llm_provider() is not None


def llm_model() -> str:
    provider = llm_provider() or "anthropic"
    return os.environ.get("LLM_MODEL") or DEFAULT_MODELS[provider]


def llm_model_label() -> str:
    """Etichetta salvata nelle analisi, es. 'anthropic/claude-sonnet-5-5'."""
    return f"{llm_provider() or 'none'}/{llm_model()}"


async def llm_complete(system: str, user: str, session_id: Optional[str] = None) -> str:
    """Invia un messaggio singolo (system + user) e restituisce il testo della risposta."""
    provider = llm_provider()
    if provider is None:
        raise LLMNotConfigured(
            "Nessuna chiave AI configurata: impostare ANTHROPIC_API_KEY oppure OPENAI_API_KEY nel backend/.env"
        )
    model = llm_model()

    if provider == "anthropic":
        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(api_key=os.environ["ANTHROPIC_API_KEY"], timeout=TIMEOUT_S)
        resp = await client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return "".join(getattr(b, "text", "") for b in resp.content)

    if provider == "openai":
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=TIMEOUT_S)
        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        return resp.choices[0].message.content or ""

    # provider == "emergent" (solo ambiente Emergent, compatibilità)
    from emergentintegrations.llm.chat import LlmChat, UserMessage

    chat = LlmChat(
        api_key=os.environ["EMERGENT_LLM_KEY"],
        session_id=session_id or "argus",
        system_message=system,
    ).with_model("openai", model)
    raw = await chat.send_message(UserMessage(text=user))
    return raw if isinstance(raw, str) else str(raw)
