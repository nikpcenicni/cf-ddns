"""Persistence for records managed from the web UI.

Backends:
  file        JSON file in DATA_DIR (mount a volume to keep it across restarts)
  kubernetes  a ConfigMap in the pod's namespace (no volume needed; needs a Role)
  memory      nothing persisted (lost on restart)
"""

from __future__ import annotations

import copy
import json
import logging
import os
import ssl
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("cf-ddns")

EMPTY = {"version": 1, "records": []}


class StoreError(Exception):
    pass


def _normalise(data) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("records", []), list):
        raise StoreError("stored data is not in the expected format")
    out = copy.deepcopy(EMPTY)
    out.update(data)
    return out


class MemoryStore:
    kind = "memory"
    persistent = False

    def __init__(self):
        self._data = copy.deepcopy(EMPTY)

    def describe(self) -> str:
        return "memory (not persisted)"

    def load(self) -> dict:
        return copy.deepcopy(self._data)

    def save(self, data: dict) -> None:
        self._data = copy.deepcopy(data)


class FileStore:
    kind = "file"
    persistent = True

    def __init__(self, directory: str, filename: str = "records.json"):
        self.path = os.path.join(directory, filename)
        self._lock = threading.Lock()

    def describe(self) -> str:
        return f"file {self.path}"

    def load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as fh:
                return _normalise(json.load(fh))
        except FileNotFoundError:
            return copy.deepcopy(EMPTY)
        except (OSError, ValueError) as exc:
            raise StoreError(f"cannot read {self.path}: {exc}") from None

    def save(self, data: dict) -> None:
        directory = os.path.dirname(self.path) or "."
        with self._lock:
            try:
                os.makedirs(directory, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=".records-", dir=directory)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, sort_keys=True)
                    fh.write("\n")
                os.replace(tmp, self.path)
            except OSError as exc:
                raise StoreError(f"cannot write {self.path}: {exc}") from None

    def check_writable(self) -> None:
        self.save(self.load())


class KubernetesStore:
    """Stores the data as JSON under one key of a ConfigMap, via the in-cluster API."""

    kind = "kubernetes"
    persistent = True
    SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

    def __init__(
        self,
        name: str,
        namespace: str | None = None,
        key: str = "records.json",
        api_url: str | None = None,
        token_path: str | None = None,
        ca_path: str | None = None,
        timeout: int = 10,
    ):
        self.name = name
        self.key = key
        self.timeout = timeout
        self.token_path = token_path or os.path.join(self.SA_DIR, "token")
        if namespace is None:
            try:
                with open(os.path.join(self.SA_DIR, "namespace"), encoding="utf-8") as fh:
                    namespace = fh.read().strip()
            except OSError:
                raise StoreError(
                    "STORAGE_BACKEND=kubernetes but not running in a pod with a service account token "
                    "(set automountServiceAccountToken: true, or set STORAGE_NAMESPACE)"
                ) from None
        self.namespace = namespace
        if api_url is None:
            host = os.environ.get("KUBERNETES_SERVICE_HOST")
            port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
            if not host:
                raise StoreError("STORAGE_BACKEND=kubernetes but KUBERNETES_SERVICE_HOST is not set")
            if ":" in host:
                host = f"[{host}]"
            api_url = f"https://{host}:{port}"
        self.api_url = api_url.rstrip("/")
        ctx = ssl.create_default_context(cafile=ca_path or os.path.join(self.SA_DIR, "ca.crt")) if self.api_url.startswith("https") else None
        handlers = [urllib.request.ProxyHandler({})]  # never send cluster traffic through HTTP(S)_PROXY
        if ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        self._opener = urllib.request.build_opener(*handlers)
        self._lock = threading.Lock()

    def describe(self) -> str:
        return f"ConfigMap {self.namespace}/{self.name}"

    @property
    def _path(self) -> str:
        return f"/api/v1/namespaces/{urllib.parse.quote(self.namespace)}/configmaps"

    def _request(self, method: str, path: str, body: dict | None = None, content_type: str = "application/json"):
        try:
            with open(self.token_path, encoding="utf-8") as fh:  # re-read: bound tokens rotate
                token = fh.read().strip()
        except OSError as exc:
            raise StoreError(f"cannot read service account token: {exc}") from None
        req = urllib.request.Request(
            self.api_url + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": content_type},
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return 404, None
            detail = ""
            try:
                detail = json.loads(exc.read()).get("message", "")
            except Exception:
                pass
            raise StoreError(f"Kubernetes API {method} {path}: HTTP {exc.code} {detail}".strip()) from None
        except (urllib.error.URLError, OSError) as exc:
            raise StoreError(f"Kubernetes API {method} {path}: {exc}") from None

    def load(self) -> dict:
        status, obj = self._request("GET", f"{self._path}/{urllib.parse.quote(self.name)}")
        if status == 404:
            return copy.deepcopy(EMPTY)
        raw = (obj.get("data") or {}).get(self.key)
        if not raw:
            return copy.deepcopy(EMPTY)
        try:
            return _normalise(json.loads(raw))
        except ValueError as exc:
            raise StoreError(f"{self.describe()} key {self.key} is not valid JSON: {exc}") from None

    def save(self, data: dict) -> None:
        payload = json.dumps(data, indent=2, sort_keys=True)
        with self._lock:
            status, _ = self._request(
                "PATCH",
                f"{self._path}/{urllib.parse.quote(self.name)}",
                {"data": {self.key: payload}},
                content_type="application/merge-patch+json",
            )
            if status == 404:
                self._request(
                    "POST",
                    self._path,
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "metadata": {
                            "name": self.name,
                            "labels": {"app.kubernetes.io/name": "cf-ddns", "app.kubernetes.io/managed-by": "cf-ddns"},
                        },
                        "data": {self.key: payload},
                    },
                )

    def check_writable(self) -> None:
        self.load()
