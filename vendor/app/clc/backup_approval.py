"""Device-bound WebAuthn approval for the verified OneDrive retention batch."""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from ._vendor.fido2.server import Fido2Server
from ._vendor.fido2.webauthn import AttestedCredentialData, AuthenticationResponse, RegistrationResponse

ORIGIN = "https://dex.sasocq.com"
DIRECTORY = "/var/lib/sasocq-control/retention"
PLAN = DIRECTORY + "/quota-recovery-plan.json"
PERMIT = DIRECTORY + "/dex-passkey-enrollment.json"
RECEIPT = DIRECTORY + "/quota-recovery-authorization.json"
CHALLENGE_LIFETIME = 180


class ApprovalError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def valid_id(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def validate_plan(value):
    if not isinstance(value, dict) or not isinstance(value.get("manifest"), dict):
        raise ApprovalError("Plano da limpeza indisponível.", 409)
    manifest = value["manifest"]
    ids = manifest.get("candidates")
    protected = manifest.get("protected")
    digest = value.get("manifest_sha256")
    if (manifest.get("kind") != "quota-recovery" or manifest.get("repository") != "clc_onedrive:Codex Sam/Backup"
            or not valid_id(digest) or not isinstance(ids, list) or not ids
            or not isinstance(protected, list)
            or not all(map(valid_id, [*ids, *protected, manifest.get("latest"), manifest.get("recovery_anchor")]))
            or len(ids) != len(set(ids)) or value.get("candidate_count") != len(ids)
            or set(ids) & {*protected, manifest["latest"], manifest["recovery_anchor"]}
            or not hmac.compare_digest(digest, hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest())):
        raise ApprovalError("O lote de limpeza mudou ou contém um ponto protegido.", 409)
    return {"hash": digest, "ids": sorted(ids)}


class BackupApproval:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.server = Fido2Server({"id": "dex.sasocq.com", "name": "Dex SASOCQ"},
                                  attestation="none", verify_origin=lambda origin: origin == ORIGIN)
        self.server.timeout = 120_000
        self.pending = {}

    def connect(self):
        try:
            fd = os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        connection = sqlite3.connect(self.db_path)
        connection.execute("""CREATE TABLE IF NOT EXISTS backup_passkeys (
            identity TEXT NOT NULL, device TEXT NOT NULL, permit TEXT NOT NULL UNIQUE,
            credential BLOB NOT NULL UNIQUE, PRIMARY KEY (identity, device))""")
        return connection

    def credential(self, session):
        with closing(self.connect()) as db:
            row = db.execute("SELECT credential FROM backup_passkeys WHERE identity=? AND device=?",
                             (session.identity, session.device_id)).fetchone()
        return AttestedCredentialData(row[0]) if row else None

    def permits(self, value, session):
        if not isinstance(value, dict) or not valid_id(value.get("id")):
            return False
        expiry = value.get("expires_at")
        if (type(expiry) not in (int, float) or not 0 < expiry - time.time() <= 86400
                or value.get("identity") != session.identity or value.get("device") != session.device_id):
            return False
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM backup_passkeys WHERE permit=?", (value["id"],)).fetchone() is None

    def begin(self, session, plan_hash, *, enroll_permit=None):
        credential = self.credential(session)
        operation = "enroll" if enroll_permit else "approve"
        if enroll_permit:
            if credential or not self.permits(enroll_permit, session):
                raise ApprovalError("Cadastro da chave indisponível para este dispositivo.", 403)
            user = hashlib.sha256(f"{session.identity}\0{session.device_id}".encode()).digest()
            options, state = self.server.register_begin(
                {"id": user, "name": "dex-backup", "displayName": "Aprovação de backup do Dex"},
                user_verification="required", resident_key_requirement="preferred",
            )
        else:
            if not credential:
                raise ApprovalError("Cadastre uma chave de acesso neste dispositivo para aprovar.", 409)
            options, state = self.server.authenticate_begin([credential], user_verification="required")
        now = time.monotonic()
        self.pending = {key: value for key, value in self.pending.items() if now - value[0] < CHALLENGE_LIFETIME}
        if len(self.pending) >= 128 and session.session_id not in self.pending:
            raise ApprovalError("Tente novamente em alguns instantes.", 429)
        ticket = secrets.token_urlsafe(32)
        self.pending[session.session_id] = (now, session.identity, session.device_id,
                                            operation, plan_hash, ticket, state,
                                            enroll_permit["id"] if enroll_permit else None)
        return {"ticket": ticket, **dict(options)}

    def finish(self, session, operation, plan_hash, ticket, response, *, enroll_permit=None):
        pending = self.pending.get(session.session_id)
        if not pending or not re.fullmatch("[A-Za-z0-9_-]{43}", ticket) or not hmac.compare_digest(pending[5], ticket):
            raise ApprovalError("Confirmação expirada. Abra a revisão novamente.", 409)
        self.pending.pop(session.session_id)
        started, identity, device, expected, digest, _, state, permit = pending
        if (time.monotonic() - started >= CHALLENGE_LIFETIME or
                (identity, device, expected, digest) != (session.identity, session.device_id, operation, plan_hash)):
            raise ApprovalError("Sessão ou lote mudou. Abra a revisão novamente.", 409)
        if operation == "enroll" and (
            not self.permits(enroll_permit, session) or enroll_permit["id"] != permit or self.credential(session)
        ):
            raise ApprovalError("Autorização de cadastro expirada ou utilizada.", 403)
        try:
            if operation == "enroll":
                result = RegistrationResponse.from_dict(response)
                if result.response.client_data.cross_origin:
                    raise ValueError("cross-origin registration")
                data = self.server.register_complete(state, result).credential_data
                if data is None or not hmac.compare_digest(data.credential_id, result.raw_id):
                    raise ValueError("credential identifier mismatch")
            else:
                result = AuthenticationResponse.from_dict(response)
                if result.response.client_data.cross_origin:
                    raise ValueError("cross-origin assertion")
                credential = self.credential(session)
                if credential is None:
                    raise ValueError("credential missing")
                self.server.authenticate_complete(state, [credential], result)
        except (KeyError, TypeError, ValueError, IndexError, OverflowError) as exc:
            raise ApprovalError("O Dex não conseguiu verificar a chave de acesso.", 403) from exc
        if operation == "enroll":
            try:
                with closing(self.connect()) as db, db:
                    db.execute("INSERT INTO backup_passkeys VALUES (?, ?, ?, ?)",
                               (session.identity, session.device_id, permit, bytes(data)))
            except sqlite3.IntegrityError as exc:
                raise ApprovalError("O cadastro da chave já foi utilizado.", 409) from exc
