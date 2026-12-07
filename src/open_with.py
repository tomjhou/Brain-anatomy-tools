"""Adds "Open in section assembler" to Explorer's right-click menu for Leica projects (.xlef), for this user.

It is a menu item of its own (HKCU\\Software\\Classes\\SystemFileAssociations\\.xlef\\shell\\...), not an entry under "Open with": Windows lists
Open with entries by the program file they run, and both this and the xlef viewer's entry run cmd.exe (with their .bat), so only one of them
would show; and a second program under Open with would also take away the xlef viewer's place as what a double-click opens (with no default
chosen, Windows then falls back to the program last chosen by hand). An item of its own shows whatever program is the default. On Windows 11
it is under "Show more options" (or Shift+right-click).

INSTALL_APPS_WINDOWS.bat adds it too (install_shortcuts.ps1), but a computer that installed before it existed would not have it. So every
Brain-anatomy-tools program checks at start-up (app_identity.use_app_identity calls ensure_assembler) and adds or repairs it when it is
missing or points at another folder: nothing has to be installed or re-run after an update. uninstall_apps.ps1 takes it away again.
It also removes the Open with entry an earlier version of this file made (see above).

Windows only, not in the packaged .exe; standard library only; it never raises, since a program must start whether or not this worked."""
import glob
import os
import sys

VERB = "JhouLab.SectionAssembler"        # the menu item's key; as in install_shortcuts.ps1 and uninstall_apps.ps1
LABEL = "Open in section assembler"
EXTENSIONS = (".xlef",)                  # steps 1-3 read a Leica project from its .xlef (not .xlif or .lif)
OLD_PROGID = "JhouLab.BrainAnatomyTools.SectionAssembler.File"         # the earlier Open with entry, removed
CLASSES = r"Software\Classes"            # under HKEY_CURRENT_USER (tests: another key)


def _top():
    """The repository's top folder (above src), with the .bat files."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _command(bat):
    """What Explorer runs, as install_shortcuts.ps1 writes it: cmd.exe runs the .bat with the file ("call" keeps its quotes intact)."""
    cmd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    return f'"{cmd}" /c call "{bat}" "%1"'


def _icon(stem):
    """The installer's copy of the icon (%LOCALAPPDATA%\\JhouLab\\icons\\<stem>-<hash>.ico, as the shortcuts use), else the one in src\\icons."""
    copies = sorted(glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "JhouLab", "icons", stem + "-*.ico")))
    return (copies[-1] if copies else os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons", stem + ".ico")) + ",0"


def _read(winreg, path, name=None):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
            return winreg.QueryValueEx(k, name or "")[0]
    except OSError:
        return None


def _set(winreg, path, name, value):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as k:
        winreg.SetValueEx(k, name or "", 0, winreg.REG_SZ, value)


def _delete_tree(winreg, path):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
            subs = []
            while True:
                try:
                    subs.append(winreg.EnumKey(k, len(subs)))
                except OSError:
                    break
        for s in subs:
            _delete_tree(winreg, path + "\\" + s)
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        return True
    except OSError:
        return False


def _remove_old(winreg):
    """The earlier Open with entry (see the top of this file), if it is there. Returns True when something was removed."""
    changed = _delete_tree(winreg, rf"{CLASSES}\{OLD_PROGID}")
    for ext in (".xlef", ".xlif", ".lif"):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{CLASSES}\{ext}\OpenWithProgids", 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, OLD_PROGID)
                changed = True
        except OSError:
            pass
    return changed


def ensure_assembler():
    """Adds the section assembler's item to the right-click menu of .xlef files, or points it at this folder, unless that is so already
    (and removes the earlier Open with entry). Returns True when the registry was changed."""
    try:
        if sys.platform != "win32" or getattr(sys, "frozen", False):
            return False
        import winreg
        changed = _remove_old(winreg)
        bat = os.path.join(_top(), "run-assembler.bat")
        if os.path.isfile(bat):
            command, icon = _command(bat), _icon("section_assembler")
            for ext in EXTENSIONS:
                key = rf"{CLASSES}\SystemFileAssociations\{ext}\shell\{VERB}"
                if _read(winreg, rf"{key}\command") == command and _read(winreg, key) == LABEL:
                    continue
                _set(winreg, key, None, LABEL)
                _set(winreg, key, "Icon", icon)
                _set(winreg, rf"{key}\command", None, command)
                changed = True
        if changed:
            try:    # tells Explorer that file associations changed (SHCNE_ASSOCCHANGED), so that the menu shows it without a sign-out
                import ctypes
                ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
            except Exception:
                pass
        return changed
    except Exception:
        return False
