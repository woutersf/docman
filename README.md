# docman: self-hosted document manager for your NAS (OCR, instant search, AI filing, duplicate finder)

**docman is a free, self-hosted document manager for a NAS or any SMB share.** It indexes the files you already have, reads scans with OCR, builds thumbnails and previews, and gives you an Explorer-style folder browser plus typo-tolerant full-text search that stays fast because it never waits on the network. Think of it as Immich or Navidrome, but for documents.

Your files stay exactly where they are, in your own folder structure, on your own NAS. docman only adds a fast index on top. It also files new documents for you: an AI reads an upload, proposes the right folder and file name from your own rules and your live folder tree, and writes it to the NAS only after you approve.

![docman folder view: folder tree with guide lines, thumbnail grid, upload and new folder actions](docs/screenshots/browse.png)

## At a glance

| | |
|---|---|
| **What it is** | Document management, search and filing for an existing NAS share, no import step |
| **Works with** | Any SMB/CIFS share (built and tested against a Synology NAS) |
| **Find things** | Full-text search over names, paths and OCR text, typo tolerant, highlighted snippets |
| **File types** | PDF, images (JPG, PNG, TIFF, WebP, HEIC, PSD), Illustrator (AI), Office (Word, Excel, PowerPoint, OpenDocument), text, video (MP4, MOV, WebM) |
| **OCR** | Tesseract, Dutch, French and English by default, configurable |
| **AI filing** | Mistral (default), Anthropic, OpenAI or local Ollama, always with your approval |
| **Duplicates** | Exact duplicate finder by content hash, safe quarantine, never deletes on its own |
| **Runs on** | Docker Compose: Python FastAPI, Postgres, Meilisearch, server-rendered HTML with htmx |
| **Scale** | Designed for archives up to about 50,000 files, runs on old hardware |
| **Users** | One user, LAN use, simple login |

## Why docman

Most document tools ask you to move everything into their own storage. docman does the opposite.

- **Your folders stay yours.** The NAS stays the single source of truth. Delete docman and nothing is lost.
- **Browsing never waits on SMB.** The folder tree, listings, thumbnails and search all come from a local index, so they stay instant even when the NAS is slow or spinning up.
- **Scans become searchable.** Photographed and scanned papers are OCR'd, so searching "diploma master" finds the scanned certificate.
- **Filing is no longer a chore.** Drop in one file or fifty. docman proposes where each belongs and why. You approve, edit or cancel.
- **It feels modern.** Dark UI, large thumbnail grid, floating search bar, works on a phone. Plain links, back button and middle click all behave like a normal website.

## Features

### Browse like in Finder or Explorer
- Folder tree with guide lines in the sidebar and clickable folder tiles with a file count per folder, including everything below it.
- Large thumbnail grid or list view. Create a folder or upload straight into the folder you are in, and land in the new folder immediately.
- Open a document inline, download it, copy its SMB path, or jump to the containing folder in Finder with an `smb://` link.
- Skip folders you do not want indexed (for example `_Duplicates`) by name or exact path.

### Search that forgives typos
- Meilisearch over file names, folder paths and extracted text, with highlighted snippets and filters for PDF, images, video, Office and text.
- Answers in tens of milliseconds on thousands of documents.

![Search results with highlighted matches](docs/screenshots/search.png)

### Previews for the formats you actually have
- **PDF** with a text layer, or OCR as a fallback for scans.
- **Images**, including iPhone **HEIC** photos and Photoshop **PSD** files (converted for the browser, original kept for download).
- **Illustrator (AI)** files saved with PDF compatibility.
- **Office** documents through LibreOffice: Word, Excel, PowerPoint and OpenDocument.
- **Video** in a built-in HTML5 player with seeking, inside the same collapsible preview. Nothing downloads until you press play.

![A document page with download, open in Finder and copy SMB path](docs/screenshots/document.png)

### AI filing with you in control
1. Upload one file or many, by dragging them in or from a folder dialog.
2. docman reads each file (OCR when needed) and asks the AI where it belongs, using **your own filing prompt** and the **live folder tree**.
3. You see a proposal per file: folder, new file name and the reason. Approve, change it, or cancel.
4. If the folder does not exist, docman asks "Create folder yes or no" before creating anything.
5. If an identical file is already on the NAS, the card warns you and links to it.

Nothing is written to the NAS until you approve. Only the first few thousand characters of a file are sent to the AI provider, and only when you upload it for filing. Use Ollama to keep everything on your own machine.

### Find and clean up duplicates, safely
- Every file gets a SHA-256 fingerprint while it is indexed. Files with the same content form a group.
- The Duplicates page shows each group with thumbnails and suggests which copy to keep: a descriptive name in a specific folder beats `IMG_2041 (1).pdf` in Downloads.
- Choose the copy to keep and docman **moves the others to a `_Duplicates` folder** on the NAS, keeping their original path. Or press **Cancel, keep all copies**, and the group is remembered as intentional.
- Moved files are deleted for good only after a number of days you choose (default 30, or never). Only files docman moved itself are ever deleted.
- Bulk actions run in the background with a live progress panel. The menu shows how many duplicates are waiting.

![Duplicate groups with a suggested copy to keep](docs/screenshots/duplicates.png)

### See what the indexer is doing
The System page is a live dashboard: worker health, indexing progress, speed and time left, last and next scan, search index size, duplicate fingerprinting, quarantine status, disk space and any failed files with a retry button.

![System dashboard with indexing progress, scan status and duplicate stats](docs/screenshots/system.png)

### Works on your phone
A slim top bar, a bottom tab bar with Documents, Add documents, Duplicates, System and Settings, a two-column folder grid and no sideways scrolling.

<img src="docs/screenshots/mobile.png" alt="docman on a phone: system status with a bottom tab bar" width="260">

## How it works

```mermaid
flowchart LR
  NAS[(NAS share over SMB)] -- scan: size and mtime --> Worker
  Worker -- OCR, thumbnails, previews, SHA-256 --> PG[(Postgres index)]
  Worker -- documents --> MS[(Meilisearch)]
  Web[FastAPI + htmx web app] --> PG
  Web --> MS
  Web -- approved uploads, moves --> NAS
  Web -. proposal .-> AI[Mistral, Anthropic, OpenAI or Ollama]
```

- A **scheduled rescan** (every 6 hours by default, plus a manual "Scan now") walks the share over SMB and compares size and modified time. Only new or changed files are processed again.
- A **worker** runs the jobs from a Postgres queue: OCR with Tesseract and Poppler, Office previews with LibreOffice, thumbnails with Pillow and ffmpeg, and fingerprints.
- The **web app** serves everything from the local index and only touches the NAS to stream a file or to write something you approved.

## Quick start (Docker Compose)

```sh
git clone https://github.com/woutersf/docman.git && cd docman
cp .env.example .env     # fill in the secrets: openssl rand -hex 32
docker compose up -d --build
```

Open `http://<host>:8080` (or the `WEB_PORT` you set in `.env`), log in with `ADMIN_PASSWORD`, then open **Settings**:

1. Enter the SMB host, share, user and password and press **Test connection**. Write access is needed for uploads and duplicate moves.
2. Set the Finder link base, for example `smb://nas.local/documents`.
3. Pick an AI provider and key, and edit the filing prompt.
4. Press **Rescan everything**. The first index of a large archive can take a while on old hardware. Search works by file name immediately and by content as OCR finishes.

### Try it safely with a sandbox NAS

```sh
docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d
```

This adds a local Samba share. In Settings use host `samba`, share `documents`, user `tester`, password `testpass`, then rescan. Approved uploads and duplicate moves land in `./data/sandbox` on your machine, so nothing touches a real NAS.

## Settings you can change

| Setting | What it does |
|---|---|
| SMB host, share, user, password | The NAS to index. The password is stored encrypted. |
| Rescan interval | Minutes between automatic scans, `0` for manual only (default 360). |
| Folders to skip | Folder names or exact paths that are never indexed, applied right away. |
| Skip files larger than | Skip very large files for OCR and previews (default 200 MB). |
| OCR languages and pages | Tesseract language codes and the page limit per PDF. |
| Delete moved duplicates after | Days before quarantined duplicates are removed, `0` to keep forever (default 30). |
| AI provider, model, key | Mistral, Anthropic, OpenAI or Ollama. |
| Filing prompt | Your own rules for where documents go and how files are named. |

## FAQ

### Does docman move or copy my files into its own storage?
No. Your files stay on the NAS in your own folders. docman reads them over SMB to build its index and only writes when you approve something: a filed upload, a new folder, or a duplicate move.

### Is browsing and search really fast, even when the NAS is slow?
Yes. The folder tree, listings, thumbnails and search all come from a local Postgres and Meilisearch index. The NAS is only contacted to open or download a file.

### Which NAS and file types does it support?
Any SMB share. It is built and tested against a Synology NAS, and Synology folders like `@eaDir` and `#recycle` are ignored. It handles PDF, images including HEIC and PSD, Illustrator (AI) files saved with PDF compatibility, Office documents, text and common video formats.

### Is my data sent to an AI service?
Only when you upload a file for filing. Then the file name and the first few thousand characters of its text go to the provider you chose. Browsing, search, OCR and duplicate detection never leave your machine. Choose Ollama to keep the filing step local too.

### Can the AI file things wrongly or create a mess?
It only proposes. You approve, edit or cancel every file, and new folders are created only after you confirm. The AI is told to prefer existing folders, keep your naming pattern, never invent a day it does not know, and fall back to an inbox folder when unsure.

### Will docman delete my duplicates?
Never on its own, and never without a way back. Extra copies are moved to `_Duplicates` on the NAS with their original path. You can cancel and keep every copy. Moved files are removed only after the number of days you set, and only the ones docman moved itself.

### How does it find duplicates?
By SHA-256 of the file content, so renamed copies are found and different files are never mixed up. Near-duplicates (the same photo at another size, the same text in another format) are not detected yet.

### Does it behave like a normal website?
The pages are server-rendered with real links, so the back button, middle click and "open in new tab" work. htmx only swaps the main area, and the small script file adds extras such as drag and drop and busy indicators. Forms still work without it.

### How many documents can it handle?
It is designed for archives up to about 50,000 files and runs on modest hardware, such as an old laptop running Linux. Only new or changed files are processed again after the first scan.

### Is it multi-user?
No. It is a single-user tool for a trusted network, with one admin login. Put it behind a reverse proxy with TLS if you expose it beyond your LAN.

### Does it look good on a phone?
Yes. The mobile layout has a bottom tab bar and a two-column folder grid, and every page is checked for sideways scrolling.

### Can I open the containing folder in Finder?
Yes. Every document page has an **Open folder in Finder** link (an `smb://` URL) and a **Copy SMB path** button.

## Notes

- Document text is stored in your own Postgres and Meilisearch volumes. Back up the `pgdata` volume. The schema is created on start and small migrations run automatically.
- Not yet: near-duplicate detection, multi-user accounts, per-folder permissions.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

## Author

Made by [Frederik Wouters](https://frederikwouters.be). Questions or improvements: open an issue or pull request.
