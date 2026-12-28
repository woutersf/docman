import pytest

from docman import ai, smb
from docman.extract import kind_of

CFG = {"smb_host": "nas", "smb_share": "docs", "smb_root": "Archive"}


def test_unc_builds_windows_path():
    assert smb.unc(CFG, "a/b.pdf") == "\\\\nas\\docs\\Archive\\a\\b.pdf"
    assert smb.unc({**CFG, "smb_root": ""}, "") == "\\\\nas\\docs"


def test_clean_rel_blocks_traversal():
    with pytest.raises(ValueError):
        smb.clean_rel("a/../../etc")
    assert smb.clean_rel("/a//b/") == "a/b"


def test_parse_answer_strips_fences_and_illegal_chars():
    raw = '```json\n{"folder": "Education/Master", "filename": "2020: Diploma?.pdf", "reason": "x"}\n```'
    out = ai.parse_answer(raw, "scan.pdf")
    assert out == {"folder": "Education/Master", "filename": "2020 Diploma.pdf", "reason": "x"}


def test_parse_answer_rejects_traversal():
    with pytest.raises(ValueError):
        ai.parse_answer('{"folder": "../x"}', "a.pdf")


def test_kind_of():
    assert kind_of("PDF") == "pdf" and kind_of("docx") == "office" and kind_of("zip") == "other"


def test_ignored_names():
    assert smb.is_ignored("@eaDir") and smb.is_ignored("~$tmp.docx") and not smb.is_ignored("a.pdf")


def test_extension_is_forced_to_original():
    out = ai.parse_answer('{"folder": "Officieel", "filename": "2020-06-30 Diploma.pdf"}', "scan.txt")
    assert out["filename"] == "2020-06-30 Diploma.txt"
    out = ai.parse_answer('{"folder": "Officieel", "filename": "2020-06-30 Diploma"}', "scan.PDF")
    assert out["filename"] == "2020-06-30 Diploma.PDF"


def test_folder_name_cleaning():
    from docman.jobs import clean_folder_name
    assert clean_folder_name('  2026 / Ski: "trip"? ') == "2026  Ski trip"
    assert clean_folder_name("..hidden") == "hidden"
    with pytest.raises(ValueError):
        clean_folder_name("..")
    with pytest.raises(ValueError):
        clean_folder_name("  /// ")


def test_exclude_matching():
    pats = smb.parse_excludes("_Duplicates\n Officieel/Huis/ ,\n\n")
    assert pats == ["_duplicates", "officieel/huis"]
    assert smb.is_excluded("_Duplicates", "_Duplicates", pats)
    assert smb.is_excluded("docs/_duplicates", "_duplicates", pats)  # any depth, any case
    assert smb.is_excluded("Officieel/huis", "huis", pats)
    assert not smb.is_excluded("Other/huis", "huis", pats)  # path entries are exact
    assert not smb.is_excluded("docs", "docs", pats)


def test_heic_is_an_image_that_needs_conversion():
    from docman import extract
    assert extract.kind_of("HEIC") == "image"
    assert "heic" in extract.BROWSER_UNSAFE


def test_duplicate_keeper_prefers_a_descriptive_name_in_a_specific_folder():
    from types import SimpleNamespace as N
    from docman import dedupe
    good = N(id=1, name="2026-01-05 Energy bill.pdf", path="documenten/2026/2026-01-05 Energy bill.pdf", mtime=200)
    junk = N(id=2, name="IMG_2041 (1).pdf", path="documenten/Downloads/IMG_2041 (1).pdf", mtime=100)
    assert dedupe.suggest([junk, good]) == 1
    older = N(id=3, name="a.pdf", path="x/a.pdf", mtime=100)
    newer = N(id=4, name="a.pdf", path="x/a.pdf", mtime=200)
    assert dedupe.suggest([newer, older]) == 3


def test_stream_reconnects_after_empty_read(monkeypatch):
    from docman import smb
    calls = {"n": 0, "reconnect": 0}

    def fake_read(cfg, rel, start, end):
        calls["n"] += 1
        if calls["n"] == 1:
            return iter(())  # stale connection: nothing comes back
        return iter([b"abc", b"def"])

    monkeypatch.setattr(smb, "_ensure", lambda cfg: None)
    monkeypatch.setattr(smb, "_read", fake_read)
    monkeypatch.setattr(smb, "reconnect", lambda cfg: calls.__setitem__("reconnect", calls["reconnect"] + 1))
    assert b"".join(smb.stream({}, "x", expect=6)) == b"abcdef"
    assert calls == {"n": 2, "reconnect": 1}
    calls.update(n=0, reconnect=0)
    assert b"".join(smb.stream({}, "x", expect=0)) == b""  # an empty file is not retried
    assert calls["reconnect"] == 0


def test_duplicate_detection_ignores_chosen_folders():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from docman import dedupe, settings_store
    from docman.models import Base, Node

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(eng, expire_on_commit=False)()

    def add(path, sha="a" * 64):
        s.add(Node(path=path, name=path.rsplit("/", 1)[-1], is_dir=False, size=10, sha256=sha))

    add("docs/report.pdf")
    add("Backup/old/report.pdf")      # inside a folder called backup, one level down
    add("projects/backup/report.pdf")  # a folder called backup at another depth
    add("backups/report.pdf")          # not the same name, must not match
    s.commit()
    assert dedupe.extra_copies(s) == 3  # nothing ignored yet: four identical files
    settings_store.save(s, {"dup_ignore_folders": "backup"})
    assert dedupe.extra_copies(s) == 1  # docs/report.pdf and backups/report.pdf remain
    groups, total, _ = dedupe.groups(s)
    assert total == 1 and sorted(f.path for f in groups[0].files) == ["backups/report.pdf", "docs/report.pdf"]
    settings_store.save(s, {"dup_ignore_folders": "docs\nbackups"})
    assert dedupe.extra_copies(s) == 1  # the two ignored ones leave Backup/old and projects/backup
    settings_store.save(s, {"dup_ignore_folders": "projects/backup, backups, docs"})
    assert dedupe.extra_copies(s) == 0  # only Backup/old/report.pdf is left, alone
    add("_Inbox/report.pdf")
    add("xInbox/report.pdf")
    s.commit()
    settings_store.save(s, {"dup_ignore_folders": "_inbox"})  # the underscore is not a wildcard
    assert sorted(f.path for g in dedupe.groups(s)[0] for f in g.files) == sorted(
        ["Backup/old/report.pdf", "backups/report.pdf", "docs/report.pdf", "projects/backup/report.pdf", "xInbox/report.pdf"])
