---
name: pdf
description: Read, create, or inspect PDF files when page content, layout, or extraction fidelity matters.
uses_tools: [document_operation, capability_status, artifact_check, asset_view]
---

For text-led PDF creation, use `document_operation` with action `describe` and format `pdf`, then create from a workspace Markdown source. This uses the installed engine runtime even when shell commands run in a container. Retain the Markdown for revisions.

To save an existing Word, Excel or PowerPoint file as a PDF, use action `create` and format `pdf` with that file itself as `source`. This keeps its layout; writing its text again as Markdown would lose it.

To turn a PDF into a Word or Excel file, use action `create` with format `docx` or `xlsx` and the PDF as `source`, instead of typing its text or rows again. The result says what stayed behind or stayed text; compare tables with the pages, and totals with their rows.

Use when: The user asks to process a PDF or deliver a PDF document.

Do not use when: A PDF is only mentioned, or the task is solely to change application code handling PDFs.

`document_operation` with action `describe` and format `pdf` gives the PDF operations available here. With `sources`, one call joins PDFs, Office files and pictures or takes pages out of a PDF, and keeps their text and look; do not redraw pages as pictures for that. For supported document creation, write an editable Markdown source and use `document_operation` to create the PDF and page previews. The CLI command examples require a host terminal and may be unavailable inside shell containers. Reuse available libraries for other operations; do not handwrite a PDF generator or repeatedly probe missing converters.

To change an existing PDF, use action `edit`; `describe` with that file as `source` gives the changes and their form. It fills in forms (also printed ones), blacks out words for good, takes out, reorders and turns pages, adds page numbers, stamps, signatures as pictures and passwords, and keeps the rest of the file. Never black out by drawing boxes over text with a library: the text stays in the file and can be copied. After blacking out, look at the pages, also at pictures and scans on them, and say what is still open: other forms of the name, places that were not checked.

For many documents in one folder, use `document_operation` with action `read` and the folder as `source`; follow `next_offset` to the last file. For reading one PDF, use `document_operation` with action `inspect` and a `pages` range, and continue with the returned `next_pages` until the needed part is read. Extract text for search and inspect page images where tables, charts, scans or reading order affect meaning. Missing extracted text is not proof of an empty page. Preserve page references for factual claims, and distinguish OCR uncertainty from source facts.

For creation or revision, preserve source units, typography needs and the user's requested content. Keep originals unchanged unless authorized. Render and inspect every output page with `asset_view`, checking clipping, page breaks, tables, fonts and source fidelity. Recheck changed pages after repairs. A successful conversion is not a layout review.

Save final files at the requested destination and keep previews in scratch. Include the editable source when useful or requested. State unreadable input sections or unavailable checks explicitly.

Before delivery, check each final DOCX, XLSX, PPTX or PDF: set `check` to true in the `document_operation` call with your last change, or call `artifact_check`. The check binds observed structural, calculation and rendering checks to that exact file version. It brings the pictures of the first pages along: look at them, and open the other page images with `asset_view`. Repair failed checks and recheck the changed file. These checks supplement source and task-specific validation; they do not prove the content is correct.
