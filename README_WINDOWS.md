# DesktopSuite for Windows (Windows 7 / 8 / 10 / 11)

Native, hardware-accelerated desktop widget and live wallpaper engine for Windows, ported with 100% theme preservation and low-resource efficiency.

---

## 🌟 Highlights & Windows Architecture

1. **Live Video Wallpaper via WorkerW**:
   - Embeds `mpv` directly into Windows Explorer's desktop background (`WorkerW` / `Progman` `0x052C` hierarchy).
   - Unlike Linux XFCE, **your desktop icons remain 100% visible and interactive on top of the live wallpaper**.
   - Hardware-friendly video output backends with automatic fallback (`gpu-angle`, `direct3d`, `gpu-gl-win` on Windows 7 SP1 to avoid `gpu-d3d11` white-screen issues; `gpu-d3d11` first on Windows 8+/10/11) and safe process cleanup (`--kill-wallpaper` / emergency Kill button).

2. **Hardware-Composited Desktop HUD Canvas & FreeType Typography**:
   - All 26 vector Cairo themes run with per-pixel alpha transparency via a zero-copy PyQt5 + Cairo shared surface (`SharedCairoQtSurface`).
   - Built-in Qt FreeType font engine renders bundled static TrueType/OpenType fonts cleanly on Windows 7 SP1 with an optional **Text Drop Shadow** toggle for readability over bright video frames.
   - Normal mode is click-through (`Qt.WA_TransparentForMouseEvents`), allowing normal interaction with desktop icons underneath; Edit mode enables drag-and-drop repositioning with atomic persistence.
   - Aero Peek & Show Desktop resilient Z-order anchoring.

3. **WASAPI Loopback Audio Visualizer**:
   - Captures real-time system audio (Spotify, YouTube, media players, games) via native Windows WASAPI loopback without virtual audio cables.
   - Symmetric spectrum visualizer with logarithmic frequency binning and Hanning-window FFT math.

4. **PyQt5 Control Center & Notification Tray**:
   - Catppuccin-styled 3-tab settings studio (`Live Wallpaper`, `Clock & Canvas`, `App Settings`).
   - Decoupled RGB color pickers, volume/speed/FPS tuning, Focus/Maximized auto-pause, `Launch DesktopSuite on Windows Login` (Registry `Run` key), global toggle & quit hotkeys, tray icon controls, and `Open Logs Folder` diagnostics (`logs/`).

---

## 🚀 Quick Start on Windows

### Option 1: Standalone Portable Binary (Recommended)
1. Download `DesktopSuite-Windows-Portable.zip` from [GitHub Releases](https://github.com/majordark8139/DesktopSuite/releases) (e.g. `v0.1`) or [GitHub Actions Builds](https://github.com/majordark8139/DesktopSuite/actions).
2. Extract the archive anywhere on your machine.
3. Run `DesktopSuite.exe` (or `Launch_DesktopSuite.bat` if you need first-launch VC++ runtime check).
4. In **Live Wallpaper**, click **Browse...** to pick any `.mp4`, `.mkv`, `.webm`, `.mov`, or `.avi` file and press **Start**.

> [!NOTE]
> **Windows 7 Out-of-the-Box Compatibility:**
> The distribution bundles `api-ms-win-core-path-l1-1-0.dll` both in the portable root and inside the executable bundle, resolving the missing Python 3.10 DLL error on Windows 7 SP1 automatically. If Visual C++ runtimes are missing on an unpatched Windows 7 installation, running `Launch_DesktopSuite.bat` will automatically download and install them silently on first run.

### Option 2: Running from Source (Python 3.8 - 3.12)
1. Install Python 3.8+ (for Windows 7, use Python 3.8.10 or `cpython-win7`).
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Install `mpv` (e.g. via Chocolatey `choco install mpv`, or place `mpv.exe` in `assets/bin/mpv.exe`).
4. Launch DesktopSuite:
   ```bash
   python src/main.py
   ```

---

## 🎮 Command-Line Flags on Windows

```powershell
python src/main.py                      # Open full Control Center & start engines
python src/main.py --daemon             # Launch background canvas & wallpaper silently
python src/main.py --toggle-wallpaper   # Toggle wallpaper playback on/off (bindable to hotkeys)
python src/main.py --kill-wallpaper     # Terminate wallpaper process
```

---

## 🖥️ Compatibility
- **Operating Systems:** Windows 7 SP1 (with Aero), Windows 8.1, Windows 10, Windows 11.
- **Hardware Verified:** Tested on dual-core Haswell Intel Core i3-4005U with Intel HD 4400 and 4 GB RAM.
