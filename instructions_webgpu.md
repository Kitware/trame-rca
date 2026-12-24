# Run the Electron volume-rendering example

WebGPU shared textures currently work only on macOS (Dawn Metal and IOSurface). On Linux and Windows the scheduler raises `NotImplementedError` before rendering. Use the OpenGL baseline below to check the example there.

## macOS: WebGPU

Use a Python 3.13 environment matching the VTK build. Build VTK with Python wrapping, RenderingWebGPU, RenderingVolumeWebGPU and the `AttachSharedTexture()` changes. Adjust the VTK and Dawn paths below for your checkout.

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

## Linux and Windows: OpenGL baseline

In a fresh shell with your virtual environment active and `VTK_FACTORY_PREFER` unset, run from the repository root:

```sh
uv pip install -e . trame trame-vuetify vtk
cd examples/06_electron_apps/electron
npm ci
```

Set `TRAME_APP_NAME` with `export TRAME_APP_NAME=volume_rendering` (Bash) or `$env:TRAME_APP_NAME = 'volume_rendering'` (PowerShell), then run `npm start`. This path uses the published Electron library, not the local WebGPU changes.
