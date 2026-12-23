"""The models installed in Ollama, with their real size, and whether each fits this GPU.

llm/model_router/registry.py held hand-written metadata that nothing read
and that went stale with every pull. Choosing a model on this machine
turned on one fact it could not answer: which installed model fits in
the 4 GB of VRAM beside Whisper (gemma4 at 9.6 GB spills to system RAM;
a vision model swap costs 17 to 19 s). The catalog asks Ollama what is
installed (/api/tags, /api/show) and NVML how much GPU memory there is,
so its answer is always about this machine as it is now.

    python -m Agent_Guru models          the installed models
    python -m Agent_Guru models --json   the same, as JSON
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from typing import Any

from Agent_Guru.utils.model_fit import gpu_fit, needs_mb


@dataclass(slots=True)
class ModelEntry:
    name: str
    size_mb: float
    parameters: str = ""
    quantization: str = ""
    family: str = ""
    context_length: int = 0
    capabilities: list[str] = field(default_factory=list)
    #: "fits", "partial" (some layers on the CPU, slower) or "cpu", against
    #: the GPU's free memory; "" without an NVIDIA GPU.
    gpu_fit: str = ""
    needs_mb: float = 0.0


def _host() -> str:
    return (os.environ.get("OLLAMA_HOST", "").strip() or "http://localhost:11434").rstrip("/")


def _gpu_memory_mb() -> tuple[float, float]:
    """(total, used) GPU memory in MB, (0, 0) without NVML."""
    try:
        import ctypes

        from Agent_Guru.platform.hardware import nvml

        if not nvml._load():
            return 0.0, 0.0
        memory = nvml._Memory()
        if nvml._lib.nvmlDeviceGetMemoryInfo(nvml._handle, ctypes.byref(memory)) != 0:
            return 0.0, 0.0
        return memory.total / 2**20, memory.used / 2**20
    except Exception:
        return 0.0, 0.0


async def warm_local_model(host: str, model: str) -> None:
    """Prime a local model once without evicting another resident model."""
    from urllib.parse import urlsplit

    import httpx

    from Agent_Guru.reasoning.llm.generation import OLLAMA_THINK, ollama_options

    log = logging.getLogger(__name__)
    try:
        url = urlsplit(host)
        if (url.scheme not in {"http", "https"} or url.hostname not in {"127.0.0.1", "::1", "localhost"}
                or url.username is not None or url.query or url.fragment or url.path.strip("/")):
            return
        async with httpx.AsyncClient(base_url=host, trust_env=False, timeout=3.0) as client:
            tags = (await client.get("/api/tags")).raise_for_status().json()["models"]
            entry = next((item for item in tags if item["name"] in {model, f"{model}:latest"}), None)
            if not entry or entry.get("remote_host") or entry.get("remote_model") or "cloud" in model.lower():
                return
            if (await client.get("/api/ps")).raise_for_status().json()["models"]:
                return
            # A one-token probe still left the first assistant prompt timing out.
            # Exercise prompt batching and decoding without sending any user history.
            prompt = "The morning train arrived on time. " * 90 + " Reply with the words local model is ready."
            log.info("Loading %s in Ollama. Local commands remain available.", model)
            # The cold probe took 229 s under load. Only this background task gets
            # the extra time. The deadline for actual user prompts is unchanged.
            async with asyncio.timeout(300):
                response = await client.post("/api/chat", timeout=httpx.Timeout(300, connect=3), json={
                    "model": model, "messages": [{"role": "user", "content": prompt}],
                    "stream": False, "think": OLLAMA_THINK, "options": ollama_options(num_predict=8),
                })
                if response.raise_for_status().json().get("done") is True:
                    log.info("Ollama finished warming %s", model)
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, AttributeError) as exc:
        log.warning("Ollama warmup did not complete (%s). The next question will try normally.", type(exc).__name__)


def installed(timeout: float = 10.0) -> list[ModelEntry]:
    """Every model Ollama has, with details; raises OSError when Ollama does not answer."""
    import httpx

    host = _host()
    try:
        with httpx.Client(timeout=timeout) as client:
            tags = client.get(f"{host}/api/tags").raise_for_status().json().get("models") or []
            total, used = _gpu_memory_mb()
            entries = []
            for tag in tags:
                name = tag.get("name") or tag.get("model") or ""
                details = tag.get("details") or {}
                entry = ModelEntry(
                    name=name, size_mb=round((tag.get("size") or 0) / 2**20, 1),
                    parameters=details.get("parameter_size", ""), quantization=details.get("quantization_level", ""),
                    family=details.get("family", ""),
                )
                try:
                    shown = client.post(f"{host}/api/show", json={"model": name}).raise_for_status().json()
                    info = shown.get("model_info") or {}
                    entry.context_length = int(next((v for k, v in info.items() if k.endswith(".context_length")), 0) or 0)
                    entry.capabilities = list(shown.get("capabilities") or [])
                except (httpx.HTTPError, ValueError, TypeError):
                    pass
                entry.needs_mb = needs_mb(entry.size_mb)
                if total:
                    entry.gpu_fit = gpu_fit(entry.size_mb, total - used)
                entries.append(entry)
    except httpx.HTTPError as exc:
        msg = f"Ollama at {host} did not answer: {exc}"
        raise OSError(msg) from exc
    return sorted(entries, key=lambda e: e.size_mb)


def recommend(entries: list[ModelEntry]) -> tuple[ModelEntry | None, str]:
    """The installed model to start with on this machine, and why; (None, reason) when none can serve.

    Only models that can call tools are considered (the tool loop needs
    them; an embedding model cannot answer at all). The largest that
    fits the free GPU memory wins; failing that, the one that spills the
    least to system RAM. A rule of thumb for a first start, not a
    measurement of quality: on the development laptop gemma4 (9.6 GB)
    is kept although smaller models fit, because it was the only one that
    invented no facts in the evaluation.
    """
    usable = [e for e in entries if "tools" in e.capabilities and "completion" in e.capabilities]
    if not usable:
        return None, "no installed model can call tools; pull one, for example: ollama pull gemma4"
    fitting = [e for e in usable if e.gpu_fit == "fits"]
    if fitting:
        best = max(fitting, key=lambda e: e.size_mb)
        return best, f"the largest model that can call tools and fits the free GPU memory ({best.needs_mb:.0f} MB needed)"
    best = min(usable, key=lambda e: e.size_mb)
    if not any(e.gpu_fit for e in usable):
        return best, "no NVIDIA GPU was found, so the smallest model that can call tools (it runs on the CPU)"
    return best, "nothing fits the GPU's free memory; the smallest model that can call tools spills the least"


def find(name: str) -> ModelEntry | None:
    """The installed model called *name* (with or without ":latest"), or None."""
    want = name if ":" in name else f"{name}:latest"
    return next((e for e in installed() if e.name in (name, want)), None)


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m Agent_Guru models", description="The models installed in Ollama.")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = parser.parse_args(argv)
    try:
        entries = installed()
    except OSError as exc:
        print(exc)  # noqa: T201  the command's output
        return 1
    if args.json:
        print(json.dumps([asdict(e) for e in entries], indent=2))  # noqa: T201
        return 0
    total, used = _gpu_memory_mb()
    if total:
        print(f"GPU memory: {total:.0f} MB, {total - used:.0f} MB free")  # noqa: T201
    for e in entries:
        caps = ",".join(e.capabilities)
        print(f"{e.name:28} {e.size_mb:8.0f} MB  {e.parameters:>6} {e.quantization:8} ctx {e.context_length:>7}  "  # noqa: T201
              f"{e.gpu_fit or '-':8} {caps}")
    return 0


def describe(entries: list[ModelEntry]) -> list[dict[str, Any]]:
    return [asdict(e) for e in entries]
