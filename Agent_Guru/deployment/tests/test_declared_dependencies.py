"""What pyproject.toml declares, checked against the failures it prevents.

An import test cannot catch these. python-dotenv was importable on every
clean install only because chromadb pulls it in, and PyAV 19 installed fine
and only failed when a file was transcribed. The declarations themselves are
what has to hold, so these tests read pyproject.toml and evaluate its
requirements the way pip does.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

PYPROJECT = Path(__file__).resolve().parents[3] / "pyproject.toml"


@pytest.fixture(scope="module")
def project() -> dict:
    with PYPROJECT.open("rb") as f:
        return tomllib.load(f)["project"]


@pytest.fixture(scope="module")
def requirements(project: dict) -> dict[str, Requirement]:
    reqs = (Requirement(line) for line in project["dependencies"])
    return {r.name.lower(): r for r in reqs}


def test_windows_voice_extras_are_explicit_and_optional(project, requirements):
    extra = [Requirement(line) for line in project["optional-dependencies"]["windows-voice"]]
    for package, version in (("openwakeword", "0.6.0"), ("noisereduce", "3.0.3")):
        dependency = next(item for item in extra if item.name == package)
        assert package not in requirements
        assert version in dependency.specifier
        assert dependency.marker.evaluate({"sys_platform": "win32"})
        assert not dependency.marker.evaluate({"sys_platform": "linux"})


def test_python_dotenv_is_declared(requirements: dict[str, Requirement]) -> None:
    """main.py drops every .env setting without a word when it is missing."""
    assert "python-dotenv" in requirements


@pytest.mark.parametrize("version", ["3.11.0", "3.12.9", "3.13.15"])
def test_supported_pythons_are_accepted(project: dict, version: str) -> None:
    assert version in SpecifierSet(project["requires-python"])


def test_python_314_is_refused_up_front(project: dict) -> None:
    """kokoro-onnx has no 3.14 release; pip must say so, not fail on kokoro-onnx."""
    assert "3.14.0" not in SpecifierSet(project["requires-python"])


@pytest.mark.parametrize(
    "manifest",
    ["pyproject.toml", "requirements.txt", "requirements-cpu.txt", "Agent_Guru/speech/requirements.txt"],
)
def test_pyav_fixes_audio_decoding_and_keeps_metadata_errors(
    requirements: dict[str, Requirement],
    manifest: str,
) -> None:
    """18.1.0 was withdrawn. PyAV 19 removed metadata_errors, still used by faster-whisper."""
    if manifest != "pyproject.toml":
        lines = (PYPROJECT.parent / manifest).read_text(encoding="utf-8-sig").splitlines()
        entries = (line.partition("#")[0].strip() for line in lines)
        reqs = (Requirement(line) for line in entries if line.startswith(("av", "faster-whisper")))
        requirements = {req.name.lower(): req for req in reqs}
    assert "faster-whisper" in requirements
    av = requirements.get("av")
    assert av is not None, "av must be declared with an upper bound"
    assert "18.1.0" not in av.specifier
    assert "18.1.1" in av.specifier
    assert "19.0.0" not in av.specifier
    assert "19.1.0" not in av.specifier


def test_locked_pyav_matches_the_supported_range(requirements: dict[str, Requirement]) -> None:
    lines = (PYPROJECT.parent / "requirements-lock.txt").read_text(encoding="utf-8-sig").splitlines()
    (pin,) = (line.removeprefix("av==") for line in lines if line.startswith("av=="))
    assert pin in SpecifierSet(">=18.1.1,<19")
    assert pin in requirements["av"].specifier


@pytest.mark.parametrize(
    ("package", "affected", "fixed", "manifests"),
    [
        ("pypdf", "6.21.4", "7.2.0", ["requirements.txt"]),
        ("transformers", "5.16.1", "5.25.0", [
            "requirements.txt", "requirements-cpu.txt", "requirements-docker.txt",
            "requirements-reasoning.txt", "Agent_Guru/speech/requirements.txt",
        ]),
    ],
)
def test_security_floors_cover_every_install_path(project, package, affected, fixed, manifests):
    def declarations(lines):
        return [Requirement(line.partition("#")[0]) for line in lines if line.startswith(package)]

    root = PYPROJECT.parent
    pins = declarations((root / "requirements-lock.txt").read_text(encoding="utf-8-sig").splitlines())
    (pin,) = pins
    (version,) = pin.specifier
    assert version.operator == "=="
    assert version.version in SpecifierSet(f">={fixed}")
    entries = []
    for manifest in manifests:
        (entry,) = declarations((root / manifest).read_text(encoding="utf-8-sig").splitlines())
        entries.append(entry)
    if package == "transformers":
        (base,) = declarations(project["dependencies"])
        entries.append(base)
        for extra in project["optional-dependencies"].values():
            entries.extend(declarations(extra))
    for entry in entries:
        assert affected not in entry.specifier
        assert version.version in entry.specifier


def test_cuda_libraries_are_optional(project: dict, requirements: dict[str, Requirement]) -> None:
    """About 2 GB that only NVIDIA machines can use must stay out of every install."""
    assert not [name for name in requirements if name.startswith("nvidia-")]
    gpu = {Requirement(line).name.lower() for line in project["optional-dependencies"]["gpu"]}
    assert {"nvidia-cublas-cu12", "nvidia-cudnn-cu12"} <= gpu
