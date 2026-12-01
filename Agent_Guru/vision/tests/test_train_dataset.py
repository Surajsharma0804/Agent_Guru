"""FaceDataset handles unreadable images without failing with UnboundLocalError.

FaceDataset.__getitem__ previously contained local `import numpy as np`
statements after the cv2 fallback branch, which turned `np` into a local
variable throughout the method and raised UnboundLocalError when
cv2.imread returned None for an unreadable file.
"""

from __future__ import annotations

import builtins

import pytest

from Agent_Guru.vision.training.train import _build_dataset


def test_unreadable_image_falls_back_to_zero_tensor(tmp_path):
    """An unreadable image when cv2 is available returns a zeroed tensor."""
    torch = pytest.importorskip("torch")
    person_dir = tmp_path / "alice"
    person_dir.mkdir()
    (person_dir / "bad_a.jpg").write_bytes(b"not an image")
    (person_dir / "bad_b.jpg").write_bytes(b"not an image")

    train_ds, val_ds, num_classes = _build_dataset(str(tmp_path), val_split=0.5, seed=42)
    assert num_classes == 1  # nosec B101

    tensor, label = train_ds[0]
    assert label == 0  # nosec B101
    assert tuple(tensor.shape) == (3, 112, 112)  # nosec B101
    assert tensor.dtype == torch.float32  # nosec B101
    assert torch.allclose(tensor, torch.full((3, 112, 112), -1.0))  # nosec B101


def test_dataset_falls_back_without_cv2(tmp_path, monkeypatch):
    """When OpenCV cannot be imported, FaceDataset still yields a zeroed tensor."""
    torch = pytest.importorskip("torch")
    real_import = builtins.__import__

    def without_cv2(name, *args, **kwargs):
        if name == "cv2":
            raise ImportError("No module named 'cv2'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_cv2)

    person_dir = tmp_path / "alice"
    person_dir.mkdir()
    (person_dir / "img_a.jpg").write_bytes(b"placeholder")
    (person_dir / "img_b.jpg").write_bytes(b"placeholder")

    train_ds, _, _ = _build_dataset(str(tmp_path), val_split=0.5, seed=42)
    tensor, label = train_ds[0]
    assert label == 0  # nosec B101
    assert tuple(tensor.shape) == (3, 112, 112)  # nosec B101
    assert tensor.dtype == torch.float32  # nosec B101
