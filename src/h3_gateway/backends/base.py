"""What a machine that makes clips has to tell and do. All have the same methods; there is no base class.

name                 shown in `status`, kept in the task, and used in `order`
usable()             it is switched on and set up, and may be asked at all
offer(gpus)          what it can do for a clip now: a key such as "local:int8" (start), WAIT (it will be able to soon,
                     hold the clip for it) or None. `why` then says why not. Only Colab looks at `gpus`.
render(task, folder) make the clip, or go on waiting for the one with this task's id and attempt; returns the video's
                     path and the seconds it took, None when they are not known. Raises Lost or Failed. Called again
                     after a restart of this service.
"""

WAIT = "wait"


class Failed(Exception):
    """The clip failed and would fail again."""


class Lost(Exception):
    """The machine is gone, and with it the clip; another try can work. Never while it may still be making it."""
