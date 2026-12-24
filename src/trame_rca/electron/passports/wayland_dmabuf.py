import ctypes
import logging
import glob
import os
import select
from contextlib import ExitStack
from functools import cache

from .base import TexturePassport
from vtkmodules.vtkCommonCore import VTK_UNSIGNED_CHAR
from vtkmodules.vtkRenderingOpenGL2 import vtkTextureObject

logger = logging.getLogger(__name__)

# --- EGL -----------------------------------------------------------------------
EGL_NONE = 0x3038
EGL_EXTENSIONS = 0x3055
EGL_DRM_RENDER_NODE_FILE_EXT = 0x3377
EGL_GL_TEXTURE_2D_KHR = 0x30B1
EGL_GL_TEXTURE_LEVEL_KHR = 0x30BC
GL_FRAMEBUFFER = 0x8D40

EGLint = ctypes.c_int32
EGLBoolean = ctypes.c_uint32
EGLenum = ctypes.c_uint32
EGLuint64KHR = ctypes.c_uint64
vp = ctypes.c_void_p

egl = ctypes.CDLL("libEGL.so.1")
egl.eglGetProcAddress.restype = vp
egl.eglGetProcAddress.argtypes = [ctypes.c_char_p]
egl.eglGetError.restype = EGLint
egl.eglQueryString.argtypes = [vp, EGLint]
egl.eglQueryString.restype = ctypes.c_char_p
egl.eglGetCurrentDisplay.restype = vp
egl.eglGetCurrentContext.restype = vp


def egl_ext(name, restype, *argtypes):
    addr = egl.eglGetProcAddress(name.encode())
    if not addr:
        raise RuntimeError(f"missing EGL function {name}")
    return ctypes.CFUNCTYPE(restype, *argtypes)(addr)


eglQueryDevicesEXT = egl_ext(
    "eglQueryDevicesEXT", EGLBoolean, EGLint, ctypes.POINTER(vp), ctypes.POINTER(EGLint)
)
eglQueryDeviceStringEXT = egl_ext(
    "eglQueryDeviceStringEXT", ctypes.c_char_p, vp, EGLint
)
eglCreateImageKHR = egl_ext(
    "eglCreateImageKHR", vp, vp, vp, EGLenum, vp, ctypes.POINTER(EGLint)
)
eglDestroyImageKHR = egl_ext("eglDestroyImageKHR", EGLBoolean, vp, vp)
eglExportDMABUFImageQueryMESA = egl_ext(
    "eglExportDMABUFImageQueryMESA",
    EGLBoolean,
    vp,
    vp,
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(EGLuint64KHR),
)
eglExportDMABUFImageMESA = egl_ext(
    "eglExportDMABUFImageMESA",
    EGLBoolean,
    vp,
    vp,
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(EGLint),
    ctypes.POINTER(EGLint),
)


def attribs(*values):
    return (EGLint * (len(values) + 1))(*values, EGL_NONE)


def check(ok, what):
    if not ok:
        raise RuntimeError(f"{what} failed: EGL error 0x{egl.eglGetError():04x}")
    return ok


def fourcc_str(code):
    return "".join(chr((code >> (8 * i)) & 0xFF) for i in range(4))


# DRM fourcc -> electron pixelFormat
PIXEL_FORMATS = {"AB24": "rgba", "AR24": "bgra"}


def default_render_node():
    """Return (render node, reason). Prefers the GPU driving the display (boot_vga=1).

    Chromium can only import the dma-buf if it was allocated on the same GPU
    that it's compositor runs on. In a multi-GPU box that isn't necessarily /dev/dri/renderD128.
    """
    for boot_vga in sorted(glob.glob("/sys/class/drm/card*/device/boot_vga")):
        try:
            with open(boot_vga) as f:
                if f.read().strip() != "1":
                    continue
        except OSError:
            continue
        nodes = sorted(
            glob.glob(os.path.join(os.path.dirname(boot_vga), "drm", "renderD*"))
        )
        if nodes:
            return f"/dev/dri/{os.path.basename(nodes[0])}", "boot_vga"
    return "/dev/dri/renderD128", "fallback"


def device_index(render_node):
    """The index of render_node among the EGL devices, just the way vtkEGLRenderWindow counts them."""
    devices = (vp * 16)()
    count = EGLint()
    check(eglQueryDevicesEXT(16, devices, ctypes.byref(count)), "eglQueryDevicesEXT")
    for i in range(count.value):
        node = eglQueryDeviceStringEXT(devices[i], EGL_DRM_RENDER_NODE_FILE_EXT)
        node = node.decode() if node else None
        logger.info(f"EGL device {i}: render node {node}")
        if node == render_node:
            return i
    raise RuntimeError(f"no EGL device with render node {render_node}")


def attach_texture(render_window, width, height):
    """Make a fresh RGBA8 texture the color attachment 0 of the window's DisplayFramebuffer."""
    tex = vtkTextureObject()
    tex.SetContext(render_window)
    if not tex.Allocate2D(width, height, 4, VTK_UNSIGNED_CHAR):
        raise RuntimeError("allocating the RGBA8 texture failed")

    display_fbo = render_window.GetDisplayFramebuffer()
    display_fbo.AddColorAttachment(0, tex)
    display_fbo.Bind()
    complete = display_fbo.CheckFrameBufferStatus(GL_FRAMEBUFFER)
    display_fbo.UnBind()
    if not complete:
        raise RuntimeError("DisplayFramebuffer incomplete with the exported texture")
    return tex


def export_dmabuf(render_window, tex, height):
    render_window.MakeCurrent()
    dpy, ctx = egl.eglGetCurrentDisplay(), egl.eglGetCurrentContext()
    exts = egl.eglQueryString(dpy, EGL_EXTENSIONS).decode().split()
    for ext in ("EGL_MESA_image_dma_buf_export", "EGL_KHR_gl_texture_2D_image"):
        if ext not in exts:
            raise RuntimeError(f"display lacks {ext}")

    image = check(
        eglCreateImageKHR(
            dpy,
            ctx,
            EGL_GL_TEXTURE_2D_KHR,
            vp(tex.GetHandle()),
            attribs(EGL_GL_TEXTURE_LEVEL_KHR, 0),
        ),
        "eglCreateImageKHR",
    )
    fourcc, num_planes = ctypes.c_int(), ctypes.c_int()
    modifiers = (EGLuint64KHR * 4)()
    check(
        eglExportDMABUFImageQueryMESA(
            dpy, image, ctypes.byref(fourcc), ctypes.byref(num_planes), modifiers
        ),
        "eglExportDMABUFImageQueryMESA",
    )
    fourcc_strings = fourcc_str(fourcc.value)
    if fourcc_strings not in PIXEL_FORMATS:
        raise RuntimeError(f"unsupported fourcc {fourcc_strings}")
    fds = (ctypes.c_int * 4)(-1, -1, -1, -1)
    strides, offsets = (EGLint * 4)(), (EGLint * 4)()
    check(
        eglExportDMABUFImageMESA(dpy, image, fds, strides, offsets),
        "eglExportDMABUFImageMESA",
    )
    eglDestroyImageKHR(dpy, image)
    render_window.WaitForCompletion()

    planes = []
    for i in range(num_planes.value):
        # The dma-buf's real size; tiled layouts can be larger than stride*height.
        try:
            size = os.lseek(fds[i], 0, os.SEEK_END) - offsets[i]
        except OSError:
            size = strides[i] * height
        planes.append(
            {"fd": fds[i], "stride": strides[i], "offset": offsets[i], "size": size}
        )

    return fourcc_strings, modifiers[0], planes


@cache
def _gbm() -> ctypes.CDLL:
    """Load GBM for the WebGPU path without requiring it for OpenGL."""
    lib = ctypes.CDLL("libgbm.so.1", use_errno=True)
    u32 = ctypes.c_uint32
    for name, result, args in (
        ("gbm_create_device", vp, (ctypes.c_int,)),
        ("gbm_device_destroy", None, (vp,)),
        ("gbm_bo_create", vp, (vp, u32, u32, u32, u32)),
        ("gbm_bo_destroy", None, (vp,)),
        ("gbm_bo_get_modifier", ctypes.c_uint64, (vp,)),
        ("gbm_bo_get_plane_count", ctypes.c_int, (vp,)),
        ("gbm_bo_get_fd_for_plane", ctypes.c_int, (vp, ctypes.c_int)),
        ("gbm_bo_get_stride_for_plane", u32, (vp, ctypes.c_int)),
        ("gbm_bo_get_offset", u32, (vp, ctypes.c_int)),
    ):
        proc = getattr(lib, name)
        proc.restype = result
        proc.argtypes = args
    return lib


def _import_webgpu_dmabuf(render_window, width, height):
    """Allocate an RGBA DMA-BUF on Electron's GPU and import it into Dawn.

    Parameters
    ----------
    render_window : vtkWebGPURenderWindow
        Initialized render window that will write the texture.
    width, height : int
        Buffer dimensions in pixels.

    Returns
    -------
    tuple
        Shared VTK texture, DRM format name, modifier, and owned plane descriptors.
    """
    from vtkmodules.vtkCommonCore import vtkTypeUInt64Array
    from vtkmodules.vtkRenderingWebGPU import vtkWebGPUSharedTexture

    if not vtkWebGPUSharedTexture.IsDmaBufSupported(render_window):
        raise RuntimeError(
            "WebGPU DMA-BUF sharing requires a Dawn Vulkan device with DMA-BUF "
            "and sync-file support requested before initialization"
        )
    lib = _gbm()
    fourcc = "AB24"
    drm_format = int.from_bytes(fourcc.encode("ascii"), "little")
    render_node = os.environ.get("RENDER_NODE") or default_render_node()[0]
    # Prefer a scanout-capable layout that the Vulkan and compositor drivers can share.
    gbm_use_scanout = (
        1 << 0
    )  # Buffer can be scanned out directly to a display controller (KMS).
    gbm_use_rendering = 1 << 2  # Buffer can be used as a GPU render target.
    drm_modifier_invalid = (1 << 56) - 1

    with ExitStack() as allocation, ExitStack() as exported_fds:
        render_fd = os.open(render_node, os.O_RDWR | os.O_CLOEXEC)
        allocation.callback(os.close, render_fd)
        device = lib.gbm_create_device(render_fd)
        if not device:
            raise RuntimeError(f"GBM could not open {render_node}")
        allocation.callback(lib.gbm_device_destroy, device)
        buffer = lib.gbm_bo_create(
            device, width, height, drm_format, gbm_use_scanout | gbm_use_rendering
        )
        if not buffer:
            raise RuntimeError(f"GBM could not allocate a {width}x{height} DMA-BUF")
        allocation.callback(lib.gbm_bo_destroy, buffer)
        modifier = lib.gbm_bo_get_modifier(buffer)
        count = lib.gbm_bo_get_plane_count(buffer)
        if modifier == drm_modifier_invalid or not 1 <= count <= 4:
            raise RuntimeError("GBM did not provide an explicit DMA-BUF plane layout")

        planes = []
        vtk_planes = vtkTypeUInt64Array()
        vtk_planes.SetNumberOfComponents(3)
        for i in range(count):
            fd = lib.gbm_bo_get_fd_for_plane(buffer, i)
            if fd < 0:
                raise RuntimeError(f"GBM could not export DMA-BUF plane {i}")
            exported_fds.callback(os.close, fd)
            offset = lib.gbm_bo_get_offset(buffer, i)
            stride = lib.gbm_bo_get_stride_for_plane(buffer, i)
            size = os.lseek(fd, 0, os.SEEK_END) - offset
            planes.append({"fd": fd, "stride": stride, "offset": offset, "size": size})
            vtk_planes.InsertNextTypedTuple((fd, offset, stride))
        shared_texture = vtkWebGPUSharedTexture()
        shared_texture.OpaqueOn()
        if not shared_texture.ImportDmaBuf(
            render_window, width, height, drm_format, modifier, vtk_planes
        ):
            raise RuntimeError(
                f"WebGPU could not import the DMA-BUF from {render_node} "
                f"with modifier 0x{modifier:016x}"
            )
        # The exported file descriptors keep the allocation alive after the GBM BO is destroyed.
        exported_fds.pop_all()
    return shared_texture, fourcc, modifier, planes


class WaylandDMABUFTexturePassport(TexturePassport):
    """The texture VTK resolves into, exported as a dma-buf, at one size."""

    def __init__(self, render_window, width, height):
        super().__init__(render_window, width, height)
        self.shared_texture = None
        if render_window.IsA("vtkWebGPURenderWindow"):
            self.shared_texture, self.fourcc, self.modifier, self.planes = (
                _import_webgpu_dmabuf(render_window, width, height)
            )
        else:
            render_window.MakeCurrent()
            self.vtk_texture = attach_texture(render_window, width, height)
            self.fourcc, self.modifier, self.planes = export_dmabuf(
                render_window, self.vtk_texture, height
            )
        logger.info(
            f"exported {width}x{height} fourcc={self.fourcc} modifier=0x{self.modifier:016x} "
            f"planes={self.planes}"
        )

    def attach(self):
        if self.shared_texture is None:
            super().attach()
        elif not self.render_window.AttachSharedTexture(self.shared_texture):
            raise RuntimeError("WebGPU could not attach the shared DMA-BUF texture")

    async def flush_graphics_commands(self):
        if self.shared_texture is None:
            await super().flush_graphics_commands()
            return
        # The sync file covers Vulkan's external ownership handoff, not just the render commands.
        sync_fd = self.shared_texture.TakeDmaBufSyncFD()
        if sync_fd >= 0:
            try:
                poll = select.poll()
                poll.register(sync_fd, select.POLLIN)
                events = poll.poll(1000)
                flags = events[0][1] if events else 0
                if not flags & select.POLLIN or flags & select.POLLERR:
                    raise RuntimeError("WebGPU DMA-BUF completion fence did not signal")
            finally:
                os.close(sync_fd)

    def to_json(self):
        return {
            "type": "texture",
            "pid": os.getpid(),
            "width": self.width,
            "height": self.height,
            "fourcc": self.fourcc,
            "pixelFormat": PIXEL_FORMATS[self.fourcc],
            "modifier": str(self.modifier),
            "planes": self.planes,
            "flipY": self.shared_texture is None,
        }

    def release(self):
        if self.shared_texture is not None:
            self.shared_texture.ReleaseResources()
        else:
            self.render_window.MakeCurrent()
            self.vtk_texture.ReleaseGraphicsResources(self.render_window)
        for p in self.planes:
            os.close(p["fd"])
