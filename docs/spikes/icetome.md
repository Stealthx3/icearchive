# Spike: publishing into IceTome (Phase 1)

**Result: IceArchive can publish into IceTome with Grimmory's own API.** Uploading, replacing an edition under
the same book, and keeping the archive away from users without access all work. Run on 26 Dec 2026 against
the lab's Grimmory, never the owner's live IceTome. The script is
[`spikes/icetome/spike.py`](../../spikes/icetome/spike.py); the raw results are in
[`spikes/icetome/results-2026-12-26.json`](../../spikes/icetome/results-2026-12-26.json).

## Setup

| | |
| --- | --- |
| Server | icesuite-lab's shared server guest, `grimmory@3.6` (`ghcr.io/grimmory-tools/grimmory:v3.6.0`), started with `icesuite labkit server up` |
| Grimmory answers | `GET /api/v1/version`: current `v3.6.0`, latest `v3.7.0` |
| Library | The lab's one generated library (5 test books, watch off, default naming) |
| Client | The spike script in `lab-icearchive-main`, Python standard library plus EbookLib; lab credentials piped from `server creds --pipe` into a private file in the guest, deleted afterwards |
| Books | Two editions of a synthetic "IceArchive Spike Yearbook 2025" EPUB (placeholder names only) |

Run twice. The second run made edition 2 larger, so the replace step could show whether stored sizes follow the
file. Both runs passed all 11 steps.

## What it proved

| Step | Result | Detail |
| --- | --- | --- |
| Sign-in | Pass | `POST /api/v1/auth/login` with user and password returns a 2-hour JWT (`Authorization: Bearer`); a refresh token comes with it |
| Upload | Pass | `POST /api/v1/files/upload` (multipart: `file`, `libraryId`, `pathId`) answers `204` with no body and **no book ID** |
| Book appears | Pass, after a rescan | With the library's watch off, the book appeared only after `PUT /api/v1/libraries/{id}/refresh`, about 18 s after upload. IceArchive must ask for a rescan, then find the book by title |
| File name | Note | Grimmory renames the file from its metadata: `IceArchive/IceArchive Spike Yearbook 2025/IceArchive Spike Yearbook 2025 - IceArchive.epub` (author folder, title folder) |
| Round trip | Pass | `GET /api/v1/books/{id}/download` returns the exact bytes uploaded (SHA-256 match) |
| Duplicate upload | Pass | Uploading the same book again is refused with `409 FILE_ALREADY_EXISTS`; Grimmory never overwrites or renames on upload |
| Replace | Pass | `PUT /api/v1/books/{id}/content?bookType=EPUB` with the new EPUB as the raw body answers `204`; the **same book ID** then serves edition 2 byte for byte |
| Stored size after replace | Note | The stored size stays at the old value (3 KB) until a library rescan, which corrects it (58 KB). Replace, then rescan |
| Metadata | Note | The EPUB's description was not shown at upload, after replace or after the rescan. Title and author were read. Phase 5 decides what metadata IceArchive sets and how (Grimmory's metadata endpoints) |
| Member access | Pass | A user assigned to the library could fetch the book (`200`), download it (`200`) and see it in their list |
| Outsider access | Pass | A user with no libraries got `403` on the book and its download, didn't see it in their list, and saw no libraries |
| Clean-up | Pass | The test book (and its file on disk) and both test users were deleted; the library is back to its 5 books |

## What it means for IceArchive

- **Publishing path (Phase 5):** sign in, upload the year's EPUB, request a rescan, find the book by title, and
  store its book ID. A later edition of the same year replaces the file under that ID and requests another
  rescan, so the book's place, readers' shelves and progress stay attached. The first upload of a year uses
  upload; every later edition uses replace. A 409 means the year is already there: switch to replace.
- **Redaction reaches the books** through a new edition: after a deletion or erasure, the next edition replaces
  the published file. How soon (at once, or at the next yearly run) is still Phase 3's call.
- **Access control is per library, by assignment.** A library that holds only the archive, assigned to the
  server's members, keeps it from everyone else on IceTome. Admins see every library.
- **IceArchive needs a Grimmory account** with upload, library access and metadata editing (replace needs
  `canEditMetadata`), assigned only to the archive library. Its password is one more secret file.
- **No API keys.** Grimmory offers passwords plus JWTs only (OPDS and Kobo have their own schemes). IceArchive
  signs in and refreshes; it never stores a token.
- **Books are plain files on IceTome.** Grimmory has no encryption at rest: uploads become ordinary files under
  the library's folder. Members' rights then depend on IceTome's volume (below) and on replacing editions.
- **Version.** The plan named Grimmory's API 3.5.0. The lab runs 3.6.0, and 3.7.0 is out. The calls used here
  are long-standing ones; Phase 5 pins the version IceTome actually runs and re-runs this spike on it.

## Questions only the live IceTome can answer (for the owner)

1. **Which Grimmory version does IceTome run?** IceTome's image is `ghcr.io/stealthx3/icetome:1.0.0-<Grimmory
   version>`; the spike passed on 3.6.0.
2. **Is IceTome's library volume encrypted on its host** (LUKS or similar)? Grimmory itself doesn't encrypt, so
   the published books, which carry members' messages, are as safe as that disk. This was the spike's open
   question; it can't be answered in the lab.
3. **The archive library:** may IceArchive create its own library on IceTome (a folder on IceTome's volume, watch
   off), or will the owner create it? Which IceTome users are the server's members, and are any of them admins
   (admins see every library)?
4. **IceArchive's account on IceTome:** the owner creates it (upload, download, edit metadata; only the archive
   library) and puts its password in IceArchive's secret file when Phase 5 starts.
5. **Sign-in mode:** if IceTome uses OIDC-only sign-in (IceSuite sign-in), password sign-in works only for admins
   in Grimmory 3.6. IceArchive's account would then need to be an admin, or the OIDC-only setting stays off.
   Which is it on IceTome?
