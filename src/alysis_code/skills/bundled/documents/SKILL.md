---
name: documents
description: Create or revise Word documents and formatted reports, preserving source evidence and existing document structure.
uses_tools: [document_operation, capability_status, artifact_check, asset_view]
---

Use when: The task requests a DOCX deliverable, changes to an existing Word file, or a formatted report from source materials.

Do not use when: The user only wants a short answer in chat, a code change, a spreadsheet, or a slide deck.

Read supplied sources and the existing document before choosing its structure. Preserve the user's template, language, units, citations, and unrelated content. Separate measured findings from assumptions and proposals. Ask only for missing information that prevents a useful result.

To say what changed between two versions, use action `read` with `source` and `compare_with`; it lists every difference in their texts. Do not compare long documents by reading them.

Prefer `document_operation` for supported document actions; it uses the installed engine libraries even when the shell is containerized. The capability command examples are for a host terminal and may be unavailable inside a shell container. To make a document, start with action `describe` and format `docx`: it gives the supported operations and what is ready on this computer. To change one, start with `inspect`, which also shows how to edit, and bind changes to the returned source/selection hashes. When the request is to change a file, save the edit in that file (output is source). Write a new file when another version is wanted or the original is to stay as it is. If a requested feature is unsupported, choose an available document library or connector that preserves it; do not flatten the original or quietly remove features to fit a helper.

Use a hierarchy of real headings, readable tables and consistent typography appropriate to the document. A report's length and sections should follow its purpose, not a fixed template. Keep editable sources with requested deliverables; put temporary scripts and previews outside the deliverable folder.

When a supplied source contains a relevant link, carry its observed destination and meaningful label into the Word report as a native hyperlink. Use inline runs in paragraphs, headings or table cells. Reopen and inspect the saved file to check that each citation still points to its source.

Reopen the produced file and check the requested changes, key figures, source support and preservation requirements. If a renderer is available, render and inspect every page with `asset_view`; repair clipping, broken tables and pagination before delivery. Distinguish structural checks from rendered layout review, and disclose a missing renderer rather than claiming visual validation.

Deliver the actual file with a concise account of its contents and any material unchecked requirement. File existence, successful creation, and an agent's own assertion are not evidence of content accuracy.

Before delivery, check each final DOCX, XLSX, PPTX or PDF: set `check` to true in the `document_operation` call with your last change, or call `artifact_check`. The check binds observed structural, calculation and rendering checks to that exact file version. It brings the pictures of the first pages along: look at them, and open the other page images with `asset_view`. Repair failed checks and recheck the changed file. These checks supplement source and task-specific validation; they do not prove the content is correct.
