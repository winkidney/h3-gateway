"""What a machine that makes clips has to tell and do. Local and Colab have the same methods; there is no base class.

name                 shown in `status` and kept in the task
usable()             it is set up and may be asked at all
render(task, folder) make the clip, or go on waiting for the one with this task's id and attempt; returns the video's
                     path and the seconds it took, None when they are not known. Raises Lost or Failed. Called again
                     after a restart of this service.
"""


class Failed(Exception):
    """The clip failed and would fail again."""


class Lost(Exception):
    """The machine is gone, and with it the clip; another try can work. Never while it may still be making it."""
