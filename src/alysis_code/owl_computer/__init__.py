"""Owl computers for an owl host: each owl's own private computer on this device.

``alysis computer serve`` runs a computer host for one host process (the Owls harness in the
Alysis app): it starts, stops and keeps each owl's computer, and answers that host on a private
loopback address. ``alysis computer mcp`` gives one owl's model its computer tools over MCP.

Both are built on the owl computer the old Owls runtime uses (``bots/``): the same Windows and
macOS VM drivers, the same image, the same desktop and its tools. The computer stays sealed as
it is there: no folder of the device is plugged into it, and files cross only as copies.
"""
