# Alysis in editors

One Python engine owns execution, permissions, tools and sessions. Each editor integration owns
project trust, choosing the executable, editor operations and the transport to the sidebar.

- **Protocol.** Editors talk to the engine over the versioned JSON-lines stdio protocol
  ([ide_protocol.md](ide_protocol.md)).
- **One sidebar.** HTML, CSS and browser JavaScript live in `extensions/shared-ui` and are
  staged into the extension's package; lint rejects stale copies
  ([shared UI](../extensions/shared-ui/README.md)).
- **VS Code family.** The VS Code extension (`extensions/vscode-alysis`) also runs in editors built
  on VS Code. A compatibility claim for such an editor needs its real Extension Host suite to pass.
  The extension is not released, and CI does not build or test it at the moment: run its own
  `npm run compile && npm run lint && npm test` before relying on a change to it.

Unsupported actions are hidden or disabled in the UI and rejected by the host.

Editors that speak the [Agent Client Protocol](acp.md) (Zed, JetBrains AI Assistant and
others) can start `alysis acp` instead; it runs the same engine and bridge behind ACP.
