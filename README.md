# JioTV Playlists

Auto-updating JioTV M3U playlists generated hourly via GitHub Actions.

- **Web Explorer:** https://gokarn-galgale.github.io/m3uplaylist/docs/
- **Merged Master Playlist:** [all.m3u](./all.m3u)
- **HD Channels Only:** [channels/hd.m3u](./channels/hd.m3u)
- **By Genre:** [`channels/groups/`](./channels/groups/)
- **By Language:** [`channels/languages/`](./channels/languages/)
- **Status & Analytics:** [status.json](./status.json) · [channels.json](./channels.json)

## Live Stats

<!-- STATS:START -->
_Last updated: **2026-12-24T03:54:35Z**_

| Playlist | File | Channels | Upstream Date |
| --- | --- | ---: | --- |
| `jiotvplus` | [jiotvplus.m3u](./jiotvplus.m3u) | 219 | Thursday, 24 December 2026 at 02:21:04 am |
| `jiotvplus2` | [jiotvplus2.m3u](./jiotvplus2.m3u) | 219 | Thursday, 24 December 2026 at 05:33:12 am |
| `jiotvplus3` | [jiotvplus3.m3u](./jiotvplus3.m3u) | 1156 | Thursday, 24 December 2026 at 02:19:24 am |
| **Merged (deduplicated)** | [all.m3u](./all.m3u) | **1229** | 365 duplicates removed |

- **HD channels:** 162 · **Active tokens:** 219/1229 · **Earliest expiry:** `2026-12-24T01:49:24Z`
- **Top genres:** News (322), Entertainment (219), Devotional (145), Movies (115), Educational (85), Music (78), Infotainment (73), Sports (72)
- **Top languages:** Hindi (381), English (235), Tamil (118), Telugu (107), Malayalam (63), Kannada (59), Bengali (57), Punjabi (52)
<!-- STATS:END -->

## Local Usage

```bash
pip install -r requirements.txt
cp .env.example .jiotv-secrets.env  # fill in JIOTV_KEY and JIOTV_URL1..N

# Regenerate merged/split outputs and reports from local .m3u files
python jiotv.py --from-local --clean --merge --split --status-json --export-json --update-readme

# Run unit tests
python -m unittest discover -s tests -v
```

By default, proxy IPs are redacted to `"proxy"` in `status.json` and logs. Pass `--include-route-ips` only if you want raw proxy addresses recorded.

## Upstream Reference

Based on the playlist generator from https://github.com/zmhd-cpu/jiotvplaylist.
