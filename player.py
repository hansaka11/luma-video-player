"""Luma Player: start it with `python player.py` (optionally followed by video files or folders).

Single-instance mode: if Luma is already running, the files given here (Explorer double-click,
`LumaPlayer.exe <file>`, "Open with") are handed to the running window, which plays them and
comes to the front; this process then exits without opening a window of its own.
"""

import sys


def main():
    # only light modules before we know whether a Luma is already running: handing files over
    # must be quick, and must never flash a second window
    from luma.instance import SingleInstance, create_application, outgoing_paths

    app, argv = create_application(sys.argv)
    paths = outgoing_paths(argv[1:])

    instance = SingleInstance()
    if not instance.claim(paths):
        return 0                    # the running Luma has the files and is coming to the front

    from luma.icons import make_app_icon
    from luma.window import VideoPlayer

    app.setWindowIcon(make_app_icon())
    player = VideoPlayer()
    instance.received.connect(player.open_from_instance)
    player.show()
    if paths:
        player.open_from_instance(paths)     # files (or a link) given to this first launch
    code = app.exec_()
    instance.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
