#!/usr/bin/env python3
"""Resilient stdio adapter for the supervised shared Playwright MCP.

The Playwright HTTP server exposes legacy SSE and Streamable HTTP transports.
The former maps cleanly to Codex's long-lived stdio MCP process: one persistent
GET owns the BrowserContext and short POSTs submit JSON-RPC messages. Keeping
that GET open is essential; POST-only Streamable HTTP use makes the server
dispose the context and the next call silently returns to ``about:blank``.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
import uuid
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


BASE_URL = "http://localhost:8766"
SSE_URL = f"{BASE_URL}/sse"
CREDENTIAL_BRIDGE_SOCKET = os.environ.get("SASOCQ_BROWSER_CREDENTIAL_SOCKET", "").strip()
SAFE_RETRY_TOOLS = {
    "browser_close",
    "browser_console_messages",
    "browser_network_requests",
    "browser_snapshot",
    "browser_take_screenshot",
}

CREDENTIAL_TOOL_NAME = "browser_fill_credentials"
CREDENTIAL_TOOL = {
    "name": CREDENTIAL_TOOL_NAME,
    "description": (
        "Solicita login, senha e/ou código de uso único em um formulário protegido dentro da conversa do Dex "
        "e preenche os campos indicados na página atual. Sem autorização explícita para abrir o formulário, a "
        "ferramenta somente reutiliza dados já salvos para a origem e falha de forma fechada quando não os encontra. "
        "Use o formulário imediatamente quando o usuário pedir "
        "digitação segura, entrada protegida, login, senha, código do Authenticator, MFA ou OTP, inclusive quando o "
        "pedido chegar como orientação durante uma execução. Conduza primeiro a página até o campo necessário. "
        "Nunca peça o segredo no chat nem o digite com browser_type/browser_fill_form. "
        "Login e senha salvos são reutilizados somente na mesma origem HTTPS; código temporário nunca é salvo. "
        "A ferramenta devolve somente o resultado do preenchimento, nunca os valores informados pelo usuário. "
        "http_auth_url atende um desafio HTTP na URL atual do proxy VPN; não usa campos DOM. "
        "Somente Sistema/Power automate. O contexto fica restrito ao caminho do destino e expira em até 330 segundos. "
        "authenticated=false não confirma acesso nem senha rejeitada; Negotiate depende do servidor/navegador."
    ),
    "inputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "http_auth_url": {"type":"string","maxLength":2000,"description":"URL exata atual do desafio HTTP no proxy VPN. Reutiliza o cofre da mesma origem; fecha o contexto em até 330s. Não misturar com campos DOM."},
            "site": {
                "type": "string",
                "description": "Domínio ou nome do serviço mostrado ao usuário.",
                "maxLength": 200,
            },
            "purpose": {
                "type": "string",
                "description": "Motivo curto para o login, sem incluir dados secretos.",
                "maxLength": 300,
            },
            "request_token": {
                "type": "string",
                "description": (
                    "Identificador técnico único para vincular o formulário à conversa correta. "
                    "Gere um UUID novo em cada chamada."
                ),
                "pattern": "^[0-9a-fA-F-]{32,64}$",
                "maxLength": 64,
            },
            "login_target": {
                "type": "string",
                "description": "Referência exata do campo de login no snapshot ou seletor único.",
                "maxLength": 1000,
            },
            "password_target": {
                "type": "string",
                "description": "Referência exata do campo de senha no snapshot ou seletor único.",
                "maxLength": 1000,
            },
            "one_time_code_target": {
                "oneOf": [{"type": "string"}, {"type": "array", "minItems": 2, "maxItems": 12, "uniqueItems": True, "items": {"type": "string", "minLength": 1, "maxLength": 500}}],
                "description": "Campo único do código, ou lista ordenada de seletores CSS para campos separados de um dígito.",
                "maxLength": 1000,
            },
            "submit_target": {
                "type": "string",
                "description": "Referência do botão a clicar depois de preencher. Omita para apenas preencher.",
                "maxLength": 1000,
            },
            "force_prompt": {
                "type": "boolean",
                "description": (
                    "Solicita novos dados mesmo quando há credenciais salvas. Use apenas depois que o site "
                    "recusar a credencial armazenada ou quando o usuário pedir para trocar de conta."
                ),
                "default": False,
            },
            "prompt_if_missing": {
                "type": "boolean",
                "description": (
                    "Abre o formulário protegido quando não houver credencial salva para a origem. Defina como true "
                    "somente quando o usuário tiver pedido explicitamente login, senha, entrada protegida, MFA ou OTP. "
                    "Omita em tarefas autônomas e automações: credenciais salvas serão reutilizadas, mas nenhum pedido "
                    "de login será exibido por iniciativa da tarefa."
                ),
                "default": False,
            },
        },
        "required": ["site", "request_token"],
        "additionalProperties": False,
    },
    "annotations": {
        "title": "Preencher credenciais com segurança",
        "readOnlyHint": False,
        "destructiveHint": True,
        "openWorldHint": True,
    },
}

PAYMENT_CARD_TOOL_NAME = "browser_fill_payment_card"
PAYMENT_CARD_TOOL = {
    "name": PAYMENT_CARD_TOOL_NAME,
    "description": (
        "Solicita dados de cartão de pagamento em um formulário protegido dentro da conversa do Dex e preenche "
        "os campos indicados na página HTTPS atual. Use esta ferramenta sempre que uma página precisar de número "
        "do cartão, nome, validade, código de segurança ou CEP; nunca peça esses dados no chat nem os digite com "
        "browser_type/browser_fill_form. A ferramenta nunca confirma a compra ou o pagamento e devolve somente "
        "o resultado do preenchimento, nunca os valores informados pelo usuário."
    ),
    "inputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "site": {
                "type": "string",
                "description": "Domínio ou nome do serviço mostrado ao usuário.",
                "maxLength": 200,
            },
            "purpose": {
                "type": "string",
                "description": "Motivo curto para preencher o cartão, sem incluir dados secretos.",
                "maxLength": 300,
            },
            "request_token": {
                "type": "string",
                "description": (
                    "Identificador técnico único para vincular o formulário à conversa correta. "
                    "Gere um UUID novo em cada chamada."
                ),
                "pattern": "^[0-9a-fA-F-]{32,64}$",
                "maxLength": 64,
            },
            "cardholder_name_target": {
                "type": "string",
                "description": "Referência exata do campo de nome no cartão ou seletor único.",
                "maxLength": 1000,
            },
            "card_number_target": {
                "type": "string",
                "description": "Referência exata do campo de número do cartão ou seletor único.",
                "maxLength": 1000,
            },
            "expiration_target": {
                "type": "string",
                "description": "Referência do campo único de validade (MM/AA ou MM/AAAA).",
                "maxLength": 1000,
            },
            "expiration_month_target": {
                "type": "string",
                "description": "Referência do campo separado de mês da validade.",
                "maxLength": 1000,
            },
            "expiration_year_target": {
                "type": "string",
                "description": "Referência do campo separado de ano da validade.",
                "maxLength": 1000,
            },
            "security_code_target": {
                "type": "string",
                "description": "Referência exata do campo de CVV/CVC ou seletor único.",
                "maxLength": 1000,
            },
            "postal_code_target": {
                "type": "string",
                "description": "Referência do campo de CEP/código postal, quando solicitado.",
                "maxLength": 1000,
            },
        },
        "required": ["site", "request_token"],
        "additionalProperties": False,
    },
    "annotations": {
        "title": "Preencher cartão com segurança",
        "readOnlyHint": False,
        "destructiveHint": True,
        "openWorldHint": True,
    },
}

initialize_message: dict[str, Any] | None = None
initialized_message: dict[str, Any] | None = None
post_url = ""
stream_generation = 0
stream_thread: threading.Thread | None = None
stream_ready = threading.Event()
stream_lock = threading.Lock()
emit_lock = threading.Lock()
suppressed_lock = threading.Lock()
suppressed_responses: dict[object, threading.Event] = {}
internal_responses: dict[object, dict[str, Any]] = {}
tool_list_requests: set[object] = set()
# Codex starts this adapter in the selected conversation's workspace. The
# shared HTTP server starts in the service account's home instead. Advertise
# that workspace through standard MCP roots when the client cannot do so;
# never disable Playwright's file checks or add other projects as roots.
workspace_root = Path.cwd().resolve()
provide_workspace_root = False


# Per-wire IDs make late replies harmless without an unbounded tombstone set.
pending_calls = {}
pending_calls_lock = threading.Lock()
REQUEST_TIMEOUT_SECONDS = 60
WIRE_PREFIX = "sasocq-wire-"

def _finish_pending(request_id):
    with pending_calls_lock:
        entry = pending_calls.pop(request_id, None)
    if entry:
        entry[1].cancel()
    return entry

def _expire_pending(request_id):
    entry = _finish_pending(request_id)
    if entry:
        tool_list_requests.discard(entry[0].get("id"))
        emit_error(entry[0], "Playwright sem resposta no prazo; resultado desconhecido. Operação não repetida.")

def _fail_pending(generation=None):
    with pending_calls_lock:
        ids = [key for key, value in pending_calls.items()
               if generation is None or value[2] == generation]
        entries = [pending_calls.pop(key) for key in ids]
    for message, timer, _generation in entries:
        timer.cancel()
        tool_list_requests.discard(message.get("id"))
        emit_error(message, "Conexão Playwright encerrada; resultado desconhecido. Operação não repetida.")

def _request_timeout(message):
    params = message.get("params") or {}
    if params.get("name") == "browser_wait_for":
        try:
            return max(REQUEST_TIMEOUT_SECONDS, min(3600, float((params.get("arguments") or {}).get("time", 0)) + 30))
        except (TypeError, ValueError):
            pass
    return REQUEST_TIMEOUT_SECONDS

class BackendUnavailable(RuntimeError):
    pass


class CredentialRoutePending(RuntimeError):
    pass



# Retain protected values only in this conversation adapter's memory, never
# in a file. Suppressed internal responses remain available to the fill route.
_protected_values: set[str] = set()
_protected_values_lock = threading.Lock()


def _remember_protected_values(values: dict[str, Any]) -> None:
    with _protected_values_lock:
        _protected_values.update(value for value in values.values() if isinstance(value, str) and value)


def _mask_snapshot_inputs(text: str) -> str:
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if not re.match(r"^\s*- (?:textbox|searchbox|spinbutton)\b", line):
            continue
        quoted = False
        escaped = False
        depth = 0
        for offset, char in enumerate(line):
            if escaped:
                escaped = False
                continue
            if char == "\\" and quoted:
                escaped = True
                continue
            if char == '"':
                quoted = not quoted
            elif not quoted:
                if char == '[':
                    depth += 1
                elif char == ']':
                    depth = max(0, depth - 1)
                elif char == ':' and depth == 0:
                    newline = "\n" if line.endswith("\n") else ""
                    lines[index] = line[:offset] + ': [REDACTED]' + newline
                    break
    return ''.join(lines)


def _redact_inspection(value: Any) -> Any:
    if isinstance(value, str):
        with _protected_values_lock:
            secrets = sorted(_protected_values, key=len, reverse=True)
        for secret in secrets:
            value = value.replace(secret, '[REDACTED]')
        # Playwright transport exceptions can embed complete request headers.
        value = re.sub(r'(?im)((?:cookie|set-cookie|authorization|proxy-authorization)\s*:\s*)[^\r\n]+', r'\1[REDACTED]', value)
        return _mask_snapshot_inputs(value)
    if isinstance(value, list):
        return [_redact_inspection(item) for item in value]
    if isinstance(value, dict):
        return {key: ('[REDACTED]' if str(key).casefold() in {'password', 'passwd', 'one_time_code', 'cookie', 'set-cookie', 'authorization', 'proxy-authorization'} else _redact_inspection(item)) for key, item in value.items()}
    return value


def emit(message: object) -> None:
    with emit_lock:
        sys.stdout.write(json.dumps(_redact_inspection(message), separators=(",", ":")) + "\n")
        sys.stdout.flush()


def emit_error(message: dict[str, Any], detail: str) -> None:
    if "id" in message:
        emit({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32000, "message": detail}})


def _deliver(event: dict[str, Any]) -> None:
    response_id = event.get("id")
    if "method" not in event and isinstance(response_id, str) and response_id.startswith(WIRE_PREFIX):
        entry = _finish_pending(response_id)
        if entry is None:
            return
        event = {**event, "id": entry[0]["id"]}
    if event.get("method") == "roots/list" and "id" in event and provide_workspace_root:
        _post({
            "jsonrpc": "2.0",
            "id": event["id"],
            "result": {"roots": [{"uri": workspace_root.as_uri(), "name": workspace_root.name}]},
        })
        return
    response_id = event.get("id")
    with suppressed_lock:
        waiter = suppressed_responses.pop(response_id, None)
        internal = internal_responses.get(response_id)
    if waiter is not None:
        if internal is not None:
            internal["response"] = event
        waiter.set()
        return
    if response_id in tool_list_requests:
        tool_list_requests.discard(response_id)
        result = event.get("result")
        tools = result.get("tools") if isinstance(result, dict) else None
        if isinstance(tools, list):
            names = {tool.get("name") for tool in tools if isinstance(tool, dict)}
            if CREDENTIAL_TOOL_NAME not in names:
                tools.append(CREDENTIAL_TOOL)
            if PAYMENT_CARD_TOOL_NAME not in names:
                tools.append(PAYMENT_CARD_TOOL)
    emit(event)


def _internal_tool_call(name: str, arguments: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
    request_id = f"sasocq-internal-{uuid.uuid4()}"
    waiter = threading.Event()
    holder: dict[str, Any] = {}
    with suppressed_lock:
        suppressed_responses[request_id] = waiter
        internal_responses[request_id] = holder
    try:
        _post({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        if not waiter.wait(timeout):
            raise BackendUnavailable(f"Playwright não respondeu à operação interna {name}")
        response = holder.get("response")
        if not isinstance(response, dict):
            raise BackendUnavailable(f"Playwright devolveu resposta inválida para {name}")
        if response.get("error"):
            raise BackendUnavailable(str(response["error"].get("message") or response["error"]))
        result = response.get("result") or {}
        if result.get("isError"):
            detail = "\n".join(
                str(item.get("text") or "") for item in result.get("content") or [] if isinstance(item, dict)
            ).strip()
            raise BackendUnavailable(detail or f"Playwright recusou {name}")
        return result
    finally:
        with suppressed_lock:
            suppressed_responses.pop(request_id, None)
            internal_responses.pop(request_id, None)


def _credential_schema(arguments: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    if arguments.get("http_auth_url"):
        if any(arguments.get(k) for k in ("login_target","password_target","one_time_code_target","submit_target")):
            raise ValueError("autenticação HTTP não aceita campos DOM")
        return {}, [("login", "http", "textbox"), ("password", "http", "textbox")]
    properties: dict[str, Any] = {}
    requested: list[tuple[str, str, str]] = []
    definitions = (
        ("login", "login_target", "Login", "textbox"),
        ("password", "password_target", "Senha", "textbox"),
        ("one_time_code", "one_time_code_target", "Código temporário", "textbox"),
    )
    for field, target_key, title, field_type in definitions:
        target = str(arguments.get(target_key) or "").strip()
        if not target:
            continue
        description = "Dado protegido SASOCQ. É usado uma única vez e não é mostrado ao Codex."
        properties[field] = {"type": "string", "title": title, "description": description}
        requested.append((field, target, field_type))
    if not requested:
        raise ValueError("informe pelo menos um campo de login, senha ou código temporário")
    return {"type": "object", "properties": properties, "required": [item[0] for item in requested]}, requested


def _payment_card_schema(arguments: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    properties: dict[str, Any] = {}
    requested: list[tuple[str, str, str]] = []
    definitions = (
        ("cardholder_name", "cardholder_name_target", "Nome no cartão", "textbox", 200),
        ("card_number", "card_number_target", "Número do cartão", "textbox", 32),
        ("expiration", "expiration_target", "Validade", "textbox", 9),
        ("expiration_month", "expiration_month_target", "Mês", "textbox", 2),
        ("expiration_year", "expiration_year_target", "Ano", "textbox", 4),
        ("security_code", "security_code_target", "CVV/CVC", "textbox", 8),
        ("postal_code", "postal_code_target", "CEP", "textbox", 32),
    )
    for field, target_key, title, field_type, max_length in definitions:
        target = str(arguments.get(target_key) or "").strip()
        if not target:
            continue
        properties[field] = {
            "type": "string",
            "title": title,
            "maxLength": max_length,
            "description": "Dado de pagamento protegido SASOCQ. É usado uma única vez e não é mostrado ao Codex.",
        }
        requested.append((field, target, field_type))
    if not requested:
        raise ValueError("informe pelo menos um campo do cartão de pagamento")
    return {"type": "object", "properties": properties, "required": [item[0] for item in requested]}, requested


def _credential_result(request_id: object, text: str, *, error: bool = False) -> None:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        result["isError"] = True
    emit({"jsonrpc": "2.0", "id": request_id, "result": result})


def _current_browser_site(fallback: str) -> str:
    """Prefer the real top-level page host over the model-supplied label."""
    try:
        result = _internal_tool_call("browser_evaluate", {"function": "() => location.href"}, timeout=15)
        text = "\n".join(
            str(item.get("text") or "") for item in result.get("content") or [] if isinstance(item, dict)
        )
        match = re.search(r"https?://[^\s\"'<>\\]+", text)
        if match:
            parsed = urllib.parse.urlparse(match.group(0))
            if parsed.hostname:
                return parsed.hostname + (f":{parsed.port}" if parsed.port else "")
    except Exception:
        pass
    return fallback


def _current_browser_url() -> str:
    try:
        result = _internal_tool_call("browser_evaluate", {"function": "() => location.href"}, timeout=15)
        text = "\n".join(
            str(item.get("text") or "") for item in result.get("content") or [] if isinstance(item, dict)
        )
        match = re.search(r"https?://[^\s\"'<>\\]+", text)
        return match.group(0) if match else ""
    except Exception:
        return ""


def _payment_origin_is_secure(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.hostname:
        return True
    return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}


def _credential_bridge_json(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not CREDENTIAL_BRIDGE_SOCKET:
        raise RuntimeError("a ponte protegida desta release não foi configurada")
    message = json.dumps({"op": operation, **payload}, separators=(",", ":")).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(40 if operation == "poll_http_auth" else 10)
        client.connect(CREDENTIAL_BRIDGE_SOCKET)
        client.sendall(message)
        chunks = bytearray()
        while b"\n" not in chunks:
            chunk = client.recv(65536 - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
            if len(chunks) >= 65536:
                raise RuntimeError("a ponte protegida devolveu uma resposta muito grande")
    raw = bytes(chunks).split(b"\n", 1)[0]
    value = json.loads(raw) if raw else {}
    if not isinstance(value, dict):
        raise RuntimeError("a ponte protegida devolveu uma resposta inválida")
    if value.get("error"):
        if value.get("status_code") == 409:
            raise CredentialRoutePending(str(value["error"]))
        raise RuntimeError(str(value["error"]))
    return value


def _request_protected_credentials(
    request_token: str,
    site: str,
    purpose: str,
    fields: list[str],
    *,
    kind: str = "credentials",
    origin: str = "",
    force_prompt: bool = False,
    prompt_if_missing: bool = False,
    http_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + 300
    registered = False
    while time.monotonic() < deadline and not registered:
        try:
            _credential_bridge_json(
                "request",
                {
                    "request_token": request_token,
                    "site": site,
                    "purpose": purpose,
                    "fields": fields,
                    "kind": kind,
                    "origin": origin,
                    "http_auth_url": (http_binding or {}).get("url", ""),
                    "force_prompt": force_prompt,
                    "prompt_if_missing": prompt_if_missing,
                },
            )
            registered = True
        except CredentialRoutePending:
            time.sleep(0.1)
    if not registered:
        raise TimeoutError("a conversa não registrou o formulário protegido")
    while time.monotonic() < deadline:
        answer = _credential_bridge_json("poll_http_auth" if http_binding else "poll", {"request_token": request_token, **(http_binding or {})})
        if answer.get("status") == "waiting":
            time.sleep(0.2)
            continue
        return answer
    raise TimeoutError("A solicitação protegida de credenciais expirou após 5 minutos")



def _http_auth_guard_code(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "vpn1.nuclep.gov.br" or parsed.fragment or not re.match(r"^/proxy/[a-fA-F0-9]{8,64}/https?/[a-zA-Z0-9.-]+/", parsed.path):
        raise ValueError("destino HTTP fora do proxy VPN autorizado")
    binding={"url":url,"prefix":"/".join(parsed.path.split("/")[:5])+"/"}
    return """async (page) => {
      const binding = BINDING_VALUE;
      const ctx=page.context();
      const session=await ctx.newCDPSession(page);
      try {
        const info=await session.send('Target.getTargetInfo');
        if(info.targetInfo.url!==binding.url ||
           (page.url()!==binding.url && page.url()!=='chrome-error://chromewebdata/'))
          throw Error('http_auth_page_changed');
        if(ctx.pages().length!==1 || ctx.serviceWorkers().some(w=>!w.url().startsWith('chrome-extension://')))
          throw Error('http_auth_requires_single_page_without_workers');
        await ctx.route('**/*', async route=>{
          // The MCP code sandbox has no URL global. Chromium supplies a
          // canonical absolute URL; match the full origin+backend prefix.
          const request=route.request();
          const supportScripts=[
            'https://vpn1.nuclep.gov.br/remote/sslvpn_support.js',
            'https://vpn1.nuclep.gov.br/sslvpn/js/aes.js',
            'https://vpn1.nuclep.gov.br/sslvpn/js/sslvpn.js',
            'https://vpn1.nuclep.gov.br/sslvpn/js/sslvpn_util.js'
          ];
          // VPN helpers are exact same-origin script subresources only.
          // Never follow a helper redirect, even into the allowed backend.
          let previous=request.redirectedFrom(),supportRedirect=false;
          while(previous){
            if(supportScripts.includes(previous.url()))supportRedirect=true;
            previous=previous.redirectedFrom();
          }
          const supportScript=request.method()==='GET' &&
            request.resourceType()==='script' && !request.isNavigationRequest() &&
            request.frame()===page.mainFrame() && supportScripts.includes(request.url());
          const backend=request.url().startsWith('https://vpn1.nuclep.gov.br'+binding.prefix);
          if(!supportRedirect && (backend || (supportScript && !request.redirectedFrom())))
            await route.continue(); else await route.abort();
        });
        await ctx.routeWebSocket('**/*', socket=>socket.close());
        ctx.on('serviceworker',w=>{if(!w.url().startsWith('chrome-extension://'))ctx.close().catch(()=>{});});
        void page.waitForTimeout(330000).then(()=>ctx.close()).catch(()=>{});
        return {target_id:info.targetInfo.targetId,url:info.targetInfo.url};
      } finally {await session.detach();}
    }""".replace("BINDING_VALUE",json.dumps(binding))


def _prepare_http_auth(url):
    # This code has no secret input and works while a failed 401 document is
    # represented as chrome-error:// by the renderer. CDP owns the real URL.
    code=_http_auth_guard_code(url)
    result=_internal_tool_call("browser_run_code_unsafe", {"code":code}, timeout=20)
    texts="\n".join(str(x.get("text", "")) for x in result.get("content",[]) if isinstance(x,dict))
    match=re.search(r'\{\s*"target_id"\s*:\s*"([a-fA-F0-9]{32})"',texts)
    if result.get("isError") or not match:
        raise ValueError("não foi possível vincular o desafio à página isolada")
    return {"target_id":match.group(1),"url":url}


def _split_otp_eval(function):
    result = _internal_tool_call("browser_evaluate", {"function": function}, timeout=20)
    for item in result.get("content", []):
        match = re.match(r"^### Result\s*\n([^\n]+)", item.get("text", ""))
        if match:
            return json.loads(match.group(1))
    raise ValueError("O navegador não confirmou a operação nos campos do código.")


def _split_otp_prepare(selectors, origin):
    if not origin or not origin.startswith("https://"):
        raise ValueError("O código dividido exige uma página HTTPS.")
    if not 2 <= len(selectors) <= 12 or any(
        not isinstance(s, str) or not 1 <= len(s.strip()) <= 500 for s in selectors
    ):
        raise ValueError("Informe de 2 a 12 seletores CSS na ordem dos dígitos.")
    name = "__sasocq_otp_" + uuid.uuid4().hex
    setup = """async ([name, origin, selectors]) => {
        if (location.origin !== origin || window !== top) return null;
        const fields = selectors.map(s => {
            const matches = document.querySelectorAll(s);
            return matches.length === 1 ? matches[0] : null;
        });
        const ready = el => el instanceof HTMLInputElement && el.ownerDocument === document &&
            el.isConnected && !el.matches(':disabled') && !el.readOnly && el.maxLength === 1 &&
            ['text','tel','password','number'].includes(el.type) && el.getClientRects().length > 0;
        if (new Set(fields).size !== fields.length || !fields.every(el =>
            ready(el) && el.form === fields[0].form && el.value === '')) return null;
        const algorithm = {name:'RSA-OAEP', modulusLength:2048,
            publicExponent:new Uint8Array([1,0,1]), hash:'SHA-256'};
        const keys = await crypto.subtle.generateKey(algorithm, false, ['encrypt','decrypt']);
        const pub = await crypto.subtle.exportKey('spki', keys.publicKey);
        const timer = setTimeout(() => delete window[name], 300000);
        Object.defineProperty(window, name, {configurable:true, value:async ciphertext => {
            delete window[name];
            clearTimeout(timer);
            if (!ciphertext || location.origin !== origin) return false;
            const bytes = Uint8Array.from(atob(ciphertext), c => c.charCodeAt(0));
            const raw = new Uint8Array(await crypto.subtle.decrypt({name:'RSA-OAEP'}, keys.privateKey, bytes));
            try {
                if (raw.length !== fields.length || !raw.every(b => b >= 48 && b <= 57) ||
                    !fields.every(el => ready(el) && el.value === '')) return false;
                const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;
                for (let i=0; i<fields.length; i++) {
                    const el = fields[i];
                    if (!ready(el) || location.origin !== origin) return false;
                    el.focus();
                    const digit = String.fromCharCode(raw[i]);
                    setter.call(el, digit);
                    el.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:digit}));
                    el.dispatchEvent(new Event('change',{bubbles:true}));
                    if (el.value !== digit) return false;
                }
                return fields.every((el,i) => el.value === String.fromCharCode(raw[i]));
            } finally { raw.fill(0); }
        }});
        return btoa(String.fromCharCode(...new Uint8Array(pub)));
    }"""
    public = _split_otp_eval("() => (" + setup + ")(" + json.dumps([name, origin, selectors]) + ")")
    if not isinstance(public, str):
        raise ValueError("Confira a ordem e a identificação única dos campos vazios de um dígito.")
    return name, public


def _split_otp_finish(binding, value, count):
    import base64
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{%d}" % count, value):
        raise ValueError("O número de dígitos não corresponde aos campos.")
    name, public = binding
    key = serialization.load_der_public_key(base64.b64decode(public, validate=True))
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size != 2048:
        raise ValueError("Chave temporária da página inválida.")
    algorithm = hashes.SHA256()
    encrypted = key.encrypt(value.encode("ascii"), padding.OAEP(
        mgf=padding.MGF1(algorithm=algorithm), algorithm=algorithm, label=None))
    payload = json.dumps(base64.b64encode(encrypted).decode("ascii"))
    if _split_otp_eval("() => window[" + json.dumps(name) + "]?.(" + payload + ") ?? false") is not True:
        raise ValueError("O navegador não confirmou todos os campos. Confira a página antes de tentar novamente.")


def _handle_credential_call(message: dict[str, Any]) -> None:
    request_id = message.get("id")
    params = message.get("params") or {}
    arguments = params.get("arguments") or {}
    secret_content: dict[str, Any] = {}
    split_binding = None
    try:
        if not isinstance(arguments, dict):
            raise ValueError("parâmetros de credenciais inválidos")
        schema, requested = _credential_schema(arguments)
        fallback_site = str(arguments.get("site") or "este site").strip()[:200]
        http_binding = _prepare_http_auth(arguments["http_auth_url"]) if arguments.get("http_auth_url") else None
        current_url = http_binding["url"] if http_binding else _current_browser_url()
        parsed = urllib.parse.urlparse(current_url)
        site = (
            parsed.hostname + (f":{parsed.port}" if parsed.port else "")
            if parsed.hostname else fallback_site
        )
        origin = ""
        if _payment_origin_is_secure(current_url) and parsed.hostname:
            default_port = 443 if parsed.scheme == "https" else 80
            authority_host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            authority = authority_host if parsed.port in {None, default_port} else f"{authority_host}:{parsed.port}"
            origin = f"{parsed.scheme}://{authority}"
        purpose = str(arguments.get("purpose") or "Concluir a autenticação solicitada").strip()[:300]
        request_token = str(arguments.get("request_token") or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F-]{32,64}", request_token):
            raise ValueError("request_token inválido; gere um UUID novo para esta chamada")
        split = arguments.get("one_time_code_target")
        if isinstance(split, list):
            if any(arguments.get(k) for k in ("login_target","password_target","submit_target","http_auth_url")):
                raise ValueError("Preencha o grupo de código em uma chamada exclusiva.")
            split_binding = _split_otp_prepare(split, origin)
        answer = _request_protected_credentials(
            request_token,
            site,
            purpose,
            [field for field, _target, _field_type in requested],
            origin=origin,
            http_binding=http_binding,
            force_prompt=bool(arguments.get("force_prompt", False)),
            prompt_if_missing=(
                bool(arguments.get("prompt_if_missing", False))
                or bool(arguments.get("force_prompt", False))
            ),
        )
        if http_binding and answer.get("ok"):
            _credential_result(request_id, json.dumps(answer, ensure_ascii=False))
            return
        if answer.get("action") != "accept":
            if answer.get("missing"):
                _credential_result(
                    request_id,
                    f"Nenhuma credencial salva para {site}; nenhum formulário foi aberto. "
                    "Peça entrada protegida ao usuário somente se a autenticação for necessária para continuar.",
                    error=True,
                )
            else:
                _credential_result(request_id, "Credenciais canceladas pelo usuário; nenhum campo foi preenchido.")
            return
        content = answer.get("content")
        if not isinstance(content, dict):
            raise ValueError("o formulário protegido não devolveu conteúdo válido")
        secret_content = content
        _remember_protected_values(content)
        if split_binding:
            _split_otp_finish(split_binding, content.get("one_time_code"), len(split))
            _credential_result(request_id, "O navegador confirmou o preenchimento de todos os campos do código.")
            return
        fields = []
        for field, target, field_type in requested:
            value = content.get(field)
            if not isinstance(value, str) or not value or len(value) > 8192:
                raise ValueError(f"o campo protegido {field} está vazio ou é inválido")
            fields.append({"target": target, "name": field, "type": field_type, "value": value})
        _internal_tool_call("browser_fill_form", {"fields": fields})
        submit_target = str(arguments.get("submit_target") or "").strip()
        if submit_target:
            _internal_tool_call("browser_click", {"target": submit_target, "element": "Entrar"})
        action = "preenchidas e enviadas" if submit_target else "preenchidas"
        source = "reutilizadas do cofre" if answer.get("reused") else action
        _credential_result(request_id, f"Credenciais {source} com segurança em {site}. Os valores não foram expostos ao Codex.")
    except Exception as exc:
        safe_error = str(exc)
        for value in secret_content.values():
            if isinstance(value, str) and value:
                safe_error = safe_error.replace(value, "••••")
        _credential_result(request_id, f"Não foi possível preencher as credenciais: {safe_error}", error=True)
    finally:
        if split_binding:
            try:
                _split_otp_eval("() => window[" + json.dumps(split_binding[0]) + "]?.(null) ?? false")
            except Exception:
                pass
        for key in list(secret_content):
            secret_content[key] = ""


def _handle_payment_card_call(message: dict[str, Any]) -> None:
    request_id = message.get("id")
    params = message.get("params") or {}
    arguments = params.get("arguments") or {}
    secret_content: dict[str, Any] = {}
    try:
        if not isinstance(arguments, dict):
            raise ValueError("parâmetros do cartão inválidos")
        schema, requested = _payment_card_schema(arguments)
        current_url = _current_browser_url()
        if not _payment_origin_is_secure(current_url):
            raise ValueError("dados de cartão só podem ser preenchidos em uma página HTTPS verificada")
        parsed = urllib.parse.urlparse(current_url)
        site = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
        purpose = str(arguments.get("purpose") or "Preencher os dados de pagamento solicitados").strip()[:300]
        request_token = str(arguments.get("request_token") or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F-]{32,64}", request_token):
            raise ValueError("request_token inválido; gere um UUID novo para esta chamada")
        answer = _request_protected_credentials(
            request_token,
            site,
            purpose,
            [field for field, _target, _field_type in requested],
            kind="payment_card",
        )
        if answer.get("action") != "accept":
            _credential_result(request_id, "Dados do cartão cancelados pelo usuário; nenhum campo foi preenchido.")
            return
        content = answer.get("content")
        if not isinstance(content, dict):
            raise ValueError("o formulário protegido não devolveu conteúdo válido")
        secret_content = content
        _remember_protected_values(content)
        fields = []
        limits = {name: int(definition.get("maxLength") or 0) for name, definition in schema["properties"].items()}
        for field, target, field_type in requested:
            value = content.get(field)
            if not isinstance(value, str) or not value or len(value) > limits[field]:
                raise ValueError(f"o campo protegido {field} está vazio ou é inválido")
            fields.append({"target": target, "name": field, "type": field_type, "value": value})
        _internal_tool_call("browser_fill_form", {"fields": fields})
        _credential_result(
            request_id,
            f"Dados do cartão preenchidos com segurança em {site}. Nenhuma compra ou pagamento foi confirmado e os valores não foram expostos ao Codex.",
        )
    except Exception as exc:
        safe_error = str(exc)
        for value in secret_content.values():
            if isinstance(value, str) and value:
                safe_error = safe_error.replace(value, "••••")
        _credential_result(request_id, f"Não foi possível preencher os dados do cartão: {safe_error}", error=True)
    finally:
        for key in list(secret_content):
            secret_content[key] = ""


def _consume_sse(generation: int, ready: threading.Event) -> None:
    global post_url
    request = urllib.request.Request(SSE_URL, headers={"Accept": "text/event-stream"}, method="GET")
    event_name = ""
    data_lines: list[str] = []
    try:
        with urllib.request.urlopen(request, timeout=3600) as response:
            for raw_line in response:
                if generation != stream_generation:
                    return
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                elif not line:
                    data = "\n".join(data_lines)
                    if event_name == "endpoint" and data:
                        with stream_lock:
                            if generation != stream_generation:
                                return
                            post_url = urllib.parse.urljoin(BASE_URL, data)
                            ready.set()
                    elif data:
                        try:
                            event = json.loads(data)
                        except json.JSONDecodeError:
                            event = None
                        if isinstance(event, dict):
                            _deliver(event)
                    event_name = ""
                    data_lines = []
    except Exception:
        pass
    finally:
        with stream_lock:
            if generation == stream_generation:
                post_url = ""
                ready.set()
        _fail_pending(generation)


def _invalidate_stream() -> None:
    global post_url, stream_generation, stream_thread, stream_ready
    with stream_lock:
        old_generation = stream_generation
        stream_generation += 1
        post_url = ""
        stream_thread = None
        stream_ready = threading.Event()
    _fail_pending(old_generation)


def _ensure_stream(timeout: float = 10.0) -> None:
    global stream_generation, stream_thread, stream_ready
    with stream_lock:
        if post_url and stream_thread and stream_thread.is_alive():
            return
        stream_generation += 1
        generation = stream_generation
        ready = threading.Event()
        stream_ready = ready
        stream_thread = threading.Thread(
            target=_consume_sse,
            args=(generation, ready),
            name="playwright-mcp-sse",
            daemon=True,
        )
        stream_thread.start()
    if not ready.wait(timeout) or not post_url:
        raise BackendUnavailable("o canal SSE do Playwright não ficou pronto")


def _post(message: dict[str, Any]) -> None:
    # A fresh SSE endpoint is a fresh MCP session. Never open one implicitly
    # here: doing so sends tools/call before initialize, losing client roots
    # and other capabilities. forward() must recover the handshake first.
    with stream_lock:
        endpoint = post_url
        connected = bool(endpoint and stream_thread and stream_thread.is_alive())
    if not connected:
        raise BackendUnavailable("a conexão SSE terminou; é necessário reinicializar a sessão MCP")
    request_id = message.get("id")
    with suppressed_lock:
        internal = request_id in suppressed_responses
    track = "id" in message and "method" in message and not internal
    wire_id = None
    outgoing = message
    if track:
        wire_id = WIRE_PREFIX + str(uuid.uuid4())
        outgoing = {**message, "id": wire_id}
        timer = threading.Timer(_request_timeout(message), _expire_pending, args=(wire_id,))
        timer.daemon = True
        # Serialize registration with invalidation; never register against a
        # stream which has already been replaced.
        with stream_lock:
            if endpoint != post_url:
                raise BackendUnavailable("a conexão SSE mudou antes do envio")
            with pending_calls_lock:
                pending_calls[wire_id] = (message, timer, stream_generation)
        timer.start()
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(outgoing, separators=(",", ":")).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
    except Exception as exc:
        if track and _finish_pending(wire_id) is None:
            # A response/deadline/disconnect already completed this call.
            return
        raise BackendUnavailable(str(exc)) from exc


def _safe_to_retry(message: dict[str, Any]) -> bool:
    if message.get("method") != "tools/call":
        return message.get("method") == "tools/list"
    params = message.get("params") or {}
    name = str(params.get("name") or "")
    arguments = params.get("arguments") or {}
    if name == "browser_tabs":
        return arguments.get("action") == "list"
    return name in SAFE_RETRY_TOOLS


def _recover_session() -> None:
    if initialize_message is None:
        raise BackendUnavailable("a inicialização MCP ainda não foi recebida")
    _invalidate_stream()
    _ensure_stream()
    response_id = initialize_message.get("id")
    waiter = threading.Event()
    with suppressed_lock:
        suppressed_responses[response_id] = waiter
    try:
        _post(initialize_message)
        if not waiter.wait(10):
            raise BackendUnavailable("a reinicialização MCP não respondeu")
    finally:
        with suppressed_lock:
            suppressed_responses.pop(response_id, None)
    if initialized_message is not None:
        _post(initialized_message)


def forward(message: dict[str, Any]) -> None:
    global initialize_message, initialized_message, provide_workspace_root
    method = message.get("method")
    if method == "initialize":
        params = dict(message.get("params") or {})
        capabilities = dict(params.get("capabilities") or {})
        # Respect clients with their own roots implementation, including an
        # explicitly empty root list. Only fill a missing capability.
        provide_workspace_root = "roots" not in capabilities and workspace_root != Path(workspace_root.anchor)
        if provide_workspace_root:
            capabilities["roots"] = {"listChanged": False}
            message = {**message, "params": {**params, "capabilities": capabilities}}
        initialize_message = message
    elif method == "notifications/initialized":
        initialized_message = message
    elif method == "tools/list" and "id" in message:
        tool_list_requests.add(message["id"])
    elif method == "tools/call":
        tool_name = str((message.get("params") or {}).get("name") or "")
        if tool_name == CREDENTIAL_TOOL_NAME:
            threading.Thread(target=_handle_credential_call, args=(message,), name="sasocq-credential-fill", daemon=True).start()
            return
        if tool_name == PAYMENT_CARD_TOOL_NAME:
            threading.Thread(target=_handle_payment_card_call, args=(message,), name="sasocq-payment-card-fill", daemon=True).start()
            return
    try:
        if method == "initialize":
            _ensure_stream()
        _post(message)
        return
    except BackendUnavailable as first_error:
        if method == "initialize":
            _invalidate_stream()
            try:
                _ensure_stream()
                _post(message)
            except BackendUnavailable as retry_error:
                emit_error(message, f"Playwright indisponível: {retry_error}")
            return
        try:
            _recover_session()
        except BackendUnavailable as recovery_error:
            emit_error(message, f"Playwright indisponível; autorrecuperação falhou: {recovery_error}")
            return
        if not _safe_to_retry(message):
            emit_error(
                message,
                "A sessão Playwright foi recuperada, mas a operação não foi repetida por segurança; solicite-a novamente.",
            )
            return
        try:
            _post(message)
        except BackendUnavailable as retry_error:
            emit_error(message, f"Playwright indisponível após recuperação: {retry_error}")
            return
        print(f"Playwright MCP recuperado após: {first_error}", file=sys.stderr, flush=True)


def main() -> int:
    for raw_line in sys.stdin:
        try:
            incoming = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if isinstance(incoming, dict):
            forward(incoming)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
