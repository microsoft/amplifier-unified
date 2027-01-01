"""Host/worker security floors and opt-in offline real-resolver regression.

The integration test needs official wheels (old and fixed Pillow/filelock plus
the artifact group) in AMPLIFIER_SECURITY_WHEELS. It never accesses the network
or a serving runtime. The projection deliberately qualifies these dependencies,
not the unrelated Git provider/bundle graph or live adoption.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

from packaging.requirements import Requirement
from packaging.version import Version
import pytest

from amplifier_web import runtime_environment as environments


ROOT = Path(__file__).resolve().parents[1]
FLOORS = {"pillow": ("12.3.0", "13.0.0", "14"), "filelock": ("4.2.1", "4.3.3", "5")}
ARTIFACT_FLOORS = {"pypdf": ("6.21.4", "7.1.1", "7.2.0", "8")}


def requirements(values):
    return {item.name.lower(): item for item in map(Requirement, values)}


def test_host_worker_and_retained_locks_exclude_vulnerable_versions():
    host = tomllib.loads((ROOT / "pyproject.toml").read_text())
    worker = tomllib.loads(environments.manifest_path().read_text())
    host_requirements = requirements(host["project"]["dependencies"])
    host_artifacts = requirements(host["dependency-groups"]["artifacts"])
    worker_requirements = requirements(worker["project"]["dependencies"])
    # Host extras inherit the mandatory Pillow requirement. Direct requirements
    # in an extra or the artifact group further constrain the same installation.
    pillow = host_requirements["pillow"]
    assert pillow.marker is None
    extras = host["project"]["optional-dependencies"]
    for group in (*extras.values(), host["dependency-groups"]["artifacts"]):
        additional = requirements(group).get("pillow")
        effective = pillow.specifier & additional.specifier if additional else pillow.specifier
        assert effective == worker_requirements["pillow"].specifier
    for name, (old, fixed, next_major) in FLOORS.items():
        for selected in (host_requirements, worker_requirements):
            spec = selected[name].specifier
            assert old not in spec
            assert ("4.3.2" if name == "filelock" else "12.999") not in spec
            assert fixed in spec
            assert next_major not in spec
        for path in (ROOT / "uv.lock", ROOT / "scripts/work_profile/uv.lock"):
            locked = next(row for row in tomllib.loads(path.read_text())["package"] if row["name"] == name)
            assert Version(locked["version"]) >= Version(fixed)
            assert locked["version"] in host_requirements[name].specifier
    for name, (old, prior, fixed, next_major) in ARTIFACT_FLOORS.items():
        for selected in (host_artifacts, worker_requirements):
            spec = selected[name].specifier
            assert old not in spec
            assert prior not in spec
            assert fixed in spec
            assert next_major not in spec
        locked = next(row for row in tomllib.loads((ROOT / "uv.lock").read_text())["package"] if row["name"] == name)
        assert Version(locked["version"]) >= Version(fixed)
        assert locked["version"] in host_artifacts[name].specifier
        assert locked["version"] in worker_requirements[name].specifier


ARTIFACT_SMOKE = r'''
import io,json,sys,zipfile
from importlib.metadata import version
from pathlib import Path
from PIL import Image
from docx import Document
from pptx import Presentation
from pptx.util import Inches
from openpyxl import Workbook
from openpyxl.drawing.image import Image as SheetImage
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.utils import ImageReader
from pypdf import PdfReader
root = Path(sys.argv[1]); root.mkdir()
for format in ("PNG", "JPEG", "GIF", "TIFF"):
    encoded = io.BytesIO()
    Image.new("RGB", (40, 20), "navy").save(encoded, format=format)
    encoded.seek(0)
    with Image.open(encoded) as decoded:
        decoded.load()
        resized = decoded.convert("RGB").resize((20, 10), Image.Resampling.LANCZOS)
        resized.save(root / (format + ".png"))
image = root / "PNG.png"
with Image.open(image) as decoded:
    assert decoded.size == (20, 10)
document = Document(); document.add_picture(str(image)); document.save(root / "image.docx")
presentation = Presentation()
presentation.slides.add_slide(presentation.slide_layouts[6]).shapes.add_picture(str(image), Inches(1), Inches(1))
presentation.save(root / "image.pptx")
workbook = Workbook(); workbook.active.add_image(SheetImage(image), "A1"); workbook.save(root / "image.xlsx")
for name, prefix in (("image.docx", "word/media/"), ("image.pptx", "ppt/media/"), ("image.xlsx", "xl/media/")):
    with zipfile.ZipFile(root / name) as archive:
        embedded = [entry for entry in archive.namelist() if entry.startswith(prefix)]
        assert len(embedded) == 1
        assert archive.read(embedded[0]) == image.read_bytes()
canvas = Canvas(str(root / "image.pdf")); canvas.drawImage(ImageReader(str(image)), 10, 10); canvas.save()
reader = PdfReader(root / "image.pdf")
assert len(reader.pages) == 1 and len(reader.pages[0].images) == 1
print(json.dumps({name:version(name) for name in ("Pillow", "filelock", "python-docx", "python-pptx", "openpyxl", "reportlab", "pypdf")}))
'''


def test_packaged_generation_upgrade_and_rollback_preserve_baseline_receipts(tmp_path):
    """Live packaged generation promotion and rollback preserve baseline receipts and reject tampering."""
    from amplifier_web import application_generations as generations

    home = tmp_path / "home"
    bootstrap = tmp_path / "bootstrap"
    dist_info = bootstrap / "lib/python3.13/site-packages/amplifier_unified-0.1.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Name: amplifier-unified\nVersion: 0.1.0\n", encoding="utf-8")

    def seed_generation(revision, generation, version, digest):
        folder = generations.directory(home, revision, generation)
        (folder / "payload/runtime").mkdir(parents=True)
        (folder / "payload/runtime/manifest.json").write_text(
            json.dumps({"version": version, "revision": revision, "digest": digest}), encoding="utf-8",
        )
        validated = {
            "revision": revision,
            "generation": generation,
            "version": version,
            "componentDigest": digest,
            "consumerBundle": {
                "version": version,
                "revision": revision,
                "target": "linux-x86_64",
                "manifestSha256": digest,
            },
        }
        (folder / "validated.json").write_text(json.dumps(validated), encoding="utf-8")
        return folder, validated

    def snapshot_tree(root):
        return {
            str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()
        }

    old_folder, old_validated = seed_generation("a" * 40, "1" * 32, "0.1.0", "c" * 64)
    new_folder, new_validated = seed_generation("b" * 40, "2" * 32, "0.2.0", "d" * 64)
    baseline_before = snapshot_tree(old_folder)

    previous = generations.promote(home, old_validated, bootstrap)
    assert generations.active(home) == previous
    assert previous["folder"] == old_folder and previous["prefix"] == old_folder / "payload/python"

    promoted = generations.promote(home, new_validated, bootstrap, retain_previous=True)
    assert generations.active(home) == promoted
    assert promoted["folder"] == new_folder and promoted["version"] == "0.2.0"
    assert promoted["previous"]["generation"] == old_validated["generation"]
    assert snapshot_tree(old_folder) == baseline_before
    upgraded_before = snapshot_tree(new_folder)

    expected_bootstrap = generations.bootstrap_identity(bootstrap)
    with pytest.raises(ValueError, match="previous application generation"):
        generations.restore(home, promoted, {**previous, "version": "9.9.9"},
                            bootstrap, expected_bootstrap=expected_bootstrap)
    with pytest.raises(ValueError, match="changed during recovery"):
        generations.restore(home, promoted, previous, bootstrap,
                            expected_bootstrap={**expected_bootstrap, "digest": "0" * 64})
    assert generations.active(home) == promoted

    generations.restore(home, promoted, previous, bootstrap, expected_bootstrap=expected_bootstrap)
    assert generations.active(home) == previous
    assert snapshot_tree(old_folder) == baseline_before
    assert snapshot_tree(new_folder) == upgraded_before


async def test_real_worker_fresh_resolution_excludes_vulnerable_versions(tmp_path, monkeypatch):
    """Opt-in offline wheel resolution proves fresh worker graphs resolve above security floors."""
    wheelhouse = os.environ.get("AMPLIFIER_SECURITY_WHEELS")
    uv = shutil.which("uv")
    if not wheelhouse:
        pytest.skip("Opt-in resolver check requires AMPLIFIER_SECURITY_WHEELS")
    assert uv, "An opted-in resolver check must have an executable uv"
    # Keep real production authoring/version declarations, replacing only the
    # unrelated Git module graph with an offline dependency-focused projection.
    data = tomllib.loads(environments.manifest_path().read_text())
    selected = {"filelock", "pillow", "python-docx", "python-pptx", "openpyxl", "reportlab", "pypdf"}
    specs = [value for value in data["project"]["dependencies"] if Requirement(value).name.lower() in selected]

    def manifest(values):
        return ('[project]\nname="security-worker-projection"\nversion="0.1.0"\n'
                'requires-python=">=3.13"\ndependencies=' + json.dumps(values) + '\n'
                '[tool.uv]\nno-index=true\nfind-links=[' + json.dumps(str(Path(wheelhouse).resolve())) + ']\n').encode()

    fixed = manifest(specs)
    old = manifest([str(Requirement(value).name) + "==" + FLOORS[Requirement(value).name.lower()][0]
                    if Requirement(value).name.lower() in FLOORS else value for value in specs])
    monkeypatch.setenv("UV_NO_INDEX", "true")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    monkeypatch.setattr(environments, "declared_manifest", lambda: fixed)
    monkeypatch.setattr("amplifier_web.app_updates.installed_extras", lambda: [])
    home = tmp_path / "home"

    async def sync(project, *, locked=False):
        from amplifier_web.updates import process
        await process(uv, "sync", *(["--locked"] if locked else []),
                      "--project", str(project), "--python", sys.executable, timeout=120)
        python = project / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
        output = subprocess.check_output([str(python), "-I", "-c",
            'import json; from importlib.metadata import version; print(json.dumps({n:version(n) for n in ("Pillow","filelock")}))'],
            text=True, timeout=10)
        return python, json.loads(output)

    fresh = environments.prepare_project(tmp_path / "fresh", content=fixed)
    fresh_python, fresh_versions = await sync(fresh)
    current = environments.prepare_project(home, content=old)
    _, old_versions = await sync(current)
    assert old_versions == {"Pillow": "12.3.0", "filelock": "4.2.1"}
    assert fresh_versions == {"Pillow": "13.0.0", "filelock": "4.3.3"}
    # This oracle must reject the old interpreter even though its image APIs work.
    assert all(Version(old_versions[name]) < Version(fixed_version)
               for name, fixed_version in (("Pillow", "13.0.0"), ("filelock", "4.3.3")))
    (tmp_path / "fresh-artifacts").mkdir(exist_ok=True)
    artifact_result = subprocess.run(
        [str(fresh_python), "-I", "-c", ARTIFACT_SMOKE, str(tmp_path / "fresh-artifacts" / "artifacts")],
        capture_output=True, text=True, timeout=30)
    assert artifact_result.returncode == 0, artifact_result.stderr
    subprocess.run([str(fresh_python), "-I", str(ROOT / "tests/test_filelock_compatibility.py")],
                   check=True, timeout=30)
    if output := os.environ.get("AMPLIFIER_TEST_ARTIFACTS"):
        Path(output, "security-runtime.json").write_text(json.dumps({
            "scope": "Offline fresh-resolution worker wheel projection, not upgrade/rollback or live adoption",
            "old": old_versions, "fresh": fresh_versions,
            "artifactSmoke": ["PNG", "JPEG", "GIF", "TIFF", "docx", "pptx", "xlsx", "pdf"],
            "filelockSmoke": "fresh interpreter; sync contention/nesting and async timeout/cancellation/exception",
        }, indent=2) + "\n")
