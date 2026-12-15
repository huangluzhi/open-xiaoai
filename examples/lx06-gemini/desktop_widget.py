"""Modern anti-aliased GDI+ frosted-glass floating orb & global hotkey trigger for 小爱记."""
import ctypes
from ctypes import wintypes
import json
import math
from pathlib import Path
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid
import webbrowser

BASE_URL = "http://127.0.0.1:4400"
LOCAL_DIR = Path(__file__).resolve().parent / ".local"
CONFIG_PATH = LOCAL_DIR / "widget.json"
LOG_PATH = LOCAL_DIR / "widget.log"

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

HOTKEYS = {
    "alt_q": ("Alt + Q", MOD_ALT | MOD_NOREPEAT, 0x51),
    "alt_tilde": ("Alt + ~", MOD_ALT | MOD_NOREPEAT, 0xC0),
    "ctrl_alt_space": ("Ctrl + Alt + Space", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x20),
    "ctrl_shift_m": ("Ctrl + Shift + M", MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, 0x4D),
    "f8": ("F8", MOD_NOREPEAT, 0x77),
}

AGENT_HOTKEYS = {
    "alt_a": ("Alt + A", MOD_ALT | MOD_NOREPEAT, 0x41),
    "alt_s": ("Alt + S", MOD_ALT | MOD_NOREPEAT, 0x53),
    "ctrl_alt_a": ("Ctrl + Alt + A", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x41),
}

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

SPI_GETWORKAREA = 0x0030
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_SETCURSOR = 0x0020
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_MBUTTONUP = 0x0208
WM_MOUSELEAVE = 0x02A3
WM_HOTKEY = 0x0312
WM_APP = 0x8000
WM_APP_STATE = WM_APP + 2
WM_APP_CARET = WM_APP + 3
WM_APP_FLASH = WM_APP + 4
WM_APP_CLICK = WM_APP + 5
WH_MOUSE_LL = 14

IDC_HAND = 32649
IDC_IBEAM = 32513
IDC_SIZENWSE = 32642
IDC_SIZENESW = 32643
IDC_SIZEWE = 32644
IDC_SIZENS = 32645
IDC_SIZEALL = 32646
VK_LBUTTON = 0x01
TME_LEAVE = 0x00000002
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0
AC_SRC_ALPHA = 1
DIB_RGB_COLORS = 0
BI_RGB = 0

MF_STRING = 0x00000000
MF_CHECKED = 0x00000008
MF_POPUP = 0x00000010
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080

OBJID_CARET = 0xFFFFFFF8
OBJID_CLIENT = 0xFFFFFFFC
WM_GETOBJECT = 0x003D
SMTO_ABORTIFHUNG = 0x0002
GA_ROOT = 2
ERROR_ALREADY_EXISTS = 183

SHADOW_PAD = 7
ORB_SIZE = 28
PILL_H = 28
TIMER_FLASH = 2
ALPHA_IDLE = 31
ALPHA_HOVER = 238
ALPHA_ACTIVE = 252

ID_TOGGLE = 1001
ID_FOLLOW = 1002
ID_VOICE_WAKE = 1003
ID_OPEN_PANEL = 1004
ID_QUIT = 1005
ID_TOGGLE_AGENT = 1006
ID_OPEN_TASKS = 1007
ID_RESET_POS = 1008
ID_HOTKEY_BASE = 2000

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
HCURSOR = ctypes.c_void_p
HICON = ctypes.c_void_p
HBRUSH = ctypes.c_void_p
HMENU = ctypes.c_void_p
HBITMAP = ctypes.c_void_p
HDC = ctypes.c_void_p
HINSTANCE = ctypes.c_void_p
GpStatus = ctypes.c_int

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
gdiplus = ctypes.WinDLL("gdiplus", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
oleacc = ctypes.WinDLL("oleacc", use_last_error=True)
ole32 = ctypes.WinDLL("ole32", use_last_error=True)
oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)


class _Point(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _CursorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", HCURSOR),
        ("ptScreenPos", _Point),
    ]


class _MSLLHookStruct(ctypes.Structure):
    _fields_ = [
        ("pt", _Point),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _Size(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


class _RectF(ctypes.Structure):
    _fields_ = [("x", ctypes.c_float), ("y", ctypes.c_float), ("w", ctypes.c_float), ("h", ctypes.c_float)]


class _BlendFunction(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("bmiHeader", _BitmapInfoHeader), ("bmiColors", wintypes.DWORD * 3)]


class _WndClassExW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", HINSTANCE),
        ("hIcon", HICON),
        ("hCursor", HCURSOR),
        ("hbrBackground", HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", HICON),
    ]


class _TrackMouseEvent(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND),
        ("dwHoverTime", wintypes.DWORD),
    ]


class _Msg(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", wintypes.DWORD),
        ("pt", _Point),
    ]


class _GdiplusStartupInput(ctypes.Structure):
    _fields_ = [
        ("GdiplusVersion", wintypes.UINT),
        ("DebugEventCallback", ctypes.c_void_p),
        ("SuppressBackgroundThread", wintypes.BOOL),
        ("SuppressExternalCodecs", wintypes.BOOL),
    ]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _VARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("r1", wintypes.WORD),
        ("r2", wintypes.WORD),
        ("r3", wintypes.WORD),
        ("lVal", ctypes.c_long),
        ("pad", ctypes.c_byte * 12),
    ]


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


IID_IAccessible = _GUID(
    0x618736E0, 0x3C3D, 0x11CF,
    (ctypes.c_ubyte * 8)(0x81, 0x0C, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71),
)


def _make_guid(guid_str):
    b = uuid.UUID(guid_str).bytes_le
    return _GUID(
        int.from_bytes(b[0:4], "little"),
        int.from_bytes(b[4:6], "little"),
        int.from_bytes(b[6:8], "little"),
        (ctypes.c_ubyte * 8)(*b[8:16]),
    )


CLSID_CUIAutomation = _make_guid("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
IID_IUIAutomation = _make_guid("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
IID_TextPattern = _make_guid("{32EBA289-3583-42C9-9C59-3B6D9A1E9B6A}")
IID_TextPattern2 = _make_guid("{506A921A-FCC9-409F-B23B-37EB74106872}")
IID_ValuePattern = _make_guid("{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}")
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, LPARAM)
_ACC_LOCATION = ctypes.WINFUNCTYPE(
    ctypes.c_long, ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_long),
    ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_long),
    _VARIANT,
)
_IUNKNOWN_RELEASE = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

# Win32 bindings
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = HINSTANCE
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.GetCurrentProcessId.restype = wintypes.DWORD

user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WndClassExW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, HMENU, HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(_Msg), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(_Msg)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(_Msg)]
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.LoadCursorW.argtypes = [HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = HCURSOR
user32.SetCursor.argtypes = [HCURSOR]
user32.SetCursor.restype = HCURSOR
user32.SetCapture.argtypes = [wintypes.HWND]
user32.ReleaseCapture.restype = wintypes.BOOL
user32.TrackMouseEvent.argtypes = [ctypes.POINTER(_TrackMouseEvent)]
user32.TrackMouseEvent.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(_Point)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetCursorInfo.argtypes = [ctypes.POINTER(_CursorInfo)]
user32.GetCursorInfo.restype = wintypes.BOOL
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.WindowFromPoint.argtypes = [_Point]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(_Point)]
user32.ScreenToClient.restype = wintypes.BOOL
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.EnumChildWindows.argtypes = [wintypes.HWND, _WNDENUMPROC, LPARAM]
user32.EnumChildWindows.restype = wintypes.BOOL
user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND, wintypes.UINT, WPARAM, LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
]
user32.SendMessageTimeoutW.restype = LRESULT
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_GuiThreadInfo)]
user32.GetGUIThreadInfo.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(_Point)]
user32.ClientToScreen.restype = wintypes.BOOL
user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
user32.SystemParametersInfoW.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, HDC]
user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, HDC, ctypes.POINTER(_Point), ctypes.POINTER(_Size),
    HDC, ctypes.POINTER(_Point), wintypes.COLORREF, ctypes.POINTER(_BlendFunction), wintypes.DWORD,
]
user32.UpdateLayeredWindow.restype = wintypes.BOOL
user32.CreatePopupMenu.restype = HMENU
user32.AppendMenuW.argtypes = [HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.TrackPopupMenuEx.argtypes = [HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
user32.TrackPopupMenuEx.restype = ctypes.c_int
user32.DestroyMenu.argtypes = [HMENU]

gdi32.CreateCompatibleDC.argtypes = [HDC]
gdi32.CreateCompatibleDC.restype = HDC
gdi32.DeleteDC.argtypes = [HDC]
gdi32.CreateDIBSection.argtypes = [
    HDC, ctypes.POINTER(_BitmapInfo), wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = HBITMAP
gdi32.SelectObject.argtypes = [HDC, ctypes.c_void_p]
gdi32.SelectObject.restype = ctypes.c_void_p
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]

oleacc.AccessibleObjectFromWindow.argtypes = [
    wintypes.HWND, wintypes.DWORD, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
]
oleacc.AccessibleObjectFromWindow.restype = ctypes.c_long

ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = ctypes.c_long

oleaut32.SafeArrayGetLBound.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_long)]
oleaut32.SafeArrayGetLBound.restype = ctypes.c_long
oleaut32.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_long)]
oleaut32.SafeArrayGetUBound.restype = ctypes.c_long
oleaut32.SafeArrayAccessData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
oleaut32.SafeArrayAccessData.restype = ctypes.c_long
oleaut32.SafeArrayUnaccessData.argtypes = [ctypes.c_void_p]
oleaut32.SafeArrayUnaccessData.restype = ctypes.c_long
oleaut32.SafeArrayDestroy.argtypes = [ctypes.c_void_p]
oleaut32.SafeArrayDestroy.restype = ctypes.c_long

# GDI+ flat API bindings
gdiplus.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(_GdiplusStartupInput), ctypes.c_void_p]
gdiplus.GdiplusStartup.restype = GpStatus
gdiplus.GdiplusShutdown.argtypes = [ctypes.c_size_t]
gdiplus.GdipCreateFromHDC.argtypes = [HDC, ctypes.POINTER(ctypes.c_void_p)]
gdiplus.GdipCreateFromHDC.restype = GpStatus
gdiplus.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
gdiplus.GdipSetSmoothingMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
gdiplus.GdipSetPixelOffsetMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
gdiplus.GdipSetTextRenderingHint.argtypes = [ctypes.c_void_p, ctypes.c_int]
gdiplus.GdipGraphicsClear.argtypes = [ctypes.c_void_p, wintypes.DWORD]
gdiplus.GdipCreatePath.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
gdiplus.GdipDeletePath.argtypes = [ctypes.c_void_p]
gdiplus.GdipAddPathArc.argtypes = [ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipAddPathLine.argtypes = [ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipClosePathFigure.argtypes = [ctypes.c_void_p]
gdiplus.GdipCreateSolidFill.argtypes = [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
gdiplus.GdipDeleteBrush.argtypes = [ctypes.c_void_p]
gdiplus.GdipCreateLineBrush.argtypes = [
    ctypes.POINTER(_PointF := type("_PointF", (ctypes.Structure,), {"_fields_": [("x", ctypes.c_float), ("y", ctypes.c_float)]})),
    ctypes.POINTER(_PointF), wintypes.DWORD, wintypes.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
]
gdiplus.GdipCreateLineBrush.restype = GpStatus
gdiplus.GdipCreatePen1.argtypes = [wintypes.DWORD, ctypes.c_float, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
gdiplus.GdipDeletePen.argtypes = [ctypes.c_void_p]
gdiplus.GdipFillPath.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
gdiplus.GdipDrawPath.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
gdiplus.GdipFillEllipse.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipCreateFontFamilyFromName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
gdiplus.GdipDeleteFontFamily.argtypes = [ctypes.c_void_p]
gdiplus.GdipCreateFont.argtypes = [ctypes.c_void_p, ctypes.c_float, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
gdiplus.GdipDeleteFont.argtypes = [ctypes.c_void_p]
gdiplus.GdipCreateStringFormat.argtypes = [ctypes.c_int, ctypes.c_ushort, ctypes.POINTER(ctypes.c_void_p)]
gdiplus.GdipDeleteStringFormat.argtypes = [ctypes.c_void_p]
gdiplus.GdipSetStringFormatAlign.argtypes = [ctypes.c_void_p, ctypes.c_int]
gdiplus.GdipSetStringFormatLineAlign.argtypes = [ctypes.c_void_p, ctypes.c_int]
gdiplus.GdipMeasureString.argtypes = [
    ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p,
    ctypes.POINTER(_RectF), ctypes.c_void_p, ctypes.POINTER(_RectF), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
]
gdiplus.GdipDrawString.argtypes = [
    ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p,
    ctypes.POINTER(_RectF), ctypes.c_void_p, ctypes.c_void_p,
]


def _com_vcall(obj, idx, restype, *argtypes):
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0]
    fn = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[idx]
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn)


def _com_release(obj):
    if obj and getattr(obj, "value", obj):
        try:
            ptr = obj.value if hasattr(obj, "value") else obj
            _com_vcall(ptr, 2, ctypes.c_ulong)(ptr)
        except Exception:
            pass


def _read_uia_rects(psa):
    if not psa or not getattr(psa, "value", psa):
        return []
    ptr = psa.value if hasattr(psa, "value") else psa
    vals = []
    try:
        lb, ub = ctypes.c_long(), ctypes.c_long()
        if oleaut32.SafeArrayGetLBound(ptr, 1, ctypes.byref(lb)) != 0:
            return []
        if oleaut32.SafeArrayGetUBound(ptr, 1, ctypes.byref(ub)) != 0:
            return []
        count = ub.value - lb.value + 1
        if count >= 4:
            data_ptr = ctypes.c_void_p()
            if oleaut32.SafeArrayAccessData(ptr, ctypes.byref(data_ptr)) == 0 and data_ptr.value:
                try:
                    arr = ctypes.cast(data_ptr.value, ctypes.POINTER(ctypes.c_double))
                    vals = [float(arr[i]) for i in range(4)]
                finally:
                    oleaut32.SafeArrayUnaccessData(ptr)
    finally:
        oleaut32.SafeArrayDestroy(ptr)
    return vals


def _argb(a, r, g, b):
    return ((a & 0xFF) << 24) | ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def _lerp_color(a, c1, c2, t):
    r = round(c1[0] + (c2[0] - c1[0]) * t)
    g = round(c1[1] + (c2[1] - c1[1]) * t)
    b = round(c1[2] + (c2[2] - c1[2]) * t)
    return _argb(a, r, g, b)


def _pill_path(x, y, w, h, r):
    path = ctypes.c_void_p()
    gdiplus.GdipCreatePath(0, ctypes.byref(path))
    d = min(r * 2.0, w, h)
    gdiplus.GdipAddPathArc(path, x, y, d, d, 180.0, 90.0)
    gdiplus.GdipAddPathArc(path, x + w - d, y, d, d, 270.0, 90.0)
    gdiplus.GdipAddPathArc(path, x + w - d, y + h - d, d, d, 0.0, 90.0)
    gdiplus.GdipAddPathArc(path, x, y + h - d, d, d, 90.0, 90.0)
    gdiplus.GdipClosePathFigure(path)
    return path


def _sparkle_path(cx, cy, r_outer, r_inner):
    path = ctypes.c_void_p()
    gdiplus.GdipCreatePath(0, ctypes.byref(path))
    pts = [
        (cx, cy - r_outer),
        (cx + r_inner, cy - r_inner),
        (cx + r_outer, cy),
        (cx + r_inner, cy + r_inner),
        (cx, cy + r_outer),
        (cx - r_inner, cy + r_inner),
        (cx - r_outer, cy),
        (cx - r_inner, cy - r_inner),
    ]
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        gdiplus.GdipAddPathLine(path, float(x1), float(y1), float(x2), float(y2))
    gdiplus.GdipClosePathFigure(path)
    return path


def _log(message):
    try:
        LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except Exception:
        pass


def _work_area():
    rect = wintypes.RECT()
    if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, 1920, 1040


def _virtual_bounds():
    vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) or 1920
    vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN) or 1080
    return vx, vy, vw, vh


def _enable_dpi_awareness():
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except Exception:
            pass


def _api(path, payload=None, timeout=2.5):
    headers = {"X-LX06": "1"}
    data = None
    method = "GET"
    if payload is not None:
        method = "POST"
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = Request(f"{BASE_URL}/api/{path}", data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        try:
            msg = json.loads(err.read().decode("utf-8")).get("error", f"HTTP {err.code}")
        except Exception:
            msg = f"HTTP {err.code}"
        raise RuntimeError(msg) from None
    except URLError:
        raise RuntimeError("服务未连接") from None


def _load_config():
    if CONFIG_PATH.is_file():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_config(cfg):
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


class GlassVoiceOrb:
    """Event-driven orb: no animation timers, hidden while the service is unavailable."""

    def __init__(self):
        self.cfg = _load_config()
        self.hotkey_key = self.cfg.get("hotkey", "alt_q")
        if self.hotkey_key not in HOTKEYS:
            self.hotkey_key = "alt_q"
        self.agent_hotkey_key = self.cfg.get("agent_hotkey", "alt_a")
        if self.agent_hotkey_key not in AGENT_HOTKEYS:
            self.agent_hotkey_key = "alt_a"
        self.follow_caret = bool(self.cfg.get("follow_caret", True))

        _, _, work_r, work_b = _work_area()
        self.dock_x = int(self.cfg.get("dock_x", max(40, work_r - 84)))
        self.dock_y = int(self.cfg.get("dock_y", max(40, work_b - 76)))
        self.cur_x = self.dock_x
        self.cur_y = self.dock_y
        self.cur_w = ORB_SIZE + SHADOW_PAD * 2
        self.cur_h = ORB_SIZE + SHADOW_PAD * 2

        self._hovered = False
        self._dragging = False
        self._moved = False
        self._drag_start = (0, 0)
        self._drag_win = (0, 0)
        self._tracking_leave = False
        self._visible = False
        self._selection = False
        self._translating = False
        self._flash_kind = "flash"

        self._state = {}
        self._offline = True
        self._flash_text = ""
        self._flash_until = 0.0
        self._caret_info = None
        self._caret_fg = None
        self._pending_probe = None
        self._last_diag_fg = None
        self._woken_hwnds = set()
        self._running = True
        self._last_render_key = None

        self._gdip_token = ctypes.c_size_t()
        si = _GdiplusStartupInput(1, None, False, False)
        st = gdiplus.GdiplusStartup(ctypes.byref(self._gdip_token), ctypes.byref(si), None)
        self._gdip_ok = (st == 0)

        self._hand_cursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_HAND))
        self._wndproc = WNDPROC(self._on_message)
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = "LX06VoiceOrbWindow"
        wc = _WndClassExW(
            cbSize=ctypes.sizeof(_WndClassExW), style=0, lpfnWndProc=self._wndproc,
            cbClsExtra=0, cbWndExtra=0, hInstance=hinst, hIcon=None, hCursor=self._hand_cursor,
            hbrBackground=None, lpszMenuName=None, lpszClassName=cls_name, hIconSm=None,
        )
        user32.RegisterClassExW(ctypes.byref(wc))

        ex_style = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        self.hwnd = user32.CreateWindowExW(
            ex_style, cls_name, "小爱记悬浮按钮", WS_POPUP,
            self.cur_x - SHADOW_PAD, self.cur_y - SHADOW_PAD, self.cur_w, self.cur_h,
            None, None, hinst, None,
        )

        self._register_initial_hotkey()
        self._render_if_needed(force=True)
        _log(
            f"started pid={kernel32.GetCurrentProcessId()} hwnd={self.hwnd} "
            f"gdiplus={'ok' if self._gdip_ok else st} orb=({ORB_SIZE},{ORB_SIZE}) "
            f"alpha_idle={ALPHA_IDLE} hotkey={HOTKEYS[self.hotkey_key][0]} "
            f"visibility=hidden"
        )

        threading.Thread(target=self._poll_loop, daemon=True).start()
        threading.Thread(target=self._caret_loop, daemon=True).start()

    # ---- hotkey -------------------------------------------------------
    def _register_initial_hotkey(self):
        current = self.hotkey_key
        _, mod, vk = HOTKEYS[current]
        registered = bool(user32.RegisterHotKey(self.hwnd, 1, mod, vk))
        if not registered:
            for fallback in HOTKEYS:
                if fallback == current:
                    continue
                _, fmod, fvk = HOTKEYS[fallback]
                if user32.RegisterHotKey(self.hwnd, 1, fmod, fvk):
                    registered = True
                    current = fallback
                    self.hotkey_key = fallback
                    self.cfg["hotkey"] = fallback
                    _save_config(self.cfg)
                    break
        _log(f"hotkey key={current} label={HOTKEYS[current][0]} registered={registered}")

        acurrent = self.agent_hotkey_key
        _, amod, avk = AGENT_HOTKEYS[acurrent]
        areg = bool(user32.RegisterHotKey(self.hwnd, 2, amod, avk))
        if not areg:
            for fallback in AGENT_HOTKEYS:
                if fallback == acurrent:
                    continue
                _, fmod, fvk = AGENT_HOTKEYS[fallback]
                if user32.RegisterHotKey(self.hwnd, 2, fmod, fvk):
                    areg = True
                    acurrent = fallback
                    self.agent_hotkey_key = fallback
                    self.cfg["agent_hotkey"] = fallback
                    _save_config(self.cfg)
                    break
        _log(f"agent_hotkey key={acurrent} label={AGENT_HOTKEYS[acurrent][0]} registered={areg}")

    def _change_hotkey(self, key):
        if key not in HOTKEYS or key == self.hotkey_key:
            return
        _, mod, vk = HOTKEYS[key]
        user32.UnregisterHotKey(self.hwnd, 1)
        if user32.RegisterHotKey(self.hwnd, 1, mod, vk):
            self.hotkey_key = key
            self.cfg["hotkey"] = key
            _save_config(self.cfg)
            self._flash(HOTKEYS[key][0], 1.5)
        else:
            _, omod, ovk = HOTKEYS[self.hotkey_key]
            user32.RegisterHotKey(self.hwnd, 1, omod, ovk)
            self._flash("快捷键被占用", 2.0)

    def _flash(self, text, seconds=2.0, kind="flash"):
        self._flash_kind = kind
        self._flash_text = text
        self._flash_until = time.monotonic() + seconds
        user32.PostMessageW(self.hwnd, WM_APP_FLASH, int(seconds * 1000), 0)

    # ---- background workers (post messages only on real changes) ------
    def _available(self, state):
        if self._offline or not state:
            return False
        if not state.get("bridge") or not state.get("asr"):
            return False
        dw = state.get("device_wake") or {}
        return bool(state.get("active") or state.get("triggering") or state.get("waking") or dw.get("online"))

    def _poll_loop(self):
        last_key = None
        while self._running:
            busy = False
            try:
                state = _api("state", timeout=1.5)
                self._offline = False
                self._state = state
                busy = bool(state.get("active") or state.get("triggering"))
            except Exception:
                self._offline = True
                self._state = {}
            level = int(self._state.get("level", 0) or 0)
            key = (self._available(self._state), self._state.get("active", ""), bool(self._state.get("triggering")),
                   self._state.get("trigger_mode", ""), bool(self._state.get("announcing")),
                   self._state.get("partial", ""), 0 if level < 8 else (1 if level < 35 else 2))
            if key != last_key:
                last_key = key
                user32.PostMessageW(self.hwnd, WM_APP_STATE, 0, 0)
            time.sleep(0.3 if busy else (2.0 if key[0] else 3.0))

    def _apply_probe(self):
        if not self._pending_probe:
            return
        fg, found = self._pending_probe
        if fg != user32.GetForegroundWindow() or self._dragging:
            return
        self._caret_fg = fg if found else None
        self._caret_info = found[:3] if found else None
        self._selection = bool(found and found[3] == "selection")
        self._apply_state()

    def _caret_loop(self):
        initialized = ole32.CoInitializeEx(None, 0)  # UI Automation worker: MTA
        uia = ctypes.c_void_p()
        hr_uia = ole32.CoCreateInstance(
            ctypes.byref(CLSID_CUIAutomation), None, 1, ctypes.byref(IID_IUIAutomation), ctypes.byref(uia),
        )
        if hr_uia != 0 or not uia.value:
            uia = None
        try:
            misses = 0
            while self._running:
                if self._dragging:
                    time.sleep(0.15)
                    continue

                fg = user32.GetForegroundWindow()
                vx, vy, vw, vh = _virtual_bounds()
                try:
                    found = self._probe_caret(uia, fg, vx, vy, vw, vh)
                except Exception as err:
                    found = None
                    if fg != self._last_diag_fg:
                        self._last_diag_fg = fg
                        _log(f"caret_diag fg={fg} err={type(err).__name__}:{err}")

                if found:
                    misses = 0
                    changed = (found[:3] != self._caret_info or fg != self._caret_fg
                               or (found[3] == "selection") != self._selection)
                else:
                    misses += 1
                    changed = self._caret_info is not None and (fg != self._caret_fg or misses >= 2)
                if changed:
                    self._pending_probe = (fg, found)
                    user32.PostMessageW(self.hwnd, WM_APP_CARET, 0, 0)
                time.sleep(0.09 if found else 0.16)
        finally:
            if uia is not None:
                _com_release(uia)
            if initialized in (0, 1):
                ole32.CoUninitialize()

    def _rect_from_uia_range(self, rng, vx, vy, vw, vh):
        if not rng or not getattr(rng, "value", rng):
            return None
        ptr = rng.value if hasattr(rng, "value") else rng

        def _extract(rptr):
            psa = ctypes.c_void_p()
            hr = _com_vcall(rptr, 10, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(rptr, ctypes.byref(psa))
            if hr != 0 or not psa.value:
                return None
            vals = _read_uia_rects(psa)
            if len(vals) < 4:
                return None
            left, top, width, height = vals
            if 4 <= height <= 160 and vx <= left <= vx + vw and vy <= top <= vy + vh:
                return int(left + min(max(width, 0.0), 40.0)), int(top), int(height)
            return None

        res = _extract(ptr)
        if res is not None:
            return res
        for unit in (0, 3):  # Character=0, Line=3 for collapsed caret ranges
            cloned = ctypes.c_void_p()
            if _com_vcall(ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ptr, ctypes.byref(cloned)) == 0 and cloned.value:
                try:
                    if _com_vcall(cloned.value, 6, ctypes.c_long, ctypes.c_int)(cloned.value, unit) == 0:
                        res = _extract(cloned.value)
                        if res is not None:
                            return res
                finally:
                    _com_release(cloned)
        return None

    def _focused_range(self, uia, bounds, read=False):
        """Only fetch a BSTR after the user explicitly clicks the translate control."""
        pointer = ctypes.c_void_p
        out = ctypes.POINTER(pointer)
        number = ctypes.c_int
        ref = ctypes.byref
        owned = []

        def query(obj, index, types=(), args=()):
            value = pointer()
            hr = _com_vcall(obj, index, ctypes.c_long, *types, out)(obj, *args, ref(value))
            if hr == 0 and value.value:
                owned.append(value)
                return value.value

        def prop(obj, index, default=0):
            value = number()
            hr = _com_vcall(obj, index, ctypes.c_long, ctypes.POINTER(number))(obj, ref(value))
            return value.value if hr == 0 else default

        try:
            if not uia:
                return None
            elem = query(uia.value, 8)
            if not elem:
                return None
            if prop(elem, 35):
                return "excluded"
            kind = prop(elem, 21)
            if not prop(elem, 26):
                return None
            def pattern(pid, iid):
                return query(elem, 14, (number, ctypes.POINTER(_GUID)), (pid, ref(iid)))
            text = pattern(10014, IID_TextPattern)
            selected = query(text, 5) if text else None
            rng = query(selected, 4, (number,), (0,)) if selected and prop(selected, 3) else None
            if rng:
                order = number()
                hr = _com_vcall(rng, 5, ctypes.c_long, number, pointer, number, ctypes.POINTER(number))(
                    rng, 0, rng, 1, ref(order))
                if hr == 0 and order.value != 0:
                    if read:
                        data = pointer()
                        hr = _com_vcall(rng, 12, ctypes.c_long, number, out)(rng, 4001, ref(data))
                        if hr == 0 and data.value:
                            try:
                                return ctypes.wstring_at(data.value)
                            finally:
                                oleaut32.SysFreeString(data)
                        return None
                    location = self._rect_from_uia_range(rng, *bounds)
                    if location:
                        return (*location, "selection")
            if read:
                return None
            value = pattern(10002, IID_ValuePattern)
            if value and prop(value, 5, 1):
                return "excluded"
            editable = kind in (50003, 50004) or bool(value)
            if rng and not editable:
                attr = _VARIANT()
                hr = _com_vcall(rng, 9, ctypes.c_long, number, ctypes.POINTER(_VARIANT))(
                    rng, 40015, ref(attr))
                if hr == 0:
                    try:
                        editable = attr.vt == 11 and not (attr.lVal & 65535)
                    finally:
                        oleaut32.VariantClear(ref(attr))
            if not editable:
                return None
            tp2 = pattern(10024, IID_TextPattern2)
            if tp2:
                active = wintypes.BOOL()
                caret = query(tp2, 10, (ctypes.POINTER(wintypes.BOOL),), (ref(active),))
                if active.value and caret:
                    location = self._rect_from_uia_range(caret, *bounds)
                    if location:
                        return (*location, "uia_caret")
            if rng:
                location = self._rect_from_uia_range(rng, *bounds)
                if location:
                    return (*location, "uia_sel")
            rect = wintypes.RECT()
            hr = _com_vcall(elem, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(elem, ref(rect))
            if hr == 0 and rect.right > rect.left and 14 <= rect.bottom - rect.top <= 360:
                return rect.left + 12, rect.top + 6, 20, "uia_edit"
        finally:
            for interface in reversed(owned):
                _com_release(interface)

    def _probe_caret(self, uia, fg, vx, vy, vw, vh):
        if not fg or fg == self.hwnd:
            return None
        hit = self._focused_range(uia, (vx, vy, vw, vh))
        if hit == "excluded":
            return None
        if hit and hit[3] == "selection":
            return hit
        tid = user32.GetWindowThreadProcessId(fg, None)
        info = _GuiThreadInfo(cbSize=ctypes.sizeof(_GuiThreadInfo))
        if tid and user32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndCaret:
            rc = info.rcCaret
            pt = _Point(rc.left, rc.top)
            if rc.bottom > rc.top and user32.ClientToScreen(info.hwndCaret, ctypes.byref(pt)):
                return pt.x, pt.y, max(12, rc.bottom - rc.top), "gti"
        return hit

    def _translate(self):
        if self._translating:
            return
        self._translating = True
        owner = self._caret_fg
        def worker():
            from widget_translate import translate
            automation = ctypes.c_void_p()
            ole32.CoInitializeEx(None, 0)
            try:
                ole32.CoCreateInstance(ctypes.byref(CLSID_CUIAutomation), None, 1,
                                       ctypes.byref(IID_IUIAutomation), ctypes.byref(automation))
                if user32.GetForegroundWindow() != owner:
                    return
                selected = self._focused_range(automation, _virtual_bounds(), read=True)
                if not selected or selected == "excluded" or user32.GetForegroundWindow() != owner:
                    self._flash("请重新选择文字")
                    return
                self._flash("翻译中", 2, "translation")
                result = translate(selected)
                user32.MessageBoxW(None, result, "小爱译 · 翻译结果", 0x40000)
            except (RuntimeError, ValueError) as error:
                self._flash(str(error)[:20], 3)
            finally:
                _com_release(automation)
                ole32.CoUninitialize()
                self._translating = False
        threading.Thread(target=worker, daemon=True).start()

    # ---- rendering ----------------------------------------------------
    def _visual_state(self):
        state = self._state
        if time.monotonic() < self._flash_until and self._flash_text:
            return self._flash_kind, self._flash_text
        if self._selection:
            return "translation", "翻译"
        active = state.get("active", "")
        if active in ("text", "both"):
            preview = state.get("partial") or (state.get("lines")[-1]["text"] if state.get("lines") else "")
            tail = preview[-8:] if len(preview) > 8 else preview
            return "text_active", f"记 · {tail}" if tail else "记 · 听写中…"
        if state.get("triggering") and state.get("trigger_mode") == "text":
            return "text_waking", "记 · 唤醒中…"
        return "idle", ""

    def _measure_text(self, graphics, text, font, fmt):
        layout = _RectF(0.0, 0.0, 300.0, float(PILL_H))
        bounds = _RectF()
        gdiplus.GdipMeasureString(graphics, text, len(text), font, ctypes.byref(layout), fmt, ctypes.byref(bounds), None, None)
        return bounds.w

    def _render_if_needed(self, force=False):
        mode, text = self._visual_state()
        level = int(self._state.get("level", 0) or 0)
        bucket = 0 if level < 8 else (1 if level < 35 else 2)
        key = (mode, text, self._hovered, bucket if mode in ("text_active", "agent_active") else 0)
        if not force and key == self._last_render_key:
            return False
        self._last_render_key = key
        hovered = self._hovered

        screen_dc = user32.GetDC(None)
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        dib = old_bmp = g = None
        family = font = fmt = None
        try:
            pill_w = ORB_SIZE
            pill_h = ORB_SIZE
            if text:
                bmi_tmp = _BitmapInfo()
                bmi_tmp.bmiHeader.biSize = ctypes.sizeof(_BitmapInfoHeader)
                bmi_tmp.bmiHeader.biWidth = 1
                bmi_tmp.bmiHeader.biHeight = -1
                bmi_tmp.bmiHeader.biPlanes = 1
                bmi_tmp.bmiHeader.biBitCount = 32
                bits = ctypes.c_void_p()
                tmp_dib = gdi32.CreateDIBSection(screen_dc, ctypes.byref(bmi_tmp), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
                tmp_old = gdi32.SelectObject(mem_dc, tmp_dib)
                g_tmp = ctypes.c_void_p()
                gdiplus.GdipCreateFromHDC(mem_dc, ctypes.byref(g_tmp))
                family = ctypes.c_void_p()
                gdiplus.GdipCreateFontFamilyFromName("Microsoft YaHei UI", None, ctypes.byref(family))
                font = ctypes.c_void_p()
                gdiplus.GdipCreateFont(family, 11.5, 0, 2, ctypes.byref(font))
                fmt = ctypes.c_void_p()
                gdiplus.GdipCreateStringFormat(0, 0, ctypes.byref(fmt))
                gdiplus.GdipSetStringFormatAlign(fmt, 0)
                gdiplus.GdipSetStringFormatLineAlign(fmt, 1)
                tw = self._measure_text(g_tmp, text, font, fmt)
                gdiplus.GdipDeleteGraphics(g_tmp)
                gdi32.SelectObject(mem_dc, tmp_old)
                gdi32.DeleteObject(tmp_dib)
                pill_h = PILL_H
                pill_w = max(96, min(260, math.ceil(34 + tw + 14)))

            cw = pill_w + SHADOW_PAD * 2
            ch = pill_h + SHADOW_PAD * 2
            self.cur_w, self.cur_h = cw, ch

            bmi = _BitmapInfo()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BitmapInfoHeader)
            bmi.bmiHeader.biWidth = cw
            bmi.bmiHeader.biHeight = -ch
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB
            bits = ctypes.c_void_p()
            dib = gdi32.CreateDIBSection(screen_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
            old_bmp = gdi32.SelectObject(mem_dc, dib)

            g = ctypes.c_void_p()
            gdiplus.GdipCreateFromHDC(mem_dc, ctypes.byref(g))
            gdiplus.GdipSetSmoothingMode(g, 4)
            gdiplus.GdipSetPixelOffsetMode(g, 4)
            gdiplus.GdipSetTextRenderingHint(g, 4)
            gdiplus.GdipGraphicsClear(g, 0)

            sx = float(SHADOW_PAD)
            sy = float(SHADOW_PAD)
            sw = float(pill_w)
            sh = float(pill_h)
            rad = sh / 2.0

            for spread, dy, alpha in ((2.5, 2.0, 34), (1.2, 1.0, 52)):
                sp = _pill_path(sx - spread * 0.5, sy + dy - spread * 0.3, sw + spread, sh + spread, rad + spread * 0.5)
                sb = ctypes.c_void_p()
                gdiplus.GdipCreateSolidFill(_argb(alpha, 0, 0, 0), ctypes.byref(sb))
                gdiplus.GdipFillPath(g, sb, sp)
                gdiplus.GdipDeleteBrush(sb)
                gdiplus.GdipDeletePath(sp)

            if mode == "translation":
                bg_top, bg_bot = _argb(245, 0, 117, 115), _argb(245, 0, 70, 73)
                rim_col, rim_w = _argb(240, 76, 225, 202), 1.4
            elif mode in ("agent_active", "agent_waking"):
                bg_top, bg_bot = _argb(242, 49, 40, 99), _argb(242, 26, 23, 59)
                rim_col = _argb(240, 129, 140, 248)
                rim_w = 1.5
            elif mode == "announcing":
                bg_top, bg_bot = _argb(240, 22, 59, 56), _argb(240, 15, 36, 35)
                rim_col = _argb(235, 20, 184, 166)
                rim_w = 1.3
            elif mode == "live_active":
                bg_top, bg_bot = _argb(240, 27, 53, 74), _argb(240, 18, 33, 48)
                rim_col = _argb(235, 56, 189, 248)
                rim_w = 1.3
            else:
                bg_top, bg_bot = _argb(242, 44, 44, 52), _argb(242, 22, 22, 28)
                if mode == "text_active":
                    rim_col = _argb(235, 255, 107, 61)
                elif mode in ("text_waking", "flash"):
                    rim_col = _argb(230, 245, 166, 35)
                elif mode == "busy":
                    rim_col = _argb(145, 142, 142, 147)
                elif hovered:
                    rim_col = _argb(235, 255, 112, 67)
                else:
                    rim_col = _argb(195, 255, 118, 72)
                rim_w = 1.35

            p1 = _PointF(0.0, sy)
            p2 = _PointF(0.0, sy + sh)
            grad = ctypes.c_void_p()
            gdiplus.GdipCreateLineBrush(ctypes.byref(p1), ctypes.byref(p2), bg_top, bg_bot, 0, ctypes.byref(grad))
            bp = _pill_path(sx, sy, sw, sh, rad)
            gdiplus.GdipFillPath(g, grad, bp)
            gdiplus.GdipDeleteBrush(grad)

            pen = ctypes.c_void_p()
            gdiplus.GdipCreatePen1(rim_col, rim_w, 2, ctypes.byref(pen))
            gdiplus.GdipDrawPath(g, pen, bp)
            gdiplus.GdipDeletePen(pen)
            gdiplus.GdipDeletePath(bp)

            cx = sx + sh / 2.0
            cy = sy + sh / 2.0
            if mode in ("agent_active", "agent_waking"):
                r_out = 7.4 if (mode == "agent_active" and bucket > 0) else 6.4
                r_in = r_out * 0.34
                sp_path = _sparkle_path(cx - 0.6, cy + 0.4, r_out, r_in)
                sp_brush = ctypes.c_void_p()
                gdiplus.GdipCreateSolidFill(_argb(255, 165, 180, 252), ctypes.byref(sp_brush))
                gdiplus.GdipFillPath(g, sp_brush, sp_path)
                gdiplus.GdipDeleteBrush(sp_brush)
                gdiplus.GdipDeletePath(sp_path)

                dot_brush = ctypes.c_void_p()
                dot_col = _argb(255, 56, 189, 248) if mode == "agent_active" else _argb(220, 199, 210, 254)
                gdiplus.GdipCreateSolidFill(dot_col, ctypes.byref(dot_brush))
                gdiplus.GdipFillEllipse(g, dot_brush, cx + 4.3, cy - 6.3, 3.0, 3.0)
                gdiplus.GdipDeleteBrush(dot_brush)
            elif mode == "translation":
                ink = ctypes.c_void_p()
                gdiplus.GdipCreateSolidFill(_argb(255, 185, 255, 240), ctypes.byref(ink))
                box = _RectF(sx, sy, sh, sh)
                gdiplus.GdipSetStringFormatAlign(fmt, 1)
                gdiplus.GdipDrawString(g, "文", 1, font, ctypes.byref(box), fmt, ink)
                gdiplus.GdipSetStringFormatAlign(fmt, 0)
                gdiplus.GdipDeleteBrush(ink)
            elif mode in ("announcing", "live_active"):
                ring_col = _argb(245, 45, 212, 191) if mode == "announcing" else _argb(245, 56, 189, 248)
                ring_pen = ctypes.c_void_p()
                gdiplus.GdipCreatePen1(ring_col, 1.5, 2, ctypes.byref(ring_pen))
                rp = _pill_path(cx - 5.8, cy - 5.8, 11.6, 11.6, 5.8)
                gdiplus.GdipDrawPath(g, ring_pen, rp)
                gdiplus.GdipDeletePath(rp)
                gdiplus.GdipDeletePen(ring_pen)
                core_brush = ctypes.c_void_p()
                gdiplus.GdipCreateSolidFill(ring_col, ctypes.byref(core_brush))
                gdiplus.GdipFillEllipse(g, core_brush, cx - 2.6, cy - 2.6, 5.2, 5.2)
                gdiplus.GdipDeleteBrush(core_brush)
            elif mode == "flash":
                fb = ctypes.c_void_p()
                gdiplus.GdipCreateSolidFill(_argb(255, 245, 166, 35), ctypes.byref(fb))
                gdiplus.GdipFillEllipse(g, fb, cx - 3.8, cy - 3.8, 7.6, 7.6)
                gdiplus.GdipDeleteBrush(fb)
            else:
                bar_w = 2.3
                if mode == "text_active":
                    heights = ((4.5, 6.5, 4.5), (6.0, 10.0, 6.0), (8.0, 13.0, 8.0))[bucket]
                elif mode == "text_waking":
                    heights = (7.0, 11.0, 7.0)
                else:
                    heights = (6.0, 11.0, 6.0)
                for idx, (dx, bh) in enumerate(zip((-4.4, 0.0, 4.4), heights)):
                    if mode == "text_active":
                        col = _argb(255, 61, 220, 132) if (idx == 1 and bucket) else _argb(255, 255, 118, 72)
                    elif mode == "text_waking":
                        col = _argb(255, 245, 166, 35)
                    elif mode == "busy":
                        col = _argb(180, 142, 142, 147)
                    elif idx == 1:
                        col = _argb(255, 255, 122, 77)
                    else:
                        col = _argb(245, 242, 242, 247)
                    bar_path = _pill_path(cx + dx - bar_w / 2.0, cy - bh / 2.0, bar_w, bh, bar_w / 2.0)
                    bar_brush = ctypes.c_void_p()
                    gdiplus.GdipCreateSolidFill(col, ctypes.byref(bar_brush))
                    gdiplus.GdipFillPath(g, bar_brush, bar_path)
                    gdiplus.GdipDeleteBrush(bar_brush)
                    gdiplus.GdipDeletePath(bar_path)

            if text and font is not None:
                tb = ctypes.c_void_p()
                gdiplus.GdipCreateSolidFill(_argb(245, 245, 245, 247), ctypes.byref(tb))
                rect = _RectF(sx + sh + 2.0, sy, sw - sh - 10.0, sh)
                gdiplus.GdipDrawString(g, text, len(text), font, ctypes.byref(rect), fmt, tb)
                gdiplus.GdipDeleteBrush(tb)

            if mode == "idle":
                alpha = ALPHA_HOVER if hovered else ALPHA_IDLE
            elif mode == "busy":
                alpha = 185 if hovered else ALPHA_IDLE
            else:
                alpha = ALPHA_ACTIVE
            pt_dst = _Point(self.cur_x - SHADOW_PAD, self.cur_y - SHADOW_PAD)
            sz = _Size(cw, ch)
            pt_src = _Point(0, 0)
            blend = _BlendFunction(AC_SRC_OVER, 0, alpha, AC_SRC_ALPHA)
            user32.UpdateLayeredWindow(
                self.hwnd, screen_dc, ctypes.byref(pt_dst), ctypes.byref(sz),
                mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA,
            )
            return True
        finally:
            if fmt:
                gdiplus.GdipDeleteStringFormat(fmt)
            if font:
                gdiplus.GdipDeleteFont(font)
            if family:
                gdiplus.GdipDeleteFontFamily(family)
            if g:
                gdiplus.GdipDeleteGraphics(g)
            if old_bmp and dib:
                gdi32.SelectObject(mem_dc, old_bmp)
            if dib:
                gdi32.DeleteObject(dib)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, screen_dc)

    # ---- event handlers -----------------------------------------------
    def _target_position(self):
        caret = self._caret_info if self.follow_caret else None
        vis_w = self.cur_w - SHADOW_PAD * 2
        vis_h = self.cur_h - SHADOW_PAD * 2
        if caret is None:
            wl, wt, wr, wb = _work_area()
            dx = max(wl + 8, min(wr - vis_w - 8, self.dock_x))
            dy = max(wt + 8, min(wb - vis_h - 8, self.dock_y))
            return int(dx), int(dy)
        vx, vy, vw, vh = _virtual_bounds()
        cx, cy, ch = caret
        tx = cx + 12
        ty = cy - vis_h - 6
        if ty < vy + 8:
            ty = cy + ch + 6
        tx = max(vx + 4, min(vx + vw - vis_w - 4, tx))
        ty = max(vy + 4, min(vy + vh - vis_h - 4, ty))
        return int(tx), int(ty)

    def _snap(self, ensure_topmost=False):
        if self._dragging:
            return
        tx, ty = self._target_position()
        if (tx, ty) != (self.cur_x, self.cur_y):
            self.cur_x, self.cur_y = tx, ty
            user32.SetWindowPos(
                self.hwnd, wintypes.HWND(HWND_TOPMOST), tx - SHADOW_PAD, ty - SHADOW_PAD, 0, 0,
                SWP_NOSIZE | SWP_NOACTIVATE,
            )
        elif ensure_topmost and self._visible:
            user32.SetWindowPos(
                self.hwnd, wintypes.HWND(HWND_TOPMOST), 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )

    def _set_visible(self, visible):
        if visible == self._visible:
            return
        self._visible = visible
        if visible:
            self._snap()
            user32.SetWindowPos(
                self.hwnd, wintypes.HWND(HWND_TOPMOST), self.cur_x - SHADOW_PAD, self.cur_y - SHADOW_PAD, 0, 0,
                SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
        else:
            user32.ShowWindow(self.hwnd, SW_HIDE)


    def _apply_state(self):
        if not self._caret_info or not (self._selection or self._available(self._state)):
            self._set_visible(False)
            self._hovered = self._tracking_leave = False
            return
        self._render_if_needed()
        self._set_visible(True)
        self._snap(ensure_topmost=True)

    def trigger_toggle(self, mode="text"):
        if not self._available(self._state):
            self._flash("语音服务不可用", 2.0)
            return

        active = self._state.get("active")
        if active and active != mode and not (mode == "text" and active == "both"):
            label = {"agent": "小爱帮执行中", "audio": "音箱使用中", "live": "小爱聊对话中",
                     "text": "正在听写", "both": "正在听写"}.get(active, "当前不可用")
            self._flash(label, 2.0, "agent_waking" if active == "agent" else "flash")
            return
        payload = {"mode": mode, "toggle": True}
        if mode == "text":
            payload["destination"] = "type"
        prefix = "帮" if mode == "agent" else "记"
        start_msg = f"{prefix} · 请说指令…" if mode == "agent" else f"{prefix} · 请说话…"

        def worker():
            try:
                res = _api("trigger", payload, timeout=2.5)
                self._flash(f"{prefix} · 已停止" if res.get("action") == "stopped" else start_msg, 1.3,
                            "agent_waking" if mode == "agent" else "flash")
            except Exception as err:
                self._flash(str(err)[:18], 2.4)
        threading.Thread(target=worker, daemon=True).start()

    def _toggle_voice_wake(self):
        def worker():
            try:
                cfg = _api("config", timeout=2.0)
                settings = cfg["settings"]
                new_val = not bool(settings.get("voice_wake", True))
                settings["voice_wake"] = new_val
                _api("config", {"settings": settings}, timeout=2.5)
                self._flash("语音唤醒开" if new_val else "仅手动触发", 1.8)
            except Exception as err:
                self._flash(str(err)[:10], 2.5)
        threading.Thread(target=worker, daemon=True).start()

    def _show_menu(self):
        voice_wake = True
        try:
            cfg = _api("config", timeout=0.8)
            voice_wake = bool(cfg["settings"].get("voice_wake", True))
        except Exception:
            pass
        menu = user32.CreatePopupMenu()
        hk_menu = user32.CreatePopupMenu()
        keys = list(HOTKEYS.keys())
        for idx, k in enumerate(keys):
            flags = MF_STRING | (MF_CHECKED if k == self.hotkey_key else 0)
            user32.AppendMenuW(hk_menu, flags, ID_HOTKEY_BASE + idx, HOTKEYS[k][0])

        user32.AppendMenuW(menu, MF_STRING, ID_TOGGLE, f"开始 / 停止小爱记 ({HOTKEYS[self.hotkey_key][0]})")
        user32.AppendMenuW(menu, MF_STRING, ID_TOGGLE_AGENT, f"唤醒 / 停止小爱帮 ({AGENT_HOTKEYS[self.agent_hotkey_key][0]})")
        user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if self.follow_caret else 0), ID_FOLLOW, "跟随输入光标")
        user32.AppendMenuW(menu, MF_POPUP, ctypes.cast(hk_menu, ctypes.c_void_p).value, "切换小爱记快捷键")
        user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if voice_wake else 0), ID_VOICE_WAKE, "允许语音唤醒")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, ID_RESET_POS, "重置悬浮球位置")
        user32.AppendMenuW(menu, MF_STRING, ID_OPEN_PANEL, "打开小爱声台控制台")
        user32.AppendMenuW(menu, MF_STRING, ID_OPEN_TASKS, "查看交办任务记录")
        user32.AppendMenuW(menu, MF_STRING, ID_QUIT, "退出悬浮按钮")

        pt = _Point()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self.hwnd)
        cmd = user32.TrackPopupMenuEx(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY, pt.x, pt.y, self.hwnd, None)
        user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(hk_menu)
        user32.DestroyMenu(menu)

        if cmd == ID_TOGGLE:
            self.trigger_toggle("text")
        elif cmd == ID_TOGGLE_AGENT:
            self.trigger_toggle("agent")
        elif cmd == ID_FOLLOW:
            self.follow_caret = not self.follow_caret
            self._pending_probe = None
            self.cfg["follow_caret"] = self.follow_caret
            _save_config(self.cfg)
            self._snap()
        elif cmd == ID_VOICE_WAKE:
            self._toggle_voice_wake()
        elif cmd == ID_RESET_POS:
            _, _, work_r, work_b = _work_area()
            self.dock_x = max(40, work_r - 84)
            self.dock_y = max(40, work_b - 76)
            self.cfg["dock_x"] = self.dock_x
            self.cfg["dock_y"] = self.dock_y
            _save_config(self.cfg)
            self._pending_probe = None
            self._snap(ensure_topmost=True)
        elif cmd == ID_OPEN_PANEL:
            webbrowser.open(BASE_URL)
        elif cmd == ID_OPEN_TASKS:
            webbrowser.open(BASE_URL + "#tasks")
        elif cmd == ID_QUIT:
            self._quit()
        elif ID_HOTKEY_BASE <= cmd < ID_HOTKEY_BASE + len(keys):
            self._change_hotkey(keys[cmd - ID_HOTKEY_BASE])

    def _quit(self):
        self._running = False
        user32.KillTimer(self.hwnd, TIMER_FLASH)
        user32.UnregisterHotKey(self.hwnd, 1)
        user32.UnregisterHotKey(self.hwnd, 2)
        user32.DestroyWindow(self.hwnd)

    def _on_message(self, hwnd, msg, wparam, lparam):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_SETCURSOR:
            user32.SetCursor(self._hand_cursor)
            return 1
        if msg == WM_APP_STATE:
            self._apply_state()
            return 0
        if msg == WM_APP_CARET:
            self._apply_probe()
            return 0
        if msg == WM_APP_FLASH:
            user32.SetTimer(hwnd, TIMER_FLASH, max(200, int(wparam)), None)
            if self._visible:
                self._render_if_needed()
            return 0
        if msg == WM_TIMER and wparam == TIMER_FLASH:
            user32.KillTimer(hwnd, TIMER_FLASH)
            if time.monotonic() >= self._flash_until:
                self._flash_text = ""
            if self._visible:
                self._render_if_needed()
            return 0
        if msg == WM_HOTKEY and wparam == 1:
            _log(f"hotkey_triggered mode=text key={self.hotkey_key}")
            self.trigger_toggle("text")
            return 0
        if msg == WM_HOTKEY and wparam == 2:
            _log(f"hotkey_triggered mode=agent key={self.agent_hotkey_key}")
            self.trigger_toggle("agent")
            return 0
        if msg == WM_MOUSEMOVE:
            if not self._hovered:
                self._hovered = True
                self._render_if_needed()
            if not self._tracking_leave:
                tme = _TrackMouseEvent(cbSize=ctypes.sizeof(_TrackMouseEvent), dwFlags=TME_LEAVE, hwndTrack=hwnd, dwHoverTime=0)
                user32.TrackMouseEvent(ctypes.byref(tme))
                self._tracking_leave = True
            if self._dragging:
                pt = _Point()
                user32.GetCursorPos(ctypes.byref(pt))
                dx = pt.x - self._drag_start[0]
                dy = pt.y - self._drag_start[1]
                if abs(dx) > 5 or abs(dy) > 5:
                    self._moved = True
                if self._moved:
                    self.cur_x = self._drag_win[0] + dx
                    self.cur_y = self._drag_win[1] + dy
                    user32.SetWindowPos(
                        hwnd, None, self.cur_x - SHADOW_PAD, self.cur_y - SHADOW_PAD, 0, 0,
                        SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
                    )
            return 0
        if msg == WM_MOUSELEAVE:
            self._tracking_leave = False
            if self._hovered:
                self._hovered = False
                self._render_if_needed()
            return 0
        if msg == WM_LBUTTONDOWN:
            pt = _Point()
            user32.GetCursorPos(ctypes.byref(pt))
            self._dragging = True
            self._moved = False
            self._drag_start = (pt.x, pt.y)
            self._drag_win = (self.cur_x, self.cur_y)
            user32.SetCapture(hwnd)
            return 0
        if msg == WM_LBUTTONUP:
            if self._dragging:
                self._dragging = False
                user32.ReleaseCapture()
                if self._moved:
                    self.dock_x = self.cur_x
                    self.dock_y = self.cur_y
                    self.cfg["dock_x"] = self.dock_x
                    self.cfg["dock_y"] = self.dock_y
                    _save_config(self.cfg)
                else:
                    if self._selection:
                        self._translate()
                    else:
                        self.trigger_toggle("text")
            return 0
        if msg == WM_MBUTTONUP:
            self.trigger_toggle("agent")
            return 0
        if msg == WM_RBUTTONUP:
            self._show_menu()
            return 0
        if msg == WM_DESTROY:
            self._running = False
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self):
        msg = _Msg()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._gdip_ok:
                gdiplus.GdiplusShutdown(self._gdip_token)


def main():
    _enable_dpi_awareness()
    mutex = kernel32.CreateMutexW(None, True, "Local\\LX06-VoiceWidget-4400")
    if mutex and ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return
    GlassVoiceOrb().run()


if __name__ == "__main__":
    main()
