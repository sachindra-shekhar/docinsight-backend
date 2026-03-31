# DocInsights Backend (FastAPI)

Minimal FastAPI backend for uploading invoice PDFs, running Azure Document Intelligence (prebuilt-invoice) ingestion, and storing artifacts in Azure Blob Storage (or local filesystem for development).

## Quickstart (Local filesystem storage)

### 1) Create/activate your conda env

Use whichever env you run Python from (example uses `myenv`).

### 2) Install dependencies

```bash
python -m pip install -r requirements.txt
```

### 3) Run the API

```bash
python -m uvicorn main:app --app-dir src --reload --port 8000
```

Open Swagger UI:

- http://127.0.0.1:8000/docs

### 4) Set env vars (local storage)

PowerShell:

```powershell
$env:DOCINSIGHTS_STORAGE_MODE = "local"
$env:DOCINSIGHTS_LOCAL_STORAGE_ROOT = "output"
```

Artifacts and metadata will be written under `output/`.

## Azure configuration

### Azure Blob Storage

Set either of these connection string env vars:

- `AZURE_STORAGE_CONNECTION_STRING` (generic)
- `AzureWebJobsStorage` (Azure Functions convention; supported as a fallback)

And optionally:

- `AZURE_STORAGE_CONTAINER` (default: `docinsights`)

### Azure Document Intelligence (Doc Insights)

Required to call the ingestion endpoint (`/documents/{documentId}/process`):

- `AZURE_DOCINTELLIGENCE_ENDPOINT`
- `AZURE_DOCINTELLIGENCE_KEY`

Optional:

- `AZURE_DOCINTELLIGENCE_MODEL_ID` (default: `prebuilt-invoice`)
- `AZURE_DOCINTELLIGENCE_API_VERSION` (default in code)

## API Auth (dev)

OpenAPI declares Bearer auth. For now this backend only checks that the header exists:

- `Authorization: Bearer <any-non-empty-token>`

## Basic usage (curl)

### Health

```bash
curl http://127.0.0.1:8000/health
```

### Upload a PDF

```bash
curl -X POST "http://127.0.0.1:8000/documents" \
  -H "Authorization: Bearer dev" \
  -F "file=@invoice.pdf" \
  -F "tenantId=tenantA"
```

Response includes `documentId`.

### Trigger ingestion (prebuilt-invoice)

```bash
curl -X POST "http://127.0.0.1:8000/documents/<documentId>/process?tenantId=tenantA" \
  -H "Authorization: Bearer dev" \
  -H "Content-Type: application/json" \
  -d "{\"forceReprocess\": false}"
```

Response includes `processJobId`.

### Poll job status

```bash
curl "http://127.0.0.1:8000/process/<processJobId>" \
  -H "Authorization: Bearer dev"
```

### List artifacts

```bash
curl "http://127.0.0.1:8000/documents/<documentId>/artifacts?tenantId=tenantA" \
  -H "Authorization: Bearer dev"
```

### Download an artifact

This endpoint may redirect (302) to a SAS URL when Azure Blob is configured.

```bash
curl -L "http://127.0.0.1:8000/documents/<documentId>/artifacts/invoice.json?tenantId=tenantA" \
  -H "Authorization: Bearer dev" \
  -o invoice.json
```

## Storage layout

For a given `tenantId` and `documentId`, blobs/files are written as:

- `<tenantId>/<documentId>/original.pdf`
- `<tenantId>/<documentId>/document.json`
- `<tenantId>/<documentId>/artifacts/invoice.json`
- `<tenantId>/<documentId>/artifacts/tables.csv` (when tables exist)
- `process/<processJobId>.json`
