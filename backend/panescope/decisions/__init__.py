"""Decisions for the user: questions agents ask, answered on the decision page.

``schema`` (stdlib only) is shared with the ``panescope decide`` command: the file layout, the
limits, the validators and the audit check. ``store`` is the backend's side: it lists decisions and
writes the only answers. Agents post with ``panescope decide``; the backend never creates a decision.
"""
