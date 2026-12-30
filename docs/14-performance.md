# Performance

Notes for a home lab with 2-3 users. The numbers were measured in December 2026 on an Orange Pi RV2 (8 cores, 4 GB RAM) unless it says otherwise.

## What limits the speed

For lake queries it is the RV2's processor, not the network. The same search of the text of 43,000 emails took:

| Where it ran | Time |
|---|---|
| RV2 | about 4.5 s |
| Helper node (a PC with an i7-12650H), first time | 2.2 s |
| Helper node, again | 0.3 s |

| Other work on the RV2 | Time |
|---|---|
| First answer after a restart | about 4 s |
| Warehouse scan, 51,000 files | 8 s, in the background |
| Full check of the same files | 43 s |
| Catalog copy for a helper, after the lake has changed | 11 s, in the background |

## Two servers

| Service | Port | Threads | For |
|---|---|---|---|
| `ducklakehouse` | 5000 | 4 | The console, lake queries, uploads |
| `ducklakehouse-warehouse` | 5001 | 32 | Sending raw files, such as audio and video |

Each request holds a thread until it is finished, and a browser playing a video may hold one for as long as it plays. That is why large files have a server of their own. This was measured on a PC, with viewers reading a video at about 8 Mbit/s:

| Viewers | Files sent by | A small lake query meanwhile |
|---|---|---|
| 0 | - | 4 ms |
| 25 | `ducklakehouse-warehouse` | 4 ms |
| 6 | `ducklakehouse` | No answer within 6 s |

For 2-3 users the defaults are more than enough: leave the threads as they are. The file server uses about 100 MB of memory.

- **Network:** three people watching 8 Mbit/s video need about 24 Mbit/s. Gigabit Ethernet has plenty to spare; weak Wi-Fi may not.
- **Drives:** several videos at once from one hard disk make it seek. Keep videos on another drive than the lake (see `storage.warehouse_sources`).

## Tips

- **Heavy searches:** add a faster helper node. Queries of lake tables under `ducklake.helper_min_mb` (20 MB) stay here, because sending them gains nothing.
- **Many small writes:** use **Settings → Maintenance → Join small files** now and then. Write records in batches rather than one by one.
- **Ask for less:** name the columns you need instead of `SELECT *`, and filter on columns the data is sorted by.
- **Memory:** keep `ducklake.memory_limit` at 1.5 GB or less on a board with 4 GB.

## HTML5 video and audio

A `<video>` tag can't send an API key, so the app's own server asks for a temporary link and puts it in the page. Never put the API key in the page itself.

```python
# On the app's server
import os, requests

r = requests.post(
    "https://ducklake.lab.example.com/warehouse/links",
    headers={"Authorization": f"Bearer {os.environ['DUCKLAKE_API_KEY']}"},
    json={"path": "av/talk.mp4", "store": "default", "hours": 12},
)
r.raise_for_status()
video_url = r.json()["url"]
```

```html
<video src="{{ video_url }}" controls preload="metadata" style="max-width: 100%"></video>
```

- `preload="metadata"` loads only the start of the file. Use it when a page shows several videos.
- Skipping to any point works, because the server sends parts of files (HTTP Range).
- A key with **Read-only** and **Warehouse files only** is enough to make links.
- Ask for a link when the page is opened rather than storing it. It must last for as long as the video is watched.
- A page on `https://` can't play video from `http://`. Give the file server a name of its own, as below.
- Subtitles (`<track>`) from the file server need `crossorigin="anonymous"` on the video, and the app's address in `server.cors_origins`.

### Formats

The server sends files as they are and doesn't convert them, so each file must be in a format that browsers play:

| | Works in all current browsers | Often doesn't |
|---|---|---|
| Video | MP4 with H.264 video and AAC audio | MKV, AVI, H.265 (HEVC), AC-3 or DTS audio |
| Audio | MP3, M4A (AAC) | ALAC, WMA |

```bash
# An MKV that already holds H.264 and AAC: only changes the container, which is quick and loses nothing
ffmpeg -i film.mkv -map 0:v:0 -map 0:a:0 -c copy -movflags +faststart film.mp4

# Anything else: converts it. Do this on a fast PC, not on the RV2
ffmpeg -i film.avi -c:v libx264 -crf 21 -preset medium -pix_fmt yuv420p -c:a aac -b:a 160k -movflags +faststart film.mp4
```

`+faststart` puts the index at the start of the file, so that playing starts sooner.

### A name of its own

With `https://`, give the file server a separate name, such as `warehouse.lab.example.com`. A wildcard DNS entry and certificate for `*.lab.example.com` already cover it. In `server.yaml`:

```yaml
server:
  warehouse_url: "https://warehouse.lab.example.com"
  console_url: "https://ducklake.lab.example.com"   # linked from the file server's page

certificates:
  services:
    # ...the services you have, and:
    - {subdomain: "warehouse", type: "proxy", target: "127.0.0.1:5001", enabled: true, tls: true}
```

Then restart `ducklakehouse` and apply the proxy settings with **Local CA → Domains & Key Distribution**. From then on all links use that name. Video goes straight from the proxy to the file server, and never through the lake server.
