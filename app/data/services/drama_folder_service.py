import re
from dataclasses import dataclass
from pathlib import Path

VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".ts"}
)


@dataclass(frozen=True)
class DramaFolderScanResult:
    name: str
    folder_path: str
    episode_count: int
    video_files: tuple[str, ...]


class DramaFolderError(ValueError):
    """剧集目录扫描失败。"""


def natural_sort_key(name: str) -> list[tuple[int, int | str]]:
    """自然排序：1, 2, 3, 10, 11（避免 1, 10, 11, 2 的字典序分集错位）。"""
    parts = re.split(r"(\d+)", str(name))
    key: list[tuple[int, int | str]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return key


def scan_drama_folder(folder_path: str) -> DramaFolderScanResult:
    """扫描剧集文件夹，统计其中的视频文件。"""
    root = Path(folder_path).expanduser().resolve()
    if not root.is_dir():
        raise DramaFolderError("所选路径不是有效文件夹。")

    videos = sorted(
        (p for p in root.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS),
        key=lambda p: (natural_sort_key(p.stem), p.suffix.lower(), p.name.lower()),
    )
    if not videos:
        raise DramaFolderError("该文件夹内未找到支持的视频文件（如 mp4、mkv 等）。")

    return DramaFolderScanResult(
        name=root.name,
        folder_path=str(root),
        episode_count=len(videos),
        video_files=tuple(str(p) for p in videos),
    )


def list_drama_folders_under(root_path: str) -> list[str]:
    """扫描目录下各子文件夹，返回包含视频的剧集目录路径列表。"""
    root = Path(root_path).expanduser().resolve()
    if not root.is_dir():
        return []

    folders: list[str] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_dir():
            continue
        try:
            scan = scan_drama_folder(str(child))
            folders.append(scan.folder_path)
            continue
        except DramaFolderError:
            pass
        subdirs = sorted(
            (p for p in child.iterdir() if p.is_dir()),
            key=lambda p: p.name.lower(),
        )
        if len(subdirs) == 1:
            try:
                scan = scan_drama_folder(str(subdirs[0]))
                folders.append(scan.folder_path)
            except DramaFolderError:
                continue
    return folders
