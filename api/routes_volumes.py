import ipaddress
import os
import sys
from fastapi import APIRouter, Depends, Request
from core.errors import ServiceError

def _pick_windows_folders(initialdir: str, title: str, registered_roots: list[dict]) -> list[str] | None:
    """Use the native Windows Explorer folder dialog and return sibling paths relative to the volume."""
    if sys.platform != "win32":
        raise ServiceError("bad_request", "Выбор папок доступен только на Windows.")

    import ctypes
    import uuid

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8),
        ]

    def make_guid(value: str):
        return GUID.from_buffer_copy(uuid.UUID(value).bytes_le)

    HRESULT = ctypes.c_long
    DWORD = ctypes.c_uint32
    ole32 = ctypes.WinDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, DWORD]
    ole32.CoInitializeEx.restype = HRESULT
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, DWORD,
        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = HRESULT
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    shell32.SHCreateItemFromParsingName.argtypes = [
        ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHCreateItemFromParsingName.restype = HRESULT

    def method(instance, index, *argtypes):
        vtable = ctypes.cast(
            instance, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
        ).contents
        return ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, *argtypes)(vtable[index])

    def check(hr: int, operation: str):
        if hr < 0:
            raise OSError(f"{operation} failed (HRESULT 0x{hr & 0xffffffff:08X})")

    # IFileOpenDialog supports the standard Explorer shell, folder picking and multi-select.
    clsid_dialog = make_guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")
    iid_dialog = make_guid("D57C7288-D4AD-4768-BE02-9D969532D960")
    iid_shell_item = make_guid("43826D1E-E718-42EE-BC55-A1E261C37BFE")
    anchor = os.path.realpath(initialdir)
    dialog = ctypes.c_void_p()
    folder_item = ctypes.c_void_p()
    results = ctypes.c_void_p()
    initialized = False
    selected_paths: list[str] = []

    try:
        hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        if hr < 0:
            if (hr & 0xffffffff) == 0x80010106:
                raise ServiceError(
                    "bad_request",
                    "Не удалось открыть системный диалог: текущий поток уже использует другой COM-режим.",
                )
            check(hr, "CoInitializeEx")
        initialized = True

        check(ole32.CoCreateInstance(
            ctypes.byref(clsid_dialog), None, 1, ctypes.byref(iid_dialog),
            ctypes.byref(dialog),
        ), "CoCreateInstance(IFileOpenDialog)")

        check(shell32.SHCreateItemFromParsingName(
            anchor, None, ctypes.byref(iid_shell_item), ctypes.byref(folder_item),
        ), "SHCreateItemFromParsingName")
        check(method(dialog, 12, ctypes.c_void_p)(dialog, folder_item), "SetFolder")

        # FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST |
        # FOS_NOCHANGEDIR | FOS_ALLOWMULTISELECT
        flags = 0x20 | 0x40 | 0x800 | 0x8 | 0x200
        check(method(dialog, 9, DWORD)(dialog, flags), "SetOptions")
        check(method(dialog, 17, ctypes.c_wchar_p)(dialog, title), "SetTitle")

        # Give the dialog the foreground browser window as its owner. Without an owner,
        # Windows may place this modal dialog behind the browser that initiated the request.
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        owner_hwnd = user32.GetForegroundWindow()
        hr = method(dialog, 3, ctypes.c_void_p)(dialog, owner_hwnd)  # IModalWindow.Show
        if (hr & 0xffffffff) == 0x800704C7:  # ERROR_CANCELLED
            return None
        check(hr, "IFileOpenDialog.Show")

        check(method(dialog, 27, ctypes.POINTER(ctypes.c_void_p))(
            dialog, ctypes.byref(results)
        ), "GetResults")
        count = DWORD()
        check(method(results, 7, ctypes.POINTER(DWORD))(
            results, ctypes.byref(count)
        ), "IShellItemArray.GetCount")

        for index in range(count.value):
            item = ctypes.c_void_p()
            check(method(results, 8, DWORD, ctypes.POINTER(ctypes.c_void_p))(
                results, index, ctypes.byref(item)
            ), "IShellItemArray.GetItemAt")
            try:
                display_name = ctypes.c_void_p()
                check(method(item, 5, DWORD, ctypes.POINTER(ctypes.c_void_p))(
                    item, DWORD(0x80058000), ctypes.byref(display_name)
                ), "IShellItem.GetDisplayName")
                try:
                    selected_paths.append(ctypes.wstring_at(display_name.value))
                finally:
                    ole32.CoTaskMemFree(display_name)
            finally:
                method(item, 2)(item)  # IUnknown.Release
    except ServiceError:
        raise
    except Exception as exc:
        raise ServiceError(
            "bad_request",
            f"Не удалось открыть стандартное окно выбора папок Windows: {exc}",
        ) from exc
    finally:
        for pointer in (results, folder_item, dialog):
            if pointer:
                try:
                    method(pointer, 2)(pointer)  # IUnknown.Release
                except Exception:
                    pass
        if initialized:
            ole32.CoUninitialize()

    if not selected_paths:
        return None

    normalized = []
    for path in selected_paths:
        full = os.path.realpath(path)
        try:
            inside = os.path.normcase(os.path.commonpath([anchor, full])) == os.path.normcase(anchor)
        except ValueError:
            inside = False
        if not inside:
            raise ServiceError(
                "bad_request",
                "Можно выбирать папки только внутри зарегистрированного носителя.",
            )
        if not os.path.isdir(full):
            raise ServiceError("bad_request", f"Выбранная папка недоступна: {full}")
        normalized.append(full)

    # Keep the existing workflow invariant: one batch is a set of sibling roots.
    parents = {os.path.normcase(os.path.dirname(path)) for path in normalized}
    if len(parents) != 1:
        raise ServiceError(
            "bad_request",
            "Выберите соседние папки из одного родительского каталога. "
            "Для другого уровня выполните отдельное добавление.",
        )

    relative = [
        os.path.relpath(path, anchor).replace(os.sep, "/")
        for path in normalized
    ]
    return relative

def _require_local_picker(request: Request) -> None:
    host = request.client.host if request.client else ""
    try:
        local = ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        local = False
    if not local:
        raise ServiceError("forbidden", "Системное окно выбора папки доступно только на компьютере, где запущен ImageVault.")

from pydantic import BaseModel
from .deps import get_catalog

router = APIRouter(prefix="/api/volumes", tags=["volumes"])

class RegisterVolume(BaseModel):
    path: str
    create_marker: bool = False
    allow_system_marker: bool = False

class RebindVolume(BaseModel):
    path: str
    force: bool = False

class AddRoot(BaseModel):
    relative_path: str = ""

class RootEnabled(BaseModel):
    enabled: bool

@router.get("")
def list_volumes(cat=Depends(get_catalog)):
    return {"items": cat.volumes(refresh=True)}

@router.post("")
def register_volume(body: RegisterVolume, cat=Depends(get_catalog)):
    return cat.register_volume(body.path, body.create_marker, body.allow_system_marker)

@router.post("/{vid}/rebind")
def rebind(vid: str, body: RebindVolume, cat=Depends(get_catalog)):
    return cat.rebind_volume(vid, body.path, body.force)

@router.get("/{vid}/roots")
def list_roots(vid: str, cat=Depends(get_catalog)):
    return {"items": cat.list_roots(vid)}

@router.post("/{vid}/roots")
def add_root(vid: str, body: AddRoot, cat=Depends(get_catalog)):
    return cat.add_root(vid, body.relative_path)

@router.patch("/roots/{root_id}")
def set_root_enabled(root_id: str, body: RootEnabled, cat=Depends(get_catalog)):
    return cat.set_root_enabled(root_id, body.enabled)


@router.get("/roots/{root_id}/cleanup-preview")
def cleanup_preview(root_id: str, cat=Depends(get_catalog)):
    return cat.cleanup_preview(root_id)


@router.delete("/roots/{root_id}")
def remove_root(root_id: str, cat=Depends(get_catalog)):
    return cat.remove_root(root_id)


@router.post("/{vid}/roots/pick")
def pick_root_folder(vid: str, request: Request, cat=Depends(get_catalog)):
    _require_local_picker(request)
    volume = next((v for v in cat.volumes(refresh=False) if v["id"] == vid), None)
    if not volume:
        raise ServiceError("not_found", "volume not found")
    if volume["status"] != "online":
        raise ServiceError("offline", "носитель недоступен")
    selected = _pick_windows_folders(
        volume["anchor"], "Выберите папки для каталога ImageVault", cat.list_roots(vid)
    )
    if not selected:
        return {"cancelled": True}
    result = cat.add_roots(vid, selected)
    return {"cancelled": False, **result}
