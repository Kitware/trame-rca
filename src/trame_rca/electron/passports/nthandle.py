"""Share a D3D11 texture with Electron by NT handle (Windows).

WebGPU imports the shared RGBA texture directly through Dawn D3D12.

The vtkOpenGLRenderWindow resolves its RenderFramebuffer into the DisplayFramebuffer in Frame().
We swap the DisplayFramebuffer's color attachment for a GL texture that aliases a D3D11 texture
through WGL_NV_DX_interop2. Each frame is then copied into a texture shared by NT handle.
"""

import asyncio
import ctypes
import logging
import os
from ctypes import wintypes

from .base import TexturePassport
from vtkmodules.vtkRenderingOpenGL2 import vtkTextureObject

logger = logging.getLogger(__name__)

vp = ctypes.c_void_p
HRESULT = ctypes.c_long


def check_hr(hr, what):
    if hr < 0:
        raise RuntimeError(f"{what} failed: HRESULT 0x{hr & 0xFFFFFFFF:08x}")


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __init__(self, s):
        a, b, c, d, e = s.split("-")
        super().__init__(
            int(a, 16),
            int(b, 16),
            int(c, 16),
            (ctypes.c_ubyte * 8)(*bytes.fromhex(d + e)),
        )


IID_IDXGIFactory1 = GUID("770aae78-f26f-4dba-a829-253c83d1b387")
IID_IDXGIResource1 = GUID("30961379-4609-4a41-998e-54fe567ee0c1")
IID_ID3D11Device5 = GUID("8ffde202-a0e7-45df-9e01-e837801b5ea0")
IID_ID3D11DeviceContext4 = GUID("917600da-f58c-4c33-98d8-3e15b390fa24")
IID_ID3D11Fence = GUID("affde9d1-1df7-4bb7-8a34-0f46251dab80")


def com_call(obj, index, restype, *args):
    """Call method `index` of a COM object's vtable (indices from the Windows SDK headers)."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(vp))).contents
    fn = ctypes.WINFUNCTYPE(
        restype,
        vp,
        *(type(a) if isinstance(a, ctypes._SimpleCData) else vp for a in args),
    )(vtbl[index])
    return fn(obj, *args)


def com_release(obj):
    com_call(obj, 2, ctypes.c_ulong)  # IUnknown::Release


# --- D3D11 / DXGI ----------------------------------------------------------------
dxgi = ctypes.WinDLL("dxgi")
d3d11 = ctypes.WinDLL("d3d11")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.CreateEventW.argtypes = [vp, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [
        ("Description", ctypes.c_wchar * 128),
        ("VendorId", ctypes.c_uint),
        ("DeviceId", ctypes.c_uint),
        ("SubSysId", ctypes.c_uint),
        ("Revision", ctypes.c_uint),
        ("DedicatedVideoMemory", ctypes.c_size_t),
        ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t),
        ("AdapterLuid", LUID),
        ("Flags", ctypes.c_uint),
    ]


class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint),
        ("Height", ctypes.c_uint),
        ("MipLevels", ctypes.c_uint),
        ("ArraySize", ctypes.c_uint),
        ("Format", ctypes.c_uint),
        ("SampleCount", ctypes.c_uint),
        ("SampleQuality", ctypes.c_uint),
        ("Usage", ctypes.c_uint),
        ("BindFlags", ctypes.c_uint),
        ("CPUAccessFlags", ctypes.c_uint),
        ("MiscFlags", ctypes.c_uint),
    ]


DXGI_FORMAT_R8G8B8A8_UNORM = 28
DXGI_FORMAT_B8G8R8A8_UNORM = 87
D3D11_BIND_SHADER_RESOURCE = 0x8
D3D11_BIND_RENDER_TARGET = 0x20
D3D11_RESOURCE_MISC_SHARED = 0x2
D3D11_RESOURCE_MISC_SHARED_NTHANDLE = 0x800
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7
D3D_DRIVER_TYPE_UNKNOWN = 0
D3D11_FENCE_FLAG_NONE = 0
WAIT_OBJECT_0 = 0
DXGI_SHARED_RESOURCE_READ = 0x80000000
DXGI_SHARED_RESOURCE_WRITE = 1

# vtable indices
IDXGIFactory1_EnumAdapters1 = 12
IDXGIAdapter1_GetDesc1 = 10
ID3D11Device_CreateTexture2D = 5
ID3D11Device5_CreateFence = 68
ID3D11DeviceContext_CopyResource = 47
ID3D11DeviceContext_Flush = 111
ID3D11DeviceContext4_Signal = 147
ID3D11Fence_SetEventOnCompletion = 9
IDXGIResource1_CreateSharedHandle = 13


def _create_texture(device, width, height, dxgi_format, misc_flags=0):
    desc = D3D11_TEXTURE2D_DESC(
        Width=width,
        Height=height,
        MipLevels=1,
        ArraySize=1,
        Format=dxgi_format,
        SampleCount=1,
        BindFlags=D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE,
        MiscFlags=misc_flags,
    )
    texture = vp()
    check_hr(
        com_call(
            device,
            ID3D11Device_CreateTexture2D,
            HRESULT,
            ctypes.byref(desc),
            None,
            ctypes.byref(texture),
        ),
        "CreateTexture2D",
    )
    return texture


def _create_shared_texture(device, width, height, dxgi_format):
    """A texture with an NT handle that Chromium can open."""
    texture = _create_texture(
        device,
        width,
        height,
        dxgi_format,
        D3D11_RESOURCE_MISC_SHARED | D3D11_RESOURCE_MISC_SHARED_NTHANDLE,
    )
    resource = vp()
    check_hr(
        com_call(
            texture,
            0,
            HRESULT,
            ctypes.byref(IID_IDXGIResource1),
            ctypes.byref(resource),
        ),
        "QueryInterface(IDXGIResource1)",
    )
    handle = wintypes.HANDLE()
    check_hr(
        com_call(
            resource,
            IDXGIResource1_CreateSharedHandle,
            HRESULT,
            None,
            wintypes.DWORD(DXGI_SHARED_RESOURCE_READ | DXGI_SHARED_RESOURCE_WRITE),
            None,
            ctypes.byref(handle),
        ),
        "CreateSharedHandle",
    )
    com_release(resource)
    return texture, handle.value


# --- WGL / GL --------------------------------------------------------------------
# VTK owns the WGL context; this only registers the D3D11 texture with it.
# Everything framebuffer-related goes through VTK so its vtkOpenGLState cache stays in sync.
opengl32 = ctypes.WinDLL("opengl32")
opengl32.wglGetProcAddress.restype = vp
opengl32.wglGetProcAddress.argtypes = [ctypes.c_char_p]
opengl32.glGenTextures.argtypes = [ctypes.c_int32, ctypes.POINTER(ctypes.c_uint32)]
opengl32.glDeleteTextures.argtypes = [ctypes.c_int32, ctypes.POINTER(ctypes.c_uint32)]

GL_TEXTURE_2D = 0x0DE1
GL_FRAMEBUFFER = 0x8D40
WGL_ACCESS_WRITE_DISCARD_NV = 0x0002


def _wgl_func(name, restype, *argtypes):
    addr = opengl32.wglGetProcAddress(name.encode())
    if not addr:
        raise RuntimeError(
            f"{name} missing: the GL driver doesn't support WGL_NV_DX_interop2"
        )
    return ctypes.WINFUNCTYPE(restype, *argtypes)(addr)


class DXInterop:
    """WGL_NV_DX_interop2 entry points; needs a current WGL context to resolve."""

    def __init__(self):
        H = wintypes.HANDLE
        self.open_device = _wgl_func("wglDXOpenDeviceNV", H, vp)
        self.close_device = _wgl_func("wglDXCloseDeviceNV", wintypes.BOOL, H)
        self.register = _wgl_func(
            "wglDXRegisterObjectNV",
            H,
            H,
            vp,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
        )
        self.unregister = _wgl_func("wglDXUnregisterObjectNV", wintypes.BOOL, H, H)
        self.lock = _wgl_func(
            "wglDXLockObjectsNV", wintypes.BOOL, H, ctypes.c_int32, ctypes.POINTER(H)
        )
        self.unlock = _wgl_func(
            "wglDXUnlockObjectsNV", wintypes.BOOL, H, ctypes.c_int32, ctypes.POINTER(H)
        )


class D3DDevice:
    """The process's D3D11 device, shared by every passport, and its interop with VTK's GL context."""

    def __init__(self, adapter_index):
        factory = vp()
        check_hr(
            dxgi.CreateDXGIFactory1(
                ctypes.byref(IID_IDXGIFactory1), ctypes.byref(factory)
            ),
            "CreateDXGIFactory1",
        )
        adapter = vp()
        check_hr(
            com_call(
                factory,
                IDXGIFactory1_EnumAdapters1,
                HRESULT,
                ctypes.c_uint(adapter_index),
                ctypes.byref(adapter),
            ),
            f"EnumAdapters1({adapter_index})",
        )
        desc = DXGI_ADAPTER_DESC1()
        check_hr(
            com_call(adapter, IDXGIAdapter1_GetDesc1, HRESULT, ctypes.byref(desc)),
            "GetDesc1",
        )
        luid = (desc.AdapterLuid.HighPart << 32) | desc.AdapterLuid.LowPart
        logger.info(
            f"D3D11 adapter {adapter_index}: {desc.Description} (luid 0x{luid:x})"
        )

        self.device, self.context = vp(), vp()
        check_hr(
            d3d11.D3D11CreateDevice(
                adapter,
                D3D_DRIVER_TYPE_UNKNOWN,
                None,
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                0,
                D3D11_SDK_VERSION,
                ctypes.byref(self.device),
                None,
                ctypes.byref(self.context),
            ),
            "D3D11CreateDevice",
        )
        com_release(adapter)
        com_release(factory)

        # A fence signals an event once the GPU ran the commands before it, so a thread can
        # wait for the copy without spinning or blocking the event loop.
        device5, self.context4 = vp(), vp()
        check_hr(
            com_call(
                self.device,
                0,
                HRESULT,
                ctypes.byref(IID_ID3D11Device5),
                ctypes.byref(device5),
            ),
            "QueryInterface(ID3D11Device5)",
        )
        check_hr(
            com_call(
                self.context,
                0,
                HRESULT,
                ctypes.byref(IID_ID3D11DeviceContext4),
                ctypes.byref(self.context4),
            ),
            "QueryInterface(ID3D11DeviceContext4)",
        )
        self.fence = vp()
        check_hr(
            com_call(
                device5,
                ID3D11Device5_CreateFence,
                HRESULT,
                ctypes.c_uint64(0),
                ctypes.c_uint(D3D11_FENCE_FLAG_NONE),
                ctypes.byref(IID_ID3D11Fence),
                ctypes.byref(self.fence),
            ),
            "CreateFence",
        )
        com_release(device5)
        self.fence_value = 0
        # Auto-reset: SetEventOnCompletion arms it again for every frame.
        self.fence_event = kernel32.CreateEventW(None, False, False, None)
        if not self.fence_event:
            raise RuntimeError(f"CreateEventW failed: {ctypes.get_last_error()}")
        # Opened with the first passport: resolving the interop needs VTK's context.
        self.interop = None
        self.gl_device = None

    def open_interop(self, render_window):
        if self.interop:
            return
        render_window.MakeCurrent()
        self.interop = DXInterop()
        self.gl_device = self.interop.open_device(self.device)
        if not self.gl_device:
            raise RuntimeError(
                f"wglDXOpenDeviceNV failed: {ctypes.GetLastError()} "
                "(GL and D3D11 on different GPUs? try D3D_ADAPTER)"
            )

    def copy(self, dst, src):
        com_call(self.context, ID3D11DeviceContext_CopyResource, None, dst, src)

    async def wait_idle(self, timeout_ms=1000):
        """Wait until the GPU ran every command submitted so far, without blocking the event loop."""
        self.fence_value += 1
        check_hr(
            com_call(
                self.context4,
                ID3D11DeviceContext4_Signal,
                HRESULT,
                self.fence,
                ctypes.c_uint64(self.fence_value),
            ),
            "Signal",
        )
        check_hr(
            com_call(
                self.fence,
                ID3D11Fence_SetEventOnCompletion,
                HRESULT,
                ctypes.c_uint64(self.fence_value),
                wintypes.HANDLE(self.fence_event),
            ),
            "SetEventOnCompletion",
        )
        # The signal only reaches the GPU once the context's commands are submitted.
        com_call(self.context, ID3D11DeviceContext_Flush, None)
        # Only the event is touched off the event loop's thread: the context isn't thread safe.
        result = await asyncio.to_thread(
            kernel32.WaitForSingleObject, self.fence_event, timeout_ms
        )
        if result != WAIT_OBJECT_0:
            raise RuntimeError(
                f"the D3D11 copy didn't finish within {timeout_ms}ms (wait returned {result})"
            )


_d3d = None


def init_device(adapter_index=0):
    """Create the D3D11 device on the DXGI adapter Chromium uses (0 unless told otherwise)."""
    global _d3d
    if _d3d is None:
        _d3d = D3DDevice(adapter_index)
    return _d3d


def _attach_texture(render_window, d3d, d3d_texture, width, height):
    """Make the D3D11 texture the color attachment 0 of the window's DisplayFramebuffer. Leaves it locked."""
    render_window.MakeCurrent()
    handle = ctypes.c_uint32()
    opengl32.glGenTextures(1, ctypes.byref(handle))
    obj = d3d.interop.register(
        d3d.gl_device,
        d3d_texture,
        handle.value,
        GL_TEXTURE_2D,
        WGL_ACCESS_WRITE_DISCARD_NV,
    )
    if not obj:
        raise RuntimeError(f"wglDXRegisterObjectNV failed: {ctypes.GetLastError()}")
    objs = (wintypes.HANDLE * 1)(obj)

    tex = vtkTextureObject()
    tex.SetContext(render_window)
    tex.AssignToExistingTexture(handle.value, GL_TEXTURE_2D)
    # Only records the size: an assigned texture has no dimensions, so Resize() never
    # calls glTexImage2D (which would detach the D3D11 storage). The DisplayFramebuffer
    # resizes its attachments on every Start(), and this keeps that a no-op too.
    tex.Resize(width, height)

    display_fbo = render_window.GetDisplayFramebuffer()
    d3d.interop.lock(d3d.gl_device, 1, objs)
    display_fbo.AddColorAttachment(0, tex)
    display_fbo.Bind()
    complete = display_fbo.CheckFrameBufferStatus(GL_FRAMEBUFFER)
    display_fbo.UnBind()
    if not complete:
        raise RuntimeError("DisplayFramebuffer incomplete with the D3D11 texture")
    return tex, handle, objs


class NTHandleTexturePassport(TexturePassport):
    """VTK's D3D11 render target and the texture shared with Electron, at one size.

    GL owns the render target (it stays locked) except while a frame is copied out in
    flush_graphics_commands(), so VTK can render into it at any time.
    """

    def __init__(self, render_window, width, height):
        super().__init__(render_window, width, height)
        self.d3d = init_device()
        self.shared_texture = None
        if render_window.IsA("vtkWebGPURenderWindow"):
            from vtkmodules.vtkRenderingWebGPU import vtkWebGPUSharedTexture

            if not vtkWebGPUSharedTexture.IsDXGISharedHandleSupported(render_window):
                raise RuntimeError(
                    "WebGPU NT handle sharing requires Dawn D3D12 and "
                    "RequestFeatures before the first render"
                )
            self.shared_texture = vtkWebGPUSharedTexture()
            self.shared_texture.OpaqueOn()
            self.pixel_format = "rgba"
            dxgi_format = DXGI_FORMAT_R8G8B8A8_UNORM
        else:
            self.d3d.open_interop(render_window)
            self.pixel_format = "bgra"
            dxgi_format = DXGI_FORMAT_B8G8R8A8_UNORM

        self.d3d_shared_texture, self.nt_handle = _create_shared_texture(
            self.d3d.device, width, height, dxgi_format
        )
        self.d3d_render_texture = None
        try:
            if self.shared_texture is not None:
                # VTK unwraps a void* from a pointer string, not a Python integer.
                pointer = f"_{self.nt_handle:016x}_p_void"
                if not self.shared_texture.ImportDXGISharedHandle(
                    render_window, pointer
                ):
                    raise RuntimeError("WebGPU failed to import the DXGI shared handle")
            else:
                # NVIDIA's WGL interop can't register SHARED_NTHANDLE textures.
                self.d3d_render_texture = _create_texture(
                    self.d3d.device, width, height, dxgi_format
                )
                self.vtk_texture, self.d3d_texture_gl_handle, self.objs = (
                    _attach_texture(
                        render_window, self.d3d, self.d3d_render_texture, width, height
                    )
                )
        except Exception:
            if self.d3d_render_texture is not None:
                com_release(self.d3d_render_texture)
            kernel32.CloseHandle(self.nt_handle)
            com_release(self.d3d_shared_texture)
            raise
        logger.info(
            f"D3D11 texture {width}x{height} {self.pixel_format} NT handle=0x{self.nt_handle:x}"
        )

    def attach(self):
        if self.shared_texture is not None:
            if not self.render_window.AttachSharedTexture(self.shared_texture):
                raise RuntimeError("failed to attach the DXGI shared texture")
            return
        super().attach()

    def to_json(self):
        return {
            "type": "texture",
            "pid": os.getpid(),
            "width": self.width,
            "height": self.height,
            "pixelFormat": self.pixel_format,
            "flipY": self.shared_texture is None,
            "ntHandle": self.nt_handle,
        }

    def release(self):
        if self.shared_texture is not None:
            self.shared_texture.ReleaseResources()
        else:
            self.render_window.MakeCurrent()
            self.d3d.interop.unlock(self.d3d.gl_device, 1, self.objs)
            self.d3d.interop.unregister(self.d3d.gl_device, self.objs[0])
            opengl32.glDeleteTextures(1, ctypes.byref(self.d3d_texture_gl_handle))
            com_release(self.d3d_render_texture)
        kernel32.CloseHandle(self.nt_handle)
        com_release(self.d3d_shared_texture)

    async def flush_graphics_commands(self):
        if self.shared_texture is not None:
            # WebGPU's Frame() waits for completion on the attached texture.
            return
        # Unlocking hands the texture back to D3D11, ordered after VTK's GL commands.
        self.d3d.interop.unlock(self.d3d.gl_device, 1, self.objs)
        try:
            self.d3d.copy(dst=self.d3d_shared_texture, src=self.d3d_render_texture)
            # The shared texture has no keyed mutex, so wait until the GPU is done before telling Electron.
            await self.d3d.wait_idle()
        finally:
            self.d3d.interop.lock(self.d3d.gl_device, 1, self.objs)
