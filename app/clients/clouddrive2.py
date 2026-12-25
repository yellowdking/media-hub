"""CloudDrive2 pure-Python gRPC-Web client for verifying cloud upload completion."""

from __future__ import annotations

import posixpath
import struct
import time
import urllib.parse
from typing import Any

import httpx


class CloudDrive2Error(RuntimeError):
    """Raised when CloudDrive2 gRPC-Web returns an unexpected error."""

    def __init__(self, message: str, grpc_status: int | None = None) -> None:
        super().__init__(message)
        self.grpc_status = grpc_status


def _encode_varint(value: int) -> bytes:
    n = int(value)
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _encode_str(field_no: int, text: str) -> bytes:
    data = text.encode("utf-8")
    return _encode_varint((field_no << 3) | 2) + _encode_varint(len(data)) + data


def _encode_bool(field_no: int, val: bool) -> bytes:
    return _encode_varint((field_no << 3) | 0) + _encode_varint(1 if val else 0)


def _decode_proto_fields(buf: bytes) -> list[tuple[int, str, Any]]:
    pos = 0
    fields: list[tuple[int, str, Any]] = []
    n = len(buf)
    while pos < n:
        key, shift = 0, 0
        while pos < n:
            b = buf[pos]
            pos += 1
            key |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        fno, wire = key >> 3, key & 7
        if wire == 0:
            val, shift = 0, 0
            while pos < n:
                b = buf[pos]
                pos += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            fields.append((fno, "varint", val))
        elif wire == 2:
            ln, shift = 0, 0
            while pos < n:
                b = buf[pos]
                pos += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            fields.append((fno, "bytes", buf[pos : pos + ln]))
            pos += ln
        elif wire == 1:
            fields.append((fno, "f64", buf[pos : pos + 8]))
            pos += 8
        elif wire == 5:
            fields.append((fno, "f32", buf[pos : pos + 4]))
            pos += 4
        else:
            break
    return fields


def parse_grpc_web_response(raw: bytes, headers: dict[str, str] | None = None) -> tuple[list[bytes], int, str]:
    pos = 0
    msgs: list[bytes] = []
    hdrs_lower = {k.lower(): v for k, v in (headers or {}).items()}
    grpc_status = int(hdrs_lower.get("grpc-status", "0") or "0")
    grpc_msg = urllib.parse.unquote(hdrs_lower.get("grpc-message", "") or "")

    while pos + 5 <= len(raw):
        flag = raw[pos]
        ln = struct.unpack(">I", raw[pos + 1 : pos + 5])[0]
        pos += 5
        chunk = raw[pos : pos + ln]
        pos += ln
        if flag & 0x80:
            trailer_txt = chunk.decode("utf-8", errors="replace")
            for line in trailer_txt.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                kl = k.strip().lower()
                if kl == "grpc-status" and v.strip().isdigit():
                    grpc_status = int(v.strip())
                elif kl == "grpc-message":
                    grpc_msg = urllib.parse.unquote(v.strip())
        else:
            msgs.append(chunk)
    return msgs, grpc_status, grpc_msg


def parse_cloud_file(buf: bytes) -> dict[str, Any]:
    info: dict[str, Any] = {
        "id": "",
        "name": "",
        "full_path": "",
        "size": 0,
        "file_type": 0,
        "is_dir": True,
        "cloud_api": "",
    }
    for fno, wire, val in _decode_proto_fields(buf):
        if fno == 1 and wire == "bytes":
            info["id"] = val.decode("utf-8", errors="replace")
        elif fno == 2 and wire == "bytes":
            info["name"] = val.decode("utf-8", errors="replace")
        elif fno == 3 and wire == "bytes":
            info["full_path"] = val.decode("utf-8", errors="replace")
        elif fno == 4 and wire == "varint":
            info["size"] = int(val)
        elif fno == 5 and wire == "varint":
            info["file_type"] = int(val)
            info["is_dir"] = int(val) == 0
        elif fno == 9 and wire == "bytes":
            for sfno, swire, sval in _decode_proto_fields(val):
                if sfno == 1 and swire == "bytes":
                    info["cloud_api"] = sval.decode("utf-8", errors="replace")
    return info


class CloudDrive2Client:
    """Read-only CloudDrive2 gRPC-Web client for verifying cloud file existence & size."""

    SERVICE = "clouddrive.CloudDriveFileSrv"

    def __init__(self, url: str, api_token: str, timeout: float = 12.0) -> None:
        self.url = url.strip().rstrip("/")
        self.api_token = api_token.strip()
        self.timeout = timeout

    def _call(self, method: str, payload: bytes = b"") -> list[bytes]:
        if not self.url:
            raise CloudDrive2Error("未配置 CloudDrive2 地址")
        if not self.api_token:
            raise CloudDrive2Error("未配置 CloudDrive2 API Token")
        frame = b"\x00" + struct.pack(">I", len(payload)) + payload
        headers = {
            "Content-Type": "application/grpc-web+proto",
            "x-grpc-web": "1",
            "Authorization": f"Bearer {self.api_token}",
        }
        with httpx.Client(timeout=self.timeout, trust_env=False) as client:
            resp = client.post(f"{self.url}/{self.SERVICE}/{method}", content=frame, headers=headers)
            resp.raise_for_status()
            msgs, grpc_status, grpc_msg = parse_grpc_web_response(resp.content, dict(resp.headers))
        if grpc_status != 0:
            raise CloudDrive2Error(grpc_msg or f"gRPC status {grpc_status}", grpc_status=grpc_status)
        return msgs

    def ping(self) -> tuple[bool, int, str]:
        start = time.monotonic()
        try:
            self._call("GetSystemInfo")
            ms = int((time.monotonic() - start) * 1000)
            return True, ms, "已连通"
        except Exception as exc:
            return False, 0, str(exc)

    def find_file_by_path(self, cloud_path: str) -> dict[str, Any] | None:
        try:
            msgs = self._call("FindFileByPath", _encode_str(1, cloud_path))
        except CloudDrive2Error as exc:
            if exc.grpc_status == 5:
                return None
            raise
        if not msgs:
            return None
        return parse_cloud_file(msgs[0])

    def delete_file(self, cloud_path: str) -> tuple[bool, str]:
        """Move a cloud file or directory to recycle bin via CloudDrive2 DeleteFile RPC."""
        norm_path = "/" + (cloud_path or "").replace("\\", "/").strip("/")
        if norm_path == "/":
            raise CloudDrive2Error("禁止删除网盘根目录")
        try:
            msgs = self._call("DeleteFile", _encode_str(1, norm_path))
        except CloudDrive2Error as exc:
            if exc.grpc_status == 5:
                return True, "目标已不存在"
            raise
        if not msgs:
            return True, "已删除"
        success = True
        err_msg = ""
        for fno, wire, val in _decode_proto_fields(msgs[0]):
            if fno == 1 and wire == "varint":
                success = bool(val)
            elif fno == 2 and wire == "bytes":
                err_msg = val.decode("utf-8", errors="replace").strip()
        if success:
            return True, err_msg or "已删除"
        return False, err_msg or "删除失败"

    def list_sub_files(self, cloud_dir: str, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        payload = _encode_str(1, cloud_dir)
        if force_refresh:
            payload += _encode_bool(2, True)
        try:
            msgs = self._call("GetSubFiles", payload)
        except CloudDrive2Error as exc:
            if exc.grpc_status == 5:
                return []
            raise

        items: list[dict[str, Any]] = []
        for msg in msgs:
            for fno, wire, val in _decode_proto_fields(msg):
                if fno == 1 and wire == "bytes":
                    items.append(parse_cloud_file(val))
        return items

    def list_backups(self, *, raise_on_error: bool = False) -> list[dict[str, Any]]:
        """Read configured backup pairs (supports 3-level BackupStatusList and legacy 1-level format)."""
        try:
            msgs = self._call("BackupGetAll")
        except CloudDrive2Error:
            if raise_on_error:
                raise
            return []

        backups: list[dict[str, Any]] = []
        for msg in msgs:
            for _, wire, val in _decode_proto_fields(msg):
                if wire != "bytes":
                    continue
                sub_fields = _decode_proto_fields(val)
                f1_bytes = next((sv for sf, sw, sv in sub_fields if sf == 1 and sw == "bytes"), b"")
                f2_bytes = next((sv for sf, sw, sv in sub_fields if sf == 2 and sw == "bytes"), b"")
                b_status = next((int(sv) for sf, sw, sv in sub_fields if sf == 4 and sw == "varint"), 1)

                # Legacy flat 1-level test payload: f1=source_path str, f2=dest_path str
                if f1_bytes and f2_bytes and f1_bytes.startswith(b"/"):
                    src_p = f1_bytes.decode("utf-8", errors="replace").strip()
                    dst_p = f2_bytes.decode("utf-8", errors="replace").strip()
                    if src_p and dst_p:
                        backups.append({"source_path": src_p, "dest_path": dst_p, "status": b_status, "last_finish_ts": 0})
                    continue

                # Real CloudDrive2 BackupStatusList: BackupStatus.f1 = Backup bytes
                if not f1_bytes:
                    continue
                inner_fields = _decode_proto_fields(f1_bytes)
                src_path = next(
                    (iv.decode("utf-8", errors="replace").strip() for ifno, iwire, iv in inner_fields if ifno == 1 and iwire == "bytes"),
                    "",
                )
                if not src_path:
                    continue
                for ifno, iwire, iv in inner_fields:
                    if ifno != 2 or iwire != "bytes":
                        continue
                    dst_path = ""
                    is_enabled = True
                    last_ts = 0
                    for dfno, dwire, dv in _decode_proto_fields(iv):
                        if dfno == 1 and dwire == "bytes":
                            dst_path = dv.decode("utf-8", errors="replace").strip()
                        elif dfno == 2 and dwire == "varint":
                            is_enabled = bool(dv)
                        elif dfno == 3 and dwire == "bytes":
                            for tfno, twire, tv in _decode_proto_fields(dv):
                                if tfno == 1 and twire == "varint":
                                    last_ts = int(tv)
                    if dst_path and is_enabled:
                        backups.append(
                            {
                                "source_path": src_path,
                                "dest_path": dst_path,
                                "status": b_status,
                                "last_finish_ts": last_ts,
                            }
                        )
        return backups

    def list_upload_tasks(self, *, raise_on_error: bool = False) -> list[str]:
        """Read local CD2 active/pending upload file paths (0 cloud calls)."""
        try:
            msgs = self._call("GetUploadFileList", _encode_bool(1, True))
        except CloudDrive2Error:
            if raise_on_error:
                raise
            return []

        texts: list[str] = []

        def _collect_strings(buf: bytes, depth: int = 0) -> None:
            for _, wire, val in _decode_proto_fields(buf):
                if wire != "bytes" or not val:
                    continue
                if depth < 2 and val[0] in (0x08, 0x0A, 0x10, 0x12, 0x1A, 0x22):
                    try:
                        sub = _decode_proto_fields(val)
                        if sub and any(sw == "bytes" for _, sw, _ in sub):
                            _collect_strings(val, depth + 1)
                            continue
                    except Exception:
                        pass
                try:
                    txt = val.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if txt and not any(ord(ch) < 32 for ch in txt) and ("/" in txt or "." in txt):
                    texts.append(txt.replace("\\", "/"))

        for msg in msgs:
            _collect_strings(msg, 0)
        return list(dict.fromkeys(texts))

    def discover_cloud_folders(self) -> dict[str, Any]:
        """Discover cloud storage roots and their first-level subdirectories."""
        roots = self.list_sub_files("/")
        dir_roots = [r for r in roots if r.get("is_dir") and r.get("full_path")]
        if any(r.get("cloud_api") for r in dir_roots):
            cloud_roots = [r for r in dir_roots if (r.get("cloud_api") or "").lower() != "localfsapi"]
        else:
            cloud_roots = dir_roots

        root_paths = [str(r["full_path"]).rstrip("/") or "/" for r in cloud_roots]
        dirs: set[str] = set(root_paths)
        for root_path in root_paths:
            try:
                children = self.list_sub_files(root_path)
            except Exception:
                continue
            for child in children:
                cname = str(child.get("name") or "")
                cpath = str(child.get("full_path") or "")
                if child.get("is_dir") and cpath and not cname.startswith("[Search]"):
                    dirs.add(cpath.rstrip("/") or "/")

        return {
            "cloud_roots": sorted(set(root_paths)),
            "cloud_dirs": sorted(dirs),
        }

    def verify_file_uploaded(
        self,
        cloud_path: str,
        expected_size: int,
        *,
        dir_cache: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        norm_path = "/" + cloud_path.lstrip("/")
        if expected_size <= 0:
            return {
                "verified": False,
                "cloud_path": norm_path,
                "cloud_size": 0,
                "expected_size": expected_size,
                "reason": "本地文件大小为 0",
            }

        parent_dir = posixpath.dirname(norm_path) or "/"
        target_name = posixpath.basename(norm_path)
        if dir_cache is not None and parent_dir in dir_cache:
            siblings = dir_cache[parent_dir]
            match = next((x for x in siblings if x.get("name") == target_name and not x.get("is_dir")), None)
        else:
            match = self.find_file_by_path(norm_path)
            if match and match.get("is_dir"):
                match = None

        if match and int(match.get("size") or 0) == expected_size:
            return {
                "verified": True,
                "cloud_path": norm_path,
                "cloud_size": int(match["size"]),
                "expected_size": expected_size,
                "reason": "已秒传完成",
            }

        if match:
            return {
                "verified": False,
                "cloud_path": norm_path,
                "cloud_size": int(match.get("size") or 0),
                "expected_size": expected_size,
                "reason": f"云端大小不匹配 ({match.get('size', 0)} != {expected_size})",
            }
        return {
            "verified": False,
            "cloud_path": norm_path,
            "cloud_size": 0,
            "expected_size": expected_size,
            "reason": "网盘未找到该文件",
        }

    def find_uploaded_in_dirs(
        self,
        rel_file: str,
        expected_size: int,
        candidate_dirs: list[str],
        *,
        save_path: str = "",
        dir_cache: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Locate and verify an uploaded file across candidate cloud directories without manual mapping."""
        if expected_size <= 0:
            return {
                "verified": False,
                "cloud_path": "",
                "cloud_size": 0,
                "expected_size": expected_size,
                "reason": "本地文件大小为 0",
                "matched_cloud_dir": "",
            }

        norm_rel = (rel_file or "").replace("\\", "/").lstrip("/")
        norm_save = (save_path or "").replace("\\", "/").rstrip("/")
        has_sub = "/" in norm_rel
        top_dir = norm_rel.split("/", 1)[0] if has_sub else ""
        save_base = posixpath.basename(norm_save) if norm_save else ""

        for raw_dir in candidate_dirs:
            cdir = "/" + (raw_dir or "").replace("\\", "/").strip("/")
            if cdir == "/" or posixpath.basename(cdir).startswith("[Search]"):
                continue
            if dir_cache is not None and cdir in dir_cache:
                entries = dir_cache[cdir]
            else:
                try:
                    entries = self.list_sub_files(cdir, force_refresh=False)
                except Exception:
                    if dir_cache is not None:
                        dir_cache[cdir] = []
                    continue
                if dir_cache is not None:
                    dir_cache[cdir] = entries

            dir_names = {e.get("name") for e in entries if e.get("is_dir") and e.get("name")}
            if has_sub and top_dir in dir_names:
                res = self.verify_file_uploaded(f"{cdir}/{norm_rel}", expected_size, dir_cache=dir_cache)
                if res.get("verified"):
                    return {**res, "matched_cloud_dir": cdir}

            if save_base and save_base != top_dir and save_base in dir_names:
                res = self.verify_file_uploaded(f"{cdir}/{save_base}/{norm_rel}", expected_size, dir_cache=dir_cache)
                if res.get("verified"):
                    return {**res, "matched_cloud_dir": cdir}

            if not has_sub:
                match = next(
                    (
                        x
                        for x in entries
                        if x.get("name") == norm_rel
                        and not x.get("is_dir")
                        and int(x.get("size") or 0) == expected_size
                    ),
                    None,
                )
                if match:
                    return {
                        "verified": True,
                        "cloud_path": f"{cdir}/{norm_rel}",
                        "cloud_size": expected_size,
                        "expected_size": expected_size,
                        "reason": "已秒传完成",
                        "matched_cloud_dir": cdir,
                    }

        return {
            "verified": False,
            "cloud_path": "",
            "cloud_size": 0,
            "expected_size": expected_size,
            "reason": "网盘未找到该文件",
            "matched_cloud_dir": "",
        }
