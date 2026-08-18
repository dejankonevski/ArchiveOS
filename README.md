# ArchiveOS

ArchiveOS is now a local, database-backed personal ERP for home documentation.

## What it does

- Stores documents and files on disk
- Persists metadata in SQLite
- Supports central document upload with scanned-PDF OCR, classification, and editable field suggestions
- Manages family members with photos and linked documents
- Tracks apartments, bill categories, and monthly bill entries
- Uses a responsive, light professional dashboard layout

## How to run

On macOS, double-click:

- `Start ArchiveOS.command`

Or start the app from Terminal:

Start the app with:

```bash
python3 server.py
```

Then open:

- `http://127.0.0.1:8000`

Optional overrides:

- `ARCHIVEOS_PORT` changes the local server port.
- `ARCHIVEOS_DATA_DIR` changes the SQLite and upload storage directory.

Opening `index.html` directly is also supported while `server.py` is running. The page connects only to the local ArchiveOS API at `127.0.0.1`.

## Storage

- Database: `data/archiveos.sqlite3`
- Uploaded documents: `data/uploads/`
- Family photos: `data/photos/`

## OCR

ArchiveOS uses macOS Vision and PDFKit locally. Files are not sent to a cloud OCR service.

- Scanned PDFs and images are read page by page.
- Embedded PDF text is used when available.
- Document type and category are detected automatically.
- Detected values are shown with confidence scores and remain editable before saving.
- Re-reading a stored document refreshes its searchable OCR index in SQLite.

The field engine includes document-aware extraction for civil certificates plus generic handling for identity documents, invoices, utility bills, contracts, policies, and other household records.

## Local machine learning

ArchiveOS can optionally use a local Ollama model to enrich OCR suggestions with document context, names, dates, categories, and life-event candidates. OCR and rule-based extraction remain the fallback, so the app continues to work without a model.

1. Install Ollama and start it locally.
2. Pull a model, for example `ollama pull llama3.2:3b`.
3. Open Settings → System and enable the local ML provider.

The default endpoint is `http://127.0.0.1:11434/api/generate`. It can be changed with `ARCHIVEOS_ML_ENDPOINT`; the provider and model can also be configured with `ARCHIVEOS_ML_PROVIDER` and `ARCHIVEOS_ML_MODEL`. OCR text is sent only to the configured local endpoint.

## Next steps

Natural extensions would be:

- home inventory and warranties
- search across all modules
- document preview and page viewer
- exports for household records and case packets
