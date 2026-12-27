"""Check cold imports in a fresh interpreter, independent of test order."""

import subprocess
import sys
from pathlib import Path


def test_importing_api_does_not_load_optional_model_or_provider_sdks():
    subprocess.run(
        [sys.executable, "-B", "-c", """
import sys
from Agent_Guru.reasoning.api.app import create_app

loaded = {"spacy", "transformers", "openai", "anthropic"}.intersection(sys.modules)
assert not loaded, loaded
"""],
        cwd=Path(__file__).resolve().parents[4], check=True, timeout=120,
    )
