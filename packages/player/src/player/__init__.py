"""Goblin player: a safe gallery/viewer for ZIPs of images and videos.

Keep this import-light (no Qt): multiprocessing (spawn) workers import ``player.thumbs``
and must not pull in the GUI.
"""
