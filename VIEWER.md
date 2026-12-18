# The Warehouse viewer

A page to browse the Warehouse by project and look at what is in its files: mail, PDFs, pictures, video, audio,
office documents, Markdown and text. Open `/viewer` on the lake server, such as
`https://ducklake.lab.example.com/viewer`, or the **🗂 Viewer** button in the console's Warehouse tab. On a phone,
use **Browse the Warehouse** in the [Android app](clients/android/README.md).

It needs an admin session (sign in to the console first) or an API key. A key with **Warehouse files only** is
enough, and the page shares it with the upload page. A read-only key can look, but can't make projects.

## Projects

The list at the top holds the projects:

- **Personal** is for files that belong to no project. It is always there, in `default/personal`.
- **New project…** makes one. Its files go to `default/<name>`, such as `default/holiday_2026` for "Holiday 2026".
  A project of that name that exists already is chosen instead.
- **Other files** are those outside any project's folder, such as files at the top of a store.
- A project that owns a top-level folder through `storage.project_folders`, such as MailData with `MailBoxData`,
  opens at that folder.

The upload page, the Android app and `warehouse-upload --project` upload into the same projects. See
[UPLOADS.md](UPLOADS.md).

## Finding files

Click folders to go down, and the path at the top to go back up. Mail is listed by subject, sender and date.
**Search** finds names and folders anywhere below the folder you are in. The buttons below it (Mail, PDF,
Pictures, Video, Audio, Documents, Text) show only files of that kind, also anywhere below. The browser's Back
button, Esc and the arrow keys work, and the address of a file can be kept as a bookmark.

Search looks at names and paths, not inside files: to search the text of mail, use MailData.

## What each kind of file shows

| Kind | Shown as |
|---|---|
| Mail (`.mbox`, `.eml`) | Sender, recipients, date, subject and text. **Formatted** shows HTML mail as it was sent. The attachments that MailData took out of the message are listed, and open in the viewer |
| PDF | In the browser's PDF viewer. Phones get a button that opens it in the phone's PDF app |
| Pictures, video, audio | In the page, from the Warehouse file server, which can skip through long videos |
| Word, Excel, PowerPoint, LibreOffice (`.docx`, `.xlsx`, `.pptx`, `.odt`, `.ods`, `.odp`) | Their text, headings, tables and slides, without layout or pictures. At most 500 rows and 60 columns of a sheet. Older `.doc`, `.xls` and `.ppt` files are only for download |
| Markdown | Formatted. **Text** shows the source |
| CSV and TSV | A table |
| Zip | What it holds. Nothing is unpacked |
| Anything else | Text, 512 KB at a time with **Show more**. Files that aren't text can be downloaded |

**Download** saves a file, and **Copy link** gives an address that works for 12 hours without a key, for a player
such as VLC or another device.

## Safety

Mail and its attachments come from strangers, so the viewer shows them without letting them do anything:

- HTML mail and HTML files are shown in a sealed frame: nothing in them runs, and nothing is loaded from the
  internet. That keeps out tracking pictures, which would tell a sender when and where the mail was read.
- Office files and archives are read on the server, with limits on size, and never run or unpacked.
- Markdown is shown with its HTML as plain text, and links only to `http`, `https` and `mailto` addresses.
- PDFs, pictures and media come from the Warehouse file server's own address, with links that are signed for
  one file. A browser's PDF viewer keeps a PDF's scripts away from the page.
- In the Android app the key stays in the app. Downloads, PDFs and outside links open in the phone's browser
  with signed links, which need no key.

## For your own apps

```
GET  /warehouse/projects                            the projects, and the folder new files go to
POST /warehouse/projects {"name": "Holiday 2026"}   makes a project, or gives the one of that name
GET  /warehouse/browse?project=personal&path=…      a folder: its folders and files, 200 at a time (?offset=)
GET  /warehouse/browse?project=…&q=plan&kind=pdf    matching files anywhere below path
GET  /warehouse/view?path=…&store=…                 what the viewer shows of a file; text in parts (?offset=)
POST /warehouse/links {"path": …, "store": …}       a signed address on the file server, for 12 hours
```

`kind` is one of `mail`, `pdf`, `image`, `video`, `audio`, `document` and `text`. All of these work with a
Warehouse-only key.
