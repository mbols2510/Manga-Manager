# Covers

## Does Kavita use `cover.png` in a series folder?

No, not as of Kavita 0.9.1.6 (checked September 2026):

- The [scanner documentation](https://wiki.kavitareader.com/guides/scanner/) says image files named
  `cover`/`folder` are treated as a cover image *and excluded from parsing*, meaning they are not
  read as a page. It does not say they become the series cover.
- In the source, the only place that uses such a file as a cover is `ArchiveService.FindFolderEntry`,
  which looks **inside a CBZ**. The series cover itself comes from its first volume/chapter
  (`series.GetCoverImage()` in `MetadataService.UpdateSeriesCoverImage`). The scanner parsers only use
  `Parser.IsCoverImage` to *skip* loose cover files.
- Using a folder `cover.png` as the series cover is an open feature request:
  [Kavita discussion #3086](https://github.com/Kareadita/Kavita/discussions/3086).
- In 0.9.1 a loose `cover.png` even shows up under *Media Issues*
  ([issue #4906](https://github.com/Kareadita/Kavita/issues/4906)).

## What the service does instead

Kavita 0.9.1 added a two-step upload that avoids sending the image as base64:

1. `POST /api/Upload/upload-by-file` with the image as a normal multipart file. Kavita stores it in its
   temp folder and returns a file name.
2. `POST /api/Upload/series` with `{"id": <series>, "fileName": "<that name>", "lockCover": true}`.

Kavita's own code calls this the preferred path and base64 the legacy fallback. Manga Manager uses it automatically and falls
back to base64 once (and remembers) if Kavita answers 404/405.

The Suwayomi cover is Suwayomi's own file from its `thumbnails/<manga id>.*` folder, uploaded as it is (nothing is converted or
cached). The folder is *Settings > Paths and cache > Suwayomi thumbnails folder* (empty means `/suwayomi/downloads/thumbnails`);
only when a file is missing is the image asked from Suwayomi's API.

Which series get a cover: every series in an enabled `manga` library (Libraries page) whose cover is **not locked** and that
matches a Suwayomi manga. After the upload the cover is locked, so it is done once. Covers you uploaded yourself in Kavita are
locked too and are never touched. The work is done by the `pipeline-followup` job after a run that moved something and then every
`pipeline.housekeeping_minutes` (360). Novels and fanfiction use the EPUB's own cover, shown through Kavita.

## Tools > Covers

Each Kavita series in a manga library has a link: **automatic** (title and alias matching, a normal entry before an
official one), a manga **you chose**, or **unhooked** (no job touches its cover). Links affect covers only, not aliases or
where chapters are filed. **Monthly** refreshes the cover every 30 days when the link or the Suwayomi image changed; it is
on for series whose cover Manga Manager set before. The first scheduled run is 30 days after the update. **Set now**
uploads at once, also for a series that is not on monthly. A cover you set by hand on a monthly series is replaced once
the Suwayomi image or the link changes: unhook it or untick Monthly to keep it.

## Settings

Settings > **Covers** (stored in the database, applied on the next pass):

| Setting | Default | Meaning |
|---|---|---|
| `covers.enabled` | on | turn the whole cover step off |
| `covers.monthly` | on | refresh the switched-on series every 30 days |
| `covers.lock` | on | off = leave covers unlocked; uploads are then tracked in the `cover_uploads` table and repeated only when the Suwayomi image changes |
| `covers.write_file` | off | also write a cover file into each series folder (for other readers; Kavita does not use it). It never overwrites an existing `cover.*` file |
| `covers.file_name` | `cover.png` | name of that file |

## Covers in notifications and on the dashboard

ntfy and Discord fetch covers without a login, so notifications carry signed links to the dashboard
(`/thumb/<Suwayomi id>.png?s=...`, `/kcover/<Kavita series id>.png?s=...`); they need *Settings > Notifications > Dashboard link in
messages* to be set to a public https address. See [how-it-works.md](how-it-works.md#cover-links-in-notifications). Covers of
the 18+ libraries (`ui.mature_categories`) get a decorative frame and the blur libraries (`ui.blur_categories`) are veiled on the
Updates page.
