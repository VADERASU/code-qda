# Code-QDA

A browser-based tool for qualitative coding of transcripts and PDFs. Open a
document, select a passage, and apply a code from a shared codebook. You
can also check a timestamped transcript against its recording. The app runs on
Python's standard library. Use it locally or host it with invite-only accounts.
[Hosting for collaborators](#hosting-for-collaborators)

## Get started

```sh
python3 app.py
```

The app creates an `md/` directory on first start. Put your `.md` transcripts
there, open [http://localhost:8000](http://localhost:8000), and select one
under **Files**. Refresh the page after adding files.

`make run` is another way to start the app. To use port 8001, run
`python3 app.py 8001` or `make run PORT=8001`. Local mode runs without accounts
and accepts requests from this computer only.

## Folders and PDFs

In **Files**, enter a folder path such as `Interviews/May` before choosing
**Upload**. The first upload creates the folders. Leave the field blank for
the project root. Expand or collapse folders by clicking their names.
Documents in different folders can share a filename. All folders share the
project codebook, membership and recording library.

You can also place files in subfolders of the project data directory and
refresh the page. Choose **Import** beside a new `.pdf` to extract its text.
An uploaded PDF imports immediately. The app keeps the original available
through **PDF ↓** and saves a Markdown copy with numbered page headings.
Code the text as usual. Check OCR, tables and multi-column reading order
against the original before quoting passages. If you move a document on
disk, move its matching files together and update any bookmarks.

The reader displays figures inline. For olmOCR references such as
`![Golf experiment](page_1096_1342_410_180.png)`, it uses the preceding
`## Page N` heading to find the matching PDF page. When DocLayout-YOLO
is available, the server detects figures on that page and uses the OCR
position to choose the closest diagram. It leaves a small margin around
labels and avoids adjacent captions. If detection is unavailable or finds
no figures, the reader uses the original OCR coordinates. Check ambiguous
crops against the PDF, especially on pages with several figures.

When OCR keeps numbered captions such as `FIGURE 1.3` but omits all image
links on a page, the reader can recover the diagrams from the PDF. It
matches captions to detected figures from left to right within each row,
then top to bottom. If the counts differ, it leaves the captions alone.
This adds images only in the reader and preserves the Markdown and coding
offsets.

If the page also lacks captions, the reader checks figure numbers mentioned
in the prose against the printed captions on that PDF page. This uses
DocLayout-YOLO and an optional local `tesseract` executable with English
language data. A unique match appears with its printed caption above the
first paragraph that mentions it. Stacked diagrams with separate side
captions can be split at a blank band between them. If the number cannot
be verified, the reader leaves the text alone.

Existing imports work without another OCR run. The server caches up to
32 MB of figure crops in memory and discards them on restart. You can
also place PNG, JPEG, WebP or GIF files beside the Markdown or in a
subfolder. A matching image file takes precedence over automatic crops.
The reader never fetches remote images.

The optional detector runs locally and stops after two idle minutes. It uses
an NVIDIA GPU when PyTorch finds one, and the CPU otherwise or when the GPU
is out of memory. Set `CUDA_VISIBLE_DEVICES=` (empty) to keep it on the CPU. By default it uses `/opt/conda-envs/olmocr/bin/python` and the
cached DocLayout-YOLO-DocStructBench weights under
`/var/cache/olmocr/huggingface` (or `HF_HOME`). To use a different local
installation, set `QDA_LAYOUT_PYTHON` to the interpreter with
`doclayout_yolo` installed and `QDA_LAYOUT_MODEL` to a trusted local
`.pt` file. Set `QDA_LAYOUT_MODEL=off` to disable detection.

If a PDF already contains garbled text, choose **Clean OCR** beside
**Reading**. This runs olmOCR on every page, including pages with an existing
text layer. Review the editable result and choose **Save changes** or
**Cancel**. Saving replaces the coding text, including previous manual
corrections. The original PDF stays intact. Saving the OCR review creates
a matching `.ocr.json` file and hides **Clean OCR** for that document.
**Edit** remains available for further corrections.

Choose **Edit** to correct Markdown in the reading pane. The editor opens
at the passage you're reading and keeps your font, width and spacing.
Use **Save changes** (Ctrl+S or ⌘S) to resume reading at the edit, or
**Cancel** (Esc) to discard changes and return to where you started.

**Edit** and **Clean OCR** require a connection to the server. Codes follow
unchanged passages when the app can locate them safely. If a coded passage
changes or becomes ambiguous, the app keeps the draft open and refuses the
save. For timestamped transcripts use **Verify against audio** to keep
timings in sync.

PDF processing runs on the machine hosting the app. Poppler extracts
embedded text and separates scanned pages. Install it with
`sudo apt install poppler-utils` on Debian or Ubuntu or `brew install poppler`
on macOS. For scans, make the `olmocr` command available on the server's
`PATH` with a compatible GPU, vLLM and the default model already cached.
The app uses offline inference and starts one local olmOCR process per
document, sending only pages without embedded text. Loading the model
can take a minute. The server handles one OCR job at a time.

To exercise the GPU with a synthetic mixed PDF, run
`QDA_TEST_OLMOCR=1 python3 -m unittest discover -s tests -p test_documents.py`.

PDFs are limited to 32 MB, 300 pages, and one million extracted characters
including headings. Split larger documents before importing. OCR can run
for as long as it reports progress. The server stops the job after five
minutes without a model-ready signal, advancing page counts, or a completed
batch. Other file types work without the PDF tools.

## Coding transcripts

- **Reading** in the transcript toolbar adjusts font, text size, line spacing,
  background, and code marks. Transcripts start at 20 px with moderate spacing
  and light annotation fills. Choose underlines or hide the marks for a quieter
  reading view; coded passages remain inspectable. Preferences stay in this
  browser across files and refreshes. On a phone, tap **⋯** at the top right
  and choose **Reading settings**. Font, size, and spacing also apply to the
  audio verification text. **Reset reading preferences** restores the defaults.
- **Resize Files** by dragging the divider above Codes. Files starts compact
  and scrolls independently, leaving most of the sidebar for Codes.
- **See how far coding has got** in the Files list. A hollow circle means not
  coded, a partly filled one means being coded, and a solid green one means
  mostly coded. Mostly coded means the farthest coded passage is at least 80%
  of the way down. Hover a file for the exact share, its number of codings,
  and its last change. Beside each name are who made the last change and
  when, either a coding or a transcript correction. Codings made before this
  feature, and removals, aren't recorded. The list refreshes after each save
  and when you return to the tab.
- **Open a transcript** to resume at its farthest-down coded passage, which
  is placed at the top of the pane so the uncoded text follows.
  The URL includes `?file=...` so refreshing or bookmarking reopens that transcript;
  browser Back and Forward follow transcript selections.
  Transcripts with no codes start at the beginning.
- **Select any text** to get a popover and type a code name. Click a suggestion,
  or select one with the arrow keys and press Enter or **Apply**. An unambiguous,
  exact name is selected automatically. When no existing codes match, Enter or
  **Apply** creates the typed code. Otherwise, choose **+ Create new code**.
  The selected text is also copied to the clipboard, ready to paste into the
  code name.
- **To file a new code under an existing one**, open the popover with nothing
  typed and press **›** beside a code, then go deeper the same way. The trail
  above the field goes back up; Tab on a highlighted code opens it, and
  Backspace in the empty field goes up a level. Inside a code, search looks
  only below it, and a name you type becomes a code there, in its color.
  `Parent / Child` typed in the field still works too.
- **On a phone or tablet**, long-press to select a passage and drag the
  handles to adjust it. A **Code selection** bar then appears at the bottom
  of the transcript; tap it to open the same popover. Tap a highlight to pin
  its card. On a phone, the code popover sits along the bottom of the screen
  above the keyboard, and the sidebar is hidden: tap the ☰ button at the
  top left to open Files and Codes. The icons at the top right open Passages
  and Notes; **⋯** holds **Edit**, **Clean OCR**, **Verify against audio** and
  **Reading settings**. On a tablet the sidebar sits beside the
  transcript, and the same button hides or shows it.
- **Drag a code onto another** in the sidebar to nest it. Drop between codes
  to place it at that level, including promoting a subcategory between roots.
  A blue line shows the insertion point. Child codes inherit their parent's
  color. Promoted codes keep their color, and you can recolor any top-level code.
- **Click a code** in the sidebar to go to its first passage in the document.
  A stepper then appears above the transcript: **‹** and **›** go through the
  passages coded with it or its subcodes, and **List** shows them all. The
  current passage stays highlighted until you press **×**.
- **List and search passages** with **Passages** in the file bar (the list icon
  on a phone), or by clicking the count beside a code. The list is in document
  order. Search the passages' text, or choose a code to see only its branch.
  Click a passage to go to it; the stepper then follows the same list. To
  resize, move or remove a coding, use the card on its highlight.
- **Used here**, beside the Codes heading, limits the sidebar to the codes
  applied in the open document and their parents. While it is on, **Search
  codes** covers only those codes. Your choice is kept in this browser.
- **Collapse all codes** beside the Codes heading closes the open branches.
  Click the same button to expand them again. The sidebar first opens with
  every branch closed, showing only the top-level codes; later saves and
  reloads of the codebook keep whatever you have opened.
- **Edit codes** from either the overview or a transcript. On touchscreens,
  tap **⋯** for code actions. On desktop, hover over a code to see them.
  Choose **Rename code** or **edit** to rename it. Click a root's color block
  to recolor it. You can delete a branch only if no code in it has a coding,
  a codebook memo or a reference from a passage note.
- **Write a codebook memo** for a definition, examples or a decision about when
  to apply a code. On a phone, tap **⋯** beside the code and choose **Add
  codebook memo**. On a computer, hover over the code and click the page icon.
  A blue page icon marks codes with memos. Select it to read or edit the
  shared text. **Clear** followed by **Save memo** removes it.
- **Merge a code** using **merge** or **⋯ → Merge into another code**,
  then choose the code that takes over. Its codings in every transcript move to that code
  (a coding that would repeat one already on the same passage is dropped), its
  sub-codes move under it, and the merged code leaves the codebook. Notes
  about the merged code follow it. The receiving code keeps both codebook memos,
  with the incoming memo under the old code name if they differ. The dialog
  says how many codings will move before anything changes. Each merge first
  copies the files it rewrites to `md/.backups/`, and is logged in
  `md/code-merges.json`.
- **Search codes** at the bottom of the sidebar to filter by name or path,
  including unused codes. Both searches ignore separator differences. For
  example, `sim to real` and `sim real` both find `sim-to-real`. Code-name matches
  rank above ancestor matches in suggestions. If there are no literal matches,
  suggestions can match small spelling mistakes. If the full phrase still
  finds nothing, search looks for complete code names within it. For example,
  `immigrant visas` can suggest `Visa`. Press **Esc** to clear the search.
- **Hover coded text** for a compact preview of its codes. **Click a code** in
  the preview to pin the card, reveal that coding's operations, and show the
  code in the codebook in the same click. Click another code
  to switch its operations and codebook entry. Clicking the transcript
  highlight also pins the card; choose a code when passages overlap.
  Point to a row (or focus its controls) to outline that code's full passage.
  Use **⋯** to move or remove a coding or add another code to the same passage.
  Use **Undo** to restore a removed coding.
  **Esc**, the close button, or clicking outside closes the card. Keyboard
  users can Tab to a highlight and press Enter or Space to inspect it.
- **Resize a coded passage** with **Adjust passage** in its annotation card.
  Every code on exactly that passage moves with it. If passages overlap,
  choose a code first to pick its passage. Drag either handle, which snaps to
  whole words, or select the replacement text, then click **Save**.
  **Cancel** or **Esc** discards the preview. For part of a word, select the
  text, hold **Alt** while dragging, or focus a handle and use the Left/Right
  arrow keys (with **Ctrl** or **Option** they move by whole words).
- **Add a passage note** by choosing **Add passage note** in a coded passage's
  card. A note belongs to the passage, whichever codes are on it. A yellow marker in the margin shows each passage
  with notes. Click it to read the notes, reply, or edit or delete your own
  comments. A note stays until all of its comments are deleted. **Notes** in
  the file bar lists every note in the document. Choose **+ Add document
  note** there to comment on the whole document. Everyone in the project sees
  every note.

  Notes move with their passage when the text is corrected. When you resize a
  passage, its notes move with it.
  Removing a coding never removes a note. If a correction changes the noted
  words themselves, the note keeps its original quote and appears under
  **Text changed since** in the Notes list.
- **Find notes for a code** from the Codes sidebar in a document or the
  overview. Hover over a code and click **notes**, or tap **⋯ → View related
  notes** on a phone. This shows every note on the exact passages currently
  marked with that code. Each search covers the selected code only.
  Search text, replies, authors or filenames. The search
  starts across the entire project when online. **Current document** works
  offline and includes changes waiting to sync. Select a result to read the
  thread, then **Back to results** to continue with the same filters.
- **The overview** shows code counts across the project. Open the project URL
  without `?file=...` to see it. Click a code to read its memo and passages.
  Passages appear in source order under collapsible document headings. Codes
  on exactly the same words share a passage. The count of codings includes
  each application of the selected code and its subcodes.
  - The strips show where passages fall from the start to the end of each
    document. Select a row to jump to that document. **Include subcodes**
    switches between the whole branch and the selected code alone.
  - Choose **With notes** or **Co-coded** to narrow the list. Select a code
    label to find passages with that code on the same words. **Overlaps**
    labels find passages that share only part of a selection.
  - **More context** adds the preceding and following paragraphs. A single
    passage opens with that context already visible. Select the excerpt or
    **Open source** to read the document. Browser Back restores the list.
  - Expand a note to preview the discussion. **Pin** passages and choose
    **Compare** to read them together. **Recode** moves a coding to another
    existing code. **← Codebook** returns to the map.
- **The codebook map** fills the main pane in the overview, in one of two
  views (the choice is remembered in this browser):
  - **Treemap** draws every code as a tile nested in its parent's. Set **Tile
    size** to **Coded passages** or **Number of codes**.
    Labels can wrap or turn sideways to fit. Hover a tile to see its full name
    in the action bar.
    The map tries alternate layouts when tiles get too thin to hover.
    Hatched tiles are unused, and **N direct** is the share coded with a
    parent itself rather than one of its children. Tiles go **Largest first**,
    or **By color**: the categories of each color share a framed block, the
    blocks in the palette's ColorBrewer order (light then dark blue, green,
    red, orange, purple, then yellow and brown). A branch too small to open
    shows **+N** for the codes inside; click it, or any branch's open ground,
    to zoom in, and use the trail above the map to zoom back out. Drag a tile
    onto another to nest it, or onto **All codes** in the trail to make it
    top-level.
    On a phone the top-level tiles are large enough to read and tap, and the
    codes nested in them are drawn inside, with **+N** for those too small to
    name. A tile marked **›** opens as a whole; inside, **Coded directly**
    holds the passages on the parent itself. Scroll down for the
    smallest codes, drawn larger than their share so their names fit.
    **Tile size** and **Order**
    are behind **Options**. Turned sideways it works the same way; a tablet
    gets the full treemap.
  - **Grid** gives each top-level code a card, flowing down and across the
    pane, with its codes indented beneath it over bars for their passage
    counts. **+N** shows the N codes folded under a code, and **−** folds
    them away. Drag a code onto another to nest it, or onto a code's top or
    bottom edge to place it before or after (a category's edge makes it a
    category).

  In both, click a code to browse its instances; codes also drag between the
  map and the sidebar. In the treemap, rest the pointer on a code (or focus
  it) for **rename**, **+ child** and, for unused codes, **delete**; the grid
  leaves those to the sidebar, as does using either by touch (**⋯** beside the
  code). **F2** renames the focused code in either.
  Searching the sidebar dims the map's other codes.
- **+ beside a code's edit button** adds a child beneath that code, at any
  nesting level. The **+** in the Codes heading adds a top-level code.
  Child codes inherit their parent's color. Codes appear even before they
  have annotations. **Prune** in the overview keeps codes with a coding, a
  codebook memo or a passage note anywhere in the project, along with their parents.
  Notes on changed text still count.

Coding changes save automatically. The status below **Search codes** shows
whether the save succeeded.

In hosted mode, opening a transcript while connected automatically saves its
text, codebook, annotations and notes in this browser. Figures follow in
the background. **Saving figures 3/11** counts them, and a cold server takes a few
seconds per figure. **Available offline** means you can reopen the transcript
on the same device and keep coding, figures included. On a phone the label
appears only while saving or offline. Offline edits
save to the device and sync when the app can reach the server again.
You can add notes, reply, and edit or delete your comments offline. Open **Notes** to retry a sync or copy text from a rejected change
before dismissing it. Audio verification needs a connection. Signing out
clears local copies, including unsynced drafts. When the server is updated,
the next page load brings the new version.

## Exporting

Choose **Export** above the codebook map. Exports read the project and never
change it.

- **Coded passages** is a CSV with one row per coding: quote, context, code and
  its full path, document, page or section, who coded it and when, and the
  notes on that passage. Transcripts add the speaker and the time in the
  recording. Limit it to one document, or leave out notes and coder names.
  To export one code, open it and choose **Export CSV**. That covers its
  subcodes unless **Include subcodes** is off.
- **Codebook** lists every code with its color, memo and number of codings, as
  CSV or Markdown. The Markdown marks each code with a square in its color and
  names the color beside each top-level code.
- **Project archive** is a zip of every document, coding and note, the
  codebook, both tables above, and checksums. Recordings are optional. To open
  it again, use its `documents/` folder as a project's data directory.
  Figures the reader crops from a PDF are saved as images where the Markdown
  refers to them, so other Markdown viewers show them too. Any that can't be
  saved are listed in `missing-figures.csv`. Figures the reader recovers from
  captions alone have no reference in the Markdown and aren't included.

A few things to know about the passages CSV:

- `start` and `end` count characters in the document's `.md` file from 0, so
  `text[start:end]` in Python is the quote.
- `audio_start` and `audio_end` are the times of the transcript rows the
  passage touches, not of its first and last word.
- `status` is `current` unless the coded text has changed or the code has left
  the codebook. Codings made before the app recorded coders have no
  `coded_by` or `coded_at`.
- A cell starting with `=`, `+`, `-` or `@` gets a leading `'`, so a
  spreadsheet can't run it as a formula.

Leaving out coder names doesn't anonymize an export. Speaker names, and names
spoken in the text, remain.

## Reviewing an existing transcript with matching audio

For local review, put the saved `.tx.json` in `md/` and the matching recording
in `bescribe/data/audio/` (create the directory if needed). Use the same
basename for both files, such as `interview-01.m4a` and
`md/interview-01.tx.json`.

From the repository root, run the command with your recording's path.

```bash
make prepare AUDIO=bescribe/data/audio/interview-01.m4a
```

The command reuses the saved transcript, including its corrections and review
history. It restores any missing Markdown and uses ffmpeg to prepare missing
playback audio in `md/audio/`. This path works without a GPU, model
installation, or Hugging Face token.

Start the app with `make run`, open the transcript, and click **Verify
against audio**. The view highlights spoken words and flags likely errors.

1. **Listen** by clicking **▶** beside a row. Click a word to
   start there, or press **Space** to pause or resume. Playback skips
   stretches of 2 seconds or more with no speech. Turn off **Skip silence** to
   hear everything, for example to listen for speech the transcript missed.
2. **Correct text** by double-clicking it or choosing **Edit**. Choose **Save**
   or press **Enter** to save. Choose **Cancel** or press **Esc** to discard the
   draft. You can replay the audio while the editor is open. Click a speaker name
   to change that row's speaker. If two people speak in one row, pause at the
   change of speaker and choose **Split**. Adjust the break with **Split here**,
   then choose **Save split**. Each new row stays in **Needs review** until you
   confirm or change its speaker. If a row is only noise or nothing in it can
   be made out, choose **Drop** or press **D**. Its text leaves the transcript,
   playback skips its audio, and the next row plays. **Restore** on the
   struck-through row puts it back.
3. Choose **Confirm**, or press **Enter**, to mark the outlined row correct
   and play the next row in the selected group. To change the speaker and move
   on in one step, press their number under **Said by**. **Confirm** appears
   only on rows in **Needs review**. **Enter** confirms any row.

The outlined row is the one keys act on. Clicking anywhere in a row selects
it, and stops audio that is playing a different row. While audio plays, the
outline follows it. **Space** plays the outlined row if the playhead is
elsewhere.

**Next goes to** (**Needs review**, **Edited**, or **Every row**) chooses where
confirming, **Previous**, and **Next** take you. The full transcript stays
visible, and the choice is remembered for each transcript. **Needs review (0)**
means there are no rows awaiting review in the queue. Choose **Every row** to
hear the whole interview, for example when its speaker labels are unreliable.
**↑** / **↓** always move to the adjacent transcript row.
Click **Back to coding** to return to the transcript.

Make corrections in the app so it can update the `.tx.json`, regenerate the
`.md`, and adjust code annotations. Recheck annotations on text you changed.

[Full controls and details](docs/audio-verification.md).

### If the app says audio is missing

You can still edit the transcript. For playback, use the file you have.

- For an **original recording** such as `interview-01.m4a`, run the
  `make prepare AUDIO=...` command above with that recording's path.
- For a **prepared playback file** such as `interview-01.16k.opus`, copy it
  into `md/audio/` using the filename shown in the app. If you started the
  app with `QDA_AUDIO_DIR`, use that directory. You can also use **Upload**
  in the Files list, which works the same way locally and hosted.

Reopen **Verify against audio** after adding the file.

[Transcribe new recordings](#transcribing-new-recordings).

## Hosting for collaborators

`python3 app.py --hosted` serves registered projects and requires sign-in.
The hosting guide walks through configuring the server and publishing the app
over HTTPS with Tailscale Funnel. [Hosting guide](docs/hosting.md)

- **Accounts.** Accounts are invite-only. You send each person a one-time
  link, and they choose a password.
- **Projects.** Each study is a separate project, and people see only the
  projects they've been added to. Anyone signed in can create a project and
  add people who already have accounts.
- **Sandbox.** Everyone has a private sandbox that starts with a made-up,
  partly coded practice interview.
- **Uploads.** Members add PDFs, transcripts (`.txt`, `.md`, `.tx.json`) and audio
  from the Files list. Uploads never replace an existing file.
- **Transcription.** Under **Recordings**, **Transcribe** runs the
  transcription pipeline on the server's GPU. The result is ready to verify
  against the audio.
  [Setting it up](docs/hosting.md#transcribing-recordings-on-the-server)
- **Edit history.** Transcript corrections and codings record the signed-in
  person's handle and the time.
- **Coding at the same time.** The server merges codebook edits by code.
  If your save conflicts with someone else's annotation changes to the same
  transcript, the app reloads it and offers your saved draft for download.

Manage accounts and projects from the **Admin** page or with
`python3 app.py admin --help`.

### Switch to public access with Funnel

Funnel makes the sign-in page public at the app's existing HTTPS URL. For
IRB-controlled projects, confirm the study protocol permits authenticated remote
access before enabling Funnel. [Hosting guide](docs/hosting.md#what-this-protects-against-and-what-it-doesnt)

Once the host has Funnel permission, run these commands from the account that
runs the code-qda service.

```sh
systemctl --user start code-qda
sudo tailscale funnel --bg --https=443 "unix:/run/user/$(id -u)/code-qda/http.sock"
tailscale funnel status
```

Confirm that Funnel is enabled on port 443. Open the HTTPS URL from a device
off the tailnet and verify that it shows the sign-in page and that signed-out
project API requests return `401`. [Verification checklist](docs/hosting.md#verification-checklist)

### Switch back to tailnet-only access

To close public Funnel access, run these commands on the host from the account
that runs the code-qda service.

```sh
sudo tailscale serve --bg --https=443 "unix:/run/user/$(id -u)/code-qda/http.sock"
tailscale serve status
```

The status should show the app's HTTPS URL followed by `(tailnet only)`.

### Stop sharing code-qda

On the host, remove the HTTPS route on port 443 with the command for the active
mode.

- **Tailnet-only (Serve)** — `sudo tailscale serve --bg --https=443 off`
- **Public (Funnel)** — `sudo tailscale funnel --bg --https=443 off`

Use `tailscale serve status` or `tailscale funnel status` to check the active
routes.

## Where the data lives

Local mode uses the Git-ignored `md/` directory. Hosted projects can use
private storage created by the app or existing directories registered for the
study. [Creating and registering projects](docs/hosting.md#creating-and-registering-projects)

```
md/
  codes.json                  ← shared codebook and memos
  code-merges.json            ← log of codes merged into others, if any
  .backups/                   ← copies taken before each merge
  interview-01.md
  interview-01.tx.json        ← transcript and review history, if present
  interview-01.annot.json     ← saved coding annotations
  interview-01.notes.json     ← document and passage notes, if any
  Reports/
    summary.pdf               ← original PDF
    summary.md                ← extracted text used for coding
    summary.annot.json        ← saved coding annotations
  audio/                      ← default local playback directory
```

In hosted mode, everyone edits the server's copy. For Git history, use a
separate private repository for project data and commit from the server. Move
study data through approved storage and keep recordings and playback audio
out of Git.

## Transcribing new recordings

The pipeline uses **MLX Whisper** on Apple Silicon with native arm64 Python
and **WhisperX** elsewhere (CUDA when available, CPU otherwise). MLX uses the
Apple GPU for transcription and runs alignment and speaker diarization on
the CPU.

The comparison stage (`bescribe/pipeline/second_opinion.py`) runs a second
model, Parakeet, in the `.venv-asr` environment that `make install-asr` builds.
Its first run downloads the model, a few GB, from Hugging Face. A cached
`.16k.parakeet.json` for a recording is reused instead.

Follow the pipeline setup to install the environments and configure model access
and the Hugging Face token. Put recordings in `bescribe/data/audio/` and use a
unique basename for each one. [Pipeline setup](bescribe/README.md#setup)

From the repository root, load the token and prepare the recordings. By default,
`make prepare` processes the `.m4a` files in `bescribe/data/audio/`. Use
`make prepare AUDIO=path/to/recording.m4a` for one file.

```bash
set -a
. bescribe/.env
set +a
make prepare
```

The pipeline transcribes new recordings, compares a second transcription,
refines word timings, and installs the transcript and playback audio. It
reuses completed stages and saved transcripts. When you see
**Preparation complete**, run `make run`.

`make list env` shows installed environments. `make help` lists commands.
`make list models` lists MLX Whisper sizes, the default, and examples for choosing
one with `MLX_MODEL=... make prepare`.

## Tests

- Run `make test` for the standard-library test suite.
- Run `make test-browser` for browser tests with headless Chromium. Set
  `CHROME=/path/to/chromium` if the runner needs an explicit browser path.
