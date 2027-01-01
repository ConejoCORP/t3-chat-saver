"""Icône près de l'horloge de Windows, en ctypes pur.

Réduire la fenêtre la ferme pour de bon : il ne reste que l'icône et la capture.
"""
import ctypes
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from ctypes import wintypes as w

log = logging.getLogger("t3-chat-saver")
u32 = ctypes.WinDLL("user32", use_last_error=True)
shell = ctypes.WinDLL("shell32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
PROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
ENUM = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

WM_CLOSE, WM_DESTROY, WM_TIMER, WM_ICONE = 0x10, 0x02, 0x113, 0x8001
WM_LBUTTONUP, WM_RBUTTONUP = 0x202, 0x205
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 16


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", w.UINT), ("lpfnWndProc", PROC), ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", w.HINSTANCE), ("hIcon", w.HICON), ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH),
                ("lpszMenuName", w.LPCWSTR), ("lpszClassName", w.LPCWSTR)]


class NOTIFYICONDATA(ctypes.Structure):
    _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128), ("dwState", w.DWORD),
                ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256), ("uVersion", w.UINT),
                ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD), ("guidItem", ctypes.c_byte * 16),
                ("hBalloonIcon", w.HICON)]


def _proto(f, res, *args):
    f.restype, f.argtypes = res, args


_proto(u32.DefWindowProcW, LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_proto(u32.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
       ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
_proto(u32.LoadImageW, w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT)
_proto(u32.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_proto(u32.GetMessageW, ctypes.c_int, ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
_proto(u32.DispatchMessageW, LRESULT, ctypes.POINTER(w.MSG))
_proto(u32.SetTimer, ctypes.c_size_t, w.HWND, ctypes.c_size_t, w.UINT, w.LPVOID)
_proto(u32.CreatePopupMenu, w.HMENU)
_proto(u32.AppendMenuW, w.BOOL, w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR)
_proto(u32.SetMenuDefaultItem, w.BOOL, w.HMENU, w.UINT, w.UINT)
_proto(u32.TrackPopupMenu, ctypes.c_int, w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.LPVOID)
_proto(u32.DestroyMenu, w.BOOL, w.HMENU)
_proto(u32.DestroyWindow, w.BOOL, w.HWND)
_proto(u32.EnumWindows, w.BOOL, ENUM, w.LPARAM)
_proto(u32.GetWindowTextW, ctypes.c_int, w.HWND, w.LPWSTR, ctypes.c_int)
_proto(u32.GetClassNameW, ctypes.c_int, w.HWND, w.LPWSTR, ctypes.c_int)
for _f in (u32.IsWindowVisible, u32.IsIconic, u32.SetForegroundWindow):
    _proto(_f, w.BOOL, w.HWND)
_proto(u32.ShowWindow, w.BOOL, w.HWND, ctypes.c_int)
_proto(shell.Shell_NotifyIconW, w.BOOL, w.DWORD, ctypes.POINTER(NOTIFYICONDATA))
_proto(k32.GetModuleHandleW, w.HMODULE, w.LPCWSTR)
_proto(k32.OpenProcess, w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_proto(k32.WaitForSingleObject, w.DWORD, w.HANDLE, w.DWORD)
_proto(k32.CloseHandle, w.BOOL, w.HANDLE)
_proto(k32.GetDriveTypeW, w.UINT, w.LPCWSTR)


def est_reseau(chemin):
    return chemin.startswith("\\\\") or k32.GetDriveTypeW(chemin[:2] + "\\") == 4


def choisir_dossier(titre, question):
    """Fenêtre Windows de choix d'un dossier. Renvoie None si on annule."""
    def guid(texte):
        g = (ctypes.c_byte * 16)()
        ole.CLSIDFromString(texte, g)
        return g

    def appeler(objet, rang, *args, types=()):
        table = ctypes.cast(objet, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *types)(table[rang])(objet, *args)

    ole = ctypes.OleDLL("ole32")
    ole.CoTaskMemFree.argtypes, ole.CoTaskMemFree.restype = [ctypes.c_void_p], None
    ole.CoInitializeEx(None, 2)
    fenetre, element, chemin = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        ole.CoCreateInstance(guid("{DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}"), None, 1,
                             guid("{D57C7288-D4AD-4768-BE02-9D969532D960}"), ctypes.byref(fenetre))
        appeler(fenetre, 9, 0x20 | 0x40 | 0x800, types=[w.DWORD])  # un dossier, réel, qui existe
        appeler(fenetre, 17, question, types=[w.LPCWSTR])
        proprietaire = (fenetres(titre) or [None])[0]
        try:
            appeler(fenetre, 3, proprietaire, types=[w.HWND])
        except OSError as e:
            if e.winerror & 0xFFFFFFFF == 0x800704C7:  # annulé
                return None
            raise
        appeler(fenetre, 20, ctypes.byref(element), types=[ctypes.c_void_p])
        appeler(element, 5, 0x80058000, ctypes.byref(chemin), types=[w.DWORD, ctypes.c_void_p])
        return ctypes.wstring_at(chemin.value)
    finally:
        ole.CoTaskMemFree(chemin)
        for objet in (element, fenetre):
            if objet:
                appeler_release = ctypes.cast(objet, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents[2]
                ctypes.WINFUNCTYPE(w.ULONG, ctypes.c_void_p)(appeler_release)(objet)
        ole.CoUninitialize()


def lien_demarrage(titre):
    """Raccourci qui lance l'appli avec Windows : le même que celui de l'installateur."""
    tampon = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, 7, None, 0, tampon)  # dossier « Démarrage » de ce compte
    return Path(tampon.value) / f"{titre}.lnk"


def lancer_avec_windows(lien, racine, actif):
    """Crée ou retire le raccourci de démarrage. L'appli y démarre réduite près de l'horloge."""
    if not actif:
        lien.unlink(missing_ok=True)
        return
    python = Path(sys.executable).with_name("pythonw.exe")
    env = dict(os.environ, LIEN=str(lien), PROGRAMME=str(python if python.exists() else sys.executable), RACINE=str(racine))
    commande = ("$r = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LIEN); $r.TargetPath = $env:PROGRAMME; "
                "$r.Arguments = '\"' + $env:RACINE + '\\t3save.py\" --reduite'; $r.WorkingDirectory = $env:RACINE; "
                "$r.IconLocation = $env:RACINE + '\\icone.ico'; $r.Save()")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", commande], env=env, capture_output=True, text=True,
                       timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    if r.returncode or not lien.exists():
        log.warning("raccourci de démarrage : %s", r.stderr)
        raise OSError("Windows a refusé le raccourci de démarrage")


def attendre_processus(pid, secondes=30):
    poignee = k32.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if poignee:
        k32.WaitForSingleObject(poignee, secondes * 1000)
        k32.CloseHandle(poignee)


def fenetres(titre):
    """Fenêtres Edge de l'interface (mode application : le titre est exactement celui de la page)."""
    trouvees = []

    @ENUM
    def voir(h, _):
        tampon = ctypes.create_unicode_buffer(256)
        if u32.IsWindowVisible(h) and u32.GetWindowTextW(h, tampon, 256) and tampon.value == titre:
            u32.GetClassNameW(h, tampon, 256)
            if tampon.value.startswith("Chrome_WidgetWin"):
                trouvees.append(h)
        return True

    u32.EnumWindows(voir, 0)
    return trouvees


def montrer(titre):
    """Ramène la fenêtre devant. Renvoie False si elle n'est pas ouverte."""
    ouvertes = fenetres(titre)
    for h in ouvertes[:1]:
        if u32.IsIconic(h):
            u32.ShowWindow(h, 9)  # SW_RESTORE
        u32.SetForegroundWindow(h)
    return bool(ouvertes)


class Icone(threading.Thread):
    """`actions` : liste de (libellé, fonction). La première répond aussi au clic gauche."""

    def __init__(self, titre, chemin_ico, actions, etat, reduite, ranger=lambda: True):
        super().__init__(daemon=True)
        self.titre, self.chemin, self.actions = titre, str(chemin_ico), actions
        self.etat, self.reduite, self.ranger = etat, reduite, ranger
        self.hwnd = None
        self.prete = threading.Event()

    def run(self):
        try:
            self._boucle()
        except Exception:
            log.exception("icône de l'horloge")
        finally:
            self.prete.set()

    def arreter(self):
        if self.hwnd:
            u32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            self.join(5)

    def bulle(self, texte):
        self._notifier(NIM_MODIFY, NIF_INFO, info=texte)

    def _notifier(self, action, drapeaux, info=""):
        d = NOTIFYICONDATA(cbSize=ctypes.sizeof(NOTIFYICONDATA), hWnd=self.hwnd, uID=1, uFlags=drapeaux,
                           uCallbackMessage=WM_ICONE, hIcon=self.hicon)
        d.szTip, d.szInfo, d.szInfoTitle = self.bulle_aide[:127], info[:255], self.titre if info else ""
        return shell.Shell_NotifyIconW(action, ctypes.byref(d))

    def _ajouter(self):
        self._notifier(NIM_ADD, NIF_MESSAGE | NIF_ICON | NIF_TIP)

    def _boucle(self):
        instance = k32.GetModuleHandleW(None)
        self.bulle_aide = self.titre
        self.hicon = u32.LoadImageW(None, self.chemin, 1, u32.GetSystemMetrics(49), u32.GetSystemMetrics(50), 0x10)
        # Windows relance parfois l'explorateur : il faut alors remettre l'icône.
        self.relance = u32.RegisterWindowMessageW("TaskbarCreated")
        self.proc = PROC(self._message)  # garder une référence, sinon Python la libère
        classe = WNDCLASS(lpfnWndProc=self.proc, hInstance=instance, lpszClassName="T3ChatSaverIcone")
        u32.RegisterClassW(ctypes.byref(classe))
        self.hwnd = u32.CreateWindowExW(0, classe.lpszClassName, "T3 Chat Saver (icône)", 0, 0, 0, 0, 0, None, None, instance, None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        self._ajouter()
        u32.SetTimer(self.hwnd, 1, 500, None)
        self.prete.set()
        m = w.MSG()
        while u32.GetMessageW(ctypes.byref(m), None, 0, 0) > 0:
            u32.DispatchMessageW(ctypes.byref(m))

    def _message(self, h, msg, wp, lp):
        try:
            if msg == WM_ICONE:
                if lp == WM_LBUTTONUP:
                    self._agir(0)
                elif lp == WM_RBUTTONUP:
                    self._menu()
                return 0
            if msg == WM_TIMER:
                self._surveiller()
                return 0
            if msg == self.relance:
                self._ajouter()
                return 0
            if msg == WM_CLOSE:
                self._notifier(NIM_DELETE, 0)
                u32.DestroyWindow(h)
                return 0
            if msg == WM_DESTROY:
                u32.PostQuitMessage(0)
                return 0
        except Exception:
            log.exception("message de l'icône")
            return 0
        return u32.DefWindowProcW(h, msg, wp, lp)

    def _surveiller(self):
        aide = f"{self.titre} : {self.etat()}"
        if aide != self.bulle_aide:
            self.bulle_aide = aide
            self._notifier(NIM_MODIFY, NIF_TIP)
        for h in fenetres(self.titre) if self.ranger() else []:
            if u32.IsIconic(h):
                u32.PostMessageW(h, WM_CLOSE, 0, 0)
                self.reduite()

    def _menu(self):
        menu = u32.CreatePopupMenu()
        for i, (nom, _) in enumerate(self.actions):
            u32.AppendMenuW(menu, 0, i + 1, nom)
        u32.SetMenuDefaultItem(menu, 1, 0)
        p = w.POINT()
        u32.GetCursorPos(ctypes.byref(p))
        u32.SetForegroundWindow(self.hwnd)  # sinon le menu ne se ferme pas quand on clique ailleurs
        choix = u32.TrackPopupMenu(menu, 0x100 | 0x2, p.x, p.y, 0, self.hwnd, None)
        u32.PostMessageW(self.hwnd, 0, 0, 0)
        u32.DestroyMenu(menu)
        if choix:
            self._agir(choix - 1)

    def _agir(self, i):
        threading.Thread(target=self.actions[i][1], daemon=True).start()
