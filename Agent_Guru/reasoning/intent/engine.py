"""Intent Detection Engine - Hybrid Approach with Fast-Path Router.

This module provides the main Intent Detection Engine that integrates all intent
detection components into a unified pipeline with intelligent routing.

Architecture:
    1. Fast-Path Router (80% of commands, <50ms)
       - Trie-based pattern matching
       - Direct Task creation without LLM
       - Bypasses neural models for speed

    2. Neural Classifier (15% of commands, <50ms with GPU)
       - DeBERTa-v3-large fine-tuned model
       - GPU-accelerated inference with ONNX Runtime
       - High accuracy (>95%) for common intents

    3. LLM Fallback (5% of commands, <300ms)
       - GPT-4 Turbo or Claude 3.5 Sonnet
       - Handles edge cases and ambiguous inputs
       - Highest accuracy (>98%) but slower

Performance Characteristics:
    - Time Complexity: O(n) where n is input length
    - Space Complexity: O(1) with caching
    - Average Latency: <100ms (80% fast-path at <50ms)
    - P95 Latency: <200ms
    - Accuracy: >95% overall

Routing Logic:
    1. Try Fast-Path Router first (pattern matching)
       - If match found with confidence >0.95: DONE
       - If no match: proceed to neural classifier

    2. Try Neural Classifier (GPU-accelerated)
       - If confidence >=0.8: DONE
       - If confidence <0.8: proceed to LLM fallback

    3. Try LLM Fallback (cloud API)
       - Always returns result (may be UNKNOWN)
       - Highest accuracy for edge cases

Online Learning:
    - Collect user feedback on intent corrections
    - Store feedback for periodic model retraining
    - Track model performance over time with drift detection

Author: Kiro AI
Date: 2026-02-19
Version: 1.0.0
"""

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

from Agent_Guru.reasoning.intent.fast_router import FastIntentRouter, PatternMatch  # noqa: E402
from Agent_Guru.reasoning.intent.intent_cache import IntentDetectionCache  # noqa: E402
from Agent_Guru.reasoning.intent.llm_fallback import (  # noqa: E402
    LLMClassificationResult,
    LLMFallbackClassifier,
    LLMFallbackConfig,
)
from Agent_Guru.reasoning.intent.ner_extractor import (  # noqa: E402
    NERConfig,
    NEREntityExtractor,
)
from Agent_Guru.reasoning.intent.neural_classifier import (  # noqa: E402
    ClassificationResult,
    ClassifierConfig,
    NeuralIntentClassifier,
)
from Agent_Guru.reasoning.learning.feedback_store import FeedbackStore  # noqa: E402
from Agent_Guru.reasoning.learning.online_learner import OnlineLearner  # noqa: E402
from Agent_Guru.reasoning.llm.generation import ollama_model  # noqa: E402
from Agent_Guru.reasoning.llm.timeouts import intent_timeout  # noqa: E402
from Agent_Guru.reasoning.models.intent import Entity, Intent, IntentType  # noqa: E402


@dataclass
class IntentEngineConfig:
    """Configuration for Intent Detection Engine.

    Attributes:
        patterns_file: Path to intent patterns YAML
        neural_config: Neural classifier configuration
        ner_config: NER extractor configuration
        llm_config: LLM fallback configuration
        enable_fast_path: Whether to use fast-path router
        enable_neural: Whether to use neural classifier
        enable_llm_fallback: Whether to use LLM fallback
        enable_online_learning: Whether to enable online learning
        feedback_db_path: Path to feedback database

    """

    patterns_file: str = str(Path(__file__).parent.parent / "data" / "intent_patterns.yaml")
    neural_config: ClassifierConfig | None = None
    ner_config: NERConfig | None = None
    llm_config: LLMFallbackConfig | None = None
    enable_fast_path: bool = True
    enable_neural: bool = True
    enable_llm_fallback: bool = True
    enable_online_learning: bool = True
    feedback_db_path: str = "Agent_Guru/reasoning/data/feedback.db"


@dataclass
class DetectionResult:
    """Result from intent detection.

    Attributes:
        intent: Detected intent with entities
        detection_method: Method used ("fast_path", "neural", "llm_fallback")
        latency_ms: Total detection time in milliseconds
        fast_path_attempted: Whether fast-path was attempted
        neural_attempted: Whether neural classifier was attempted
        llm_attempted: Whether LLM fallback was attempted
        confidence: Final confidence score

    """

    intent: Intent
    detection_method: str
    latency_ms: float
    fast_path_attempted: bool
    neural_attempted: bool
    llm_attempted: bool
    confidence: float


class IntentDetectionEngine:
    """Hybrid Intent Detection Engine with intelligent routing.

    Time Complexity: O(n) where n is input length
    Space Complexity: O(1) with caching

    Example:
        >>> engine = IntentDetectionEngine()
        >>> engine.initialize()
        >>> result = await engine.detect_intent_async("set timer for 5 minutes")
        >>> print(f"Intent: {result.intent.intent_type}")
        >>> print(f"Method: {result.detection_method}")
        >>> print(f"Latency: {result.latency_ms}ms")

    Routing Strategy:
        1. Fast-Path Router (80% coverage, <50ms)
        2. Neural Classifier (15% coverage, <50ms with GPU)
        3. LLM Fallback (5% coverage, <300ms)

    """

    def __init__(self, config: IntentEngineConfig | None = None) -> None:
        """Initialize Intent Detection Engine.

        Args:
            config: Engine configuration (uses defaults if None)

        """
        self.config = config or IntentEngineConfig(
            enable_neural=os.environ.get("AGENT_GURU_DISABLE_NEURAL_INTENT") != "1",
        )

        # Components (initialized lazily)
        self.fast_router: FastIntentRouter | None = None
        self.neural_classifier: NeuralIntentClassifier | None = None
        self.ner_extractor: NEREntityExtractor | None = None
        self.llm_fallback: LLMFallbackClassifier | None = None
        self.feedback_store: FeedbackStore | None = None
        self.online_learner: OnlineLearner | None = None

        # Strong references to fire-and-forget background tasks started by
        # record_feedback()/trigger_retraining() when a loop is already
        # running. asyncio only holds a WEAK reference to a running task, so
        # without this set a feedback write could be garbage-collected
        # mid-flight and silently never reach the store.
        self._background_tasks: set[asyncio.Task[Any]] = set()

        # Intent detection cache (5-minute TTL, 10000 entries)
        self.intent_cache = IntentDetectionCache(max_size=10000, ttl_seconds=300)

        # Metrics
        self.total_detections = 0
        self.fast_path_hits = 0
        self.neural_hits = 0
        self.llm_hits = 0
        self.total_latency_ms = 0.0

        # Initialization flag
        self._initialized = False
        # Optional models whose files are absent, said once by initialize().
        self._missing_models: list[str] = []

    def initialize(self) -> None:
        """Initialize all components.

        Raises:
            RuntimeError: If initialization fails

        """
        if self._initialized:
            return

        _logger.info("Initializing Intent Detection Engine...")

        if self.config.enable_fast_path:
            self._init_fast_router()

        if self.config.enable_neural:
            self._missing_models.clear()
            self._init_neural_classifier()
            self._init_ner_extractor()
            if self._missing_models:
                # One line, at info. Each missing model was its own WARNING
                # with "Please convert/train the model first", twice per start
                # (the engine is set up twice), though neither model is shipped
                # and nothing in the app turns them on: the fast-path rules and
                # the LLM classify every intent without them. Four warnings at
                # every start for an expected state taught the owner to skip
                # the warnings that do matter.
                _logger.info(
                    "Optional intent models not installed (%s) - the fast-path rules and the LLM "
                    "classify intents",
                    ", ".join(self._missing_models),
                )

        if self.config.enable_llm_fallback:
            self._init_llm_fallback()

        if self.config.enable_online_learning:
            self._init_online_learning()

        self._initialized = True
        _logger.info("Intent Detection Engine ready")

    # ------------------------------------------------------------------
    # Component initializers (extracted for complexity reduction)
    # ------------------------------------------------------------------

    def _init_fast_router(self) -> None:
        """Initialize the fast-path intent router."""
        self.fast_router = FastIntentRouter()
        patterns_path = Path(self.config.patterns_file)
        if patterns_path.exists():
            self.fast_router.load_patterns(self.config.patterns_file)
            _logger.info(
                "Fast-Path Router initialized (%d patterns)",
                len(self.fast_router._patterns),
            )
        else:
            _logger.warning(
                "Patterns file not found: %s - Fast-Path Router disabled",
                self.config.patterns_file,
            )
            self.fast_router = None

    def _init_neural_classifier(self) -> None:
        """Initialize the neural intent classifier."""
        try:
            neural_config = self.config.neural_config or ClassifierConfig()
            self.neural_classifier = NeuralIntentClassifier(neural_config)
            self.neural_classifier.load_model()
            _logger.info("Neural Classifier initialized")
        except FileNotFoundError as e:
            # Not installed when the model file itself is absent: reported once
            # by initialize(). A model file with its tokenizer or label file
            # missing is a broken install and still warns.
            self.neural_classifier = None
            if Path((self.config.neural_config or ClassifierConfig()).model_path).exists():
                _logger.warning("Neural Classifier initialization failed: %s - disabled", e)
            else:
                self._missing_models.append("neural intent classifier")
        except Exception as e:
            _logger.warning("Neural Classifier initialization failed: %s - disabled", e)
            self.neural_classifier = None

    def _init_ner_extractor(self) -> None:
        """Initialize the NER entity extractor."""
        try:
            ner_config = self.config.ner_config or NERConfig()
            self.ner_extractor = NEREntityExtractor(ner_config)
            self.ner_extractor.load_model()
            _logger.info("NER Extractor initialized")
        except FileNotFoundError as e:
            self.ner_extractor = None
            if Path((self.config.ner_config or NERConfig()).model_path).exists():
                _logger.warning("NER Extractor initialization failed: %s - disabled", e)
            else:
                self._missing_models.append("NER entity extractor")
        except Exception as e:
            _logger.warning("NER Extractor initialization failed: %s - disabled", e)
            self.ner_extractor = None

    def _init_llm_fallback(self) -> None:
        """Initialize LLM fallback classifier (cloud APIs or Ollama)."""
        try:
            import os

            def _valid_key(k: str | None) -> bool:
                return bool(k and k.strip() and "your-" not in k.lower() and len(k) > 8)

            deepseek_key = (
                os.environ.get("DEEPSEEK_API_KEY")
                if _valid_key(os.environ.get("DEEPSEEK_API_KEY"))
                else None
            )
            gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            gemini_key = gemini_key if _valid_key(gemini_key) else None
            openai_key = (
                os.environ.get("OPENAI_API_KEY")
                if _valid_key(os.environ.get("OPENAI_API_KEY"))
                else None
            )

            llm_config = self._select_llm_provider(deepseek_key, openai_key, gemini_key)
            self.llm_fallback = LLMFallbackClassifier(llm_config)

        except Exception as e:
            _logger.warning("LLM Fallback initialization failed: %s - disabled", e)
            self.llm_fallback = None

    @staticmethod
    def _select_llm_provider(
        deepseek_key: str | None,
        openai_key: str | None,
        gemini_key: str | None,
    ) -> "LLMFallbackConfig":
        """Select the best available LLM provider."""
        if deepseek_key:
            if gemini_key:
                _logger.info("LLM Fallback: DeepSeek PRIMARY + Gemini BACKUP (MULTI-API)")
            else:
                _logger.info("LLM Fallback: DeepSeek API (FAST)")
            return LLMFallbackConfig(
                provider="openai",
                # DeepSeek's current documentation names deepseek-flash and does
                # not mention deepseek-chat, the name used here before.
                # AGENT_GURU_DEEPSEEK_MODEL overrides it.
                model=os.environ.get("AGENT_GURU_DEEPSEEK_MODEL", "").strip() or "deepseek-flash",
                api_key=deepseek_key,
                # DeepSeek speaks the OpenAI protocol at its own address.
                # Without this the key went to api.openai.com and every
                # fallback classification was refused.
                base_url="https://api.deepseek.com",
                timeout_ms=2000.0,
            )

        if openai_key:
            _logger.info("LLM Fallback: OpenAI API (FAST)")
            # gpt-4-turbo-preview, the model named here before, was shut down
            # by OpenAI on 2026-03-26, so every OpenAI fallback call failed.
            # gpt-4o has no announced shutdown; AGENT_GURU_OPENAI_MODEL
            # overrides it when that changes.
            return LLMFallbackConfig(
                provider="openai",
                model=os.environ.get("AGENT_GURU_OPENAI_MODEL", "").strip() or "gpt-4o",
                api_key=openai_key,
                timeout_ms=2000.0,
            )

        # Fallback to Ollama (slow but free)
        # Did not strip OLLAMA_MODEL, unlike every other client, so a blank
        # value asked Ollama for the model "" and every fallback failed.
        model = ollama_model()
        if gemini_key:
            _logger.info(
                "LLM Fallback: Ollama (GEMINI_API_KEY set but Gemini provider "
                "not supported in this classifier - using Ollama). "
                "Set DEEPSEEK_API_KEY for fast cloud intent classification.",
            )
        else:
            _logger.warning(
                "LLM Fallback: Ollama (%s) - may be slow on CPU. "
                "Set DEEPSEEK_API_KEY for fast cloud responses.",
                model,
            )
        return LLMFallbackConfig(
            provider="ollama",
            ollama_host=os.environ.get("AGENT_GURU_OLLAMA_HOST", "127.0.0.1"),
            model=model,
            timeout_ms=(
                intent_timeout() * 1000
                if os.environ.get("AGENT_GURU_INTENT_TIMEOUT_SECONDS")
                else 45000.0
            ),
        )

    def _init_online_learning(self) -> None:
        """Initialize online learning components."""
        try:
            self.feedback_store = FeedbackStore(self.config.feedback_db_path)
            self.online_learner = OnlineLearner(
                model_version="v1.0",
                db_path=self.config.feedback_db_path,
            )
            _logger.info("Online Learning initialized")
        except Exception as e:
            _logger.warning("Online Learning initialization failed: %s - disabled", e)
            self.feedback_store = None
            self.online_learner = None

    async def detect_intent_async(
        self,
        text: str,
        context: dict[str, Any] | None = None,
        user_id: str | None = None,
    ) -> DetectionResult:
        """Detect intent asynchronously with hybrid routing.

        Time Complexity: O(n) where n is input length
        Space Complexity: O(1)

        Args:
            text: Input text to classify
            context: Optional conversation context
            user_id: Optional user ID for personalization

        Returns:
            Detection result with intent and metadata

        Raises:
            RuntimeError: If engine not initialized

        """
        if not self._initialized:
            msg = "Engine not initialized. Call initialize() first."
            raise RuntimeError(msg)

        start_time = time.perf_counter()

        # Check cache first (O(1) lookup, <1ms overhead)
        cached_intent = self.intent_cache.get(text, context)
        if cached_intent:
            latency_ms = (time.perf_counter() - start_time) * 1000
            self._update_metrics("cache", latency_ms)

            return DetectionResult(
                intent=cached_intent,
                detection_method=cached_intent.detection_method,  # Use original detection method
                latency_ms=latency_ms,
                fast_path_attempted=False,
                neural_attempted=False,
                llm_attempted=False,
                confidence=cached_intent.confidence,
            )

        # Track which methods were attempted
        fast_path_attempted = False
        neural_attempted = False
        llm_attempted = False

        # Step 1: Try Fast-Path Router
        if self.fast_router:
            fast_path_attempted = True
            match = self.fast_router.match(text)
            if match is None and text.rstrip().endswith("?"):
                # A question mark can be part of a tool argument. Only retry
                # the read-only clock intents without it.
                question = self.fast_router.match(text.rstrip().removesuffix("?"))
                if question and question.intent_type in {"query_time", "query_date"}:
                    match = question

            if match and match.confidence >= 0.95:
                # Fast-path success!
                intent = self._create_intent_from_fast_path(match, text)
                latency_ms = (time.perf_counter() - start_time) * 1000

                # Cache the result
                self.intent_cache.set(text, context, intent)

                self._update_metrics("fast_path", latency_ms)

                return DetectionResult(
                    intent=intent,
                    detection_method="rule",  # Match Intent.detection_method (fast-path uses rule-based)
                    latency_ms=latency_ms,
                    fast_path_attempted=True,
                    neural_attempted=False,
                    llm_attempted=False,
                    confidence=match.confidence,
                )

        # Step 2: Try Neural Classifier
        if self.neural_classifier:
            neural_attempted = True
            neural_result = await asyncio.get_running_loop().run_in_executor(
                None,
                self.neural_classifier.classify,
                text,
            )

            # Check if confidence is high enough
            if neural_result.confidence >= 0.8:
                # Neural classifier success!
                # Extract entities using NER
                entities = {}
                if self.ner_extractor:
                    ner_result = self.ner_extractor.extract(text)
                    # Convert list of entities to dict keyed by entity_type
                    entities = {entity.entity_type: entity for entity in ner_result.entities}

                intent = self._create_intent_from_neural(neural_result, text, entities)
                latency_ms = (time.perf_counter() - start_time) * 1000

                # Cache the result
                self.intent_cache.set(text, context, intent)

                self._update_metrics("neural", latency_ms)

                return DetectionResult(
                    intent=intent,
                    detection_method="neural",
                    latency_ms=latency_ms,
                    fast_path_attempted=fast_path_attempted,
                    neural_attempted=True,
                    llm_attempted=False,
                    confidence=neural_result.confidence,
                )

        # Step 3: Try LLM Fallback
        if self.llm_fallback:
            llm_attempted = True
            llm_result = await self.llm_fallback.classify_async(text, context)

            intent = self._create_intent_from_llm(llm_result, text)
            latency_ms = (time.perf_counter() - start_time) * 1000

            # Cache the result
            self.intent_cache.set(text, context, intent)

            self._update_metrics("llm_fallback", latency_ms)

            return DetectionResult(
                intent=intent,
                detection_method="llm",  # Use 'llm' to match Intent.detection_method
                latency_ms=latency_ms,
                fast_path_attempted=fast_path_attempted,
                neural_attempted=neural_attempted,
                llm_attempted=True,
                confidence=llm_result.confidence,
            )

        # Fallback: Return UNKNOWN intent
        intent = Intent(
            intent_type="unknown",
            entities={},
            confidence=0.0,
            requires_reasoning=False,
            original_input=text,
            detection_method="rule",  # Use 'rule' as fallback method
        )

        latency_ms = (time.perf_counter() - start_time) * 1000

        # Don't cache unknown intents
        return DetectionResult(
            intent=intent,
            detection_method="rule",  # Match Intent.detection_method
            latency_ms=latency_ms,
            fast_path_attempted=fast_path_attempted,
            neural_attempted=neural_attempted,
            llm_attempted=llm_attempted,
            confidence=0.0,
        )

    def detect_intent(
        self,
        text: str,
        context: dict[str, Any] | None = None,
        user_id: str | None = None,
    ) -> DetectionResult:
        """Detect intent synchronously (wrapper for async method).

        Args:
            text: Input text to classify
            context: Optional conversation context
            user_id: Optional user ID for personalization

        Returns:
            Detection result with intent and metadata

        """
        # BUG FIX: this used to raise RuntimeError unconditionally, from BOTH
        # sync and async callers, making the synchronous entry point of the
        # intent engine completely unusable.
        #
        # The old code raised its own RuntimeError("detect_intent() called
        # from inside a running event loop...") inside the `try`, then caught
        # RuntimeError and re-raised if `"running event loop" in str(exc)`.
        # But the exception asyncio.get_running_loop() raises when there is NO
        # loop reads "no running event loop" - which also contains the
        # substring "running event loop". So the guard matched both cases and
        # the asyncio.run() branch below it could never execute.
        #
        # get_running_loop() raises exactly when there is no running loop, so
        # no message inspection is needed at all.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No running loop - safe to drive the coroutine ourselves.
            return asyncio.run(self.detect_intent_async(text, context, user_id))

        # Already inside a running loop: asyncio.run() would raise
        # "cannot be called from a running event loop", and blocking on the
        # coroutine would deadlock the caller's loop.
        msg = (
            "detect_intent() called from inside a running event loop. "
            "Use 'await detect_intent_async()' instead."
        )
        raise RuntimeError(msg)

    # Mapping from pattern-file intent strings → valid IntentType enum values.
    # Pattern files may use fine-grained labels (e.g. "device_off") that don't
    # exist in the IntentType enum.  We normalise them here so Pydantic never
    # sees an invalid value.
    _PATTERN_INTENT_MAP: dict[str, str] = {
        # Smart-home device control
        "device_on": "control_device",
        "device_off": "control_device",
        "device_dim": "control_device",
        "device_brighten": "control_device",
        # Media / volume
        "pause_music": "pause_media",
        "stop_music": "stop_media",
        "volume_up": "system_command",
        "volume_down": "system_command",
        # Navigation
        "navigate": "get_directions",
        # Calendar
        "query_calendar": "get_calendar_events",
        # Alarm
        "cancel_alarm": "cancel_timer",
        # Meta / help
        "help": "help_request",
        "capabilities": "help_request",
        "cancel": "cancellation",
        "stop": "cancellation",
    }

    def _create_intent_from_fast_path(self, match: PatternMatch, text: str) -> Intent:
        """Create Intent object from fast-path match.

        Normalises the raw pattern intent string to a valid IntentType enum
        value using _PATTERN_INTENT_MAP before constructing the Intent so that
        Pydantic validation never fails on fine-grained pattern labels.

        Args:
            match: Pattern match result
            text: Original input text

        Returns:
            Intent object

        """
        # Normalise pattern intent string → valid IntentType value
        intent_type_str = self._PATTERN_INTENT_MAP.get(match.intent_type, match.intent_type)

        # If the (possibly mapped) string is still not a valid enum value,
        # fall back to "unknown" so we never raise a ValidationError.
        try:
            IntentType(intent_type_str)
        except ValueError:
            intent_type_str = "unknown"

        return Intent(
            intent_type=intent_type_str,
            entities=match.entities,
            confidence=match.confidence,
            requires_reasoning=False,  # Fast-path intents are simple
            original_input=text,
            detection_method="rule",  # Fast-path uses rule-based matching
        )

    def _create_intent_from_neural(
        self,
        result: ClassificationResult,
        text: str,
        entities: dict[str, Entity],
    ) -> Intent:
        """Create Intent object from neural classifier result.

        Args:
            result: Neural classification result
            text: Original input text
            entities: Extracted entities from NER

        Returns:
            Intent object

        """
        # Determine if reasoning is required based on intent type
        requires_reasoning = self._requires_reasoning(result.intent_type)

        # Convert alternative_intents from list of (str, float) to list of (IntentType, float)
        alternative_intents = []
        for alt_intent, conf in result.alternative_intents:
            try:
                # Convert string to IntentType enum
                intent_enum = IntentType(alt_intent)
                alternative_intents.append((intent_enum, conf))
            except ValueError:
                # Skip invalid intent types that are not in the enum
                # This is expected as neural classifier may return intents not in our enum
                continue

        return Intent(
            intent_type=result.intent_type,  # Pydantic will convert string to IntentType
            entities=entities,
            confidence=result.confidence,
            requires_reasoning=requires_reasoning,
            original_input=text,
            detection_method="neural",
            alternative_intents=alternative_intents,
        )

    def _create_intent_from_llm(self, result: LLMClassificationResult, text: str) -> Intent:
        """Create Intent object from LLM fallback result.

        Args:
            result: LLM classification result
            text: Original input text

        Returns:
            Intent object

        """
        # Determine if reasoning is required
        requires_reasoning = self._requires_reasoning(result.intent_type)

        return Intent(
            intent_type=result.intent_type,
            entities=result.entities,
            confidence=result.confidence,
            requires_reasoning=requires_reasoning,
            original_input=text,
            detection_method="llm",  # LLM fallback uses llm method
        )

    def _requires_reasoning(self, intent_type: str) -> bool:
        """Determine if intent requires LLM reasoning.

        Args:
            intent_type: Intent type

        Returns:
            True if reasoning required, False otherwise

        """
        # Simple intents that don't require reasoning
        simple_intents = {
            "set_timer",
            "set_alarm",
            "query_time",
            "query_date",
            "play_music",
            "pause_media",
            "stop_media",
            "next_track",
            "previous_track",
            "volume_up",
            "volume_down",
            "cancel_timer",
            "cancel_alarm",
        }

        return intent_type not in simple_intents

    def record_feedback(
        self,
        text: str,
        predicted_intent: str,
        correct_intent: str,
        user_id: str | None = None,
    ) -> None:
        """Record user feedback for online learning.

        Args:
            text: Original input text
            predicted_intent: Intent predicted by engine
            correct_intent: Correct intent (from user feedback)
            user_id: Optional user ID

        """
        if self.feedback_store and user_id:
            import uuid

            from Agent_Guru.reasoning.models.feedback import FeedbackType, IntentFeedback

            feedback = IntentFeedback(
                feedback_id=str(uuid.uuid4()),
                user_id=user_id,
                original_input=text,
                predicted_intent=predicted_intent,
                predicted_entities={},
                predicted_confidence=0.0,
                correct_intent=correct_intent,
                feedback_type=FeedbackType.INTENT_CORRECTION,
                model_version="v1.0",
            )
            self._run_or_schedule(
                self.feedback_store.store_feedback(feedback),
                "store_feedback",
            )

    def _run_or_schedule(self, coro: Any, label: str) -> Any:
        """Drive `coro` to completion, or schedule it on the running loop.

        Sync callers get the result. Callers already inside a loop get a
        scheduled task instead, because blocking on the coroutine there would
        deadlock their loop.

        The scheduled task is kept in ``self._background_tasks`` (asyncio only
        keeps a weak reference to it) and its exception is logged when it
        finishes - previously it was discarded, so a failing feedback write
        vanished without a trace.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)

        task = loop.create_task(coro)
        self._background_tasks.add(task)

        def _done(finished: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(finished)
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                _logger.error("Background %s task failed: %s", label, exc, exc_info=exc)

        task.add_done_callback(_done)
        return task

    def trigger_retraining(self) -> None:
        """Trigger model retraining with collected feedback.

        This should be called periodically (e.g., weekly) to update models
        based on user feedback.
        """
        if self.online_learner:
            outcome = self._run_or_schedule(
                self.online_learner.should_retrain(),
                "should_retrain",
            )
            # OnlineLearner.should_retrain() returns (should_retrain, reason).
            # The result used to be dropped on the floor in BOTH branches, so
            # this method did its work and then threw the answer away. Actual
            # retraining is an offline job
            # (Agent_Guru/reasoning/scripts/train_intent_classifier.py), so
            # recording the decision is what this method can honestly do.
            if isinstance(outcome, tuple):
                should_retrain, reason = outcome
                if should_retrain:
                    _logger.warning("Retraining recommended: %s", reason)
                else:
                    _logger.info("Retraining not required: %s", reason)

    def _update_metrics(self, method: str, latency_ms: float) -> None:
        """Update detection metrics.

        Args:
            method: Detection method used
            latency_ms: Detection latency

        """
        self.total_detections += 1
        self.total_latency_ms += latency_ms

        if method == "fast_path":
            self.fast_path_hits += 1
        elif method == "neural":
            self.neural_hits += 1
        elif method == "llm_fallback":
            self.llm_hits += 1

    def get_metrics(self) -> dict[str, Any]:
        """Get detection metrics.

        Returns:
            Dictionary with metrics

        """
        if self.total_detections == 0:
            return {
                "total_detections": 0,
                "average_latency_ms": 0.0,
                "fast_path_percent": 0.0,
                "neural_percent": 0.0,
                "llm_percent": 0.0,
                "intent_cache": self.intent_cache.get_stats(),
            }

        metrics = {
            "total_detections": self.total_detections,
            "average_latency_ms": self.total_latency_ms / self.total_detections,
            "fast_path_hits": self.fast_path_hits,
            "neural_hits": self.neural_hits,
            "llm_hits": self.llm_hits,
            "fast_path_percent": (self.fast_path_hits / self.total_detections) * 100,
            "neural_percent": (self.neural_hits / self.total_detections) * 100,
            "llm_percent": (self.llm_hits / self.total_detections) * 100,
            "intent_cache": self.intent_cache.get_stats(),
        }

        # Add component metrics
        if self.fast_router:
            metrics["fast_router"] = self.fast_router.get_metrics()
        if self.neural_classifier:
            metrics["neural_classifier"] = self.neural_classifier.get_metrics()
        if self.llm_fallback:
            metrics["llm_fallback"] = self.llm_fallback.get_metrics()

        return metrics

    def get_routing_stats(self) -> dict[str, Any]:
        """Get routing statistics for monitoring.

        Returns:
            Dictionary with routing statistics

        """
        if self.total_detections == 0:
            return {
                "total_detections": 0,
                "routing_distribution": {},
                "target_fast_path_percent": 80.0,
                "actual_fast_path_percent": 0.0,
                "performance_vs_target": "N/A",
            }

        fast_path_percent = (self.fast_path_hits / self.total_detections) * 100
        target_percent = 80.0

        return {
            "total_detections": self.total_detections,
            "routing_distribution": {
                "fast_path": self.fast_path_hits,
                "neural": self.neural_hits,
                "llm_fallback": self.llm_hits,
            },
            "target_fast_path_percent": target_percent,
            "actual_fast_path_percent": fast_path_percent,
            "performance_vs_target": (
                "✓ Meeting target"
                if fast_path_percent >= target_percent
                else f"⚠ Below target ({fast_path_percent:.1f}% vs {target_percent}%)"
            ),
        }

    def invalidate_cache_by_context(self, context: dict[str, Any]) -> int:
        """Invalidate cache entries for a specific context.

        This should be called when conversation context changes significantly
        (e.g., new conversation started, context reset).

        Args:
            context: Context to invalidate

        Returns:
            Number of entries invalidated

        """
        return self.intent_cache.invalidate_by_context(context)

    def clear_cache(self) -> None:
        """Clear all cached intent detection results."""
        self.intent_cache.clear()
