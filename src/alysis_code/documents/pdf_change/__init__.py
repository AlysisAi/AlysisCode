"""Change an existing PDF. Everything here but ``request`` runs in a process of its own (``worker``),
which alone loads pypdf and ends when a file takes too long or too much memory."""
