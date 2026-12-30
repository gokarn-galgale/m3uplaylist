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
_Last updated: **2026-12-30T00:37:09Z**_

| Playlist | File | Channels | Upstream Date |
| --- | --- | ---: | --- |
| `jiotvplus` | [jiotvplus.m3u](./jiotvplus.m3u) | 219 | Wednesday, 30 December 2026 at 01:49:48 am |
| `jiotvplus2` | [jiotvplus2.m3u](./jiotvplus2.m3u) | 219 | Thursday, 24 December 2026 at 09:19:58 am |
| `jiotvplus3` | [jiotvplus3.m3u](./jiotvplus3.m3u) | 1156 | Wednesday, 30 December 2026 at 02:50:33 am |
| `jiotvplus4` | [jiotvplus4.m3u](./jiotvplus4.m3u) | 52 | Wednesday, 30 December 2026 at 05:14:36 am |
| `jiotvplus5` | [jiotvplus5.m3u](./jiotvplus5.m3u) | 21 | Wednesday, 30 December 2026 at 05:33:21 am |
| **Merged (deduplicated)** | [all.m3u](./all.m3u) | **1262** | 405 duplicates removed |

- **HD channels:** 170 · **Active tokens:** 1262/1262 · **Earliest expiry:** `2026-12-30T01:49:22Z`
- **Top genres:** News (322), Entertainment (237), Devotional (145), Movies (106), Sports (89), Educational (85), Music (79), Kids (78)
- **Top languages:** Hindi (391), English (249), Tamil (121), Telugu (109), Malayalam (64), Kannada (61), Bengali (56), Punjabi (52)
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
