"""Read-only broker availability inside the EXISTING Authority EX transaction."""
import json,socket,struct,time,uuid
from pathlib import Path
from .android_client_diagnostic import record

def broker_acquisition_available():
    started=time.monotonic()
    deadline=started+1.
    stage="prepare";category="client";available=None
    request_id=uuid.uuid4().hex
    try:boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except Exception:
        try:record(stage,category,time.monotonic()-started,request_id,available)
        except Exception:pass
        raise
    def budget(sock):
        remaining=deadline-time.monotonic()
        if remaining<=0:raise TimeoutError("broker_admission_deadline")
        sock.settimeout(remaining)
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            stage="connect"
            budget(sock);sock.connect("/run/sasocq-control/broker.sock")
            stage="peer"
            pid,uid,gid=struct.unpack("3i",sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid!=0 or pid<=0:raise ValueError("broker_peer_not_root")
            stage="send"
            budget(sock)
            sock.sendall(json.dumps({"action":"broker.runtime_availability","request_id":request_id}).encode()+b"\n")
            stage="receive"
            data=bytearray()
            while b"\n" not in data:
                budget(sock);part=sock.recv(4097-len(data))
                if not part:raise ValueError("broker_admission_eof")
                data.extend(part)
                if len(data)>4096:raise ValueError("broker_admission_size")
            budget(sock)
            stage="frame"
            raw,trailing=bytes(data).split(b"\n",1)
            if trailing:raise ValueError("broker_admission_extra")
            stage="json"
            value=json.loads(raw)
            stage="schema"
            if type(value) is not dict or set(value)!={"ok","result"} or value["ok"] is not True:raise ValueError()
            result=value["result"]
            if type(result) is not dict or set(result)!={"schema","request_id","boot_id","available"}:raise ValueError()
            if type(result["schema"]) is not int or result["schema"]!=1 or result["request_id"]!=request_id or result["boot_id"]!=boot or type(result["available"]) is not bool:raise ValueError()
            available=result["available"]
            stage="complete";category="success"
            return available
    except (OSError,ValueError,TypeError,KeyError) as exc:
        category=("timeout" if isinstance(exc,TimeoutError) else
                  "eof" if str(exc)=="broker_admission_eof" else
                  "frame" if str(exc) in {"broker_admission_size","broker_admission_extra"} else
                  "peer" if stage=="peer" else
                  "schema" if stage in {"json","schema"} else
                  "socket" if isinstance(exc,OSError) else "client")
        raise ValueError("broker_acquisition_unconfirmed") from None

    finally:
        try:record(stage,category,time.monotonic()-started,request_id,available)
        except Exception:pass
