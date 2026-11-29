"""Load, validate, and fail over prior bundles for the seat-telemetry pipeline.

This module is the single seam between "bytes on disk" and a validated
:class:`PriorBundle`. Downstream code never reads files; it receives a bundle.
That keeps the generator pure, makes tests able to inject a bundle directly, and
confines every schema-version and integrity decision to one place.

Failure policy is deliberately asymmetric. ``strict=False`` returns bootstrap
defaults so notebooks and unit tests stay runnable. ``strict=True`` — used by the
Cloud Run extraction job and the Vertex training job — raises instead, because a
training run that silently falls back to unmeasured priors is indistinguishable
from a healthy one in its own metrics.
"""

from __future__ import annotations

import json
from enum import StrEnum
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.priors.schema import (
    BOOTSTRAP_KIND,
    PRIORS_SCHEMA_VERSION,
    PriorBundle,
)

logger = get_logger(__name__)

DEFAULT_PRIORS_FILENAME = "v1.json"


class PriorFailure(StrEnum):
    """Machine-readable reason a prior bundle could not be used."""

    MISSING = "missing_file"
    INVALID_PARAMS = "invalid_parameters"
    UNSUPPORTED_SCHEMA = "unsupported_schema_version"
    CORRUPTED_JSON = "corrupted_json"
    IO_ERROR = "io_error"


class PriorBundleError(RuntimeError):
    """Raised under ``strict=True`` when priors cannot be loaded or validated."""

    def __init__(self, reason: PriorFailure, detail: str) -> None:
        """Store the failure reason alongside the human-readable detail."""
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason.value}: {detail}")


def default_priors_path() -> Path:
    """Return the packaged priors path, resolved for wheels as well as checkouts."""
    return Path(str(files("zellovest_workers.ml.priors").joinpath(DEFAULT_PRIORS_FILENAME)))


def _summarise(exc: ValidationError) -> str:
    """Render a compact, log-friendly description of a pydantic validation error."""
    parts = [
        f"{'.'.join(str(item) for item in error['loc']) or '<root>'}: {error['msg']}"
        for error in exc.errors()[:5]
    ]
    return "; ".join(parts)


@cache
def _load_cached(path: Path, mtime_ns: int) -> PriorBundle:
    """Parse and validate one bundle, caching on path and modification time."""
    payload: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise PriorBundleError(PriorFailure.CORRUPTED_JSON, "priors document must be a JSON object")
    version = payload.get("schema_version")
    if type(version) is not int or version != PRIORS_SCHEMA_VERSION:
        raise PriorBundleError(
            PriorFailure.UNSUPPORTED_SCHEMA,
            f"document declares schema_version {version!r}, code expects {PRIORS_SCHEMA_VERSION}",
        )
    return cast(PriorBundle, PriorBundle.model_validate(payload))


def _fail(reason: PriorFailure, detail: str, *, strict: bool) -> PriorBundle:
    """Raise under strict mode, otherwise log the failure and return defaults."""
    if strict:
        logger.error("priors_load_failed", reason=reason.value, error=detail, strict=True)
        raise PriorBundleError(reason, detail)
    logger.error("priors_load_failed", reason=reason.value, error=detail, strict=False)
    return PriorBundle.defaults()


def load_priors(path: Path | None = None, *, strict: bool = False) -> PriorBundle:
    """Load and validate a prior bundle, applying the documented failure matrix.

    Args:
        path: Explicit bundle path. Defaults to the packaged ``v1.json``.
        strict: When ``True`` every failure mode raises :class:`PriorBundleError`
            instead of returning bootstrap defaults.

    Returns:
        A validated bundle, either the one on disk or :meth:`PriorBundle.defaults`.

    Raises:
        PriorBundleError: Only when ``strict`` is ``True`` and loading fails.
    """
    resolved = path or default_priors_path()
    try:
        # stat() is inside the try block on purpose: an unreadable parent
        # directory raises OSError here, not at read time.
        bundle = _load_cached(resolved, resolved.stat().st_mtime_ns)
    except FileNotFoundError as exc:
        # FileNotFoundError subclasses OSError, so it must be caught first.
        return _fail(PriorFailure.MISSING, str(exc), strict=strict)
    except json.JSONDecodeError as exc:
        return _fail(PriorFailure.CORRUPTED_JSON, str(exc), strict=strict)
    except UnicodeError as exc:
        return _fail(PriorFailure.CORRUPTED_JSON, str(exc), strict=strict)
    except PriorBundleError as exc:
        return _fail(exc.reason, exc.detail, strict=strict)
    except ValidationError as exc:
        return _fail(PriorFailure.INVALID_PARAMS, _summarise(exc), strict=strict)
    except OSError as exc:
        return _fail(PriorFailure.IO_ERROR, str(exc), strict=strict)

    logger.info(
        "priors_loaded",
        path=str(resolved),
        sha256=bundle.sha256(),
        kind=bundle.provenance_kind,
    )
    if bundle.provenance_kind == BOOTSTRAP_KIND:
        logger.warning(
            "priors_are_bootstrap_defaults",
            path=str(resolved),
            remediation="run zellovest_workers.ml.priors.extract and republish the bundle",
        )
    return bundle


def clear_priors_cache() -> None:
    """Drop the cached parse so tests and hot-reloads observe rewritten files."""
    _load_cached.cache_clear()
