# pylint: disable=protected-access

from __future__ import annotations

import io
import shutil
import tarfile
import zipfile
from pathlib import Path

import pytest

from gh_release_install import GhReleaseInstall
from gh_release_install.cli import parser

REPO = "example/tool"
TAG_V1 = "v1.0.0"
TAG_V2 = "v2.0.0"


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel_path, data in files.items():
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        for rel_path, data in files.items():
            zf.writestr(rel_path, data)
    return buf.getvalue()


def _mock_release_asset(
    requests_mock,
    asset: str,
    payload: bytes,
    tag: str = TAG_V1,
) -> None:
    url = f"https://github.com/{REPO}/releases/download/{tag}/{asset}"
    requests_mock.get(url, content=payload)


def _sample_archive_files() -> dict[str, bytes]:
    return {
        "top.txt": b"top-content",
        "dir/a.txt": b"a-content",
        "dir/sub/b.txt": b"b-content",
        "prometheus-1.0.0/prometheus": b"prom-bin",
        "prometheus-1.0.0/prometheus.yml": b"prom-cfg",
    }


def _collect_rel_files(root: Path) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def test_cli_parse_extract_none_single_and_multiple():
    args_none = parser.parse_args([REPO, "pkg.tar.gz", "/tmp/dest"])
    assert args_none.extract is None
    assert args_none.repository == REPO
    assert args_none.asset == "pkg.tar.gz"
    assert args_none.destination == "/tmp/dest"

    args_single = parser.parse_args([REPO, "pkg.tar.gz", "/tmp/dest", "--extract", "a"])
    assert args_single.extract == ["a"]

    args_multi = parser.parse_args(
        [
            REPO,
            "pkg.tar.gz",
            "/tmp/dest",
            "--extract",
            "a",
            "--extract",
            "b/*",
            "--version",
            TAG_V1,
            "--mode",
            "750",
        ]
    )
    assert args_multi.extract == ["a", "b/*"]
    assert args_multi.version == TAG_V1
    assert args_multi.mode == "750"


def test_python_api_str_and_list_compatibility(tmp_path: Path, requests_mock):
    asset = "pkg-{version}.tar.gz"
    payload = _make_tar_gz({"pkg-1.0.0/bin": b"hello-bin"})
    _mock_release_asset(requests_mock, "pkg-1.0.0.tar.gz", payload)

    dest_str = tmp_path / "out_str"
    inst_str = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest_str,
        extract="pkg-{version}/bin",
        version=TAG_V1,
    )
    inst_str.run()
    assert inst_str.extract == "pkg-1.0.0/bin"
    assert inst_str.extract_patterns == ["pkg-1.0.0/bin"]
    assert dest_str.is_file()
    assert dest_str.read_bytes() == b"hello-bin"

    dest_list = tmp_path / "out_list"
    inst_list = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest_list,
        extract=["pkg-{version}/bin"],
        version=TAG_V1,
    )
    inst_list.run()
    assert inst_list.extract == ["pkg-1.0.0/bin"]
    assert inst_list.extract_patterns == ["pkg-1.0.0/bin"]
    assert dest_list.is_file()
    assert dest_list.read_bytes() == b"hello-bin"


def test_single_file_extract_backward_compat_and_version_skip(
    tmp_path: Path, requests_mock, monkeypatch
):
    asset = "pkg-1.0.0.tar.gz"
    payload = _make_tar_gz({"bin/tool": b"v1-bin"})
    _mock_release_asset(requests_mock, asset, payload)

    chmod_calls: list[tuple[Path, int]] = []
    orig_chmod = Path.chmod

    def fake_chmod(self: Path, mode: int, *args, **kwargs):
        chmod_calls.append((self, mode))
        if not self.is_relative_to(tmp_path):
            orig_chmod(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "chmod", fake_chmod)

    # Destination is an existing directory -> legacy behavior installs to dir / asset
    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=existing_dir,
        extract="bin/tool",
        version=TAG_V1,
        version_file="{destination}.version",
        mode="750",
    )
    installer.run()

    expected_target = existing_dir / asset
    assert installer.destination == expected_target
    assert expected_target.read_bytes() == b"v1-bin"
    assert (existing_dir / f"{asset}.version").read_text(encoding="utf-8") == TAG_V1
    assert chmod_calls == [(expected_target, 0o750)]
    assert requests_mock.call_count == 1

    # Second run with matching version exits 0 before downloading
    installer_again = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=existing_dir,
        extract="bin/tool",
        version=TAG_V1,
        version_file="{destination}.version",
    )
    with pytest.raises(SystemExit) as exc:
        installer_again.run()
    assert exc.value.code == 0
    assert requests_mock.call_count == 1


@pytest.mark.parametrize("archive_kind", ["tar.gz", "zip"])
def test_extract_star_isolates_archive_and_preserves_tree(
    tmp_path: Path, requests_mock, archive_kind: str
):
    files = _sample_archive_files()
    asset = f"pkg-1.0.0.{archive_kind}"
    payload = _make_tar_gz(files) if archive_kind == "tar.gz" else _make_zip(files)
    _mock_release_asset(requests_mock, asset, payload)

    dest = tmp_path / "installed"
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract=["*"],
        version=TAG_V1,
    )
    installer.run()

    assert _collect_rel_files(dest) == files
    assert not (dest / asset).exists()
    assert not (dest / "extracted").exists()


@pytest.mark.parametrize(
    "patterns, expected_keys",
    [
        (["*"], set(_sample_archive_files().keys())),
        (["**"], set(_sample_archive_files().keys())),
        (["**/*"], set(_sample_archive_files().keys())),
        (["prometheus-*/prometheus"], {"prometheus-1.0.0/prometheus"}),
        (["dir/*"], {"dir/a.txt", "dir/sub/b.txt"}),
        (["dir/**"], {"dir/a.txt", "dir/sub/b.txt"}),
        (["top.txt", "dir/*"], {"top.txt", "dir/a.txt", "dir/sub/b.txt"}),
        (["dir", "dir/a.txt"], {"dir/a.txt", "dir/sub/b.txt"}),
    ],
)
def test_batch_extract_mapping_matrix(
    tmp_path: Path,
    requests_mock,
    patterns: list[str],
    expected_keys: set[str],
):
    files = _sample_archive_files()
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(files))

    dest = tmp_path / "out"
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract=patterns,
        version=TAG_V1,
    )
    installer.run()

    expected = {k: v for k, v in files.items() if k in expected_keys}
    assert _collect_rel_files(dest) == expected


def test_single_exact_directory_extract(tmp_path: Path, requests_mock):
    files = _sample_archive_files()
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(files))

    dest = tmp_path / "dir_out"
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract="dir",
        version=TAG_V1,
    )
    installer.run()

    assert _collect_rel_files(dest) == {
        "a.txt": b"a-content",
        "sub/b.txt": b"b-content",
    }


def test_filename_with_double_dots_is_allowed(tmp_path: Path, requests_mock):
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz({"foo..bar.txt": b"ok"}))

    dest = tmp_path / "foo_out"
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract="foo..bar.txt",
        version=TAG_V1,
    )
    installer.run()
    assert dest.read_bytes() == b"ok"


@pytest.mark.parametrize(
    "patterns",
    [
        ["missing.txt"],
        ["top.txt", "missing.txt"],
        ["."],
        [""],
        ["./"],
    ],
)
def test_unmatched_or_invalid_pattern_fails_atomically(
    tmp_path: Path, requests_mock, patterns: list[str]
):
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(_sample_archive_files()))

    dest = tmp_path / "out"
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract=patterns,
        version=TAG_V1,
    )
    with pytest.raises(SystemExit) as exc:
        installer.run()
    assert exc.value.code == 1
    assert not dest.exists()


def test_batch_destination_is_existing_file_fails(tmp_path: Path, requests_mock):
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(_sample_archive_files()))

    dest = tmp_path / "existing_file"
    dest.write_bytes(b"keep-me")
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract=["*"],
        version=TAG_V1,
    )
    with pytest.raises(SystemExit) as exc:
        installer.run()
    assert exc.value.code == 1
    assert dest.read_bytes() == b"keep-me"


def test_batch_target_directory_conflict_fails_atomically(
    tmp_path: Path, requests_mock
):
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(_sample_archive_files()))

    dest = tmp_path / "out"
    conflict_dir = dest / "top.txt"
    conflict_dir.mkdir(parents=True)
    sentinel = conflict_dir / "keep.txt"
    sentinel.write_bytes(b"do-not-delete")

    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract=["*"],
        version=TAG_V1,
    )
    with pytest.raises(SystemExit) as exc:
        installer.run()
    assert exc.value.code == 1
    assert sentinel.read_bytes() == b"do-not-delete"
    assert not (dest / "dir").exists()


def test_batch_intermediate_parent_file_conflict_fails_atomically(
    tmp_path: Path, requests_mock
):
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(_sample_archive_files()))

    dest = tmp_path / "out"
    dest.mkdir()
    blocker = dest / "dir"
    blocker.write_bytes(b"blocking-file")

    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract=["*"],
        version=TAG_V1,
    )
    with pytest.raises(SystemExit) as exc:
        installer.run()
    assert exc.value.code == 1
    assert blocker.read_bytes() == b"blocking-file"
    assert not (dest / "top.txt").exists()


def test_single_directory_destination_is_file_fails(tmp_path: Path, requests_mock):
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(_sample_archive_files()))

    dest = tmp_path / "dest_file"
    dest.write_bytes(b"original")
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract="dir",
        version=TAG_V1,
    )
    with pytest.raises(SystemExit) as exc:
        installer.run()
    assert exc.value.code == 1
    assert dest.read_bytes() == b"original"


@pytest.mark.parametrize(
    "bad_pattern",
    [
        "../*",
        "..",
        "a/../../b",
        "..\\..\\secret",
        "/abs/path",
        "C:/Windows/x",
        "C:foo",
    ],
)
def test_path_traversal_patterns_rejected(
    tmp_path: Path, requests_mock, bad_pattern: str
):
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz({"top.txt": b"ok"}))

    dest = tmp_path / "out"
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract=[bad_pattern],
        version=TAG_V1,
    )
    with pytest.raises(SystemExit) as exc:
        installer.run()
    assert exc.value.code == 1
    assert not dest.exists()


@pytest.mark.parametrize(
    "patterns, symlink_name",
    [
        (["*"], "top.txt"),
        (["*"], "a.txt"),
        (["*"], "sub"),
        ("top.txt", "top.txt"),
        ("dir", "b.txt"),
    ],
)
def test_symlink_in_extracted_archive_rejected(
    tmp_path: Path,
    requests_mock,
    monkeypatch,
    patterns: str | list[str],
    symlink_name: str,
):
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(_sample_archive_files()))

    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self.name == symlink_name and "extracted" in self.parts:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)

    dest = tmp_path / "out"
    installer = GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest,
        extract=patterns,
        version=TAG_V1,
    )
    with pytest.raises(SystemExit) as exc:
        installer.run()
    assert exc.value.code == 1
    assert not dest.exists()


def test_batch_chmod_and_chown_cross_platform(
    tmp_path: Path, requests_mock, monkeypatch
):
    files = {"top.txt": b"top", "dir/a.txt": b"a"}
    asset = "pkg-1.0.0.tar.gz"
    _mock_release_asset(requests_mock, asset, _make_tar_gz(files))

    chmod_calls: list[tuple[Path, int]] = []
    chown_calls: list[tuple[Path, str, str]] = []
    orig_chmod = Path.chmod

    def fake_chmod(self: Path, mode: int, *args, **kwargs):
        if self.is_relative_to(tmp_path):
            chmod_calls.append((self, mode))
            return
        orig_chmod(self, mode, *args, **kwargs)

    def fake_chown(path: Path, user: str, group: str) -> None:
        chown_calls.append((path, user, group))

    monkeypatch.setattr(Path, "chmod", fake_chmod)
    monkeypatch.setattr("gh_release_install.main.chown", fake_chown)

    # Windows guard: chown must not be invoked
    monkeypatch.setattr("gh_release_install.main.sys.platform", "win32")
    dest_win = tmp_path / "win_out"
    GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest_win,
        extract=["*"],
        version=TAG_V1,
        owner="alice",
        mode="640",
    ).run()

    expected_win_targets = {dest_win / "top.txt", dest_win / "dir" / "a.txt"}
    assert {p for p, _ in chmod_calls} == expected_win_targets
    assert all(m == 0o640 for _, m in chmod_calls)
    assert not chown_calls

    # POSIX: chown invoked for each file with group defaulting to owner
    chmod_calls.clear()
    monkeypatch.setattr("gh_release_install.main.sys.platform", "linux")
    dest_posix = tmp_path / "posix_out"
    GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest_posix,
        extract=["*"],
        version=TAG_V1,
        owner="alice",
    ).run()

    expected_posix_targets = {dest_posix / "top.txt", dest_posix / "dir" / "a.txt"}
    assert {p for p, _ in chmod_calls} == expected_posix_targets
    assert all(m == 0o755 for _, m in chmod_calls)
    assert set(chown_calls) == {
        (dest_posix / "top.txt", "alice", "alice"),
        (dest_posix / "dir" / "a.txt", "alice", "alice"),
    }

    # POSIX with explicit group
    chown_calls.clear()
    dest_group = tmp_path / "posix_group_out"
    GhReleaseInstall(
        repository=REPO,
        asset=asset,
        destination=dest_group,
        extract=["*"],
        version=TAG_V1,
        owner="alice",
        group="staff",
    ).run()
    assert set(chown_calls) == {
        (dest_group / "top.txt", "alice", "staff"),
        (dest_group / "dir" / "a.txt", "alice", "staff"),
    }


def test_batch_directory_local_version_skip_reinstall_and_upgrade(
    tmp_path: Path, requests_mock
):
    asset_v1 = "pkg-1.0.0.tar.gz"
    asset_v2 = "pkg-2.0.0.tar.gz"
    _mock_release_asset(
        requests_mock,
        asset_v1,
        _make_tar_gz({"top.txt": b"v1", "dir/a.txt": b"a1"}),
        tag=TAG_V1,
    )
    _mock_release_asset(
        requests_mock,
        asset_v2,
        _make_tar_gz({"top.txt": b"v2", "dir/a.txt": b"a2"}),
        tag=TAG_V2,
    )

    dest = tmp_path / "app"
    version_file = tmp_path / "app.version"

    # Initial install v1.0.0
    GhReleaseInstall(
        repository=REPO,
        asset="pkg-{version}.tar.gz",
        destination=dest,
        extract=["*"],
        version=TAG_V1,
        version_file="{destination}.version",
    ).run()
    assert version_file.read_text(encoding="utf-8") == TAG_V1
    assert _collect_rel_files(dest) == {"top.txt": b"v1", "dir/a.txt": b"a1"}
    assert requests_mock.call_count == 1

    # Same version -> skip before downloading
    with pytest.raises(SystemExit) as exc:
        GhReleaseInstall(
            repository=REPO,
            asset="pkg-{version}.tar.gz",
            destination=dest,
            extract=["*"],
            version=TAG_V1,
            version_file="{destination}.version",
        ).run()
    assert exc.value.code == 0
    assert requests_mock.call_count == 1

    # Remove installed directory while keeping version file -> reinstall
    shutil.rmtree(dest)
    GhReleaseInstall(
        repository=REPO,
        asset="pkg-{version}.tar.gz",
        destination=dest,
        extract=["*"],
        version=TAG_V1,
        version_file="{destination}.version",
    ).run()
    assert _collect_rel_files(dest) == {"top.txt": b"v1", "dir/a.txt": b"a1"}
    assert requests_mock.call_count == 2

    # Upgrade to v2.0.0 -> overwrites files and updates version file
    GhReleaseInstall(
        repository=REPO,
        asset="pkg-{version}.tar.gz",
        destination=dest,
        extract=["*"],
        version=TAG_V2,
        version_file="{destination}.version",
    ).run()
    assert version_file.read_text(encoding="utf-8") == TAG_V2
    assert _collect_rel_files(dest) == {"top.txt": b"v2", "dir/a.txt": b"a2"}
    assert requests_mock.call_count == 3
