<h1 align="center">
  <a href="https://alysisai.com">
    <picture>
      <source media="(max-width: 640px) and (prefers-reduced-motion: reduce)" srcset="https://raw.githubusercontent.com/AlysisAi/AlysisCode/star-sky/phone-still.webp">
      <source media="(max-width: 640px)" srcset="https://raw.githubusercontent.com/AlysisAi/AlysisCode/star-sky/phone.webp">
      <source media="(prefers-reduced-motion: reduce)" srcset="https://raw.githubusercontent.com/AlysisAi/AlysisCode/star-sky/wide-still.webp">
      <img src="https://raw.githubusercontent.com/AlysisAi/AlysisCode/star-sky/wide.webp" alt="Alysis Code: pixel owls gathered around a glowing terminal prompt, one at a telescope, under a sky with one star for every star on this repository" width="100%">
    </picture>
  </a>
</h1>

<p align="center">
  <strong>Open-source AI agents for your code, your files and the jobs you keep repeating.</strong><br>
  Use any model. Run them in your terminal, in the Alysis app or on a computer of their own.
</p>

<p align="center">
  <strong><a href="#install">Install</a></strong> · <strong><a href="https://alysisai.com/download?platform=mac" title="Download Alysis for macOS (Apple silicon)">macOS&nbsp;app</a></strong> · <strong><a href="https://alysisai.com/download?platform=windows" title="Download Alysis for Windows (x64)">Windows&nbsp;app</a></strong> · <a href="https://alysiscode.com/docs">Docs</a> · <a href="https://discord.gg/psEVWZgzFS">Discord</a>
</p>

<p align="center">
  <sub>Every star in that sky is someone who starred this repo. The amber one is the newest. Star it and the next one is yours.</sub>
</p>

## Install

**macOS, Linux and WSL**

```sh
curl -LsSf https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/scripts/install.sh | sh
```

**Windows PowerShell**

```powershell
irm https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/scripts/install.ps1 | iex
```

Both set up Python for you. If you already have **Python 3.12+**, `uv tool install alysis-code` and `pipx install alysis-code` work too.

Then open a project and ask it something. This one only reads:

```sh
cd your-project
alysis run --mode readonly "Where does this app start? Point me to the tests."
```

Run `alysis` on its own for the full terminal app. The first start asks which model to use.

## What you can give it

### Code

> Our CSV importer reads `12,50` as `1250`. Reproduce it with a failing test, fix the parser and check that `12.50` still works.

It reads the repository, edits the files and runs the tests. You review the diff.

### Work

> Compare these three supplier quotes in a spreadsheet. Include shipping and two years of support. Highlight the cheapest option that can arrive by Friday.

It makes documents, spreadsheets, slides and PDFs from your files. Work is in the [Alysis app](https://alysisai.com/products/alysis-work).

### Owls

> Every Friday at 9 am, compare new invoices with their quotes. Flag changes by line item. For each discrepancy, draft a note to the supplier and leave it for me to review.

An owl is an agent with its own computer, its own memory and a schedule. It runs on your machine or in the cloud, where it keeps going with your laptop closed. In this example it found €180 that wasn’t in the quote.

<p align="center">
  <a href="https://alysisai.com/products/alysis-owls">
    <picture>
      <source media="(max-width: 640px)" srcset="https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/docs/assets/owls-invoice-detail.webp">
      <img src="https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/docs/assets/owls-invoice.webp" alt="Invoice checker compares a €3,090 quote with a €3,270 invoice and offers to draft a note to the supplier." width="100%">
    </picture>
  </a>
</p>

Owls are in the [Alysis app](https://alysisai.com/products/alysis-owls). Their [runtime](https://github.com/AlysisAi/AlysisCode/tree/main/src/alysis_code/bots) is in this repository.

## Why this one

- **Any model.** Use an API key, your [ChatGPT subscription](https://github.com/AlysisAi/AlysisCode/blob/main/docs/account-runtimes.md), Alysis credits, or a local model through Ollama or LM Studio. Switch when a better one comes out.
- **Sandboxed commands.** Shell commands run in the sandbox built into your system: Seatbelt on macOS, Bubblewrap on Linux, a native one on Windows. Verification commands default to strict sandboxing. In strict mode, Alysis refuses execution when no backend is available. [How it works](https://github.com/AlysisAi/AlysisCode/blob/main/docs/shell_sandbox.md)
- **You set the limits.** It can only read, ask first, or act on its own. [Security model](https://github.com/AlysisAi/AlysisCode/blob/main/docs/security_model.md)
- **Helpers in parallel.** It can hand parts of a job to [subagents](https://github.com/AlysisAi/AlysisCode/blob/main/docs/subagents.md), each with its own context and, when needed, its own Git worktree.
- **Fits your setup.** Add [MCP servers](https://github.com/AlysisAi/AlysisCode/blob/main/docs/mcp.md), [skills](https://github.com/AlysisAi/AlysisCode/blob/main/docs/skills.md), [plugins](https://github.com/AlysisAi/AlysisCode/blob/main/docs/plugins.md) and [hooks](https://github.com/AlysisAi/AlysisCode/blob/main/docs/hooks.md). Editors that speak the [Agent Client Protocol](https://github.com/AlysisAi/AlysisCode/blob/main/docs/acp.md), such as Zed, can run it with `alysis acp`.

The engine and CLI are open source under Apache 2.0. The Alysis app is built on them and ships separately, for Mac, Windows, Linux, iOS and Android.

## Read the source

| Start with | Then |
| --- | --- |
| [Quickstart](https://github.com/AlysisAi/AlysisCode/blob/main/docs/quickstart.md) | [CLI reference](https://github.com/AlysisAi/AlysisCode/blob/main/docs/reference.md) · [PyPI](https://pypi.org/project/alysis-code/) |
| [Owls runtime](https://github.com/AlysisAi/AlysisCode/tree/main/src/alysis_code/bots) | [How a message travels](https://github.com/AlysisAi/AlysisCode/blob/main/docs/ARCHITECTURE.md) · [Owl computers](https://github.com/AlysisAi/AlysisCode/blob/main/docs/owl-computer.md) |
| [Engine and CLI](https://github.com/AlysisAi/AlysisCode/tree/main/src/alysis_code) | [Agent loop and providers](https://github.com/AlysisAi/AlysisCode/blob/main/docs/cli-architecture.md) · [Security model](https://github.com/AlysisAi/AlysisCode/blob/main/docs/security_model.md) |

## Community

<p>
  <a href="https://pypi.org/project/alysis-code/"><img src="https://img.shields.io/pypi/dm/alysis-code?label=PyPI%20downloads&amp;labelColor=0c2a24&amp;color=147A58" alt="Monthly PyPI downloads"></a>
  <a href="https://discord.gg/psEVWZgzFS"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fdiscord.com%2Fapi%2Fv10%2Finvites%2FpsEVWZgzFS%3Fwith_counts%3Dtrue&amp;query=%24.approximate_member_count&amp;label=Discord&amp;suffix=%20members&amp;logo=discord&amp;logoColor=white&amp;labelColor=0c2a24&amp;color=5865F2" alt="Alysis Discord members"></a>
</p>

[Join the Discord](https://discord.gg/psEVWZgzFS) to ask questions and share what your owls do. For updates, follow [@UseAlysis](https://x.com/UseAlysis) or browse [releases](https://github.com/AlysisAi/AlysisCode/releases).

[Contribute](https://github.com/AlysisAi/AlysisCode/blob/main/.github/CONTRIBUTING.md) · [Report a bug](https://github.com/AlysisAi/AlysisCode/issues) · [Report a vulnerability privately](https://github.com/AlysisAi/AlysisCode/blob/main/.github/SECURITY.md)

The engine and CLI are licensed under [Apache 2.0](https://github.com/AlysisAi/AlysisCode/blob/main/LICENSE). See [NOTICE](https://github.com/AlysisAi/AlysisCode/blob/main/NOTICE) and [third-party notices](https://github.com/AlysisAi/AlysisCode/blob/main/extensions/shared-ui/THIRD_PARTY_NOTICES.txt).
