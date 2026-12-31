"""Windows user-scoped DPAPI storage for the user-selected default password."""
import ctypes
from ctypes import wintypes
from pathlib import Path

SECRET = Path(__file__).resolve().parent / 'private' / 'signup_password.dpapi'


class Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def transform(data, decrypt=False):
    source = ctypes.create_string_buffer(data)
    incoming = Blob(len(data), ctypes.cast(source, ctypes.POINTER(ctypes.c_ubyte)))
    outgoing = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if not function(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
        raise OSError('Windows could not protect or read the local default password.')
    try:
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        kernel.LocalFree(outgoing.data)


def save_default(password):
    if len(password) < 8:
        raise ValueError('Password must have at least 8 characters.')
    SECRET.parent.mkdir(exist_ok=True)
    temp = SECRET.with_suffix('.tmp')
    temp.write_bytes(transform(password.encode('utf-8')))
    temp.replace(SECRET)


def load_default():
    return transform(SECRET.read_bytes(), decrypt=True).decode('utf-8') if SECRET.exists() else ''
