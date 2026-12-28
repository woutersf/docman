"""The sync engine against an in-memory Drive and an in-memory NAS."""
import hashlib
import itertools
import posixpath

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from docman import gsync
from docman.gsync import DItem, Engine, GuardError
from docman.models import Base, SyncItem, SyncPair

CLOCK = itertools.count(1000, 10)  # every write gets a later, clearly different modified time


class FakeDrive:
    def __init__(self):
        self.f = {}  # id -> dict(name, parent, dir, data, mod, trashed)
        self.n = itertools.count(1)
        self.f["root"] = dict(name="", parent=None, dir=True, data=b"", mod=0, trashed=False)

    def _new(self, name, parent, is_dir, data=b""):
        i = "id%d" % next(self.n)
        self.f[i] = dict(name=name, parent=parent, dir=is_dir, data=data, mod=next(CLOCK), trashed=False)
        return i

    def path_of(self, i):
        parts = []
        while i != "root":
            parts.append(self.f[i]["name"])
            i = self.f[i]["parent"]
        return "/".join(reversed(parts))

    def put(self, path, data):  # helper for tests: a file created on Drive
        parent = self.ensure_dir(posixpath.dirname(path))
        return self._new(posixpath.basename(path), parent, False, data)

    def tree(self):
        out = {}
        for i, f in self.f.items():
            if i == "root" or f["trashed"] or not self._alive(i):
                continue
            out[i] = DItem(id=i, path=self.path_of(i), is_dir=f["dir"], size=len(f["data"]),
                           md5="" if f["dir"] else hashlib.md5(f["data"]).hexdigest(), modified=f["mod"])
        return out

    def _alive(self, i):
        while i != "root":
            if self.f[i]["trashed"]:
                return False
            i = self.f[i]["parent"]
        return True

    def ensure_dir(self, rel):
        cur = "root"
        for part in [p for p in rel.split("/") if p]:
            nxt = next((i for i, f in self.f.items() if f["parent"] == cur and f["name"] == part and f["dir"] and not f["trashed"]), None)
            cur = nxt or self._new(part, cur, True)
        return cur

    def download(self, i):
        yield self.f[i]["data"]

    def upload_new(self, parent, name, local):
        i = self._new(name, parent, False, open(local, "rb").read())
        return self._d(i)

    def upload_update(self, i, local):
        self.f[i]["data"], self.f[i]["mod"] = open(local, "rb").read(), next(CLOCK)
        return self._d(i)

    def _d(self, i):
        f = self.f[i]
        return DItem(id=i, path="", is_dir=False, size=len(f["data"]), md5=hashlib.md5(f["data"]).hexdigest(), modified=f["mod"])

    def move(self, i, name, parent):
        self.f[i]["name"], self.f[i]["parent"] = name, parent

    def trash(self, i):
        self.f[i]["trashed"] = True

    def edit(self, path, data):
        i = next(i for i, d in self.tree().items() if d.path == path)
        self.f[i]["data"], self.f[i]["mod"] = data, next(CLOCK)

    def rename(self, old, new):
        i = next(i for i, d in self.tree().items() if d.path == old)
        self.f[i]["name"], self.f[i]["parent"] = posixpath.basename(new), self.ensure_dir(posixpath.dirname(new))

    def delete(self, path):
        i = next(i for i, d in self.tree().items() if d.path == path)
        self.f[i]["trashed"] = True

    def files(self):
        return {d.path: self.f[i]["data"] for i, d in self.tree().items() if not d.is_dir}


class FakeNas:
    def __init__(self):
        self.files = {}  # path -> (data, mtime)
        self.dirs = set()
        self.trashed = {}

    def put(self, path, data):
        self.files[path] = (data, next(CLOCK))
        self._dirs_for(path)

    def _dirs_for(self, path):
        d = posixpath.dirname(path)
        while d:
            self.dirs.add(d)
            d = posixpath.dirname(d)

    def walk(self):
        out = {p: (True, 0, 0.0) for p in self.dirs}
        out.update({p: (False, len(d), m) for p, (d, m) in self.files.items()})
        return out

    def read(self, rel):
        yield self.files[rel][0]

    def write(self, rel, chunks):
        self.put(rel, b"".join(chunks))

    def stat(self, rel):
        return len(self.files[rel][0]), self.files[rel][1]

    def md5(self, rel):
        return hashlib.md5(self.files[rel][0]).hexdigest()

    def rename(self, old, new):
        if old in self.dirs:
            for p in [p for p in self.files if p.startswith(old + "/")]:
                self.files[new + p[len(old):]] = self.files.pop(p)
            for p in [p for p in self.dirs if p == old or p.startswith(old + "/")]:
                self.dirs.discard(p)
                self.dirs.add(new + p[len(old):])
            self._dirs_for(new + "/x")
        else:
            self.files[new] = self.files.pop(old)
            self._dirs_for(new)

    def mkdir(self, rel):
        self.dirs.add(rel)
        self._dirs_for(rel)

    def rmdir(self, rel):
        if any(p.startswith(rel + "/") for p in list(self.files) + list(self.dirs)):
            return False
        self.dirs.discard(rel)
        return True

    def trash(self, rel, tag):
        self.trashed[rel] = self.files.pop(rel)[0]


@pytest.fixture
def env():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(eng, expire_on_commit=False)()
    pair = SyncPair(name="AE20", drive_folder_id="root", nas_path="AE20")
    s.add(pair)
    s.commit()
    drive, nas = FakeDrive(), FakeNas()

    def run(dry=False):
        e = Engine(s, pair, drive, nas, dry)
        e.run()
        return e

    return drive, nas, run, s


def nas_data(nas):
    return {p: d for p, (d, _) in nas.files.items()}


def test_first_run_merges_both_sides_and_is_stable(env):
    drive, nas, run, s = env
    nas.put("a.txt", b"A")
    nas.put("sub/b.txt", b"B")
    drive.put("c.txt", b"C")
    run()
    assert nas_data(nas) == drive.files() == {"a.txt": b"A", "sub/b.txt": b"B", "c.txt": b"C"}
    e = run()
    assert e.log == [] and e.stats["up"] == e.stats["down"] == 0  # nothing to do the second time


def test_identical_file_on_both_sides_is_adopted_not_copied(env):
    drive, nas, run, _ = env
    nas.put("a.txt", b"same")
    drive.put("a.txt", b"same")
    e = run()
    assert e.stats["adopted"] == 1 and e.stats["up"] == e.stats["down"] == 0


def test_rename_on_drive_renames_on_nas_without_download(env):
    drive, nas, run, _ = env
    drive.put("old.txt", b"X")
    run()
    drive.rename("old.txt", "new.txt")
    e = run()
    assert "new.txt" in nas.files and "old.txt" not in nas.files
    assert e.stats["renamed"] == 1 and e.stats["down"] == 0


def test_rename_on_nas_renames_on_drive_without_upload(env):
    drive, nas, run, _ = env
    nas.put("old.txt", b"X")
    run()
    before = {i for i in drive.tree()}
    nas.rename("old.txt", "new.txt")
    e = run()
    assert set(drive.files()) == {"new.txt"} and set(drive.tree()) == before  # same Drive file, new name
    assert e.stats["renamed"] == 1 and e.stats["up"] == 0


def test_move_between_folders_on_nas_moves_on_drive(env):
    drive, nas, run, _ = env
    nas.put("a/x.txt", b"X")
    nas.mkdir("b")
    run()
    nas.rename("a/x.txt", "b/x.txt")
    run()
    assert set(drive.files()) == {"b/x.txt"}


def test_folder_rename_on_drive_renames_folder_on_nas(env):
    drive, nas, run, _ = env
    drive.put("sub/one.txt", b"1")
    drive.put("sub/two.txt", b"2")
    run()
    i = next(i for i, d in drive.tree().items() if d.path == "sub")
    drive.f[i]["name"] = "renamed"
    e = run()
    assert set(nas.files) == {"renamed/one.txt", "renamed/two.txt"} and e.stats["down"] == 0


def test_folder_rename_on_nas_moves_files_on_drive(env):
    drive, nas, run, _ = env
    nas.put("sub/one.txt", b"1")
    nas.put("sub/two.txt", b"2")
    run()
    nas.rename("sub", "renamed")
    e = run()
    assert set(drive.files()) == {"renamed/one.txt", "renamed/two.txt"} and e.stats["up"] == 0
    assert not any(d.path == "sub" for d in drive.tree().values())  # the old, now empty folder is gone from Drive


def test_edit_on_nas_updates_drive_and_edit_on_drive_updates_nas(env):
    drive, nas, run, _ = env
    nas.put("a.txt", b"v1")
    drive.put("b.txt", b"v1")
    run()
    nas.put("a.txt", b"v2 from nas")
    drive.edit("b.txt", b"v2 from drive")
    e = run()
    assert drive.files()["a.txt"] == b"v2 from nas" and nas_data(nas)["b.txt"] == b"v2 from drive"
    assert e.stats["up"] == 1 and e.stats["down"] == 1


def test_edit_on_both_keeps_both_versions(env):
    drive, nas, run, _ = env
    nas.put("a.txt", b"v1")
    run()
    drive.edit("a.txt", b"drive edit")
    nas.put("a.txt", b"nas edit")  # later, so the NAS version wins the name
    e = run()
    assert e.stats["conflicts"] == 1
    assert nas_data(nas)["a.txt"] == b"nas edit" and drive.files()["a.txt"] == b"nas edit"
    copies = [p for p in nas.files if "Drive copy" in p]
    assert len(copies) == 1 and nas.files[copies[0]][0] == b"drive edit"
    run()  # the copy travels to Drive on the next run, then everything is quiet
    assert any("Drive copy" in p for p in drive.files())
    assert run().log == []


def test_delete_on_nas_goes_to_drive_trash_and_delete_on_drive_goes_to_nas_trash(env):
    drive, nas, run, _ = env
    for n in "abcdefghij":
        nas.put(n + ".txt", n.encode())
    run()
    del nas.files["a.txt"]
    drive.delete("b.txt")
    run()
    assert "a.txt" not in drive.files() and any(f["trashed"] for f in drive.f.values())  # trashed, recoverable
    assert "b.txt" not in nas.files and nas.trashed == {"b.txt": b"b"}
    assert run().log == []


def test_delete_on_drive_of_a_file_changed_on_nas_keeps_the_file(env):
    drive, nas, run, _ = env
    nas.put("a.txt", b"v1")
    run()
    drive.delete("a.txt")
    nas.put("a.txt", b"v2")
    run()
    assert nas.files["a.txt"][0] == b"v2" and drive.files() == {"a.txt": b"v2"}  # came back to Drive, nothing lost


def test_mass_vanish_is_refused(env):
    drive, nas, run, _ = env
    for i in range(20):
        nas.put("f%d.txt" % i, b"x%d" % i)
    run()
    nas.files.clear()
    nas.dirs.clear()  # as if the share was not mounted
    with pytest.raises(GuardError):
        run()
    assert len(drive.files()) == 20  # Drive untouched


def test_empty_drive_with_tracked_items_is_refused(env):
    drive, nas, run, _ = env
    for i in range(6):
        nas.put("f%d.txt" % i, b"x")
    run()
    drive.f = {"root": drive.f["root"]}
    with pytest.raises(GuardError):
        run()
    assert len(nas.files) == 6


def test_dry_run_changes_nothing(env):
    drive, nas, run, s = env
    nas.put("a.txt", b"A")
    drive.put("c.txt", b"C")
    e = run(dry=True)
    assert e.log and all(line.startswith("would:") for line in e.log)
    assert set(nas.files) == {"a.txt"} and set(drive.files()) == {"c.txt"}
    assert s.scalars(select(SyncItem)).first() is None


def test_name_that_smb_cannot_hold_is_made_safe():
    assert gsync.safe_name('a:b*c?.txt') == "a_b_c_.txt"
    assert gsync.safe_name("trailing. ") == "trailing"
