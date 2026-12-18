# Uploading to the Warehouse

Two clients for files of any size. If the connection drops, an upload goes on where it stopped. Files that are
already there are skipped. Both use the Warehouse file server, so uploads don't slow down the lake.

Files go to a **project**: **Personal** for those that belong to no project, or one you choose from the list or
make with **New project…**. Each project has its own folder, such as `default/personal`, and you can name a folder
inside it, such as `documents`. To look at what is there, use the [Warehouse viewer](VIEWER.md).

**First make a key** in the console, under **Settings**, for each device: tick **Warehouse files only**. A lost
phone then can't reach your tables, and you can revoke its key alone. It can still read and change Warehouse files.

## Android

The Android app uploads in the background, also with the screen off, and can upload new photos and videos by
itself. The server offers it once it has been built: see [clients/android/README.md](clients/android/README.md).

1. Make the key on your computer. A code appears with it. Scan it with the phone's camera and open the link in Chrome.
2. Tap **Open in the Android app**. Without the app, this downloads it: allow Chrome to install apps when Android
   asks, install it, and tap the link again. The app asks whether to connect to your server.

To upload, choose **Share > Warehouse** in the gallery or a file manager, or open the app and choose files. They go
to the project chosen in the app, Personal unless you change it. Switch on **Upload new photos and videos** to keep
the camera backed up: they go to the folder `phone` in the project, as `default/personal/phone/DCIM/Camera`, only
on Wi-Fi unless you change it. You can choose whether the photos already on the phone go too.
**Browse the Warehouse** opens the [viewer](VIEWER.md) in the app.

- The phone must reach the server: your home network, or a VPN to it.
- A file with the same name as another one is kept as `name (2).jpg`. Nothing is replaced. A file that is there
  already, with the same size and date, is skipped.
- Photos keep their location. Deleting a photo on the phone does not delete it in the Warehouse.
- **Disconnect this phone** removes the key from the phone. Revoke it in the console, too, if the phone is lost.

### Without the app

The page that the code opens works in Chrome as an app as well: tap **Install app** or **Add to Home screen**. It
needs the `https://` address, and it must stay open until it is done, because Android stops web apps in the
background. Android often leaves out the date of files shared with it, so sharing the same photo twice can store
it twice.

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
warehouse-upload film.mkv                               # into Personal: default/personal
warehouse-upload --project Photos ~/Pictures/2026       # a whole folder, into a project; a new one is made
warehouse-upload --project Photos --to trips scan.jpg   # into the folder trips of the project
warehouse-upload --path default/films film.mkv          # into any folder of the Warehouse
warehouse-upload --verify backup.tar                    # compares checksums, too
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
