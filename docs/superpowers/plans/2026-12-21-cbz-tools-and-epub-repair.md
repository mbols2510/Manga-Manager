# CBZ tools merge, series combining and EPUB repair (4.4.2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One "CBZ tools" page (edit pages, combine parts, combine series), a series-combining feature with cover choice, and EPUB repair in Media issues, released as 4.4.2.

**Architecture:** Reuse the existing services: `CombineService` (library/folder resolution, lock, trash via `to_trash`), `ui_common.page` and the Kavita cover proxy, and `MediaFixer` (Kavita Media Issues list, trash-then-swap, series rescan). New logic lives in two new modules (`combine_series.py`, `media_epub.py`); UI wiring is thin.

**Tech Stack:** Python 3.12, FastAPI, Jinja2 + htmx, SQLAlchemy async, Pillow, zipfile, pytest. Tests in `tests/v4/tools/`.

**Spec:** the design agreed in the conversation (recorded in the Global Constraints below; no separate spec file).

## Global Constraints

- Combine series: each source series = one volume; user sets the volume number per series; the chapters inside keep their own numbers.
- Source series are picked from Kavita library folders (`CombineService.series_folders`), each card shows the series cover (Kavita cover proxy in `ui_common.py`).
- Target = a NEW folder named by the user inside the chosen library: files named `<name> Vol 01 Ch 001.cbz`; ComicInfo `Series`, `Volume`, `Number` written.
- Cover is REQUIRED: an uploaded image file or one picked from the existing source covers; saved as `cover.<ext>` in the new folder.
- Originals go to the shared trash (`to_trash`, restorable from Doubles). A preview of every rename is shown before apply. Admin only (`admin_write`).
- CBZ editor and Combine CBZ become ONE page `/tools/cbz` with modes; the nav entry "Combine CBZ" is removed; `/tools/combine` redirects to `/tools/cbz?mode=parts`.
- EPUB repair applies ONLY the fixes a file needs: (a) repack with valid structure (`mimetype` first and stored; valid `META-INF/container.xml`), (b) repair malformed XHTML/XML, (c) drop broken manifest/spine/TOC/cover references, (d) re-encode unsupported/bad images. A file that needs nothing is reported, not rewritten. Original to trash, series rescanned, each file tried once, `media.auto_fix` covers EPUB too.
- Version 4.4.2 in `manga_manager/__init__.py`, `compose.yaml`, `README.md`, new CHANGELOG entry; local commit + tag `v4.4.2`, nothing pushed.
- Follow existing patterns; blocking file work goes through `asyncio.to_thread`; every path from the browser is resolved with `CombineService.resolve_dir` (no traversal).

## Review Focus

- Two source series given the same volume number: preview blocks it.
- Target folder name already exists or has path characters (`/`, `..`): refused.
- A source chapter file name that collides after renaming (same chapter number in two series, same volume impossible, but duplicates within one series): preview blocks.
- Uploaded cover that is not an image or is huge: refused with a message.
- EPUB that is not a zip, or has no readable content document: `RepairError`, original untouched.
- EPUB already valid: untouched, no trash entry.
- Series with non-CBZ files or no chapters: card marked not combinable.

## File Structure

- Create `manga_manager/app/tools/media_epub.py`: `repair_epub(src, dst) -> EpubReport`, `needs_repair(src) -> list[str]`.
- Modify `manga_manager/app/tools/media_issues.py`: `is_epub`, `is_repairable`, listing, `_repair_file` dispatch, `register_moved`.
- Modify `manga_manager/app/ui/templates/tools/media.html`, `_media_list.html`: wording "CBZ and EPUB".
- Create `manga_manager/app/tools/combine_series.py`: plan and apply for combining series.
- Modify `manga_manager/app/tools/combine_ui.py` (series routes), `combine.py` (expose service instance), `cbz_ui.py` (page), `ui_common.py` (TABS).
- Create templates `_series_pick.html`, `_series_plan.html`; modify `cbz.html` (mode tabs) and move content of `combine.html` into `_combine_parts.html`.
- Tests: `tests/v4/tools/test_media_epub.py`, `test_combine_series.py`, `test_cbz_tools_page.py`.

---

### Task 1: EPUB repair module

**Files:**
- Create: `manga_manager/app/tools/media_epub.py`
- Test: `tests/v4/tools/test_media_epub.py`

**Interfaces:**
- Produces: `class EpubReport` (dataclass: `repacked: bool`, `xml_fixed: list[str]`, `refs_removed: list[str]`, `images_fixed: list[str]`, `summary() -> str`); `needs_repair(src: Path) -> list[str]` (reasons, empty = fine); `repair_epub(src: Path, dst: Path) -> EpubReport` raising `media_fix.RepairError`.

- [ ] **Step 1: Write failing tests** with helper `make_epub(tmp, *, mimetype_first=True, bad_xhtml=False, missing_ref=False, bad_image=False)` that builds a minimal valid EPUB with zipfile. Tests: `test_valid_epub_needs_nothing` (`needs_repair == []`); `test_mimetype_not_first_is_repacked` (after repair, first entry is `mimetype`, stored, content `application/epub+zip`); `test_malformed_xhtml_is_fixed` (unclosed `<br>`/bare `&` -> parses with `xml.etree`); `test_missing_manifest_target_removed` (manifest item, spine itemref and nav/ncx entry for a missing file are gone); `test_bad_image_reencoded` (a `.jpg` entry holding PNG bytes or truncated data is re-saved as decodable image; undecodable image referenced -> removed with reference); `test_not_a_zip_raises_repair_error`; `test_no_content_document_raises`; `test_valid_epub_report_is_empty_and_dst_not_written`.
- [ ] **Step 2: Run** `pytest tests/v4/tools/test_media_epub.py -v` -> FAIL (module missing).
- [ ] **Step 3: Implement** `needs_repair` (checks: mimetype first/stored, `container.xml` parseable and rootfile exists, OPF parses, every manifest href exists, spine idrefs exist, every XHTML/NCX/OPF/nav parses, every image decodes) and `repair_epub` (fix only what `needs_repair` found; XML repair with `lxml.etree.XMLParser(recover=True)` if lxml is in `requirements.lock`, otherwise BeautifulSoup `xml`/`html.parser` re-serialisation from `beautifulsoup4` which is already a dependency; images via Pillow, same approach as `media_fix._to_png` but keep the original format when decodable; write dst with `mimetype` first stored, rest deflated; re-open dst and run `needs_repair` == `[]` as the final check).
- [ ] **Step 4: Run tests** -> PASS.
- [ ] **Step 5: Commit** `git add manga_manager/app/tools/media_epub.py tests/v4/tools/test_media_epub.py && git commit -m "Add EPUB repair"`.

### Task 2: EPUB in Media issues

**Files:**
- Modify: `manga_manager/app/tools/media_issues.py`, `manga_manager/app/ui/templates/tools/media.html`, `tools/_media_list.html`, `manga_manager/app/tools/settings.py` (label text of `media.auto_fix`)
- Test: `tests/v4/tools/test_media_issues.py` (extend)

**Interfaces:**
- Consumes: `repair_epub`, `needs_repair` from Task 1.
- Produces: `is_epub(path) -> bool`, `is_repairable(path) -> bool` (cbz, zip or epub) in `media_issues.py`.

- [ ] **Step 1: Write failing tests** following the existing fixtures in `test_media_issues.py`: `test_issues_lists_epub_files`; `test_fix_now_repairs_epub_and_trashes_original` (trash entry reason mentions repaired, file replaced, series scan requested); `test_register_moved_remembers_epub`; `test_epub_that_needs_nothing_is_reported_not_rewritten` (history status `failed`/info with detail "nothing to repair", file untouched, no trash).
- [ ] **Step 2: Run** them -> FAIL.
- [ ] **Step 3: Implement.** Replace the `is_cbz` filters in `issues`, `_run_pending`, `register_moved` with `is_repairable` (keep `is_cbz`). In `_repair_file` pick `repair_epub` for `.epub` (via `asyncio.to_thread`), else `repair_cbz`; both reports expose `.summary()`. For an EPUB with `needs_repair == []` raise `RepairError("Kavita lists it but nothing is wrong with the file structure")`. Update the page text and settings label to say "CBZ and EPUB". Note in the module docstring that the Kavita wiki lists the same classes of problem.
- [ ] **Step 4: Run** `pytest tests/v4/tools/test_media_issues.py -v` -> PASS.
- [ ] **Step 5: Commit** `git add -A manga_manager tests && git commit -m "Repair EPUB files in Media issues"`.

### Task 3: Combine series service

**Files:**
- Create: `manga_manager/app/tools/combine_series.py`
- Test: `tests/v4/tools/test_combine_series.py`

**Interfaces:**
- Consumes: `CombineService.library(id)`, `.resolve_dir(lib, rel)`, `.series_folders(lib)`, `.lock`, `combine_merge.CombineError`, `pipeline.moves.to_trash`, `archive.apply_changes/to_xml` (ComicInfo helpers used by `combine_merge.py`).
- Produces: `@dataclass SeriesSource(rel: str, volume: str)`; `@dataclass SeriesPlan(library_id, target_name, items: list[PlanItem], blocked: list[str], cover: str)` with `PlanItem(src_path, dest_name, volume, chapter, source_rel)`; `async def plan_series(svc, library_id: int, target_name: str, sources: list[SeriesSource]) -> SeriesPlan`; `async def apply_series(svc, plan: SeriesPlan, cover: bytes | None, cover_ext: str, cover_from: str | None) -> dict` returning `{ok, message, dest}`.

- [ ] **Step 1: Write failing tests** (tmp library with `CombineService` fixture as in existing combine tests): `test_plan_names_files_by_volume_and_chapter`; `test_duplicate_volume_blocks`; `test_target_exists_blocks`; `test_target_name_with_slash_blocks`; `test_fewer_than_two_series_blocks`; `test_apply_creates_folder_moves_files_writes_comicinfo` (Series/Volume/Number correct; originals in trash; source folders left empty of cbz); `test_apply_requires_cover`; `test_apply_with_uploaded_cover_writes_cover_file`; `test_apply_with_cover_from_source` (cover file path relative to a source folder, resolved with `resolve_dir`); `test_non_image_cover_refused`; `test_apply_rolls_back_on_failure` (force a failure mid-way; nothing half-left).
- [ ] **Step 2: Run** -> FAIL.
- [ ] **Step 3: Implement.** Chapter number comes from each source file's ComicInfo `Number`, else the existing parser in `combine_detect` (`natural_key`/`whole_label`). Copy each file into the new folder under a temp name, write ComicInfo changes (Series=target, Volume=volume, Number kept) via zip rewrite of only ComicInfo, then link into place, then trash originals; on any error remove the new folder. Cover validated with Pillow `Image.open().verify()`, max 20 MB, re-saved as `cover.<jpg|png|webp>`.
- [ ] **Step 4: Run tests** -> PASS.
- [ ] **Step 5: Commit** `git add -A manga_manager tests && git commit -m "Combine series into volumes"`.

### Task 4: Combine series routes and UI

**Files:**
- Modify: `manga_manager/app/tools/combine_ui.py`
- Create: `manga_manager/app/ui/templates/_series_pick.html`, `_series_plan.html`
- Modify: `manga_manager/app/ui/static/cbz-tools.js`, `cbz-tools.css`
- Test: `tests/v4/tools/test_cbz_tools_page.py`

**Interfaces:**
- Consumes: Task 3 API; `ui_common` Kavita cover proxy (look up its route name in `ui_common.py` before use) for card covers, falling back to a placeholder icon when the series has no Kavita id.
- Produces: routes `GET /tools/combine/series/list?library_id=` (cards with cover, name, chapter count, volume input), `POST /tools/combine/series/preview` (multipart: library_id, target, `rel[]`, `volume[]`; returns plan or blocked reasons), `GET /tools/combine/series/covers` (existing covers of the picked sources as selectable thumbnails), `POST /tools/combine/series/apply` (multipart incl. optional `cover` upload and `cover_from`; 400 when no cover).

- [ ] **Step 1: Write failing tests** with the app test client: list returns 200 with cover `<img>` per series; preview with duplicate volume returns 422 and the reason; apply without cover returns 400; apply as non-admin 403; happy path returns 200 and files exist.
- [ ] **Step 2: Run** -> FAIL.
- [ ] **Step 3: Implement** routes (admin routes use `admin_write`), templates (card grid: checkbox, cover, name, volume number input; below: target name, cover chooser = file input OR radio list of source covers; Preview button then Combine button with `hx-confirm`), small JS to enable Preview when 2+ checked and sync the radio and file input. Apply holds `svc.lock` and shows progress like `_combine_progress.html`.
- [ ] **Step 4: Run tests** -> PASS.
- [ ] **Step 5: Commit** `git add -A manga_manager tests && git commit -m "Series combining UI"`.

### Task 5: One CBZ tools page

**Files:**
- Modify: `manga_manager/app/tools/cbz_ui.py`, `combine_ui.py`, `ui_common.py`, `manga_manager/app/ui/render.py` (page subtitles), `manga_manager/app/ui/templates/cbz.html`
- Create: `manga_manager/app/ui/templates/_combine_parts.html` (content of `combine.html`'s body)
- Test: `tests/v4/tools/test_cbz_tools_page.py` (extend), `test_pages.py` if it asserts the tab list

**Interfaces:**
- Produces: `GET /tools/cbz?mode=edit|parts|series` (default `edit`); `GET /tools/combine` -> 307 redirect to `/tools/cbz?mode=parts`. The htmx fragment routes under `/tools/combine/...` keep their paths.

- [ ] **Step 1: Write failing tests**: nav `TABS` has no "combine" entry and "CBZ editor" is renamed "CBZ tools"; `/tools/cbz` renders three mode buttons and the matching panel for each `mode`; `/tools/combine` redirects; direct fragment routes still respond.
- [ ] **Step 2: Run** -> FAIL.
- [ ] **Step 3: Implement.** Mode switcher is a segmented control of three links (`?mode=`), server renders only the active panel (edit = current `cbz.html` content, parts = `_combine_parts.html` with its page actions, series = Task 4 UI). Page header actions are per mode. Keep `tab="cbz"` active in the tab bar. Page copy through the `unslop` skill (plain, no filler). Use the `impeccable` and `frontend-design` skills for the segmented control and the series card grid (match existing `royal.css` tokens, 44px touch targets, visible focus, no new colours).
- [ ] **Step 4: Run** `pytest tests/v4 -q` -> PASS.
- [ ] **Step 5: Commit** `git add -A manga_manager tests && git commit -m "Merge CBZ editor and Combine CBZ into one tool"`.

### Task 6: Verify and release 4.4.2

**Files:**
- Modify: `manga_manager/__init__.py`, `compose.yaml`, `README.md`, `CHANGELOG.md`

- [ ] **Step 1:** Run the full suite `pytest -q`; expected: all pass (report numbers).
- [ ] **Step 2:** Start the app (skill `run`), open `/tools/cbz` in all three modes and `/tools/media`, screenshot-check layout at desktop and ~390px width; fix visual problems.
- [ ] **Step 3:** Bump `4.4.1` -> `4.4.2` in the three files; CHANGELOG entry "4.4.2 - 2026-12-21" with Added (Combine series, EPUB repair) and Changed (CBZ editor and Combine CBZ merged; `/tools/combine` redirects). Write it plainly (unslop).
- [ ] **Step 4:** `git add -A` limited to the changed paths (not the stray `.swp` or `3.5.1.md` files), `git commit -m "4.4.2: CBZ tools, series combining, EPUB repair"`, `git tag v4.4.2`.
- [ ] **Step 5:** Report: what shipped, test counts, what was only visually checked, that nothing was pushed.
