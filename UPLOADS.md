# Uploading to the Warehouse

Two clients for files of any size. If the connection drops, an upload goes on where it stopped. Files that are
already there are skipped. Both use the Warehouse file server, so uploads don't slow down the lake.

**First make a key** in the console, under **Settings**, for each device: tick **Warehouse files only**. A lost
phone then can't reach your tables, and you can revoke its key alone. It can still read and change Warehouse files.

## Android

1. Make the key on your computer. A code appears with it. Scan it with the phone's camera and open the link in Chrome.
2. Tap **Install app**, or **Add to Home screen** in Chrome's menu.

To upload, open the app and choose files, or choose **Share > Warehouse** in the gallery or a file manager.

- Keep the app open until it is done: Android stops uploads of web apps in the background. The screen stays on meanwhile.
- The phone must reach the server: your home network, or a VPN to it. Installing and sharing need the `https://` address.
- A file with the same name as another one is kept as `name (2).jpg`. Nothing is replaced.
- Android often leaves out the date of shared files. Sharing the same photo twice can therefore store it twice.

## Linux

```bash
mkdir -p ~/.local/bin
curl -fsS https://ducklake.lab.example.com/client/upload -o ~/.local/bin/warehouse-upload
chmod +x ~/.local/bin/warehouse-upload
warehouse-upload setup
```

It needs only Python. `setup` asks for the server and the key, and keeps them in `~/.config/warehouse-upload.json`,
which only you can read.

```bash
warehouse-upload film.mkv                             # into default/uploads
warehouse-upload --to default/photos ~/Pictures/2026  # a whole folder
warehouse-upload --verify backup.tar                  # compares checksums, too
```

For a name that exists with other content, it reports a problem unless you add `--if-exists replace` or `rename`.
Run the same command again to go on with an upload, or from a timer to keep a folder backed up. Files deleted on
your computer are not deleted from the Warehouse.

In [Termux](https://termux.dev) the same command works on Android, also in the background (`pkg install python`,
`termux-setup-storage`, then `termux-wake-lock`).

## For your own apps

| Step | Request |
|---|---|
| 1 | `POST /warehouse/uploads` with `path` and `size`, and optionally `store`, `modified` and `if_exists` (`skip`, `replace`, `rename`) |
| 2 | `PATCH` the `url` from the answer with the next part, and `Upload-Offset` set to where it starts. The answer has the new `offset` |
| 3 | `POST /warehouse/uploads/<id>/finish` with `store`, and optionally `sha256` |

Steps 1 and 3 need the API key. The address in step 2 is signed and works for 24 hours. After an interruption, do
step 1 again: it answers with the same upload and how much has arrived. `state: exists` means that there is nothing
to do. Parts are at most 64 MB. Unfinished uploads are in `.uploads` in the store, and are deleted after 7 days.
