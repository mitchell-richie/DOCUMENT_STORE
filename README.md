# Document Store

A single-user, local-first document management system for organising and
searching case material: PDFs, Word documents, email, and scanned images.
Supports keyword and semantic search, timelines, communication chains, and
citation-grounded question answering.

This is a personal tool for managing a single legal case. It is not designed
for multi-user or production deployment.

## Status

Phase 2 (EPIC-4: chunking, search, and embeddings) in progress: ingestion,
OCR, chunking, embedding, and hybrid search with filters work from the command
line. The local web application (EPIC-12) has its navigation shell; its pages
are placeholders until their stories are done. See `ARCHITECTURE.md` and
`BACKLOG.md` for the full design and task list.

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

Moving a document from `standard` or `local_only` to `external` or
`index_only`, whether by reclassification, a manual route change, or a more
restrictive copy found at ingestion, deletes its chunks, keyword index
entries, vectors, and any extracted mentions or evidence citing those chunks,
in the same transaction as the route change. Its original file and OCR cache
are kept. If the document later returns to a content route, the chunk and
embedding stages rebuild its data on their next run.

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

### Document dates

Search can filter by date, but only documents with a date match. List the
undated ones, and set a date where you know it:

```bash
uv run python -m document_store.ingest.review_cli undated
uv run python -m document_store.ingest.review_cli set-date <id> 2024-05-03 --reason "date in the letterhead"
uv run python -m document_store.ingest.review_cli set-date <id> --clear --reason "<why>"
```

Email messages get their date from when they were sent, once email import
exists (EPIC-5). A date you set by hand always takes precedence, and clearing
it restores the email date. Every change is recorded in
`document_date_change`. No date is guessed from document text or file
details.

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
| 4 | `uv run python -m document_store.embedding [--limit N] [--model NAME]` | Embed chunks that lack a vector for the configured model (or `--model`), through the LLM Gateway |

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

Models trained with task prefixes have them set under
`[embedding_models."<name>"]` in `config.toml`: `document_prefix` is put
before each chunk's text when embedding, and `query_prefix` before the query
when searching. A model with no entry gets unchanged text. Each embed run
records the prefixes it used. Vectors made with different prefixes do not
compare properly, so if a model's prefix changes after it has stored vectors,
the embed stage stops (status 2) until its vector table
(`chunk_embedding_<model>_<dimensions>`) is dropped and rebuilt, or the
previous prefix is restored. `--model` embeds a model other than
`models.embedding`, for comparison; it needs an `[embedding_models]` entry
giving its `dimensions`. The stage prints its throughput in chunks per second.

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
| `--from YYYY-MM-DD`, `--to YYYY-MM-DD` | Documents dated in the range (inclusive). Undated documents are left out unless `--include-undated` is given; see [Document dates](#document-dates) |
| `--class DOC_CLASS` (repeatable) | Documents of any of the given classes |
| `--entity ENTITY_ID` (repeatable) | Documents that mention every given entity, ignoring rejected mentions |
| `--min-ocr-confidence 0-1` | Chunks with at least this OCR confidence; chunks with no OCR text always pass |

```bash
uv run python -m document_store.search "deposit" --class correspondence --from 2024-01-01 --include-undated
```

## Web Application

A local Streamlit app with pages for Search, Timeline, Threads, Review, and
Q&A. So far only the navigation exists: each page says which story will fill
it in. Search in the browser comes with STORY-4.9.

### Starting it

From the project root, inside the devcontainer:

```bash
uv run document-store-web                     # http://localhost:8501
uv run document-store-web --port 8502         # another port
uv run document-store-web --config other.toml # another configuration file
```

The launcher checks the configuration and that the database exists before it
starts (exit status 2 if either is wrong). Stop it with Ctrl+C. Pages read
the database directly; there is no separate API server.

### Opening it from the host browser

The server listens on `127.0.0.1` inside the container. VS Code's port
forwarding still reaches it, because VS Code connects from its own server
process inside the container:

1. Start the app as above. Port 8501 is listed in `forwardPorts` in
   `.devcontainer/devcontainer.json`, so VS Code forwards it when you reopen
   the folder in the container. If you start it on another port, VS Code
   usually offers to forward it; otherwise add the port in the **Ports**
   panel.
2. Open `http://localhost:8501` in the host browser, or click the globe icon
   next to the port in the **Ports** panel.

VS Code binds the forwarded port to `localhost` on the host, so the app is
not exposed on the host's network either. Keep it that way:

- Leave the VS Code setting `remote.localPortHost` at its default
  (`localhost`); `allInterfaces` would expose the app to the network.
- Don't publish the port with Docker (`-p`, `appPort`, or `ports:` in a
  compose file). A published port can't reach a server listening on
  `127.0.0.1` inside the container anyway, and making it work would mean
  listening on every interface.

### Local only

Case material is shown in this app, so it is locked to this machine
(STORY-12.3):

- **Bound to 127.0.0.1.** The launcher accepts only `--config` and `--port`;
  a Streamlit option such as `--server.address` is an error. It passes the
  bind address and the privacy settings below to Streamlit as command-line
  options, which take precedence over any Streamlit config file. It refuses
  to start if a `STREAMLIT_*` environment variable asks for a different value
  for one of them, for example `STREAMLIT_SERVER_ADDRESS=0.0.0.0`. If the app
  is started some other way (for example `streamlit run` with
  `--server.address 0.0.0.0`), the first page load shows an error instead
  of content and the server shuts itself down.
- **Nothing sent out.** Usage statistics are off, the first-run email
  prompt is skipped, error messages carry no search links, and the Deploy
  menu is hidden. Streamlit's lookup of the machine's external IP address
  (at `checkip.amazonaws.com`) is disabled.
- **Browser protections.** Only `localhost` and `127.0.0.1` are accepted as
  host names, against DNS rebinding. CORS and XSRF protection stay on.

The settings are fixed in `src/document_store/web/options.py` and repeated
in `.streamlit/config.toml`, which applies them to any Streamlit run from
the project directory. A test checks that the two agree. They are safety
settings: change them in code, not by configuration.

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

## Search Evaluation

The search evaluation checks whether search ranks the passage that answers each
of a set of known queries in its top 5 results (STORY-10.2). Run it whenever
the embedding model, chunker, or OCR settings change.

### Query set

The query set is real case material, so keep it outside the repository (for
example in `benchmark-data/search/queries.toml`). It is a TOML file with 30 to
50 queries; each names one or more passages that answer it:

```toml
[[query]]
id = "q01"
text = "When was the access issue first raised?"

[[query.passage]]
source = "correspondence/2023-04-12 letter.pdf"   # path under originals/
page = 2                                          # optional, 1-based

[[query.passage]]                                 # any listed passage counts
source = "emails/2023-04-15 reply.eml"
```

A result matches a passage when it comes from that file and its pages include
`page`. Leave out `page` for files without pages (emails, Word documents); any
result from the file then matches. A `source` that is not in the database is
reported as unresolved and the query is not counted.

### Running

```bash
uv run python -m document_store.bench.search benchmark-data/search/queries.toml
uv run python -m document_store.bench.search <queries.toml> --modes keyword
uv run python -m document_store.bench.search <queries.toml> \
    --model nomic-embed-text --output benchmark-data/search/nomic
```

All three search modes (hybrid, keyword, vector) are evaluated by default.
`--model` evaluates an embedding model other than the configured one, provided
it has an `[embedding_models]` entry in the config and the embedding stage has
been run for it (`python -m document_store.embedding --model <name>`). The
results also show the model's prefixes and its embedding throughput, taken
from its recorded embed runs, so one run per model gives the comparison for
choosing a default. Each run writes `results.md` (pass rate
and mean reciprocal rank per mode, and failures with the rank at which the
passage was found, if anywhere in the top 50) and `results.json` into the query
set's folder or `--output`. A later run overwrites them.

### Comparing embedding models

To choose the default embedding model (for example `bge-m3` against
`nomic-embed-text`):

1. Make sure each model has an `[embedding_models]` entry in
   `config/config.toml` with its dimensions and any prefixes (see
   `config/config.example.toml`).
2. Embed the corpus with each model not yet embedded. Each model has its own
   vector table, so the configured model's vectors are untouched:

   ```bash
   uv run python -m document_store.embedding --model nomic-embed-text
   ```

3. Evaluate each model into its own folder, so neither run overwrites the
   other:

   ```bash
   uv run python -m document_store.bench.search <queries.toml> --output <dir>/bge-m3
   uv run python -m document_store.bench.search <queries.toml> \
       --model nomic-embed-text --output <dir>/nomic-embed-text
   ```

4. Compare the two `results.md` files: pass rate and MRR for the vector and
   hybrid modes (keyword results do not depend on the model), embedding
   throughput, and seconds per query.
5. Set the winner as `models.embedding` in `config/config.toml`, and set
   `models.embedding_dimensions` to its dimensions. Record the outcome
   (date, query set size, results per model, and the choice) in your own
   notes.

Embedding a whole corpus with a second model on CPU can take a long time;
`--limit N` embeds a sample first to gauge the throughput. Finish embedding
before evaluating: vector search only finds chunks that have a vector, so a
partly embedded model scores lower than it should.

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
├── .streamlit/           # Web application settings (local-only; see Web Application)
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