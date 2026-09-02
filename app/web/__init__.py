"""The browser UI.

This file exists so setuptools treats ``app/web`` as a package. Without it
``packages.find`` skipped the directory and ``app/web/static/*`` - the entire
interface - was absent from a non-editable install; it only worked because the
Docker image happened to ship a second copy of the source tree.
"""
