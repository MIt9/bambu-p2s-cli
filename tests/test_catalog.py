from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import subprocess

import pytest

from bambu_mcp import catalog, server


def _create_stl(path: Path, size_x: float = 20.0, size_y: float = 20.0, size_z: float = 20.0) -> Path:
    """Create a minimal valid ASCII STL file with given dimensions."""
    content = (
        f"solid test\n"
        f"  facet normal 0 0 1\n"
        f"    outer loop\n"
        f"      vertex 0 0 0\n"
        f"      vertex {size_x} 0 0\n"
        f"      vertex 0 {size_y} 0\n"
        f"    endloop\n"
        f"  endfacet\n"
        f"  facet normal 0 0 1\n"
        f"    outer loop\n"
        f"      vertex {size_x} {size_y} {size_z}\n"
        f"      vertex {size_x} 0 0\n"
        f"      vertex 0 {size_y} 0\n"
        f"    endloop\n"
        f"  endfacet\n"
        f"endsolid test\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_catalog_add_paths_and_folder(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    models_dir = tmp_path / "models"
    models_dir.mkdir()

    # Create model files
    stl1 = _create_stl(models_dir / "cube.stl", 10.0, 10.0, 10.0)
    step1 = models_dir / "part.step"
    step1.write_text("ISO-10303-21; ...", encoding="utf-8")

    # 1. Add by explicit paths
    res = catalog.catalog_add(
        paths=[str(stl1), str(step1)],
        tags=["mechanical", "bracket"],
        source="https://makerworld.com/models/123",
        license="CC-BY-4.0",
        workdir=workdir,
    )

    assert len(res["added"]) == 2
    assert res["updated"] == []
    assert res["skipped"] == []

    cat_file = workdir / "catalog.json"
    assert cat_file.exists()
    cat_data = json.loads(cat_file.read_text())
    assert cat_data["version"] == 1
    assert len(cat_data["models"]) == 2

    # Verify STL entry
    stl_hash = hashlib.sha256(stl1.read_bytes()).hexdigest()
    stl_id = stl_hash[:12]
    stl_entry = cat_data["models"][stl_id]
    assert stl_entry["name"] == "cube"
    assert stl_entry["ext"] == ".stl"
    assert stl_entry["paths"] == [str(stl1.resolve())]
    assert stl_entry["tags"] == ["bracket", "mechanical"]
    assert stl_entry["source"] == "https://makerworld.com/models/123"
    assert stl_entry["license"] == "CC-BY-4.0"
    assert stl_entry["dimensions"] == {"x": 10.0, "y": 10.0, "z": 10.0}
    assert stl_entry["triangle_count"] == 2

    # Verify STEP entry (null geometry)
    step_hash = hashlib.sha256(step1.read_bytes()).hexdigest()
    step_id = step_hash[:12]
    step_entry = cat_data["models"][step_id]
    assert step_entry["name"] == "part"
    assert step_entry["ext"] == ".step"
    assert step_entry["dimensions"] is None
    assert step_entry["triangle_count"] is None

    # 2. Add by folder: nested subdirs, hidden dirs skipped, unsupported exts skipped
    folder_dir = tmp_path / "scan_folder"
    nested_dir = folder_dir / "nested" / "sub"
    nested_dir.mkdir(parents=True)
    stl2 = _create_stl(nested_dir / "nested_model.stl", 30.0, 30.0, 30.0)

    hidden_dir = folder_dir / ".hidden"
    hidden_dir.mkdir()
    _create_stl(hidden_dir / "ignored.stl")

    txt_file = folder_dir / "readme.txt"
    txt_file.write_text("not a model")

    res_folder = catalog.catalog_add(
        folder=str(folder_dir),
        recursive=True,
        tags=["folder_tag"],
        workdir=workdir,
    )

    stl2_hash = hashlib.sha256(stl2.read_bytes()).hexdigest()
    stl2_id = stl2_hash[:12]
    assert stl2_id in res_folder["added"]
    assert len(res_folder["added"]) == 1
    # .hidden must not be in added
    hidden_hash = hashlib.sha256((hidden_dir / "ignored.stl").read_bytes()).hexdigest()
    assert hidden_hash[:12] not in res_folder["added"]
    # readme.txt must be in skipped
    skipped_paths = [s["path"] for s in res_folder["skipped"]]
    assert str(txt_file.resolve()) in skipped_paths

    # 3. Validation: exactly one of paths or folder
    with pytest.raises(ValueError, match="Exactly one"):
        catalog.catalog_add(paths=None, folder=None, workdir=workdir)
    with pytest.raises(ValueError, match="Exactly one"):
        catalog.catalog_add(paths=[str(stl1)], folder=str(folder_dir), workdir=workdir)

    # 4. Workdir itself is skipped
    inside_workdir_stl = _create_stl(workdir / "job_output.stl")
    res_workdir = catalog.catalog_add(paths=[str(inside_workdir_stl)], workdir=workdir)
    assert res_workdir["added"] == []
    assert any("BAMBU_MCP_WORKDIR" in s["reason"] for s in res_workdir["skipped"])

    # Folder matching workdir
    res_wf = catalog.catalog_add(folder=str(workdir), workdir=workdir)
    assert res_wf["added"] == []
    assert any("BAMBU_MCP_WORKDIR" in s["reason"] for s in res_wf["skipped"])


def test_catalog_dedupe_by_hash_and_merge_paths(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    dir1 = tmp_path / "dir1"
    dir2 = tmp_path / "dir2"
    dir1.mkdir()
    dir2.mkdir()

    f1 = _create_stl(dir1 / "model.stl", 15.0, 15.0, 15.0)
    # Exact duplicate content at different path
    f2 = dir2 / "copy_of_model.stl"
    f2.write_bytes(f1.read_bytes())

    # Add first path
    res1 = catalog.catalog_add(paths=[str(f1)], tags=["primary", "v1"], workdir=workdir)
    assert len(res1["added"]) == 1
    model_id = res1["added"][0]

    # Add second path with identical hash
    res2 = catalog.catalog_add(paths=[str(f2)], tags=["backup", "v1"], workdir=workdir)
    assert res2["added"] == []
    assert res2["updated"] == [model_id]

    entry = catalog.catalog_get(model_id, workdir=workdir)
    assert entry["id"] == model_id
    assert entry["name"] == "model"  # Stem from first add
    assert sorted(entry["paths"]) == sorted([str(f1.resolve()), str(f2.resolve())])
    assert entry["tags"] == ["backup", "primary", "v1"]  # Unioned, deduped, sorted


def test_catalog_search_query_and_tags(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    m1 = _create_stl(tmp_path / "phone_stand.stl", 10.0, 10.0, 10.0)
    m2 = _create_stl(tmp_path / "cable_clip.stl", 5.0, 5.0, 5.0)
    m3 = _create_stl(tmp_path / "desk_organizer.stl", 50.0, 50.0, 20.0)

    id1 = catalog.catalog_add(
        paths=[str(m1)],
        tags=["desk", "functional"],
        source="https://makerworld.com/models/999",
        workdir=workdir,
    )["added"][0]

    id2 = catalog.catalog_add(
        paths=[str(m2)],
        tags=["cable", "desk"],
        workdir=workdir,
    )["added"][0]

    id3 = catalog.catalog_add(
        paths=[str(m3)],
        tags=["organizer"],
        workdir=workdir,
    )["added"][0]

    catalog.catalog_update(id3, notes="Fits all desk accessories nicely", workdir=workdir)

    # 1. Search by query matching name
    res = catalog.catalog_search(query="phone", workdir=workdir)
    assert len(res) == 1
    assert res[0]["id"] == id1

    # 2. Search by query matching source
    res_source = catalog.catalog_search(query="makerworld", workdir=workdir)
    assert len(res_source) == 1
    assert res_source[0]["id"] == id1

    # 3. Search by query matching notes
    res_notes = catalog.catalog_search(query="accessories", workdir=workdir)
    assert len(res_notes) == 1
    assert res_notes[0]["id"] == id3

    # 4. Search by query matching paths
    res_path = catalog.catalog_search(query="cable_clip", workdir=workdir)
    assert len(res_path) == 1
    assert res_path[0]["id"] == id2

    # 5. Search by tags: all given tags must match
    res_tag_desk = catalog.catalog_search(tags=["desk"], workdir=workdir)
    found_ids = {r["id"] for r in res_tag_desk}
    assert found_ids == {id1, id2}

    res_tag_multi = catalog.catalog_search(tags=["desk", "functional"], workdir=workdir)
    assert len(res_tag_multi) == 1
    assert res_tag_multi[0]["id"] == id1

    # 6. Limit
    res_limit = catalog.catalog_search(limit=2, workdir=workdir)
    assert len(res_limit) == 2


def test_catalog_missing_file_detection(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    f = _create_stl(tmp_path / "temp_part.stl", 20.0, 20.0, 20.0)
    res = catalog.catalog_add(paths=[str(f)], workdir=workdir)
    model_id = res["added"][0]

    # File exists with matching size
    entry = catalog.catalog_get(model_id, workdir=workdir)
    assert entry["missing"] is False
    assert entry["available_paths"] == [str(f.resolve())]

    # Delete file
    f.unlink()

    # Search & get must report missing: True
    entry_after = catalog.catalog_get(model_id, workdir=workdir)
    assert entry_after["missing"] is True
    assert entry_after["available_paths"] == []

    search_res = catalog.catalog_search(query="temp_part", workdir=workdir)
    assert len(search_res) == 1
    assert search_res[0]["missing"] is True
    assert search_res[0]["available_paths"] == []

    # Recreate file with mismatched size
    f.write_text("different size content")
    entry_mismatch = catalog.catalog_get(model_id, workdir=workdir)
    assert entry_mismatch["missing"] is True
    assert entry_mismatch["available_paths"] == []


def test_catalog_update_and_remove(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    f = _create_stl(tmp_path / "item.stl", 10.0, 10.0, 10.0)
    model_id = catalog.catalog_add(paths=[str(f)], tags=["alpha", "beta"], workdir=workdir)["added"][0]

    # Update metadata
    updated = catalog.catalog_update(
        id=model_id,
        name="renamed_item",
        add_tags=["gamma"],
        remove_tags=["alpha"],
        notes="Important notes",
        source="Custom CAD",
        license="MIT",
        workdir=workdir,
    )
    assert updated["name"] == "renamed_item"
    assert updated["tags"] == ["beta", "gamma"]
    assert updated["notes"] == "Important notes"
    assert updated["source"] == "Custom CAD"
    assert updated["license"] == "MIT"

    # Replace all tags
    updated2 = catalog.catalog_update(id=model_id, tags=["fresh"], workdir=workdir)
    assert updated2["tags"] == ["fresh"]

    # Remove entry
    rem_res = catalog.catalog_remove(model_id, workdir=workdir)
    assert rem_res == {"removed": model_id}

    # Verify model is gone from catalog
    with pytest.raises(catalog.ModelNotFoundError):
        catalog.catalog_get(model_id, workdir=workdir)
    with pytest.raises(catalog.ModelNotFoundError):
        catalog.catalog_update(model_id, name="fails", workdir=workdir)
    with pytest.raises(catalog.ModelNotFoundError):
        catalog.catalog_remove(model_id, workdir=workdir)

    # CRITICAL: file on disk must NOT be deleted
    assert f.exists()
    assert f.is_file()


def test_catalog_slice_history_linking(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    f = _create_stl(tmp_path / "bracket.stl", 25.0, 25.0, 10.0)
    model_hash = hashlib.sha256(f.read_bytes()).hexdigest()
    model_id = catalog.catalog_add(paths=[str(f)], workdir=workdir)["added"][0]

    jobs_dir = workdir / "jobs"
    jobs_dir.mkdir()

    # Job 1: matches this model
    job1_dir = jobs_dir / "20261024-120000-job1"
    job1_dir.mkdir()
    job1_info = {
        "machine": "Bambu Lab P2S 0.4 nozzle",
        "process": "0.20mm Standard @BBL P2S",
        "models": [{"path": str(f.resolve()), "sha256": model_hash}],
    }
    (job1_dir / "job_info.json").write_text(json.dumps(job1_info, indent=2))

    # Job 2: old job without models field (must not match)
    job2_dir = jobs_dir / "20261024-110000-oldjob"
    job2_dir.mkdir()
    job2_info = {
        "machine": "Bambu Lab P2S 0.4 nozzle",
        "process": "0.20mm Standard @BBL P2S",
    }
    (job2_dir / "job_info.json").write_text(json.dumps(job2_info, indent=2))

    # Job 3: job for a different model hash (must not match)
    job3_dir = jobs_dir / "20261024-100000-otherjob"
    job3_dir.mkdir()
    job3_info = {
        "machine": "Bambu Lab P2S 0.4 nozzle",
        "process": "0.20mm Standard @BBL P2S",
        "models": [{"path": "/some/other.stl", "sha256": "0" * 64}],
    }
    (job3_dir / "job_info.json").write_text(json.dumps(job3_info, indent=2))

    entry = catalog.catalog_get(model_id, workdir=workdir)
    history = entry["slice_history"]
    assert len(history) == 1
    assert history[0]["job_id"] == "20261024-120000-job1"
    assert history[0]["machine"] == "Bambu Lab P2S 0.4 nozzle"


def test_catalog_atomic_write_valid_json(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    f = _create_stl(tmp_path / "atomic.stl")
    catalog.catalog_add(paths=[str(f)], workdir=workdir)

    cat_file = workdir / "catalog.json"
    assert cat_file.exists()
    content = cat_file.read_text(encoding="utf-8")
    data = json.loads(content)
    assert data["version"] == 1
    assert len(data["models"]) == 1

    # No leftover .tmp files
    tmp_files = list(workdir.glob("*.tmp"))
    assert len(tmp_files) == 0


def _worker_add_batch(workdir_str: str, file_paths: list[str], tags: list[str]):
    """Worker process for concurrency testing."""
    catalog.catalog_add(paths=file_paths, tags=tags, workdir=Path(workdir_str))


def test_catalog_concurrent_writers_multiprocessing(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    # Create 10 files for process A and 10 files for process B (all distinct)
    files_a = [_create_stl(tmp_path / f"proc_a_{i}.stl", float(10 + i), 10.0, 10.0) for i in range(10)]
    files_b = [_create_stl(tmp_path / f"proc_b_{i}.stl", float(20 + i), 10.0, 10.0) for i in range(10)]

    p1 = multiprocessing.Process(
        target=_worker_add_batch,
        args=(str(workdir), [str(f) for f in files_a], ["proc_a"]),
    )
    p2 = multiprocessing.Process(
        target=_worker_add_batch,
        args=(str(workdir), [str(f) for f in files_b], ["proc_b"]),
    )

    p1.start()
    p2.start()
    p1.join(timeout=30)
    p2.join(timeout=30)

    assert p1.exitcode == 0
    assert p2.exitcode == 0

    cat_data = json.loads((workdir / "catalog.json").read_text(encoding="utf-8"))
    assert len(cat_data["models"]) == 20


def test_catalog_cap_error(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    # Paths exceeding 2000 supported files
    fake_paths = [f"/tmp/fake_{i}.stl" for i in range(2001)]
    with pytest.raises(ValueError, match="exceeds limit of 2000"):
        catalog.catalog_add(paths=fake_paths, workdir=workdir)

    # 2001 non-model files do NOT trigger the 2000 model files cap
    big_folder = tmp_path / "big_folder"
    big_folder.mkdir()
    for i in range(2001):
        (big_folder / f"f_{i}.txt").write_text("x")

    res = catalog.catalog_add(folder=str(big_folder), recursive=False, workdir=workdir)
    assert len(res["added"]) == 0
    assert len(res["skipped"]) == 2001

    # Folder with > 2000 supported model files DOES raise
    model_folder = tmp_path / "model_folder"
    model_folder.mkdir()
    for i in range(2001):
        (model_folder / f"m_{i}.stl").touch()

    with pytest.raises(ValueError, match="more than 2000"):
        catalog.catalog_add(folder=str(model_folder), recursive=False, workdir=workdir)


def test_catalog_safety_cap_total_scanned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    folder = tmp_path / "scan_folder"
    folder.mkdir()

    # Mock os.walk yielding > 50000 entries to test safety cap without slow disk I/O
    def mock_walk(*args, **kwargs):
        yield (str(folder), [], [f"file_{i}.txt" for i in range(50001)])

    monkeypatch.setattr(os, "walk", mock_walk)
    with pytest.raises(ValueError, match="more than 50000"):
        catalog.catalog_add(folder=str(folder), recursive=True, workdir=workdir)


def test_corrupt_catalog_raises_and_not_overwritten(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    catalog_file = workdir / "catalog.json"
    corrupt_content = '{"version": 1, "models": "NOT_A_DICT"}'
    catalog_file.write_text(corrupt_content, encoding="utf-8")

    valid_stl = tmp_path / "cube.stl"
    valid_stl.write_text("solid test\nendsolid test\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Corrupt catalog file"):
        catalog.catalog_add(paths=[str(valid_stl)], workdir=workdir)

    # Ensure corrupt catalog was NOT overwritten
    assert catalog_file.read_text(encoding="utf-8") == corrupt_content

    # Also test malformed JSON syntax
    malformed_content = '{"unclosed_json": '
    catalog_file.write_text(malformed_content, encoding="utf-8")

    with pytest.raises((json.JSONDecodeError, ValueError)):
        catalog.catalog_add(paths=[str(valid_stl)], workdir=workdir)

    assert catalog_file.read_text(encoding="utf-8") == malformed_content


def test_slice_model_writes_models_sha256(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text("{}")

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "file": "filament/1.json"},
    ]

    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    model = _create_stl(tmp_path / "cube_for_slice.stl", 20.0, 20.0, 20.0)
    expected_hash = hashlib.sha256(model.read_bytes()).hexdigest()

    def mock_subprocess_run(argv, stdout=None, stderr=None, timeout=None, check=False):
        out_idx = argv.index("--outputdir")
        job_dir = Path(argv[out_idx + 1])
        (job_dir / "result.json").write_text(json.dumps({"return_code": 0, "sliced_plates": []}))
        (job_dir / "cube_for_slice.3mf").write_text("dummy 3mf")
        return subprocess.CompletedProcess(argv, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)

    res = server.slice_model(
        model_paths=[str(model)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Bambu PLA Basic @BBL P2S"],
        name="cube_for_slice",
    )

    job_dir = Path(res["job_dir"])
    job_info = json.loads((job_dir / "job_info.json").read_text())
    assert "models" in job_info
    assert len(job_info["models"]) == 1
    assert job_info["models"][0]["path"] == str(model.resolve())
    assert job_info["models"][0]["sha256"] == expected_hash

    # Now verify catalog_get can link this job!
    cat_add = server.catalog_add(paths=[str(model)])
    model_id = cat_add["added"][0]
    cat_entry = server.catalog_get(model_id)
    assert len(cat_entry["slice_history"]) == 1
    assert cat_entry["slice_history"][0]["job_id"] == job_dir.name
