"""Comprehensive test suite for the Print Memory Subsystem (SQLite-backed history, SHA256 caching, recall)."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import sqlite3
import time

import pytest

from bambu_mcp.history import (
    ProfileResult,
    compute_file_sha256,
    get_best_profile_for_model,
    get_history_for_model,
    init_db,
    record_run_finish,
    record_run_start,
)


def test_compute_file_sha256(tmp_path: Path):
    # Missing file
    missing = tmp_path / "nonexistent.stl"
    with pytest.raises(FileNotFoundError):
        compute_file_sha256(missing)

    # Directory
    test_dir = tmp_path / "subdir"
    test_dir.mkdir()
    with pytest.raises(FileNotFoundError):
        compute_file_sha256(test_dir)

    # Small file
    small_file = tmp_path / "model.stl"
    small_content = b"solid cube\nfacet normal 0 0 0\nendfacet\nendsolid cube"
    small_file.write_bytes(small_content)
    expected_small = hashlib.sha256(small_content).hexdigest()
    assert compute_file_sha256(small_file) == expected_small

    # Large file (>128KB to exercise chunking)
    large_file = tmp_path / "large_model.3mf"
    large_content = b"X" * (256 * 1024 + 17)
    large_file.write_bytes(large_content)
    expected_large = hashlib.sha256(large_content).hexdigest()
    assert compute_file_sha256(large_file) == expected_large


def test_init_db_creates_schema_and_parent_dirs(tmp_path: Path):
    db_file = tmp_path / "nested" / "sub" / "history.db"
    assert not db_file.parent.exists()

    conn = init_db(db_file)
    assert db_file.is_file()

    # Check WAL mode
    wal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert wal_mode.lower() == "wal"

    # Check table existence and columns
    cols = {row["name"].lower() for row in conn.execute("PRAGMA table_info(print_runs)").fetchall()}
    expected_cols = {
        "id",
        "model_sha256",
        "model_name",
        "filament_name",
        "slice_settings_json",
        "overrides_json",
        "started_at",
        "finished_at",
        "status",
        "user_rating",
        "feedback",
        "vision_verdict",
        "photo_paths_json",
    }
    assert expected_cols.issubset(cols)

    # Check indexes
    indexes = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert "idx_print_runs_model_sha" in indexes
    assert "idx_print_runs_status" in indexes
    assert "idx_print_runs_started_at" in indexes

    conn.close()


def test_init_db_in_memory():
    conn = init_db(":memory:")
    cols = {row["name"].lower() for row in conn.execute("PRAGMA table_info(print_runs)").fetchall()}
    assert "model_sha256" in cols
    assert "status" in cols
    conn.close()


def test_db_migration_adds_missing_columns(tmp_path: Path):
    db_file = tmp_path / "legacy.db"
    # Create legacy schema missing half the columns
    conn = sqlite3.connect(str(db_file))
    conn.execute("""
        CREATE TABLE print_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model_sha256 TEXT,
            started_at REAL,
            status TEXT
        )
    """)
    conn.execute("""
        INSERT INTO print_runs (model_sha256, started_at, status)
        VALUES ('legacy_hash', 1000.0, 'success')
    """)
    conn.commit()
    conn.close()

    # Run auto-migrating init_db
    conn = init_db(db_file)
    cols = {row["name"].lower() for row in conn.execute("PRAGMA table_info(print_runs)").fetchall()}

    expected_cols = {
        "id",
        "model_sha256",
        "model_name",
        "filament_name",
        "slice_settings_json",
        "overrides_json",
        "started_at",
        "finished_at",
        "status",
        "user_rating",
        "feedback",
        "vision_verdict",
        "photo_paths_json",
    }
    assert expected_cols.issubset(cols)

    # Ensure legacy record is still present and can be queried and updated
    row = conn.execute("SELECT * FROM print_runs WHERE model_sha256 = 'legacy_hash'").fetchone()
    assert row["id"] == 1
    assert row["model_sha256"] == "legacy_hash"
    assert row["user_rating"] is None

    conn.close()


def test_record_run_start_and_finish(tmp_path: Path):
    db_file = tmp_path / "print_history.db"

    # Start run
    run_id = record_run_start(
        db_file,
        model_sha256="abc123sha",
        model_name="benchy.stl",
        filament_name="Bambu PLA Basic @BBL X1C",
        settings={"layer_height": 0.2, "fill_density": "15%"},
        overrides={"enable_support": True, "support_type": "tree(auto)"},
    )
    assert isinstance(run_id, int)
    assert run_id >= 1

    # Finish run
    record_run_finish(
        db_file,
        run_id=run_id,
        status="success",
        vision_verdict="ok",
        feedback="Flawless benchy print",
        rating=5,
        photos=["/tmp/cam_finish.jpg"],
    )

    # Verify updated row in history
    history = get_history_for_model(db_file, "abc123sha")
    assert len(history) == 1
    entry = history[0]

    assert entry["id"] == run_id
    assert entry["model_sha256"] == "abc123sha"
    assert entry["model_name"] == "benchy.stl"
    assert entry["filament_name"] == "Bambu PLA Basic @BBL X1C"
    assert entry["settings"] == {"layer_height": 0.2, "fill_density": "15%"}
    assert entry["overrides"] == {"enable_support": True, "support_type": "tree(auto)"}
    assert entry["status"] == "success"
    assert entry["vision_verdict"] == "ok"
    assert entry["feedback"] == "Flawless benchy print"
    assert entry["user_rating"] == 5
    assert entry["photos"] == ["/tmp/cam_finish.jpg"]
    assert entry["started_at"] > 0
    assert entry["finished_at"] >= entry["started_at"]


def test_record_run_finish_validations_and_aliases(tmp_path: Path):
    db_file = tmp_path / "test_val.db"

    run_id = record_run_start(
        db_file,
        model_sha256="test_sha",
        model_name="test.stl",
        filament_name="PLA",
        settings={},
    )

    # Invalid rating (> 5)
    with pytest.raises(ValueError, match="between 1 and 5"):
        record_run_finish(db_file, run_id, "success", rating=6)

    # Invalid rating (< 1)
    with pytest.raises(ValueError, match="between 1 and 5"):
        record_run_finish(db_file, run_id, "success", rating=0)

    # Invalid rating (not an int)
    with pytest.raises(ValueError, match="between 1 and 5"):
        record_run_finish(db_file, run_id, "success", rating="five")  # type: ignore

    # Non-existent run_id
    with pytest.raises(ValueError, match="not found"):
        record_run_finish(db_file, run_id=99999, status="failed")

    # Using user_rating and photo_paths keyword aliases
    record_run_finish(
        db_file,
        run_id=run_id,
        status="stopped",
        user_rating=3,
        photo_paths=["/tmp/photo1.png", "/tmp/photo2.png"],
    )

    history = get_history_for_model(db_file, "test_sha")
    assert len(history) == 1
    assert history[0]["status"] == "stopped"
    assert history[0]["user_rating"] == 3
    assert history[0]["photos"] == ["/tmp/photo1.png", "/tmp/photo2.png"]


def test_get_history_ordering_and_filtering(tmp_path: Path):
    db_file = tmp_path / "filter.db"
    sha_a = "model_a_sha"
    sha_b = "model_b_sha"

    # Insert 3 runs for model A at specific timestamps
    id_a1 = record_run_start(db_file, sha_a, "A.stl", "PLA", {}, started_at=100.0)
    record_run_finish(db_file, id_a1, "failed", finished_at=110.0)

    id_a2 = record_run_start(db_file, sha_a, "A.stl", "PLA", {}, started_at=200.0)
    record_run_finish(db_file, id_a2, "success", rating=4, finished_at=210.0)

    id_a3 = record_run_start(db_file, sha_a, "A.stl", "PLA", {}, started_at=300.0)
    record_run_finish(db_file, id_a3, "success", rating=5, finished_at=310.0)

    # Insert 1 run for model B
    id_b1 = record_run_start(db_file, sha_b, "B.stl", "PETG", {}, started_at=150.0)
    record_run_finish(db_file, id_b1, "success", rating=5, finished_at=160.0)

    # Query A: should return 3 runs in reverse chronological order (a3, a2, a1)
    hist_a = get_history_for_model(db_file, sha_a)
    assert len(hist_a) == 3
    assert [r["id"] for r in hist_a] == [id_a3, id_a2, id_a1]

    # Query B: should return only b1
    hist_b = get_history_for_model(db_file, sha_b)
    assert len(hist_b) == 1
    assert hist_b[0]["id"] == id_b1

    # Query unknown: should return empty list
    assert get_history_for_model(db_file, "unknown_sha") == []


def test_get_best_profile_for_model_prioritizing_rated_success_over_failures(tmp_path: Path):
    db_file = tmp_path / "best_profile.db"
    sha = "test_model_sha"

    # Case 0: No runs at all
    assert get_best_profile_for_model(db_file, sha) is None

    # Case 1: Only failed prints -> must return None
    id1 = record_run_start(db_file, sha, "benchy.stl", "PLA", {"layer": 0.2}, {"speed": 50}, started_at=10.0)
    record_run_finish(db_file, id1, status="failed", finished_at=15.0)
    assert get_best_profile_for_model(db_file, sha) is None

    # Even a failed print with a 5-star rating (edge case) should NOT be selected
    id2 = record_run_start(db_file, sha, "benchy.stl", "PLA", {"layer": 0.2}, {"speed": 60}, started_at=20.0)
    record_run_finish(db_file, id2, status="failed", rating=5, finished_at=25.0)
    assert get_best_profile_for_model(db_file, sha) is None

    # Case 2: Unrated successful print arrives -> now it should be chosen over failures
    id3 = record_run_start(db_file, sha, "benchy.stl", "PLA", {"layer": 0.2}, {"speed": 70}, started_at=30.0)
    record_run_finish(db_file, id3, status="success", finished_at=35.0)

    best = get_best_profile_for_model(db_file, sha)
    assert best is not None
    assert best["run_id"] == id3
    assert best["overrides"] == {"speed": 70}
    assert best["user_rating"] is None

    # Case 3: A rated success (e.g. 4 stars) arrives -> prioritizes rated success over unrated success
    id4 = record_run_start(db_file, sha, "benchy.stl", "PLA", {"layer": 0.16}, {"speed": 80}, started_at=40.0)
    record_run_finish(db_file, id4, status="success", rating=4, finished_at=45.0)

    best = get_best_profile_for_model(db_file, sha)
    assert best is not None
    assert best["run_id"] == id4
    assert best["overrides"] == {"speed": 80}
    assert best["user_rating"] == 4

    # Case 4: A higher rated success (5 stars) arrives -> highest rated wins
    id5 = record_run_start(db_file, sha, "benchy.stl", "PLA", {"layer": 0.12}, {"speed": 90}, started_at=50.0)
    record_run_finish(db_file, id5, status="success", rating=5, finished_at=55.0)

    best = get_best_profile_for_model(db_file, sha)
    assert best is not None
    assert best["run_id"] == id5
    assert best["overrides"] == {"speed": 90}
    assert best["user_rating"] == 5

    # Case 5: Another 5-star success arrives later -> more recent 5-star wins
    id6 = record_run_start(db_file, sha, "benchy.stl", "PLA", {"layer": 0.12}, {"speed": 100}, started_at=60.0)
    record_run_finish(db_file, id6, status="success", rating=5, finished_at=65.0)

    best = get_best_profile_for_model(db_file, sha)
    assert best is not None
    assert best["run_id"] == id6
    assert best["overrides"] == {"speed": 100}
    assert best["user_rating"] == 5

    # Case 6: Later failed run occurs -> does NOT supersede the best successful print
    id7 = record_run_start(db_file, sha, "benchy.stl", "PLA", {"layer": 0.08}, {"speed": 200}, started_at=70.0)
    record_run_finish(db_file, id7, status="failed", finished_at=75.0)

    best = get_best_profile_for_model(db_file, sha)
    assert best is not None
    assert best["run_id"] == id6
    assert best["overrides"] == {"speed": 100}


def test_profile_result_dictionary_features(tmp_path: Path):
    db_file = tmp_path / "dict_test.db"
    sha = "hash_xyz"

    run_id = record_run_start(
        db_file,
        sha,
        "part.stl",
        "PLA",
        settings={"initial_layer_print_height": 0.2},
        overrides={"wall_loops": 4, "brim_width": 5},
    )
    record_run_finish(db_file, run_id, "success", rating=5)

    profile = get_best_profile_for_model(db_file, sha)
    assert isinstance(profile, dict)
    assert isinstance(profile, ProfileResult)

    # Standard explicit keys
    assert profile["overrides"] == {"wall_loops": 4, "brim_width": 5}
    assert profile["settings"] == {"initial_layer_print_height": 0.2}
    assert profile["user_rating"] == 5

    # Fall-through access into overrides and settings
    assert profile["wall_loops"] == 4
    assert profile["brim_width"] == 5
    assert profile["initial_layer_print_height"] == 0.2
    assert profile.get("wall_loops") == 4
    assert profile.get("nonexistent_param", 42) == 42

    with pytest.raises(KeyError):
        _ = profile["completely_missing_key"]


def test_concurrency(tmp_path: Path):
    """Test concurrent reads and writes from multiple threads without SQLite locking errors."""
    db_file = tmp_path / "concurrent_history.db"
    num_threads = 8
    runs_per_thread = 10
    model_sha = "concurrent_model_sha"

    def worker_task(worker_id: int):
        for i in range(runs_per_thread):
            run_id = record_run_start(
                db_file,
                model_sha256=model_sha,
                model_name=f"worker_{worker_id}.stl",
                filament_name="PLA",
                settings={"worker": worker_id, "iteration": i},
                overrides={"speed": 50 + worker_id},
            )
            time.sleep(0.001)
            status = "success" if (i % 2 == 0) else "failed"
            rating = 5 if status == "success" else None
            record_run_finish(
                db_file,
                run_id=run_id,
                status=status,
                rating=rating,
            )
            # Concurrent read
            history = get_history_for_model(db_file, model_sha)
            assert len(history) >= 1
            best = get_best_profile_for_model(db_file, model_sha)
            if best is not None:
                assert best["status"] == "success"

    with ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = [executor.submit(worker_task, worker_id) for worker_id in range(num_threads)]
        for f in futures:
            f.result()

    # Total recorded runs should equal num_threads * runs_per_thread
    all_history = get_history_for_model(db_file, model_sha)
    assert len(all_history) == num_threads * runs_per_thread

    best = get_best_profile_for_model(db_file, model_sha)
    assert best is not None
    assert best["status"] == "success"
    assert best["user_rating"] == 5
