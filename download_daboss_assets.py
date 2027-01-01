#!/usr/bin/env python3
"""
Download every asset listed in Prodigy.Assets, plus direct asset URLs and
CDN-relative file paths referenced elsewhere in game.min.js. Newer clients
also create player, outfit, and single-image assets from game-data.json, so the
script resolves that catalog and expands its asset metadata before downloading.
Files are mirrored using the paths the client builds at runtime.

The asset table lives in <version>/js/game.min.js:

    GameConstants.Build.ASSETS_LOCATION = "https://cdn.prodigygame.com/game/assets/"
    Prodigy.Assets = function() {
        var a = "images/player/reduced/outfits/male/", ...;
        this._assets = { "boss-12": { type: "atlas", base: x, key: "boss-skywatch", v: "1" }, ... };
    }

Prodigy.Loader sets Phaser's loader baseURL to ASSETS_LOCATION, then appends
relative paths:

    atlas        <base><key>/<v>/<key>.png|.json
    sprite       <base><url>
    spritesheet  <base><url>
    json         <base><url>
    sfx / bgm    v1/audio/<id>/<v>/<id>.ogg|.mp3
    spine        v1/spine/<id>/<v>/<id>.json

A few entries use an absolute `base` (the login atlas points at jsDelivr); those
are fetched from their absolute URL but still written under the matching
images/... path, so the result is a drop-in replacement for the CDN root.
Relative asset paths are downloaded from the Prodigy CDN by default; use
`--base` to override it.

Examples:
    ./download_daboss_assets.py
    ./download_daboss_assets.py --version auto
    ./download_daboss_assets.py --version 1-39-0
    ./download_daboss_assets.py --version 4-10-0
    ./download_daboss_assets.py --dry-run --list-files
    ./download_daboss_assets.py --types atlas,json --jobs 16
    ./download_daboss_assets.py --skip-existing
    ./download_daboss_assets.py --environment staging
    ./download_daboss_assets.py --data-url https://example/game/data.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import posixpath
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except ImportError:  # pragma: no cover
    sys.exit("error: this script needs 'requests' (pip install requests)")

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_VERSION = "auto"
DEFAULT_ASSETS_LOCATION = "https://cdn.prodigygame.com/game/assets/"

ASSET_TYPES = {
    "atlas",
    "bitmapFont",
    "image",
    "json",
    "images",
    "local",
    "localAtlas",
    "script",
    "singleImage",
    "sprite",
    "spritesheet",
    "sfx",
    "bgm",
    "audio",
    "spine",
    "tileset",
    "tiledMap",
    "streamedMap",
    "tileset-data",
    "tilesetdata",
}
ASSET_FILE_EXTENSIONS = {
    ".atlas",
    ".avif",
    ".bin",
    ".css",
    ".fnt",
    ".gif",
    ".jpeg",
    ".jpg",
    ".js",
    ".json",
    ".mp3",
    ".mp4",
    ".ogg",
    ".png",
    ".svg",
    ".ttf",
    ".wav",
    ".webp",
    ".webm",
    ".woff",
    ".woff2",
    ".xml",
}
ASSET_PATH_PREFIXES = ("audio/", "fonts/", "images/", "v1/")


# --------------------------------------------------------------------------- #
# Minimal JS literal parsing (the table is regular enough for this)
# --------------------------------------------------------------------------- #

def _find_matching_brace(text: str, open_idx: int) -> int:
    """Return the index of the '}' matching text[open_idx], skipping strings/comments."""
    depth = 0
    i = open_idx
    quote = None
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "\"'`":
            quote = ch
            i += 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i)
            i = n if j < 0 else j + 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("unbalanced braces")


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"(?m)^\s*//.*$", "", text)
    return text


def _js_string_literal(expr: str) -> str | None:
    """Evaluate a JS expression that is only concatenated double-quoted strings."""
    expr = expr.strip()
    if re.sub(r'"(?:[^"\\]|\\.)*"|\+|\s', "", expr):
        return None
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', expr)
    if not parts:
        return None
    out = []
    for p in parts:
        # Decode the same escapes JSON knows about (\", \\, \n, \uXXXX, ...).
        out.append(json.loads(f'"{p}"'))
    return "".join(out)


def _resolve_value(raw: str, variables: dict[str, str], depth: int = 0) -> str | None:
    raw = raw.strip()
    if not raw:
        return None
    literal = _js_string_literal(raw)
    if literal is not None:
        return literal
    if re.fullmatch(r"-?\d+(?:\.\d+)?", raw):
        return raw
    if depth < 8 and raw == "window.location.href":
        return ""
    if depth < 8:
        token = r'(?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*|"(?:[^"\\]|\\.)*"'
        if re.fullmatch(rf"(?:{token})(?:\s*\+\s*(?:{token}))*", raw):
            values = []
            for part in re.split(r"\s*\+\s*", raw):
                literal = _js_string_literal(part)
                if literal is not None:
                    values.append(literal)
                    continue
                name = part.rsplit(".", 1)[-1]
                value = variables.get(part, variables.get(name))
                if value is None:
                    return None
                values.append(value)
            return "".join(values)
    return None


def _asset_table(text: str) -> tuple[int, int] | None:
    candidates: list[tuple[int, int, int]] = []
    direct = list(re.finditer(r"this\.(?:_assets|assets)\s*=\s*\{", text))
    assignments = direct or list(
        re.finditer(
            r'\b[A-Za-z_$][\w$]*\s*=\s*(?P<open>\{)\s*'
            r'(?:"(?:[^"\\]|\\.)*"|[A-Za-z_$][\w$]*)\s*:\s*\{',
            text,
        )
    )
    for match in assignments:
        open_idx = match.end() - 1 if direct else match.start("open")
        try:
            close_idx = _find_matching_brace(text, open_idx)
        except ValueError:
            continue
        table = text[open_idx : close_idx + 1]
        score = len(re.findall(r'\btype\s*:\s*["\']', table))
        if score >= (1 if direct else 2):
            candidates.append((score, open_idx, close_idx))
    if not candidates:
        return None
    _, open_idx, close_idx = max(candidates)
    return open_idx, close_idx


def _game_data_config(js_path: Path, src: str) -> tuple[str | None, str | None]:
    path_match = re.search(r'\bgameDataPath\s*(?:=|:)\s*"([^"]+)"', src)
    version_match = re.search(
        r'\bgameDataVersion\s*(?:=|:)\s*(?:"([^"]+)"|(\d+))', src
    )
    data_path = path_match.group(1) if path_match else None
    data_version = (
        version_match.group(1) or version_match.group(2)
        if version_match
        else None
    )

    config_path = js_path.parent.parent / "assets" / "data" / "prodigy-game.json"
    if config_path.is_file() and (not data_path or not data_version):
        config = json.loads(config_path.read_text(encoding="utf-8"))
        values = {
            item.get("name"): item.get("value")
            for item in config
            if isinstance(item, dict)
        }
        data_path = data_path or values.get("gameDataPath")
        data_version = data_version or values.get("gameDataVersion")
    return data_path, str(data_version) if data_version is not None else None


def _local_game_data_url(js_path: Path) -> str | None:
    version_dir = js_path.parent.parent
    candidates = sorted(
        (version_dir / "assets" / "data" / "production").glob("*/data.json"),
        key=lambda p: int(p.parent.name) if p.parent.name.isdigit() else -1,
        reverse=True,
    )
    if candidates:
        return str(candidates[0].resolve())
    return None


def _asset_folder(src: str, entries: dict[str, dict]) -> str:
    match = re.search(r"\bASSET_FOLDER\s*(?:=|:)\s*[\"']([^\"']+)[\"']", src)
    if match:
        return match.group(1).strip("/")

    runtime_root = re.search(
        r'["\'](v1(?:_cache)?)/(?:atlases|audio|bitmap-fonts|single-images|spine)/',
        src,
    )
    if runtime_root:
        return runtime_root.group(1)

    roots = [
        fields["base"].strip("/").split("/", 1)[0]
        for fields in entries.values()
        if fields.get("base", "").strip("/")
    ]
    return max(roots, key=roots.count) if roots else "v1"


def _game_data_values(config: object) -> dict[str, str]:
    if not isinstance(config, list):
        return {}
    return {
        item["name"]: str(item["value"])
        for item in config
        if isinstance(item, dict)
        and item.get("name") in {"gameDataPath", "gameDataVersion"}
        and item.get("value") is not None
    }


def _get_json(url: str) -> object:
    path = Path(url)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    with _session().get(url, timeout=(15, 90)) as response:
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code} for {url}")
        return response.json()


def _runtime_game_data_url(
    js_path: Path,
    src: str,
    entries: dict[str, dict],
    environment: str,
    data_url: str | None,
) -> str | None:
    if data_url:
        return data_url
    local_url = _local_game_data_url(js_path)
    if local_url:
        return local_url

    for asset_id, fields in entries.items():
        if asset_id not in {"game-data", "gameData"}:
            continue
        full_url = fields.get("fullURL", "")
        if "/game/items/" in full_url:
            return full_url.rstrip("/") + f"/{environment}/items.json"

    for asset_id, fields in entries.items():
        if asset_id in {"game-data", "gameData"} and fields.get("fullURL"):
            full_url = fields["fullURL"]
            if not (
                environment == "production"
                and "staging" in full_url
            ):
                return full_url

    data_path, data_version = _game_data_config(js_path, src)
    if not data_path and not re.search(
        r"\bgetDataURI\s*(?:=|:)", src
    ):
        return None
    fallback_data_config = bool(
        data_path
        and environment == "production"
        and "staging" in data_path
        and not data_version
    )
    if not data_path or fallback_data_config:
        config_url = (
            f"https://cdn.prodigygame.com/flags/{environment}/prodigy-game.json"
        )
        values = _game_data_values(_get_json(config_url))
        data_path = values.get("gameDataPath") or data_path
        data_version = data_version or values.get("gameDataVersion")
    if not data_path:
        return None

    method = re.search(
        r"(?:getDataURI\s*=\s*function|getDataURI\s*:\s*function|"
        r"prototype\.getDataURI\s*=\s*function)"
        r"[^{}]*\{(?P<body>[^{}]{0,800})\}",
        src,
    )
    method_text = method.group("body") if method else ""
    uri_helper = re.search(
        r"(?:getURI\s*=\s*function|getURI\s*:\s*function|"
        r"[\w$]+\.getURI\s*=\s*function)"
        r"[^{}]*\{(?P<body>[^{}]{0,800})\}",
        src,
    )
    helper_text = uri_helper.group("body") if uri_helper else ""
    path = data_path.rstrip("/") + "/"
    if not data_version:
        return path + "data.json"

    if ".json?v=" in helper_text or re.search(
        r'\.json["\']?\s*\+\s*["\']\?v=', helper_text
    ):
        return f"{path}data.json?v={data_version}"

    versioned_path = bool(
        re.search(r"gameDataVersion|GameDataVersion", method_text)
        and "data.json" in method_text
    )
    if versioned_path and not path.rstrip("/").endswith("/" + data_version):
        path += data_version.strip("/") + "/"
    return path + "data.json"


def _data_asset_entries(data: object) -> dict[str, dict]:
    """Translate item records in game-data.json into loader asset descriptors."""
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], str):
        try:
            data = json.loads(data[0])
        except json.JSONDecodeError as exc:
            raise ValueError("nested game data JSON string is invalid") from exc
    if not isinstance(data, dict):
        raise ValueError("game data JSON must be an object")

    entries: dict[str, dict] = {}
    asset_types = {
        "atlas",
        "bitmapFont",
        "bgm",
        "singleImage",
        "sfx",
        "spine",
        "sprite",
        "spritesheet",
        "streamedMap",
        "tiledMap",
        "tileset",
    }
    normalized_asset_types = {kind.lower() for kind in asset_types}
    for category, items in data.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = item.get("ID")
            item_data = item.get("data")
            metadata = item.get("metadata")
            if not isinstance(item_data, dict):
                item_data = {}
            if not isinstance(metadata, dict):
                metadata = {}
            filename = item_data.get("filename") or item.get("filename")
            assets = metadata.get("assets")
            default_asset = assets.get("default") if isinstance(assets, dict) else None
            version = (
                default_asset.get("v", 1)
                if isinstance(default_asset, dict)
                else metadata.get("vIcon", 1)
                if isinstance(metadata, dict)
                else 1
            )

            normalized_category = category.lower()
            if (
                normalized_category in normalized_asset_types
                and item_id is not None
                and filename
            ):
                entries[f"{category}-{item_id}"] = {
                    "type": category,
                    "filename": str(filename),
                    "v": str(version),
                }

            if isinstance(assets, dict) and item_id is not None:
                for style, descriptor in assets.items():
                    if not isinstance(descriptor, dict):
                        continue
                    kind = descriptor.get("type")
                    if not kind:
                        continue
                    if kind.lower() not in normalized_asset_types:
                        continue
                    asset_id = f"{style}-{category}-{item_id}"
                    fields = dict(descriptor)
                    fields.setdefault("type", kind)
                    descriptor_version = descriptor.get("v")
                    if descriptor_version is not None:
                        fields.setdefault("v", str(descriptor_version))
                    else:
                        fields.setdefault("v", str(metadata.get("vIcon", version)))
                    if kind.lower() in {"spine", "atlas", "singleimage", "spritesheet"}:
                        if descriptor.get("filename"):
                            fields["filename"] = descriptor["filename"]
                        elif kind.lower() == "atlas" and descriptor.get("key"):
                            fields["key"] = descriptor["key"]
                        elif filename:
                            fields["filename"] = str(filename)
                        else:
                            fields["filename"] = asset_id
                    entries[asset_id] = fields

                    runtime_prefix = style
                    if normalized_category in {"boss", "pet", "mount", "outfit"}:
                        entries[f"{runtime_prefix}-{normalized_category}-{item_id}"] = dict(fields)

                    if normalized_category == "boss" and style == "default":
                        entries[f"boss-{item_id}"] = dict(fields)

            if (
                normalized_category in {"outfit", "pet", "mount"}
                and item_id is not None
            ):
                icon_version = metadata.get("vIcon")
                if icon_version is not None:
                    entries[f"icon-{category}-{item_id}"] = {
                        "type": "singleImage",
                        "v": str(icon_version),
                    }

    return entries


def _resolve_dynamic_data_url(
    raw: str, src: str, data_path: str | None, data_version: str | None
) -> str | None:
    match = re.fullmatch(
        r"[A-Za-z_$][\w$]*\.get(Data|Stores)URI\(\)", raw.strip()
    )
    if not match or not data_path:
        return None

    name = "data" if match.group(1) == "Data" else "stores"
    method = re.search(
        rf"(?:get{name.title()}URI\s*:\s*function|"
        rf"prototype\.get{name.title()}URI\s*=\s*function)",
        src,
    )
    method_text = src[method.start() : method.start() + 700] if method else ""
    versioned_path = bool(
        data_version
        and "gameDataVersion" in method_text
        and f"/{name}.json" in method_text
    )
    version_part = f"{data_version}/" if versioned_path else ""
    return f"{data_path}{version_part}{name}.json"


def parse_assets_source(js_path: Path) -> tuple[str, dict[str, dict]]:
    src = js_path.read_text(encoding="utf-8", errors="replace")

    m = re.search(
        r'"GameConstants\.Build\.ASSETS_LOCATION"\s*:\s*"([^"]+)"', src
    ) or re.search(r'ASSETS_LOCATION"?\]?\s*(?:=|:)\s*"([^"]+)"', src)
    assets_location = m.group(1) if m else DEFAULT_ASSETS_LOCATION
    data_path, data_version = _game_data_config(js_path, src)

    table = _asset_table(src)
    if not table:
        raise SystemExit(
            f"error: could not find a Prodigy asset table in {js_path}"
        )
    table_open, table_close = table
    table_scope_start = 0
    table_scope_end = len(src)
    functions = re.finditer(
        r"\bfunction\s*\([^)]*\)\s*\{", src[:table_open]
    )
    for candidate in reversed(list(functions)):
        function_open = candidate.end() - 1
        try:
            function_close = _find_matching_brace(src, function_open)
        except ValueError:
            continue
        if function_close >= table_close:
            table_scope_start = function_open + 1
            table_scope_end = function_close
            break
    table_scope = src[table_scope_start:table_scope_end]
    brace_at = table_open - table_scope_start
    table_close -= table_scope_start

    # Base-directory variables, e.g. x = "v1/atlases/".
    variables: dict[str, str] = {}
    folder = re.search(r'\bASSET_FOLDER\s*(?:=|:)\s*"([^"]+)"', src)
    if folder:
        variables["ASSET_FOLDER"] = folder.group(1)
    prelude = _strip_comments(table_scope[:brace_at])
    value_expr = (
        r'(?:[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*|'
        r'"(?:[^"\\]|\\.)*")'
    )
    assignments = list(
        re.finditer(
            r"(?:^|[,;{\s])(?:var\s+)?([A-Za-z_$][\w$]*)\s*=\s*"
            + f"({value_expr}(?:\\s*\\+\\s*{value_expr})*)",
            prelude,
        )
    )
    raw_vars = {m.group(1): m.group(2) for m in assignments}
    for _ in range(8):
        changed = False
        for name, expr in raw_vars.items():
            if name in variables:
                continue
            value = _resolve_value(expr, variables)
            if value is not None:
                variables[name] = value
                changed = True
        if not changed:
            break

    table_text = table_scope[brace_at : table_close + 1]

    entries: dict[str, dict] = {}
    first_entry = re.search(
        r'\n([ \t]+)(?:"((?:[^"\\]|\\.)*)"|([A-Za-z_$][\w$]*))\s*:\s*\{',
        table_text,
    )
    if not first_entry:
        return assets_location, entries
    entry_re = re.compile(
        r'\n'
        + re.escape(first_entry.group(1))
        + r'(?:"((?:[^"\\]|\\.)*)"|([A-Za-z_$][\w$]*))\s*:\s*\{'
    )
    for em in entry_re.finditer(table_text):
        raw_key = em.group(1)
        asset_id = json.loads(f'"{raw_key}"') if raw_key is not None else em.group(2)
        obj_open = em.end() - 1
        obj_close = _find_matching_brace(table_text, obj_open)
        obj = _strip_comments(table_text[obj_open + 1 : obj_close])

        fields: dict[str, str] = {}
        for fm in re.finditer(
            r'([A-Za-z_$][\w$]*)\s*:\s*("(?:[^"\\]|\\.)*"|[^,\n}]+)', obj
        ):
            name, raw = fm.group(1), fm.group(2).strip()
            value = _resolve_value(raw, variables)
            if value is None:
                value = _resolve_dynamic_data_url(
                    raw, src, data_path, data_version
                )
            if value is not None:
                fields[name] = value
        if fields:
            entries[asset_id] = fields

    return assets_location, entries


# --------------------------------------------------------------------------- #
# URL / path construction, matching Prodigy.Loader.processFile
# --------------------------------------------------------------------------- #

def _combine(base: str, tail: str) -> str:
    if not base:
        return tail
    if not base.endswith("/"):
        base += "/"
    return base + tail


def _is_absolute(url: str) -> bool:
    return url.startswith("//") or urlparse(url).scheme in {"http", "https"}


def build_jobs(
    assets_location: str,
    entries: dict[str, dict],
    want_types: set[str],
    asset_folder: str | None = None,
) -> tuple[list[dict], list[str]]:
    jobs: dict[str, dict] = {}
    problems: list[str] = []
    normalized_want_types = {asset_type.lower() for asset_type in want_types}
    normalized_asset_types = {asset_type.lower() for asset_type in ASSET_TYPES}
    root = (asset_folder or _asset_folder("", entries)).strip("/")

    def add(asset_id: str, kind: str, url: str) -> None:
        if url.startswith("//"):
            scheme = urlsplit(assets_location).scheme or "https"
            full = f"{scheme}:{url}"
        elif _is_absolute(url):
            full = url
        else:
            full = urljoin(assets_location, url)
        rel = full[len(assets_location) :] if full.startswith(assets_location) else None
        if rel is None:
            # Keep recognizable asset paths from absolute overrides.
            m = re.search(r"/((?:images|v1)/.*)$", full)
            if m:
                rel = m.group(1)
            else:
                parts = urlparse(full)
                route = re.search(r"/oldprodigy/[^/]+/(.*)$", parts.path)
                if route:
                    rel = route.group(1)
                elif "/assets/" in parts.path:
                    rel = "assets/" + parts.path.split("/assets/", 1)[1]
                elif "/game/" in parts.path:
                    rel = parts.path.split("/game/", 1)[1]
                elif parts.netloc:
                    rel = f"external/{parts.netloc}{parts.path}"
        if not rel:
            problems.append(f"{asset_id} ({kind}): cannot derive local path from {full}")
            return
        rel = rel.split("?", 1)[0].split("#", 1)[0]
        rel = posixpath.normpath(rel)
        if rel.startswith("../") or rel == ".." or rel.startswith("/"):
            problems.append(f"{asset_id} ({kind}): unsafe local path {rel!r}")
            return
        jobs.setdefault(rel, {"asset": asset_id, "type": kind, "url": full, "path": rel})

    for asset_id, fields in entries.items():
        kind = fields.get("type", "")
        normalized_kind = kind.lower()
        if not kind:
            problems.append(f"{asset_id}: missing asset type")
            continue
        if normalized_kind not in normalized_want_types:
            if normalized_kind not in normalized_asset_types:
                problems.append(f"{asset_id}: unknown asset type {kind!r}")
            continue
        base = fields.get("base", "")
        v = fields.get("v", "")

        full_url = fields.get("fullURL")
        if "fullURL" in fields and not full_url:
            problems.append(f"{asset_id} ({kind}): empty fullURL")
            continue
        if full_url:
            add(asset_id, kind, full_url)
            continue

        if normalized_kind in {"json", "script", "sprite", "spritesheet"}:
            url = fields.get("url")
            if not url:
                if normalized_kind == "spritesheet" and v:
                    filename = fields.get("filename") or asset_id
                    add(
                        asset_id,
                        kind,
                        f"{root}/spritesheets/{filename}/{v}/{filename}.png",
                    )
                    continue
                if "url" not in fields:
                    problems.append(f"{asset_id} ({kind}): missing url")
                # Empty URLs are placeholders populated dynamically by the game.
                continue
            add(asset_id, kind, _combine(base, url))

        elif normalized_kind in {"image", "images", "tileset-data", "tilesetdata"}:
            url = fields.get("url")
            if not url:
                problems.append(f"{asset_id} ({kind}): missing url")
                continue
            add(asset_id, kind, _combine(base, url))

        elif normalized_kind == "atlas":
            image_url, json_url = fields.get("url"), fields.get("json")
            if image_url and json_url:
                add(asset_id, kind, _combine(base, image_url))
                add(asset_id, kind, _combine(base, json_url))
                continue
            key = fields.get("filename") or fields.get("key") or asset_id
            if not v:
                problems.append(f"{asset_id} (atlas): missing v")
                continue
            prefix = _combine(base or f"{root}/atlases/", f"{key}/{v}/{key}")
            add(asset_id, kind, prefix + ".png")
            add(asset_id, kind, prefix + ".json")

        elif normalized_kind in {"local", "localatlas"}:
            key = fields.get("key", asset_id)
            if not v:
                problems.append(f"{asset_id} ({kind}): missing v")
                continue
            prefix = _combine(base or "assets/images/", f"{key}/{v}/{key}")
            add(asset_id, kind, prefix + ".png")
            add(asset_id, kind, prefix + ".json")

        elif normalized_kind == "singleimage":
            if not v:
                problems.append(f"{asset_id} (singleImage): missing v")
                continue
            filename = fields.get("filename") or asset_id
            add(
                asset_id,
                kind,
                f"{root}/single-images/{filename}/{v}/{filename}.png",
            )

        elif normalized_kind == "bitmapfont":
            if not v:
                problems.append(f"{asset_id} (bitmapFont): missing v")
                continue
            filename = fields.get("filename") or asset_id
            stem = f"{root}/bitmap-fonts/{filename}/{v}/{filename}"
            add(asset_id, kind, stem + ".png")
            add(asset_id, kind, stem + ".xml")

        elif normalized_kind in {"sfx", "bgm"}:
            url = fields.get("url")
            if url:
                add(asset_id, kind, _combine(base, url))
                continue
            if not v:
                problems.append(f"{asset_id} ({kind}): missing v")
                continue
            filename = fields.get("filename") or asset_id
            stem = f"{root}/audio/{filename}/{v}/{filename}"
            add(asset_id, kind, stem + ".ogg")
            add(asset_id, kind, stem + ".mp3")

        elif normalized_kind == "audio":
            url = fields.get("url")
            if url:
                add(asset_id, kind, _combine(base, url))
            else:
                problems.append(f"{asset_id} ({kind}): missing url")

        elif normalized_kind in {"tileset", "tiledmap", "streamedmap"}:
            url = fields.get("url")
            if url:
                add(asset_id, kind, _combine(base, url))
                continue
            if not v:
                problems.append(f"{asset_id} ({kind}): missing v")
                continue
            filename = fields.get("filename") or asset_id
            folder = {
                "tileset": "tilesets",
                "tiledmap": "tiled-data",
                "streamedmap": "data/game/streamed-map",
            }[normalized_kind]
            extension = ".png" if normalized_kind == "tileset" else ".json"
            add(
                asset_id,
                kind,
                f"{root}/{folder}/{filename}/{v}/{filename}{extension}",
            )

        elif normalized_kind == "spine":
            json_url = fields.get("json") or fields.get("url")
            if json_url:
                add(asset_id, kind, _combine(base, json_url))
                continue
            if not v:
                problems.append(f"{asset_id} (spine): missing v")
                continue
            filename = fields.get("filename") or asset_id
            stem = f"{root}/spine/{filename}/{v}/{filename}"
            add(asset_id, kind, stem + ".json")
            add(asset_id, kind, stem + ".png")
        else:
            url = fields.get("url")
            if url:
                add(asset_id, kind, _combine(base, url))
            else:
                problems.append(f"{asset_id} ({kind}): unsupported asset type or missing url")

    return sorted(jobs.values(), key=lambda j: j["path"]), problems


def _literal_asset_entries(src: str) -> dict[str, dict]:
    """Find direct asset URLs and CDN-relative asset paths outside the asset table."""
    entries: dict[str, dict] = {}
    reference_re = re.compile(
        r"(?:https?:)?//[^\s\"'()]+|"
        r"(?:audio|fonts|images|v1)/[^\s\"'()]+",
        re.IGNORECASE,
    )
    i = 0
    while i < len(src):
        if src.startswith("//", i):
            newline = src.find("\n", i + 2)
            i = len(src) if newline < 0 else newline + 1
            continue
        if src.startswith("/*", i):
            close = src.find("*/", i + 2)
            i = len(src) if close < 0 else close + 2
            continue
        quote = src[i]
        if quote not in "\"'`":
            i += 1
            continue

        start = i + 1
        i = start
        while i < len(src):
            if src[i] == "\\":
                i += 2
            elif src[i] == quote:
                break
            else:
                i += 1
        raw = src[start:i].replace("\\/", "/")
        if i < len(src):
            i += 1

        for reference in reference_re.findall(raw):
            try:
                parsed = urlparse(reference)
            except ValueError:
                continue
            path = parsed.path
            if Path(path).suffix.lower() not in ASSET_FILE_EXTENSIONS:
                continue
            absolute = parsed.scheme.lower() in {"http", "https"} or bool(parsed.netloc)
            if not absolute and not path.startswith(ASSET_PATH_PREFIXES):
                continue
            entries[f"literal-{len(entries)}"] = {
                "type": "image",
                "fullURL": reference,
            }
    return entries


# --------------------------------------------------------------------------- #
# Downloading
# --------------------------------------------------------------------------- #

_thread_local = threading.local()


def _alternate_asset_urls(url: str) -> list[str]:
    alternates: list[str] = []
    parts = urlsplit(url)
    path_parts = parts.path.split("/")
    for index, part in enumerate(path_parts):
        replacement = {"v1": "v1_cache", "v1_cache": "v1"}.get(part)
        if replacement:
            candidate_path = list(path_parts)
            candidate_path[index] = replacement
            alternate = urlunsplit(
                (
                    parts.scheme,
                    parts.netloc,
                    "/".join(candidate_path),
                    parts.query,
                    parts.fragment,
                )
            )
            if alternate != url and alternate not in alternates:
                alternates.append(alternate)
    return alternates


def _session() -> requests.Session:
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        retry = Retry(
            total=4,
            connect=4,
            read=4,
            backoff_factor=0.6,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET",),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        s.headers.update(
            {
                "User-Agent": "old-prodigy-asset-mirror/1.0",
                "Accept": "*/*",
            }
        )
        _thread_local.session = s
        return s
    return s


def _verify_file(path: Path) -> tuple[bool, str]:
    try:
        size = path.stat().st_size
    except OSError as exc:
        return False, str(exc)
    if size == 0:
        return False, "empty file"

    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            with path.open("r", encoding="utf-8") as fh:
                json.load(fh)
        elif suffix == ".png":
            with path.open("rb") as fh:
                if fh.read(8) != b"\x89PNG\r\n\x1a\n":
                    return False, "not a PNG"
        elif suffix == ".ogg":
            with path.open("rb") as fh:
                if fh.read(4) != b"OggS":
                    return False, "not an OGG"
        elif suffix == ".mp3":
            with path.open("rb") as fh:
                head = fh.read(3)
                if head[:3] != b"ID3" and not head[:1] == b"\xff":
                    return False, "not an MP3"
    except (OSError, ValueError) as exc:
        return False, str(exc)
    return True, ""


def download_one(
    job: dict,
    out_dir: Path,
    force: bool,
    verify: bool,
    skip_existing: bool = False,
) -> dict:
    target = out_dir / job["path"]
    result = dict(job)
    result["status"] = "failed"
    result["error"] = ""
    result["attempts"] = []

    if target.exists() and not force and skip_existing:
        if verify:
            valid, _ = _verify_file(target)
        else:
            try:
                valid = target.stat().st_size > 0
            except OSError as exc:
                result["error"] = f"cannot inspect existing file: {exc}"
                return result
        if valid:
            result["status"] = "skipped"
            return result
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            result["error"] = f"cannot remove invalid existing file: {exc}"
            return result

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result["error"] = f"cannot create output directory: {exc}"
        return result
    part = target.with_name(target.name + ".part")

    urls = [job["url"]] + _alternate_asset_urls(job["url"])
    downloaded_url = job["url"]
    for download_url in urls:
        try:
            part.unlink(missing_ok=True)
            with _session().get(download_url, stream=True, timeout=(15, 90)) as resp:
                if resp.status_code != 200:
                    reason = f" {resp.reason}" if getattr(resp, "reason", "") else ""
                    raise RuntimeError(f"HTTP {resp.status_code}{reason}")
                content_type = resp.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    raise RuntimeError(
                        "server returned text/html instead of an asset "
                        "(the URL may point to an error page)"
                    )
                expected = resp.headers.get("Content-Length")
                encoded = resp.headers.get("Content-Encoding")
                written = 0
                with part.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1 << 16):
                        if chunk:
                            fh.write(chunk)
                            written += len(chunk)
                # Content-Length describes the wire body; requests
                # transparently decompresses gzip/br.
                if (
                    expected is not None
                    and expected.isdigit()
                    and not encoded
                    and written != int(expected)
                ):
                    raise RuntimeError(
                        f"short read: {written}/{expected} bytes"
                    )
            os.replace(part, target)
            downloaded_url = download_url
            result["attempts"].append(
                {"url": download_url, "result": "downloaded"}
            )
            break
        except Exception as exc:  # noqa: BLE001 - try alternate roots, then report
            result["attempts"].append(
                {"url": download_url, "result": "failed", "error": str(exc)}
            )
    if not result["attempts"] or result["attempts"][-1]["result"] != "downloaded":
        try:
            part.unlink(missing_ok=True)
        except OSError as exc:
            result["attempts"].append(
                {"url": str(part), "result": "cleanup failed", "error": str(exc)}
            )
        result["error"] = "; ".join(
            f"{attempt['url']}: {attempt['error']}"
            for attempt in result["attempts"]
            if attempt.get("error")
        )
        return result
    if downloaded_url != job["url"]:
        result["url"] = downloaded_url

    if verify:
        ok, why = _verify_file(target)
        if not ok:
            try:
                target.unlink(missing_ok=True)
            except OSError as exc:
                result["error"] = (
                    f"verification failed: {why}; cannot remove invalid file: {exc}"
                )
            else:
                result["error"] = f"verification failed: {why}"
            return result

    result["status"] = "downloaded"
    try:
        result["bytes"] = target.stat().st_size
    except OSError as exc:
        result["status"] = "failed"
        result["error"] = f"download completed but output could not be inspected: {exc}"
    return result


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def available_game_versions(root: Path | None = None) -> list[str]:
    versions_root = root or REPO_ROOT / "oldprodigy"
    if not versions_root.is_dir():
        return []
    versions = (
        path.name
        for path in versions_root.iterdir()
        if path.is_dir()
        and re.fullmatch(r"\d+(?:-\d+)*", path.name)
        and (path / "js" / "game.min.js").is_file()
    )
    return sorted(
        versions, key=lambda version: tuple(map(int, version.split("-")))
    )


def find_game_js(version: str | None, explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_file():
            raise SystemExit(f"error: no such file: {p}")
        return p

    cwd = Path.cwd()
    versions = available_game_versions()
    if version in (None, "auto"):
        if versions:
            version = versions[-1]
        else:
            version = None
    candidates = []
    if version and cwd.name == version:
        candidates.append(cwd / "js" / "game.min.js")   # inside the matching version folder
    if version:
        candidates += [
            REPO_ROOT / "oldprodigy" / version / "js" / "game.min.js",
            cwd / "oldprodigy" / version / "js" / "game.min.js",
            cwd / version / "js" / "game.min.js",
        ]
    candidates.append(cwd / "js" / "game.min.js")
    for c in candidates:
        if c.is_file():
            return c.resolve()

    found = available_game_versions()
    hint = "\n  ".join(
        str(REPO_ROOT / "oldprodigy" / v / "js" / "game.min.js") for v in found
    )
    requested = version or "auto"
    raise SystemExit(
        f"error: could not find game.min.js for {requested}."
        + (f"\nAvailable:\n  {hint}" if hint else "\nNo local game versions were found.")
    )


def output_dir_for(version: str | None, js_path: Path) -> Path:
    versions_root = (REPO_ROOT / "oldprodigy").resolve()
    try:
        relative_js = js_path.resolve().relative_to(versions_root)
    except ValueError:
        relative_js = None

    if relative_js and len(relative_js.parts) >= 3 and relative_js.parts[1] == "js":
        version = relative_js.parts[0]

    version_dir = (versions_root / (version or "custom")).resolve()
    try:
        relative_version = version_dir.relative_to(versions_root)
    except ValueError:
        raise SystemExit(f"error: invalid version folder: {version!r}") from None
    if len(relative_version.parts) != 1:
        raise SystemExit(f"error: invalid version folder: {version!r}")
    return version_dir / "assets"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Mirror every Prodigy.Assets file using the client's own relative paths.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--version",
        default=DEFAULT_VERSION,
        help="game version folder, or 'auto' to select the newest local version (default: auto)",
    )
    ap.add_argument("--js", help="explicit path to game.min.js (version is inferred when inside oldprodigy/)")
    ap.add_argument("--jobs", type=int, default=8, help="parallel downloads (default: 8)")
    ap.add_argument("--types", help="comma-separated subset, e.g. atlas,json,sfx")
    ap.add_argument(
        "--base",
        help="asset base URL for relative paths (defaults to the value in game.min.js)",
    )
    ap.add_argument(
        "--environment",
        choices=("production", "staging", "dev"),
        default="production",
        help="environment used to resolve the game's remote data catalog (default: production)",
    )
    ap.add_argument(
        "--data-url",
        help="explicit game data JSON URL; overrides the URL derived from the game bundle",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="re-download existing files (default; retained for compatibility)",
    )
    ap.add_argument(
        "--skip-existing",
        action="store_true",
        help="skip valid files that already exist",
    )
    ap.add_argument("--dry-run", action="store_true", help="build the list but download nothing")
    ap.add_argument("--list-files", action="store_true", help="print every source/destination pair")
    ap.add_argument("--no-verify", action="store_true", help="skip magic-byte/JSON validation")
    ap.add_argument("--quiet", action="store_true", help="only print failures and the summary")
    args = ap.parse_args()

    js_path = find_game_js(args.version, args.js)
    js_source = js_path.read_text(encoding="utf-8", errors="replace")
    parsed_location, entries = parse_assets_source(js_path)
    asset_folder = _asset_folder(js_source, entries)
    assets_location = args.base or parsed_location
    if not assets_location.endswith("/"):
        assets_location += "/"
    try:
        relative_js = js_path.resolve().relative_to(
            (REPO_ROOT / "oldprodigy").resolve()
        )
    except ValueError:
        relative_js = None
    resolved_version = (
        relative_js.parts[0]
        if relative_js and len(relative_js.parts) >= 3 and relative_js.parts[1] == "js"
        else (args.version if args.version != "auto" else None)
    )
    out_dir = output_dir_for(resolved_version, js_path)

    version_types = {fields["type"] for fields in entries.values() if fields.get("type")}
    want_types = version_types
    if args.types:
        want_types = {t.strip() for t in args.types.split(",") if t.strip()}
        known_types = {kind.lower() for kind in ASSET_TYPES | version_types}
        unknown = {t for t in want_types if t.lower() not in known_types}
        if unknown:
            raise SystemExit(f"error: unknown --types: {', '.join(sorted(unknown))}")

    jobs, problems = build_jobs(
        assets_location, entries, want_types, asset_folder=asset_folder
    )
    dynamic_asset_count = 0
    data_url = None
    try:
        data_url = _runtime_game_data_url(
            js_path, js_source, entries, args.environment, args.data_url
        )
        if data_url:
            if data_url.startswith(("http://", "https://")):
                game_data_entry = dict(entries.get("game-data", {}))
                game_data_entry.update(
                    {"type": "json", "base": "", "fullURL": data_url}
                )
                entries["game-data"] = game_data_entry
            else:
                entries.pop("game-data", None)
            data_catalog = _get_json(data_url)
            data_entries = _data_asset_entries(data_catalog)
            dynamic_asset_count = len(data_entries)
            entries.update(data_entries)
            if not args.types:
                want_types = {
                    fields["type"]
                    for fields in entries.values()
                    if fields.get("type")
                }
            jobs, problems = build_jobs(
                assets_location,
                entries,
                want_types,
                asset_folder=asset_folder,
            )
            data_jobs, data_problems = build_jobs(
                assets_location,
                data_entries,
                {fields["type"] for fields in data_entries.values()},
                asset_folder=asset_folder,
            )
            catalog_job, catalog_problems = build_jobs(
                assets_location,
                {"game-data": {"type": "json", "fullURL": data_url}},
                {"json"},
                asset_folder=asset_folder,
            )
            problems.extend(data_problems)
            if data_url.startswith(("http://", "https://")):
                jobs.extend(catalog_job)
                problems.extend(catalog_problems)
        elif re.search(r"\bgetDataURI\s*(?:=|:)", js_source):
            problems.append(
                "game data catalog URL could not be resolved; use --data-url to provide it"
            )
    except (RuntimeError, ValueError, requests.RequestException) as exc:
        problems.append(f"could not expand dynamic game assets: {exc}")

    literal_entries = _literal_asset_entries(js_source)
    literal_jobs, literal_problems = build_jobs(
        assets_location, literal_entries, {"image"}
    )
    jobs_by_path = {job["path"]: job for job in jobs}
    for job in literal_jobs:
        jobs_by_path.setdefault(job["path"], job)
    jobs = sorted(jobs_by_path.values(), key=lambda job: job["path"])
    problems.extend(literal_problems)

    print(f"source : {js_path}")
    print(f"version: {resolved_version or 'custom'}")
    print(f"base   : {assets_location}")
    print(
        f"assets : {len(entries)} table entries + {dynamic_asset_count} "
        f"game-data entries + {len(literal_jobs)} direct references -> "
        f"{len(jobs)} files in {out_dir.resolve()}"
    )
    if data_url:
        print(f"data   : {data_url}")
    if problems:
        print(f"warnings: {len(problems)}")
        for p in problems:
            print(f"  ! {p}")

    if args.list_files:
        for job in jobs:
            print(f"  {job['path']}\n    <- {job['url']}")
    if args.dry_run:
        return 1 if problems else 0

    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": resolved_version or "custom",
        "source": str(js_path),
        "assets_location": assets_location,
        "environment": args.environment,
        "game_data_url": data_url,
        "files": jobs,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    total = len(jobs)
    done = 0
    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    failures: list[dict] = []
    lock = threading.Lock()
    started = time.time()

    def run(job: dict) -> dict:
        return download_one(
            job,
            out_dir,
            args.force,
            not args.no_verify,
            skip_existing=args.skip_existing,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = [pool.submit(run, job) for job in jobs]
        for fut in concurrent.futures.as_completed(futures):
            res = fut.result()
            with lock:
                done += 1
                counts[res["status"]] += 1
                if res["status"] == "failed":
                    failures.append(res)
                    print(f"[{done}/{total}] FAIL {res['path']} ({res['error']})")
                elif res["status"] == "downloaded" and not args.quiet:
                    if res["url"] != res["attempts"][0]["url"]:
                        print(
                            f"[{done}/{total}] ok   {res['path']} "
                            f"(recovered via {res['url']})"
                        )
                    else:
                        print(f"[{done}/{total}] ok   {res['path']}")
                elif args.quiet and done % 100 == 0:
                    print(f"[{done}/{total}] ...")

    elapsed = time.time() - started
    if failures:
        failed_path = out_dir / "failed.txt"
        failed_path.write_text(
            "asset\ttype\tpath\turl\terror\tattempts\n"
            + "\n".join(
                "\t".join(
                    str(f.get(field, "")).replace("\t", " ").replace("\n", " ")
                    for field in ("asset", "type", "path", "url", "error")
                )
                + "\t"
                + json.dumps(f.get("attempts", []), ensure_ascii=True).replace(
                    "\t", " "
                ).replace("\n", " ")
                for f in failures
            )
            + "\n",
            encoding="utf-8",
        )

    print(
        f"\ndone in {elapsed:.1f}s: "
        f"{counts['downloaded']} downloaded, {counts['skipped']} skipped, "
        f"{counts['failed']} failed ({total} total)"
    )
    print(f"output: {out_dir.resolve()}")
    if failures or problems:
        if problems:
            print("incomplete: one or more asset-table entries could not be mapped to files")
        if failures:
            print(f"failures: {out_dir / 'failed.txt'}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        raise SystemExit(130)
