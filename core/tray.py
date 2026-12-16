"""Windows tray icon with optional Explorer restart notifications."""

import logging

from pystray import Icon
from pystray._util import win32


class WindowsTrayIcon(Icon):
    def _create_window(self, atom):
        # The tray still works if Windows rejects permission for this broadcast.
        handle = win32.CreateWindowEx(
            0, atom, None, win32.WS_POPUP, 0, 0, 0, 0,
            0, None, win32.GetModuleHandle(None), None,
        )
        try:
            win32.ChangeWindowMessageFilterEx(
                handle, win32.WM_TASKBARCREATED, win32.MSGFLT_ALLOW, None,
            )
        except PermissionError:
            logging.getLogger("nexus.tray").info(
                "Windows ограничила оповещения о перезапуске Проводника.",
            )
        return handle
