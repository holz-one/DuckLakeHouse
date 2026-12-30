# The Warehouse

Raw files, on one or more drives, and the service that sends them to browsers and players.

## Giving a project its own Warehouse folder
A project's files live in `/srv/Warehouse/<project>/`. To give it a folder with another name, or several, list them in `server.yaml`:
```yaml
storage:
  project_folders:
    maildata: [MailBoxData]
```
Everything in `/srv/Warehouse/MailBoxData/` then belongs to `maildata`, and the project's file API reads and writes it as `MailBoxData/...`.
Projects used to be in `/srv/Warehouse/default/<project>/`. Files there are still found, and new files sent to that path go to `<project>/`.

CSV, JSON and Parquet files in a folder listed in `project_folders` get no automatic `raw_*` views, because it may hold files from outside, such as mail attachments.

## Several drives (Warehouse stores)
The Warehouse can be spread over several drives. List each as a store in `server.yaml`; the first one is the default:
```yaml
storage:
  warehouse_sources:
    - {id: default, path: /srv/Warehouse, require_mount: true}
    - {id: usb, path: /mnt/usb/Warehouse, require_mount: true}
    - {id: archive, path: /mnt/old/Warehouse, read_only: true}
  project_stores:
    tvshows: usb            # new files of this project go to the usb store
```
- Files are found in every store. Add `?store=usb` to a `/warehouse/files/...`, `/projects/<id>/files/...` or `/warehouse/upload` request to use one store, or pass `store="usb"` to the Python client.
- Without `store`, an existing file is replaced where it is. A new file goes to the project's store, or the default one.
- `require_mount: true` takes a store offline while its drive isn't mounted. Its catalog entries are kept, and nothing is written to the empty mount folder. Without it, an unmounted drive looks like deleted files.
- `read_only: true` refuses uploads and deletions.
- `GET /warehouse/sources` shows each store's state, files and free space, as does the Warehouse tab.
- In SQL, files outside the default store get views named `raw_<store>_<mount>_<file>`, besides the short `raw_<file>` if that name is free.

Restart the server after adding a store. Files are not moved between stores automatically.

## Warehouse File Server (Audio, Video and Other Raw Files)
Raw files are sent by a service of their own, `ducklakehouse-warehouse` on port 5001, so long downloads and streams never hold up lake queries. `install.sh` sets it up; on an existing server run:

```bash
sudo bash setup_warehouse_server.sh
```

It starts and stops together with `ducklakehouse`, and only reads. Upload and delete files through the lake server, or copy them to the drive and choose **Scan now**.

```bash
# With a key. Parts of a file (Range) work, so players can seek
curl -H "Authorization: Bearer $DUCKLAKE_API_KEY" -O "http://10.0.2.1:5001/warehouse/files/av/talk.mp4?store=default"

# A link for a player or web page that can't send a key. It works for 12 hours unless you give "hours" (at most 168)
curl -X POST http://10.0.2.1:5000/warehouse/links -H "Authorization: Bearer $DUCKLAKE_API_KEY" \
  -H 'Content-Type: application/json' -d '{"path": "av/talk.mp4", "store": "default", "hours": 24}'
```

- The **Warehouse** tab has **Play** and **Link** buttons for this.
- Anyone who has a link can open that one file until it expires. To end all links at once, delete `<db_cache_dir>/file_links.key`.
- The same access rules apply as on the lake server: API keys, `auth.require_api_key`, and `https://` outside `security.admin_cidrs`.
- The lake server still sends files under 8 MB itself, and redirects requests for larger ones. With `curl`, add `-L` to follow the redirect. If the file server is off, the lake server sends everything.
- For `https://`, add a service to `certificates.services` that leads to port 5001, and set `server.warehouse_url` to its address. Until then, the Play and Link buttons only work over `http://`.
- See [Performance](14-performance.md) for HTML5 video, formats, a DNS name for the file server, and measured speeds.
- See [Uploads](08-uploads.md) to upload files of any size from Linux and Android, with an [Android app](10-android-app.md).
- See [Viewer](09-viewer.md) to browse a project's files and read mail, documents, PDFs, pictures, audio and video in the browser (`/viewer`).
- See [Two machines](13-two-machines.md) to use PostgreSQL on another machine, or to move the lake to one.
