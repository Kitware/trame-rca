# Run the Electron volume-rendering example

WebGPU shared textures use Dawn Metal and IOSurface on macOS, or Dawn Vulkan and DMA-BUF on Linux with native Wayland. The Linux driver must support importing GBM scanout buffers and exporting sync-file fences. X11 does not support shared textures.

## Build the Vue components

From the repository root, build the Vue bundle before starting Electron on either rendering path:

```sh
npm ci --prefix vue-components
npm run build --prefix vue-components
```

The editable Python install serves the generated assets from `src/trame_rca/module/serve` but does not build them. If Electron logs `el.getContext is not a function`, rebuild the bundle and restart Electron.

## Check out VTK for WebGPU

The `webgpu-dma-buf` branch contains the shared-texture changes for both macOS and Linux. To clone and check out the branch from the repository root:

```sh
git clone --branch webgpu-dma-buf git@gitlab.kitware.com:jaswant.panchumarti/vtk.git VTK
```

If you already have a VTK checkout, run these commands inside it to fetch the branch and create a local branch:

```sh
git fetch git@gitlab.kitware.com:jaswant.panchumarti/vtk.git webgpu-dma-buf
git switch -c webgpu-dma-buf FETCH_HEAD
```

## macOS: WebGPU

Build VTK with WebGPU (`RenderingWebGPU` and `RenderingVolumeWebGPU`), `WebCore`, and Python wrapping enabled.

Use a Python 3.13 environment matching the VTK build. Adjust the VTK and Dawn paths below for your checkout.

From the repository root, set up dependencies once:

```bash
source .venv/bin/activate
uv pip install -e . trame trame-vuetify
npm ci --prefix js-electron-lib
npm ci --prefix examples/06_electron_apps/electron
```

Run from the repository root. The WebGPU example loads the local Electron library directly.

```bash
source .venv/bin/activate
export PYTHONPATH=$HOME/dev/v/vtk/out/build/ldev-python-webgpu/lib/python3.13/site-packages
export VTK_WEBGPU_LIBRARY=$HOME/dev/v/vtk/.gitlab/dawn/lib/libwebgpu_dawn.dylib
export VTK_FACTORY_PREFER=RenderingBackend=WebGPU
export TRAME_APP_NAME=volume_rendering
cd examples/06_electron_apps/electron
npm start
cd -
```

Check that the volume appears before you click the canvas. Start and stop camera spin, then resize the window and check that the volume redraws.

## Linux: Wayland WebGPU

Build VTK from the `webgpu-dma-buf` branch with Python wrapping enabled. Enable `VTK_ENABLE_WEBGPU`, `VTK_USE_DAWN_WEBGPU`, and `VTK_USE_Wayland`, and disable `VTK_USE_X`. Build `RenderingWebGPU`, `RenderingVolumeWebGPU`, `RenderingOpenGL2`, and `WebCore`. Set `Dawn_DIR` to the directory containing the matching Linux `DawnConfig.cmake`.

After installing the local VTK wheel into `.venv-webgpu`, run from the repository root in a native Wayland session:

```bash
source .venv-webgpu/bin/activate
export VTK_WEBGPU_LIBRARY=/path/to/libwebgpu_dawn.so
export VTK_FACTORY_PREFER=RenderingBackend=WebGPU
export TRAME_APP_NAME=volume_rendering
npm ci --prefix js-electron-lib
npm install --no-package-lock --prefix examples/06_electron_apps/electron
cd examples/06_electron_apps/electron
npm start
```

If Electron composites on a non-default GPU, set `RENDER_NODE` to its `/dev/dri/renderD*` device and ensure Dawn selects the same GPU.

## Linux and Windows: OpenGL baseline

In a fresh shell with your virtual environment active and `VTK_FACTORY_PREFER` unset, run from the repository root:

```sh
uv pip install -e . trame trame-vuetify vtk
cd examples/06_electron_apps/electron
npm ci
```

Set `TRAME_APP_NAME` with `export TRAME_APP_NAME=volume_rendering` (Bash) or `$env:TRAME_APP_NAME = 'volume_rendering'` (PowerShell), then run `npm start`. This path uses the published Electron library, not the local WebGPU changes.
