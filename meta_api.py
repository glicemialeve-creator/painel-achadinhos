#!/usr/bin/env python3
"""Ponte de credencial do coletor (versao GitHub Actions).

Le o token da Meta da variavel de ambiente META_TOKEN (guardada como
segredo lacrado do repositorio) e chama a Graph API. O token nunca
aparece em codigo nem em log.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://graph.facebook.com"


def get(path: str, params: dict | None = None) -> dict:
    token = os.environ.get("META_TOKEN", "").strip()
    if not token:
        raise RuntimeError("META_TOKEN nao configurado")
    p = "/" + str(path).lstrip("/")
    if not p[1:2] == "v" or not p[2:3].isdigit():
        p = "/v21.0" + p
    q = dict(params or {})
    q["access_token"] = token
    url = BASE + p + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        corpo = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Graph API HTTP {e.code}: {corpo}") from None
