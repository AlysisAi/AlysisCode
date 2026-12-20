<h1 align="center">
  <a href="https://alysisai.com">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/docs/assets/brand/alysis-banner-dark.svg">
      <img src="https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/docs/assets/brand/alysis-banner-light.svg" alt="Alysis" width="100%">
    </picture>
  </a>
</h1>

<p align="center">
  <strong>Meet your team of AI owls.</strong><br>
  Each owl has its own computer, remembers your instructions and can work on a schedule.
</p>

<p align="center">
  <strong><a href="https://alysisai.com/products/alysis-owls">Owls</a></strong>&nbsp;for&nbsp;recurring&nbsp;tasks &emsp;
  <strong><a href="https://alysisai.com/products/alysis-code">Code</a></strong>&nbsp;for&nbsp;software &emsp;
  <strong><a href="https://alysisai.com/products/alysis-work">Work</a></strong>&nbsp;for&nbsp;everything&nbsp;else
</p>

<p align="center">
  <strong><a href="https://alysisai.com/download?platform=mac" title="Download Alysis for macOS (Apple silicon)">↓&nbsp;macOS</a>&nbsp;&nbsp;&nbsp;<a href="https://alysisai.com/download?platform=windows" title="Download Alysis for Windows (x64)">↓&nbsp;Windows</a></strong> &emsp;
  <a href="#install-the-cli">Install&nbsp;the&nbsp;CLI</a>&nbsp;·&nbsp;<a href="https://alysiscode.com/docs">Docs</a>&nbsp;·&nbsp;<a href="https://discord.gg/psEVWZgzFS">Discord</a>
</p>

## A week with Alysis Owls

On Monday, **Scout** checks your competitors’ pricing pages and reports what changed. During the week, **Inbox helper** drafts replies for you to review. On Friday, **Invoice checker** matches each bill to its quote.

<p align="center">
  <a href="https://alysisai.com/products/alysis-owls">
    <picture>
      <source media="(max-width: 640px)" srcset="https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/docs/assets/owls-invoice-detail.webp">
      <img src="https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/docs/assets/owls-invoice.webp" alt="Invoice checker compares a €3,090 quote with a €3,270 invoice and offers to draft a note to the supplier." width="100%">
    </picture>
  </a>
</p>

The invoice is **€180 over the quote**. Your owl traced €120 to installation and €60 to delivery. Pick up the same conversation on your phone and ask, “Did they charge us extra for delivery last month, too?”

### Give an owl its first routine

[Download Alysis](https://alysisai.com/#download) for macOS (Apple silicon) or Windows (x64). Sign in for Alysis credits or connect your own model in **Models & keys**. Open **Owls** and name your first assistant.

1. **Choose where it runs.** Pick **Cloud** so your owl can work while your laptop is closed. For local work, pick **This computer** and keep it on.
2. **Share files or connect an app.** Watch your owl work on its desktop. If a site asks you to sign in, take control of the browser and hand it back when you’re done.
3. **Try the job once.** Give your owl a quote and an invoice. After you review the result, open the owl’s details and add a routine.

> Every Friday at 9 am, compare new invoices with their quotes. Flag changes by line item. For each discrepancy, draft a note to the supplier and leave it for me to review.

To review outgoing messages, set your owl to ask first in [approval settings](https://alysiscode.com/docs/safety/approval-prompts). **Full access** lets it act without asking.

[See two owls work together](https://alysisai.com/products/alysis-owls) · [Pricing](https://alysisai.com/pricing)

## Code and Work

Open a repository in **[Code](https://alysisai.com/products/alysis-code)** to edit files and run tests. Review the diff, ask for another pass or restore a checkpoint.

> Our CSV importer reads `12,50` as `1250`. Reproduce it with a failing test, fix the parser and check that `12.50` still works.

Bring files and notes to **[Work](https://alysisai.com/products/alysis-work)** to create documents, spreadsheets, slides and PDFs. Preview the result and ask for changes in the same chat.

> Compare these three supplier quotes in a spreadsheet. Include shipping and two years of support. Highlight the cheapest option that can arrive by Friday.

## Install the CLI

The open-source engine behind Alysis runs in your terminal as `alysis`. Both installers set up Python for you.

**macOS, Linux and WSL**

```sh
curl -LsSf https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/scripts/install.sh | sh
```

**Windows PowerShell**

```powershell
irm https://raw.githubusercontent.com/AlysisAi/AlysisCode/main/scripts/install.ps1 | iex
```

With **Python 3.12+**, you can also use `uv tool install alysis-code` or `pipx install alysis-code`. Run `alysis update` to upgrade.

### Try it in a project

Run `alysis` in your project folder. For Alysis credits, use `alysis login` first. Setup also supports your own API keys, [AI subscriptions](https://github.com/AlysisAi/AlysisCode/blob/main/docs/account-runtimes.md) and local models through Ollama or LM Studio.

Once connected, try a read-only request in the same folder.

```sh
alysis run --mode readonly "Where does this app start? Point me to the tests."
```

The CLI sandboxes shell commands by default. Verification commands default to strict sandboxing. In strict mode, Alysis refuses execution when no backend is available. [Sandbox setup](https://github.com/AlysisAi/AlysisCode/blob/main/docs/shell_sandbox.md)

[Quickstart](https://github.com/AlysisAi/AlysisCode/blob/main/docs/quickstart.md) · [CLI reference](https://github.com/AlysisAi/AlysisCode/blob/main/docs/reference.md) · [VS Code extension](https://github.com/AlysisAi/AlysisCode/blob/main/extensions/vscode-alysis/README.md) · [PyPI](https://pypi.org/project/alysis-code/)

## Inside the engine

| Source | Guides |
| --- | --- |
| [Owls runtime](https://github.com/AlysisAi/AlysisCode/tree/main/src/alysis_code/bots) | [How a message travels](https://github.com/AlysisAi/AlysisCode/blob/main/docs/ARCHITECTURE.md) · [Owl computers](https://github.com/AlysisAi/AlysisCode/blob/main/docs/owl-computer.md) |
| [Engine and CLI](https://github.com/AlysisAi/AlysisCode/tree/main/src/alysis_code) | [Agent loop and providers](https://github.com/AlysisAi/AlysisCode/blob/main/docs/cli-architecture.md) · [Security model](https://github.com/AlysisAi/AlysisCode/blob/main/docs/security_model.md) |
| [Extend Alysis](https://github.com/AlysisAi/AlysisCode/tree/main/docs) | [Skills](https://github.com/AlysisAi/AlysisCode/blob/main/docs/skills.md) · [Plugins](https://github.com/AlysisAi/AlysisCode/blob/main/docs/plugins.md) · [MCP servers](https://github.com/AlysisAi/AlysisCode/blob/main/docs/mcp.md) |

## Community

<p>
  <a href="https://pypi.org/project/alysis-code/"><img src="https://img.shields.io/pypi/dm/alysis-code?label=PyPI%20downloads&amp;labelColor=263D40&amp;color=147A58" alt="Monthly PyPI downloads"></a>
  <a href="https://discord.gg/psEVWZgzFS"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fdiscord.com%2Fapi%2Fv10%2Finvites%2FpsEVWZgzFS%3Fwith_counts%3Dtrue&amp;query=%24.approximate_member_count&amp;label=Discord&amp;suffix=%20members&amp;logo=discord&amp;logoColor=white&amp;labelColor=263D40&amp;color=5865F2" alt="Alysis Discord members"></a>
</p>

[Join the Discord](https://discord.gg/psEVWZgzFS) to ask questions and share what your owls do. For updates, follow [@AlysisAI](https://x.com/AlysisAI) or browse [releases](https://github.com/AlysisAi/AlysisCode/releases).

[Contribute](https://github.com/AlysisAi/AlysisCode/blob/main/.github/CONTRIBUTING.md) · [Report a bug](https://github.com/AlysisAi/AlysisCode/issues) · [Report a vulnerability privately](https://github.com/AlysisAi/AlysisCode/blob/main/.github/SECURITY.md)

The engine and CLI are licensed under [Apache 2.0](https://github.com/AlysisAi/AlysisCode/blob/main/LICENSE). See [NOTICE](https://github.com/AlysisAi/AlysisCode/blob/main/NOTICE) and [third-party notices](https://github.com/AlysisAi/AlysisCode/blob/main/extensions/shared-ui/THIRD_PARTY_NOTICES.txt).
