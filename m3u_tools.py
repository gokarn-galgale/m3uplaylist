#!/usr/bin/env python3
"""M3U playlist parsing, normalization, deduplication, splitting, and reporting.

Pure standard-library helpers supporting both upstream JioTV layouts:

- Layout A (``jiotvplus.m3u`` / ``jiotvplus2.m3u``):
    #EXTINF:-1 ...
    #KODIPROP:...
    https://.../index.mpd?...|cookie=...&user-agent=...

- Layout B (``jiotvplus3.m3u``):
    #KODIPROP:...
    #EXTVLCOPT:...
    #EXTHTTP:...
    #EXTINF:-1 ...
    https://.../index.mpd?...
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
HDNEA_EXP_RE = re.compile(r"(?:__hdnea__=[^|&\s]*?~)?exp=(\d+)")
HDNEA_ST_RE = re.compile(r"(?:__hdnea__=[^|&\s]*?~)?st=(\d+)")
HD_NAME_RE = re.compile(r"(?:\bHD\b|\bFHD\b|\bUHD\b|\b4K\b)", re.IGNORECASE)
SLUG_RE = re.compile(r"[^a-z0-9]+")
HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")

STATS_START = "<!-- STATS:START -->"
STATS_END = "<!-- STATS:END -->"

GROUP_ALIASES: dict[str, str] = {
    "business": "Business News",
}

LANGUAGE_ALIASES: dict[str, str] = {}


def b64url_encode(raw: bytes) -> str:
    """Base64url encode without padding."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    """Base64url decode, restoring omitted padding."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write ``content`` to ``path`` atomically via a sibling temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            tmp_path = Path(handle.name)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def slugify(value: str, fallback: str = "other") -> str:
    """Convert a group or language label into a safe lowercase filename slug."""
    slug = SLUG_RE.sub("-", (value or "").strip().lower()).strip("-")
    return slug or fallback


def parse_extinf(line: str) -> tuple[str, dict[str, str], str]:
    """Parse an ``#EXTINF`` line into ``(duration_part, attrs, display_name)``.

    Handles commas inside quoted attribute values cleanly.
    """
    body = line[len("#EXTINF:") :] if line.startswith("#EXTINF:") else line
    in_quotes = False
    comma_idx = -1
    for idx, ch in enumerate(body):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            comma_idx = idx
            break

    if comma_idx == -1:
        meta, name = body.strip(), ""
    else:
        meta = body[:comma_idx].strip()
        name = body[comma_idx + 1 :].strip()

    first_space = meta.find(" ")
    if first_space == -1:
        duration_part = meta or "-1"
        attr_text = ""
    else:
        duration_part = meta[:first_space].strip() or "-1"
        attr_text = meta[first_space + 1 :]

    attrs: dict[str, str] = {}
    for key, val in ATTR_RE.findall(attr_text):
        attrs[key] = val.strip()

    if not name:
        name = attrs.get("tvg-name") or attrs.get("tvg-id") or "Unknown"
    return duration_part, attrs, name


def format_extinf(duration: str, attrs: dict[str, str], name: str) -> str:
    """Render a normalized ``#EXTINF`` directive."""
    preferred_order = (
        "tvg-id",
        "tvg-name",
        "group-title",
        "tvg-language",
        "tvg-logo",
    )
    parts: list[str] = []
    seen: set[str] = set()
    for key in preferred_order:
        if key in attrs and attrs[key] != "":
            val = attrs[key].replace('"', "'").strip()
            parts.append(f'{key}="{val}"')
            seen.add(key)
    for key, raw_val in attrs.items():
        if key not in seen and raw_val != "":
            val = raw_val.replace('"', "'").strip()
            parts.append(f'{key}="{val}"')

    clean_name = name.strip()
    if parts:
        return f"#EXTINF:{duration} {' '.join(parts)},{clean_name}"
    return f"#EXTINF:{duration},{clean_name}"


def detect_stream_type(url: str) -> str:
    """Return ``mpd``, ``hls``, or ``other`` for a stream URL (ignoring ``|headers``)."""
    base_url = url.split("|", 1)[0].strip()
    path = urlsplit(base_url).path.lower()
    if path.endswith(".mpd"):
        return "mpd"
    if path.endswith((".m3u8", ".m3u")):
        return "hls"
    return "other"


def extract_token_window(url: str) -> tuple[int | None, int | None]:
    """Return ``(st_epoch, exp_epoch)`` from ``__hdnea__`` parameters if present."""
    st_match = HDNEA_ST_RE.search(url)
    exp_match = HDNEA_EXP_RE.search(url)
    st_val = int(st_match.group(1)) if st_match else None
    exp_val = int(exp_match.group(1)) if exp_match else None
    return st_val, exp_val


def normalize_name_key(name: str) -> str:
    """Return a case- and whitespace-insensitive channel key for deduplication."""
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def normalize_group(value: str) -> str:
    """Normalize a channel group label using whitespace trimming and alias mapping."""
    cleaned = re.sub(r"\s+", " ", (value or "").strip())
    if not cleaned:
        return "Uncategorized"
    return GROUP_ALIASES.get(cleaned.lower(), cleaned)


def normalize_language(value: str) -> str:
    """Normalize a channel language label, mapping blank or numeric IDs to Unknown."""
    cleaned = re.sub(r"\s+", " ", (value or "").strip())
    if not cleaned or cleaned.isdigit():
        return "Unknown"
    return LANGUAGE_ALIASES.get(cleaned.lower(), cleaned)


# ---------------------------------------------------------------------------
# ClearKey format conversion (hex kid:key <-> JWK JSON)
# ---------------------------------------------------------------------------

def _hex_pairs_to_jwk(value: str) -> str | None:
    pairs: list[dict[str, str]] = []
    for item in value.split(","):
        item = item.strip()
        if ":" not in item:
            return None
        kid_hex, key_hex = item.split(":", 1)
        kid_hex, key_hex = kid_hex.strip(), key_hex.strip()
        if not (HEX32_RE.match(kid_hex) and HEX32_RE.match(key_hex)):
            return None
        pairs.append(
            {
                "kty": "oct",
                "kid": b64url_encode(bytes.fromhex(kid_hex)),
                "k": b64url_encode(bytes.fromhex(key_hex)),
            }
        )
    if not pairs:
        return None
    return json.dumps({"keys": pairs, "type": "temporary"}, separators=(",", ":"))


def _jwk_to_hex_pairs(value: str) -> str | None:
    try:
        payload = json.loads(value)
    except ValueError:
        return None
    keys = payload.get("keys")
    if not isinstance(keys, list) or not keys:
        return None
    out: list[str] = []
    for entry in keys:
        if not isinstance(entry, dict):
            return None
        kid_b64 = entry.get("kid")
        key_b64 = entry.get("k")
        if not (isinstance(kid_b64, str) and isinstance(key_b64, str)):
            return None
        try:
            kid_raw = b64url_decode(kid_b64)
            key_raw = b64url_decode(key_b64)
        except (binascii.Error, ValueError):
            return None
        if len(kid_raw) != 16 or len(key_raw) != 16:
            return None
        out.append(f"{kid_raw.hex()}:{key_raw.hex()}")
    return ",".join(out) if out else None


def convert_clearkey_line(line: str, target_format: str) -> str:
    """Convert a ``#KODIPROP:inputstream.adaptive.license_key=...`` line.

    ``target_format`` is one of ``keep``, ``hex``, or ``jwk``.
    Non-ClearKey license keys (such as Widevine URLs) are returned unchanged.
    """
    prefix = "#KODIPROP:inputstream.adaptive.license_key="
    if target_format == "keep" or not line.startswith(prefix):
        return line

    value = line[len(prefix) :].strip()
    if value.startswith(("http://", "https://")):
        return line

    if target_format == "jwk":
        if value.startswith("{"):
            return line
        converted = _hex_pairs_to_jwk(value)
        return f"{prefix}{converted}" if converted else line

    if target_format == "hex":
        if value.startswith("{"):
            converted = _jwk_to_hex_pairs(value)
            return f"{prefix}{converted}" if converted else line
        return line

    raise ValueError(f"Unsupported ClearKey format: {target_format}")


# ---------------------------------------------------------------------------
# Playlist model & parsing
# ---------------------------------------------------------------------------

@dataclass
class Channel:
    name: str
    url: str
    duration: str = "-1"
    attrs: dict[str, str] = field(default_factory=dict)
    directives: list[str] = field(default_factory=list)
    source: str = ""

    @property
    def tvg_id(self) -> str:
        return self.attrs.get("tvg-id", "").strip()

    @property
    def group(self) -> str:
        return normalize_group(self.attrs.get("group-title", ""))

    @property
    def language(self) -> str:
        return normalize_language(self.attrs.get("tvg-language", ""))

    @property
    def logo(self) -> str:
        return self.attrs.get("tvg-logo", "").strip()

    @property
    def stream_type(self) -> str:
        return detect_stream_type(self.url)

    @property
    def is_hd(self) -> bool:
        return bool(HD_NAME_RE.search(self.name))

    @property
    def drm_type(self) -> str:
        for d in self.directives:
            low = d.lower()
            if "license_type=" in low:
                val = d.split("=", 1)[1].strip()
                if "clearkey" in val.lower():
                    return "clearkey"
                if "widevine" in val.lower():
                    return "widevine"
                return val
        return "none"

    @property
    def token_start(self) -> int | None:
        return extract_token_window(self.url)[0]

    @property
    def token_expiry(self) -> int | None:
        return extract_token_window(self.url)[1]

    @property
    def dedup_key(self) -> str:
        """Primary identity used to merge duplicates across playlists."""
        return normalize_name_key(self.tvg_id or self.name)

    def normalize(self, clearkey_format: str = "keep") -> Channel:
        """Trim attribute whitespace, normalize labels, and optionally convert ClearKey format."""
        clean_attrs = {k.strip(): re.sub(r"\s+", " ", v.strip()) for k, v in self.attrs.items()}
        clean_name = re.sub(r"\s+", " ", self.name.strip())
        if "tvg-name" in clean_attrs:
            clean_attrs["tvg-name"] = clean_attrs["tvg-name"] or clean_name
        if "group-title" in clean_attrs:
            clean_attrs["group-title"] = normalize_group(clean_attrs["group-title"])
        if "tvg-language" in clean_attrs:
            clean_attrs["tvg-language"] = normalize_language(clean_attrs["tvg-language"])
        clean_directives = [
            convert_clearkey_line(d.strip(), clearkey_format)
            for d in self.directives
            if d.strip()
        ]
        # Order directives deterministically: KODIPROP -> EXTVLCOPT -> EXTHTTP -> other.
        def sort_rank(item: str) -> int:
            if item.startswith("#KODIPROP:"):
                return 0
            if item.startswith("#EXTVLCOPT:"):
                return 1
            if item.startswith("#EXTHTTP:"):
                return 2
            return 3

        clean_directives.sort(key=sort_rank)
        return Channel(
            name=clean_name,
            url=self.url.strip(),
            duration=self.duration.strip() or "-1",
            attrs=clean_attrs,
            directives=clean_directives,
            source=self.source,
        )

    def render(self, clearkey_format: str = "keep") -> str:
        """Render channel in canonical player-friendly order."""
        ch = self.normalize(clearkey_format=clearkey_format)
        lines = [format_extinf(ch.duration, ch.attrs, ch.name)]
        lines.extend(ch.directives)
        lines.append(ch.url)
        return "\n".join(lines)

    def to_metadata(self) -> dict[str, object]:
        """Return safe catalog metadata (no stream URLs, cookies, or DRM keys)."""
        exp = self.token_expiry
        return {
            "name": self.name,
            "tvg_id": self.tvg_id,
            "group": self.group,
            "language": self.language,
            "logo": self.logo if self.logo.startswith(("https://", "http://")) else "",
            "hd": self.is_hd,
            "stream_type": self.stream_type,
            "drm": self.drm_type,
            "source": self.source,
            "token_exp": exp,
        }


@dataclass
class Playlist:
    name: str
    channels: list[Channel] = field(default_factory=list)
    header: str = "#EXTM3U"
    upstream_date: str | None = None

    @property
    def epg_url(self) -> str:
        match = re.search(r'x-tvg-url="([^"]*)"', self.header)
        return match.group(1).strip() if match else ""


def parse_m3u(text: str, source_name: str = "") -> Playlist:
    """Parse an M3U playlist supporting directives before or after ``#EXTINF``."""
    clean_text = text.lstrip("\ufeff")
    header = "#EXTM3U"
    upstream_date: str | None = None
    channels: list[Channel] = []

    pending_directives: list[str] = []
    current_duration = "-1"
    current_attrs: dict[str, str] = {}
    current_name: str | None = None

    for raw_line in clean_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXTM3U"):
            header = line
            continue

        if line.startswith("#DATE:"):
            upstream_date = line[len("#DATE:") :].strip()
            continue

        if line.startswith("#EXTINF:"):
            if current_name is not None:
                pending_directives.clear()
            current_duration, current_attrs, current_name = parse_extinf(line)
            continue

        if line.startswith(("#KODIPROP:", "#EXTVLCOPT:", "#EXTHTTP:", "#EXTGRP:")):
            pending_directives.append(line)
            continue

        if line.startswith("#"):
            # Ignore unrecognized comment lines.
            continue

        # Stream URL line finishes the current channel entry.
        if current_name is not None:
            channels.append(
                Channel(
                    name=current_name,
                    url=line,
                    duration=current_duration,
                    attrs=dict(current_attrs),
                    directives=list(pending_directives),
                    source=source_name,
                )
            )
            pending_directives.clear()
            current_duration = "-1"
            current_attrs = {}
            current_name = None
        else:
            # Bare URL without #EXTINF; discard orphan directives.
            pending_directives.clear()

    return Playlist(
        name=source_name,
        channels=channels,
        header=header,
        upstream_date=upstream_date,
    )


def render_m3u(
    channels: Iterable[Channel],
    header: str = "#EXTM3U",
    upstream_date: str | None = None,
    clearkey_format: str = "keep",
) -> str:
    """Serialize channels into a normalized M3U document."""
    lines = [header or "#EXTM3U"]
    if upstream_date:
        lines.append(f"#DATE: {upstream_date}")
    for ch in channels:
        lines.append(ch.render(clearkey_format=clearkey_format))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _channel_score(ch: Channel) -> tuple[int, int, int, int]:
    """Higher tuple wins when deduplicating channels across playlists."""
    exp = ch.token_expiry or 0
    has_logo = 1 if ch.logo else 0
    has_lang = 1 if ch.language != "Unknown" else 0
    has_directives = 1 if ch.directives else 0
    return (exp, has_directives, has_logo, has_lang)


def deduplicate_channels(channels: Iterable[Channel]) -> tuple[list[Channel], int]:
    """Merge duplicate channels, preferring fresher tokens and richer metadata.

    Returns ``(unique_channels, duplicate_count)``.
    """
    best_by_key: dict[str, Channel] = {}
    order: list[str] = []
    duplicates = 0

    for ch in channels:
        key = ch.dedup_key
        if not key:
            continue
        if key not in best_by_key:
            best_by_key[key] = ch
            order.append(key)
        else:
            duplicates += 1
            if _channel_score(ch) > _channel_score(best_by_key[key]):
                best_by_key[key] = ch

    return [best_by_key[k] for k in order], duplicates


def filter_channels(
    channels: Iterable[Channel],
    *,
    groups: set[str] | None = None,
    languages: set[str] | None = None,
    hd_only: bool = False,
    search: str | None = None,
    exclude: str | None = None,
    stream_type: str | None = None,
) -> list[Channel]:
    """Filter channels by group, language, HD flag, stream format, or regex."""
    norm_groups = {g.strip().lower() for g in groups if g.strip()} if groups else None
    norm_langs = {l.strip().lower() for l in languages if l.strip()} if languages else None
    search_re = re.compile(search, re.IGNORECASE) if search else None
    exclude_re = re.compile(exclude, re.IGNORECASE) if exclude else None
    norm_type = stream_type.strip().lower() if stream_type else None

    result: list[Channel] = []
    for ch in channels:
        if norm_groups and ch.group.lower() not in norm_groups:
            continue
        if norm_langs and ch.language.lower() not in norm_langs:
            continue
        if hd_only and not ch.is_hd:
            continue
        if norm_type and ch.stream_type != norm_type:
            continue
        if search_re and not search_re.search(f"{ch.name} {ch.tvg_id} {ch.group} {ch.language}"):
            continue
        if exclude_re and exclude_re.search(f"{ch.name} {ch.tvg_id}"):
            continue
        result.append(ch)
    return result


def split_channels(
    channels: Iterable[Channel],
    by: str,
) -> dict[str, list[Channel]]:
    """Group channels by ``group`` or ``language`` preserving insertion order."""
    buckets: dict[str, list[Channel]] = defaultdict(list)
    for ch in channels:
        label = ch.group if by == "group" else ch.language
        buckets[label].append(ch)
    return dict(sorted(buckets.items(), key=lambda pair: (-len(pair[1]), pair[0].lower())))


def write_split_playlists(
    channels: list[Channel],
    base_dir: Path,
    header: str,
    upstream_date: str | None = None,
    clearkey_format: str = "keep",
) -> dict[str, object]:
    """Write ``channels/groups/*.m3u``, ``channels/languages/*.m3u``, and ``channels/hd.m3u``."""
    groups_dir = base_dir / "groups"
    langs_dir = base_dir / "languages"
    groups_dir.mkdir(parents=True, exist_ok=True)
    langs_dir.mkdir(parents=True, exist_ok=True)

    group_files: dict[str, dict[str, object]] = {}
    written_groups: set[str] = set()
    for label, items in split_channels(channels, "group").items():
        slug = slugify(label)
        filename = f"{slug}.m3u"
        atomic_write_text(
            groups_dir / filename,
            render_m3u(items, header=header, upstream_date=upstream_date, clearkey_format=clearkey_format),
        )
        written_groups.add(filename)
        group_files[label] = {"file": f"channels/groups/{filename}", "count": len(items)}

    for existing in groups_dir.glob("*.m3u"):
        if existing.name not in written_groups:
            existing.unlink(missing_ok=True)

    lang_files: dict[str, dict[str, object]] = {}
    written_langs: set[str] = set()
    for label, items in split_channels(channels, "language").items():
        slug = slugify(label)
        filename = f"{slug}.m3u"
        atomic_write_text(
            langs_dir / filename,
            render_m3u(items, header=header, upstream_date=upstream_date, clearkey_format=clearkey_format),
        )
        written_langs.add(filename)
        lang_files[label] = {"file": f"channels/languages/{filename}", "count": len(items)}

    for existing in langs_dir.glob("*.m3u"):
        if existing.name not in written_langs:
            existing.unlink(missing_ok=True)

    hd_channels = [ch for ch in channels if ch.is_hd]
    atomic_write_text(
        base_dir / "hd.m3u",
        render_m3u(hd_channels, header=header, upstream_date=upstream_date, clearkey_format=clearkey_format),
    )

    return {
        "hd": {"file": "channels/hd.m3u", "count": len(hd_channels)},
        "groups": group_files,
        "languages": lang_files,
    }


def build_status_report(
    playlists: list[Playlist],
    merged_channels: list[Channel],
    duplicate_count: int,
    *,
    fetch_results: dict[str, dict[str, object]] | None = None,
    split_index: dict[str, object] | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    """Build a structured JSON-serializable status & analytics dictionary."""
    now_dt = now or datetime.now(timezone.utc)
    now_epoch = int(now_dt.timestamp())

    group_counts = Counter(ch.group for ch in merged_channels)
    lang_counts = Counter(ch.language for ch in merged_channels)
    type_counts = Counter(ch.stream_type for ch in merged_channels)
    drm_counts = Counter(ch.drm_type for ch in merged_channels)

    expiries = [ch.token_expiry for ch in merged_channels if ch.token_expiry is not None]
    min_exp = min(expiries) if expiries else None
    max_exp = max(expiries) if expiries else None
    expired_count = sum(1 for exp in expiries if exp <= now_epoch)
    active_count = sum(1 for exp in expiries if exp > now_epoch)

    playlist_entries: list[dict[str, object]] = []
    for pl in playlists:
        info: dict[str, object] = {
            "name": pl.name,
            "file": f"{pl.name}.m3u",
            "channels": len(pl.channels),
            "upstream_date": pl.upstream_date,
        }
        if fetch_results and pl.name in fetch_results:
            info.update(fetch_results[pl.name])
        playlist_entries.append(info)

    return {
        "updated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "playlists": playlist_entries,
        "totals": {
            "raw_channels": sum(len(pl.channels) for pl in playlists),
            "unique_channels": len(merged_channels),
            "duplicates_removed": duplicate_count,
            "hd_channels": sum(1 for ch in merged_channels if ch.is_hd),
            "with_logos": sum(1 for ch in merged_channels if ch.logo),
        },
        "tokens": {
            "with_expiry": len(expiries),
            "active": active_count,
            "expired": expired_count,
            "earliest_expiry": (
                datetime.fromtimestamp(min_exp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if min_exp
                else None
            ),
            "latest_expiry": (
                datetime.fromtimestamp(max_exp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if max_exp
                else None
            ),
        },
        "stream_types": dict(type_counts.most_common()),
        "drm_types": dict(drm_counts.most_common()),
        "groups": dict(group_counts.most_common()),
        "languages": dict(lang_counts.most_common()),
        "splits": split_index or {},
    }


def render_stats_markdown(status: dict[str, object]) -> str:
    """Format a compact Markdown stats block for ``README.md``."""
    totals = status.get("totals", {})
    tokens = status.get("tokens", {})
    playlists = status.get("playlists", [])
    groups = status.get("groups", {})
    languages = status.get("languages", {})

    lines = [
        f"_Last updated: **{status.get('updated_at', 'unknown')}**_",
        "",
        "| Playlist | File | Channels | Upstream Date |",
        "| --- | --- | ---: | --- |",
    ]
    for pl in playlists:
        name = pl.get("name", "")
        file_name = pl.get("file", f"{name}.m3u")
        count = pl.get("channels", 0)
        up_date = pl.get("upstream_date") or "—"
        lines.append(f"| `{name}` | [{file_name}](./{file_name}) | {count} | {up_date} |")

    lines.append(
        f"| **Merged (deduplicated)** | [all.m3u](./all.m3u) | **{totals.get('unique_channels', 0)}** | "
        f"{totals.get('duplicates_removed', 0)} duplicates removed |"
    )
    lines.append("")

    hd_count = totals.get("hd_channels", 0)
    earliest_exp = tokens.get("earliest_expiry") or "—"
    active_tok = tokens.get("active", 0)
    total_tok = tokens.get("with_expiry", 0)
    lines.append(
        f"- **HD channels:** {hd_count} · **Active tokens:** {active_tok}/{total_tok} · "
        f"**Earliest expiry:** `{earliest_exp}`"
    )
    if isinstance(groups, dict) and groups:
        top_groups = ", ".join(f"{k} ({v})" for k, v in list(groups.items())[:8])
        lines.append(f"- **Top genres:** {top_groups}")
    if isinstance(languages, dict) and languages:
        top_langs = ", ".join(f"{k} ({v})" for k, v in list(languages.items())[:8])
        lines.append(f"- **Top languages:** {top_langs}")

    return "\n".join(lines)


def update_readme_stats(readme_path: Path, status: dict[str, object]) -> bool:
    """Update the auto-generated stats block in ``README.md`` if markers exist."""
    if not readme_path.exists():
        return False
    original = readme_path.read_text(encoding="utf-8")
    start_idx = original.find(STATS_START)
    end_idx = original.find(STATS_END)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        return False

    block = f"{STATS_START}\n{render_stats_markdown(status)}\n{STATS_END}"
    updated = original[:start_idx] + block + original[end_idx + len(STATS_END) :]
    if updated != original:
        atomic_write_text(readme_path, updated)
    return True
