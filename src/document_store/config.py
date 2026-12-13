"""Configuration loading for case-dms.

Settings are read from config.toml. Secrets are read from environment
variables only and are never written to the configuration file.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("config/config.toml")


class ConfigError(RuntimeError):
    """Raised when configuration is missing or malformed."""


@dataclass(frozen=True)
class Paths:
    project_dir: Path
    database: Path
    originals: Path
    cache: Path
    logs: Path


@dataclass(frozen=True)
class Models:
    embedding: str
    embedding_dimensions: int
    extraction: str
    generation: str


@dataclass(frozen=True)
class EmbeddingModel:
    """An embedding model and the text prefixes it expects.

    Some models are trained with task prefixes (nomic-embed-text:
    "search_document: " and "search_query: "). The document prefix is put
    before chunk text at embedding time and the query prefix before the
    query at search time. A model with no prefixes gets unchanged text.
    """

    name: str
    dimensions: int
    document_prefix: str = ""
    query_prefix: str = ""


@dataclass(frozen=True)
class Settings:
    paths: Paths
    gateway: GatewayConfig
    models: Models
    chunk_max_chars: int
    chunk_overlap_chars: int
    ocr_confidence_threshold: float
    ocr_min_text_chars: int
    ocr_dpi: int
    classification: ClassificationConfig
    routing: RoutingConfig
    # Per-model entries from [embedding_models."<name>"], keyed by model name.
    embedding_models: dict[str, EmbeddingModel] = field(default_factory=dict)

    def embedding_model(self, name: str | None = None) -> EmbeddingModel:
        """Settings for an embedding model; the active one (models.embedding) by default.

        Raises:
            ConfigError: if a model other than the active one has no entry
                giving its dimensions.
        """
        name = name or self.models.embedding
        entry = self.embedding_models.get(name)
        if entry is not None:
            return entry
        if name == self.models.embedding:
            return EmbeddingModel(name=name, dimensions=self.models.embedding_dimensions)
        raise ConfigError(
            f'embedding model {name} has no [embedding_models."{name}"] entry giving its dimensions'
        )


def _embedding_models(raw: dict, models: Models) -> dict[str, EmbeddingModel]:
    """Parse [embedding_models."<name>"] tables.

    The active model's dimensions default to models.embedding_dimensions and
    must agree with it when given.
    """
    if not isinstance(raw, dict):
        raise ConfigError("embedding_models must be a table of model tables")
    result: dict[str, EmbeddingModel] = {}
    for name, entry in raw.items():
        if not isinstance(entry, dict):
            raise ConfigError(f'embedding_models."{name}" must be a table')
        unknown = set(entry) - {"dimensions", "document_prefix", "query_prefix"}
        if unknown:
            raise ConfigError(
                f'embedding_models."{name}": unknown key(s): {", ".join(sorted(unknown))}'
            )
        dimensions = entry.get("dimensions")
        if name == models.embedding:
            if dimensions is None:
                dimensions = models.embedding_dimensions
            elif dimensions != models.embedding_dimensions:
                raise ConfigError(
                    f'embedding_models."{name}".dimensions ({dimensions}) differs from '
                    f"models.embedding_dimensions ({models.embedding_dimensions})"
                )
        if isinstance(dimensions, bool) or not isinstance(dimensions, int) or dimensions < 1:
            raise ConfigError(f'embedding_models."{name}".dimensions must be a positive integer')
        prefixes = {}
        for key in ("document_prefix", "query_prefix"):
            value = entry.get(key, "")
            if not isinstance(value, str):
                raise ConfigError(f'embedding_models."{name}".{key} must be a string')
            prefixes[key] = value
        result[name] = EmbeddingModel(name=name, dimensions=dimensions, **prefixes)
    return result


def load_settings(path: Path = DEFAULT_CONFIG_PATH) -> Settings:
    """Load settings from a TOML file and environment variables.

    Raises:
        ConfigError: if the file is missing, malformed, or a required
            environment variable is not set.
    """
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")

    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Malformed configuration file {path}: {exc}") from exc

    try:
        paths_raw = raw["paths"]
        gateway_raw = raw["gateway"]
        models_raw = raw["models"]
        chunking_raw = raw["chunking"]
        ocr_raw = raw["ocr"]
        classification_raw = raw["classification"]
    except KeyError as exc:
        raise ConfigError(f"Missing configuration section: {exc.args[0]}") from exc

    api_key = os.environ.get("LLM_GATEWAY_KEY", "")
    if not api_key:
        raise ConfigError("LLM_GATEWAY_KEY environment variable is not set")

    project_dir = Path(paths_raw["project_dir"]).resolve()

    classification = ClassificationConfig(
        rules=tuple(
            ClassificationRule(doc_class=r["doc_class"], pattern=r["pattern"])
            for r in classification_raw.get("rules", [])
        ),
        default_doc_class=classification_raw["default_doc_class"],
    )

    try:
        routing_raw = raw['routing']
    except KeyError as exc:
        raise ConfigError(f"Missing configuration section: {exc.args[0]}") from exc
    routing=RoutingConfig(mapping=dict(routing_raw))

    models = Models(
        embedding=models_raw["embedding"],
        embedding_dimensions=int(models_raw["embedding_dimensions"]),
        extraction=models_raw["extraction"],
        generation=models_raw["generation"],
    )

    return Settings(
        paths=Paths(
            project_dir=project_dir,
            database=project_dir / paths_raw["database"],
            originals=project_dir / paths_raw["originals"],
            cache=project_dir / paths_raw["cache"],
            logs=project_dir / paths_raw["logs"],
        ),
        gateway=GatewayConfig(
            url=gateway_raw["url"],
            client_name=gateway_raw["client_name"],
            api_key=api_key,
            timeout_seconds=float(gateway_raw.get("timeout_seconds", 150)),
            retries=int(gateway_raw.get("retries", 2)),
            embed_batch_size=int(gateway_raw.get("embed_batch_size", 32)),
        ),
        models=models,
        chunk_max_chars=int(chunking_raw["max_chars"]),
        chunk_overlap_chars=int(chunking_raw["overlap_chars"]),
        ocr_confidence_threshold=float(ocr_raw["confidence_threshold"]),
        ocr_min_text_chars=int(ocr_raw["min_text_chars"]),
        ocr_dpi=int(ocr_raw["dpi"]),
        classification=classification,
        routing=routing,
        embedding_models=_embedding_models(raw.get("embedding_models", {}), models),
    )


@dataclass(frozen=True)
class ClassificationRule:
    doc_class: str
    pattern: str


@dataclass(frozen=True)
class ClassificationConfig:
    rules: tuple[ClassificationRule, ...]
    default_doc_class: str


@dataclass(frozen=True)
class RoutingConfig:
    mapping: dict[str, str]


@dataclass(frozen=True)
class GatewayConfig:
    url: str
    client_name: str
    api_key: str = field(repr=False)
    timeout_seconds: float = 150.0
    retries: int = 2
    embed_batch_size: int = 32

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ConfigError("gateway.timeout_seconds must be positive")
        if self.retries < 0:
            raise ConfigError("gateway.retries must not be negative")
        if self.embed_batch_size < 1:
            raise ConfigError("gateway.embed_batch_size must be at least 1")