from __future__ import annotations

import logging
import sys
from os import environ, walk
from pathlib import Path, PureWindowsPath
from shutil import chown, move, unpack_archive
from tempfile import TemporaryDirectory

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .checksum import (
    compute_file_checksum,
    find_checksum_in_file,
    is_hexdigest,
    parse_checksum_option,
)
from .unpack import register_unpack_formats

__all__ = ["GhReleaseInstall"]

LATEST = "latest"
GLOB_CHARS = "*?["

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


def _is_glob_pattern(pattern: str) -> bool:
    return any(char in pattern for char in GLOB_CHARS)


def _normalize_extract_pattern(raw: str) -> str:
    pattern = raw.replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.rstrip("/")
    if (
        not pattern
        or pattern == "."
        or pattern.startswith("/")
        or PureWindowsPath(pattern).drive
        or ".." in pattern.split("/")
    ):
        logger.error("Invalid extract pattern '%s'", raw)
        sys.exit(1)
    return pattern


def _ensure_safe_extract_path(path: Path, extract_root: Path) -> None:
    if path.is_symlink():
        logger.error("Refusing to extract symlink '%s'", path)
        sys.exit(1)
    if not path.resolve().is_relative_to(extract_root):
        logger.error("Extracted path '%s' escapes archive root", path)
        sys.exit(1)


def _expand_directory_files(directory: Path, extract_root: Path) -> list[Path]:
    files: list[Path] = []
    for current, dirnames, filenames in walk(directory, followlinks=False):
        dirnames.sort()
        filenames.sort()
        current_path = Path(current)
        _ensure_safe_extract_path(current_path, extract_root)
        for dirname in dirnames:
            _ensure_safe_extract_path(current_path / dirname, extract_root)
        for filename in filenames:
            file_path = current_path / filename
            _ensure_safe_extract_path(file_path, extract_root)
            files.append(file_path)
    return files


def _match_pattern(extract_dir: Path, raw: str) -> list[Path]:
    pattern = _normalize_extract_pattern(raw)
    if not _is_glob_pattern(pattern):
        candidate = extract_dir.joinpath(*pattern.split("/"))
        if not candidate.exists() and not candidate.is_symlink():
            logger.error("Asset '%s' not found in archive", raw)
            sys.exit(1)
        return [candidate]

    try:
        matches = list(extract_dir.glob(pattern))
    except (ValueError, NotImplementedError) as exc:
        logger.error("Invalid extract pattern '%s': %s", raw, exc)
        sys.exit(1)

    filtered = sorted(
        (match for match in matches if match.relative_to(extract_dir) != Path(".")),
        key=lambda path: path.relative_to(extract_dir).as_posix(),
    )
    if not filtered:
        logger.error("Asset '%s' not found in archive", raw)
        sys.exit(1)
    return filtered


def _validate_target_paths(dest_dir: Path, targets: list[Path]) -> None:
    if dest_dir.exists() and not dest_dir.is_dir():
        logger.error("Destination '%s' exists and is not a directory", dest_dir)
        sys.exit(1)

    dest_root = dest_dir.resolve()
    for target in targets:
        if not target.resolve().is_relative_to(dest_root):
            logger.error(
                "Target path '%s' escapes destination directory '%s'",
                target,
                dest_dir,
            )
            sys.exit(1)
        if target.exists() and target.is_dir():
            logger.error(
                "Cannot overwrite existing directory '%s' with file",
                target,
            )
            sys.exit(1)
        current = target.parent
        while current not in (dest_dir, current.parent):
            if current.exists() and not current.is_dir():
                logger.error(
                    "Cannot create directory '%s': existing non-directory path",
                    current,
                )
                sys.exit(1)
            current = current.parent


# pylint: disable=too-few-public-methods
class Release:
    def __init__(self, tag: str) -> None:
        self.tag = tag

    @property
    def version(self) -> str:
        return self.tag.strip("v")


def get_latest_tag(session: Session, repository: str) -> str:
    url = f"https://api.github.com/repos/{repository}/releases/latest"
    with session.get(url) as res:
        res.raise_for_status()
        body = res.json()

    return body["tag_name"]


# pylint: disable=too-many-instance-attributes
class GhReleaseInstall:
    _target: Release | None = None
    _local: Release | None = None
    _session: Session

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def __init__(
        self,
        repository: str,
        asset: str,
        destination: str | Path,
        extract: str | list[str] | None = None,
        version: str = LATEST,
        version_file: str | None = None,
        checksum: str | None = None,
        owner: str | None = None,
        group: str | None = None,
        mode: str | None = None,
    ):
        self._repository = repository
        self._asset = asset
        self._destination = str(destination)
        self._extract: str | list[str] | None = extract
        self._version = version
        self._version_file = version_file

        self.checksum_algorithm, self._checksum = None, None
        if checksum is not None:
            self.checksum_algorithm, self._checksum = parse_checksum_option(checksum)

        self._owner = owner
        self._group = group
        self._mode = mode

        self._session = Session()
        max_retries = Retry(total=3, connect=3, backoff_factor=0.5)
        self._session.mount("https://", HTTPAdapter(max_retries=max_retries))

        if "GITHUB_TOKEN" in environ:
            logger.debug("Loading GITHUB_TOKEN from env")
            github_token = environ.get("GITHUB_TOKEN")
            self._session.headers.update({"Authorization": f"token {github_token}"})

        register_unpack_formats()

    def _resolve_path(self, path: str, **variables: str) -> str:
        if self._target is not None:
            variables["tag"] = self._target.tag
            variables["version"] = self._target.version

        return path.format(**variables)

    @property
    def asset(self) -> str:
        return self._resolve_path(self._asset)

    @property
    def destination(self) -> Path:
        destination = Path(self._resolve_path(self._destination))

        if self._is_batch_extract():
            return destination

        if destination.is_dir():
            return destination / self.asset

        return destination

    @property
    def extract(self) -> str | list[str] | None:
        if self._extract is None:
            return None
        if isinstance(self._extract, str):
            return self._resolve_path(self._extract)
        return [self._resolve_path(pattern) for pattern in self._extract]

    def _raw_extract_patterns(self) -> list[str]:
        if self._extract is None:
            return []
        if isinstance(self._extract, str):
            return [self._extract]
        return list(self._extract)

    @property
    def extract_patterns(self) -> list[str]:
        return [self._resolve_path(pattern) for pattern in self._raw_extract_patterns()]

    def _is_batch_extract(self) -> bool:
        patterns = self._raw_extract_patterns()
        return len(patterns) > 1 or any(
            _is_glob_pattern(pattern) for pattern in patterns
        )

    def _destination_exists(self) -> bool:
        if not self._raw_extract_patterns():
            return self.destination.is_file()
        if self._is_batch_extract():
            return self.destination.is_dir()
        return self.destination.exists()

    @property
    def version_file(self) -> Path | None:
        if self._version_file is None:
            return None

        return Path(
            self._resolve_path(
                self._version_file,
                destination=str(self.destination),
            )
        )

    @property
    def checksum(self) -> str | None:
        if self._checksum is None:
            return None
        return self._resolve_path(self._checksum)

    def _github_asset_url(self, asset: str) -> str:
        assert self._target is not None
        return f"https://github.com/{self._repository}/releases/download/{self._target.tag}/{asset}"

    def _get_target_version(self):
        """
        If not provided, get latest tag/version from the Github repository.
        """
        if self._version == LATEST:
            self._target = Release(get_latest_tag(self._session, self._repository))
        else:
            self._target = Release(self._version)

        logger.debug("Target version is '%s'", self._target.version)

    def _get_local_version(self):
        """
        Get local tag / version from possible version file.
        """
        if self.version_file is not None and self.version_file.is_file():
            self._local = Release(self.version_file.read_text(encoding="utf-8"))
            logger.debug("Local version is '%s'", self._local.version)

    def _get_checksum_from_url(self, url: str) -> str | None:
        """
        Download checksum file from the provided url and extract the checksum.
        """
        with self._session.get(url) as res:
            if res.status_code == 404:
                return None
            res.raise_for_status()

            return find_checksum_in_file(res.text, self.asset)

    def _verify_checksum(self, asset_file: Path) -> bool:
        """
        Verify asset checksum, first check against a possible hand written digest,
        then check against a digest from a asset checksum file.
        """
        assert self.checksum is not None
        assert self.checksum_algorithm is not None

        local_checksum = compute_file_checksum(self.checksum_algorithm, asset_file)

        # We hope nobody will ever pass a asset filename that matches this check
        if is_hexdigest(self.checksum_algorithm, self.checksum):
            return local_checksum == self.checksum

        target_checksum_url = self._github_asset_url(self.checksum)
        target_checksum = self._get_checksum_from_url(target_checksum_url)
        return local_checksum == target_checksum

    def _download_release_asset(self, tmp_dir: Path):
        """
        Download target version release file in a temporary file.
        """
        url = self._github_asset_url(self.asset)
        with self._session.get(url, stream=True) as res:
            res.raise_for_status()
            tmp_file = tmp_dir / self.asset

            logger.debug("Saving asset to '%s'", tmp_file)
            with tmp_file.open("wb") as tmp_fd:
                for chunk in res.iter_content(chunk_size=2048):
                    tmp_fd.write(chunk)

        return tmp_file

    def _extract_release_asset(self, tmp_dir: Path, asset_file: Path) -> Path:
        """
        Extract downloaded release archive into an isolated directory.
        """
        extract_dir = tmp_dir / "extracted"
        extract_dir.mkdir()
        unpack_archive(asset_file, extract_dir)
        return extract_dir

    def _install_single_file(self, src: Path, dst: Path) -> None:
        if dst.is_file():
            dst.unlink()

        move(str(src), str(dst))

        if self._mode is not None:
            dst.chmod(int(self._mode, 8))
        else:
            dst.chmod(0o755)

        if self._owner is not None and sys.platform != "win32":
            chown(dst, self._owner, self._group or self._owner)

        logger.info("Installed file to '%s'", dst)

    def _install_extracted_files(
        self, dest_dir: Path, mapping: dict[Path, Path]
    ) -> None:
        _validate_target_paths(dest_dir, list(mapping.keys()))
        dest_dir.mkdir(parents=True, exist_ok=True)
        for target, src in mapping.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            self._install_single_file(src, target)

    def _collect_batch_mapping(
        self, extract_dir: Path, dest_dir: Path
    ) -> dict[Path, Path]:
        extract_root = extract_dir.resolve()
        all_matches: list[Path] = []
        for raw in self.extract_patterns:
            all_matches.extend(_match_pattern(extract_dir, raw))

        mapping: dict[Path, Path] = {}
        for match in all_matches:
            _ensure_safe_extract_path(match, extract_root)
            if match.is_dir():
                for file_path in _expand_directory_files(match, extract_root):
                    target = dest_dir / file_path.relative_to(extract_dir)
                    mapping.setdefault(target, file_path)
            else:
                target = dest_dir / match.relative_to(extract_dir)
                mapping.setdefault(target, match)
        return mapping

    def _install_from_archive(self, extract_dir: Path) -> None:
        if self._is_batch_extract():
            mapping = self._collect_batch_mapping(extract_dir, self.destination)
            self._install_extracted_files(self.destination, mapping)
            return

        extract_root = extract_dir.resolve()
        matched = _match_pattern(extract_dir, self.extract_patterns[0])[0]
        _ensure_safe_extract_path(matched, extract_root)

        if matched.is_dir():
            files = _expand_directory_files(matched, extract_root)
            mapping = {
                self.destination / file_path.relative_to(matched): file_path
                for file_path in files
            }
            self._install_extracted_files(self.destination, mapping)
            return

        self._install_single_file(matched, self.destination)

    def run(self):
        self._get_target_version()
        self._get_local_version()

        if self._local is not None:
            if not self._destination_exists():
                logger.warning(
                    "Local version is referring to an inexistent asset '%s'",
                    self.destination,
                )
            elif self._target.version == self._local.version:
                logger.info("Target version is already installed")
                sys.exit(0)

        with TemporaryDirectory(prefix="gh-release-installer") as tmp_dir_name:
            tmp_dir = Path(tmp_dir_name)
            asset_file = self._download_release_asset(tmp_dir)

            if self.checksum is not None:
                if not self._verify_checksum(asset_file):
                    logger.error("Checksum verification failed")
                    sys.exit(1)
                logger.info("Checksum verification succeeded")

            if self.extract_patterns:
                extract_dir = self._extract_release_asset(tmp_dir, asset_file)
                logger.info("Extracted archive to '%s'", extract_dir)
                self._install_from_archive(extract_dir)
            else:
                self._install_single_file(asset_file, self.destination)

        # Save to local tag/version file
        if self.version_file is not None:
            self.version_file.write_text(self._target.tag, encoding="utf-8")
            logger.info("Saved version file to '%s'", self.version_file)
