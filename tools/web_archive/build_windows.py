"""Build a complete, self-contained Windows desktop bundle with PyInstaller."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
HIDDEN_IMPORTS = (
    "memory.auto_profile",
    "memory.backfill",
    "memory.client_config",
    "memory.coding",
    "memory.coding_hooks",
    "memory.coding_import",
    "memory.discovery",
    "memory.exchange",
    "memory.export",
    "memory.history",
    "memory.history_dialog",
    "memory.mcp",
    "memory.originals",
    "memory.sync",
    "memory.web_import",
    "memory.web_sync",
    "tools.web_archive.manager",
    "tools.web_archive.ui_style",
)


def build(distpath: Path, *, models: Path | None = None, onnx_runtime: bool = False, workroot: Path | None = None):
    workroot = (workroot or (ROOT / "build" / "windows-pkg")).resolve()
    specpath = workroot / "spec"
    workpath = workroot / "work"
    distpath = distpath.resolve()
    existing_bundle = distpath / "Memory"
    if existing_bundle.exists() or existing_bundle.is_symlink():
        raise FileExistsError(f"Choose a new --dist directory. Refusing to replace {existing_bundle}")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--console",
        "--name", "Memory",
        "--paths", str(ROOT),
        "--specpath", str(specpath),
        "--workpath", str(workpath),
        "--distpath", str(distpath),
        "--icon", str(ROOT / "tools/web_archive/memory.ico"),
        "--manifest", str(ROOT / "tools/web_archive/memory.manifest"),
        "--add-data", f"{ROOT / 'tools/web_archive/extension'};tools/web_archive/extension",
        "--add-data", f"{ROOT / 'tools/web_archive/memory.ico'};tools/web_archive",
        "--add-data", f"{ROOT / 'memory/opencode.js'};memory",
    ]
    for mod in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", mod])
    if models is not None or onnx_runtime:
        if models is not None:
            models = models.resolve(strict=True)
            for req in ("embedding/encoder.onnx", "embedding/tokenizer.json",
                        "relevance/reranker.onnx", "relevance/tokenizer.json"):
                asset = models / req
                if not asset.is_file():
                    raise ValueError(f"Missing model file: {models / req}")
                cmd.extend(["--add-data", f"{asset};models/{asset.parent.name}"])
        # This desktop path only uses ONNX. Do not ship the developer's
        # training stack or unrelated files beside the selected model pair.
        for mod in ("sentence_transformers", "transformers", "torch"):
            cmd.extend(["--exclude-module", mod])
        cmd.extend(["--collect-binaries", "onnxruntime",
                    "--hidden-import", "memory.semantic"])
    else:
        cmd.extend(["--exclude-module", "memory.semantic"])
    cmd.append(str(ROOT / "tools/web_archive/setup_windows.py"))
    subprocess.run(cmd, cwd=ROOT, check=True)
    bundle = distpath / "Memory"
    for extra in ("INSTALL-WINDOWS.md", "INSTALL-WINDOWS.zh-CN.md", "Uninstall-Memory.cmd", "LICENSE", "PRIVACY.md"):
        shutil.copy2(ROOT / extra, bundle / extra)
    build_gui_launcher(bundle / "MemoryGUI.exe")
    return bundle


def build_gui_launcher(output_exe: Path):
    """Build a tiny /target:winexe launcher so Desktop/Start Menu shortcuts never flash a console window."""
    csc = _find_csc()
    output_exe = Path(output_exe).resolve()
    output_exe.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(csc),
        "/nologo",
        "/target:winexe",
        "/platform:x64",
        "/optimize+",
        f"/win32icon:{ROOT / 'tools/web_archive/memory.ico'}",
        f"/win32manifest:{ROOT / 'tools/web_archive/memory.manifest'}",
        "/reference:System.Windows.Forms.dll",
        f"/out:{output_exe}",
        str(ROOT / "tools/web_archive/gui_launcher.cs"),
    ]
    subprocess.run(cmd, cwd=ROOT, check=True)
    return output_exe


def _find_csc():
    for candidate in (
        Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"),
        Path(r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"),
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Could not find Windows .NET csc.exe to build single-file installer")


def build_installer(bundle: Path, output_exe: Path, *, workroot: Path | None = None):
    """Build a single-file Windows Setup .exe with native HiDPI progress bar and embedded ZIP payload."""
    import struct
    import zipfile

    bundle = Path(bundle).resolve(strict=True)
    if not (bundle / "Memory.exe").is_file():
        raise ValueError(f"Expected built bundle containing Memory.exe: {bundle}")
    workroot = (workroot or (ROOT / "build" / "windows-pkg")).resolve()
    workroot.mkdir(parents=True, exist_ok=True)
    output_exe = Path(output_exe).resolve()
    output_exe.parent.mkdir(parents=True, exist_ok=True)

    csc = _find_csc()
    stub_exe = workroot / "MemorySetupStub.exe"
    stub_src = ROOT / "tools/web_archive/installer_stub.cs"
    cmd = [
        str(csc),
        "/nologo",
        "/target:winexe",
        "/platform:x64",
        "/optimize+",
        f"/win32icon:{ROOT / 'tools/web_archive/memory.ico'}",
        f"/win32manifest:{ROOT / 'tools/web_archive/memory.manifest'}",
        "/reference:System.Windows.Forms.dll",
        "/reference:System.Drawing.dll",
        "/reference:System.IO.Compression.dll",
        "/reference:System.IO.Compression.FileSystem.dll",
        f"/out:{stub_exe}",
        str(stub_src),
    ]
    subprocess.run(cmd, cwd=ROOT, check=True)

    payload_zip = workroot / (output_exe.stem + ".payload.zip")
    try:
        with zipfile.ZipFile(payload_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for p in sorted(bundle.rglob("*")):
                if p.is_file():
                    zf.write(p, Path("Memory") / p.relative_to(bundle))
        with zipfile.ZipFile(payload_zip, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ValueError(f"Corrupt payload member: {bad}")
        stub_bytes = stub_exe.read_bytes()
        zip_start = len(stub_bytes)
        with output_exe.open("wb") as out:
            out.write(stub_bytes)
            with payload_zip.open("rb") as src:
                shutil.copyfileobj(src, out, length=1 << 20)
            out.write(struct.pack("<Q", zip_start))
            out.write(b"MEMSFX01")
    finally:
        payload_zip.unlink(missing_ok=True)
    with output_exe.open("rb") as built:
        digest = hashlib.file_digest(built, "sha256").hexdigest()
    output_exe.with_name(output_exe.name + ".sha256").write_text(
        f"{digest}  {output_exe.name}\n", encoding="utf8"
    )
    return output_exe


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist" / "desktop")
    parser.add_argument("--models", type=Path, help="Optional trusted ONNX model folder (embedding/ + relevance/)")
    parser.add_argument("--onnx-runtime-only", action="store_true",
                        help="Include ONNX runtime without repeating the 550 MB model weights (for lightweight in-place ONNX updates)")
    parser.add_argument("--work", type=Path, help="Optional temporary PyInstaller spec/work root")
    parser.add_argument("--installer", type=Path, help="Optional single-file Windows Setup .exe output path")
    args = parser.parse_args()
    bundle = build(args.dist, models=args.models, onnx_runtime=args.onnx_runtime_only, workroot=args.work)
    if args.installer:
        exe = build_installer(bundle, args.installer, workroot=args.work)
        print(exe)
    else:
        print(bundle)


if __name__ == "__main__":
    main()
