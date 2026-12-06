"""Protected registration for the two native LG Remote PC profiles."""

from __future__ import annotations

import re

PROFILES = {
    "sam": ("Sam", "https://desktop.sasocq.com:3391"),
    "eutista": ("Eutista", "https://desktop.sasocq.com:3392"),
}
WORKSPACES = frozenset({"system", "project:project-8915c04bb766"})
ORIGIN = "https://dex.sasocq.com"
PASSWORD_LIMIT = 256

RDP_PROFILE_TOOL_SPEC = {
    "type": "function",
    "name": "rdp_profile_credentials",
    "deferLoading": False,
    "description": (
        "Consulta apenas se existe uma senha no cofre ou abre o cadastro protegido "
        "para Sam ou Eutista, no Sistema e no projeto Home Assistant. "
        "Use request somente após solicitação explícita do operador, com "
        "prompt_if_missing=true. Receba a senha somente no formulário do Dex. "
        "O cadastro não altera a senha do Ubuntu nem configura a retenção no LG."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "operation": {"type": "string", "enum": ["status", "request"]},
            "profile": {"type": "string", "enum": list(PROFILES)},
            "prompt_if_missing": {"type": "boolean"},
        },
        "required": ["operation", "profile"],
    },
}


def validate_request(workspace, thread_id, arguments):
    if workspace not in WORKSPACES:
        raise ValueError("Cadastro reservado ao Sistema e ao projeto Home Assistant.")
    if not isinstance(thread_id, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", thread_id):
        raise ValueError("Conversa inválida.")
    if not isinstance(arguments, dict) or arguments.keys() - {"operation", "profile", "prompt_if_missing"}:
        raise ValueError("Operação inválida. Use os campos do formulário protegido.")
    operation, profile = arguments.get("operation"), arguments.get("profile")
    if operation not in ("status", "request") or profile not in ("sam", "eutista"):
        raise ValueError("Operação ou perfil inválido.")
    if operation == "request" and arguments.get("prompt_if_missing") is not True:
        raise ValueError("O cadastro precisa de solicitação explícita do operador.")
    return operation, profile


def store_password(vault, profile, password):
    if (not isinstance(password, str) or not password or len(password) > PASSWORD_LIMIT
            or any(ord(char) < 32 or ord(char) == 127 for char in password)):
        raise ValueError("Senha fora dos limites do cadastro protegido.")
    return vault.store(PROFILES[profile][1], {"password": password})


def registered(vault, profile):
    entry = vault.lookup(PROFILES[profile][1], ("password",))
    if entry is None:
        return False
    entry.clear()
    return True
