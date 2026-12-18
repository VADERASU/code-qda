#!/usr/bin/env python3
"""Rename unnamed speakers in existing transcripts: SPEAKER_00 -> SPEAKER_A.

build_tx.py names a speaker nobody has named with a letter, so that the
review keys (1, 2, ...) do not sit beside SPEAKER_00, SPEAKER_01, ... and look
off by one. Transcripts built earlier still carry the numbered names. This
renames only speakers whose name is still their cluster id. Cluster ids, the
edit log and review status are left exactly as they are.

The speaker labels are in the .md that codes are applied to, so the .md is
re-rendered and code annotations and notes move with their segments, as after
any edit. A transcript is skipped if its .md was changed outside the app or if
any annotation or note could not be moved exactly.

code-qda's write lock is held inside the server process, so this script cannot
take it. Run the script when nobody is editing or coding these transcripts.

    python pipeline/letter_speakers.py ../md/*.tx.json --dry-run
    python pipeline/letter_speakers.py ../md/*.tx.json
"""
import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
import txfmt  # noqa: E402


def renames(tx):
    """-> {cluster id: new name} for speakers still named after their cluster."""
    speakers = tx.get("speakers") or {}
    taken = {name.casefold() for name in speakers.values()}
    out = {}
    for key, name in speakers.items():
        new = txfmt.default_speaker_name(key)
        # A person may already have called someone SPEAKER_A. Two speakers with
        # one name would merge them in the .md, so leave that cluster numbered.
        if name == key and new != key and new.casefold() not in taken:
            out[key] = new
    return out


def letter(path, dry_run=False):
    """Rename one transcript's unnamed speakers. Returns a line to print."""
    stem = path.name[: -len(".tx.json")]
    tx = txfmt.load(path)
    change = renames(tx)
    if not change:
        return f"  {stem}: nothing to rename"
    old_md, old_spans = txfmt.render_md(tx)
    try:
        txfmt.check_markdown(path, old_md)
    except txfmt.MarkdownConflict:
        return f"  !! {stem}: {stem}.md differs from its transcript; skipped"
    tx["speakers"].update(change)
    new_md, new_spans = txfmt.render_md(tx)

    af = path.with_name(stem + ".annot.json")
    annotations = json.loads(af.read_text(encoding="utf-8")) if af.exists() else []
    annotations, moved, stale = txfmt.remap_annotations(
        annotations, old_spans, new_spans, old_md, new_md, set())
    # Notes on passages move the same way. A note about the whole document
    # has no offsets and stays as it is.
    nf = path.with_name(stem + ".notes.json")
    notes = json.loads(nf.read_text(encoding="utf-8")) if nf.exists() else []
    passages = [n for n in notes if isinstance(n, dict) and isinstance(n.get("start"), int)]
    _, _, stale_notes = txfmt.remap_annotations(
        passages, old_spans, new_spans, old_md, new_md, set())
    names = ", ".join(f"{key} -> {name}" for key, name in change.items())
    if stale or stale_notes:
        what = f"{stale} annotations" if stale else f"{stale_notes} notes"
        return (f"  !! {stem}: {what} would not move exactly; "
                f"skipped ({names})")
    if not dry_run:
        txfmt.save(path, tx)
        txfmt.write_text_atomic(path.with_name(stem + ".md"), new_md)
        if af.exists():
            txfmt.write_text_atomic(
                af, json.dumps(annotations, indent=2, ensure_ascii=False))
        if nf.exists():
            txfmt.write_text_atomic(
                nf, json.dumps(notes, indent=2, ensure_ascii=False))
    return (f"  {stem}: {names}; {moved} annotations moved"
            + ("  [dry run]" if dry_run else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("tx_files", nargs="+")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would change and write nothing")
    args = ap.parse_args()
    for name in args.tx_files:
        print(letter(pathlib.Path(name), args.dry_run))


if __name__ == "__main__":
    main()
