"""대화 저장 파일의 매일 백업과 손상 감지."""

import json

import pytest

from test_relay import main

import storage


def test_corrupt_state_stops_instead_of_starting_empty(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"items": [ broken', encoding="utf-8")
    with pytest.raises(RuntimeError, match="백업 없음"):
        storage.FileStore(str(path))
    assert path.read_text(encoding="utf-8") == '{"items": [ broken'


def test_corrupt_state_names_latest_backup(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("[]", encoding="utf-8")
    (tmp_path / "backups").mkdir()
    for day in ("2026-12-27", "2026-12-28"):
        (tmp_path / "backups" / f"state-{day}.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="state-2026-12-28.json"):
        storage.FileStore(str(path))


def test_daily_backup_once_per_day_and_pruned(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_BACKUP_DAYS", "2")
    path = tmp_path / "state.json"
    store = storage.FileStore(str(path))
    store.save(notify=False)  # 첫 저장: 아직 남길 파일이 없다
    for n, day in enumerate(("2026-12-26", "2026-12-27", "2026-12-28"), start=1):
        monkeypatch.setattr(storage, "kst_day", lambda d=day: d)
        store.state["marker"] = n
        store.save(notify=False)
        store.state["marker"] = n * 10
        store.save(notify=False)
    backups = sorted((tmp_path / "backups").iterdir())
    assert [b.name for b in backups] == ["state-2026-12-27.json", "state-2026-12-28.json"]
    # 그날 첫 저장 직전의 내용이 남는다
    assert json.loads(backups[-1].read_text(encoding="utf-8"))["marker"] == 20
    assert backups[-1].stat().st_mode & 0o077 == 0


def test_backup_failure_does_not_block_saving(tmp_path):
    path = tmp_path / "state.json"
    store = storage.FileStore(str(path))
    store.save(notify=False)
    (tmp_path / "backups").write_text("폴더 자리에 파일", encoding="utf-8")
    store._backup_day = ""
    store.state["marker"] = 1
    store.save(notify=False)
    assert json.loads(path.read_text(encoding="utf-8"))["marker"] == 1


def test_wrong_shape_stops_with_the_same_message(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"items": null}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="시작을 멈췄습니다"):
        storage.FileStore(str(path))


def test_corrupt_file_is_never_backed_up_or_recommended(tmp_path):
    path = tmp_path / "state.json"
    store = storage.FileStore(str(path))
    store.save(notify=False)
    path.write_text('{"items": [ broken', encoding="utf-8")  # 실행 중에 파일이 깨짐
    store._backup_day = ""
    store.save(notify=False)
    assert not (tmp_path / "backups").exists()
    assert isinstance(json.loads(path.read_text(encoding="utf-8")), dict)

    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / "state-2026-12-27.json").write_text("{}", encoding="utf-8")
    (tmp_path / "backups" / "state-2026-12-28.json").write_text("{ broken", encoding="utf-8")
    path.write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="state-2026-12-27.json"):
        storage.FileStore(str(path))


def test_full_disk_keeps_saving_and_leaves_no_partial_backup(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    store = storage.FileStore(str(path))
    store.save(notify=False)
    store._backup_day = ""
    calls = []

    def half_copy(src, dst):
        calls.append(dst)
        dst.write_text("half", encoding="utf-8")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(storage.shutil, "copyfile", half_copy)
    for n in range(3):
        store.state["marker"] = n
        store.save(notify=False)
    assert json.loads(path.read_text(encoding="utf-8"))["marker"] == 2
    assert list((tmp_path / "backups").iterdir()) == []
    assert len(calls) == 1  # 저장할 때마다 다시 복사하지 않는다


def test_missing_file_with_backups_does_not_start_empty(tmp_path):
    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / "state-2026-12-27.json").write_text("{}", encoding="utf-8")
    (tmp_path / "backups" / "state-2026-12-28.json").write_text('{"items": null}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="state-2026-12-27.json.*stop"):
        storage.FileStore(str(tmp_path / "state.json"))
    assert not (tmp_path / "state.json").exists()
