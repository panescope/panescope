"""Decisions for the user: questions agents ask, answered on the decision page.

``schema`` (stdlib only) is shared with the ``panescope decide`` command: the file layout, the
limits, the validators and the audit check. ``posting`` writes and withdraws posts, for the command
and for the API's post and withdraw routes alike. ``store`` is the backend's side: it lists
decisions, posts for the API and writes the only answers.
"""
