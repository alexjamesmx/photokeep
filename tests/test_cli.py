import json
import shutil
import tomllib
import zipfile
import zlib
from pathlib import Path

import pytest

from photokeep import __version__, fsops, staging
from photokeep.cli import main
from tests.helpers import jpeg_bytes

needs_exiftool = pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool is not installed")

ROOT = Path(__file__).resolve().parent.parent


def test_version_flag(capsys):
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"photokeep {__version__}"


def test_version_has_one_source():
    # sync moves an app/ only to a copy whose version is lower, so a second, stale number would hide updates
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "version" not in project["project"] and project["project"]["dynamic"] == ["version"]
    assert project["tool"]["hatch"]["version"]["path"] == "photokeep/__init__.py"


def _takeout(path: Path, *, sidecars: bool = True) -> Path:
    # a year folder with two photos; `sidecars=False` leaves the second one without its sidecar
    year = "Takeout/Google Photos/Photos from 2024"
    meta = json.dumps({"title": "A.jpg", "photoTakenTime": {"timestamp": "1709632800"}}).encode()
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{year}/A.jpg", jpeg_bytes((10, 20, 30)))
        zf.writestr(f"{year}/A.jpg.supplemental-metadata.json", meta)
        zf.writestr(f"{year}/B.jpg", jpeg_bytes((90, 20, 30)))
        if sidecars:
            zf.writestr(f"{year}/B.jpg.supplemental-metadata.json", meta.replace(b"A.jpg", b"B.jpg"))
    return path


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and p.relative_to(root).parts[0] in ("originals", "trash", "sources", "log")}


@needs_exiftool
def test_import_dry_run_prints_the_summary_and_writes_nothing(lib, tmp_path, capsys):
    zip_ = _takeout(tmp_path / "t.zip")
    before = _tree(lib.root)
    assert main(["import", "takeout", str(zip_), "--into", str(lib.root), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "imported: 2" in out and "dry run: nothing changed" in out
    assert _tree(lib.root) == before
    assert not (lib.cache / "import").exists() or not any((lib.cache / "import").iterdir())


@needs_exiftool
def test_import_json_has_the_summary_keys_and_a_real_run_imports(lib, tmp_path, capsys):
    zip_ = _takeout(tmp_path / "t.zip")
    assert main(["import", "takeout", str(zip_), "--into", str(lib.root), "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert list(got) == ["imported", "versions", "edits", "live_clips", "already_in_library", "duplicates_in_source",
                         "skipped_deleted", "trashed", "album_links", "favorites", "bytes", "problems"]
    assert got["imported"] == 2 and got["problems"] == []
    assert sorted(p.name for p in (lib.root / "originals/2024/03").iterdir()) == ["A.jpg", "B.jpg"]


@needs_exiftool
def test_import_exits_2_and_lists_every_problem(lib, tmp_path, capsys):
    zip_ = _takeout(tmp_path / "t.zip", sidecars=False)
    assert main(["import", "takeout", str(zip_), "--into", str(lib.root)]) == 2
    assert "Google Photos/Photos from 2024/B.jpg: no sidecar" in capsys.readouterr().out


@needs_exiftool
def test_import_folder_adapter(lib, tmp_path, capsys):
    src = tmp_path / "pics"
    src.mkdir()
    (src / "x.jpg").write_bytes(jpeg_bytes())
    assert main(["import", "folder", str(src), "--into", str(lib.root), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["imported"] == 1


def test_import_without_exiftool_is_a_one_line_error(lib, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda *_: None)
    assert main(["import", "takeout", str(_takeout(tmp_path / "t.zip")), "--into", str(lib.root)]) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("photokeep: exiftool is required") and err.count("\n") == 1


def test_import_refuses_what_it_cannot_read(lib, tmp_path, capsys):
    assert main(["import", "takeout", str(tmp_path / "missing.zip"), "--into", str(lib.root)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("photokeep: ") and err.count("\n") == 1


def test_import_into_something_that_is_not_a_copy(tmp_path, capsys):
    assert main(["import", "takeout", str(_takeout(tmp_path / "t.zip")), "--into", str(tmp_path)]) == 1
    assert capsys.readouterr().err.startswith("photokeep: ")


@needs_exiftool
@pytest.mark.parametrize("error", [zipfile.BadZipFile("Bad CRC-32 for file 'A.jpg'"),
                                   zlib.error("Error -3 while decompressing data: invalid block type"),
                                   EOFError("Compressed file ended before the end-of-stream marker was reached"),
                                   fsops.HashMismatch("A.jpg: the source's bytes changed since it was planned"),
                                   fsops.CopyError("originals/2024/03/A.jpg already exists")])
def test_import_that_cannot_move_a_file_into_place_is_a_one_line_error(lib, tmp_path, capsys, monkeypatch, error):
    def place(*_):
        raise error

    monkeypatch.setattr(staging.Stage, "place", place)
    assert main(["import", "takeout", str(_takeout(tmp_path / "t.zip")), "--into", str(lib.root)]) == 1
    last = capsys.readouterr().err.splitlines()[-1]  # progress lines come before it
    assert last.startswith("photokeep: ") and str(error) in last


def test_date_sets_an_estimated_date_and_moves_the_file(lib, capsys):
    from photokeep.cache import Cache
    from photokeep.events import read_all
    from photokeep.paths import assign
    from photokeep.state import fold
    from tests.helpers import add_item
    item = add_item(lib, b"undated bytes", name="a.jpg")
    assert main(["date", str(lib.root), "2024-10-12T11:43:41", item, "--estimated"]) == 0
    state = fold(read_all(lib))
    assert state.items[item].taken == ("2024-10-12T11:43:41", True)
    rel = assign(state)[item]["main"]
    assert rel.startswith("originals/2024/10/") and (lib.root / rel).exists()
    row = Cache(lib).item_json(item)
    assert (row["t"], row["ds"]) == ("2024-10-12T11:43:41", "estimated")


@pytest.mark.parametrize("taken", ["2024-13-01T00:00:00", "yesterday", "2024-10-12 11:43:41", "0999-01-01T00:00:00"])
def test_date_refuses_what_is_not_a_date(lib, taken):
    from tests.helpers import add_item
    item = add_item(lib, b"undated bytes", name="a.jpg")
    assert main(["date", str(lib.root), taken, item]) == 1


def test_date_refuses_an_unknown_item(lib):
    assert main(["date", str(lib.root), "2024-10-12T11:43:41", "0" * 64]) == 1
