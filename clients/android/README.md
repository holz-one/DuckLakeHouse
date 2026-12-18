# Warehouse Upload for Android

An app that uploads files of any size to the Warehouse, in the background, and shows the server's
[viewer](../../VIEWER.md). How to use it is in
[UPLOADS.md](../../UPLOADS.md). It uses only Android itself, no other libraries, and works on Android 8 and newer.

## Building

On a 64-bit Linux PC:

```bash
./install-tools.sh   # once: Java, Gradle and the Android SDK, in ~/Projects/android-tools (about 4 GB)
./build.sh           # builds warehouse-upload.apk here; ./build.sh --test also runs the tests
```

The first build makes the key that signs the app, in `android-tools/keys`. **Keep a copy of that folder**, for
example with your other backups: a phone accepts an update only if it is signed with the same key. Without it,
the app must be uninstalled first, and connected again.

## Offering it to phones

The server offers the app at `/client/android` when `clients/android/warehouse-upload.apk` exists on it. The file is
not in git. Copy it after every build:

```bash
scp clients/android/warehouse-upload.apk orangepi@10.0.2.1:/cluster/clients/android/
```

The phone page (`/upload`) then shows **Open in the Android app** in Chrome on Android.

## How it works

| File | What it does |
|---|---|
| `UploadJob.kt` | Uploads what waits, one file at a time, in parts, like `warehouse_upload.py`. Android runs it when there is a network and starts it again after a stop. Uploads that you start run as *user-initiated* jobs on Android 14 and newer, which may last as long as they need |
| `MediaJob.kt` | Puts new photos and videos in the queue: Android starts it when they change, and every 6 hours in case that was missed |
| `Queue.kt` | The files to upload, in a small database, so that nothing is lost when the phone restarts |
| `Uploader.kt`, `Api.kt` | The requests to the server. Parts go by POST, because Android can't send PATCH |
| `Settings.kt` | The server, the key and the project. The key is encrypted with a key in the phone's keystore |
| `MainActivity.kt` | The screen, the Share menu and the link from the phone page |
| `ViewerActivity.kt` | The server's viewer page. The key stays in the app: downloads, PDFs and links open in the phone's browser with signed links that need no key, and **Disconnect this phone** deletes what the page kept |

Files shared with the app may only be read while a job holds them. After a restart of the phone, the app may no
longer read a shared file that was not finished; it shows "Share it again". Files chosen in the app, and photos,
can always be read.

## Testing

`./build.sh --test` runs the unit tests and lint. To try the app on the virtual phone that `install-tools.sh` made:

```bash
. ~/Projects/android-tools/env.sh
emulator -avd warehouse-test &
adb install build/outputs/apk/release/warehouse-upload-release.apk
```

In the virtual phone, the PC is `10.0.2.2`: run a test server and connect to `http://10.0.2.2:5000`.
