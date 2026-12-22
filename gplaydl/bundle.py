"""Pack downloaded APKs into single-file bundles (.apks / .xapk / .apkm).

The three formats are all ZIP archives of a base APK plus split APKs (and
optionally OBB files); they differ only in layout and metadata file:

* ``.xapk`` -- APKPure/APKCombo style: flat entries (``<package>.apk``,
  ``config.<...>.apk``), a ``manifest.json`` index and OBBs under
  ``Android/obb/<package>/``.
* ``.apkm`` -- APKMirror style: ``base.apk`` plus ``split_config.<...>`` /
  ``split_<...>`` entries and an ``info.json``.
* ``.apks`` -- SAI style: ``base.apk`` plus ``split_<...>`` entries and
  ``meta.sai_v2.json`` (the format SAI's installer exports/imports). This is
  deliberately *not* a bundletool APK set: bundletool's ``toc.pb`` covers
  every device variant generated from an AAB, while we only hold the splits
  Google Play delivered for the requested architecture.

APK/OBB entries are stored uncompressed (they are ZIPs already, so deflating
again gains ~nothing); only the small JSON metadata is deflated. The
container itself is unsigned -- the APKs inside keep their original Play
signatures untouched.
"""

from __future__ import annotations

import json
import re
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

BUNDLE_FORMATS = ("apks", "xapk", "apkm")

_RE_GPLAYDL_APK = re.compile(
    r"^(?P<pkg>.+)-(?P<vc>\d+)(?:-(?P<split>.+))?\.apk$", re.IGNORECASE
)
_RE_OBB = re.compile(
    r"^(?:main|patch)\.(?P<vc>\d+)\.(?P<pkg>.+)\.obb$", re.IGNORECASE
)

_ABI_SUFFIXES = {
    "arm64_v8a": "arm64-v8a",
    "armeabi_v7a": "armeabi-v7a",
    "armeabi": "armeabi",
    "x86": "x86",
    "x86_64": "x86_64",
}
_DENSITY_SUFFIXES = {
    "ldpi": "120",
    "mdpi": "160",
    "tvdpi": "213",
    "hdpi": "240",
    "xhdpi": "320",
    "xxhdpi": "480",
    "xxxhdpi": "640",
    "nodpi": "nodpi",
}


class BundleError(Exception):
    """Raised when a set of files cannot be packed into a bundle."""


@dataclass
class BundleMeta:
    """Optional descriptive metadata for bundle index files."""

    package: str = ""
    title: str = ""
    version_name: str = ""


@dataclass
class BundleEntry:
    """One file inside a bundle: the base APK, a split APK, or an OBB."""

    kind: str
    split_id: str
    source: Path


@dataclass
class BundleGroup:
    """All files for one package + version code (one bundle per group)."""

    package: str
    version_code: Optional[int]
    entries: list[BundleEntry] = field(default_factory=list)

    @property
    def base(self) -> BundleEntry:
        return next(e for e in self.entries if e.kind == "base")

    @property
    def splits(self) -> list[BundleEntry]:
        return sorted(
            (e for e in self.entries if e.kind == "split"),
            key=lambda e: e.split_id,
        )

    @property
    def obbs(self) -> list[BundleEntry]:
        return sorted(
            (e for e in self.entries if e.kind == "obb"),
            key=lambda e: e.source.name,
        )


@dataclass
class _Parsed:
    source: Path
    package: Optional[str]
    version_code: Optional[int]
    kind: str
    split_id: str = ""


def _canonical_split_id(name: str) -> str:
    return name[len("split_"):] if name.startswith("split_") else name


def _parse_apk(path: Path) -> _Parsed:
    m = _RE_GPLAYDL_APK.match(path.name)
    if m:
        split = m.group("split")
        if split is None:
            return _Parsed(path, m.group("pkg"), int(m.group("vc")), "base")
        return _Parsed(
            path, m.group("pkg"), int(m.group("vc")), "split",
            _canonical_split_id(split),
        )
    stem = path.name[:-4]
    if stem == "base":
        return _Parsed(path, None, None, "base")
    if stem.startswith(("config.", "split_config.", "split_")):
        return _Parsed(path, None, None, "split", _canonical_split_id(stem))
    return _Parsed(path, stem if "." in stem else None, None, "base")


def _parse_obb(path: Path) -> _Parsed:
    m = _RE_OBB.match(path.name)
    if m:
        return _Parsed(path, m.group("pkg"), int(m.group("vc")), "obb")
    return _Parsed(path, None, None, "obb")


def classify_files(
    files: list[Path], package_hint: str = ""
) -> tuple[list[BundleGroup], list[Path]]:
    """Group downloaded files into per-(package, version) bundle groups.

    Returns (groups, excluded) where excluded holds .dm files: DEX metadata
    is an adb install-multiple argument, not bundle content, so it stays
    loose beside the bundle. Raises BundleError for mixed packages,
    duplicate splits, a missing/duplicated base APK, or a package name that
    cannot be determined.
    """
    seen: set[Path] = set()
    parsed: list[_Parsed] = []
    excluded: list[Path] = []
    for path in files:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if not path.is_file():
            raise BundleError(f"file not found: {path}")
        suffix = path.suffix.lower()
        if suffix == ".dm":
            excluded.append(path)
        elif suffix == ".apk":
            parsed.append(_parse_apk(path))
        elif suffix == ".obb":
            parsed.append(_parse_obb(path))
        else:
            raise BundleError(
                f"unsupported file type: {path.name} (expected .apk or .obb)"
            )
    if not parsed:
        raise BundleError("no APK/OBB files to bundle.")
    known = {p.package for p in parsed if p.package}
    if package_hint:
        known.discard(package_hint)
        if known:
            raise BundleError(
                f"files belong to multiple packages ({', '.join(sorted(known))}) "
                f"and --package {package_hint}; bundle one app at a time."
            )
        package = package_hint
    elif len(known) == 1:
        package = next(iter(known))
    elif len(known) > 1:
        raise BundleError(
            f"files belong to multiple packages ({', '.join(sorted(known))}); "
            "bundle one app at a time."
        )
    else:
        raise BundleError(
            "cannot determine the package name from the filenames; "
            "pass --package <name>."
        )
    known_vcs = {p.version_code for p in parsed if p.version_code is not None}
    for p in parsed:
        p.package = p.package or package
        if p.version_code is None and len(known_vcs) == 1:
            p.version_code = next(iter(known_vcs))
    groups: dict[Optional[int], BundleGroup] = {}
    split_ids: dict[Optional[int], dict[str, Path]] = {}
    obb_names: dict[Optional[int], dict[str, Path]] = {}
    for p in parsed:
        group = groups.setdefault(
            p.version_code,
            BundleGroup(package=package, version_code=p.version_code),
        )
        group.entries.append(BundleEntry(p.kind, p.split_id, p.source))
        if p.kind == "split":
            ids = split_ids.setdefault(p.version_code, {})
            if p.split_id in ids:
                raise BundleError(
                    f"duplicate split {p.split_id!r} for "
                    f"{package} ({ids[p.split_id].name}, {p.source.name})."
                )
            ids[p.split_id] = p.source
        elif p.kind == "obb":
            names = obb_names.setdefault(p.version_code, {})
            if p.source.name in names:
                raise BundleError(f"duplicate OBB file: {p.source.name}")
            names[p.source.name] = p.source
    ordered: list[BundleGroup] = []
    for vc in sorted(groups, key=lambda v: (v is None, v or 0)):
        group = groups[vc]
        bases = [e for e in group.entries if e.kind == "base"]
        label = f"{package} ({vc})" if vc else package
        if not bases:
            names = ", ".join(e.source.name for e in group.entries)
            raise BundleError(
                f"no base APK found for {label} (got: {names}). "
                "A bundle needs the base APK next to its splits."
            )
        if len(bases) > 1:
            names = ", ".join(e.source.name for e in bases)
            raise BundleError(
                f"multiple base APKs for {label}: {names}. "
                "Bundle one version/architecture set at a time."
            )
        group.entries.sort(
            key=lambda e: (
                0 if e.kind == "base" else 1 if e.kind == "split" else 2,
                e.split_id or e.source.name,
            )
        )
        ordered.append(group)
    return ordered, excluded


def bundle_filename(package: str, version_code: Optional[int], fmt: str) -> str:
    if version_code:
        return f"{package}-{version_code}.{fmt}"
    return f"{package}.{fmt}"


def _config_suffix(split_id: str) -> Optional[str]:
    return split_id[len("config."):] if split_id.startswith("config.") else None


def _xapk_manifest(group: BundleGroup, title: str, version_name: str) -> dict:
    splits = group.splits
    manifest: dict = {
        "xapk_version": 2,
        "package_name": group.package,
        "name": title,
    }
    if group.version_code:
        manifest["version_code"] = str(group.version_code)
    if version_name:
        manifest["version_name"] = version_name
    configs = [
        s.split_id for s in splits if _config_suffix(s.split_id) is not None
    ]
    if configs:
        manifest["split_configs"] = configs
    manifest["total_size"] = sum(e.source.stat().st_size for e in group.entries)
    manifest["split_apks"] = [
        {"file": f"{group.package}.apk", "id": "base"}
    ] + [{"file": f"{s.split_id}.apk", "id": s.split_id} for s in splits]
    manifest["expansions"] = [
        {
            "file": f"Android/obb/{group.package}/{o.source.name}",
            "install_location": "EXTERNAL_STORAGE",
            "install_path": f"Android/obb/{group.package}/{o.source.name}",
        }
        for o in group.obbs
    ]
    return manifest


def _apkm_info(group: BundleGroup, title: str, version_name: str) -> dict:
    suffixes = [
        s for s in (_config_suffix(e.split_id) for e in group.splits)
        if s is not None
    ]
    arches = [_ABI_SUFFIXES[s] for s in suffixes if s in _ABI_SUFFIXES]
    dpis = [_DENSITY_SUFFIXES[s] for s in suffixes if s in _DENSITY_SUFFIXES]
    languages = [
        s for s in suffixes
        if s not in _ABI_SUFFIXES and s not in _DENSITY_SUFFIXES
        and re.fullmatch(r"[a-z]{2,3}([_-].*)?", s, re.IGNORECASE)
    ]
    release = version_name or (str(group.version_code) if group.version_code else "")
    apk_title = " ".join(part for part in (title, version_name) if part) or group.package
    info: dict = {
        "apkm_version": 5,
        "apk_title": apk_title,
        "app_name": title,
        "release_version": release,
        "variant": "(universal)",
        "release_title": apk_title,
    }
    if group.version_code:
        info["versioncode"] = str(group.version_code)
    info["pname"] = group.package
    info["post_date"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    info["capabilities"] = []
    if languages:
        info["languages"] = languages
    if arches:
        info["arches"] = arches
    info["dpis"] = list(dict.fromkeys(dpis)) or ["nodpi"]
    if group.obbs:
        info["obb_files"] = [o.source.name for o in group.obbs]
    return info


def _sai_meta(group: BundleGroup, title: str, version_name: str) -> dict:
    apk_bytes = sum(
        e.source.stat().st_size for e in group.entries if e.kind != "obb"
    )
    return {
        "package": group.package,
        "label": title,
        "version_code": group.version_code or 0,
        "version_name": version_name,
        "export_timestamp": int(time.time() * 1000),
        "split_apk": bool(group.splits),
        "meta_version": 2,
        "backup_components": [{"type": "apk_files", "size": apk_bytes}],
    }


def _base_arcname(fmt: str, package: str) -> str:
    return f"{package}.apk" if fmt == "xapk" else "base.apk"


def _split_arcname(fmt: str, split_id: str) -> str:
    return f"{split_id}.apk" if fmt == "xapk" else f"split_{split_id}.apk"


def _obb_arcname(fmt: str, package: str, entry: BundleEntry) -> str:
    if fmt == "xapk":
        return f"Android/obb/{package}/{entry.source.name}"
    return entry.source.name


def write_bundle(
    group: BundleGroup, fmt: str, dest: Path, meta: Optional[BundleMeta] = None
) -> Path:
    """Write one bundle group in one format to dest (atomically)."""
    fmt = fmt.lower().lstrip(".")
    if fmt not in BUNDLE_FORMATS:
        raise BundleError(
            f"unknown bundle format {fmt!r}; choose from {', '.join(BUNDLE_FORMATS)}."
        )
    meta = meta or BundleMeta()
    title = meta.title or group.package
    version_name = meta.version_name
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / (dest.name + ".tmp")
    written: set[str] = set()

    def add(source: Path, arcname: str, zf: zipfile.ZipFile) -> None:
        if arcname in written:
            raise BundleError(f"duplicate entry in bundle: {arcname}")
        written.add(arcname)
        zf.write(source, arcname, compress_type=zipfile.ZIP_STORED)

    def add_json(arcname: str, obj: dict, zf: zipfile.ZipFile) -> None:
        if arcname in written:
            raise BundleError(f"duplicate entry in bundle: {arcname}")
        written.add(arcname)
        data = (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode()
        zf.writestr(arcname, data, compress_type=zipfile.ZIP_DEFLATED)

    try:
        with zipfile.ZipFile(tmp, "w") as zf:
            add(group.base.source, _base_arcname(fmt, group.package), zf)
            for entry in group.splits:
                add(entry.source, _split_arcname(fmt, entry.split_id), zf)
            for entry in group.obbs:
                add(entry.source, _obb_arcname(fmt, group.package, entry), zf)
            if fmt == "xapk":
                add_json("manifest.json", _xapk_manifest(group, title, version_name), zf)
            elif fmt == "apkm":
                add_json("info.json", _apkm_info(group, title, version_name), zf)
            else:
                add_json("meta.sai_v2.json", _sai_meta(group, title, version_name), zf)
        tmp.replace(dest)
    except BundleError:
        tmp.unlink(missing_ok=True)
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        tmp.unlink(missing_ok=True)
        raise BundleError(f"failed to write bundle {dest}: {exc}") from exc
    return dest


def pack_files(
    files: list[Path],
    formats: list[str],
    output_dir: Path,
    meta: Optional[BundleMeta] = None,
    package_hint: str = "",
) -> tuple[list[Path], list[Path]]:
    """Classify files and write one bundle per (version, format).

    Returns (created_bundles, excluded_dm_files). Existing bundles are
    replaced atomically.
    """
    clean: list[str] = []
    for raw in formats:
        fmt = raw.lower().lstrip(".")
        if fmt not in BUNDLE_FORMATS:
            raise BundleError(
                f"unknown bundle format {raw!r}; "
                f"choose from {', '.join(BUNDLE_FORMATS)}."
            )
        if fmt not in clean:
            clean.append(fmt)
    if not clean:
        raise BundleError("no bundle format requested.")
    groups, excluded = classify_files(files, package_hint=package_hint)
    created: list[Path] = []
    for group in groups:
        for fmt in clean:
            dest = output_dir / bundle_filename(group.package, group.version_code, fmt)
            created.append(write_bundle(group, fmt, dest, meta))
    return created, excluded