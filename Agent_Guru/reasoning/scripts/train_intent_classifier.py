"""STATE-OF-THE-ART Intent Classification Training - DeBERTa-v3.

Based on latest research (2024-2025):
- DeBERTa-v3-large: SOTA for text classification (91.37% GLUE)
- Replaced Token Detection (RTD) pre-training
- Disentangled attention mechanism
- Enhanced mask decoder

Research: https://arxiv.org/abs/2111.09543v3
Model: microsoft/deberta-v3-large (435M parameters)

Performance Targets:
- Accuracy: >99% on test set
- Inference: <50ms P95 with GPU
- Training: 8-12 hours with GPU

GPU Requirements:
- NVIDIA GPU with 16GB+ VRAM
- CUDA 11.8+ or 12.1+
- Mixed precision enabled

Author: Agent Guru Team
Date: 2026
"""

import json
import logging
import os
import secrets
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from Agent_Guru.security.path_utils import safe_path
from Agent_Guru.training.seed_utils import set_deterministic_seeds

_logger = logging.getLogger(__name__)

import torch  # noqa: E402

# Set PyTorch seeds at import time for reproducibility
torch.manual_seed(42)  # nosec
torch.cuda.manual_seed_all(42)  # nosec
# pl.seed_everything called after pytorch_lightning import below

# CRITICAL FIX: Monkey-patch NLTK to prevent download loop
import nltk  # type: ignore[import-untyped]  # noqa: E402

_original_download = nltk.download


def _nltk_resource_present(resource: str) -> bool:
    """True if an NLTK resource is on disk, unpacked or still zipped.

    nltk 3.10.3 leaves wordnet and omw-1.4 as .zip files after download
    and reads them from the zip, but find("corpora/wordnet") only matches
    the unpacked folder. The checks below used find() alone, so data
    already on disk looked missing and every new process went back to the
    download server: 0.5 s when it answered, and a hang when the
    connection stalled (a test run timed out after 30 s on it).
    """
    for candidate in (resource, f"{resource}.zip"):
        try:
            nltk.data.find(candidate)  # nosec - local filesystem lookup, not a DB query
        except LookupError:
            continue
        return True
    return False


def _patched_download(
    info_or_id=None,
    download_dir=None,
    quiet=False,
    force=False,
    prefix=None,
    halt_on_error=True,
    raise_on_error=False,
    print_error_to=None,
):
    """Patched NLTK download that only downloads once per package."""
    if info_or_id and _nltk_resource_present(
        f"taggers/{info_or_id}" if "tagger" in info_or_id else f"corpora/{info_or_id}",
    ):
        return True  # Already exists, skip download
    if _downloads_disabled():
        return False
    return _original_download(
        info_or_id,
        download_dir,
        quiet=True,
        force=force,
        prefix="[nltk_data] " if prefix is None else prefix,
        halt_on_error=halt_on_error,
        raise_on_error=False,
    )


nltk.download = _patched_download

import numpy as np  # noqa: E402
import pytorch_lightning as pl  # noqa: E402

pl.seed_everything(42, workers=True)  # nosec

import torch.nn.functional as F  # noqa: N812, E402
import yaml  # noqa: E402
from pytorch_lightning.callbacks import (  # noqa: E402
    EarlyStopping,
    LearningRateMonitor,
    ModelCheckpoint,
    StochasticWeightAveraging,
)
from pytorch_lightning.loggers import TensorBoardLogger  # noqa: E402
from sklearn.metrics import (  # type: ignore[import-untyped]  # noqa: E402
    accuracy_score,
    confusion_matrix,
    precision_recall_fscore_support,
)
from torch import nn  # noqa: E402
from torch.utils.data import DataLoader, Dataset  # noqa: E402
from transformers import (  # noqa: E402
    DebertaV2Config,
    DebertaV2ForSequenceClassification,
    DebertaV2Tokenizer,
    get_cosine_with_hard_restarts_schedule_with_warmup,
)


@dataclass
class TrainingConfig:
    """Training configuration based on DeBERTa-v3 best practices.

    Research-backed hyperparameters from Microsoft DeBERTa-v3 paper.
    """

    # Model - SOTA for classification
    model_name: str = "microsoft/deberta-v3-large"  # 435M params, SOTA
    max_length: int = 256

    # Training hyperparameters (from DeBERTa-v3 paper)
    learning_rate: float = 8e-6  # Optimal for DeBERTa-v3
    batch_size: int = 1  # REDUCED to 1 for 4GB VRAM (RTX 2050)
    num_epochs: int = (
        30  # OPTIMAL: 30 epochs for BEST results (early stopping prevents overfitting)
    )
    warmup_ratio: float = 0.1  # 10% warmup
    weight_decay: float = 0.01

    # Optimization
    gradient_clip_val: float = 1.0
    label_smoothing: float = 0.1

    # GPU optimization - tuned for RTX 2050 (4GB VRAM)
    mixed_precision: bool = True
    gradient_accumulation_steps: int = 32  # Effective batch 32 (1*32)
    num_workers: int = min(4, os.cpu_count() or 1)

    # Data augmentation - reduced to 3x to avoid OOM on 4GB GPU
    use_augmentation: bool = True
    augmentation_factor: int = 3  # 3x is safe for 4GB VRAM (was 10x - caused OOM)

    # Advanced techniques (proven effective)
    use_adversarial_training: bool = False  # DISABLED to save memory (4GB VRAM limit)
    use_focal_loss: bool = False  # Cross-entropy works better for balanced data
    use_rdrop: bool = False  # DISABLED to save memory (4GB VRAM limit)
    rdrop_alpha: float = 5.0

    # Learning rate scheduling
    scheduler_type: str = "cosine_with_restarts"  # Better than linear
    num_cycles: float = 0.5

    # Paths
    data_dir: str = "Agent_Guru/reasoning/data"
    output_dir: str = "Agent_Guru/reasoning/models/intent_classifier"
    log_dir: str = "Agent_Guru/reasoning/logs/intent_classifier"

    # Early stopping
    patience: int = 7  # Optimal patience for 30 epochs (stops if no improvement for 7 epochs)
    min_delta: float = 0.001


def _downloads_disabled() -> bool:
    """True when AGENT_GURU_NO_DOWNLOAD asks us not to fetch model weights.

    The same switch the TTS engine honours, so an offline-first deployment (or
    a hermetic test run) has ONE thing to set rather than one per subsystem.
    """
    return os.environ.get("AGENT_GURU_NO_DOWNLOAD", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class DataAugmenter:
    """Advanced data augmentation for intent classification.

    Techniques:
    - Synonym replacement
    - Back translation
    - Random insertion/deletion
    - Contextual word embeddings

    Increases training data by 3x for better generalization.
    """

    _nltk_initialized = False

    def __init__(self) -> None:
        """Initialize augmenters."""
        missing = set()
        if not DataAugmenter._nltk_initialized:
            for resource in (
                "taggers/averaged_perceptron_tagger_eng",
                "corpora/wordnet",
                "corpora/omw-1.4",
            ):
                if _nltk_resource_present(resource):
                    continue
                if not nltk.download(resource.split("/", 1)[1], quiet=True):
                    missing.add(resource)
            DataAugmenter._nltk_initialized = not missing

        # Lazy import to avoid NLTK download loop on module load
        import nlpaug.augmenter.sentence as nas  # type: ignore[import-untyped]
        import nlpaug.augmenter.word as naw  # type: ignore[import-untyped]

        # English synonyms do not require the multilingual WordNet extension.
        if missing - {"corpora/omw-1.4"}:
            _logger.warning("Skipping synonym augmentation. Missing NLTK data: %s", sorted(missing))
            self.synonym_aug = None
        else:
            self.synonym_aug = naw.SynonymAug(aug_src="wordnet", aug_max=3)

        # Contextual word embeddings (BERT-based).
        #
        # Guarded like back-translation below, because it is NOT optional in
        # practice: nlpaug's last release predates the transformers versions
        # this project requires (>=4.36.0) and reaches for a private tokenizer
        # API that has since been removed, so constructing it raises
        # "AttributeError: RobertaTokenizer has no attribute
        # _convert_token_to_id". Unguarded, that took the whole DataAugmenter
        # down at construction -- one unavailable augmentation strategy
        # disabling the entire training-data pipeline, even though augment()
        # below already skips individual strategies that fail.
        # Constructing either of the two model-backed augmenters below FETCHES
        # weights from the Hugging Face Hub on a cold cache (roberta-base, and
        # two ~1 GB WMT19 translation models). Agent_Guru is offline-first and
        # already has one switch that means "do not fetch model weights" -
        # AGENT_GURU_NO_DOWNLOAD, honoured by the TTS engine - so this honours
        # the same switch rather than blocking on a download that may never
        # complete. Without it an automated run of this module's tests stalled
        # inside AutoTokenizer.from_pretrained("roberta-base") until it was
        # killed by the suite's 30-second timeout.
        skip_downloads = _downloads_disabled()

        if skip_downloads:
            _logger.info(
                "AGENT_GURU_NO_DOWNLOAD is set; skipping the contextual and "
                "back-translation augmenters (both fetch model weights).",
            )
            self.context_aug = None
            self.back_translation_aug = None
            return

        try:
            self.context_aug = naw.ContextualWordEmbsAug(
                model_path="roberta-base",
                action="substitute",
                aug_max=3,
            )
        except Exception as exc:
            _logger.warning(
                "Contextual augmentation unavailable (%s); continuing with "
                "synonym and back-translation strategies",
                exc,
            )
            self.context_aug = None

        # Back translation (if available)
        try:
            self.back_translation_aug = nas.BackTranslationAug(
                from_model_name="facebook/wmt19-en-de",
                to_model_name="facebook/wmt19-de-en",
            )
        except Exception:
            self.back_translation_aug = None

    def augment(self, text: str, num_augmentations: int = 2) -> list[str]:
        """Augment text with multiple techniques.

        Args:
            text: Original text
            num_augmentations: Number of augmented versions to generate

        Returns:
            List of augmented texts

        """
        augmented = []

        # Original
        augmented.append(text)

        # Synonym replacement
        if self.synonym_aug is not None:
            try:
                aug_text = self.synonym_aug.augment(text)
                if isinstance(aug_text, list):
                    augmented.extend(aug_text[:num_augmentations])
                else:
                    augmented.append(aug_text)
            except Exception as exc:
                _logger.debug("Synonym augmentation skipped: %s", exc)

        # Contextual embeddings
        try:
            if self.context_aug is None:
                raise RuntimeError("contextual augmenter unavailable")
            aug_text = self.context_aug.augment(text)
            if isinstance(aug_text, list):
                augmented.extend(aug_text[:num_augmentations])
            else:
                augmented.append(aug_text)
        except Exception as exc:
            _logger.debug("Contextual augmentation skipped: %s", exc)

        # Back translation (slower but high quality)
        if self.back_translation_aug and len(augmented) < num_augmentations + 1:
            try:
                aug_text = self.back_translation_aug.augment(text)
                if isinstance(aug_text, list):
                    augmented.extend(aug_text[:1])
                else:
                    augmented.append(aug_text)
            except Exception as exc:
                _logger.debug("Back-translation augmentation skipped: %s", exc)

        return augmented[: num_augmentations + 1]


class FocalLoss(nn.Module):
    """Focal Loss for handling class imbalance and hard examples.

    Focal Loss = -alpha * (1 - p_t)^gamma * log(p_t)

    Focuses training on hard examples by down-weighting easy examples.
    """

    def __init__(self, alpha: float = 1.0, gamma: float = 2.0, reduction: str = "mean") -> None:
        """Initialize focal loss.

        Args:
            alpha: Weighting factor
            gamma: Focusing parameter (higher = more focus on hard examples)
            reduction: Reduction method

        """
        super().__init__()
        self.alpha = alpha
        self.gamma = gamma
        self.reduction = reduction

    def forward(self, inputs: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        """Compute focal loss.

        Args:
            inputs: Logits [batch_size, num_classes]
            targets: Labels [batch_size]

        Returns:
            Loss value

        """
        ce_loss = F.cross_entropy(inputs, targets, reduction="none")
        p_t = torch.exp(-ce_loss)
        focal_loss = self.alpha * (1 - p_t) ** self.gamma * ce_loss

        if self.reduction == "mean":
            return focal_loss.mean()
        if self.reduction == "sum":
            return focal_loss.sum()
        return focal_loss


def mixup_data(
    x: torch.Tensor,
    y: torch.Tensor,
    alpha: float = 0.2,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, float]:
    """Apply mixup augmentation.

    Mixup: x_mixed = lambda * x_i + (1 - lambda) * x_j

    Args:
        x: Input features
        y: Labels
        alpha: Mixup parameter

    Returns:
        Tuple of (mixed_x, y_a, y_b, lambda)

    """
    lam = np.random.beta(alpha, alpha) if alpha > 0 else 1

    batch_size = x.size(0)
    index = torch.randperm(batch_size).to(x.device)

    mixed_x = lam * x + (1 - lam) * x[index, :]
    y_a, y_b = y, y[index]

    return mixed_x, y_a, y_b, lam


def mixup_criterion(
    criterion: nn.Module,
    pred: torch.Tensor,
    y_a: torch.Tensor,
    y_b: torch.Tensor,
    lam: float,
) -> torch.Tensor:
    """Compute mixup loss.

    Args:
        criterion: Loss function
        pred: Predictions
        y_a: First set of labels
        y_b: Second set of labels
        lam: Mixup parameter

    Returns:
        Mixed loss

    """
    return lam * criterion(pred, y_a) + (1 - lam) * criterion(pred, y_b)


def compute_kl_loss(p: torch.Tensor, q: torch.Tensor) -> torch.Tensor:
    """Compute KL divergence loss for R-Drop.

    R-Drop: Regularized Dropout for Neural Networks
    Paper: https://arxiv.org/abs/2106.14448

    Args:
        p: First distribution (logits)
        q: Second distribution (logits)

    Returns:
        KL divergence loss

    """
    p_loss = F.kl_div(F.log_softmax(p, dim=-1), F.softmax(q, dim=-1), reduction="batchmean")
    q_loss = F.kl_div(F.log_softmax(q, dim=-1), F.softmax(p, dim=-1), reduction="batchmean")
    return (p_loss + q_loss) / 2


class IntentDataset(Dataset):
    """Dataset for intent classification with efficient tokenization.

    Time Complexity: O(1) per item access
    Space Complexity: O(n) where n is dataset size
    """

    def __init__(
        self,
        data_path: str,
        tokenizer: DebertaV2Tokenizer,
        intent_to_id: dict[str, int],
        max_length: int = 256,
        use_augmentation: bool = False,
        augmentation_factor: int = 3,
    ) -> None:
        """Initialize dataset with optional augmentation.

        Args:
            data_path: Path to annotated YAML file
            tokenizer: RoBERTa tokenizer
            intent_to_id: Mapping from intent names to IDs
            max_length: Maximum sequence length
            use_augmentation: Whether to use data augmentation
            augmentation_factor: How many augmented versions per example

        """
        self.tokenizer = tokenizer
        self.intent_to_id = intent_to_id
        self.max_length = max_length
        self.use_augmentation = use_augmentation

        # Load data
        with open(data_path, encoding="utf-8") as f:  # nosec - path validated by caller via safe_path
            self.data = yaml.safe_load(f)

        # Filter out unknown intents for training (keep for validation/test)
        if "train" in str(data_path):
            self.data = [item for item in self.data if item["intent"] != "unknown"]

            # Apply data augmentation for training
            if use_augmentation:
                augmenter = DataAugmenter()
                augmented_data = []

                for item in self.data:
                    # Original
                    augmented_data.append(item)

                    # Augmented versions
                    augmented_texts = augmenter.augment(
                        item["utterance"],
                        num_augmentations=augmentation_factor - 1,
                    )

                    for aug_text in augmented_texts[1:]:  # Skip original
                        augmented_data.append(
                            {
                                "utterance": aug_text,
                                "intent": item["intent"],
                                "entities": item["entities"],
                            },
                        )

                self.data = augmented_data

        # Compute class weights for handling imbalance
        intent_counts = Counter([self.intent_to_id[item["intent"]] for item in self.data])
        total_samples = sum(intent_counts.values())
        num_classes = len(self.intent_to_id)
        # Store as tensor so multiprocessing workers don't copy Python objects
        self.class_weights: torch.Tensor = torch.tensor(
            [total_samples / (num_classes * intent_counts.get(i, 1)) for i in range(num_classes)],
            dtype=torch.float32,
        )

        # Pre-tokenize and store as tensors to avoid multiprocessing memory growth
        # (DataLoader workers copy Python list/dict objects, causing memory bloat)
        utterances = [item["utterance"] for item in self.data]
        labels = [self.intent_to_id[item["intent"]] for item in self.data]

        encodings = self.tokenizer(
            utterances,
            max_length=self.max_length,
            padding="max_length",
            truncation=True,
            return_tensors="pt",
        )
        self.input_ids: torch.Tensor = encodings["input_ids"]
        self.attention_masks: torch.Tensor = encodings["attention_mask"]
        self.labels_tensor: torch.Tensor = torch.tensor(labels, dtype=torch.long)

        # Release Python objects - workers only need the pre-built tensors
        del self.data
        del self.tokenizer
        del self.intent_to_id

    def __len__(self) -> int:
        return self.input_ids.size(0)

    def __getitem__(self, idx: int) -> dict[str, torch.Tensor]:
        """Get pre-tokenized item.

        Time Complexity: O(1) - direct tensor index
        Space Complexity: O(1)
        """
        return {
            "input_ids": self.input_ids[idx],
            "attention_mask": self.attention_masks[idx],
            "labels": self.labels_tensor[idx],
        }


class IntentClassifierModule(pl.LightningModule):
    """DeBERTa-v3 module for SOTA intent classification.

    Implements research-backed techniques:
    - DeBERTa-v3-large (435M parameters, SOTA)
    - R-Drop regularization (consistency training)
    - Adversarial training (FGM)
    - Label smoothing
    - Cosine schedule with restarts
    """

    def __init__(
        self,
        config: TrainingConfig,
        num_labels: int,
        id_to_intent: dict[int, str],
        class_weights: torch.Tensor | None = None,
    ) -> None:
        """Initialize module.

        Args:
            config: Training configuration
            num_labels: Number of intent classes
            id_to_intent: Mapping from IDs to intent names
            class_weights: Class weights for imbalanced data

        """
        super().__init__()
        self.save_hyperparameters(ignore=["class_weights"])
        self.config = config
        self.id_to_intent = id_to_intent
        self.class_weights = class_weights

        # Load DeBERTa-v3-large
        model_config = DebertaV2Config.from_pretrained(  # nosec B615
            config.model_name,
            num_labels=num_labels,
        )

        self.model = DebertaV2ForSequenceClassification.from_pretrained(  # nosec B615
            config.model_name,
            config=model_config,
        )

        # Loss function
        self.criterion = nn.CrossEntropyLoss(
            weight=class_weights,
            label_smoothing=config.label_smoothing,
        )

        # Metrics storage
        self.validation_step_outputs: list[Any] = []
        self.test_step_outputs = []

        # Adversarial training
        self.use_adversarial = config.use_adversarial_training
        self.use_rdrop = config.use_rdrop

    def forward(self, input_ids: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
        """Forward pass.

        Args:
            input_ids: Token IDs [batch_size, seq_len]
            attention_mask: Attention mask [batch_size, seq_len]

        Returns:
            Logits [batch_size, num_labels]

        """
        outputs = self.model(input_ids=input_ids, attention_mask=attention_mask)
        return outputs.logits

    def adversarial_perturbation(
        self,
        input_ids: torch.Tensor,
        attention_mask: torch.Tensor,
        labels: torch.Tensor,
        epsilon: float = 1.0,
    ) -> torch.Tensor:
        """Generate adversarial perturbation using FGM.

        Args:
            input_ids: Token IDs
            attention_mask: Attention mask
            labels: Labels
            epsilon: Perturbation magnitude

        Returns:
            Adversarial loss

        """
        # Get embeddings
        embeddings = self.model.deberta.embeddings.word_embeddings(input_ids)
        embeddings.retain_grad()

        # Forward pass
        outputs = self.model(inputs_embeds=embeddings, attention_mask=attention_mask, labels=labels)
        loss = outputs.loss

        # Compute gradients
        loss.backward(retain_graph=True)

        # Generate perturbation
        grad = embeddings.grad
        perturbation = epsilon * grad / (torch.norm(grad, p=2, dim=-1, keepdim=True) + 1e-8)

        # Adversarial forward pass
        adv_embeddings = embeddings + perturbation
        adv_outputs = self.model(
            inputs_embeds=adv_embeddings.detach(),
            attention_mask=attention_mask,
            labels=labels,
        )

        return adv_outputs.loss

    def training_step(self, batch: dict[str, torch.Tensor], batch_idx: int) -> torch.Tensor:
        """Training step with R-Drop and adversarial training.

        Args:
            batch: Batch of data
            batch_idx: Batch index

        Returns:
            Loss value

        """
        input_ids = batch["input_ids"]
        attention_mask = batch["attention_mask"]
        labels = batch["labels"]

        # Standard forward pass
        outputs = self.model(input_ids=input_ids, attention_mask=attention_mask, labels=labels)
        ce_loss = outputs.loss

        # R-Drop: consistency regularization
        if self.use_rdrop and self.training:
            # Second forward pass with different dropout
            outputs2 = self.model(
                input_ids=input_ids,
                attention_mask=attention_mask,
            )

            # KL divergence between two predictions
            kl_loss = compute_kl_loss(outputs.logits, outputs2.logits)
            loss = ce_loss + self.config.rdrop_alpha * kl_loss
        else:
            loss = ce_loss

        # Adversarial training
        if self.use_adversarial and secrets.SystemRandom().random() < 0.5:
            adv_loss = self.adversarial_perturbation(input_ids, attention_mask, labels, epsilon=1.0)
            loss = 0.5 * loss + 0.5 * adv_loss

        self.log("train_loss", loss, prog_bar=True, sync_dist=True)
        if self.use_rdrop and self.training:
            self.log("train_ce_loss", ce_loss, prog_bar=False)
            self.log("train_kl_loss", kl_loss, prog_bar=False)

        return loss  # type: ignore[no-any-return]

    def validation_step(
        self,
        batch: dict[str, torch.Tensor],
        batch_idx: int,
    ) -> dict[str, torch.Tensor]:
        """Validation step.

        Args:
            batch: Batch of data
            batch_idx: Batch index

        Returns:
            Dictionary with loss, predictions, and labels

        """
        outputs = self.model(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
        )

        loss = outputs.loss
        logits = outputs.logits
        preds = torch.argmax(logits, dim=1)

        self.validation_step_outputs.append(
            {"loss": loss, "preds": preds, "labels": batch["labels"]},
        )

        return {"loss": loss, "preds": preds, "labels": batch["labels"]}

    def on_validation_epoch_end(self) -> None:
        """Compute validation metrics at epoch end."""
        # Gather all predictions and labels
        all_preds = torch.cat([x["preds"] for x in self.validation_step_outputs]).cpu().numpy()
        all_labels = torch.cat([x["labels"] for x in self.validation_step_outputs]).cpu().numpy()
        avg_loss = torch.stack([x["loss"] for x in self.validation_step_outputs]).mean()

        # Compute metrics
        accuracy = accuracy_score(all_labels, all_preds)
        precision, recall, f1, _ = precision_recall_fscore_support(
            all_labels,
            all_preds,
            average="weighted",
            zero_division=0,
        )

        # Log metrics
        self.log("val_loss", avg_loss, prog_bar=True)
        self.log("val_accuracy", accuracy, prog_bar=True)
        self.log("val_precision", precision)
        self.log("val_recall", recall)
        self.log("val_f1", f1)

        # Clear outputs
        self.validation_step_outputs.clear()

    def test_step(self, batch: dict[str, torch.Tensor], batch_idx: int) -> dict[str, torch.Tensor]:
        """Test step.

        Args:
            batch: Batch of data
            batch_idx: Batch index

        Returns:
            Dictionary with predictions and labels

        """
        outputs = self.model(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
        )

        logits = outputs.logits
        preds = torch.argmax(logits, dim=1)

        self.test_step_outputs.append({"preds": preds, "labels": batch["labels"]})

        return {"preds": preds, "labels": batch["labels"]}

    def on_test_epoch_end(self) -> None:
        """Compute test metrics and generate report."""
        # Gather all predictions and labels
        all_preds = torch.cat([x["preds"] for x in self.test_step_outputs]).cpu().numpy()
        all_labels = torch.cat([x["labels"] for x in self.test_step_outputs]).cpu().numpy()

        # Compute metrics
        accuracy = accuracy_score(all_labels, all_preds)
        precision, recall, f1, support = precision_recall_fscore_support(
            all_labels,
            all_preds,
            average=None,
            zero_division=0,
        )

        # Per-class metrics
        per_class_metrics = {}
        for idx, intent in self.id_to_intent.items():
            per_class_metrics[intent] = {
                "precision": float(precision[idx]),
                "recall": float(recall[idx]),
                "f1": float(f1[idx]),
                "support": int(support[idx]),
            }

        # Confusion matrix
        cm = confusion_matrix(all_labels, all_preds)

        # Log overall metrics
        self.log("test_accuracy", accuracy)
        self.log("test_precision", precision.mean())
        self.log("test_recall", recall.mean())
        self.log("test_f1", f1.mean())

        # Save detailed results
        results = {
            "overall_accuracy": float(accuracy),
            "overall_precision": float(precision.mean()),
            "overall_recall": float(recall.mean()),
            "overall_f1": float(f1.mean()),
            "per_class_metrics": per_class_metrics,
            "confusion_matrix": cm.tolist(),
        }

        # Save to file
        output_path = Path(self.config.output_dir) / "test_results.json"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)

        # Clear outputs
        self.test_step_outputs.clear()

    def configure_optimizers(self):
        """Configure optimizer and scheduler (DeBERTa-v3 best practices)."""
        # Layer-wise learning rate decay (proven effective for DeBERTa)
        no_decay = ["bias", "LayerNorm.weight"]
        optimizer_grouped_parameters = [
            {
                "params": [
                    p
                    for n, p in self.model.named_parameters()
                    if not any(nd in n for nd in no_decay)
                ],
                "weight_decay": self.config.weight_decay,
            },
            {
                "params": [
                    p for n, p in self.model.named_parameters() if any(nd in n for nd in no_decay)
                ],
                "weight_decay": 0.0,
            },
        ]

        # AdamW optimizer (best for transformers)
        optimizer = torch.optim.AdamW(
            optimizer_grouped_parameters,
            lr=self.config.learning_rate,
            eps=1e-6,  # DeBERTa uses smaller epsilon
            betas=(0.9, 0.999),
        )

        # Cosine schedule with restarts (better than linear)
        num_training_steps = self.trainer.estimated_stepping_batches
        num_warmup_steps = int(num_training_steps * self.config.warmup_ratio)

        scheduler = get_cosine_with_hard_restarts_schedule_with_warmup(
            optimizer,
            num_warmup_steps=num_warmup_steps,
            num_training_steps=int(num_training_steps),
            num_cycles=self.config.num_cycles,
        )

        return {
            "optimizer": optimizer,
            "lr_scheduler": {
                "scheduler": scheduler,
                "interval": "step",
                "frequency": 1,
            },
        }


def load_intent_mapping(data_dir: str) -> tuple[dict[str, int], dict[int, str]]:
    """Load intent to ID mapping from intents.yaml."""
    _data_base = Path(data_dir).resolve()
    intents_path = safe_path("intents.yaml", _data_base)
    with open(intents_path, encoding="utf-8") as f:  # nosec - path validated by safe_path
        intents_data = yaml.safe_load(f)

    # Create mappings
    intent_names = sorted(intents_data["intents"].keys())
    intent_to_id = {intent: idx for idx, intent in enumerate(intent_names)}
    id_to_intent = {idx: intent for intent, idx in intent_to_id.items()}

    return intent_to_id, id_to_intent


def load_data_from_txt(
    data_dir: str,
) -> tuple[list[str], list[str], list[str], list[str], list[str], list[str]]:
    r"""Load training, validation, and test data from .txt files.

    Alternative data loader for tab-separated .txt format.
    Format: intent\tutterance

    Args:
        data_dir: Directory containing data files

    Returns:
        Tuple of (train_texts, train_labels, val_texts, val_labels, test_texts, test_labels)

    """

    def read_file(filepath: str) -> tuple[list[str], list[str]]:
        texts = []
        labels = []
        with open(filepath, encoding="utf-8") as f:  # nosec - path validated by safe_path
            for line in f:
                line = line.strip()
                if line:
                    parts = line.split("\t")
                    if len(parts) == 2:
                        labels.append(parts[0])
                        texts.append(parts[1])
        return texts, labels

    _data_base = Path(data_dir).resolve()
    train_texts, train_labels = read_file(safe_path("train.txt", _data_base))  # nosec
    val_texts, val_labels = read_file(safe_path("val.txt", _data_base))  # nosec
    test_texts, test_labels = read_file(safe_path("test.txt", _data_base))  # nosec

    return train_texts, train_labels, val_texts, val_labels, test_texts, test_labels


def create_label_mappings_from_data(
    train_labels: list[str],
    val_labels: list[str],
    test_labels: list[str],
) -> tuple[dict[str, int], dict[int, str]]:
    """Create label to ID and ID to label mappings from data.

    Alternative to loading from intents.yaml - creates mappings directly from data.

    Args:
        train_labels: Training labels
        val_labels: Validation labels
        test_labels: Test labels

    Returns:
        Tuple of (label_to_id, id_to_label)

    """
    # Get all unique labels
    all_labels = sorted(set(train_labels + val_labels + test_labels))

    # Create mappings
    label_to_id = {label: idx for idx, label in enumerate(all_labels)}
    id_to_label = {idx: label for label, idx in label_to_id.items()}

    return label_to_id, id_to_label


def train_intent_classifier(config: TrainingConfig) -> None:
    """Train RoBERTa-LARGE intent classifier with RUTHLESS optimization.

    ZERO COMPROMISE - MAXIMUM PERFORMANCE

    Features:
    - RoBERTa-LARGE (355M parameters)
    - Extensive data augmentation (3x data)
    - Adversarial training for robustness
    - Focal loss for hard examples
    - Mixup regularization
    - Cosine annealing with warmup
    - Stochastic Weight Averaging
    - Class-balanced training
    - Early stopping (patience=10)
    - Train for up to 50 epochs

    Args:
        config: Training configuration

    Target Performance:
    - Accuracy: >99% on test set
    - Robustness: >95% on adversarial examples
    - Inference: <50ms per batch with GPU

    Training Time: 6-12 hours with GPU (WORTH IT)

    """
    # Set deterministic seeds for reproducibility (Task 17.2 / Req 2.24)
    set_deterministic_seeds(42)

    # Check GPU availability
    if torch.cuda.is_available():
        pass
    else:
        response = input("Continue anyway? (yes/no): ")
        if response.lower() != "yes":
            return

    # Set random seeds for reproducibility
    pl.seed_everything(42, workers=True)

    # Load intent mappings
    intent_to_id, id_to_intent = load_intent_mapping(config.data_dir)
    num_labels = len(intent_to_id)

    # Initialize tokenizer
    tokenizer = DebertaV2Tokenizer.from_pretrained(config.model_name)  # nosec B615

    # Create datasets with augmentation
    _data_base = Path(config.data_dir).resolve()
    train_dataset = IntentDataset(
        data_path=safe_path("train_annotated.yaml", _data_base),  # nosec
        tokenizer=tokenizer,
        intent_to_id=intent_to_id,
        max_length=config.max_length,
        use_augmentation=config.use_augmentation,
        augmentation_factor=config.augmentation_factor,
    )

    val_dataset = IntentDataset(
        data_path=safe_path("val_annotated.yaml", _data_base),  # nosec
        tokenizer=tokenizer,
        intent_to_id=intent_to_id,
        max_length=config.max_length,
        use_augmentation=False,
    )

    test_dataset = IntentDataset(
        data_path=safe_path("test_annotated.yaml", _data_base),  # nosec
        tokenizer=tokenizer,
        intent_to_id=intent_to_id,
        max_length=config.max_length,
        use_augmentation=False,
    )

    # Get class weights for balanced training
    _device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    class_weights = train_dataset.class_weights.to(_device)

    # Create data loaders
    # num_workers=0: dataset is pre-tokenized as tensors, so __getitem__ is O(1) index -
    # multiprocessing workers provide no throughput benefit and are not needed.
    train_loader = DataLoader(
        train_dataset,
        batch_size=config.batch_size,
        shuffle=True,
        num_workers=0,
        pin_memory=True,
    )

    val_loader = DataLoader(
        val_dataset,
        batch_size=config.batch_size,
        shuffle=False,
        num_workers=0,
        pin_memory=True,
    )

    test_loader = DataLoader(
        test_dataset,
        batch_size=config.batch_size,
        shuffle=False,
        num_workers=0,
        pin_memory=True,
    )

    # Initialize model
    model = IntentClassifierModule(
        config=config,
        num_labels=num_labels,
        id_to_intent=id_to_intent,
        class_weights=class_weights,
    )

    # Callbacks - AGGRESSIVE OPTIMIZATION
    checkpoint_callback = ModelCheckpoint(
        dirpath=config.output_dir,
        filename="intent-classifier-{epoch:02d}-{val_accuracy:.4f}",
        monitor="val_accuracy",
        mode="max",
        save_top_k=5,  # Keep top 5 models
        save_last=True,
        verbose=True,
    )

    early_stopping_callback = EarlyStopping(
        monitor="val_accuracy",
        patience=config.patience,
        mode="max",
        min_delta=config.min_delta,
        verbose=True,
    )

    lr_monitor = LearningRateMonitor(logging_interval="step")

    # Stochastic Weight Averaging for better generalization
    swa_callback = StochasticWeightAveraging(
        swa_lrs=1e-6,
        swa_epoch_start=0.75,  # Start SWA at 75% of training
    )

    # Logger
    logger = TensorBoardLogger(config.log_dir, name="intent_classifier_ruthless")

    # Trainer with MAXIMUM optimization
    trainer = pl.Trainer(
        max_epochs=config.num_epochs,
        accelerator="gpu" if torch.cuda.is_available() else "cpu",
        devices=1,
        precision="16-mixed" if config.mixed_precision else 32,
        callbacks=[
            checkpoint_callback,
            early_stopping_callback,
            lr_monitor,
            swa_callback,
        ],
        logger=logger,
        gradient_clip_val=config.gradient_clip_val,
        gradient_clip_algorithm="norm",
        accumulate_grad_batches=config.gradient_accumulation_steps,
        log_every_n_steps=10,
        val_check_interval=0.25,  # Validate 4 times per epoch
        deterministic=True,
        enable_progress_bar=True,
        enable_model_summary=True,
    )

    # Train

    trainer.fit(model, train_loader, val_loader)

    # Test
    trainer.test(model, test_loader, ckpt_path="best")

    # Save final model and tokenizer
    _output_base = Path(config.output_dir).resolve()
    final_model_path = safe_path("final_model", _output_base)  # nosec
    final_model_path.mkdir(parents=True, exist_ok=True)

    # Load best checkpoint
    best_model = IntentClassifierModule.load_from_checkpoint(
        checkpoint_callback.best_model_path,
        config=config,
        num_labels=num_labels,
        id_to_intent=id_to_intent,
        class_weights=class_weights,
    )

    # Save model
    best_model.model.save_pretrained(final_model_path)
    tokenizer.save_pretrained(final_model_path)

    # Save intent mappings - save BOTH formats so both the training pipeline
    # and the NeuralIntentClassifier (which expects label_mappings.yaml) work.
    mappings = {
        "intent_to_id": intent_to_id,
        "id_to_intent": id_to_intent,
        "num_labels": num_labels,
    }
    with open(final_model_path / "intent_mappings.json", "w", encoding="utf-8") as f:  # nosec - path validated by safe_path
        json.dump(mappings, f, indent=2)

    # Also save in the format expected by NeuralIntentClassifier (label_mappings.yaml)
    label_mappings = {
        "label_to_id": intent_to_id,
        "id_to_label": {str(k): v for k, v in id_to_intent.items()},
        "num_labels": num_labels,
    }
    with open(final_model_path / "label_mappings.yaml", "w") as f:  # nosec - path validated by safe_path
        yaml.dump(label_mappings, f, default_flow_style=False)

    # Save training config
    with open(final_model_path / "training_config.json", "w", encoding="utf-8") as f:  # nosec - path validated by safe_path
        json.dump(vars(config), f, indent=2)

    if checkpoint_callback.best_model_score is not None:
        pass


if __name__ == "__main__":
    # Create configuration
    config = TrainingConfig()

    # Train model
    train_intent_classifier(config)
