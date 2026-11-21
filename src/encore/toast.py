"""A desktop notification (Windows toast, macOS Notification Center, notify-send elsewhere).

Shown in the background and never waited for: a notification that cannot be shown is only logged.
"""
from __future__ import annotations

import base64
import os
import shutil
import subprocess

from . import IS_MAC, IS_WIN, files

# The text goes in through the environment, so that no quoting can break the script.
_WIN_SCRIPT = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$d = New-Object Windows.Data.Xml.Dom.XmlDocument
$d.LoadXml('<toast><visual><binding template="ToastGeneric"><text/><text/></binding></visual></toast>')
$t = $d.GetElementsByTagName('text')
$null = $t.Item(0).AppendChild($d.CreateTextNode($env:ENCORE_TOAST_TITLE))
$null = $t.Item(1).AppendChild($d.CreateTextNode($env:ENCORE_TOAST_BODY))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
    [Windows.UI.Notifications.ToastNotification]::new($d))
"""


def show(title: str, body: str) -> None:
    env = dict(os.environ, ENCORE_TOAST_TITLE=title, ENCORE_TOAST_BODY=body)
    kw = dict(env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if IS_WIN:
            script = base64.b64encode(_WIN_SCRIPT.encode("utf-16-le")).decode()
            subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", script],
                             creationflags=0x08000000, **kw)  # no window
        elif IS_MAC:
            subprocess.Popen(["osascript", "-e", 'display notification (system attribute "ENCORE_TOAST_BODY") '
                              'with title (system attribute "ENCORE_TOAST_TITLE")'], **kw)
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", title, body], **kw)
        else:
            files.log_event("no way to show a notification here (notify-send not found)")
    except OSError as e:
        files.log_event(f"notification failed: {e}")
