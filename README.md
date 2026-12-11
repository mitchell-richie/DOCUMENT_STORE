# Document Store

A single-user, local-first document management system for organising and
searching case material: PDFs, Word documents, email, and scanned images.
Supports keyword and semantic search, timelines, communication chains, and
citation-grounded question answering.

This is a personal tool for managing a single legal case. It is not designed
for multi-user or production deployment.

## Status

Early development (EPIC-1: project foundation). See `docs/architecture.md`
and `docs/backlog.md` for the full design and task list.

## Requirements

- Docker Desktop with WSL2 integration (Windows) or Docker Engine (Linux)
- VS Code with the Dev Containers extension
- The [LLM Gateway](../llm-gateway) running separately, attached to the
  `llm_net` Docker network (see below)

All other dependencies (Python 3.12, PaddleOCR, uv) are installed inside the
devcontainer; nothing else needs to be installed on the host.

## Setup

1. Clone this repository onto the Linux filesystem under WSL (not under
   `/mnt/c` or `/mnt/e`), e.g. `~/DOCUMENT_STORE`. Performance and SQLite
   file locking are unreliable on Windows-mounted paths.

2. Create the shared Docker network, if it doesn't already exist:

   ```bash
   docker network create llm_net
   ```

3. Start the LLM Gateway stack (in its own repository) and confirm it is
   attached to `llm_net`.

4. Copy the environment template and set the gateway key:

   ```bash
   cp .env.example .env
   # edit .env and set LLM_GATEWAY_KEY
   ```

5. Copy the example configuration:

   ```bash
   cp config/config.example.toml config/config.toml
   ```

6. Open the folder in VS Code and select **Reopen in Container** when
   prompted. This builds the devcontainer and runs `uv sync`.

## Originals Folder Structure

Case documents are placed in `originals/`, organised by document class:

```
originals/
├── in_camera/          # in camera material; processed locally only
├── court_filings/     # filed or served court documents
├── correspondence/    # letters and other correspondence
└── ...                # any other folders; files are classified as "other"
```

Classification is based on these folder names and on filename patterns
(e.g. `bank_statement*`, `receipt*`). Rules are in `config/config.toml`
under `[classification]`.

**Important:**

- Files placed outside these folders are classified as `other` and processed
  locally only. They are still searchable, but they may need manual
  reclassification (STORY-2.5).
- Bank statements are excluded from chunking and embedding; they are handled
  by a separate tool.
- Folder names must match the rules in `config.toml` exactly (case-insensitive).
  If you rename a folder, update the rules to match.

## Document Routing

Each document has a processing route that controls what may happen to its
content. Routes, from most to least restrictive:

| Route | Meaning |
|-------|---------|
| `local_only` | Processed locally only; never sent to cloud services |
| `index_only` | Registered and searchable by metadata; not chunked or embedded |
| `external` | Handled by another tool (e.g. bank statements); not chunked or embedded. An `external_record` keyed on the file's SHA-256 links it to that tool |
| `standard` | Processed normally; cloud services permitted if enabled |

### How routes are assigned

- At ingestion, a document's route comes from its class (`[routing]` in `config.toml`).
- If identical content exists at several locations, the **most restrictive** route applies.
- Automatic processing only ever makes a document more restrictive. It never downgrades one.

### Changing a document's route

Route changes are manual and recorded in the `document_route_change` table.

- **Upgrading** (making a document more restrictive) needs no acknowledgment.
- **Downgrading** (making it less restrictive, for example after material has been filed publicly) requires explicit acknowledgment of the risk. The change is refused without it.

Every change records the previous and new route, the reason, and whether the
risk was acknowledged.

> Downgrading an in camera document may expose its content to processing that
> the original classification was designed to prevent. Confirm that you are
> entitled to do so before acknowledging the risk.

## Classification Review

Documents that match no classification rule are assigned the class
`unclassified` and routed `local_only`, so they are never sent to cloud
services until reviewed.

### Listing unclassified documents

```bash
uv run python -m document_store.ingest.review_cli list
```

Output shows each document's ID, current route, and title.

### Reclassifying a document

```bash
uv run python -m document_store.ingest.review_cli reclassify <id> <class> --reason "<why>"
```

- `<class>` must be a named class, such as `correspondence`, `court_filing`,
  or `other`. `unclassified` cannot be assigned manually.
- `--reason` is required and recorded in the audit trail.

### Risk acknowledgment

| Change | Acknowledgment needed? |
|--------|------------------------|
| `unclassified` → any class | No |
| Any class → a more restrictive route | No |
| Any class → a less restrictive route (for example `in_camera` → `correspondence`) | **Yes**: add `--acknowledge-risk` |

If acknowledgment is needed and not given, the command prints a warning and
makes no change.

### Effects of reclassification

- The document's class and route change. Its title does not change.
- The change is recorded in `document_class_change` and `document_route_change`.
- A reclassified document keeps its class when the file is re-ingested. Safety
  still applies: if a later copy of the file is more restrictive, the route
  is raised, but the class is not changed.
```

## Verification

Nothing to run for documentation, but if you'd like to confirm the commands match the CLI:

```bash
uv run python -m document_store.ingest.review_cli --help
uv run python -m document_store.ingest.review_cli reclassify --help
```

## Classification Review

Documents that match no classification rule are assigned the class
`unclassified` and routed `local_only`, so they are never sent to cloud
services until reviewed.

### Listing unclassified documents

```bash
uv run python -m document_store.ingest.review_cli list
```

Output shows each document's ID, current route, and title.

### Reclassifying a document

```bash
uv run python -m document_store.ingest.review_cli reclassify <id> <class> --reason "<why>"
```

- `<class>` must be a named class, such as `correspondence`, `court_filing`,
  or `other`. `unclassified` cannot be assigned manually.
- `--reason` is required and recorded in the audit trail.

### Risk acknowledgment

| Change | Acknowledgment needed? |
|--------|------------------------|
| `unclassified` → any class | No |
| Any class → a more restrictive route | No |
| Any class → a less restrictive route (for example `in_camera` → `correspondence`) | **Yes**: add `--acknowledge-risk` |

If acknowledgment is needed and not given, the command prints a warning and
makes no change.

### Effects of reclassification

- The document's class and route change. Its title does not change.
- The change is recorded in `document_class_change` and `document_route_change`.
- A reclassified document keeps its class when the file is re-ingested. Safety
  still applies: if a later copy of the file is more restrictive, the route
  is raised, but the class is not changed.

## Processing Stages

Each stage is a separate command, run from the project root, and each run is
recorded in `processing_run` with a log file in `logs/`.

| Order | Command | Purpose |
|-------|---------|---------|
| 1 | `uv run python -m document_store.ingest [path]` | Register, classify, and route files under `originals/` |
| 2 | `uv run python -m document_store.extract.ocr_cli` | OCR image-only pages and flag low-confidence ones for review |
| 3 | `uv run python -m document_store.chunking` | Build searchable chunks from every document on a content route |
| 4 | `uv run python -m document_store.embedding [--limit N]` | Embed chunks that lack a vector for the configured model, through the LLM Gateway |

Chunking uses OCR results from `cache/`, and OCRs any page not yet cached,
so stage 2 is optional but avoids repeating OCR later. Documents routed
`external` or `index_only` are never chunked. Re-running the chunk stage
only rewrites documents whose chunks would change, and drops any embeddings
for those documents; settings are under `[chunking]` in `config.toml`.

Embedding sends chunk text only to the LLM Gateway, in batches of
`gateway.embed_batch_size`, using `models.embedding` and
`models.embedding_dimensions`. Each batch is saved as it completes, so if
the gateway becomes unavailable the stage exits with status 1 and a re-run
continues where it stopped. Re-running after re-chunking embeds only the new
chunks.

## Searching

```bash
uv run python -m document_store.search "deposit O'Brien"
uv run python -m document_store.search '"signed in March"' --mode keyword
uv run python -m document_store.search "withheld money" --mode vector --limit 5 --json
```

| Mode | How results are found | Needs the gateway |
|------|-----------------------|-------------------|
| `hybrid` (default) | Keyword and vector results merged by reciprocal rank fusion | Yes |
| `keyword` | FTS5 BM25 over chunk text | No |
| `vector` | Nearest chunks to the query embedding, for the configured model | Yes |

Each word in the query is matched on its own; a double-quoted phrase must
appear as written. Punctuation and search operators are matched as text.
Each result shows the document, page range, chunk character offsets, and a
snippet with matched words marked `«like this»`. Documents routed `external`
or `index_only` never appear. Search writes nothing to the database or logs;
if the gateway is unavailable, use `--mode keyword`.

Filters narrow the search before ranking; all given filters must pass:

| Flag | Keeps |
|------|-------|
| `--from YYYY-MM-DD`, `--to YYYY-MM-DD` | Documents dated in the range (inclusive). Undated documents are left out unless `--include-undated` is given; no document has a date yet |
| `--class DOC_CLASS` (repeatable) | Documents of any of the given classes |
| `--entity ENTITY_ID` (repeatable) | Documents that mention every given entity, ignoring rejected mentions |
| `--min-ocr-confidence 0-1` | Chunks with at least this OCR confidence; chunks with no OCR text always pass |

```bash
uv run python -m document_store.search "deposit" --class correspondence --from 2024-01-01 --include-undated
```

## Verifying the Setup

Run these inside the devcontainer terminal:

```bash
uv run python -m document_store       # expect: document_store 0.1.0
uv run pytest                         # expect: all tests passing
uv run ruff check .                   # expect: no errors
curl -s http://llm-gateway-api:8000/health   # expect: {"status": "ok"}
```

If the gateway check fails, see `docs/troubleshooting.md` (network and DNS
issues between the devcontainer and the gateway are the most common cause).

## OCR Benchmark

The OCR benchmark compares OCR engines on your own scans, so that the default
OCR settings are chosen on evidence rather than assumption. It is a development
tool; the application does not use it.

### Data

Benchmark data contains real case material, so it lives outside the repository
(in `benchmark-data/`, which is excluded from version control, or in any folder
you choose).

```
<dataset>/
├── scan_001.png      # a scan image (.png, .jpg, .jpeg, .tif, .tiff)
├── scan_001.txt      # its accurate transcript, same name
├── scan_002.jpg
├── scan_002.txt
└── ...
```

- Each image needs a transcript with the same name and a `.txt` extension.
  Images without a transcript are skipped, and the skipped names are reported.
- Use 20 to 30 scans, including the low-quality ones the benchmark is meant
  to assess.
- PDF scans must be converted to one image per page first.
- Transcripts should be accurate, including punctuation, because the comparison
  is character-level.

### Running

```bash
uv run python -m document_store.bench.ocr <dataset-folder>
uv run python -m document_store.bench.ocr <dataset-folder> --engines paddleocr
```

The default engines are `paddleocr` and `tesseract`. Add `--engines` to compare
a subset.

### Results

Each run writes two files into the dataset folder:

| File | Contents |
|------|----------|
| `results.md` | Summary table per engine: mean and median character error rate (CER), mean confidence, seconds per item, and engine versions |
| `results.json` | The same summaries, plus per-item results, for further analysis |

**Reading the numbers:** CER is the edit distance between the transcript and
the OCR output, divided by the transcript length. Lower is better. A CER of
0.05 means about one character in twenty differs from the transcript.

### Recording a Decision

After a run, record the outcome (date, dataset size, CER per engine, engine
versions, and the settings chosen) in your own notes, and update the default
OCR settings in `config/config.toml` if the results justify a change.

### Using a public dataset

For a first comparison without transcribing your own scans, a public
degraded-OCR dataset can be exported into the same layout:

```bash
uv sync --group bench
uv run --group bench python -m document_store.bench.export_hf \
    racineai/ocr-pdf-degraded ~/case-dms-benchmark/hf --limit 30
uv run python -m document_store.bench.ocr ~/case-dms-benchmark/hf
```

Results from a public dataset are indicative only: its degradation is
synthetic, and its ground truth may come from a specific OCR engine. Confirm
the dataset's licence and ground-truth provenance on its dataset card before
relying on the results, and supplement them with scans of your own documents
where possible.

## Project Layout

```
DOCUMENT_STORE/
├── .devcontainer/        # Devcontainer build and configuration
├── src/document_store/   # Application package
├── tests/                # Automated tests
├── config/                # Configuration templates (config.toml is local-only)
├── docs/                  # Architecture, backlog, troubleshooting notes
├── originals/             # Case documents (not committed)
├── cache/                  # Regenerable OCR output (not committed)
├── logs/                   # Pipeline and audit logs (not committed)
└── case.sqlite             # Main database (not committed)
```

`originals/`, `cache/`, `logs/`, and `case.sqlite` hold case-specific data and
are excluded from version control. `config/config.toml` and `.env` are also
excluded, since they contain machine-specific paths and secrets.

## Configuration

Settings are read from `config/config.toml`, with the gateway API key read
separately from the `LLM_GATEWAY_KEY` environment variable. See
`config/config.example.toml` for the full set of options: paths, gateway
connection, model names, chunking parameters, and OCR thresholds.

## Environment Variables

| Variable | Source | Purpose |
|---|---|---|
| `LLM_GATEWAY_KEY` | `.env` | Authenticates requests to the LLM Gateway |
| `LLM_GATEWAY_URL` | Devcontainer env | Gateway base URL (`http://llm-gateway-api:8000`) |
| `LLM_CLIENT_NAME` | Devcontainer env | Identifies this project in gateway logs |

## Architecture and Design

See `docs/architecture.md` for the full system design, including process
flows, data model, and rationale for technology choices. See
`docs/backlog.md` for the epic and story breakdown.

## Development Notes

- Dependencies are managed with `uv`. Development tools (`pytest`, `ruff`)
  are declared as a dependency group and installed by default — use
  `uv sync` after changing `pyproject.toml`.
- The devcontainer is attached to the external `llm_net` Docker network so
  it can reach the LLM Gateway by container name.
- PaddleOCR is the primary OCR engine; Tesseract is a fallback for low-
  confidence results.
- Original files are never modified. All derived data (chunks, embeddings,
  extracted entities) can be regenerated from originals.