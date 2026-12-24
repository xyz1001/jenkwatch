"""Cross-platform desktop notification helper."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys


def _escape_ps(text: str) -> str:
    return text.replace("'", "''").replace("\r", " ").replace("\n", " ")


def _escape_xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


async def send_notification(title: str, message: str) -> None:
    """Send a non-blocking OS desktop notification on Windows, macOS, or Linux."""
    try:
        if sys.platform == "win32":
            t = _escape_ps(_escape_xml(title))
            m = _escape_ps(_escape_xml(message))
            ps_script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
                f"$xml = '<toast><visual><binding template=\"ToastText02\"><text id=\"1\">{t}</text><text id=\"2\">{m}</text></binding></visual></toast>'; "
                "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; "
                "$doc.LoadXml($xml); "
                "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc; "
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('jenkwatch').Show($toast)"
            )
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = await asyncio.create_subprocess_exec(
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                ps_script,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=creationflags,
            )
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        elif sys.platform == "darwin":
            safe_title = title.replace('"', '\\"')
            safe_msg = message.replace('"', '\\"')
            proc = await asyncio.create_subprocess_exec(
                "osascript",
                "-e",
                f'display notification "{safe_msg}" with title "{safe_title}"',
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        else:
            if shutil.which("notify-send"):
                proc = await asyncio.create_subprocess_exec(
                    "notify-send",
                    title,
                    message,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=5.0)
    except Exception:
        # Never crash the TUI if notification delivery fails (e.g. headless SSH)
        pass
