"""wt-registry: Explicit function registry with JSON schema generation."""

from wt_registry.decorator import register
from wt_registry.registry import get_registry
from wt_registry.validation import ValidatePartial

__all__ = ["ValidatePartial", "get_registry", "register"]
