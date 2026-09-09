"""Model resolution hooks for SYS-100: enforce live model resolution in Hermes gateway.

This module provides:
1. Live model resolution with <15min cache freshness
2. Lane-best model selection for unknown slugs
3. Error recovery and auto-substitution
4. Substitution logging/audit trail

See: https://linear.app/verbaflow/issue/SYS-100
"""

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Live resolution cache - 15 minute freshness requirement
_LIVE_CACHE: Dict[str, Any] = {}
_LIVE_CACHE_TIME: float = 0
_LIVE_CACHE_TTL = 900  # 15 minutes in seconds


# Lane-best model selection by workflow class
# Deterministic: cheapest reliable models
# Probabilistic: newest frontier models
LANE_BEST_MODELS: Dict[str, Dict[str, Any]] = {
    "deterministic": {
        "opencode-go": "opencode-go/mimo-v2.5-pro",
        "openrouter": "z-ai/glm-5.3-flash",
        "deepseek": "deepseek-v4-flash",
    },
    "probabilistic": {
        "opencode-go": "opencode-go/mimo-v2.5-pro",
        "openrouter": "openai/gpt-5.6-luna",  # Example frontier model
        "deepseek": "deepseek-v4-pro",
    },
    "vision": {
        "openrouter": "z-ai/glm-5.3-flash",  # Has vision
        "opencode-go": "opencode-go/mimo-v2.5-pro",
    },
    "tool-calling": {
        "openrouter": "z-ai/glm-5.3-flash",
        "opencode-go": "opencode-go/mimo-v2.5-pro",
    },
}


def _fetch_live_models_registry() -> Dict[str, Any]:
    """Force a fresh fetch of the models.dev registry.
    
    This bypasses the normal cache to get fresh data (<15min).
    Returns empty dict on failure.
    """
    try:
        from .models_dev import fetch_models_dev
        
        # Force refresh to get fresh data
        registry = fetch_models_dev(force_refresh=True)
        return registry if isinstance(registry, dict) else {}
    except Exception as e:
        logger.warning("Failed to fetch live models registry: %s", e)
        return {}


def resolve_model_live(model_slug: str, provider: str,
                        force_refresh: bool = False) -> Tuple[str, str]:
    """Resolve a model slug against the live models.dev registry.
    
    Args:
        model_slug: The requested model identifier (e.g. "z-ai/glm-5.3-flash")
        provider: The provider name (e.g. "openrouter", "opencode-go")
        force_refresh: If True, bypass the live cache and force a fresh fetch
        
    Returns:
        Tuple of (resolved_slug, substitution_reason)
        - resolved_slug: The model to use (original or substituted)
        - substitution_reason: Empty if original, or description of substitution
        
    The resolution checks:
    1. Fresh models.dev registry (<15min cache)
    2. If model not found, picks lane-best model by workflow class
    3. Returns substitution reason when model is changed
    """
    global _LIVE_CACHE, _LIVE_CACHE_TIME
    
    # Check if we need fresh data
    cache_age = time.time() - _LIVE_CACHE_TIME if _LIVE_CACHE_TIME else float('inf')
    needs_fresh = force_refresh or cache_age > _LIVE_CACHE_TTL
    
    if needs_fresh:
        # Fetch fresh registry
        _LIVE_CACHE = _fetch_live_models_registry()
        _LIVE_CACHE_TIME = time.time()
    
    # Normalize provider name for lookup
    hermes_provider = provider.strip()
    
    # Try to find the model in registry
    model_found = False
    
    if _LIVE_CACHE and hermes_provider in _LIVE_CACHE:
        provider_data = _LIVE_CACHE[hermes_provider]
        if isinstance(provider_data, dict) and 'models' in provider_data:
            models = provider_data['models']
            if isinstance(models, dict):
                # Check exact match
                if model_slug in models:
                    model_found = True
                # Check case-insensitive match
                elif not model_found:
                    for mid in models:
                        if mid.lower() == model_slug.lower():
                            model_slug = mid
                            model_found = True
                            break
    
    if model_found:
        return model_slug, ""
    
    # Model not found - substitute with lane-best
    workflow_class = _classify_workflow(model_slug, provider)
    lane_best = LANE_BEST_MODELS.get(workflow_class, {}).get(hermes_provider)
    
    if lane_best:
        reason = f"Unknown model '{model_slug}' substituted with lane-best '{lane_best}' for {workflow_class} workflow"
        logger.info("Model substitution: %s", reason)
        return lane_best, reason
    
    # Fall back to original if no substitute found
    return model_slug, ""


def _classify_workflow(model_slug: str, provider: str) -> str:
    """Classify the workflow type based on model/provider hints.
    
    Returns:
        'deterministic', 'probabilistic', 'vision', or 'tool-calling'
    """
    slug_lower = model_slug.lower()
    
    # Check for vision models
    if any(term in slug_lower for term in ['vision', 'image', 'multimodal']):
        return 'vision'
    
    # Check for tool-calling models
    if any(term in slug_lower for term in ['tool', 'function', 'function-calling']):
        return 'tool-calling'
    
    # Default to deterministic for API/structured work
    return 'deterministic'


def record_substitution(session_id: str, original_model: str,
                        substituted_model: str, reason: str) -> None:
    """Record a model substitution for audit trail.
    
    This logs the substitution to the gateway log and can be used
    for debugging and compliance.
    """
    logger.info(
        "SUBSTITUTION session=%s: %s -> %s | %s",
        session_id, original_model, substituted_model, reason
    )


def get_model_context_length(model_slug: str, provider: str) -> int:
    """Get context length for a model from the live registry.
    
    Falls back to safe default if model not found.
    """
    try:
        from .models_dev import lookup_models_dev_context as _get_ctx
        ctx = _get_ctx(provider, model_slug)
        return ctx if ctx else 200000
    except Exception:
        return 200000  # Safe default


def is_model_known(model_slug: str, provider: str,
                    force_refresh: bool = False) -> bool:
    """Check if a model is known in the live registry.
    
    Returns:
        True if the model is found, False if unknown (needs substitution)
    """
    resolved, _ = resolve_model_live(model_slug, provider, force_refresh)
    return resolved == model_slug
