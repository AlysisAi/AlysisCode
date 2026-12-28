---
name: presentations
description: Create or edit PowerPoint decks with source-grounded content, editable elements, and rendered slide review.
uses_tools: [document_operation, capability_status, artifact_check, asset_view]
---

Use when: The user requests a PPTX deck or edits to an existing presentation.

Do not use when: The user only wants an outline in chat or is asking to implement presentation software.

Determine the audience, purpose and constraints from the request and sources. Inspect an existing deck or template before editing. Preserve masters, branding, speaker notes and unrelated slides when required; use a capable library or connector if the bounded helper cannot preserve them.

To make a deck, start with `document_operation`, action `describe` and format `pptx`, which also says what is ready on this computer. To change one, start with action `inspect`, which also shows how to edit. This native tool uses the installed engine libraries even when shell commands run in a separate container. Bind edits to the inspected source and selection hashes. Keep the deck editable, including text, tables and charts where practical; do not substitute screenshots for editable content unless requested or needed for a source visual.

Build a coherent argument with clear slide titles, meaningful visual hierarchy and readable text. Choose layouts for the actual content, avoiding repetitive decoration, dense paragraphs and tiny labels. Use editable tables or charts for comparisons across services or categories instead of repeating long metric-filled sentences. Ground factual claims and charts in sources, including units and dates. Keep citations usable without overwhelming the slide.

Give each supplied source a descriptive, clickable label at the point of use or in a compact source row. PowerPoint text runs can carry the exact observed URL inside body paragraphs, positioned text or table cells. Inspect the saved run addresses when the reader needs working references.

Render the deck when a renderer is available and inspect every slide with `asset_view`. Check overflow, overlap, alignment, contrast, labels and image quality, then revise and rerender affected slides. Character-count estimates cannot prove text fits with the selected fonts. If rendering is unavailable, perform structural checks and explicitly leave visual review unverified.

When the task adds, edits or preserves speaker notes, read them back from the final saved deck in slide order. For each slide, compare its linked notes with the slide content and the requested or original notes. State any associations you could not confirm.

Deliver the actual PPTX and any requested exports, with a brief description and material limitations. When reporting a repaired deck as part of the result, save the checked revision as a deliverable alongside any export. Keep scratch images and authoring scripts outside the deliverable folder.

Before delivery, check each final DOCX, XLSX, PPTX or PDF: set `check` to true in the `document_operation` call with your last change, or call `artifact_check`. The check binds observed structural, calculation and rendering checks to that exact file version. It brings the pictures of the first pages along: look at them, and open the other page images with `asset_view`. Repair failed checks and recheck the changed file. These checks supplement source and task-specific validation; they do not prove the content is correct.
