"""Typer CLI application: link, auth, download, pack, info, search, list-splits."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import typer
from rich import print as rprint
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from gplaydl import __version__
from gplaydl.api import (
    AppDetails,
    AppNotAvailableError,
    AppNotSupportedError,
    AuthExpiredError,
    PlayAPIError,
    archs_from_splits,
    get_delivery,
    get_details,
    list_splits as api_list_splits,
    purchase,
    search_apps,
)
from gplaydl.auth import (
    DispenserError,
    clear_auth,
    dispenser_base,
    ensure_auth,
    fetch_token,
    fetch_token_for_profile,
    save_auth,
)
from gplaydl.bundle import (
    BUNDLE_FORMATS,
    BundleError,
    BundleMeta,
    bundle_filename,
    classify_files,
    write_bundle,
)
from gplaydl.download import DownloadError, DownloadSpec, download_batch
from gplaydl.onboarding import ensure_linked, link as run_link
from gplaydl.profiles import (
    ABI_TOKENS,
    get_compat_profiles,
    get_discovery_profiles,
    get_priority_profiles,
)

VALID_ARCHS = tuple(ABI_TOKENS) + ("tv", "wear")  # arm64, armv7, x86, x86_64, tv, wear
MAX_COMPAT_RETRIES = 6

console = Console()
err = Console(stderr=True)

app = typer.Typer(
    name="gplaydl",
    help="Download APKs from Google Play using your own linked Google accounts.",
    add_completion=False,
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    if value:
        rprint(f"gplaydl [bold]{__version__}[/bold]")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", "-V", callback=_version_callback, is_eager=True,
        help="Show version and exit.",
    ),
) -> None:
    """Download APKs from the Google Play Store."""


# ── link ────────────────────────────────────────────────────────────────────


@app.command()
def link(
    dispenser: Optional[str] = typer.Option(None, "--dispenser", "-d", help="Dispenser to link with."),
    code: Optional[str] = typer.Option(None, "--code", help="Pairing code from the Authenticator app."),
) -> None:
    """Link this machine to the dispenser with a pairing code."""
    run_link(console, dispenser_base(dispenser), code)


# ── auth ────────────────────────────────────────────────────────────────────


@app.command()
def auth(
    arch: str = typer.Option("arm64", help="Device type: arm64, armv7, x86, x86_64, tv or wear."),
    dispenser: Optional[str] = typer.Option(None, "--dispenser", "-d", help="Custom dispenser URL."),
    email: Optional[str] = typer.Option(None, "--email", "-e", help="Pick a specific account by address when you linked several."),
    clear: bool = typer.Option(False, "--clear", help="Remove all cached tokens."),
) -> None:
    """Get an auth token from the dispenser."""
    if clear:
        clear_auth()
        rprint("[green]All cached tokens removed.[/green]")
        raise typer.Exit()

    ensure_linked(console, dispenser)

    rprint(f"[dim]Dispenser:[/dim] {dispenser_base(dispenser)}")
    rprint(f"[dim]Architecture:[/dim] {arch}")
    rprint()

    try:
        with console.status("Rotating through device profiles..."):
            data = fetch_token(dispenser_url=dispenser, arch=arch, email=email)
    except DispenserError as exc:
        _print_dispenser_error(exc, dispenser)
        raise typer.Exit(code=1)

    if not data:
        err.print("[red]Authentication failed. Every device profile was rejected.[/red]")
        raise typer.Exit(code=1)

    path = save_auth(data, arch)
    rprint(Panel.fit(
        f"[bold green]Authenticated[/bold green]\n"
        f"Email  : {data.get('email', 'N/A')}\n"
        f"GSF ID : {data.get('gsfId', 'N/A')}\n"
        f"Saved  : {path}",
        title="Token",
    ))


# ── info ────────────────────────────────────────────────────────────────────


@app.command()
def info(
    package: str = typer.Argument(..., help="Package name (e.g. com.whatsapp)."),
    arch: str = typer.Option("arm64", help="Architecture for token."),
    dispenser: Optional[str] = typer.Option(None, "--dispenser", "-d", help="Custom dispenser URL."),
) -> None:
    """Show app details from Google Play."""
    auth_data = _require_auth(arch, dispenser)

    with console.status(f"Fetching details for [bold]{package}[/bold]..."):
        try:
            try:
                details = get_details(package, auth_data)
            except AuthExpiredError:
                auth_data = _require_auth(arch, dispenser, force=True)
                details = get_details(package, auth_data)
        except PlayAPIError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)

    table = Table(title=details.title or package, show_header=False, title_style="bold")
    table.add_column("Field", style="dim")
    table.add_column("Value")
    table.add_row("Package", details.package)
    table.add_row("Version", f"{details.version_string} ({details.version_code})")
    table.add_row("Developer", details.developer or "N/A")
    table.add_row("Rating", details.rating or "N/A")
    table.add_row("Downloads", details.downloads or "N/A")
    table.add_row("Play Store", details.play_url)
    console.print(table)


# ── search ──────────────────────────────────────────────────────────────────


@app.command()
def search(
    query: str = typer.Argument(..., help="Search query."),
    limit: int = typer.Option(10, "--limit", "-l", help="Max results."),
    arch: str = typer.Option("arm64", help="Architecture for token."),
    dispenser: Optional[str] = typer.Option(None, "--dispenser", "-d", help="Custom dispenser URL."),
) -> None:
    """Search for apps on Google Play."""
    auth_data = _require_auth(arch, dispenser)

    with console.status(f"Searching for [bold]{query}[/bold]..."):
        try:
            try:
                results = search_apps(query, auth_data, limit=limit)
            except AuthExpiredError:
                auth_data = _require_auth(arch, dispenser, force=True)
                results = search_apps(query, auth_data, limit=limit)
        except PlayAPIError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)

    if not results:
        rprint("[yellow]No results found.[/yellow]")
        raise typer.Exit()

    table = Table(title=f"Results for \"{query}\"")
    table.add_column("#", style="dim", width=4)
    table.add_column("Title", style="bold")
    table.add_column("Package")
    for i, app_item in enumerate(results, 1):
        table.add_row(str(i), app_item["title"], app_item["package"])
    console.print(table)


# ── list-splits ─────────────────────────────────────────────────────────────


@app.command("list-splits")
def list_splits_cmd(
    package: str = typer.Argument(..., help="Package name."),
    arch: str = typer.Option("arm64", help="Architecture for token."),
    dispenser: Optional[str] = typer.Option(None, "--dispenser", "-d", help="Custom dispenser URL."),
) -> None:
    """List available split APKs for an app."""
    auth_data = _require_auth(arch, dispenser)

    with console.status(f"Fetching splits for [bold]{package}[/bold]..."):
        try:
            try:
                splits = api_list_splits(package, auth_data)
            except AuthExpiredError:
                auth_data = _require_auth(arch, dispenser, force=True)
                splits = api_list_splits(package, auth_data)
        except PlayAPIError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)

    if not splits:
        rprint(f"[yellow]{package} has no split APKs.[/yellow]")
        raise typer.Exit()

    table = Table(title=f"Splits for {package}")
    table.add_column("#", style="dim", width=4)
    table.add_column("Split name")
    for i, name in enumerate(splits, 1):
        table.add_row(str(i), name)
    console.print(table)
    rprint(f"\n[dim]Total: {len(splits)} splits[/dim]")

@app.command("check-arch")
def check_arch_cmd(
    package: str = typer.Argument(..., help="Package name."),
    arch: str = typer.Option(
        ",".join(VALID_ARCHS), "--arch", "-a",
        help="Architecture(s) to check, comma-separated (default: all).",
    ),
    dispenser: Optional[str] = typer.Option(None, "--dispenser", "-d", help="Custom dispenser URL."),
    email: Optional[str] = typer.Option(None, "--email", "-e", help="Pick a specific account by address when you linked several."),
) -> None:
    """Check which architectures Google Play serves an app for."""
    archs = _parse_arch_list(arch)
    probes = _probe_details(package, archs, dispenser, email, include_old=False)
    by_arch = {p.arch: p for p in probes}

    # A successful details response for one architecture also proves the
    # ABIs in its split list (e.g. an arm64 token's details list the x86_64
    # split too), even if that architecture's own probe could not mint a
    # token. TV/Wear have no splits to derive from: probe-only.
    split_archs: set[str] = set()
    split_source: dict[str, _Probe] = {}
    for probe in probes:
        if probe.details:
            for derived in archs_from_splits(probe.details.splits):
                split_archs.add(derived)
                split_source.setdefault(derived, probe)

    table = Table(title=f"Architectures for {package}")
    table.add_column("Arch", style="bold")
    table.add_column("Available")
    table.add_column("Version")
    table.add_column("Served by / error")
    for arch_item in archs:
        probe = by_arch[arch_item]
        if probe.details:
            version = _version_label(probe.details)
            table.add_row(
                arch_item, "[green]yes[/green]", version, probe.profile_name,
            )
        elif arch_item in split_archs:
            source = split_source[arch_item]
            assert source.details is not None
            table.add_row(
                arch_item, "[green]yes[/green]",
                _version_label(source.details),
                f"split of version served to {source.label}",
            )
        else:
            table.add_row(
                arch_item, "[red]no[/red]", "—",
                probe.error or probe.profile_name,
            )
    console.print(table)
    rprint(
        "[dim]Each architecture is probed with a current device token for "
        "it; split-derived rows come from a version another probe was "
        "served.[/dim]"
    )


@app.command("list-versions")
def list_versions_cmd(
    package: str = typer.Argument(..., help="Package name."),
    dispenser: Optional[str] = typer.Option(None, "--dispenser", "-d", help="Custom dispenser URL."),
    email: Optional[str] = typer.Option(None, "--email", "-e", help="Pick a specific account by address when you linked several."),
) -> None:
    """List the version codes Google Play serves for an app.

    Play exposes no version history: this probes details with a current
    and an old-Android device token per architecture (arm64, armv7, x86,
    x86_64, tv, wear) and lists the distinct version codes actually
    served. Older codes Play still hosts can be downloaded with
    `download -v` when you already know the code.
    """
    probes = _probe_details(
        package, list(VALID_ARCHS), dispenser, email, include_old=True
    )

    versions: dict[int, dict] = {}
    for probe in probes:
        if not probe.details or not probe.details.version_code:
            continue
        entry = versions.setdefault(
            probe.details.version_code,
            {
                "version_string": "",
                "served_to": [],
                "splits": [],
            },
        )
        if probe.details.version_string and not entry["version_string"]:
            entry["version_string"] = probe.details.version_string
        if probe.label not in entry["served_to"]:
            entry["served_to"].append(probe.label)
        if probe.details.splits and not entry["splits"]:
            entry["splits"] = probe.details.splits

    if not versions:
        err.print(
            f"[red]No version of {package} was served to any probed "
            "device profile.[/red]"
        )
        for probe in probes:
            if probe.error:
                rprint(f"[dim]{probe.label}: {probe.error}[/dim]")
        raise typer.Exit(code=1)

    table = Table(title=f"Versions served for {package}")
    table.add_column("Version code", style="bold")
    table.add_column("Version")
    table.add_column("Served to")
    table.add_column("Splits")
    for vc in sorted(versions, reverse=True):
        entry = versions[vc]
        table.add_row(
            str(vc),
            entry["version_string"] or "—",
            ", ".join(entry["served_to"]),
            f"{len(entry['splits'])}" if entry["splits"] else "—",
        )
    console.print(table)
    rprint(
        "[dim]Play has no version catalogue; these are the codes served to "
        "the probed profiles (current + old-Android per architecture).[/dim]"
    )


# ── download ────────────────────────────────────────────────────────────────


@app.command()
def download(
    package: str = typer.Argument(..., help="Package name (e.g. com.whatsapp)."),
    output: Path = typer.Option(".", "--output", "-o", help="Output directory."),
    arch: str = typer.Option(
        "arm64", "--arch", "-a",
        help="Device type: arm64, armv7, x86, x86_64, tv (Android TV) or "
             "wear (Wear OS). Comma-separate to download several at once "
             "(e.g. arm64,armv7).",
    ),
    version: Optional[int] = typer.Option(None, "--version", "-v", help="Specific version code."),
    locale: Optional[str] = typer.Option(
        None, "--locale", "-l",
        help="Extra language splits to download, comma-separated "
             "(e.g. de,fr,zh-CN). English is always included.",
    ),
    dispenser: Optional[str] = typer.Option(None, "--dispenser", "-d", help="Custom dispenser URL."),
    email: Optional[str] = typer.Option(None, "--email", "-e", help="Pick a specific account by address when you linked several."),
    no_splits: bool = typer.Option(False, "--no-splits", help="Skip downloading split APKs."),
    no_extras: bool = typer.Option(False, "--no-extras", help="Skip downloading additional files (OBB, asset packs)."),
    dm: bool = typer.Option(False, "--dm", help="Also download the DEX metadata (.dm) file Play installs with the base APK to speed up first launch."),
    bundle: Optional[str] = typer.Option(
        None, "--bundle", "-b",
        help="Also pack the downloaded APKs into bundle file(s) in the output "
             "directory: apks, xapk, apkm (comma-separate for several). "
             "The loose APKs are kept.",
    ),
) -> None:
    """Download an APK (with splits + additional files) from Google Play."""
    archs = [a.strip() for a in arch.split(",") if a.strip()]
    bad = [a for a in archs if a not in VALID_ARCHS]
    if bad:
        err.print(
            f"[red]Unknown architecture: {', '.join(bad)}. "
            f"Choose from {', '.join(VALID_ARCHS)}.[/red]"
        )
        raise typer.Exit(code=1)

    bundle_formats = _parse_bundle_formats(bundle) if bundle else []

    locales: Optional[list[str]] = None
    if locale:
        locales = ["en-US"] + [x.strip() for x in locale.split(",") if x.strip()]

    output.mkdir(parents=True, exist_ok=True)

    specs: dict[str, DownloadSpec] = {}       # dest filename -> spec
    expected: dict[str, int] = {}             # dest filename -> expected bytes
    shown_panel = False
    split_vcs: list[int] = []   # version codes that came with split APKs
    dm_names: dict[int, str] = {}  # version code -> .dm filename
    details_by_vc: dict[int, tuple[str, str]] = {}  # vc -> (title, version_name)

    for arch_item in archs:
        auth_data = _require_auth(arch_item, dispenser, email=email)
        try:
            details, vc, delivery = _acquire(
                package, version, arch_item, auth_data, dispenser, email,
                locales=locales,
            )
        except PlayAPIError as exc:
            if len(archs) > 1:
                # Keep going: the other architectures may still be available.
                err.print(f"[yellow]{arch_item}: {exc}[/yellow]")
                continue
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)

        if not shown_panel:
            if vc == details.version_code and details.version_string:
                ver_line = f"{details.version_string}  (vc {vc})"
            else:
                ver_line = f"vc {vc}"  # pinned to an older version
            rprint(Panel.fit(
                f"[bold]{details.title}[/bold]\n{ver_line}",
                title=package,
            ))
            shown_panel = True
        elif len(archs) > 1:
            rprint(f"[dim]{arch_item}: vc {vc}[/dim]")

        details_by_vc[vc] = (details.title, details.version_string)

        # ── base APK (prefer the gzipped transfer when Play offers it) ──
        base_name = f"{package}-{vc}.apk"
        if base_name not in specs:
            use_gzip = bool(delivery.gzipped_url and delivery.gzipped_size)
            specs[base_name] = DownloadSpec(
                url=delivery.gzipped_url if use_gzip else delivery.download_url,
                dest=output / base_name,
                cookies=delivery.cookies,
                label=base_name,
                gzipped=use_gzip,
                sha256=delivery.sha256,
                sha1=delivery.sha1,
            )
            expected[base_name] = (
                delivery.gzipped_size if use_gzip else delivery.download_size
            )

        if delivery.splits and not no_splits:
            if vc not in split_vcs:
                split_vcs.append(vc)
            for split in delivery.splits:
                name = f"{package}-{vc}-{split.name}.apk"
                if name in specs:
                    continue
                use_gzip = bool(split.gzipped_url and split.gzipped_size)
                specs[name] = DownloadSpec(
                    url=split.gzipped_url if use_gzip else split.url,
                    dest=output / name,
                    label=name,
                    gzipped=use_gzip,
                    sha256=split.sha256,
                )
                expected[name] = split.gzipped_size if use_gzip else split.size

        if dm and delivery.dex_metadata:
            name = f"{package}-{vc}.dm"
            if name not in specs:
                dmeta = delivery.dex_metadata
                specs[name] = DownloadSpec(
                    url=dmeta.url, dest=output / name, label=name,
                    sha256=dmeta.sha256,
                )
                expected[name] = dmeta.size
                dm_names[vc] = name

        if not no_extras and delivery.additional_files:
            for af in delivery.additional_files:
                if af.is_asset_pack:
                    name = f"{package}-{vc}-{af.type_label}{af.extension}"
                else:
                    name = f"{af.type_label}.{af.version_code}.{package}{af.extension}"
                if name in specs:
                    continue
                specs[name] = DownloadSpec(
                    url=af.url, dest=output / name, cookies=af.cookies,
                    label=name, gzipped=af.gzipped,
                )
                expected[name] = af.size

    # ── download ─────────────────────────────────────────────────────────
    all_specs = list(specs.values())
    if not all_specs:
        err.print("[red]Nothing to download: no architecture yielded files.[/red]")
        raise typer.Exit(code=1)
    total_files = len(all_specs)
    file_label = f"{total_files} file{'s' if total_files > 1 else ''}"
    rprint(
        f"\n[bold]Downloading {file_label}[/bold]  "
        f"[dim]({_fmt(sum(expected.values()))}, already-verified files are skipped)[/dim]"
    )
    try:
        download_batch(all_specs)
    except DownloadError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    # ── summary ──────────────────────────────────────────────────────────
    rprint()
    files_table = Table(title="Downloaded files", show_header=True)
    files_table.add_column("File", style="bold")
    files_table.add_column("Size", justify="right")
    for spec in all_specs:
        if spec.dest.exists():
            files_table.add_row(spec.dest.name, _fmt(spec.dest.stat().st_size))
    console.print(files_table)

    if bundle_formats:
        bundle_files = [
            s.dest for s in all_specs if s.dest.suffix.lower() != ".dm"
        ]
        try:
            groups, excluded = classify_files(bundle_files, package_hint=package)
            created: list[Path] = []
            for group in groups:
                g_title, g_version = details_by_vc.get(
                    group.version_code or 0, ("", "")
                )
                g_meta = BundleMeta(title=g_title, version_name=g_version)
                for fmt in bundle_formats:
                    dest = output / bundle_filename(
                        group.package, group.version_code, fmt
                    )
                    created.append(write_bundle(group, fmt, dest, g_meta))
        except BundleError as exc:
            err.print(f"[red]Bundling failed: {exc}[/red]")
            err.print("[dim]The downloaded APKs are intact in the output directory.[/dim]")
            raise typer.Exit(code=1)
        rprint()
        for created_path in created:
            size = _fmt(created_path.stat().st_size)
            rprint(f"[green]Bundle:[/green] [bold]{created_path.name}[/bold] [dim]({size})[/dim]")
        for excluded_path in excluded:
            rprint(f"[dim]Not in bundle (kept loose for adb): {excluded_path.name}[/dim]")

    if split_vcs:
        # Name the exact files: a bare *.apk would also sweep up any other
        # APKs (or other versions of this app) sitting in the directory,
        # and adb then fails with errors like "Split X defined multiple
        # times" or a base APK conflict.
        rprint("\n[dim]Tip: install split APKs to a device with[/dim]")
        for vc in split_vcs:
            cmd = f"adb install-multiple {package}-{vc}*.apk"
            if vc in dm_names:
                cmd += f" {dm_names[vc]}"
            rprint(f"[dim]  [bold]{cmd}[/bold][/dim]")

    rprint("\n[green bold]Download complete![/green bold]")


def _parse_bundle_formats(value: str) -> list[str]:
    """Parse a comma-separated bundle format list, exiting on bad input."""
    formats: list[str] = []
    for raw in value.split(","):
        fmt = raw.strip().lower().lstrip(".")
        if not fmt:
            continue
        if fmt not in BUNDLE_FORMATS:
            err.print(
                f"[red]Unknown bundle format: {raw.strip()}. "
                f"Choose from {', '.join(BUNDLE_FORMATS)}.[/red]"
            )
            raise typer.Exit(code=1)
        if fmt not in formats:
            formats.append(fmt)
    if not formats:
        err.print("[red]No bundle format given.[/red]")
        raise typer.Exit(code=1)
    return formats


# ── pack ────────────────────────────────────────────────────────────────────


@app.command()
def pack(
    paths: list[Path] = typer.Argument(
        ..., help="A gplaydl output directory, or APK/OBB files to bundle."
    ),
    bundle_format: str = typer.Option(
        "apks", "--format", "-f",
        help="Bundle format(s), comma-separated: apks, xapk, apkm.",
    ),
    output: Optional[Path] = typer.Option(
        None, "--output", "-o",
        help="Output directory, or the bundle file path when exactly one "
             "bundle is produced.",
    ),
    package: Optional[str] = typer.Option(
        None, "--package",
        help="Package name, if it cannot be inferred from the filenames.",
    ),
    version_name: Optional[str] = typer.Option(
        None, "--version-name",
        help="Version name for bundle metadata (e.g. 1.2.3).",
    ),
) -> None:
    """Pack already-downloaded APKs into .apks/.xapk/.apkm bundle(s)."""
    formats = _parse_bundle_formats(bundle_format)

    files: list[Path] = []
    single_dir: Optional[Path] = None
    for path in paths:
        if path.is_dir():
            if len(paths) == 1:
                single_dir = path
            files.extend(
                sorted(
                    entry for entry in path.iterdir()
                    if entry.is_file()
                    and entry.suffix.lower() in (".apk", ".obb", ".dm")
                )
            )
        elif path.is_file():
            files.append(path)
        else:
            err.print(f"[red]Path not found: {path}[/red]")
            raise typer.Exit(code=1)

    if not files:
        err.print("[red]No .apk/.obb files found to bundle.[/red]")
        raise typer.Exit(code=1)

    try:
        groups, excluded = classify_files(files, package_hint=package or "")
    except BundleError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    file_mode = (
        output is not None
        and output.suffix.lower() in (".apks", ".xapk", ".apkm")
    )
    meta = BundleMeta(version_name=version_name or "")
    created: list[Path] = []
    try:
        if file_mode:
            assert output is not None
            wanted = output.suffix.lower().lstrip(".")
            if len(groups) * len(formats) != 1:
                err.print(
                    "[red]--output as a file path works only when a single "
                    "bundle is produced; pass a directory instead.[/red]"
                )
                raise typer.Exit(code=1)
            if wanted not in formats:
                err.print(
                    f"[red]--output ends in .{wanted} but --format is "
                    f"{','.join(formats)}.[/red]"
                )
                raise typer.Exit(code=1)
            created.append(write_bundle(groups[0], wanted, output, meta))
        else:
            out_dir = output or single_dir or Path(".")
            for group in groups:
                for fmt in formats:
                    dest = out_dir / bundle_filename(
                        group.package, group.version_code, fmt
                    )
                    created.append(write_bundle(group, fmt, dest, meta))
    except BundleError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    for created_path in created:
        size = _fmt(created_path.stat().st_size)
        rprint(f"[green]Bundle:[/green] [bold]{created_path}[/bold] [dim]({size})[/dim]")
    for excluded_path in excluded:
        rprint(f"[dim]Not in bundle (kept loose for adb): {excluded_path.name}[/dim]")


# ── helpers ─────────────────────────────────────────────────────────────────


def _parse_arch_list(value: str) -> list[str]:
    """Parse a comma-separated --arch list for check-arch (accepts 'all')."""
    archs: list[str] = []
    for raw in value.split(","):
        item = raw.strip().lower()
        if not item:
            continue
        wanted = list(VALID_ARCHS) if item == "all" else [item]
        for arch_item in wanted:
            if arch_item not in VALID_ARCHS:
                err.print(
                    f"[red]Unknown architecture: {arch_item}. "
                    f"Choose from {', '.join(VALID_ARCHS)}.[/red]"
                )
                raise typer.Exit(code=1)
            if arch_item not in archs:
                archs.append(arch_item)
    if not archs:
        err.print("[red]No architecture given.[/red]")
        raise typer.Exit(code=1)
    return archs


def _version_label(details: AppDetails) -> str:
    if details.version_string and details.version_code:
        return f"{details.version_string} ({details.version_code})"
    return details.version_string or (str(details.version_code) if details.version_code else "—")


@dataclass
class _Probe:
    """One details probe against one device profile kind."""

    label: str  # e.g. "arm64" or "arm64 (old)"
    arch: str
    profile_name: str
    details: Optional[AppDetails] = None
    error: str = ""


def _run_probe(
    package: str,
    label: str,
    arch: str,
    profile_name: str,
    make_auth: Callable[[bool], Optional[dict]],
) -> _Probe:
    """Run one details probe; never raises (failures land in .error)."""
    auth = make_auth(False)
    if not auth:
        return _Probe(
            label, arch, profile_name, None,
            "no token available for this device profile",
        )
    try:
        with console.status(f"Probing [bold]{label}[/bold]..."):
            details = get_details(package, auth)
    except AuthExpiredError:
        auth = make_auth(True)
        if not auth:
            return _Probe(
                label, arch, profile_name, None,
                "auth token expired and refresh failed",
            )
        try:
            with console.status(f"Probing [bold]{label}[/bold]..."):
                details = get_details(package, auth)
        except PlayAPIError as exc:
            return _Probe(label, arch, profile_name, None, str(exc))
    except PlayAPIError as exc:
        return _Probe(label, arch, profile_name, None, str(exc))
    if not details.version_code:
        # Stub doc: Play knows the app but serves no version to this
        # profile (versionCode 0, no files) -- not an available arch.
        return _Probe(
            label, arch, profile_name, None,
            "no version served to this profile",
        )
    return _Probe(label, arch, profile_name, details)


def _probe_details(
    package: str,
    archs: list[str],
    dispenser: Optional[str],
    email: Optional[str],
    *,
    include_old: bool,
) -> list[_Probe]:
    """Probe app details with a current token per architecture.

    With *include_old*, also probe the most compatible (lowest-SDK)
    profile per architecture, which Play may serve an older version to.
    A failing probe is recorded, not raised: other kinds may still serve
    the app.
    """
    ensure_linked(console, dispenser)
    probes: list[_Probe] = []
    for arch_item in archs:
        def priority_auth(
            force: bool = False, _arch: str = arch_item
        ) -> Optional[dict]:
            try:
                return ensure_auth(
                    arch=_arch, dispenser_url=dispenser,
                    force_refresh=force, email=email,
                )
            except DispenserError:
                return None

        probes.append(
            _run_probe(
                package, arch_item, arch_item,
                f"current {arch_item} profile", priority_auth,
            )
        )

        if not include_old:
            continue
        compat = get_compat_profiles(arch_item)
        priority = get_priority_profiles(arch_item)
        if not compat or (priority and compat[0][0] == priority[0][0]):
            continue
        key, profile = compat[0]

        def compat_auth(
            force: bool = False, _profile: dict = profile
        ) -> Optional[dict]:
            # Tokens for a specific profile are minted fresh each call;
            # *force* (auth-expired retry) just mints another one.
            try:
                return fetch_token_for_profile(
                    _profile, dispenser_url=dispenser, email=email
                )
            except DispenserError:
                return None

        probes.append(
            _run_probe(
                package, f"{arch_item} (old)", arch_item,
                profile.get("UserReadableName", key), compat_auth,
            )
        )
    return probes

def _acquire(
    package: str,
    version: Optional[int],
    arch: str,
    auth_data: dict,
    dispenser: Optional[str],
    email: Optional[str],
    locales: Optional[list[str]] = None,
):
    """Details + purchase + delivery, with token refresh and profile fallback.

    Returns (details, version_code, delivery). When Google refuses to serve
    the version to the current device profile (common for old versions),
    retries with profiles ordered for compatibility: low SDK, many ABIs.
    """
    def flow(auth: dict):
        with console.status(f"Fetching details for [bold]{package}[/bold] ({arch})..."):
            details = get_details(package, auth)
        vc = version or details.version_code
        if not vc:
            raise AppNotAvailableError(
                f"{package} has no version available for the {arch} "
                "device profile."
            )
        with console.status("Acquiring app and fetching download URLs..."):
            delivery_token = purchase(package, vc, auth)
            delivery = get_delivery(package, vc, auth, delivery_token, locales)
        return details, vc, delivery

    def retry_with(profiles):
        """Re-run the flow with freshly minted tokens for other profiles."""
        for key, profile in profiles:
            device = profile.get("UserReadableName", key)
            try:
                with console.status(f"Trying device profile [bold]{device}[/bold]..."):
                    retry_auth = fetch_token_for_profile(
                        profile, dispenser_url=dispenser, email=email,
                    )
                if not retry_auth:
                    continue
                result = flow(retry_auth)
                rprint(f"[dim]Served with device profile: {device}[/dim]")
                return result
            except (PlayAPIError, DispenserError):
                continue
        return None

    try:
        try:
            return flow(auth_data)
        except AuthExpiredError:
            auth_data = _require_auth(arch, dispenser, force=True, email=email)
            return flow(auth_data)
    except AppNotAvailableError as exc:
        # Invisible to this device: maybe a form-factor exclusive (Android
        # TV, Wear OS) or limited to another ABI family. Try one device of
        # each kind.
        rprint(
            "[yellow]Not visible to the current device profile; trying "
            "other device types (TV, Wear OS, other ABIs)...[/yellow]"
        )
        result = retry_with(get_discovery_profiles(arch))
        if result:
            return result
        raise AppNotAvailableError(
            f"{package} was not served to any device profile. It may not "
            "exist, or it may be paid or unavailable in the account's region."
        ) from exc
    except AppNotSupportedError as exc:
        rprint(
            "[yellow]This version is not served to the default device "
            "profile; retrying with compatible profiles...[/yellow]"
        )
        result = retry_with(get_compat_profiles(arch)[:MAX_COMPAT_RETRIES])
        if result:
            return result
        raise exc


def _require_auth(
    arch: str,
    dispenser: Optional[str],
    *,
    force: bool = False,
    email: Optional[str] = None,
) -> dict:
    """Return auth dict or exit with a helpful error."""
    ensure_linked(console, dispenser)
    try:
        data = ensure_auth(
            arch=arch, dispenser_url=dispenser, force_refresh=force, email=email,
        )
    except DispenserError as exc:
        _print_dispenser_error(exc, dispenser)
        raise typer.Exit(code=1)
    if not data:
        err.print(
            "[red]Could not obtain an auth token. "
            "Try running [bold]gplaydl auth[/bold] first.[/red]"
        )
        raise typer.Exit(code=1)
    return data


def _print_dispenser_error(exc: DispenserError, dispenser: Optional[str]) -> None:
    """Show the dispenser's refusal, plus the way out when we know it."""
    err.print(f"[red]{exc.message}[/red]")
    if exc.status == 401 and dispenser:
        err.print(
            f"[dim]No key is stored for this dispenser. Link it with "
            f"[bold]gplaydl link -d {dispenser_base(dispenser)}[/bold][/dim]"
        )


def _fmt(size_bytes: int | float) -> str:
    """Format bytes as a human-readable string (decimal units, like the
    progress bars, so the summary matches what was shown while downloading)."""
    if not size_bytes:
        return "Unknown"
    for unit in ("B", "KB", "MB", "GB"):
        if size_bytes < 1000:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1000
    return f"{size_bytes:.1f} TB"
