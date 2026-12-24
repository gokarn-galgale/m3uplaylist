#!/usr/bin/env python3
"""Auto-updating JioTV M3U playlist fetcher and processor.

Fetches CFP1-sealed (or plaintext) JioTV playlists from configured endpoints,
decrypts them using ``JIOTV_KEY``, validates and normalizes the M3U entries,
writes each playlist atomically, and optionally produces:

- ``all.m3u``: merged, deduplicated master playlist (preferring fresher tokens)
- ``channels/groups/*.m3u``, ``channels/languages/*.m3u``, ``channels/hd.m3u``
- ``status.json``: health, token expiry, genre, and language analytics
- ``channels.json``: safe metadata-only catalog for the web explorer
- Auto-updated stats table inside ``README.md``
"""

from __future__ import annotations

import argparse
import base64
import binascii
import concurrent.futures
import hashlib
import hmac
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from m3u_tools import (
    Channel,
    Playlist,
    atomic_write_text,
    b64url_decode,
    b64url_encode,
    build_status_report,
    deduplicate_channels,
    filter_channels,
    parse_m3u,
    render_m3u,
    update_readme_stats,
    write_split_playlists,
)

PREFIX = "CFP1."
AAD = b"CFP1"
INFO = b"cricfy-playlist-v1\x01"

URL_ENV_RE = re.compile(r"^JIOTV_URL(\d+)$")

PLAINTEXT_PREFIXES = ("#EXTM3U", "#EXTINF", "#KODIPROP", "#EXTVLCOPT", "#EXTHTTP")

HEADERS = {
    "Accept": "*/*",
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/155.0.0.0 Mobile Safari/537.36"
    ),
    "x-test": "",  # populated per request
    "Cache-Control": "no-cache, no-store",
    "Accept-Encoding": "gzip",
}

PROXY_SOURCES = (
    "https://proxylist.geonode.com/api/proxy-list"
    "?limit=40&page=1&sort_by=latency&sort_type=asc"
    "&country=IN&protocols=http",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/"
    "proxies/countries/IN/data.txt",
)

DEFAULT_MAX_PROXIES = 40
DEFAULT_WORKERS = 10
DEFAULT_RETRIES = 3
DEFAULT_TIMEOUT = 20
DEFAULT_MIN_CHANNELS = 1


# --------------------------------------------------------------------------
# Config helpers
# --------------------------------------------------------------------------

def load_key_from_env(env_var: str = "JIOTV_KEY") -> bytes | None:
    """Decode base64 secret key from environment, restoring missing padding."""
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return None
    raw += "=" * (-len(raw) % 4)
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{env_var} is not valid base64: {exc}") from exc
    if not decoded:
        raise ValueError(f"{env_var} decodes to zero bytes")
    return decoded


def configured_urls() -> list[tuple[str, str]]:
    """Return ``(name, url)`` pairs from any ``JIOTV_URL<n>`` env vars, sorted numerically.

    Unlike sequential scanning, gaps (e.g. ``JIOTV_URL1`` and ``JIOTV_URL3``) are
    preserved rather than stopping early.
    """
    found: list[tuple[int, str, str]] = []
    for env_name, env_value in os.environ.items():
        match = URL_ENV_RE.match(env_name)
        if not match:
            continue
        url = env_value.strip()
        if not url:
            continue
        index = int(match.group(1))
        name = "jiotvplus" if index == 1 else f"jiotvplus{index}"
        found.append((index, name, url))

    found.sort(key=lambda item: item[0])
    return [(name, url) for _, name, url in found]


# --------------------------------------------------------------------------
# Crypto helpers
# --------------------------------------------------------------------------

def derive_key(salt: bytes, master_key: bytes) -> bytes:
    """Two-step HMAC-SHA256 key derivation used by PlaylistCipher."""
    first = hmac.new(salt, master_key, hashlib.sha256).digest()
    return hmac.new(first, INFO, hashlib.sha256).digest()


def seal(plaintext: bytes, master_key: bytes) -> str:
    """Seal bytes into a ``CFP1.`` token (access-token / ``x-test`` format)."""
    salt = os.urandom(16)
    nonce = os.urandom(12)
    ciphertext = AESGCM(derive_key(salt, master_key)).encrypt(nonce, plaintext, AAD)
    return PREFIX + b64url_encode(salt + nonce + ciphertext)


def open_token(token: str, master_key: bytes) -> bytes:
    """Decrypt a ``CFP1.`` envelope."""
    if not token.startswith(PREFIX):
        raise ValueError("not a CFP1 token")
    blob = b64url_decode(token[len(PREFIX) :])
    if len(blob) < 44:
        raise ValueError(f"token too short ({len(blob)} bytes)")
    salt, nonce, ciphertext = blob[:16], blob[16:28], blob[28:]
    return AESGCM(derive_key(salt, master_key)).decrypt(nonce, ciphertext, AAD)


def make_x_test(master_key: bytes, now: datetime | None = None) -> str:
    """Build a fresh ``x-test`` header sealing current UTC ISO-8601 timestamp."""
    current = now or datetime.now(timezone.utc)
    stamp = current.strftime("%Y-%m-%dT%H:%M:%S.") + f"{current.microsecond // 1000:03d}Z"
    return seal(stamp.encode("ascii"), master_key)


def decode_playlist(content: str, master_key: bytes) -> str:
    """Return plaintext M3U, accepting either a CFP1 envelope or raw M3U text."""
    text = content.lstrip("\ufeff").strip()
    if text.startswith(PLAINTEXT_PREFIXES):
        return text
    if not text.startswith(PREFIX):
        raise ValueError(f"unexpected response ({len(text)} chars): {text[:300]!r}")
    return open_token(text, master_key).decode("utf-8").lstrip("\ufeff")


# --------------------------------------------------------------------------
# Transport (direct fast-path + latency-ranked India proxy fallback)
# --------------------------------------------------------------------------

def proxy_candidates(
    max_candidates: int = DEFAULT_MAX_PROXIES,
    timeout: int = DEFAULT_TIMEOUT,
) -> list[dict[str, str] | None]:
    """Return deduplicated proxy candidates scraped fresh from public lists."""
    candidates: list[dict[str, str] | None] = []
    with requests.Session() as session:
        for source in PROXY_SOURCES:
            try:
                resp = session.get(source, timeout=timeout)
                resp.raise_for_status()
                if "geonode" in source:
                    items = [
                        (entry.get("ip"), entry.get("port"))
                        for entry in resp.json().get("data", [])
                    ]
                else:
                    items = []
                    for line in resp.text.splitlines():
                        line = line.strip()
                        if line.startswith("http://"):
                            host = line[7:].split("/", 1)[0]
                            if ":" in host:
                                items.append(tuple(host.rsplit(":", 1)))
                for ip, port in items:
                    if ip and port:
                        proxy_url = f"http://{ip}:{port}"
                        candidates.append({"http": proxy_url, "https": proxy_url})
            except (requests.RequestException, ValueError) as exc:
                print(f"  proxy source unavailable: {exc}", file=sys.stderr)

    seen: set[str] = set()
    unique: list[dict[str, str] | None] = []
    for px in candidates:
        ident = px["https"] if px else "direct"
        if ident not in seen:
            seen.add(ident)
            unique.append(px)
    return unique[:max_candidates]


def _probe_transport(
    urls: list[str],
    px: dict[str, str] | None,
    master_key: bytes,
    timeout: int,
) -> tuple[float, dict[str, str] | None] | None:
    """Probe a single transport against endpoint URLs and return ``(latency_s, proxy)``."""
    for url in urls:
        headers = dict(HEADERS, **{"x-test": make_x_test(master_key)})
        start = time.monotonic()
        try:
            with requests.get(
                url,
                headers=headers,
                proxies=px or {},
                timeout=timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status_code == 200 and resp.text.strip():
                    decode_playlist(resp.text, master_key)
                    return (time.monotonic() - start, px)
        except (requests.RequestException, ValueError):
            continue
    return None


def screen_transports(
    urls: list[tuple[str, str]],
    master_key: bytes,
    *,
    proxy_mode: str = "auto",
    timeout: int = DEFAULT_TIMEOUT,
    workers: int = DEFAULT_WORKERS,
    max_proxies: int = DEFAULT_MAX_PROXIES,
) -> list[dict[str, str] | None]:
    """Find working transports ordered by lowest response latency.

    - ``never``: only try direct connection.
    - ``auto``: fast-path direct first; only scrape proxies if direct fails.
    - ``always``: probe direct and scraped India proxies together.
    """
    probe_urls = [u for _, u in urls[:2]]

    if proxy_mode in ("never", "auto"):
        direct_ok = _probe_transport(probe_urls, None, master_key, min(timeout, 15))
        if direct_ok is not None:
            print(f"  direct route healthy ({direct_ok[0]:.2f}s)")
            return [None]
        if proxy_mode == "never":
            return []
        print("  direct route blocked/unavailable; scraping India proxies ...")

    candidates = proxy_candidates(max_candidates=max_proxies, timeout=timeout)
    if proxy_mode == "always":
        candidates = [None] + candidates
    print(f"Screening {len(candidates)} transport(s) ...")

    working: list[tuple[float, dict[str, str] | None]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [
            pool.submit(_probe_transport, probe_urls, px, master_key, min(timeout, 15))
            for px in candidates
        ]
        for fut in concurrent.futures.as_completed(futures):
            result = fut.result()
            if result is not None:
                working.append(result)

    working.sort(key=lambda item: item[0])
    return [px for _, px in working]


def fetch_playlist(
    url: str,
    proxies: list[dict[str, str] | None],
    master_key: bytes,
    *,
    retries: int = DEFAULT_RETRIES,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[str, str, dict[str, str] | None, float]:
    """Fetch and decrypt a playlist across working transports with backoff.

    Returns ``(plaintext, x_test_header, used_proxy, elapsed_seconds)``.
    """
    last_error = "unknown"
    with requests.Session() as session:
        for attempt in range(1, max(1, retries) + 1):
            for px in proxies:
                header = make_x_test(master_key)
                headers = dict(HEADERS, **{"x-test": header})
                started = time.monotonic()
                try:
                    with session.get(
                        url,
                        headers=headers,
                        proxies=px or {},
                        timeout=timeout,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status_code == 200 and resp.text.strip():
                            decoded = decode_playlist(resp.text, master_key)
                            return decoded, header, px, time.monotonic() - started
                        last_error = f"HTTP {resp.status_code}"
                except (requests.RequestException, ValueError) as exc:
                    last_error = str(exc)[:100]
            if attempt < retries:
                backoff = min(2 ** (attempt - 1), 8)
                print(
                    f"  attempt {attempt}/{retries}: {last_error}; "
                    f"retrying in {backoff}s with fresh x-test",
                    file=sys.stderr,
                )
                time.sleep(backoff)
    raise RuntimeError(f"could not fetch playlist: {last_error}")


# --------------------------------------------------------------------------
# Processing & output pipeline
# --------------------------------------------------------------------------

def post_process(
    playlists: list[Playlist],
    output_dir: Path,
    args: argparse.Namespace,
    fetch_results: dict[str, dict[str, object]],
) -> None:
    """Optionally filter, merge, split, export JSON catalogs, and update README."""
    header = next((pl.header for pl in playlists if pl.header), "#EXTM3U")
    upstream_date = next((pl.upstream_date for pl in playlists if pl.upstream_date), None)

    combined: list[Channel] = []
    for pl in playlists:
        combined.extend(pl.channels)

    merged, dup_count = deduplicate_channels(combined)
    merged = filter_channels(
        merged,
        groups=set(args.group) if args.group else None,
        languages=set(args.language) if args.language else None,
        hd_only=args.hd_only,
        search=args.search,
        exclude=args.exclude,
        stream_type=args.stream_type,
    )

    if args.merge:
        merge_path = output_dir / args.merge_name
        rendered = render_m3u(
            merged,
            header=header,
            upstream_date=upstream_date,
            clearkey_format=args.clearkey_format,
        )
        if not args.dry_run:
            atomic_write_text(merge_path, rendered)
        print(
            f"Merged playlist: {len(merged)} unique channel(s) "
            f"({dup_count} duplicate(s) removed) -> {merge_path.name}"
        )

    split_index: dict[str, object] = {}
    if args.split:
        split_dir = output_dir / "channels"
        if not args.dry_run:
            split_index = write_split_playlists(
                merged,
                split_dir,
                header=header,
                upstream_date=upstream_date,
                clearkey_format=args.clearkey_format,
            )
        print(
            f"Split playlists: {len(set(ch.group for ch in merged))} group(s), "
            f"{len(set(ch.language for ch in merged))} language(s), "
            f"and hd.m3u -> {split_dir.name}/"
        )

    status = build_status_report(
        playlists,
        merged,
        dup_count,
        fetch_results=fetch_results,
        split_index=split_index,
    )

    if args.status_json:
        status_path = output_dir / "status.json"
        if not args.dry_run:
            atomic_write_text(status_path, json.dumps(status, indent=2) + "\n")
        print(f"Status report -> {status_path.name}")

    if args.export_json:
        catalog = {
            "updated_at": status["updated_at"],
            "totals": status["totals"],
            "tokens": status["tokens"],
            "groups": status["groups"],
            "languages": status["languages"],
            "channels": [ch.to_metadata() for ch in merged],
        }
        catalog_path = output_dir / "channels.json"
        if not args.dry_run:
            atomic_write_text(catalog_path, json.dumps(catalog, separators=(",", ":")) + "\n")
        print(f"Channel catalog ({len(merged)} entries, metadata-only) -> {catalog_path.name}")

    if args.update_readme and not args.dry_run:
        readme_path = output_dir / "README.md"
        if update_readme_stats(readme_path, status):
            print(f"Updated stats table -> {readme_path.name}")


def load_local_playlists(output_dir: Path, only: list[str] | None) -> list[Playlist]:
    """Load existing ``*.m3u`` files from disk (excluding generated ``all.m3u``)."""
    excluded = {"all.m3u"}
    loaded: list[Playlist] = []
    for path in sorted(output_dir.glob("*.m3u")):
        if path.name in excluded:
            continue
        stem = path.stem
        if only and stem not in only:
            continue
        pl = parse_m3u(path.read_text(encoding="utf-8"), source_name=stem)
        loaded.append(pl)
        print(f"Loaded {path.name}: {len(pl.channels)} channel(s)")
    return loaded


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch, decrypt, clean, merge, and analyze JioTV M3U playlists.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--only", action="append", metavar="NAME",
                        help="process only this playlist name (repeatable)")
    parser.add_argument("--dir", default=os.environ.get("JIOTV_DIR", "."), metavar="PATH",
                        help="directory for generated .m3u and JSON files")
    parser.add_argument("--from-local", action="store_true",
                        help="skip network fetching and process existing local .m3u files")
    parser.add_argument("--dry-run", action="store_true",
                        help="run fetching/processing without writing files")

    net = parser.add_argument_group("network & retries")
    net.add_argument("--proxy-mode", choices=("auto", "always", "never"),
                     default=os.environ.get("JIOTV_PROXY_MODE", "auto"),
                     help="auto tries direct first and falls back to India proxies")
    net.add_argument("--timeout", type=int,
                     default=int(os.environ.get("JIOTV_TIMEOUT", str(DEFAULT_TIMEOUT))),
                     help="HTTP timeout in seconds")
    net.add_argument("--retries", type=int, default=DEFAULT_RETRIES,
                     help="fetch retry attempts per playlist")
    net.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                     help="concurrent workers when screening proxies")
    net.add_argument("--max-proxies", type=int, default=DEFAULT_MAX_PROXIES,
                     help="maximum proxy candidates to probe")
    net.add_argument("--min-channels", type=int, default=DEFAULT_MIN_CHANNELS,
                     help="refuse to overwrite an existing playlist with fewer channels")
    net.add_argument("--include-route-ips", action="store_true",
                     help="record raw proxy IPs in status.json and logs (redacted to 'proxy' by default)")

    proc = parser.add_argument_group("playlist processing & features")
    proc.add_argument("--clean", action="store_true",
                      help="normalize directive ordering and trim metadata whitespace")
    proc.add_argument("--clearkey-format", choices=("keep", "hex", "jwk"), default="keep",
                      help="optionally convert ClearKey license_key format")
    proc.add_argument("--merge", action="store_true",
                      help="write deduplicated master playlist (all.m3u)")
    proc.add_argument("--merge-name", default="all.m3u", metavar="FILE",
                      help="filename for merged playlist")
    proc.add_argument("--split", action="store_true",
                      help="split merged playlist into channels/groups/, channels/languages/, and hd.m3u")
    proc.add_argument("--status-json", action="store_true",
                      help="write status.json with channel counts and token expiry analytics")
    proc.add_argument("--export-json", action="store_true",
                      help="write metadata-only channels.json catalog (no keys/cookies)")
    proc.add_argument("--update-readme", action="store_true",
                      help="refresh the auto-stats table inside README.md")

    flt = parser.add_argument_group("filtering (applied to merged/split outputs)")
    flt.add_argument("--group", action="append", help="keep only this group-title (repeatable)")
    flt.add_argument("--language", action="append", help="keep only this tvg-language (repeatable)")
    flt.add_argument("--hd-only", action="store_true", help="keep only HD/FHD/UHD/4K channels")
    flt.add_argument("--stream-type", choices=("mpd", "hls", "other"),
                     help="keep only channels matching stream format")
    flt.add_argument("--search", metavar="REGEX", help="keep channels matching regex")
    flt.add_argument("--exclude", metavar="REGEX", help="exclude channels matching regex")
    parser.add_argument("--allow-partial", action="store_true",
                        help="exit 0 if at least one playlist succeeded even when others failed")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    output_dir = Path(args.dir)
    if not args.dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)

    playlists: list[Playlist] = []
    fetch_results: dict[str, dict[str, object]] = {}
    failures = 0
    succeeded = 0

    if args.from_local:
        playlists = load_local_playlists(output_dir, args.only)
        succeeded = len(playlists)
        if not playlists:
            parser.error(f"no local .m3u files found in {output_dir}")
    else:
        try:
            master_key = load_key_from_env()
        except ValueError as exc:
            parser.error(str(exc))
        if master_key is None:
            parser.error("JIOTV_KEY is not set")

        urls = configured_urls()
        if not urls:
            parser.error("no JIOTV_URLn variables are set")

        if args.only:
            known = {name for name, _ in urls}
            unknown = sorted(set(args.only) - known)
            if unknown:
                parser.error(f"unknown playlist(s): {', '.join(unknown)}")
            urls = [(n, u) for n, u in urls if n in args.only]

        print(f"Checking transport(s) (mode={args.proxy_mode}) ...")
        working = screen_transports(
            urls,
            master_key,
            proxy_mode=args.proxy_mode,
            timeout=args.timeout,
            workers=args.workers,
            max_proxies=args.max_proxies,
        )
        if not working:
            parser.error("no working transport (direct or India proxy) found")
        print(
            "Working transport(s): "
            + ", ".join(px["https"] if px else "direct" for px in working[:5])
            + (f" (+{len(working) - 5} more)" if len(working) > 5 else "")
        )

        for name, url in urls:
            print(f"Fetching {name}")
            out_path = output_dir / f"{name}.m3u"
            try:
                raw_playlist, used_header, used_px, elapsed = fetch_playlist(
                    url,
                    working,
                    master_key,
                    retries=args.retries,
                    timeout=args.timeout,
                )
                parsed = parse_m3u(raw_playlist, source_name=name)
                if len(parsed.channels) < args.min_channels:
                    raise RuntimeError(
                        f"received only {len(parsed.channels)} channel(s), "
                        f"below minimum {args.min_channels}"
                    )

                final_text = (
                    render_m3u(
                        parsed.channels,
                        header=parsed.header,
                        upstream_date=parsed.upstream_date,
                        clearkey_format=args.clearkey_format,
                    )
                    if (args.clean or args.clearkey_format != "keep")
                    else raw_playlist.rstrip() + "\n"
                )

                if not args.dry_run:
                    atomic_write_text(out_path, final_text)

                raw_route = used_px["https"] if used_px else "direct"
                route = raw_route if (not used_px or args.include_route_ips) else "proxy"
                print(
                    f"  x-test: {used_header[:24]}... · route: {route} · "
                    f"{len(parsed.channels)} channels · "
                    f"{len(final_text.encode('utf-8')) // 1024} KiB ({elapsed:.2f}s)"
                )
                if parsed.upstream_date:
                    print(f"  upstream #DATE: {parsed.upstream_date}")

                fetch_results[name] = {
                    "ok": True,
                    "route": route,
                    "latency_s": round(elapsed, 2),
                }
                playlists.append(parsed)
                succeeded += 1
            except RuntimeError as exc:
                failures += 1
                print(f"  FAILED: {exc}", file=sys.stderr)
                fetch_results[name] = {"ok": False, "error": str(exc)}
                # Keep previous valid file intact and reuse it for merged outputs if present.
                if out_path.exists():
                    fallback = parse_m3u(out_path.read_text(encoding="utf-8"), source_name=name)
                    print(f"  kept existing {out_path.name} ({len(fallback.channels)} channels)")
                    playlists.append(fallback)

    should_post = any(
        (
            args.merge,
            args.split,
            args.status_json,
            args.export_json,
            args.update_readme,
            args.group,
            args.language,
            args.hd_only,
            args.stream_type,
            args.search,
            args.exclude,
        )
    )
    if should_post and playlists:
        post_process(playlists, output_dir, args, fetch_results)

    if failures and (succeeded == 0 or not args.allow_partial):
        print(f"Completed with {failures} failed playlist(s).", file=sys.stderr)
        return 1
    if failures:
        print(
            f"Completed with partial success ({succeeded} updated, {failures} failed).",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
